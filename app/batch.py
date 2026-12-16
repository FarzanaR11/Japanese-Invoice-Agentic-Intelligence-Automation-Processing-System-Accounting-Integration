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
from .review import (auto_post_authorized, posting_status_for, submit_outcome)
from .state import (all_postings, claim_posting_attempt, connect, ensure_task,
                    get_posting, record_document, record_posting, tx_connection,
                    write_tx)
from .validate import registered_invoices

BATCH_ACTION_FOR_OUTCOME = {
    "posted": "posted",
    "conflict": "duplicate",
    "failed": "failed",
    "uncertain": "uncertain",
}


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


def _base_row(path: Path) -> dict:
    return {
        "file": path.name,
        "file_sha256": None,
        "content_key": None,
        "partner_code": None,
        "invoice_number": None,
        "issue_date": None,
        "total_amount": None,
        "state": None,
        "reasons": [],
        "action": None,
        "http_status": None,
        "accounting_id": None,
        "notes": [],
        "annotations": None,
        "detail": {},
    }


def _post_batch_invoice(db_path: str | Path | None, path: Path, key: str,
                        payload: dict, row: dict, api_keys: set[tuple]) -> None:
    """Claim and POST one batch-approved invoice through the shared protocol.

    The shared pre-POST claim serializes with human review and other batch
    runs. An uncertain attempt is never re-posted; reconciliation only reads
    GET /invoices. API/network failures are classified, not raised, so one
    invoice cannot abort and hide the rest of the batch.
    """
    try:
        tx = tx_connection(db_path)
        try:
            with write_tx(tx):
                claimed, prior = claim_posting_attempt(
                    tx, content_key=key, file=path.name,
                    partner_code=payload["partner_code"],
                    invoice_number=payload["invoice_number"],
                    payload=payload, commit=False)
        finally:
            tx.close()
    except Exception as exc:                     # durable claim failed: no POST
        row["action"] = "error"
        row["notes"].append(f"posting attempt could not be recorded; not posted: "
                            f"{type(exc).__name__}: {exc}")
        return

    if not claimed:
        prior = prior or {}
        status = prior.get("status")
        if status == "posted":
            if (prior["partner_code"], prior["invoice_number"]) in api_keys:
                row["action"] = "already_posted"
                row["accounting_id"] = prior.get("accounting_id")
                row["notes"].append("idempotent skip: local posting and API record both exist")
            else:
                row["action"] = "local_ahead_of_api"
                row["accounting_id"] = prior.get("accounting_id")
                row["notes"].append("NOT re-posted: local audit trail says posted, API has no "
                                    "record. Needs an operator; not repaired automatically.")
        elif status == "uncertain":
            row["action"] = "uncertain"
            row["http_status"] = prior.get("http_status")
            row["accounting_id"] = None
            row["notes"].append("NOT re-posted: an earlier posting attempt for this invoice is "
                                "uncertain. Reconcile via GET /invoices before any retry.")
        else:
            row["action"] = "failed"
            row["notes"].append(f"NOT re-posted: existing posting status {status!r} blocks a "
                                f"new attempt")
        return

    outcome = submit_outcome(payload, submit_fn=submit)
    posting_status = posting_status_for(outcome["outcome"])
    try:
        tx = tx_connection(db_path)
        try:
            with write_tx(tx):
                record_posting(
                    tx, content_key=key, file=path.name,
                    partner_code=payload["partner_code"],
                    invoice_number=payload["invoice_number"],
                    accounting_id=outcome["accounting_id"],
                    status=posting_status, http_status=outcome["http_status"],
                    payload=payload, response=outcome["response"], commit=False)
        finally:
            tx.close()
    except Exception as exc:                     # pre-POST uncertain row is intact
        row["action"] = "uncertain"
        row["http_status"] = outcome["http_status"]
        row["accounting_id"] = None
        row["notes"].append(
            f"API outcome {outcome['outcome']!r} could not be persisted locally "
            f"({type(exc).__name__}: {exc}); not reported as posted. Reconcile via "
            f"GET /invoices.")
        if outcome.get("error"):
            row["notes"].append(str(outcome["error"]))
        return

    row["http_status"] = outcome["http_status"]
    row["accounting_id"] = outcome["accounting_id"]
    row["action"] = BATCH_ACTION_FOR_OUTCOME[outcome["outcome"]]
    if outcome.get("error"):
        row["notes"].append(str(outcome["error"]))


def run_batch(paths: list[Path], model: str | None = None, post: bool = True,
              db_path: str | Path | None = None) -> list[dict]:
    conn = connect(db_path)
    rows: list[dict] = []
    # snapshot before the loop: postings made *during* this run must not make a
    # second file of the same invoice look like an idempotent replay
    own_snapshot = {p["content_key"]: p["file"] for p in all_postings(conn)
                    if p["status"] == "posted"}

    try:
        for path in paths:
            row = _base_row(path)
            try:
                api = api_invoices()
                registered = _merge_registered(api, local_records_as_api_shape(conn))
                result = analyse_file(path, model=model, registered=registered,
                                      own_postings=own_snapshot)

                ex = result["extraction"]
                decision = result["decision"]
                key = result["content_key"]
                row.update({
                    "file_sha256": file_sha256(path),
                    "content_key": key,
                    "partner_code": result["partner_match"]["partner_code"],
                    "invoice_number": ex["invoice_number"],
                    "issue_date": ex["issue_date"],
                    "total_amount": ex["total_amount"],
                    "state": decision["state"],
                    "reasons": decision["reasons"],
                    "annotations": result["annotations"],
                    "detail": decision.get("detail", {}),
                })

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
                    in_api = (bool(prior)
                              and (prior["partner_code"], prior["invoice_number"]) in api_keys)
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
                elif not auto_post_authorized(result):
                    row["action"] = "approved_not_posted"
                    row["notes"].append("NOT posted: decision is not an approved decision "
                                        "with auto_post=true")
                else:
                    payload, notes = build_payload(result)
                    row["notes"].extend(notes)
                    _post_batch_invoice(db_path, path, key, payload, row, api_keys)
            except Exception as exc:             # one invoice cannot abort the rest
                if row["action"] is None:
                    row["action"] = "error"
                row["notes"].append(f"invoice not completed: {type(exc).__name__}: {exc}")
            rows.append(row)
    finally:
        conn.close()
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
