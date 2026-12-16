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
import json
from dataclasses import dataclass
from pathlib import Path

from .config import ROOT
from .partners import fetch_partners, match_partner
from .post import build_payload, submit
from .normalize import content_key as make_content_key
from .state import (claim_posting_attempt, claim_task, connect, ensure_task,
                    finish_task, get_posting, get_task, now, record_audit,
                    record_posting, record_review, tx_connection,
                    update_review_outcome, write_tx)
from .validate import (check_duplicate, check_identity, fetch_rates, reconcile,
                       registered_invoices)

VALID_ACTIONS = ("approve_corrected_amount", "return_to_supplier", "reject")
REJECT_CODES = ("amount_mismatch", "supplier_identity", "illegible",
                "duplicate_suspected", "other")
MIN_REASON_CHARS = 8
INVOICE_DIR = ROOT / "take-home" / "invoices"
REVIEW_TASK_STATES = (None, "pending")


class ReviewError(ValueError):
    pass


def invoice_input_path(file: str) -> Path:
    """Every review action must name a real file from the invoice input set."""
    if (not isinstance(file, str) or not file or Path(file).name != file
            or file.startswith(".")):
        raise ReviewError(f"{file!r} is not in the invoice input set")
    path = INVOICE_DIR / file
    if not path.is_file():
        raise ReviewError(f"{file!r} is not in the invoice input set")
    return path


def _decision_state(result: dict) -> tuple[dict, str]:
    decision = (result or {}).get("decision")
    if not isinstance(decision, dict) or not decision.get("state"):
        raise ReviewError("no gate decision is attached; refusing to act without one")
    return decision, decision["state"]


def _check_stored_decision(conn, file: str, expected_state: str) -> None:
    """If the pipeline recorded this document, its stored gate must agree."""
    row = conn.execute("SELECT decision_json FROM documents WHERE file = ?",
                       (file,)).fetchone()
    if row is None:
        return
    try:
        stored = json.loads(row["decision_json"])
    except (TypeError, ValueError) as exc:
        raise ReviewError(f"{file}: stored decision is unreadable; refusing review action") from exc
    if stored.get("state") != expected_state:
        raise ReviewError(f"{file} is {stored.get('state')!r}; only {expected_state!r} "
                          f"documents may be acted on here")
    if stored.get("auto_post") is True:
        raise ReviewError(f"{file} is marked auto_post=true; refusing a manual action")


def authorize_review_action(result: dict, file: str, *, action: str,
                            db_path: str | Path | None = None) -> None:
    """Central authorization / state-transition guard for review mutations.

    Review actions (approve, reject, return, save) only apply to an existing
    invoice input whose gate decision is `needs_review` and not auto-posted.
    The stored decision, when present, must agree with the supplied result.
    """
    invoice_input_path(file)
    decision, state = _decision_state(result)
    if state != "needs_review":
        raise ReviewError(f"{file} is {state!r}; review actions require a "
                          f"'needs_review' decision")
    if decision.get("auto_post") is True:
        raise ReviewError(f"{file} is marked auto_post=true; refusing a manual "
                          f"review action")
    conn = connect(db_path)
    try:
        _check_stored_decision(conn, file, "needs_review")
    finally:
        conn.close()


def authorize_recheck(result: dict, file: str, *,
                      db_path: str | Path | None = None) -> None:
    """Re-checking is a blocked-document operation, never a review transition."""
    invoice_input_path(file)
    decision, state = _decision_state(result)
    if state != "blocked":
        raise ReviewError(f"{file} is {state!r}; re-check is only for blocked documents")
    if decision.get("auto_post") is True:
        raise ReviewError(f"{file} is marked auto_post=true; refusing re-check")
    conn = connect(db_path)
    try:
        _check_stored_decision(conn, file, "blocked")
    finally:
        conn.close()


def auto_post_authorized(result: dict) -> bool:
    """The batch may POST without a human only for an explicit approved decision."""
    decision = (result or {}).get("decision")
    return (isinstance(decision, dict) and decision.get("state") == "approved"
            and decision.get("auto_post") is True)


def valid_accounting_id(value) -> bool:
    """An accounting id must be a non-empty string, not just any truthy value."""
    return isinstance(value, str) and bool(value.strip())


POSTING_STATUS_FOR_OUTCOME = {
    "posted": "posted",
    "conflict": "rejected_duplicate",
    "failed": "rejected_other",
    "uncertain": "uncertain",
}


