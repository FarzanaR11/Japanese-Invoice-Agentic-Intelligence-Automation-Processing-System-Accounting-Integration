"""Build and submit the API payload.

The payload is built from the extracted fields only. Bank details are never part
of it: the API has no field for them, and the pipeline has no code path that
would map an annotation onto one.
"""
from __future__ import annotations

import httpx

from .config import settings

FORBIDDEN_KEYS = ("bank", "account", "口座", "振込先", "payee", "iban", "swift")


def build_payload(result: dict, total_override: int | None = None) -> tuple[dict, list[str]]:
    """Return (payload, notes). `notes` records any lossy defaulting we had to do."""
    ex = result["extraction"]
    partner_code = result["partner_match"]["partner_code"]
    if not partner_code:
        raise ValueError("cannot build a payload without a partner_code")

    notes: list[str] = []
    lines = []
    for i, l in enumerate(ex["lines"]):
        unit = l.get("unit")
        if not unit:
            # the API requires a non-empty unit and we will not invent a real one
            unit = "式"
            notes.append(f"lines[{i}] had no printed unit; sent as 式")
        amount = l.get("amount")
        if not isinstance(amount, int):
            raise ValueError(f"lines[{i}] amount is not an integer: {amount!r}")
        lines.append({
            "description": l["description"],
            "quantity": l.get("quantity"),
            "unit": unit,
            "unit_price": l.get("unit_price"),
            "amount": amount,
            "tax_code": l["tax_code"],
        })

    payload = {
        "partner_code": partner_code,
        "invoice_number": ex["invoice_number"],
        "issue_date": ex["issue_date"],
        "due_date": ex["due_date"],
        "subtotal": ex["subtotal"],
        "tax_amount": ex["tax_amount"],
        "total_amount": ex["total_amount"] if total_override is None else total_override,
        "lines": lines,
    }

    bad = [k for k in payload if any(f in k.lower() for f in FORBIDDEN_KEYS)]
    if bad:                                   # defence in depth, should never happen
        raise ValueError(f"payload must not carry payment details: {bad}")
    return payload, notes


def submit(payload: dict) -> tuple[int, dict]:
    r = httpx.post(f"{settings.api_base_url}/invoices",
                   headers={"X-API-Key": settings.api_key},
                   json=payload, timeout=20)
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:400]}
    return r.status_code, body
