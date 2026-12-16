"""One pipeline used by the CLI, the checkpoint scripts and the UI.

text PDF -> deterministic parser (no model)
scan/image -> Gemini vision, one call per page, cached on disk
then: partner match -> reconciliation -> critical-field confirmation -> decision
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .config import settings
from .annotations import bank_change_detected
from .decide import confirm_critical, decide, format_valid_invoice_number
from .extract_textlayer import parse_pdf
from .extract_vision import extract_page, prepare_image, rasterise, CacheMiss
from .ingest import classify
from .normalize import content_key
from .normalize_vision import normalize_vision
from .partners import fetch_partners, match_partner
from .providers import ExtractionFailed, ProviderError
from .validate import (check_duplicate, check_evidence, check_identity, fetch_rates,
                       reconcile, registered_invoices)


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _merge_pages(docs: list[dict], source: str) -> dict:
    """Merge per-page vision results into one document. Single page is the common case."""
    if len(docs) == 1:
        return docs[0]
    first = dict(docs[0])
    first["page_count"] = len(docs)
    first["lines"] = [l for d in docs for l in d["lines"]]
    for key in ("invoice_number", "issue_date", "due_date", "partner"):
        if not first.get(key):
            for d in docs[1:]:
                if d.get(key):
                    first[key] = d[key]
                    break
    for key in ("subtotal", "tax_amount", "total_amount", "tax_breakdown"):
        if key == "tax_breakdown":
            first[key] = [t for d in docs for t in d.get(key, [])]
        elif first.get(key) is None:
            for d in docs[1:]:
                if d.get(key) is not None:
                    first[key] = d[key]
                    break
    for key in ("handwritten_annotations", "notes", "suspicious_notes", "warnings"):
        first[key] = [x for d in docs for x in d.get(key, [])]
    confs = [d.get("confidence") or {} for d in docs]
    first["confidence"] = {k: min(c[k] for c in confs if k in c)
                           for k in (confs[0] if confs else {})}
    first["evidence"] = {k: v for d in docs for k, v in d.get("evidence", {}).items()}
    first["source"] = source
    first["_page_texts"] = []
    return first


def extract_document(path: str | Path, model: str | None = None) -> dict:
    path = Path(path)
    kind = classify(path)
    if kind == "pdf_text":
        return parse_pdf(path)

    sha = file_sha256(path)
    if kind == "pdf_scan":
        pages = rasterise(str(path))
    else:
        pages = [path.read_bytes()]

    docs = []
    page_meta = []
    for i, raw_page in enumerate(pages, start=1):
        image_bytes, mime = prepare_image(raw_page, kind == "pdf_scan")
        entry = extract_page(image_bytes, mime, sha, i, model=model)
        provider = entry.get("provider") or (
            "gemini" if str(entry.get("model", "")).startswith("gemini") else None)
        used_model = entry.get("model")
        try:
            normalized = normalize_vision(entry["response"], str(path), len(pages))
        except Exception as exc:
            raise ExtractionFailed(
                f"invalid extraction response from {provider or 'provider'}: {exc}",
                provider=provider or "provider", model=used_model,
            ) from exc
        docs.append(normalized)
        page_meta.append({"page": i, "provider": provider, "model": used_model})
    doc = _merge_pages(docs, str(path))
    doc["extraction_method"] = "vision"
    providers_used = {p["provider"] for p in page_meta}
    models_used = {p["model"] for p in page_meta}
    doc["provider"] = next(iter(providers_used)) if len(providers_used) == 1 else "mixed"
    doc["model"] = next(iter(models_used)) if len(models_used) == 1 else "mixed"
    doc["pages"] = page_meta
    return doc


def _held_extraction_result(path: str | Path, exc: ProviderError) -> dict:
    """Safe human-review result when extraction could not complete.

    No provider produced a validated document, so the pipeline must never post;
    the invoice is held with an explicit decision reason. Deterministic
    validation/review gates remain the only route back into posting.
    """
    message = str(exc)
    provider = getattr(exc, "provider", None)
    model = getattr(exc, "model", None)
    doc = {
        "source": str(path),
        "page_count": 0,
        "extraction_method": "unavailable",
        "provider": provider,
        "model": model,
        "pages": [],
        "currency": "JPY",
        "partner": {"printed_name": None, "registration_no": None, "address": None},
        "invoice_number": None,
        "issue_date": None,
        "due_date": None,
        "lines": [],
        "subtotal": None,
        "tax_breakdown": [],
        "tax_amount": None,
        "total_amount": None,
        "total_box": None,
        "handwritten_annotations": [],
        "notes": [],
        "suspicious_notes": [],
        "evidence": {},
        "confidence": {},
        "warnings": [f"extraction_failed: {message}"],
    }
    key = content_key(None, None, None, None)
    return {
        "extraction": doc,
        "partner_match": {
            "partner_code": None, "method": "extraction_failed",
            "confirmed": False, "detail": message,
        },
        "checks": [],
        "reconciliation": {"error": message, "ok": False},
        "critical_fields": {},
        "annotations": {
            "detected": False, "evidence": [], "applied": False,
            "policy": "annotation only; human review required; stored payment details unchanged",
        },
        "content_key": key,
        "decision": {
            "state": "needs_review", "auto_post": False,
            "reasons": ["extraction_failed"],
            "detail": {"extraction_error": message,
                       "provider": provider, "model": model},
        },
        "invoice_number_format_valid": False,
    }


def prefix_status_for(doc: dict, match, registered: list[dict]) -> str:
    """Informational: does the invoice-number prefix agree with this supplier's history?"""
    if not doc.get("invoice_number") or match.partner is None:
        return "unknown"
    same = [r for r in registered if r["partner_code"] == match.partner["partner_code"]]
    if not same:
        return "unknown"
    prefixes = {r["invoice_number"].split("-")[0] for r in same if "-" in r["invoice_number"]}
    prefix = doc["invoice_number"].split("-")[0]
    return "match" if prefix in prefixes else "mismatch"


