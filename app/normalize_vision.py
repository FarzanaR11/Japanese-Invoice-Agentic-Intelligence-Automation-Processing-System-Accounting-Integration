"""Turn a raw vision response into the same document shape as the text-layer parser."""
from __future__ import annotations

from .normalize import parse_date, parse_money, parse_rate, tax_code_for_rate


def _s(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def normalize_vision(raw: dict, source: str, page_count: int) -> dict:
    lines = []
    for item in raw.get("lines", []):
        rate = parse_rate(_s(item.get("rate_percent")))
        code = _s(item.get("tax_code")).upper()
        code = code if code in ("T10", "T08") else tax_code_for_rate(rate)
        lines.append({
            "description": _s(item.get("description")),
            "quantity": parse_money(_s(item.get("quantity"))),
            "unit": _s(item.get("unit")) or None,
            "unit_price": parse_money(_s(item.get("unit_price"))),
            "amount": parse_money(_s(item.get("amount"))),
            "rate_percent": rate,
            "tax_code": code,
        })

    breakdown = []
    for t in raw.get("tax_breakdown", []):
        rate = parse_rate(_s(t.get("rate_percent")))
        breakdown.append({
            "code": tax_code_for_rate(rate),
            "rate_percent": rate,
            "base": parse_money(_s(t.get("base"))),
            "tax": parse_money(_s(t.get("tax"))),
        })

    issue = parse_date(_s(raw.get("issue_date")))
    due = parse_date(_s(raw.get("due_date")))

    subtotal = parse_money(_s(raw.get("subtotal")))
    tax_amount = parse_money(_s(raw.get("tax_amount")))
    total = parse_money(_s(raw.get("total_amount")))

    # if the model omitted the totals, fall back to what is printed in the breakdown
    if tax_amount is None and breakdown:
        known = [t["tax"] for t in breakdown if t["tax"] is not None]
        tax_amount = sum(known) if known else None

    confidence = {k: float(v) for k, v in (raw.get("confidence") or {}).items()}
    evidence = {k: {"text": v, "page": 1, "bbox": None, "source": "vision"}
                for k, v in (raw.get("evidence") or {}).items() if v}

    warnings = []
    if lines and not any(l["tax_code"] for l in lines):
        codes = {t["code"] for t in breakdown if t["code"]}
        if len(codes) == 1:
            code = codes.pop()
            for l in lines:
                l["tax_code"] = code
        else:
            warnings.append("could not assign a tax code to every line")
    if any(l["amount"] is None for l in lines):
        warnings.append("one or more line amounts could not be parsed")

    return {
        "source": source,
        "page_count": page_count,
        "extraction_method": "vision",
        "currency": "JPY",
        "partner": {
            "printed_name": _s(raw.get("partner_name")) or None,
            "registration_no": _s(raw.get("registration_no")) or None,
            "address": _s(raw.get("partner_address")) or None,
        },
        "invoice_number": _s(raw.get("invoice_number")) or None,
        "issue_date": issue.isoformat() if issue else None,
        "due_date": due.isoformat() if due else None,
        "lines": lines,
        "subtotal": subtotal,
        "tax_breakdown": breakdown,
        "tax_amount": tax_amount,
        "total_amount": total,
        "total_box": None,
        "handwritten_annotations": [s for s in raw.get("handwritten_annotations", []) if s],
        "notes": [s for s in raw.get("notes", []) if s],
        "suspicious_notes": [s for s in raw.get("suspicious_notes", []) if s],
        "evidence": evidence,
        "confidence": confidence,
        "warnings": warnings,
        "_page_texts": [],
    }
