"""Minimal review UI: server-rendered pages, vanilla JS, no build step.

The UI shows what the pipeline decided and lets a human record one of three
outcomes. It is a *registration* surface only: approving an invoice registers the
verified amounts in the accounting system and does nothing about payment details.

Every action goes through `app.review`, which claims the task inside a write
transaction, so a double click or two simultaneous requests can post at most once.
`UI_DRY_RUN=1` (the default) runs the same validations and writes the same audit
row, but never calls POST /invoices.
"""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates

from .config import ROOT, settings
from .partners import fetch_partners, match_partner
from .review import (MIN_REASON_CHARS, REJECT_CODES, ReviewError, ReviewRequest,
                     decide_review, recheck_document, resolve_uncertain_posting,
                     save_review_draft)
from .state import (all_postings, connect, ensure_task, get_draft, get_posting,
                    get_task, reviews_for)
from .validate import registered_invoices

INVOICE_DIR = ROOT / "take-home" / "invoices"
templates = Jinja2Templates(directory=str(ROOT / "templates"))
# Readable Japanese in the JSON detail blocks; autoescape still applies.
templates.env.filters["pretty"] = lambda v: json.dumps(v, ensure_ascii=False, indent=1)

app = FastAPI(title="Invoice review")


def dry_run_enabled() -> bool:
    return os.environ.get("UI_DRY_RUN", "1") not in ("0", "false", "False", "")


# --------------------------------------------------------------------- data
def _conn():
    return connect()


def queue_rows() -> list[dict]:
    conn = _conn()
    try:
        docs = [dict(r) for r in conn.execute(
            """SELECT d.file, d.invoice_number, d.partner_code, d.total_amount, d.state,
                      d.reasons, d.decision_json, d.result_json, t.state AS task_state,
                      t.reviewer AS task_reviewer, t.updated_at AS task_at,
                      t.accounting_id AS task_accounting_id,
                      (SELECT p.status FROM postings p WHERE p.file = d.file
                       ORDER BY p.posted_at DESC LIMIT 1) AS posting_status
               FROM documents d LEFT JOIN review_tasks t ON t.file = d.file
               ORDER BY d.file""")]
    finally:
        conn.close()

    rows = []
    for d in docs:
        decision = json.loads(d["decision_json"])
        gate = decision["state"]
        task_state = d["task_state"]
        rows.append({
            "file": d["file"],
            "invoice_number": d["invoice_number"],
            "partner_code": d["partner_code"],
            "total_amount": d["total_amount"],
            "state": gate,
            "reasons": json.loads(d["reasons"]),
            "task_state": task_state,
            "task_reviewer": d["task_reviewer"],
            "task_at": d["task_at"],
            "accounting_id": d["task_accounting_id"],
            "posting_status": d["posting_status"],
            "actionable": gate == "needs_review",
            "show_task": gate == "needs_review" or bool(task_state and task_state != "pending"),
        })
    order = lambda r: 0 if (r["actionable"] and r["task_state"] in (None, "pending")) else 1
    rows.sort(key=lambda r: (order(r), r["file"]))
    return rows


def load_document(file: str) -> dict:
    if "/" in file or "\\" in file or file.startswith("."):
        raise HTTPException(400, "bad file name")
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM documents WHERE file = ?", (file,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, f"unknown document {file}")
    row = dict(row)
    if not row.get("result_json"):
        raise HTTPException(409, "no stored extraction for this document; run `batch` first")
    result = json.loads(row["result_json"])
    return {"row": row, "result": result,
            "decision": json.loads(row["decision_json"])}


def _task(file: str, gate_state: str) -> dict:
    """Task rows exist only for documents a human can decide.

    Auto-posted, duplicate and blocked documents get no task row: calling them
    "pending review" in the queue would misrepresent the pipeline's decision.
    """
    conn = _conn()
    try:
        if gate_state == "needs_review":
            return ensure_task(conn, file)
        return get_task(conn, file) or {"file": file, "state": "not_applicable",
                                        "reviewer": None, "reason": None,
                                        "accounting_id": None, "updated_at": None}
    finally:
        conn.close()


