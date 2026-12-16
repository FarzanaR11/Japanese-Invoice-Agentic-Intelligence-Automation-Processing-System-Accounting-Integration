"""Human decisions on documents the gate refused to post.

Three outcomes, all audited:

  approve_corrected_amount : register the invoice. `approved_total=None` means
                             "the printed amounts are correct" (invoice 08);
                             an integer means "register this amount instead"
                             (invoice 09, 147,496). The printed total is kept on
                             record either way.
  reject                   : the document is wrong; nothing is posted.
  return_to_supplier       : the supplier must reissue; nothing is posted.

Every write goes through one `BEGIN IMMEDIATE` transaction that first claims the
task (`pending -> approving`). A second click, or a second request arriving at
the same moment, blocks on that transaction, then sees `approving` and is told
who is already handling it — so the API is posted at most once.

The UI can run in dry-run mode: the same validations and the same audit row, but
no POST. `dry_run` is stored on the row, so a dry run can never be mistaken for a
real registration later.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .partners import fetch_partners, match_partner
from .post import build_payload, submit
from .normalize import content_key as make_content_key
from .state import (claim_task, connect, ensure_task, finish_task, get_task,
                    record_posting, record_review)
from .validate import (check_duplicate, check_identity, fetch_rates, reconcile,
                       registered_invoices)

VALID_ACTIONS = ("approve_corrected_amount", "return_to_supplier", "reject")
REJECT_CODES = ("amount_mismatch", "supplier_identity", "illegible",
                "duplicate_suspected", "other")
MIN_REASON_CHARS = 8


class ReviewError(ValueError):
    pass


@dataclass
class ReviewRequest:
    file: str
    action: str
    reviewer: str
    reason: str
    approved_total: int | None = None
    reason_code: str | None = None


def _require_text(value: str | None, name: str, minimum: int = 1) -> str:
    if not isinstance(value, str) or len(value.strip()) < minimum:
        raise ReviewError(f"{name} is required and must be at least {minimum} characters")
    return value.strip()


def _revalidate(doc: dict, approved_total: int | None) -> dict:
    """Re-run every check that gates posting, against the amount to be registered."""
    probe = copy.deepcopy(doc)
    if approved_total is not None:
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


@contextmanager
def _write_tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _tx_connection(db_path: str | Path | None):
    conn = connect(db_path)
    conn.isolation_level = None      # we drive BEGIN/COMMIT ourselves
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _already_decided(conn, file: str, out: dict) -> dict:
    task = get_task(conn, file) or {}
    out.update({
        "already_decided": True,
        "state": task.get("state"),
        "decided_by": task.get("reviewer"),
        "decided_at": task.get("updated_at"),
        "accounting_id": task.get("accounting_id"),
        "posted": task.get("state") == "posted",
        "note": f"already handled: {task.get('state')} by {task.get('reviewer')} "
                f"at {task.get('updated_at')}",
    })
    return out


def decide_review(result: dict, request: ReviewRequest, *, dry_run: bool = True,
                  db_path: str | Path | None = None,
                  record_dry_run: bool = False) -> dict:
    reviewer = _require_text(request.reviewer, "reviewer", minimum=2)
    reason = _require_text(request.reason, "reason", minimum=MIN_REASON_CHARS)
    if request.action not in VALID_ACTIONS:
        raise ReviewError(f"action must be one of {VALID_ACTIONS}")
    if request.action == "reject" and request.reason_code not in REJECT_CODES:
        raise ReviewError(f"reason_code must be one of {REJECT_CODES}")

    doc = result["extraction"]
    original_total = doc.get("total_amount")
    out = {"file": request.file, "action": request.action, "reviewer": reviewer,
           "reason": reason, "reason_code": request.reason_code,
           "original_total": original_total,
           "approved_total": request.approved_total, "dry_run": dry_run,
           "posted": False, "accounting_id": None, "already_decided": False}

    # --- reject and return_to_supplier decide nothing about money -------------
    if request.action in ("reject", "return_to_supplier"):
        conn = _tx_connection(db_path)
        try:
            with _write_tx(conn):
                if not claim_task(conn, request.file, reviewer):
                    return _already_decided(conn, request.file, out)
                state = "rejected" if request.action == "reject" else "returned"
                finish_task(conn, request.file, state, reviewer, reason, None)
                out["review_id"] = record_review(
                    conn, file=request.file, action=request.action, reviewer=reviewer,
                    reason=reason, reason_code=request.reason_code,
                    original_total=original_total, approved_total=None,
                    revalidation={"ok": True, "skipped": "nothing is posted"},
                    posted=False, accounting_id=None, commit=False)
                out["state"] = state
                out["revalidation"] = {"ok": True, "skipped": "nothing is posted"}
        finally:
            conn.close()
        return out

    # --- approve --------------------------------------------------------------
    if request.approved_total is not None:
        if not isinstance(request.approved_total, int) or isinstance(request.approved_total, bool):
            raise ReviewError("approved_total must be an integer amount in JPY")
        if request.approved_total < 0:
            raise ReviewError("approved_total must be positive")
        if request.approved_total == original_total:
            raise ReviewError("approved_total equals the printed total; pass null to register "
                              "the printed amounts unchanged")

    conn = _tx_connection(db_path)
    try:
        with _write_tx(conn):
            if not claim_task(conn, request.file, reviewer):
                return _already_decided(conn, request.file, out)

            reval = _revalidate(doc, request.approved_total)
            out["revalidation"] = reval

            if not reval["ok"]:
                # release the claim: nothing was posted, the operator may fix and retry
                finish_task(conn, request.file, "pending", reviewer,
                            "revalidation failed", None)
                out["state"] = "pending"
                out["error"] = f"revalidation failed: {reval['failures']}"
                return out

            key = result.get("content_key") or make_content_key(
                result.get("partner_match", {}).get("partner_code"),
                doc.get("invoice_number"), doc.get("issue_date"), doc.get("total_amount"))
            payload, notes = build_payload(result, total_override=request.approved_total)
            out["payload"] = payload
            out["payload_notes"] = notes

            if dry_run:
                if record_dry_run:
                    out["review_id"] = record_review(
                        conn, file=request.file, action=request.action, reviewer=reviewer,
                        reason=reason, reason_code=None, original_total=original_total,
                        approved_total=request.approved_total, revalidation=reval,
                        posted=False, accounting_id=None, dry_run=True, commit=False)
                # A dry run is a rehearsal, not a decision: the task goes back to
                # pending so that the real approval is still possible, and the
                # audit row carries dry_run=1 so the rehearsal is never mistaken
                # for a registration.
                finish_task(conn, request.file, "pending", reviewer,
                            "dry run recorded", None)
                out["state"] = "pending"
                out["note"] = ("dry run: revalidation passed, nothing posted, task left pending"
                               + (", audit row written with dry_run=1" if record_dry_run else
                                  ", no audit row written"))
                return out

            status, body = submit(payload)
            out["http_status"] = status
            if status in (200, 201) and body.get("success"):
                rec = body["data"]
                out["posted"] = True
                out["accounting_id"] = rec["accounting_id"]
                out["state"] = "posted"
                record_posting(conn, content_key=key,
                               file=request.file,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=rec["accounting_id"], status="posted",
                               http_status=status, payload=payload, response=body,
                               commit=False)
            elif status == 409:
                out["state"] = "conflict"
                out["error"] = body.get("error")
                record_posting(conn, content_key=key,
                               file=request.file,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=(body.get("error") or {}).get("details", {})
                                                    .get("accounting_id"),
                               status="rejected_duplicate", http_status=status,
                               payload=payload, response=body, commit=False)
            else:
                out["state"] = "failed"
                out["error"] = body.get("error")
                record_posting(conn, content_key=key,
                               file=request.file,
                               partner_code=payload["partner_code"],
                               invoice_number=payload["invoice_number"],
                               accounting_id=None, status="rejected_other",
                               http_status=status, payload=payload, response=body,
                               commit=False)

            out["review_id"] = record_review(
                conn, file=request.file, action=request.action, reviewer=reviewer,
                reason=reason, reason_code=None, original_total=original_total,
                approved_total=request.approved_total, revalidation=reval,
                posted=out["posted"], accounting_id=out["accounting_id"], commit=False)
            finish_task(conn, request.file, out["state"], reviewer, reason,
                        out["accounting_id"])
    finally:
        conn.close()
    return out


def ensure_queued(file: str, db_path: str | Path | None = None) -> dict:
    conn = connect(db_path)
    try:
        return ensure_task(conn, file)
    finally:
        conn.close()

