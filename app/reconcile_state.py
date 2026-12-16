"""Compare the local audit trail with the API's records.

The mock API keeps invoices in memory. A restart wipes them. That divergence is
reported, never repaired: re-posting behind an operator's back would destroy the
only evidence that the books lost data.
"""
from __future__ import annotations

import json
from pathlib import Path

from .normalize import content_key
from .state import all_postings, connect
from .validate import registered_invoices


def _key_of(partner_code, invoice_number, issue_date, total) -> str:
    return content_key(partner_code, invoice_number, issue_date, total)


def reconcile_state(db_path: str | Path | None = None) -> dict:
    conn = connect(db_path)
    api = registered_invoices()
    local = [p for p in all_postings(conn) if p["status"] == "posted"]

    api_rows = []
    for r in api:
        api_rows.append({
            "accounting_id": r.get("accounting_id"),
            "partner_code": r["partner_code"],
            "invoice_number": r["invoice_number"],
            "issue_date": r["issue_date"],
            "total_amount": r["total_amount"],
            "content_key": _key_of(r["partner_code"], r["invoice_number"],
                                   r["issue_date"], r["total_amount"]),
        })

    local_rows = []
    for p in local:
        payload = json.loads(p["payload"])
        local_rows.append({
            "accounting_id": p["accounting_id"],
            "partner_code": p["partner_code"],
            "invoice_number": p["invoice_number"],
            "issue_date": payload["issue_date"],
            "total_amount": payload["total_amount"],
            "content_key": _key_of(p["partner_code"], p["invoice_number"],
                                   payload["issue_date"], payload["total_amount"]),
        })

    api_keys = {r["content_key"] for r in api_rows}
    local_keys = {r["content_key"] for r in local_rows}

    missing_in_api = [r for r in local_rows if r["content_key"] not in api_keys]
    missing_in_local = [r for r in api_rows if r["content_key"] not in local_keys]

    by_number = {(r["partner_code"], r["invoice_number"]): r for r in api_rows}
    amount_mismatch = []
    for r in local_rows:
        a = by_number.get((r["partner_code"], r["invoice_number"]))
        if a and a["total_amount"] != r["total_amount"]:
            amount_mismatch.append({"local": r, "api": a})

    return {
        "api_count": len(api_rows),
        "local_posted_count": len(local_rows),
        "missing_in_api": missing_in_api,       # local state ahead of the API
        "missing_in_local": missing_in_local,   # API ahead of local state
        "amount_mismatch": amount_mismatch,
        "has_discrepancy": bool(missing_in_api or missing_in_local or amount_mismatch),
        "api_rows": api_rows,
        "local_rows": local_rows,
    }