def _audit(file: str) -> tuple[list[dict], dict | None]:
    conn = _conn()
    try:
        return reviews_for(conn, file), get_draft(conn, file)
    finally:
        conn.close()


def _api_vs_local() -> dict:
    try:
        api = registered_invoices()
        api_count = len(api)
    except Exception as exc:                      # noqa: BLE001 - shown, not raised
        api, api_count = [], None
    conn = _conn()
    try:
        local = [p for p in all_postings(conn) if p["status"] == "posted"]
    finally:
        conn.close()
    return {"api_count": api_count, "local_count": len(local),
            "divergence": api_count is not None and api_count != len(local)}


def _master() -> list[dict]:
    try:
        return fetch_partners()
    except Exception:                             # noqa: BLE001
        return []


def _checks(result: dict) -> list[dict]:
    out = []
    for c in result["checks"]:
        status = c["status"]
        if status == "pass":
            continue
        out.append({"name": c["name"], "status": status, "detail": c["detail"]})
    return out


# ------------------------------------------------------------------- routes
@app.get("/", response_class=HTMLResponse)
def queue(request: Request, msg: str | None = None):
    rows = queue_rows()
    conn = _conn()
    try:
        decisions = conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
        rehearsals = conn.execute("SELECT COUNT(*) FROM reviews WHERE dry_run = 1").fetchone()[0]
    finally:
        conn.close()
    counts = {
        "needs_review": sum(1 for r in rows if r["state"] == "needs_review"),
        "blocked": sum(1 for r in rows if r["state"] == "blocked"),
        "duplicate": sum(1 for r in rows if r["state"] == "duplicate"),
        "posted": sum(1 for r in rows if r["task_state"] == "posted"),
        "decisions": decisions,
        "rehearsals": rehearsals,
        "pending": sum(1 for r in rows
                       if r["actionable"] and r["task_state"] in (None, "pending")),
    }
    return templates.TemplateResponse(request, "queue.html", {
        "rows": rows, "counts": counts, "state": _api_vs_local(),
        "dry_run": dry_run_enabled(), "msg": msg,
    })


@app.get("/d/{file}", response_class=HTMLResponse)
def detail(request: Request, file: str, msg: str | None = None, error: str | None = None):
    doc = load_document(file)
    task = _task(file, doc["decision"]["state"])
    reviews, draft = _audit(file)
    prefill = False
    if draft is None:
        # After a rehearsal, put the rehearsed values back in the form: the
        # operator can see exactly what was exercised before posting for real.
        last = next((r for r in reversed(reviews)
                     if r["dry_run"] and r["action"] == "approve_corrected_amount"), None)
        if last and task["state"] == "pending":
            draft = {"reviewer": last["reviewer"], "reason": last["reason"],
                     "approved_total": last["approved_total"],
                     "updated_at": last["created_at"]}
            prefill = True
    result = doc["result"]
    ex = result["extraction"]
    partner_printed = (ex.get("partner") or {}).get("printed_name", "")
    reg_no = (ex.get("partner") or {}).get("registration_no", "")
    master = _master()
    in_master = bool(reg_no or partner_printed) and match_partner(
        partner_printed, reg_no, master).partner is not None

    rows = queue_rows()
    idx = next((i for i, r in enumerate(rows) if r["file"] == file), 0)
    prev_file = rows[idx - 1]["file"] if idx > 0 else None
    next_file = rows[idx + 1]["file"] if idx + 1 < len(rows) else None

    conn = _conn()
    try:
        prow = get_posting(conn, doc["result"].get("content_key"))
        if prow is None or prow.get("file") != file:
            latest = conn.execute(
                "SELECT * FROM postings WHERE file = ? ORDER BY posted_at DESC LIMIT 1",
                (file,)).fetchone()
            prow = dict(latest) if latest else prow
        posting = prow
    finally:
        conn.close()

    total_check = next((c for c in result["checks"] if c["name"] == "total"), None)
    return templates.TemplateResponse(request, "doc.html", {
        "file": file, "doc": doc, "ex": ex, "result": result, "task": task,
        "posting": posting,
        "reviews": reviews, "last_review": reviews[-1] if reviews else None,
        "draft": draft, "draft_is_prefill": prefill,
        "checks": _checks(result),
        "partner_printed": partner_printed, "reg_no": reg_no,
        "in_master": in_master, "master_size": len(master),
        "total_check": total_check, "state": _api_vs_local(),
        "dry_run": dry_run_enabled(), "prev_file": prev_file, "next_file": next_file,
        "msg": msg, "error": error, "min_reason": MIN_REASON_CHARS,
        "reject_codes": REJECT_CODES,
    })


