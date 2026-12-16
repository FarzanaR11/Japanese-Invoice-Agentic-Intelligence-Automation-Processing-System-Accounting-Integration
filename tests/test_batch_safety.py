"""Focused Task 4 batch-posting safety tests (temp DBs, mocked API only)."""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from app import batch, review as review_mod, state as state_mod
from app.normalize import content_key

INVOICES = Path(__file__).resolve().parent.parent / "take-home" / "invoices"


def _approved_result(invoice_number="YM-2026-0107", total=334400):
    return {
        "extraction": {
            "invoice_number": invoice_number,
            "issue_date": "2026-01-07",
            "due_date": "2026-02-28",
            "subtotal": 304000,
            "tax_amount": 30400,
            "total_amount": total,
            "extraction_method": "text_layer",
            "lines": [{
                "description": "精密部品", "quantity": 1, "unit": "個",
                "unit_price": 304000, "amount": 304000, "tax_code": "T10",
            }],
        },
        "partner_match": {"partner_code": "P-1001"},
        "decision": {"state": "approved", "auto_post": True,
                     "reasons": [], "detail": {}},
        "annotations": {"detected": False, "evidence": [], "applied": False},
        "content_key": content_key("P-1001", invoice_number, "2026-01-07", total),
    }


def _one(db, table, where="", params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        sql = f"SELECT * FROM {table}"
        if where:
            sql += f" WHERE {where}"
        rows = conn.execute(sql, params).fetchall()
        assert len(rows) == 1, f"expected 1 row in {table}, got {len(rows)}"
        return dict(rows[0])
    finally:
        conn.close()


def _count(db, table):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _all(db, table):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
    finally:
        conn.close()


def _run_one(tmp_path, monkeypatch, submit_fn, *, result=None, db_name="b.db"):
    db = tmp_path / db_name
    result = result or _approved_result()
    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: copy.deepcopy(result))
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", submit_fn)
    rows = batch.run_batch([INVOICES / "invoice_01.pdf"], post=True, db_path=db)
    return db, rows


@pytest.mark.parametrize("case,expected_status", [
    ("timeout", None),
    ("connection", None),
    ("408", 408),
    ("500", 500),
    ("503", 503),
    ("malformed_no_data", 201),
    ("malformed_missing_id", 201),
    ("malformed_empty_id", 200),
    ("malformed_whitespace_id", 201),
    ("malformed_numeric_id", 201),
    ("malformed_non_object_body", 201),
])
def test_batch_ambiguous_outcomes_are_uncertain_and_never_retried(
        tmp_path, monkeypatch, case, expected_status):
    calls = []

    def submit(payload):
        calls.append(payload)
        if case == "timeout":
            raise httpx.ReadTimeout(
                "simulated timeout",
                request=httpx.Request("POST", "http://stub/invoices"))
        if case == "connection":
            raise httpx.ConnectError(
                "simulated connection drop",
                request=httpx.Request("POST", "http://stub/invoices"))
        if case in ("408", "500", "503"):
            return int(case), {"success": False, "data": None,
                               "error": {"code": "TRANSIENT",
                                         "message": "provider response lost"}}
        if case == "malformed_no_data":
            return 201, {"success": True, "data": None, "error": None}
        if case == "malformed_missing_id":
            return 201, {"success": True, "data": {"total_amount": 334400},
                         "error": None}
        if case == "malformed_empty_id":
            return 200, {"success": True, "data": {"accounting_id": ""},
                         "error": None}
        if case == "malformed_whitespace_id":
            return 201, {"success": True, "data": {"accounting_id": "   "},
                         "error": None}
        if case == "malformed_numeric_id":
            return 201, {"success": True, "data": {"accounting_id": 123},
                         "error": None}
        return 201, "not-json"

    db, rows = _run_one(tmp_path, monkeypatch, submit)
    row = rows[0]
    assert row["action"] == "uncertain"
    assert row["http_status"] == expected_status
    assert row["accounting_id"] is None
    assert len(calls) == 1
    posting = _one(db, "postings", "content_key = ?",
                   (_approved_result()["content_key"],))
    assert posting["status"] == "uncertain"
    assert posting["accounting_id"] is None
    attempt = json.loads(posting["payload"])
    assert attempt["partner_code"] == "P-1001"
    assert attempt["invoice_number"] == "YM-2026-0107"
    assert attempt["issue_date"] == "2026-01-07"
    assert attempt["total_amount"] == 334400

    # A rerun with the same content_key must not automatically re-POST the
    # uncertain invoice; reconciliation is the only recovery path.
    rows_again = batch.run_batch([INVOICES / "invoice_01.pdf"], post=True, db_path=db)
    assert len(calls) == 1
    assert rows_again[0]["action"] == "uncertain"
    assert "NOT re-posted" in " ".join(rows_again[0]["notes"])
    posting = _one(db, "postings", "content_key = ?",
                   (_approved_result()["content_key"],))
    assert posting["status"] == "uncertain" and posting["accounting_id"] is None
    assert _count(db, "review_tasks") == 0 and _count(db, "reviews") == 0