def posting_status_for(outcome: str) -> str:
    try:
        return POSTING_STATUS_FOR_OUTCOME[outcome]
    except KeyError as exc:
        raise ReviewError(f"unknown posting outcome {outcome!r}") from exc


def _response_dict(body) -> dict:
    if isinstance(body, dict):
        return body
    if isinstance(body, str):
        return {"raw": body}
    try:
        return {"raw": json.dumps(body, ensure_ascii=False, default=str)}
    except (TypeError, ValueError):
        return {"raw": str(body)}


def _api_error_detail(body) -> str:
    body = _response_dict(body)
    err = body.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        message = err.get("message")
        parts = [str(v) for v in (code, message) if v]
        detail = ": ".join(parts) if parts else "API reported an error"
        if err.get("details"):
            try:
                detail += (" (details: "
                           + json.dumps(err["details"], ensure_ascii=False, default=str)
                           + ")")
            except (TypeError, ValueError):
                detail += f" (details: {err['details']!r})"
        return detail
    if isinstance(err, str) and err.strip():
        return err.strip()
    if body.get("raw"):
        return str(body["raw"]).strip() or "empty response"
    return json.dumps(body, ensure_ascii=False, default=str)


def _uncertain_outcome(message: str, *, status=None, body=None,
                       detail: str | None = None) -> dict:
    return {
        "outcome": "uncertain", "state": "uncertain", "posted": False,
        "http_status": status, "accounting_id": None,
        "response": _response_dict(body if body is not None else {
            "success": False, "data": None,
            "error": {"code": "UNCERTAIN_OUTCOME", "message": message,
                      "details": {}},
        }),
        "error": message, "outcome_detail": detail or message,
    }


def submit_outcome(payload: dict, submit_fn=None) -> dict:
    """Call submit once and classify the result.

    Shared by batch and human review. Only an explicit 2xx success with a
    valid non-empty string accounting id is `posted`. 409 is a confirmed
    conflict, other 4xx (except 408) are confirmed rejections. 5xx, 408,
    malformed responses and network exceptions may have happened after the API
    persisted the invoice, so they are `uncertain`; this function never retries
    and never reports them as posted.
    """
    try:
        status, body = (submit if submit_fn is None else submit_fn)(payload)
    except Exception as exc:                     # network failure / timeout
        detail = f"{type(exc).__name__}: {exc}".strip().rstrip(":")
        response = {"success": False, "data": None,
                    "error": {"code": type(exc).__name__,
                              "message": str(exc) or type(exc).__name__,
                              "details": {}}}
        return _uncertain_outcome(
            f"API request failed or timed out ({detail}); the outcome is uncertain "
            f"and was not retried. Check the accounting API before taking further action.",
            body=response, detail=detail)

    if not isinstance(status, int) or isinstance(status, bool):
        return _uncertain_outcome(
            f"API returned an unexpected status {status!r}; the outcome is uncertain "
            f"and was not retried. Check the accounting API before taking further action.",
            body=body)

    response = _response_dict(body)
    if status in (200, 201):
        if isinstance(body, dict) and body.get("success") is True:
            data = body.get("data")
            raw_id = data.get("accounting_id") if isinstance(data, dict) else None
            if valid_accounting_id(raw_id):
                accounting_id = raw_id.strip()
                return {
                    "outcome": "posted", "state": "posted", "posted": True,
                    "http_status": status, "accounting_id": accounting_id,
                    "response": response, "error": None,
                    "outcome_detail": f"HTTP {status}: posted as {accounting_id}",
                }
        return _uncertain_outcome(
            f"API returned HTTP {status} without a confirmed accounting record; the "
            f"outcome is uncertain and was not retried. Check the accounting API "
            f"before taking further action.",
            status=status, body=body,
            detail=f"HTTP {status} malformed/uncertain success response")

    if status == 409:
        detail = _api_error_detail(body)
        err = body.get("error") if isinstance(body, dict) else {}
        details = err.get("details") if isinstance(err, dict) else {}
        raw_id = details.get("accounting_id") if isinstance(details, dict) else None
        accounting_id = raw_id.strip() if valid_accounting_id(raw_id) else None
        message = (f"API refused the posting as a duplicate (HTTP 409): {detail}. "
                   f"Nothing was posted by this attempt.")
        if accounting_id:
            message += f" Existing accounting id: {accounting_id}."
        return {
            "outcome": "conflict", "state": "conflict", "posted": False,
            "http_status": status, "accounting_id": accounting_id,
            "response": response, "error": message, "outcome_detail": message,
        }

    if 400 <= status < 500 and status != 408:
        detail = _api_error_detail(body)
        message = (f"API rejected the invoice (HTTP {status}): {detail}. "
                   f"Nothing was posted.")
        return {
            "outcome": "failed", "state": "failed", "posted": False,
            "http_status": status, "accounting_id": None,
            "response": response, "error": message, "outcome_detail": message,
        }

    detail = _api_error_detail(body)
    message = (f"API returned HTTP {status}: {detail}; the outcome is uncertain and "
               f"was not retried. Check the accounting API before taking further action.")
    return _uncertain_outcome(message, status=status, body=body,
                              detail=f"HTTP {status}: {detail}")


