"""Verification rules. Deterministic; the model is never the authority on money."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import httpx

from .config import settings
from .normalize import compact


@dataclass
class Check:
    name: str
    status: str          # pass | warn | fail
    detail: dict

    def as_dict(self) -> dict:
        return asdict(self)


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

    # 2. subtotal
    subtotal_from_lines = sum(l["amount"] for l in lines)
    checks.append(Check("subtotal",
                        "pass" if subtotal_from_lines == doc.get("subtotal") else "fail",
                        {"expected": subtotal_from_lines, "received": doc.get("subtotal")}))

    # 3. tax per code, floored, on that code's subtotal
    by_code: dict[str, int] = {}
    unknown = []
    for l in lines:
        code = l.get("tax_code")
        if code not in rates:
            unknown.append(code)
            continue
        by_code[code] = by_code.get(code, 0) + l["amount"]
    expected_tax_by_code = {c: math.floor(b * rates[c]) for c, b in by_code.items()}
    expected_tax = sum(expected_tax_by_code.values())
    printed_tax_by_code = {t["code"]: t["tax"] for t in doc.get("tax_breakdown", []) if t.get("code")}
    printed_bases = {t["code"]: t.get("base") for t in doc.get("tax_breakdown", []) if t.get("code")}

    tax_ok = (not unknown) and expected_tax_by_code == printed_tax_by_code
    base_ok = all(printed_bases.get(c) in (None, by_code.get(c)) for c in expected_tax_by_code)
    checks.append(Check("tax", "fail" if (unknown or not tax_ok) else ("warn" if not base_ok else "pass"),
                        {"expected_by_code": expected_tax_by_code,
                         "printed_by_code": printed_tax_by_code,
                         "bases_from_lines": by_code,
                         "printed_bases": printed_bases,
                         "unknown_codes": unknown}))

    # 4. total
    by_name = {c.name: c for c in checks}
    expected_total = subtotal_from_lines + expected_tax
    total_ok = expected_total == doc.get("total_amount")
    total_detail = {"expected": expected_total, "received": doc.get("total_amount")}
    if not total_ok and isinstance(doc.get("total_amount"), int):
        delta = doc["total_amount"] - expected_total
        total_detail["delta"] = delta
        # a supplier that rounds the tax on the total (rather than flooring per
        # code, as the API does) lands here: 1-2 yen out, everything else clean
        if (abs(delta) <= 2 and by_name["subtotal"].status == "pass"
                and by_name["tax"].status == "pass"):
            total_detail["supplier_rounding_differs"] = True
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


def check_duplicate(doc: dict, match) -> Check:
    if match.partner is None:
        return Check("duplicate", "pass", {"skipped": "no partner code to match"})
    existing = registered_invoices()
    hit = [r for r in existing
           if r["partner_code"] == match.partner["partner_code"]
           and r["invoice_number"] == doc.get("invoice_number")]
    if hit:
        return Check("duplicate", "fail",
                     {"reason": "already registered", "accounting_id": hit[0].get("accounting_id")})
    return Check("duplicate", "pass", {"registered_count": len(existing)})