def analyse_file(path: str | Path, model: str | None = None,
                 registered: list[dict] | None = None,
                 own_postings: dict[str, str] | None = None) -> dict:
    """`own_postings` maps content_key -> file we previously posted. It lets a
    replay of the same file be reported as 'already posted' while a *different*
    file describing the same invoice stays a duplicate."""
    try:
        doc = extract_document(path, model=model)
    except ProviderError as exc:
        return _held_extraction_result(path, exc)

    partners = fetch_partners()
    rates = fetch_rates()
    if registered is None:
        registered = registered_invoices()

    match = match_partner(doc["partner"]["printed_name"],
                          doc["partner"]["registration_no"], partners)

    checks, recon = reconcile(doc, rates)
    checks.append(check_identity(doc, match))
    checks.append(check_evidence(doc))
    checks.append(check_duplicate(doc, match, registered))
    by_name = {c.name: c for c in checks}

    confirmations = confirm_critical(
        doc, match, by_name,
        threshold=settings.critical_confidence,
        prefix_status=prefix_status_for(doc, match, registered),
    )
    annotations = bank_change_detected(doc)
    decision = decide(doc, match, checks, confirmations, annotations)

    partner_code = match.partner["partner_code"] if match.partner else None
    key = content_key(partner_code, doc.get("invoice_number"),
                      doc.get("issue_date"), doc.get("total_amount"))

    if decision.state == "duplicate" and own_postings:
        if own_postings.get(key) == Path(path).name:
            # the same file we already posted: idempotent replay, not a new duplicate
            decision.state = "already_posted"
            decision.reasons = ["already_posted"]
            decision.auto_post = False
            decision.detail["already_posted"] = {
                "content_key": key, "posted_from": Path(path).name}

    return {
        "extraction": {k: v for k, v in doc.items() if not k.startswith("_")},
        "partner_match": {
            "partner_code": partner_code,
            "method": match.method,
            "confirmed": match.confirmed,
            "detail": match.detail,
        },
        "checks": [c.as_dict() for c in checks],
        "reconciliation": recon,
        "critical_fields": confirmations,
        "annotations": annotations,
        "content_key": key,
        "decision": {
            "state": decision.state,
            "auto_post": decision.auto_post,
            "reasons": decision.reasons,
            "detail": decision.detail,
        },
        "invoice_number_format_valid": format_valid_invoice_number(doc.get("invoice_number")),
    }
