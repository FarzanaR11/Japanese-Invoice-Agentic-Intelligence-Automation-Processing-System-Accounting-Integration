"""Verification rules. Deterministic; the model is never the authority on money."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import httpx

from .config import settings
from .normalize import compact, content_key, normalize_invoice_number


@dataclass
class Check:
    name: str
    status: str          # pass | warn | fail
    detail: dict

    def as_dict(self) -> dict:
        return asdict(self)


def _half_up(value: float) -> int:
    """Round half away from zero. Not Python's banker's rounding."""
    return int(math.floor(value + 0.5)) if value >= 0 else -int(math.floor(-value + 0.5))


def fetch_rates() -> dict[str, float]:
    r = httpx.get(f"{settings.api_base_url}/tax-codes",
                  headers={"X-API-Key": settings.api_key}, timeout=10)
    r.raise_for_status()
    return {t["tax_code"]: t["rate"] for t in r.json()["data"]["tax_codes"]}


def registered_invoices() -> list[dict]:
    r = httpx.get(f"{settings.api_base_url}/invoices",
                  headers={"X-API-Key": settings.api_key}, timeout=10)
    r.raise_for_status()
    return r.json()["data"]["invoices"]


def reconcile(doc: dict, rates: dict[str, float]) -> tuple[list[Check], dict]:
    checks: list[Check] = []
    lines = doc["lines"]

    # 1. per-line arithmetic
    bad = []
    for i, line in enumerate(lines):
        qty, price, amount = line.get("quantity"), line.get("unit_price"), line.get("amount")
        if qty is None or price is None:
            continue
        if qty * price != amount:
            bad.append({"line": i, "description": line["description"],
                        "qty": qty, "unit_price": price,
                        "expected": qty * price, "received": amount})
    checks.append(Check("line_math", "fail" if bad else "pass",
                        {"violations": bad, "lines_checked": len(lines)}))

    # 2. subtotal. A line whose amount did not parse is a hard failure, not a
    # crash: the batch must route it to review like any other bad extraction.
    missing_amount = [i for i, l in enumerate(lines) if not isinstance(l.get("amount"), int)]
    if missing_amount:
        checks.append(Check("line_amounts", "fail", {
            "lines_without_amount": missing_amount,
            "descriptions": [lines[i]["description"] for i in missing_amount]}))
    subtotal_from_lines = sum(l["amount"] for l in lines if isinstance(l.get("amount"), int))
    checks.append(Check("subtotal",
                        "pass" if subtotal_from_lines == doc.get("subtotal") else "fail",
                        {"expected": subtotal_from_lines, "received": doc.get("subtotal")}))

    # 3. tax per code, floored, on that code's subtotal
    by_code: dict[str, int] = {}
    unknown = []
    for l in lines:
        if not isinstance(l.get("amount"), int):
            continue
        code = l.get("tax_code")
        if code not in rates:
            unknown.append(code)
            continue
        by_code[code] = by_code.get(code, 0) + l["amount"]
    expected_tax_by_code = {c: math.floor(b * rates[c]) for c, b in by_code.items()}
    expected_tax = sum(expected_tax_by_code.values())
    rounded_tax_by_code = {c: _half_up(b * rates[c]) for c, b in by_code.items()}
    rounded_tax = sum(rounded_tax_by_code.values())
    printed_tax_by_code = {t["code"]: t["tax"] for t in doc.get("tax_breakdown", []) if t.get("code")}
    printed_bases = {t["code"]: t.get("base") for t in doc.get("tax_breakdown", []) if t.get("code")}

    tax_ok = (not unknown) and expected_tax_by_code == printed_tax_by_code
    base_ok = all(printed_bases.get(c) in (None, by_code.get(c)) for c in expected_tax_by_code)
    # A supplier that rounds half-up instead of flooring is a *method* difference:
    # the document is internally consistent, the API's arithmetic is stricter.
    # That is the only thing supplier_rounding_differs may be used for.
    supplier_rounds = (not tax_ok) and printed_tax_by_code == rounded_tax_by_code
    tax_detail = {"expected_by_code": expected_tax_by_code,
                  "printed_by_code": printed_tax_by_code,
                  "bases_from_lines": by_code,
                  "printed_bases": printed_bases,
                  "half_up_by_code": rounded_tax_by_code,
                  "unknown_codes": unknown}
    if supplier_rounds:
        tax_detail["supplier_rounding_differs"] = True
        tax_detail["supplier_rounding_method"] = "half_up"
    checks.append(Check("tax", "fail" if (unknown or not tax_ok) else ("warn" if not base_ok else "pass"),
                        tax_detail))

    # 4. total
    by_name = {c.name: c for c in checks}
    printed_total = doc.get("total_amount")
    printed_tax = doc.get("tax_amount")
    expected_total = subtotal_from_lines + expected_tax          # what the API demands
    total_ok = expected_total == printed_total
    total_detail = {"expected": expected_total, "received": printed_total,
                    "half_up_total": subtotal_from_lines + rounded_tax}

    if not total_ok and isinstance(printed_total, int):
        delta = printed_total - expected_total
        total_detail["delta"] = delta
        # Does the *document's own* arithmetic add up? total == subtotal + printed tax.
        doc_consistent = (isinstance(printed_tax, int)
                          and printed_total == subtotal_from_lines + printed_tax)
        total_detail["document_self_consistent"] = doc_consistent
        if doc_consistent and supplier_rounds:
            total_detail["supplier_rounding_differs"] = True
        elif doc_consistent and printed_total == subtotal_from_lines + rounded_tax:
            total_detail["supplier_rounding_differs"] = True
        else:
            # the printed tax line and the printed total do not agree with each
            # other under *any* rounding rule. The document contradicts itself.
            total_detail["printed_total_inconsistent"] = True
            total_detail["reason"] = ("printed total does not equal subtotal plus the "
                                      "printed tax line")
    checks.append(Check("total", "pass" if total_ok else "fail", total_detail))

    # 5. dates
    issue, due = doc.get("issue_date"), doc.get("due_date")
    if not issue or not due:
        checks.append(Check("dates", "fail", {"issue_date": issue, "due_date": due,
                                              "reason": "missing issue or due date"}))
    elif due < issue:
        checks.append(Check("dates", "fail", {"issue_date": issue, "due_date": due,
                                              "reason": "due precedes issue"}))
    else:
        checks.append(Check("dates", "pass", {"issue_date": issue, "due_date": due}))

    return checks, {
        "subtotal_from_lines": subtotal_from_lines,
        "taxable_base_by_code_from_lines": by_code,
        "expected_tax_by_code": expected_tax_by_code,
        "expected_tax": expected_tax,
        "expected_total": expected_total,
        "half_up_tax_by_code": rounded_tax_by_code,
        "half_up_tax": rounded_tax,
        "half_up_total": subtotal_from_lines + rounded_tax,
        "printed": {"subtotal": doc.get("subtotal"), "tax": doc.get("tax_amount"),
                    "total": doc.get("total_amount")},
    }


def check_identity(doc: dict, match) -> Check:
    if match.partner is None:
        return Check("identity", "fail", {"reason": "partner not in master", "detail": match.detail})
    if not match.confirmed:
        return Check("identity", "fail",
                     {"reason": "partner not confirmed", "method": match.method,
                      "detail": match.detail})
    return Check("identity", "pass",
                 {"partner_code": match.partner["partner_code"], "method": match.method,
                  "detail": match.detail})


def check_evidence(doc: dict) -> Check:
    """Evidence must actually occur in the source text. Informational for non-critical fields."""
    texts = doc.get("_page_texts") or []
    haystack = compact(" ".join(texts))
    critical = ("invoice_number", "issue_date", "due_date", "partner_name", "registration_no")
    results = {}
    for field in critical:
        ev = doc.get("evidence", {}).get(field)
        if not ev:
            results[field] = "missing"
        elif not haystack:
            results[field] = "unverifiable"
        elif compact(ev["text"]) in haystack:
            results[field] = "found"
        else:
            results[field] = "not_found"
    status = "pass" if all(v == "found" for v in results.values()) else "warn"
    return Check("evidence", status, results)


def check_duplicate(doc: dict, match, registered: list[dict] | None = None) -> Check:
    """Duplicate detection on the normalised content key, never on the file hash.

    key = partner_code + normalised invoice number + issue date + total amount.
    A re-scan of the same invoice is a duplicate even though its bytes differ.
    """
    if match.partner is None:
        return Check("duplicate", "pass", {"skipped": "no partner code to match"})

    existing = registered if registered is not None else registered_invoices()
    partner_code = match.partner["partner_code"]
    key = content_key(partner_code, doc.get("invoice_number"),
                      doc.get("issue_date"), doc.get("total_amount"))
    number = normalize_invoice_number(doc.get("invoice_number"))

    compared = []
    for r in existing:
        rk = content_key(r["partner_code"], r["invoice_number"], r["issue_date"],
                         r["total_amount"])
        same_partner_number = (r["partner_code"] == partner_code
                               and normalize_invoice_number(r["invoice_number"]) == number)
        compared.append({
            "accounting_id": r.get("accounting_id"),
            "partner_code": r["partner_code"],
            "invoice_number": r["invoice_number"],
            "issue_date": r["issue_date"],
            "total_amount": r["total_amount"],
            "content_key": rk,
            "same_content": rk == key,
            "same_partner_and_number": same_partner_number,
        })

    same = [c for c in compared if c["same_content"]]
    if same:
        return Check("duplicate", "fail", {
            "rule": "content_key = partner_code + invoice_number + issue_date + total",
            "content_key": key, "match": same[0], "compared": compared})

    same_pn = [c for c in compared if c["same_partner_and_number"]]
    if same_pn:
        return Check("duplicate", "warn", {
            "rule": "content_key = partner_code + invoice_number + issue_date + total",
            "content_key": key,
            "reason": "same partner and invoice number but different content -> possible revision",
            "match": same_pn[0], "compared": compared})

    return Check("duplicate", "pass", {
        "rule": "content_key = partner_code + invoice_number + issue_date + total",
        "content_key": key, "registered_count": len(existing), "compared": compared})