def test_batch_post_success_then_local_write_failure_reconciles_without_repost(
        tmp_path, monkeypatch):
    calls = []

    def submit(payload):
        calls.append(payload)
        return 201, {"success": True, "data": {
            "accounting_id": "ACC-9001", "total_amount": payload["total_amount"],
        }, "error": None}

    def fail_record_posting(*args, **kwargs):
        raise RuntimeError("simulated local DB write failure after POST")

    monkeypatch.setattr(batch, "record_posting", fail_record_posting)
    db, rows = _run_one(tmp_path, monkeypatch, submit)
    assert rows[0]["action"] == "uncertain"
    assert "could not be persisted locally" in " ".join(rows[0]["notes"])
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["accounting_id"] is None
    attempt = json.loads(posting["payload"])
    assert attempt["total_amount"] == 334400

    exact = {
        "accounting_id": "ACC-9001", "partner_code": "P-1001",
        "invoice_number": "YM-2026-0107", "issue_date": "2026-01-07",
        "total_amount": 334400,
    }
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: [exact])
    out = review_mod.resolve_uncertain_posting("invoice_01.pdf", db_path=db)
    assert out["resolved"] is True and out["posted"] is True
    assert out["state"] == "posted" and out["accounting_id"] == "ACC-9001"
    assert out["reposted"] is False
    assert len(calls) == 1                         # no second POST

    posting = _one(db, "postings")
    assert posting["status"] == "posted"
    assert posting["accounting_id"] == "ACC-9001"
    assert json.loads(posting["response"])["reconciled"] is True
    assert _one(db, "audit_log")["action"] == "resolve_uncertain"
    assert _count(db, "review_tasks") == 0 and _count(db, "reviews") == 0


def _batch_uncertain(tmp_path, monkeypatch, *, file_name="invoice_01.pdf",
                     db_name="uncertain.db"):
    calls = []

    def submit(payload):
        calls.append(payload)
        raise httpx.ReadTimeout(
            "simulated timeout", request=httpx.Request("POST", "http://stub/invoices"))

    db = tmp_path / db_name
    result = _approved_result()
    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: copy.deepcopy(result))
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", submit)
    rows = batch.run_batch([INVOICES / file_name], post=True, db_path=db)
    assert rows[0]["action"] == "uncertain"
    assert len(calls) == 1
    return db, result, calls


def test_batch_reconcile_zero_matches_and_partial_matches_stay_uncertain(
        tmp_path, monkeypatch):
    db, result, calls = _batch_uncertain(tmp_path, monkeypatch)
    ex = result["extraction"]
    exact = {
        "accounting_id": "ACC-9001", "partner_code": "P-1001",
        "invoice_number": ex["invoice_number"], "issue_date": ex["issue_date"],
        "total_amount": ex["total_amount"],
    }
    mismatches = [
        [],
        [{**exact, "partner_code": "P-9999"}],
        [{**exact, "invoice_number": "YM-2026-9999"}],
        [{**exact, "issue_date": "2026-01-08"}],
        [{**exact, "total_amount": 334399}],
    ]
    for records in mismatches:
        monkeypatch.setattr(review_mod, "registered_invoices", lambda records=records: records)
        out = review_mod.resolve_uncertain_posting("invoice_01.pdf", db_path=db)
        assert out["resolved"] is False and out["posted"] is False
        assert out["state"] == "uncertain" and out["accounting_id"] is None
        assert "remains uncertain" in out["message"]
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["accounting_id"] is None
    assert _count(db, "audit_log") == 0