def _decision_payload(result: dict, file: str, form: dict, action: str) -> ReviewRequest:
    amount = form.get("approved_total")
    amount = None if amount in (None, "") else int(str(amount).replace(",", "").strip())
    return ReviewRequest(file=file, action=action, reviewer=form.get("reviewer") or "",
                         reason=form.get("reason") or "", approved_total=amount,
                         reason_code=form.get("reason_code"))


@app.post("/d/{file}/approve")
def approve(file: str, reviewer: str = Form(""), reason: str = Form(""),
            approved_total: str = Form(""), next: str = Form("")):
    doc = load_document(file)
    if doc["decision"]["state"] != "needs_review":
        return _back(file, error=f"{doc['decision']['state']} documents cannot be approved "
                                 f"from this screen")
    try:
        req = _decision_payload(doc["result"], file,
                                {"reviewer": reviewer, "reason": reason,
                                 "approved_total": approved_total},
                                "approve_corrected_amount")
        out = decide_review(doc["result"], req, dry_run=dry_run_enabled(),
                            record_dry_run=True)
    except (ReviewError, ValueError) as exc:
        return _back(file, error=str(exc))
    if out.get("already_decided"):
        return _back(file, msg=out["note"])
    if out.get("error"):
        return _back(file, error=str(out["error"]))
    if next:
        return _next_after(file)
    if out["dry_run"]:
        target = "dry run recorded, nothing posted"
    elif out.get("posted") is True:
        target = f"posted {out['accounting_id']}"
    else:
        return _back(file, error="posting was not confirmed; nothing was reported "
                                 "as successful")
    return _back(file, msg=f"{target} (review #{out.get('review_id')})")


@app.post("/d/{file}/reject")
def reject(file: str, reviewer: str = Form(""), reason: str = Form(""),
           reason_code: str = Form(""), next: str = Form("")):
    doc = load_document(file)
    try:
        req = _decision_payload(doc["result"], file,
                                {"reviewer": reviewer, "reason": reason,
                                 "reason_code": reason_code},
                                "reject")
        out = decide_review(doc["result"], req, dry_run=True)
    except (ReviewError, ValueError) as exc:
        return _back(file, error=str(exc))
    if out.get("already_decided"):
        return _back(file, msg=out["note"])
    return _back(file, msg=f"rejected (review #{out.get('review_id')}), nothing posted")


@app.post("/d/{file}/return")
def return_to_supplier(file: str, reviewer: str = Form(""), reason: str = Form(""),
                       next: str = Form("")):
    doc = load_document(file)
    try:
        req = _decision_payload(doc["result"], file,
                                {"reviewer": reviewer, "reason": reason},
                                "return_to_supplier")
        out = decide_review(doc["result"], req, dry_run=True)
    except (ReviewError, ValueError) as exc:
        return _back(file, error=str(exc))
    if out.get("already_decided"):
        return _back(file, msg=out["note"])
    return _back(file, msg=f"returned to supplier (review #{out.get('review_id')}), "
                           f"nothing posted")


