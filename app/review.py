"""Human review decisions for invoices the gate refused to auto-post.

Only two outcomes exist for an arithmetic contradiction such as invoice 09:

  approve_corrected_amount : a named human accepts a *different* amount than the
                             one printed. The original stays on record forever.
  return_to_supplier       : nothing is posted; the invoice stays open.

Both write an audit row. Approval re-runs every validation against the corrected
amount before anything is posted; a dry run performs the same revalidation and
posts nothing.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path

from .partners import fetch_partners, match_partner
from .post import build_payload, submit
from .state import connect, record_review
from .validate import check_duplicate, check_identity, fetch_rates, reconcile, registered_invoices

VALID_ACTIONS = ("approve_corrected_amount", "return_to_supplier")


class ReviewError(ValueError):
    pass


@dataclass
class ReviewRequest:
    file: str
    action: str
    reviewer: str
    reason: str
    approved_total: int | None = None


def _require_text(value: str | None, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReviewError(f"{name} is required and must be non-empty")
    return value.strip()


def _revalidate(doc: dict, partner_code: str | None, approved_total: int) -> dict:
    """Re-run every check that gates posting, against the corrected amount."""
    probe = copy.deepcopy(doc)
    probe["total_amount"] = approved_total
    rates = fetch_rates()
    checks, recon = reconcile(probe, rates)
    by_name = {c.name: c for c in checks}

    partners = fetch_partners()
    match = match_partner(doc["partner"]["printed_name"],
                          doc["partner"]["registration_no"], partners)
    ident = check_identity(doc, match)
    dup = check_duplicate(probe, match, registered_invoices())

    required = ("line_math", "subtotal", "tax", "total", "dates")
    failures = [n for n in required if by_name[n].status != "pass"]
    if ident.status != "pass":
        failures.append("identity")
    if dup.status == "fail":
        failures.append("duplicate")

    return {
        "checks": {c.name: c.status for c in checks} | {"identity": ident.status,
                                                        "duplicate": dup.status},
        "failures": failures,
        "ok": not failures,
        "reconciliation": recon,
        "partner_code": match.partner["partner_code"] if match.partner else None,
        "partner_confirmed": match.confirmed,
    }


def decide_review(result: dict, request: ReviewRequest, *, dry_run: bool = True,
                  db_path: str | Path | None = None) -> dict:
    reviewer = _require_text(request.reviewer, "reviewer")
    reason = _require_text(request.reason, "reason")
    if request.action not in VALID_ACTIONS:
        raise ReviewError(f"action must be one of {VALID_ACTIONS}")

    doc = result["extraction"]
    original_total = doc.get("total_amount")
    out = {"file": request.file, "action": request.action, "reviewer": reviewer,
           "reason": reason, "original_total": original_total,
           "approved_total": request.approved_total, "dry_run": dry_run,
           "posted": False, "accounting_id": None}

    if request.action == "return_to_supplier":
        out["revalidation"] = {"ok": True, "skipped": "returned to supplier, nothing posted"}
        if not dry_run:
            conn = connect(db_path)
            out["review_id"] = record_review(
                conn, file=request.file, action=request.action, reviewer=reviewer,
                reason=reason, original_total=original_total, approved_total=None,
                revalidation=out["revalidation"], posted=False, accounting_id=None)
        return out

    if not isinstance(request.approved_total, int) or isinstance(request.approved_total, bool):
        raise ReviewError("approved_total must be an integer amount in JPY")
    if request.approved_total == original_total:
        raise ReviewError("approved_total equals the printed total; this invoice does not "
                          "need a corrected amount")
    if request.approved_total < 0:
        raise ReviewError("approved_total must be positive")

    reval = _revalidate(doc, result["partner_match"]["partner_code"], request.approved_total)
    out["revalidation"] = reval
    if not reval["ok"]:
        out["error"] = f"revalidation failed: {reval['failures']}"
        return out

    if dry_run:
        out["note"] = "dry run: revalidation passed, nothing posted, no review row written"
        return out

    conn = connect(db_path)
    payload, notes = build_payload(result, total_override=request.approved_total)
    out["payload_notes"] = notes
    status, body = submit(payload)
    out["http_status"] = status
    if status in (200, 201) and body.get("success"):
        rec = body["data"]
        out["posted"] = True
        out["accounting_id"] = rec["accounting_id"]
    else:
        out["error"] = body.get("error")

    # original_total is preserved separately from the approved amount, always
    out["review_id"] = record_review(
        conn, file=request.file, action=request.action, reviewer=reviewer,
        reason=reason, original_total=original_total,
        approved_total=request.approved_total, revalidation=reval,
        posted=out["posted"], accounting_id=out["accounting_id"])
    return out