def _release_claim(db_path: str | Path | None, file: str) -> None:
    """Return an unposted approval work item to pending after a pre-POST error."""
    conn = tx_connection(db_path)
    try:
        with write_tx(conn):
            task = get_task(conn, file)
            if task and task.get("state") == "approving":
                finish_task(conn, file, "pending", task.get("reviewer"),
                            "not posted: pre-submit failure", None)
    finally:
        conn.close()


def _prior_matches_effective_payload(prior: dict, payload: dict) -> bool:
    """True only if an existing posted row is the same exact effective payload."""
    try:
        prior_payload = json.loads(prior.get("payload") or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(prior_payload, dict):
        return False
    return all(prior_payload.get(k) == payload.get(k) for k in
               ("partner_code", "invoice_number", "issue_date", "total_amount"))


def _attempt_from_document(conn, file: str, result: dict) -> dict:
    """Rebuild a posting-attempt identity for an orphaned `approving` task.

    New crashes always leave a pre-POST `postings` row. This fallback recovers
    tasks left `approving` without one by older code: the stored extraction
    supplies partner, invoice number and issue date, and the best recorded
    approved total comes from the review draft / latest review (falling back to
    the extracted printed total when there is no recorded correction).
    """
    ex = result.get("extraction") or {}
    match = result.get("partner_match") or {}
    partner_code = match.get("partner_code")
    if not partner_code:
        row = conn.execute("SELECT partner_code FROM documents WHERE file = ?",
                           (file,)).fetchone()
        partner_code = row["partner_code"] if row else None
    invoice_number = ex.get("invoice_number")
    issue_date = ex.get("issue_date")
    approved_total = None
    task = conn.execute("SELECT approved_total FROM review_tasks WHERE file = ?",
                        (file,)).fetchone()
    if task is not None and task["approved_total"] is not None:
        approved_total = int(task["approved_total"])
    if approved_total is None:
        draft = conn.execute("SELECT approved_total FROM review_drafts WHERE file = ?",
                             (file,)).fetchone()
        if draft is not None and draft["approved_total"] is not None:
            approved_total = int(draft["approved_total"])
    if approved_total is None:
        prior = conn.execute(
            "SELECT approved_total FROM reviews WHERE file = ? "
            "AND approved_total IS NOT NULL ORDER BY id DESC LIMIT 1",
            (file,)).fetchone()
        if prior is not None:
            approved_total = int(prior["approved_total"])
    if approved_total is None:
        approved_total = ex.get("total_amount")
    try:
        payload, _ = build_payload(result, total_override=approved_total)
    except Exception:                              # noqa: BLE001 - fallback identity only
        payload = {
            "partner_code": partner_code, "invoice_number": invoice_number,
            "issue_date": issue_date, "total_amount": approved_total,
        }
    key = result.get("content_key") or make_content_key(
        partner_code, invoice_number, issue_date, approved_total)
    return {
        "content_key": key, "file": file, "partner_code": partner_code,
        "invoice_number": invoice_number,
        "payload": json.dumps(payload, ensure_ascii=False),
        "status": "uncertain", "accounting_id": None, "response": None,
        "posted_at": None,
    }


def resolve_uncertain_posting(file: str, *, db_path: str | Path | None = None,
                              registered: list[dict] | None = None) -> dict:
    """Reconcile an ambiguous posting against GET /invoices without re-POSTing.

    Works for both human-review outcomes (`uncertain`/`approving` task) and
    batch-origin `uncertain` postings (which have no review task). If the API
    already holds the exact invoice (partner, invoice number, issue date and
    effective total) with a valid accounting id, record that confirmed success
    locally. Otherwise leave it unresolved and do not retry; a blind retry
    could double-register an invoice the API accepted before the response was
    lost.
    """
    invoice_input_path(file)
    conn = connect(db_path)
    try:
        task = get_task(conn, file)
        if task is not None and task.get("state") not in ("uncertain", "approving"):
            raise ReviewError(f"{file} is {task.get('state')!r}; only an uncertain "
                              f"posting outcome can be reconciled")
        row = conn.execute("SELECT result_json FROM documents WHERE file = ?",
                           (file,)).fetchone()
        result = None
        if row is not None and row["result_json"]:
            try:
                result = json.loads(row["result_json"])
            except (TypeError, ValueError) as exc:
                raise ReviewError(f"{file} has no stored result to reconcile") from exc
        if task is not None:
            if result is None:
                raise ReviewError(f"{file} has no stored result to reconcile")
            authorize_review_action(result, file, action="resolve", db_path=db_path)
        else:
            if result is None or not auto_post_authorized(result):
                raise ReviewError(f"{file} has no authorized posting attempt "
                                  f"to reconcile")
        key = result.get("content_key") if isinstance(result, dict) else None
        posting = get_posting(conn, key) if key else None
        if posting is not None and task is None and posting.get("file") != file:
            posting = None
        if posting is None:
            prior = conn.execute(
                "SELECT * FROM postings WHERE file = ? ORDER BY posted_at DESC LIMIT 1",
                (file,)).fetchone()
            posting = dict(prior) if prior else None
        if posting is None:
            if task is None or task.get("state") != "approving":
                raise ReviewError(f"{file} has no posting attempt to reconcile")
            posting = _attempt_from_document(conn, file, result)
        if posting.get("status") not in ("uncertain", "posted"):
            raise ReviewError(f"{file} posting is {posting.get('status')!r}; refusing "
                              f"to reconcile it as uncertain")
        if task is None and posting.get("status") == "posted":
            posted_id = posting.get("accounting_id")
            if not valid_accounting_id(posted_id):
                raise ReviewError(f"{file} posting is marked posted without a valid "
                                  f"accounting_id; refusing to reconcile")
            return {
                "file": file, "resolved": True, "state": "posted", "posted": True,
                "accounting_id": posted_id, "reposted": False,
                "message": (f"{file} is already confirmed posted as {posted_id}. "
                            f"Nothing was re-posted."),
            }
    finally:
        conn.close()

    try:
        api_records = (registered_invoices() if registered is None else registered)
    except Exception as exc:
        raise ReviewError(f"could not check the accounting API to reconcile {file}: "
                          f"{type(exc).__name__}: {exc}") from exc

    try:
        payload = json.loads(posting["payload"])
    except (TypeError, ValueError) as exc:
        raise ReviewError(f"{file} posting payload is unreadable; cannot reconcile") from exc
    wanted = (posting.get("partner_code"), posting.get("invoice_number"),
              payload.get("issue_date"), payload.get("total_amount"))
    matches = []
    for record in api_records or []:
        if not isinstance(record, dict):
            continue
        got = (record.get("partner_code"), record.get("invoice_number"),
               record.get("issue_date"), record.get("total_amount"))
        if got == wanted:
            matches.append(record)

    if not matches:
        return {
            "file": file, "resolved": False, "state": "uncertain", "posted": False,
            "accounting_id": None, "reposted": False,
            "message": (f"{file} remains uncertain: the accounting API has no matching "
                        f"registration. Nothing was re-posted; resolve manually before "
                        f"any retry."),
        }
    if len(matches) > 1:
        return {
            "file": file, "resolved": False, "state": "uncertain", "posted": False,
            "accounting_id": None, "reposted": False,
            "message": (f"{file} remains uncertain: the accounting API has "
                        f"{len(matches)} matching records. Nothing was re-posted."),
        }
    match = matches[0]
    raw_accounting_id = match.get("accounting_id")
    if not valid_accounting_id(raw_accounting_id):
        return {
            "file": file, "resolved": False, "state": "uncertain", "posted": False,
            "accounting_id": None, "reposted": False,
            "message": (f"{file} remains uncertain: the matching API record has no valid "
                        f"accounting_id. Nothing was re-posted."),
        }
    accounting_id = raw_accounting_id.strip()

    conn = tx_connection(db_path)
    try:
        with write_tx(conn):
            current_task = get_task(conn, file)
            if current_task is None and task is not None:
                raise ReviewError(f"{file} changed state while reconciling; nothing "
                                  f"was updated")
            if current_task is not None:
                state_now = current_task.get("state")
                if state_now not in ("uncertain", "approving"):
                    if state_now == "posted":
                        return {
                            "file": file, "resolved": True, "state": "posted",
                            "posted": True, "accounting_id": current_task.get("accounting_id"),
                            "reposted": False,
                            "message": (f"{file} is already confirmed posted as "
                                        f"{current_task.get('accounting_id')}."),
                        }
                    raise ReviewError(f"{file} changed state while reconciling; nothing "
                                      f"was updated")
            previous_response = posting.get("response")
            try:
                previous_response = (json.loads(previous_response)
                                     if previous_response else None)
            except (TypeError, ValueError):
                pass
            reconciled_response = {
                "reconciled": True, "source": "GET /invoices",
                "accounting_id": accounting_id, "api_record": match,
                "previous_response": previous_response,
            }
            existing_posting = conn.execute(
                "SELECT 1 FROM postings WHERE content_key = ?",
                (posting["content_key"],)).fetchone()
            if existing_posting is not None:
                conn.execute(
                    "UPDATE postings SET status = 'posted', accounting_id = ?, response = ?, "
                    "posted_at = ? WHERE content_key = ?",
                    (accounting_id,
                     json.dumps(reconciled_response, ensure_ascii=False, default=str),
                     now(), posting["content_key"]))
            else:
                record_posting(
                    conn, content_key=posting["content_key"], file=file,
                    partner_code=posting["partner_code"],
                    invoice_number=posting["invoice_number"],
                    accounting_id=accounting_id, status="posted", http_status=None,
                    payload=payload, response=reconciled_response, commit=False)
            if current_task is not None:
                conn.execute(
                    "UPDATE review_tasks SET state = 'posted', accounting_id = ?, "
                    "updated_at = ? WHERE file = ?", (accounting_id, now(), file))
            review = conn.execute(
                "SELECT id, outcome, outcome_detail FROM reviews WHERE file = ? "
                "ORDER BY id DESC LIMIT 1", (file,)).fetchone()
            if review is not None and review["outcome"] == "uncertain":
                prior_detail = review["outcome_detail"] or ""
                detail = ((prior_detail + "; ") if prior_detail else "")
                detail += (f"reconciled: API record {accounting_id} found by GET /invoices; "
                           f"no re-POST")
                conn.execute(
                    "UPDATE reviews SET outcome = 'posted', posted = 1, accounting_id = ?, "
                    "outcome_detail = ? WHERE id = ?",
                    (accounting_id, detail, review["id"]))
            record_audit(conn, "resolve_uncertain", json.dumps({
                "file": file, "accounting_id": accounting_id,
                "method": "GET /invoices", "reposted": False,
            }, ensure_ascii=False), commit=False)
    finally:
        conn.close()
    return {
        "file": file, "resolved": True, "state": "posted", "posted": True,
        "accounting_id": accounting_id, "reposted": False,
        "message": (f"API already holds this invoice as {accounting_id}; local audit "
                    f"trail marked posted. Nothing was re-posted."),
    }


def save_review_draft(result: dict, *, file: str, reviewer: str | None,
                      reason: str | None, approved_total: int | None,
                      db_path: str | Path | None = None) -> dict:
    authorize_review_action(result, file, action="save", db_path=db_path)
    conn = tx_connection(db_path)
    try:
        with write_tx(conn):
            task = get_task(conn, file)
            if task is not None and task.get("state") not in REVIEW_TASK_STATES:
                raise ReviewError(f"already handled: {task.get('state')} by "
                                  f"{task.get('reviewer')} at {task.get('updated_at')}")
            conn.execute(
                """INSERT INTO review_drafts (file, reviewer, reason, approved_total,
                                              updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(file) DO UPDATE SET
                     reviewer=excluded.reviewer, reason=excluded.reason,
                     approved_total=excluded.approved_total,
                     updated_at=excluded.updated_at""",
                (file, reviewer, reason, approved_total, now()))
            conn.execute(
                "INSERT INTO review_tasks (file, state, updated_at) VALUES (?, 'pending', ?) "
                "ON CONFLICT(file) DO NOTHING", (file, now()))
    finally:
        conn.close()
    return {"file": file, "saved": True, "state": "pending"}


def recheck_document(result: dict, file: str, *,
                     db_path: str | Path | None = None,
                     partners: list[dict] | None = None) -> str:
    authorize_recheck(result, file, db_path=db_path)
    ex = result.get("extraction") or {}
    partner_info = ex.get("partner") or {}
    master = fetch_partners() if partners is None else partners
    partner = match_partner(partner_info.get("printed_name", ""),
                            partner_info.get("registration_no", ""), master)
    if partner.partner is None:
        raise ReviewError("the supplier is still not in the accounting master; "
                          "nothing was changed")
    return (f"supplier now matches {partner.partner['partner_code']}; "
            f"re-run the batch to re-decide this document")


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

    authorize_review_action(result, request.file, action=request.action,
                            db_path=db_path)

    doc = result["extraction"]
    original_total = doc.get("total_amount")
    out = {"file": request.file, "action": request.action, "reviewer": reviewer,
           "reason": reason, "reason_code": request.reason_code,
           "original_total": original_total,
           "approved_total": request.approved_total, "dry_run": dry_run,
           "posted": False, "accounting_id": None, "already_decided": False}

    # --- reject and return_to_supplier decide nothing about money -------------
    if request.action in ("reject", "return_to_supplier"):
        conn = tx_connection(db_path)
        try:
            with write_tx(conn):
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

    # Claim the task in a short committed transaction, then call the API
    # outside that transaction. A crash during the POST therefore leaves the
    # task `approving` (ambiguous), never `pending` as if nothing was sent.
    conn = tx_connection(db_path)
    try:
        with write_tx(conn):
            claimed = claim_task(conn, request.file, reviewer)
    finally:
        conn.close()
    if not claimed:
        conn = connect(db_path)
        try:
            return _already_decided(conn, request.file, out)
        finally:
            conn.close()

    try:
        reval = _revalidate(doc, request.approved_total)
    except Exception:
        _release_claim(db_path, request.file)
        raise
    out["revalidation"] = reval

    if not reval["ok"]:
        # release the claim: nothing was posted, the operator may fix and retry
        conn = tx_connection(db_path)
        try:
            with write_tx(conn):
                finish_task(conn, request.file, "pending", reviewer,
                            "revalidation failed", None)
        finally:
            conn.close()
        out["state"] = "pending"
        out["error"] = f"revalidation failed: {reval['failures']}"
        return out

    key = result.get("content_key") or make_content_key(
        result.get("partner_match", {}).get("partner_code"),
        doc.get("invoice_number"), doc.get("issue_date"), doc.get("total_amount"))
    try:
        payload, notes = build_payload(result, total_override=request.approved_total)
    except Exception:
        _release_claim(db_path, request.file)
        raise
    out["payload"] = payload
    out["payload_notes"] = notes

    if dry_run:
        conn = tx_connection(db_path)
        try:
            with write_tx(conn):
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
        finally:
            conn.close()
        out["state"] = "pending"
        out["note"] = ("dry run: revalidation passed, nothing posted, task left pending"
                       + (", audit row written with dry_run=1" if record_dry_run else
                          ", no audit row written"))
        return out

    if request.action != "approve_corrected_amount":
        _release_claim(db_path, request.file)
        raise ReviewError("only an explicit approve_corrected_amount "
                          "decision may post an invoice")

    # Persist the attempt identity and the human audit context before the POST.
    # The shared content_key claim serializes batch and review attempts, and a
    # crash after API acceptance leaves the task `approving` with an `uncertain`
    # posting row plus a pre-POST `reviews` row carrying reviewer/reason/total,
    # so GET /invoices reconciliation can confirm what happened without
    # re-posting and without losing the audit trail.
    claimed = False
    blocked_prior = None
    try:
        conn = tx_connection(db_path)
        try:
            with write_tx(conn):
                claimed, prior = claim_posting_attempt(
                    conn, content_key=key, file=request.file,
                    partner_code=payload["partner_code"],
                    invoice_number=payload["invoice_number"],
                    payload=payload, commit=False)
                if not claimed:
                    blocked_prior = prior
                    if (prior.get("status") == "posted"
                            and valid_accounting_id(prior.get("accounting_id"))
                            and _prior_matches_effective_payload(prior, payload)):
                        blocked_state = "posted"
                        blocked_outcome = "posted"
                        blocked_detail = ("already posted locally with the same effective "
                                          "payload; not re-posted")
                        blocked_posted = True
                        blocked_id = prior.get("accounting_id")
                    elif prior.get("status") == "uncertain":
                        blocked_state = "uncertain"
                        blocked_outcome = "uncertain"
                        blocked_detail = ("existing uncertain posting attempt for this "
                                          "invoice; not re-posted; reconcile via GET /invoices")
                        blocked_posted = False
                        blocked_id = None
                    else:
                        blocked_state = "conflict"
                        blocked_outcome = "conflict"
                        blocked_detail = ("a different local posting record already exists "
                                          "for this invoice; not re-posted")
                        blocked_posted = False
                        blocked_id = prior.get("accounting_id")
                    finish_task(conn, request.file, blocked_state, reviewer,
                                blocked_detail, blocked_id)
                    out["review_id"] = record_review(
                        conn, file=request.file, action=request.action, reviewer=reviewer,
                        reason=reason, reason_code=None, original_total=original_total,
                        approved_total=request.approved_total, revalidation=reval,
                        posted=blocked_posted, accounting_id=blocked_id,
                        outcome=blocked_outcome, outcome_detail=blocked_detail,
                        commit=False)
                else:
                    conn.execute(
                        "UPDATE review_tasks SET approved_total = ?, reason = ?, "
                        "updated_at = ? WHERE file = ?",
                        (payload["total_amount"], reason, now(), request.file))
                    out["review_id"] = record_review(
                        conn, file=request.file, action=request.action, reviewer=reviewer,
                        reason=reason, reason_code=None, original_total=original_total,
                        approved_total=request.approved_total, revalidation=reval,
                        posted=False, accounting_id=None, outcome="uncertain",
                        outcome_detail="posting attempt in flight; outcome not yet recorded",
                        commit=False)
        finally:
            conn.close()
    except Exception:
        _release_claim(db_path, request.file)
        raise

    if not claimed:
        prior = blocked_prior or {}
        if blocked_state == "posted":
            out.update({
                "state": "posted", "outcome": "posted", "posted": True,
                "accounting_id": blocked_id,
                "outcome_detail": "already posted locally; not re-posted",
                "note": f"already posted as {blocked_id}; nothing re-posted",
            })
            return out
        out.update({
            "http_status": None, "state": blocked_state, "outcome": blocked_outcome,
            "outcome_detail": blocked_detail, "posted": blocked_posted,
            "accounting_id": blocked_id,
        })
        if blocked_state == "uncertain":
            out["error"] = ("an earlier posting attempt for this invoice is uncertain; "
                            "not re-posted. Reconcile via GET /invoices before any retry.")
        else:
            out["error"] = ("a different local posting record already exists for this "
                            "invoice; refusing to re-post")
        return out

    posted_outcome = submit_outcome(payload)
    outcome = posted_outcome["outcome"]
    task_state = posted_outcome["state"]
    posting_status = posting_status_for(outcome)
    out.update({
        "http_status": posted_outcome["http_status"],
        "state": task_state,
        "outcome": outcome,
        "outcome_detail": posted_outcome.get("outcome_detail"),
        "posted": posted_outcome["posted"],
        "accounting_id": posted_outcome["accounting_id"],
    })
    if posted_outcome.get("error"):
        out["error"] = posted_outcome["error"]

    conn = tx_connection(db_path)
    try:
        with write_tx(conn):
            record_posting(
                conn, content_key=key, file=request.file,
                partner_code=payload["partner_code"],
                invoice_number=payload["invoice_number"],
                accounting_id=posted_outcome["accounting_id"],
                status=posting_status, http_status=posted_outcome["http_status"],
                payload=payload, response=posted_outcome["response"], commit=False)
            update_review_outcome(
                conn, review_id=out["review_id"],
                posted=posted_outcome["posted"],
                accounting_id=posted_outcome["accounting_id"],
                outcome=outcome,
                outcome_detail=posted_outcome.get("outcome_detail"),
                commit=False)
            finish_task(conn, request.file, task_state, reviewer, reason,
                        posted_outcome["accounting_id"])
    finally:
        conn.close()
    return out


def ensure_queued(file: str, db_path: str | Path | None = None) -> dict:
    conn = connect(db_path)
    try:
        return ensure_task(conn, file)
    finally:
        conn.close()

