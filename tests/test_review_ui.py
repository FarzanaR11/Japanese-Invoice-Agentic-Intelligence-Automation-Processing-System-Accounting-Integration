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