def test_batch_reconcile_exactly_one_match_marks_posted_without_repost(
        tmp_path, monkeypatch):
    db, result, calls = _batch_uncertain(tmp_path, monkeypatch)
    ex = result["extraction"]
    exact = {
        "accounting_id": "ACC-9001", "partner_code": "P-1001",
        "invoice_number": ex["invoice_number"], "issue_date": ex["issue_date"],
        "total_amount": ex["total_amount"],
    }
    unrelated = {
        **exact, "accounting_id": "ACC-9999", "invoice_number": "YM-2026-9999",
    }
    monkeypatch.setattr(review_mod, "registered_invoices",
                        lambda: [unrelated, exact])
    out = review_mod.resolve_uncertain_posting("invoice_01.pdf", db_path=db)
    assert out["resolved"] is True and out["posted"] is True
    assert out["accounting_id"] == "ACC-9001" and out["reposted"] is False
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-9001"


def test_batch_reconcile_multiple_matches_stays_uncertain(tmp_path, monkeypatch):
    db, result, calls = _batch_uncertain(tmp_path, monkeypatch)
    ex = result["extraction"]
    exact = {
        "accounting_id": "ACC-9001", "partner_code": "P-1001",
        "invoice_number": ex["invoice_number"], "issue_date": ex["issue_date"],
        "total_amount": ex["total_amount"],
    }
    records = [exact, {**exact, "accounting_id": "ACC-9002"}]
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: records)
    out = review_mod.resolve_uncertain_posting("invoice_01.pdf", db_path=db)
    assert out["resolved"] is False and out["posted"] is False
    assert out["state"] == "uncertain" and out["accounting_id"] is None
    assert "2 matching records" in out["message"]
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "uncertain" and posting["accounting_id"] is None


def test_batch_reconcile_unique_match_without_valid_accounting_id_is_unresolved(
        tmp_path, monkeypatch):
    db, result, calls = _batch_uncertain(tmp_path, monkeypatch)
    ex = result["extraction"]
    for bad_id in (None, "", "   ", 123):
        match = {
            "accounting_id": bad_id, "partner_code": "P-1001",
            "invoice_number": ex["invoice_number"], "issue_date": ex["issue_date"],
            "total_amount": ex["total_amount"],
        }
        monkeypatch.setattr(review_mod, "registered_invoices", lambda match=match: [match])
        out = review_mod.resolve_uncertain_posting("invoice_01.pdf", db_path=db)
        assert out["resolved"] is False and out["posted"] is False
        assert "no valid accounting_id" in out["message"]
    assert len(calls) == 1
    assert _one(db, "postings")["status"] == "uncertain"


def test_batch_partial_completion_is_visible_and_later_invoice_still_posts(
        tmp_path, monkeypatch):
    db = tmp_path / "partial.db"
    files = [INVOICES / "invoice_01.pdf", INVOICES / "invoice_02.pdf",
             INVOICES / "invoice_03.pdf"]
    results = {
        "invoice_01.pdf": _approved_result("YM-2026-0107"),
        "invoice_02.pdf": _approved_result("YM-2026-0108"),
    }
    calls = []

    def fake_analyse(path, *args, **kwargs):
        if path.name == "invoice_03.pdf":
            raise RuntimeError("simulated extraction failure")
        return copy.deepcopy(results[path.name])

    def submit(payload):
        calls.append(payload)
        if payload["invoice_number"] == "YM-2026-0107":
            raise httpx.ReadTimeout(
                "first invoice timed out",
                request=httpx.Request("POST", "http://stub/invoices"))
        return 201, {"success": True, "data": {
            "accounting_id": "ACC-7001", "total_amount": payload["total_amount"],
        }, "error": None}

    monkeypatch.setattr(batch, "analyse_file", fake_analyse)
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", submit)
    rows = batch.run_batch(files, post=True, db_path=db)
    assert len(rows) == 3
    assert [r["action"] for r in rows] == ["uncertain", "posted", "error"]
    assert rows[1]["accounting_id"] == "ACC-7001"
    assert "simulated extraction failure" in " ".join(rows[2]["notes"])
    assert len(calls) == 2
    postings = {p["invoice_number"]: p for p in _all(db, "postings")}
    assert postings["YM-2026-0107"]["status"] == "uncertain"
    assert postings["YM-2026-0108"]["status"] == "posted"
    assert postings["YM-2026-0108"]["accounting_id"] == "ACC-7001"
    assert _count(db, "review_tasks") == 0 and _count(db, "reviews") == 0