@app.post("/d/{file}/save")
def save(file: str, reviewer: str = Form(""), reason: str = Form(""),
         approved_total: str = Form("")):
    doc = load_document(file)
    try:
        amount = (None if approved_total.strip() == ""
                  else int(approved_total.replace(",", "").strip()))
    except ValueError:
        return _back(file, error="the corrected amount must be a whole number of yen")
    try:
        save_review_draft(doc["result"], file=file,
                          reviewer=reviewer.strip() or None,
                          reason=reason.strip() or None, approved_total=amount)
    except ReviewError as exc:
        return _back(file, error=str(exc))
    return _next_after(file)


@app.post("/d/{file}/recheck")
def recheck(file: str):
    doc = load_document(file)
    try:
        message = recheck_document(doc["result"], file, partners=_master())
    except ReviewError as exc:
        return _back(file, error=str(exc))
    return _back(file, msg=message)


@app.post("/d/{file}/resolve")
def resolve_uncertain(file: str):
    """Check GET /invoices for one ambiguous posting; never re-POST."""
    try:
        out = resolve_uncertain_posting(file)
    except ReviewError as exc:
        return _back(file, error=str(exc))
    if out.get("posted"):
        return _back(file, msg=out["message"])
    return _back(file, error=out["message"])


@app.get("/d/{file}/supplier.csv")
def supplier_csv(file: str):
    doc = load_document(file)
    ex = doc["result"]["extraction"]
    partner = ex.get("partner") or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["field", "value_extracted_from_invoice", "present_in_master"])
    w.writerow(["file", file, ""])
    w.writerow(["supplier_name", partner.get("printed_name", ""), "no"])
    w.writerow(["registration_no", partner.get("registration_no", ""), "no"])
    w.writerow(["invoice_number", ex.get("invoice_number", ""), ""])
    w.writerow(["issue_date", ex.get("issue_date", ""), ""])
    w.writerow(["total_amount", ex.get("total_amount", ""), ""])
    w.writerow(["partner_code", "", "no - the master assigns this, the pipeline must not"])
    body = "\ufeff" + buf.getvalue()          # BOM so Excel opens Japanese correctly
    name = f"{Path(file).stem}-supplier-details.csv"
    return StreamingResponse(iter([body]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/media/{file}")
def media(file: str):
    if "/" in file or "\\" in file or file.startswith("."):
        raise HTTPException(400, "bad file name")
    path = INVOICE_DIR / file
    if not path.is_file():
        raise HTTPException(404, "no such file")
    if path.suffix.lower() == ".pdf":
        import pymupdf
        with pymupdf.open(path) as pdf:
            pix = pdf[0].get_pixmap(dpi=150)
            return Response(pix.tobytes("png"), media_type="image/png")
    return Response(path.read_bytes(), media_type="image/jpeg")


def _back(file: str, msg: str | None = None, error: str | None = None):
    q = []
    if msg:
        q.append(f"msg={quote(str(msg))}")
    if error:
        q.append(f"error={quote(str(error))}")
    suffix = ("?" + "&".join(q)) if q else ""
    return RedirectResponse(f"/d/{quote(file)}{suffix}", status_code=303)


def _next_after(file: str):
    rows = queue_rows()
    pending = [r["file"] for r in rows
               if r["actionable"] and r["task_state"] == "pending"]
    if pending:
        return RedirectResponse(f"/d/{quote(pending[0])}", status_code=303)
    return RedirectResponse("/?msg=" + quote("nothing left in the queue"), status_code=303)


if __name__ == "__main__":                        # python -m app.web
    import uvicorn

    uvicorn.run(app, host=os.environ.get("UI_HOST", "127.0.0.1"),
                port=int(os.environ.get("UI_PORT", settings.ui_port)), log_level="warning")
