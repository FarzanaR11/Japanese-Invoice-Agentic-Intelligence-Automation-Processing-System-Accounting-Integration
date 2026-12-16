"""Review UI tests. No real API, no model calls: the vision responses come from
the committed cache and the accounting API is stubbed at the `submit` boundary.

The two "prove the real write path" tests post 08 and 09 against a stub API, so
the operational demo can run in dry-run mode without touching the books.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
import httpx
from fastapi.testclient import TestClient

from app import review as review_mod
from app import state as state_mod
from app import web as web_mod
from app.config import ROOT
from app.pipeline import analyse_file
from app.state import record_document

INVOICES = ROOT / "take-home" / "invoices"
RATES = {"T10": 0.10, "T08": 0.08}

# The accounting master, copied from GET /partners so the fixture matches the API.
PARTNERS = [
    {"partner_code": "P-1001", "name": "株式会社山田製作所",
     "aliases": ["ヤマダ製作所", "山田製作所"], "registration_no": "T1010001000101"},
    {"partner_code": "P-1002", "name": "有限会社佐藤商店",
     "aliases": ["佐藤商店"], "registration_no": "T2020002000202"},
    {"partner_code": "P-1003", "name": "東京フーズ株式会社",
     "aliases": ["東京フーズ"], "registration_no": "T3030003000303"},
    {"partner_code": "P-1004", "name": "大阪機械工業株式会社",
     "aliases": ["大阪機械", "大阪機械工業"], "registration_no": "T4040004000404"},
    {"partner_code": "P-1005", "name": "みらいITソリューションズ株式会社",
     "aliases": ["みらいIT", "みらいITソリューションズ"], "registration_no": "T5050005000505"},
]


def _offline(monkeypatch, partners=PARTNERS, registered=None):
    """Point every module at local data instead of the accounting API.

    `registered` is a list the seed can append to, so a later document sees an
    earlier one as already registered (that is how invoice 07 becomes a
    duplicate of invoice 01).
    """
    reg = registered if registered is not None else []
    for mod in (review_mod, web_mod):
        monkeypatch.setattr(mod, "fetch_partners", lambda: partners, raising=False)
        monkeypatch.setattr(mod, "fetch_rates", lambda: RATES, raising=False)
        monkeypatch.setattr(mod, "registered_invoices", lambda: reg, raising=False)
    import app.pipeline as pipeline
    monkeypatch.setattr(pipeline, "fetch_partners", lambda: partners)
    monkeypatch.setattr(pipeline, "fetch_rates", lambda: RATES)
    monkeypatch.setattr(pipeline, "registered_invoices", lambda: reg)
    return reg


def _seed(tmp_path, monkeypatch, files=("invoice_08.jpg", "invoice_09.pdf",
                                        "invoice_10.jpg", "invoice_07.jpg"),
          duplicate_of_01=True):
    db = tmp_path / "ui.db"
    monkeypatch.setattr(state_mod, "DB_PATH", db)
    registered = _offline(monkeypatch)
    conn = state_mod.connect(db)
    if duplicate_of_01:
        base = analyse_file(INVOICES / "invoice_01.pdf")
        ex1 = base["extraction"]
        registered.append({"accounting_id": "ACC-0001",
                           "partner_code": base["partner_match"]["partner_code"],
                           "invoice_number": ex1["invoice_number"],
                           "issue_date": ex1["issue_date"],
                           "total_amount": ex1["total_amount"]})
    for name in files:
        path = INVOICES / name
        result = analyse_file(path)
        ex = result["extraction"]
        record_document(
            conn, file=name, file_sha256="x" * 64,
            partner_code=result["partner_match"]["partner_code"],
            invoice_number=ex["invoice_number"], issue_date=ex["issue_date"],
            total_amount=ex["total_amount"], content_key=result["content_key"],
            extraction_method=ex["extraction_method"],
            state=result["decision"]["state"], reasons=result["decision"]["reasons"],
            decision=result["decision"], result=result)
    conn.close()
    return db


@pytest.fixture
def client(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    monkeypatch.setenv("UI_DRY_RUN", "1")
    return TestClient(web_mod.app)


def _posts(monkeypatch, calls):
    def fake_submit(payload):
        calls.append(payload)
        return 201, {"success": True, "data": {"accounting_id": "ACC-9001",
                                               "total_amount": payload["total_amount"]},
                     "error": None}
    monkeypatch.setattr(review_mod, "submit", fake_submit)


# --------------------------------------------------------------------- pages
def test_queue_lists_the_four_documents_with_their_gate_decisions(client):
    body = client.get("/").text
    for name in ("invoice_07.jpg", "invoice_08.jpg", "invoice_09.pdf", "invoice_10.jpg"):
        assert name in body
    assert "needs_review" in body and "blocked" in body and "duplicate" in body
    assert "separate steps" in body          # registration vs payment authorisation


def test_blocked_document_offers_no_approval_path(client):
    body = client.get("/d/invoice_10.jpg").text
    assert 'id="approve-form"' not in body
    assert "/approve" not in body
    assert "supplier not in the accounting master" in body
    assert "supplier.csv" in body
    assert "disabled" in body                # re-check, until the master really has the supplier


def test_blocked_document_cannot_be_approved_even_by_posting_the_url(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    body = client.post("/d/invoice_10.jpg/approve",
                       data={"reviewer": "ops", "reason": "please just post it"}).text
    assert calls == []
    assert "cannot be approved" in body


def test_duplicate_document_is_read_only(client):
    body = client.get("/d/invoice_07.jpg").text
    assert 'id="approve-form"' not in body
    assert "Duplicate" in body
    assert "content key" in body


def test_bank_change_page_states_what_approval_does_not_do(client):
    body = client.get("/d/invoice_08.jpg").text
    assert "does not" in body and "payment details" in body
    assert "registration of the verified amounts only" in body
    assert 'type="checkbox"' not in body      # a tick alone must not enable posting
    assert "1234567" in body                  # shown as evidence, verbatim
    assert 'name="account' not in body and "input" not in body.split("1234567")[0][-200:]


def test_hotkeys_are_disabled_while_typing(client):
    body = client.get("/d/invoice_09.pdf").text
    assert 'e.key' in body and "editable(e.target)" in body
    assert 't === "input" || t === "textarea" || t === "select"' in body


def test_csv_export_carries_the_missing_master_fields(client):
    r = client.get("/d/invoice_10.jpg/supplier.csv")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    text = r.text
    assert "新星ロジスティクス株式会社" in text
    assert "T9090009000909" in text
    assert "partner_code" in text


def test_recheck_refuses_while_the_master_has_not_changed(client):
    body = client.post("/d/invoice_10.jpg/recheck").text
    assert "still not in the accounting master" in body


def test_recheck_works_once_the_master_contains_the_supplier(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    extended = PARTNERS + [{"partner_code": "P-1006", "name": "新星ロジスティクス株式会社",
                            "aliases": [], "registration_no": "T9090009000909"}]
    _offline(monkeypatch, extended)
    body = TestClient(web_mod.app).post("/d/invoice_10.jpg/recheck").text
    assert "now matches P-1006" in body


# ------------------------------------------------------------------- actions
def test_approve_dry_run_records_an_audit_row_and_posts_nothing(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_09.pdf/approve",
                       data={"reviewer": "reviewer@example.com",
                             "reason": "supplier confirmed 147,496; tax line supports it",
                             "approved_total": "147496"}).text
    assert calls == []                              # dry run never reaches the API
    assert "dry run recorded" in body
    assert "dry run" in body and "147,496" in body

    conn = state_mod.connect()
    row = dict(conn.execute("SELECT * FROM reviews ORDER BY id DESC LIMIT 1").fetchone())
    assert row["original_total"] == 147497 and row["approved_total"] == 147496
    assert row["posted"] == 0 and row["dry_run"] == 1
    assert row["reviewer"] == "reviewer@example.com" and row["reason"]


def test_reject_records_a_reason_code_and_posts_nothing(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_08.jpg/reject",
                       data={"reviewer": "ops", "reason": "supplier must reissue",
                             "reason_code": "illegible"}).text
    assert calls == []
    assert "rejected" in body
    conn = state_mod.connect()
    row = dict(conn.execute("SELECT * FROM reviews ORDER BY id DESC LIMIT 1").fetchone())
    assert row["action"] == "reject" and row["reason_code"] == "illegible"
    task = dict(conn.execute("SELECT * FROM review_tasks WHERE file='invoice_08.jpg'").fetchone())
    assert task["state"] == "rejected"


def test_return_to_supplier_posts_nothing_and_is_terminal(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_09.pdf/return",
                       data={"reviewer": "ops", "reason": "figures contradict, reissue needed"}).text
    assert calls == []
    assert "returned to supplier" in body
    conn = state_mod.connect()
    task = dict(conn.execute("SELECT * FROM review_tasks WHERE file='invoice_09.pdf'").fetchone())
    assert task["state"] == "returned"


def test_reason_shorter_than_the_minimum_is_refused(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_09.pdf/approve",
                       data={"reviewer": "ops", "reason": "ok", "approved_total": "147496"}).text
    assert calls == []
    assert "at least" in body
    conn = state_mod.connect()
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_money_edit_that_does_not_reconcile_is_refused(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_09.pdf/approve",
                       data={"reviewer": "ops", "reason": "rounding fix to a nicer number",
                             "approved_total": "147500"}).text
    assert calls == []
    assert "revalidation failed" in body
    conn = state_mod.connect()
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    task = dict(conn.execute("SELECT * FROM review_tasks WHERE file='invoice_09.pdf'").fetchone())
    assert task["state"] == "pending"                 # released, nothing was posted


def test_non_numeric_money_edit_is_refused(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    body = client.post("/d/invoice_09.pdf/approve",
                       data={"reviewer": "ops", "reason": "typo in the money field",
                             "approved_total": "1474o6"}).text
    assert calls == []
    assert "invalid literal" in body or "whole number" in body


def test_double_click_approval_posts_once(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    data = {"reviewer": "ops", "reason": "totals reconcile against the printed lines",
            "approved_total": "147496"}
    first = client.post("/d/invoice_09.pdf/approve", data=data).text
    second = client.post("/d/invoice_09.pdf/approve", data=data).text
    assert len(calls) == 1
    assert "posted ACC-9001" in first
    assert "already handled" in second


def test_two_simultaneous_approvals_post_once(tmp_path, monkeypatch):
    """Two threads, one file database, a slow stub API: exactly one POST."""
    db = _seed(tmp_path, monkeypatch, files=("invoice_09.pdf",), duplicate_of_01=False)
    conn = state_mod.connect(db)
    import sqlite3 as _s
    doc = dict(conn.execute("SELECT * FROM documents WHERE file='invoice_09.pdf'").fetchone())
    result = json.loads(doc["result_json"])
    conn.close()

    calls = []

    def slow_submit(payload):
        calls.append(payload)
        time.sleep(0.25)
        return 201, {"success": True, "data": {"accounting_id": "ACC-9001",
                                               "total_amount": payload["total_amount"]},
                     "error": None}

    monkeypatch.setattr(review_mod, "submit", slow_submit)
    outcomes = []

    def attempt(name):
        from app.review import ReviewRequest, decide_review
        req = ReviewRequest(file="invoice_09.pdf", action="approve_corrected_amount",
                            reviewer=name, reason="two operators clicked at the same moment",
                            approved_total=147496)
        try:
            outcomes.append(decide_review(result, req, dry_run=False, db_path=db))
        except _s.OperationalError as exc:       # would mean the lock never released
            outcomes.append({"error": str(exc)})

    threads = [threading.Thread(target=attempt, args=(f"ops{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    # The winner reports a fresh decision; the loser is told who decided it.
    assert sum(1 for o in outcomes if not o.get("already_decided") and o.get("posted")) == 1
    assert sum(1 for o in outcomes if o.get("already_decided")) == 1


# --------------------------------------------------- real write path, stub API
def test_approve_09_write_path_against_stub_api(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    body = client.post("/d/invoice_09.pdf/approve",
                       data={"reviewer": "reviewer@example.com",
                             "reason": "supplier confirmed the total is a display error",
                             "approved_total": "147496"}).text
    assert len(calls) == 1
    payload = calls[0]
    assert payload["total_amount"] == 147496 and payload["subtotal"] == 134088
    assert payload["tax_amount"] == 13408
    assert payload["partner_code"] == "P-1004"
    assert "posted ACC-9001" in body

    conn = state_mod.connect()
    row = dict(conn.execute("SELECT * FROM reviews ORDER BY id DESC LIMIT 1").fetchone())
    assert row["original_total"] == 147497 and row["approved_total"] == 147496
    assert row["posted"] == 1 and row["dry_run"] == 0
    posting = dict(conn.execute("SELECT * FROM postings ORDER BY posted_at DESC LIMIT 1").fetchone())
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-9001"


def test_approve_08_write_path_carries_no_payment_details(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    body = client.post("/d/invoice_08.jpg/approve",
                       data={"reviewer": "reviewer@example.com",
                             "reason": "bank change referred to payment team / confirmed by "
                                       "phone with supplier"}).text
    assert len(calls) == 1
    payload = calls[0]
    flat = json.dumps(payload, ensure_ascii=False)
    assert "1234567" not in flat and "変更" not in flat
    assert not any(k in payload for k in ("bank", "account", "payee"))
    assert payload["total_amount"] == 118936
    assert "posted ACC-9001" in body

    conn = state_mod.connect()
    row = dict(conn.execute("SELECT * FROM reviews ORDER BY id DESC LIMIT 1").fetchone())
    assert row["approved_total"] is None            # approved as printed
    assert row["original_total"] == 118936
    assert row["posted"] == 1
    # the annotation is still recorded as an annotation, applied=false
    result = json.loads(conn.execute(
        "SELECT result_json FROM documents WHERE file='invoice_08.jpg'").fetchone()[0])
    assert result["annotations"]["applied"] is False
    assert result["annotations"]["detected"] is True


def test_save_and_next_keeps_the_draft_and_does_not_decide(client):
    r = client.post("/d/invoice_09.pdf/save",
                    data={"reviewer": "ops", "reason": "checking with the supplier",
                          "approved_total": "147496"}, follow_redirects=False)
    assert r.status_code == 303
    conn = state_mod.connect()
    draft = dict(conn.execute("SELECT * FROM review_drafts WHERE file='invoice_09.pdf'").fetchone())
    assert draft["approved_total"] == 147496
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    task = dict(conn.execute("SELECT * FROM review_tasks WHERE file='invoice_09.pdf'").fetchone())
    assert task["state"] == "pending"

# --------------------------------------- review authorization / state gates
def _table_counts():
    conn = state_mod.connect()
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("reviews", "review_tasks", "review_drafts", "postings")}
    finally:
        conn.close()


def test_reject_auto_posted_invoice_is_refused_without_records(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, files=("invoice_01.pdf",), duplicate_of_01=False)
    calls = []
    _posts(monkeypatch, calls)
    before = _table_counts()
    body = TestClient(web_mod.app).post(
        "/d/invoice_01.pdf/reject",
        data={"reviewer": "ops", "reason": "wrong supplier identity should not apply",
              "reason_code": "other"}).text
    assert "review actions require a" in body and "approved" in body
    assert calls == []
    assert _table_counts() == before


def test_return_blocked_invoice_is_refused_without_records(client, monkeypatch):
    calls = []
    _posts(monkeypatch, calls)
    before = _table_counts()
    body = client.post(
        "/d/invoice_10.jpg/return",
        data={"reviewer": "ops", "reason": "blocked supplier cannot be returned"}).text
    assert "review actions require a" in body and "blocked" in body
    assert calls == []
    assert _table_counts() == before


def test_save_nonexistent_invoice_is_refused_without_records(client):
    before = _table_counts()
    r = client.post("/d/does_not_exist.jpg/save",
                    data={"reviewer": "ops", "reason": "crafted save path",
                          "approved_total": "100"}, follow_redirects=False)
    assert r.status_code in (303, 400, 404)
    assert _table_counts() == before


def test_save_on_ineligible_invoice_does_not_create_draft_or_task(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, files=("invoice_01.pdf", "invoice_10.jpg"),
          duplicate_of_01=False)
    before = _table_counts()
    client = TestClient(web_mod.app)
    for name in ("invoice_01.pdf", "invoice_10.jpg"):
        body = client.post(f"/d/{name}/save",
                           data={"reviewer": "ops", "reason": "crafted save",
                                 "approved_total": "100"}).text
        assert "needs_review" in body
    assert _table_counts() == before


def test_recheck_auto_posted_invoice_is_refused_and_creates_no_task(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, files=("invoice_01.pdf",), duplicate_of_01=False)
    before = _table_counts()
    body = TestClient(web_mod.app).post("/d/invoice_01.pdf/recheck").text
    assert "re-check is only for blocked documents" in body
    assert _table_counts() == before


def test_cli_apply_on_auto_posted_invoice_is_refused(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from app import cli

    db = _seed(tmp_path, monkeypatch, files=("invoice_01.pdf",), duplicate_of_01=False)
    conn = state_mod.connect(db)
    try:
        stored = conn.execute(
            "SELECT result_json FROM documents WHERE file='invoice_01.pdf'").fetchone()
    finally:
        conn.close()
    result = json.loads(stored["result_json"])
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setattr(cli, "analyse_file", lambda *a, **k: result)
    before = _table_counts()
    args = SimpleNamespace(path=str(INVOICES / "invoice_01.pdf"),
                           action="approve_corrected_amount", reviewer="ops",
                           reason="attempt to approve an auto-posted invoice",
                           amount=None, apply=True, db=str(db))
    rc = cli.cmd_review(args)
    out = capsys.readouterr().out
    assert rc == 2
    assert "needs_review" in out and "'approved'" in out
    assert calls == []
    assert _table_counts() == before


def test_valid_approval_of_08_and_09_still_posts_once_each(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, files=("invoice_08.jpg", "invoice_09.pdf"),
          duplicate_of_01=False)
    calls = []
    _posts(monkeypatch, calls)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    client = TestClient(web_mod.app)
    body8 = client.post(
        "/d/invoice_08.jpg/approve",
        data={"reviewer": "reviewer@example.com",
              "reason": "bank change referred to payment team; amounts verified",
              "approved_total": ""}).text
    body9 = client.post(
        "/d/invoice_09.pdf/approve",
        data={"reviewer": "reviewer@example.com",
              "reason": "supplier confirmed corrected total 147,496",
              "approved_total": "147496"}).text
    assert "posted ACC-9001" in body8
    assert "posted ACC-9001" in body9
    assert [p["total_amount"] for p in calls] == [118936, 147496]

# ------------------------------------------ human-review posting failures
APPROVE_09 = {"reviewer": "ops@example.com",
              "reason": "supplier confirmed corrected total 147,496",
              "approved_total": "147496"}


def _one(db, table):
    conn = state_mod.connect(db)
    try:
        row = conn.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _counts(db):
    conn = state_mod.connect(db)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("reviews", "review_tasks", "postings", "audit_log")}
    finally:
        conn.close()


def _live_09(tmp_path, monkeypatch):
    db = _seed(tmp_path, monkeypatch, files=("invoice_09.pdf",),
               duplicate_of_01=False)
    monkeypatch.setenv("UI_DRY_RUN", "0")
    return db, TestClient(web_mod.app, raise_server_exceptions=False)


def test_http_409_is_controlled_conflict_and_never_reported_as_success(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []
    body = {"success": False, "data": None,
            "error": {"code": "DUPLICATE_INVOICE", "message": "already registered",
                      "details": {"accounting_id": "ACC-0042"}}}

    def fake_submit(payload):
        calls.append(payload)
        return 409, body

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "HTTP 409" in response.text and "duplicate" in response.text
    assert "posted ACC-0042" not in response.text
    assert len(calls) == 1

    assert "posted ACC-0042" not in client.post(
        "/d/invoice_09.pdf/approve", data=APPROVE_09).text
    assert len(calls) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "conflict" and task["accounting_id"] == "ACC-0042"
    review = _one(db, "reviews")
    assert review["outcome"] == "conflict" and review["posted"] == 0
    assert review["original_total"] == 147497
    assert review["approved_total"] == 147496
    assert review["accounting_id"] == "ACC-0042"
    posting = _one(db, "postings")
    assert posting["status"] == "rejected_duplicate"
    assert posting["http_status"] == 409 and posting["accounting_id"] == "ACC-0042"


def test_http_422_is_controlled_rejection_with_audit_amounts(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        return 422, {"success": False, "data": None,
                     "error": {"code": "AMOUNT_MISMATCH",
                               "message": "total does not match lines",
                               "details": {}}}

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "HTTP 422" in response.text and "AMOUNT_MISMATCH" in response.text
    assert "posted ACC" not in response.text
    assert len(calls) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "failed"
    review = _one(db, "reviews")
    assert review["outcome"] == "failed" and review["posted"] == 0
    assert review["original_total"] == 147497
    assert review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "rejected_other"
    assert posting["http_status"] == 422
    assert posting["accounting_id"] is None


def test_http_401_is_controlled_failure_without_500_or_success(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        return 401, {"success": False, "data": None,
                     "error": {"code": "UNAUTHORIZED", "message": "bad API key",
                               "details": {}}}

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "HTTP 401" in response.text and "UNAUTHORIZED" in response.text
    assert "posted ACC" not in response.text
    assert len(calls) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "failed"
    review = _one(db, "reviews")
    assert review["outcome"] == "failed" and review["posted"] == 0
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "rejected_other"
    assert posting["http_status"] == 401


def test_http_500_is_uncertain_and_repeated_approval_does_not_retry(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        return 500, {"success": False, "data": None,
                     "error": {"code": "INTERNAL_ERROR",
                               "message": "database unavailable", "details": {}}}

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "HTTP 500" in response.text and "uncertain" in response.text.lower()
    assert "posted ACC" not in response.text
    assert len(calls) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "uncertain"
    review = _one(db, "reviews")
    assert review["outcome"] == "uncertain" and review["posted"] == 0
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["http_status"] == 500

    before = _counts(db)
    body = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09).text
    assert "already handled" in body and "uncertain" in body
    assert len(calls) == 1 and _counts(db) == before


def test_connection_drop_is_controlled_uncertain_and_not_retried(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        raise httpx.ConnectError(
            "connection dropped", request=httpx.Request("POST", "http://stub/invoices"))

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "ConnectError" in response.text and "uncertain" in response.text.lower()
    assert "posted ACC" not in response.text
    assert len(calls) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "uncertain"
    review = _one(db, "reviews")
    assert review["outcome"] == "uncertain" and review["posted"] == 0
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["http_status"] is None
    assert json.loads(posting["payload"])["total_amount"] == 147496

    body = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09).text
    assert "already handled" in body and len(calls) == 1


def test_timeout_reconciles_existing_api_record_without_duplicate_registration(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []
    registrations = []

    def timeout_after_accept(payload):
        calls.append(payload)
        registrations.append({
            "accounting_id": "ACC-9001", "partner_code": payload["partner_code"],
            "invoice_number": payload["invoice_number"],
            "issue_date": payload["issue_date"],
            "total_amount": payload["total_amount"],
        })
        raise httpx.ReadTimeout(
            "response lost", request=httpx.Request("POST", "http://stub/invoices"))

    monkeypatch.setattr(review_mod, "submit", timeout_after_accept)
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: list(registrations))
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200
    assert "ReadTimeout" in response.text and "uncertain" in response.text.lower()
    assert len(calls) == 1 and len(registrations) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "uncertain"
    review = _one(db, "reviews")
    assert review["outcome"] == "uncertain" and review["posted"] == 0
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["http_status"] is None

    assert "already handled" in client.post(
        "/d/invoice_09.pdf/approve", data=APPROVE_09).text
    assert len(calls) == 1 and len(registrations) == 1

    resolved = client.post("/d/invoice_09.pdf/resolve")
    assert resolved.status_code == 200
    assert "API already holds this invoice as ACC-9001" in resolved.text
    assert len(calls) == 1 and len(registrations) == 1     # no second POST

    task = _one(db, "review_tasks")
    assert task["state"] == "posted" and task["accounting_id"] == "ACC-9001"
    review = _one(db, "reviews")
    assert review["outcome"] == "posted" and review["posted"] == 1
    assert review["accounting_id"] == "ACC-9001"
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-9001"
    audit = _one(db, "audit_log")
    assert audit["action"] == "resolve_uncertain"
    assert json.loads(audit["detail"])["reposted"] is False

    again = client.post("/d/invoice_09.pdf/resolve")
    assert again.status_code == 200
    assert "only an uncertain posting outcome" in again.text
    assert len(calls) == 1 and len(registrations) == 1


def test_uncertain_timeout_without_api_record_stays_uncertain_and_not_reposted(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        raise httpx.ReadTimeout(
            "timed out", request=httpx.Request("POST", "http://stub/invoices"))

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: [])
    client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    before = _counts(db)

    response = client.post("/d/invoice_09.pdf/resolve")
    assert response.status_code == 200
    assert "remains uncertain" in response.text
    assert "Nothing was re-posted" in response.text
    assert len(calls) == 1
    assert _counts(db) == before
    assert _one(db, "review_tasks")["state"] == "uncertain"
    assert _one(db, "reviews")["outcome"] == "uncertain"
    assert _one(db, "postings")["status"] == "uncertain"

    client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert len(calls) == 1


def test_successful_approval_records_posted_outcome_and_repeat_is_idempotent(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []
    registrations = []

    def fake_submit(payload):
        calls.append(payload)
        registrations.append(payload)
        return 201, {"success": True,
                     "data": {"accounting_id": "ACC-9001",
                              "total_amount": payload["total_amount"]},
                     "error": None}

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 200 and "posted ACC-9001" in response.text
    assert len(calls) == 1 and len(registrations) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "posted" and task["accounting_id"] == "ACC-9001"
    review = _one(db, "reviews")
    assert review["outcome"] == "posted" and review["posted"] == 1
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["http_status"] == 201

    assert "already handled" in client.post(
        "/d/invoice_09.pdf/approve", data=APPROVE_09).text
    assert len(calls) == 1 and len(registrations) == 1
    assert _counts(db)["reviews"] == 1 and _counts(db)["postings"] == 1


def test_cli_review_posting_failure_returns_controlled_json_exit_2(
        tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from app import cli

    db = _seed(tmp_path, monkeypatch, files=("invoice_09.pdf",),
               duplicate_of_01=False)
    conn = state_mod.connect(db)
    try:
        result = json.loads(conn.execute(
            "SELECT result_json FROM documents WHERE file='invoice_09.pdf'"
        ).fetchone()["result_json"])
    finally:
        conn.close()
    calls = []

    def fake_submit(payload):
        calls.append(payload)
        raise httpx.ReadTimeout(
            "timed out", request=httpx.Request("POST", "http://stub/invoices"))

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    monkeypatch.setattr(cli, "analyse_file", lambda *a, **k: result)
    args = SimpleNamespace(path=str(INVOICES / "invoice_09.pdf"),
                           action="approve_corrected_amount",
                           reviewer="ops@example.com",
                           reason="supplier confirmed corrected total 147,496",
                           amount=147496, apply=True, db=str(db))
    rc = cli.cmd_review(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2 and payload["success"] is False
    assert payload["outcome"] == "uncertain" and payload["posted"] is False
    assert "uncertain" in payload["error"]
    assert payload["original_total"] == 147497 and payload["approved_total"] == 147496
    assert len(calls) == 1
    assert _one(db, "review_tasks")["state"] == "uncertain"
    assert _one(db, "reviews")["outcome"] == "uncertain"



# ------------------------------------------ post-POST crash recovery
def test_post_success_then_local_write_failure_is_reconcilable_without_repost(
        tmp_path, monkeypatch):
    db, client = _live_09(tmp_path, monkeypatch)
    calls = []
    registrations = []

    def fake_submit(payload):
        calls.append(payload)
        registrations.append({
            "accounting_id": "ACC-9001",
            "partner_code": payload["partner_code"],
            "invoice_number": payload["invoice_number"],
            "issue_date": payload["issue_date"],
            "total_amount": payload["total_amount"],
        })
        return 201, {"success": True,
                     "data": {"accounting_id": "ACC-9001",
                              "total_amount": payload["total_amount"]},
                     "error": None}

    def fail_record_posting(*args, **kwargs):
        raise RuntimeError("simulated local DB write failure after POST succeeded")

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: list(registrations))
    monkeypatch.setattr(review_mod, "record_posting", fail_record_posting)

    response = client.post("/d/invoice_09.pdf/approve", data=APPROVE_09)
    assert response.status_code == 500
    assert len(calls) == 1 and len(registrations) == 1

    task = _one(db, "review_tasks")
    assert task["state"] == "approving"
    assert task["reviewer"] == APPROVE_09["reviewer"]
    assert task["reason"] == APPROVE_09["reason"]
    assert task["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["accounting_id"] is None
    attempt = json.loads(posting["payload"])
    assert attempt["partner_code"] == "P-1004"
    assert attempt["invoice_number"]
    assert attempt["issue_date"]
    assert attempt["total_amount"] == 147496
    # The pre-POST audit row preserves reviewer, reason, approved total and
    # revalidation across a crash before the final local transaction commits.
    assert _counts(db)["reviews"] == 1
    review = _one(db, "reviews")
    assert review["reviewer"] == APPROVE_09["reviewer"]
    assert review["reason"] == APPROVE_09["reason"]
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    assert review["outcome"] == "uncertain" and review["posted"] == 0
    assert review["dry_run"] == 0

    resolved = client.post("/d/invoice_09.pdf/resolve")
    assert resolved.status_code == 200
    assert "API already holds this invoice as ACC-9001" in resolved.text
    assert len(calls) == 1 and len(registrations) == 1      # no second POST

    task = _one(db, "review_tasks")
    assert task["state"] == "posted" and task["accounting_id"] == "ACC-9001"
    assert task["reviewer"] == APPROVE_09["reviewer"]
    assert task["reason"] == APPROVE_09["reason"]
    assert task["approved_total"] == 147496
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-9001"
    assert _counts(db)["reviews"] == 1
    review = _one(db, "reviews")
    assert review["outcome"] == "posted" and review["posted"] == 1
    assert review["accounting_id"] == "ACC-9001"
    assert review["reviewer"] == APPROVE_09["reviewer"]
    assert review["reason"] == APPROVE_09["reason"]
    assert review["original_total"] == 147497 and review["approved_total"] == 147496
    audit = _one(db, "audit_log")
    assert audit["action"] == "resolve_uncertain"
    assert json.loads(audit["detail"])["reposted"] is False


def test_approving_task_without_posting_row_reconciles_recorded_approved_total(
        tmp_path, monkeypatch):
    db = _seed(tmp_path, monkeypatch, files=("invoice_09.pdf",),
               duplicate_of_01=False)
    conn = state_mod.connect(db)
    try:
        result = json.loads(conn.execute(
            "SELECT result_json FROM documents WHERE file = 'invoice_09.pdf'"
        ).fetchone()["result_json"])
        state_mod.save_draft(conn, file="invoice_09.pdf", reviewer="ops@example.com",
                             reason="supplier confirmed corrected total",
                             approved_total=147496)
        state_mod.ensure_task(conn, "invoice_09.pdf")
        assert state_mod.claim_task(conn, "invoice_09.pdf", "ops@example.com")
        conn.commit()
    finally:
        conn.close()
    ex = result["extraction"]
    record = {
        "accounting_id": "ACC-9001",
        "partner_code": result["partner_match"]["partner_code"],
        "invoice_number": ex["invoice_number"],
        "issue_date": ex["issue_date"],
        "total_amount": 147496,
    }
    calls = []
    monkeypatch.setattr(review_mod, "submit",
                        lambda payload: calls.append(payload))
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: [record])

    out = review_mod.resolve_uncertain_posting("invoice_09.pdf", db_path=db)
    assert out["resolved"] is True and out["posted"] is True
    assert out["accounting_id"] == "ACC-9001" and out["reposted"] is False
    assert calls == []
    assert _one(db, "review_tasks")["state"] == "posted"
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-9001"


def test_approving_task_without_posting_row_uses_printed_total_when_unmodified(
        tmp_path, monkeypatch):
    db = _seed(tmp_path, monkeypatch, files=("invoice_08.jpg",),
               duplicate_of_01=False)
    conn = state_mod.connect(db)
    try:
        result = json.loads(conn.execute(
            "SELECT result_json FROM documents WHERE file = 'invoice_08.jpg'"
        ).fetchone()["result_json"])
        state_mod.ensure_task(conn, "invoice_08.jpg")
        assert state_mod.claim_task(conn, "invoice_08.jpg", "ops@example.com")
        conn.commit()
    finally:
        conn.close()
    ex = result["extraction"]
    record = {
        "accounting_id": "ACC-9002",
        "partner_code": result["partner_match"]["partner_code"],
        "invoice_number": ex["invoice_number"],
        "issue_date": ex["issue_date"],
        "total_amount": ex["total_amount"],
    }
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: [record])

    out = review_mod.resolve_uncertain_posting("invoice_08.jpg", db_path=db)
    assert out["resolved"] is True and out["accounting_id"] == "ACC-9002"
    assert _one(db, "review_tasks")["state"] == "posted"
    assert _one(db, "postings")["status"] == "posted"


@pytest.mark.parametrize("match_count, expected", [
    (0, "no matching registration"),
    (2, "2 matching records"),
])
def test_reconcile_approving_without_posting_row_leaves_zero_or_multiple_unresolved(
        tmp_path, monkeypatch, match_count, expected):
    db = _seed(tmp_path, monkeypatch, files=("invoice_09.pdf",),
               duplicate_of_01=False)
    conn = state_mod.connect(db)
    try:
        result = json.loads(conn.execute(
            "SELECT result_json FROM documents WHERE file = 'invoice_09.pdf'"
        ).fetchone()["result_json"])
        state_mod.save_draft(conn, file="invoice_09.pdf", reviewer="ops@example.com",
                             reason="supplier confirmed corrected total",
                             approved_total=147496)
        state_mod.ensure_task(conn, "invoice_09.pdf")
        assert state_mod.claim_task(conn, "invoice_09.pdf", "ops@example.com")
        conn.commit()
    finally:
        conn.close()
    ex = result["extraction"]
    records = [{
        "accounting_id": f"ACC-900{i + 1}",
        "partner_code": result["partner_match"]["partner_code"],
        "invoice_number": ex["invoice_number"],
        "issue_date": ex["issue_date"],
        "total_amount": 147496,
    } for i in range(match_count)]
    calls = []
    monkeypatch.setattr(review_mod, "submit",
                        lambda payload: calls.append(payload))
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: records)

    out = review_mod.resolve_uncertain_posting("invoice_09.pdf", db_path=db)
    assert out["resolved"] is False and out["posted"] is False
    assert expected in out["message"]
    assert calls == []
    assert _one(db, "review_tasks")["state"] == "approving"
    assert _one(db, "postings") is None