def test_concurrent_batch_and_batch_post_once(tmp_path, monkeypatch):
    db = tmp_path / "batch_batch.db"
    calls = []
    barrier = threading.Barrier(2)

    def slow_submit(payload):
        calls.append(payload)
        time.sleep(0.25)
        return 201, {"success": True, "data": {
            "accounting_id": "ACC-7001", "total_amount": payload["total_amount"],
        }, "error": None}

    result = _approved_result()
    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: copy.deepcopy(result))
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", slow_submit)
    outcomes, errors = [], []

    def worker():
        try:
            barrier.wait()
            outcomes.append(batch.run_batch(
                [INVOICES / "invoice_01.pdf"], post=True, db_path=db))
        except Exception as exc:                      # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(outcomes) == 2
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-7001"


def test_concurrent_batch_and_human_review_claim_posts_once(tmp_path, monkeypatch):
    db = tmp_path / "batch_review.db"
    calls = []
    barrier = threading.Barrier(2)

    batch_result = _approved_result()
    review_result = copy.deepcopy(batch_result)
    stored_decision = {"state": "needs_review", "auto_post": False,
                       "reasons": ["human_check"], "detail": {}}
    review_result["decision"] = stored_decision

    conn = state_mod.connect(db)
    try:
        ex = review_result["extraction"]
        state_mod.record_document(
            conn, file="invoice_02.pdf", file_sha256="x" * 64,
            partner_code="P-1001", invoice_number=ex["invoice_number"],
            issue_date=ex["issue_date"], total_amount=ex["total_amount"],
            content_key=review_result["content_key"],
            extraction_method=ex["extraction_method"], state="needs_review",
            reasons=stored_decision["reasons"], decision=stored_decision,
            result=review_result)
    finally:
        conn.close()

    def slow_submit(payload):
        calls.append(payload)
        time.sleep(0.25)
        return 201, {"success": True, "data": {
            "accounting_id": "ACC-8001", "total_amount": payload["total_amount"],
        }, "error": None}

    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: copy.deepcopy(batch_result))
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", slow_submit)
    monkeypatch.setattr(review_mod, "submit", slow_submit)
    monkeypatch.setattr(review_mod, "_revalidate",
                        lambda *a, **k: {"ok": True, "failures": [], "checks": {}})
    outcomes, errors = {}, []

    def run_batch_thread():
        try:
            barrier.wait()
            outcomes["batch"] = batch.run_batch(
                [INVOICES / "invoice_01.pdf"], post=True, db_path=db)
        except Exception as exc:                      # pragma: no cover - failure path
            errors.append(exc)

    def run_review_thread():
        try:
            barrier.wait()
            req = review_mod.ReviewRequest(
                file="invoice_02.pdf", action="approve_corrected_amount",
                reviewer="ops@example.com",
                reason="concurrent human review of the same invoice",
                approved_total=None)
            outcomes["review"] = review_mod.decide_review(
                review_result, req, dry_run=False, db_path=db)
        except Exception as exc:                      # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=run_batch_thread),
               threading.Thread(target=run_review_thread)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert "batch" in outcomes and "review" in outcomes
    assert len(calls) == 1
    posting = _one(db, "postings")
    assert posting["status"] == "posted" and posting["accounting_id"] == "ACC-8001"
