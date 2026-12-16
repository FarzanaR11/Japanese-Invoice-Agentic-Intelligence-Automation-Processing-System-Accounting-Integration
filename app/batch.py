"""Run every supplied invoice through the pipeline and post only what is approved.

Order matters: files are processed in name order, so invoice_07 is seen after
invoice_01 has been posted and registered — which is what makes its duplicate
check meaningful.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from .config import ROOT, settings
from .pipeline import analyse_file, file_sha256
from .post import build_payload, submit
from .state import (all_postings, connect, ensure_task, get_posting,
                    record_document, record_posting)
from .validate import registered_invoices


def local_records_as_api_shape(conn) -> list[dict]:
    """Locally posted invoices, shaped like the API's records, for duplicate checks."""
    out = []
    for p in all_postings(conn):
        if p["status"] != "posted":
            continue
        payload = json.loads(p["payload"])
        out.append({
            "accounting_id": p["accounting_id"],
            "partner_code": p["partner_code"],
            "invoice_number": p["invoice_number"],
            "issue_date": payload["issue_date"],
            "total_amount": payload["total_amount"],
        })
    return out


def _merge_registered(api: list[dict], local: list[dict]) -> list[dict]:
    seen = {(r["partner_code"], r["invoice_number"]) for r in api}
    return api + [r for r in local if (r["partner_code"], r["invoice_number"]) not in seen]


def api_invoices() -> list[dict]:
    return registered_invoices()


def run_batch(paths: list[Path], model: str | None = None, post: bool = True,
              db_path: str | Path | None = None) -> list[dict]:
    conn = connect(db_path)
    rows: list[dict] = []
    # snapshot before the loop: postings made *during* this run must not make a
    # second file of the same invoice look like an idempotent replay
    own_snapshot = {p["content_key"]: p["file"] for p in all_postings(conn)
                    if p["status"] == "posted"}

    for path in paths:
        api = api_invoices()
        registered = _merge_registered(api, local_records_as_api_shape(conn))
        result = analyse_file(path, model=model, registered=registered,
                              own_postings=own_snapshot)

        ex = result["extraction"]
        decision = result["decision"]
        key = result["content_key"]
        row = {
            "file": path.name,
            "file_sha256": file_sha256(path),
            "content_key": key,
            "partner_code": result["partner_match"]["partner_code"],
            "invoice_number": ex["invoice_number"],
            "issue_date": ex["issue_date"],
            "total_amount": ex["total_amount"],
            "state": decision["state"],
            "reasons": decision["reasons"],
            "action": None,
            "http_status": None,
            "accounting_id": None,
            "notes": [],
            "annotations": result["annotations"],
            "detail": decision.get("detail", {}),
        }

        record_document(
            conn, file=path.name, file_sha256=row["file_sha256"],
            partner_code=row["partner_code"], invoice_number=row["invoice_number"],
            issue_date=row["issue_date"], total_amount=row["total_amount"],
            content_key=key, extraction_method=ex["extraction_method"],
            state=decision["state"], reasons=decision["reasons"], decision=decision,
            result=result,
        )

        prior = get_posting(conn, key)
        api_keys = {(r["partner_code"], r["invoice_number"]) for r in api}

        if decision["state"] == "blocked":
            row["action"] = "blocked"
        elif decision["state"] == "duplicate":
            row["action"] = "duplicate"
        elif decision["state"] == "needs_review":
            ensure_task(conn, path.name)
            row["action"] = "queued_review"
        elif decision["state"] == "already_posted":
            in_api = bool(prior) and (prior["partner_code"], prior["invoice_number"]) in api_keys
            if in_api:
                row["action"] = "already_posted"
                row["accounting_id"] = prior["accounting_id"]
                row["notes"].append("idempotent skip: local posting and API record both exist")
            else:
                row["action"] = "local_ahead_of_api"
                row["reasons"] = ["local_ahead_of_api"]
                row["accounting_id"] = prior["accounting_id"] if prior else None
                row["notes"].append("NOT re-posted: local audit trail says posted, API has no "
                                    "record. Needs an operator; not repaired automatically.")
        elif prior and prior["status"] == "posted":
            if (prior["partner_code"], prior["invoice_number"]) in api_keys:
                row["action"] = "already_posted"
                row["accounting_id"] = prior["accounting_id"]
                row["notes"].append("idempotent skip: local posting and API record both exist")
            else:
                row["action"] = "local_ahead_of_api"
                row["accounting_id"] = prior["accounting_id"]
                row["notes"].append("NOT re-posted: local audit trail says posted, API has no "
                                    "record. Needs an operator; not repaired automatically.")
        elif not post:
            row["action"] = "approved_not_posted"
        else:
            payload, notes = build_payload(result)
            row["notes"].extend(notes)
            status, body = submit(payload)
            row["http_status"] = status
            if status in (200, 201) and body.get("success"):
                rec = body["data"]
                row["action"] = "posted"
                row["accounting_id"] = rec["accounting_id"]
                record_posting(conn, content_key=key, file=path.name,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=rec["accounting_id"], status="posted",
                               http_status=status, payload=payload, response=body)
            elif status == 409:
                row["action"] = "duplicate"
                row["notes"].append(f"API refused as duplicate: {body.get('error')}")
                record_posting(conn, content_key=key, file=path.name,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=body.get("error", {}).get("details", {})
                                                    .get("accounting_id"),
                               status="rejected_duplicate", http_status=status,
                               payload=payload, response=body)
            else:
                row["action"] = "failed"
                row["notes"].append(f"HTTP {status}: {body.get('error')}")
                record_posting(conn, content_key=key, file=path.name,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=None, status="rejected_other",
                               http_status=status, payload=payload, response=body)

        rows.append(row)
    return rows


def invoice_paths(directory: str | Path | None = None) -> list[Path]:
    d = Path(directory) if directory else ROOT / "take-home" / "invoices"
    return sorted(p for p in d.iterdir() if p.is_file())


def health() -> dict:
    try:
        r = httpx.get(f"{settings.api_base_url}/health",
                      headers={"X-API-Key": settings.api_key}, timeout=5)
        return r.json()
    except Exception as exc:                      # noqa: BLE001 - reported, not raised
        return {"success": False, "error": str(exc)}
