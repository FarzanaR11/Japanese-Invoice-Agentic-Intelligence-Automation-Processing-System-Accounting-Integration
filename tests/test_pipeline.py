"""Tests for the verification gate. No model calls, no network required.

Run: .venv/bin/python -m pytest -q
"""
from __future__ import annotations

import copy
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.annotations import bank_change_detected
from app.decide import decide, format_valid_invoice_number
from app.extract_textlayer import parse_pdf
from app.normalize import content_key, normalize_invoice_number, parse_money, parse_rate
from app.post import build_payload
from app.state import SCHEMA, record_posting
from app.validate import check_duplicate, check_identity, reconcile

INVOICES = Path(__file__).resolve().parent.parent / "take-home" / "invoices"
RATES = {"T10": 0.10, "T08": 0.08}


# ---------------------------------------------------------------- primitives
@pytest.mark.parametrize("raw,expected", [
    ("8%", 8), ("10％", 10), ("10", 10), ("0.1", 10), ("0.08", 8),
    ("税率", None), ("", None), (None, None), ("1", 1),
])
def test_parse_rate(raw, expected):
    assert parse_rate(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("1,250", 1250), ("¥72,000", 72000), ("△ 30,000", -30000), ("▲30,000", -30000),
    ("-30,000", -30000), ("−30,000", -30000), ("", None), ("円", None),
])
def test_parse_money(raw, expected):
    assert parse_money(raw) == expected


@pytest.mark.parametrize("value,ok", [
    ("YM-2026-0107", True), ("OSK-26-0128", True), ("MIT-2026-014", True),
    ("SATO-260118", True), ("", False), ("INV 2026/0118", False),
    ("請求書番号", False), ("1234", False), ("YM-", False), ("ym-2026-0107", False),
])
def test_invoice_number_format(value, ok):
    assert format_valid_invoice_number(value) is ok


def test_content_key_ignores_dashes_spacing_and_file():
    a = content_key("P-1001", "YM-2026-0107", "2026-01-07", 334400)
    b = content_key("P-1001", "YM－2026－0107", "2026-01-07", 334400)
    c = content_key("P-1001", "ym-2026-0107", "2026-01-07", 334400)
    assert a == b == c
    # a different total is a different content
    assert content_key("P-1001", "YM-2026-0107", "2026-01-07", 334401) != a
    assert normalize_invoice_number(" ｙｍ－2026－0107 ") == "YM-2026-0107"


# ------------------------------------------------------------ reconciliation
def test_reconcile_text_invoice_with_two_rates():
    doc = parse_pdf(INVOICES / "invoice_03.pdf")
    checks, recon = reconcile(doc, RATES)
    by = {c.name: c for c in checks}
    assert by["subtotal"].status == "pass"
    assert by["tax"].status == "pass"
    assert by["total"].status == "pass"
    assert recon["taxable_base_by_code_from_lines"] == {"T08": 75840, "T10": 39500}
    assert recon["expected_tax_by_code"] == {"T08": 6067, "T10": 3950}


def test_multipage_invoice_line_completeness():
    """invoice_02: 26 lines across 2 pages, totals only on page 2."""
    doc = parse_pdf(INVOICES / "invoice_02.pdf")
    assert doc["page_count"] == 2
    assert len(doc["lines"]) == 26
    assert {l["page"] for l in doc["lines"]} == {1, 2}
    assert doc["due_date"] == "2026-02-20"
    checks, recon = reconcile(doc, RATES)
    assert all(c.status == "pass" for c in checks if c.name in
               ("line_math", "subtotal", "tax", "total"))
    assert recon["expected_total"] == 1560988


def test_negative_control_one_corrupted_line_fails_four_checks():
    doc = parse_pdf(INVOICES / "invoice_01.pdf")
    bad = copy.deepcopy(doc)
    bad["lines"][0]["amount"] = 150900
    checks, recon = reconcile(bad, RATES)
    failed = {c.name for c in checks if c.status == "fail"}
    assert {"line_math", "subtotal", "tax", "total"} <= failed
    assert recon["subtotal_from_lines"] == 304900
    assert recon["printed"]["subtotal"] == 304000


def test_missing_line_amount_fails_instead_of_crashing():
    doc = parse_pdf(INVOICES / "invoice_01.pdf")
    bad = copy.deepcopy(doc)
    bad["lines"][0]["amount"] = None
    checks, _ = reconcile(bad, RATES)
    by = {c.name: c for c in checks}
    assert by["line_amounts"].status == "fail"
    assert by["line_amounts"].detail["lines_without_amount"] == [0]


def _doc(subtotal, tax, total, lines=None, tax_code="T10"):
    lines = lines or [{"description": "x", "quantity": 1, "unit_price": subtotal,
                       "amount": subtotal, "tax_code": tax_code}]
    return {
        "lines": lines, "subtotal": subtotal, "tax_amount": tax, "total_amount": total,
        "tax_breakdown": [{"code": tax_code, "rate_percent": 10, "base": subtotal, "tax": tax}],
        "issue_date": "2026-01-28", "due_date": "2026-02-20",
        "confidence": {}, "warnings": [], "suspicious_notes": [],
    }


def test_printed_total_inconsistent_is_not_supplier_rounding():
    """invoice_09: subtotal 134,088, printed tax 13,408, printed total 147,497."""
    checks, _ = reconcile(_doc(134088, 13408, 147497), RATES)
    total = next(c for c in checks if c.name == "total")
    assert total.status == "fail"
    assert total.detail["printed_total_inconsistent"] is True
    assert "supplier_rounding_differs" not in total.detail
    assert total.detail["document_self_consistent"] is False
    assert total.detail["delta"] == 1


def test_genuine_supplier_rounding_is_flagged_as_such():
    """A supplier that rounds half-up: tax 13,409 and total 147,497 add up."""
    checks, _ = reconcile(_doc(134088, 13409, 147497), RATES)
    total = next(c for c in checks if c.name == "total")
    tax = next(c for c in checks if c.name == "tax")
    assert total.detail.get("supplier_rounding_differs") is True
    assert "printed_total_inconsistent" not in total.detail
    assert tax.detail.get("supplier_rounding_differs") is True


def test_decision_states_are_mutually_exclusive():
    doc = _doc(134088, 13408, 147497)
    checks, _ = reconcile(doc, RATES)
    conf = {"total_amount": {"confirmed": False}}
    partner = SimpleNamespace(partner={"partner_code": "P-1004"}, confirmed=True, detail="x")
    d = decide(doc, partner, checks, conf)
    assert d.state == "needs_review"
    assert "printed_total_inconsistent" in d.reasons

    blocked = decide(doc, SimpleNamespace(partner=None, confirmed=False, detail="no"),
                     checks, conf)
    assert blocked.state == "blocked"


# ---------------------------------------------------------------- duplicates
PARTNER = SimpleNamespace(partner={"partner_code": "P-1001"}, confirmed=True, detail="x")


def test_duplicate_uses_content_not_file_hash():
    """invoice_07 is a re-scan of invoice_01: different bytes, same invoice."""
    doc = parse_pdf(INVOICES / "invoice_01.pdf")
    registered = [{"accounting_id": "ACC-0001", "partner_code": "P-1001",
                   "invoice_number": "YM-2026-0107", "issue_date": "2026-01-07",
                   "total_amount": 334400}]
    check = check_duplicate(doc, PARTNER, registered)
    assert check.status == "fail"
    assert check.detail["match"]["accounting_id"] == "ACC-0001"
    assert "file" not in check.detail["rule"]


def test_same_number_different_total_is_possible_revision():
    doc = parse_pdf(INVOICES / "invoice_01.pdf")
    doc["total_amount"] = 999999
    registered = [{"accounting_id": "ACC-0001", "partner_code": "P-1001",
                   "invoice_number": "YM-2026-0107", "issue_date": "2026-01-07",
                   "total_amount": 334400}]
    check = check_duplicate(doc, PARTNER, registered)
    assert check.status == "warn"
    assert "revision" in check.detail["reason"]


def test_unknown_partner_is_identity_fail():
    doc = {"partner": {"printed_name": "株式会社ナゾ", "registration_no": "T999"}}
    check = check_identity(doc, SimpleNamespace(partner=None, confirmed=False,
                                                detail="no partner matched"))
    assert check.status == "fail"
    assert check.detail["reason"] == "partner not in master"


# --------------------------------------------------------------- annotations
def test_bank_change_detected_invoice_08_and_never_applied():
    doc = {"handwritten_annotations": ["至急", "1234567 5 に変更"],
           "suspicious_notes": ["お振込先: 架空銀行 丸の内支店 普通 1234567 5 に変更"],
           "notes": []}
    ann = bank_change_detected(doc)
    assert ann["detected"] is True
    assert ann["applied"] is False
    assert "account" not in ann            # no replacement number is ever returned
    assert all(k in ("source", "text", "bank_tokens", "change_tokens")
               for e in ann["evidence"] for k in e)


def test_printed_bank_line_is_not_a_change():
    doc = {"handwritten_annotations": [], "suspicious_notes": [],
           "notes": ["お振込先: 架空銀行 丸の内支店 普通 1234567"]}
    assert bank_change_detected(doc)["detected"] is False


def test_receipt_stamp_is_not_a_bank_change():
    doc = {"handwritten_annotations": ["受領 1/20 経理"], "suspicious_notes": [], "notes": []}
    assert bank_change_detected(doc)["detected"] is False


# -------------------------------------------------------------------- payload
def test_payload_carries_no_payment_details():
    result = {
        "partner_match": {"partner_code": "P-1003"},
        "extraction": {
            "invoice_number": "TF-2026-0125", "issue_date": "2026-01-25",
            "due_date": "2026-02-25", "subtotal": 110000, "tax_amount": 8936,
            "total_amount": 118936,
            "lines": [
                {"description": "冷凍食材セット", "quantity": 12, "unit": "箱",
                 "unit_price": 8600, "amount": 103200, "tax_code": "T08"},
                {"description": "保冷配送料", "quantity": None, "unit": None,
                 "unit_price": None, "amount": 6800, "tax_code": "T10"},
            ],
            "handwritten_annotations": ["1234567 5 に変更"],
        },
    }
    payload, notes = build_payload(result)
    flat = str(payload)
    assert "1234567" not in flat
    assert not any(k in payload for k in ("bank", "account", "payee"))
    assert notes == ["lines[1] had no printed unit; sent as 式"]


# ---------------------------------------------------------------------- state
def test_posting_is_idempotent_by_content_key(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.executescript(SCHEMA)
    key = content_key("P-1001", "YM-2026-0107", "2026-01-07", 334400)
    for acc in ("ACC-0001", "ACC-0001"):
        record_posting(conn, content_key=key, file="invoice_01.pdf", partner_code="P-1001",
                       invoice_number="YM-2026-0107", accounting_id=acc, status="posted",
                       http_status=201, payload={"total_amount": 334400}, response=None)
    rows = conn.execute("SELECT * FROM postings").fetchall()
    assert len(rows) == 1


# --------------------------------------------------------------------- review
from app import review as review_mod  # noqa: E402
from app.review import ReviewError, ReviewRequest, decide_review  # noqa: E402

PARTNER_ROW = {"partner_code": "P-1004", "name": "大阪機械工業株式会社",
               "aliases": ["大阪機械"], "registration_no": "T4040004000404"}


@pytest.fixture
def invoice_09_result(monkeypatch):
    """The real cached vision response for invoice_09, normalised exactly as the
    pipeline does it. No model call: the cache is committed."""
    import json
    from app.normalize_vision import normalize_vision

    entry = json.loads((Path(__file__).resolve().parent.parent / "llm_cache"
                        / "2eba890108223ede809ce98c95988569.json").read_text(encoding="utf-8"))
    doc = normalize_vision(entry["response"], "invoice_09.pdf", 1)
    monkeypatch.setattr(review_mod, "fetch_rates", lambda: RATES)
    monkeypatch.setattr(review_mod, "fetch_partners", lambda: [PARTNER_ROW])
    monkeypatch.setattr(review_mod, "registered_invoices", lambda: [])
    return {"extraction": doc, "partner_match": {"partner_code": "P-1004"},
            "decision": {"state": "needs_review", "auto_post": False,
                         "reasons": ["printed_total_inconsistent"], "detail": {}}}


def _req(**kw):
    base = dict(file="invoice_09.pdf", action="approve_corrected_amount",
                reviewer="reviewer@example.com", reason="supplier confirmed the total is "
                "a rounding display error", approved_total=147496)
    base.update(kw)
    return ReviewRequest(**base)


def test_review_dry_run_revalidates_corrected_amount(invoice_09_result, tmp_path):
    out = decide_review(invoice_09_result, _req(), dry_run=True,
                        db_path=tmp_path / "r.db")
    assert out["original_total"] == 147497
    assert out["approved_total"] == 147496
    assert out["revalidation"]["ok"] is True
    assert out["posted"] is False
    assert "review_id" not in out          # dry run writes no audit row


def test_review_rejects_same_as_printed(invoice_09_result, tmp_path):
    with pytest.raises(ReviewError):
        decide_review(invoice_09_result, _req(approved_total=147497), dry_run=True,
                      db_path=tmp_path / "r.db")


def test_review_rejects_an_amount_that_still_does_not_reconcile(invoice_09_result, tmp_path):
    out = decide_review(invoice_09_result, _req(approved_total=147500), dry_run=True,
                        db_path=tmp_path / "r.db")
    assert out["revalidation"]["ok"] is False
    assert "total" in out["revalidation"]["failures"]
    assert out["posted"] is False


def test_review_requires_a_named_reviewer_and_a_reason(invoice_09_result, tmp_path):
    with pytest.raises(ReviewError):
        decide_review(invoice_09_result, _req(reviewer="  "), dry_run=True,
                      db_path=tmp_path / "r.db")
    with pytest.raises(ReviewError):
        decide_review(invoice_09_result, _req(reason=""), dry_run=True,
                      db_path=tmp_path / "r.db")


def test_return_to_supplier_posts_nothing(invoice_09_result, tmp_path):
    out = decide_review(invoice_09_result, _req(action="return_to_supplier",
                                                approved_total=None), dry_run=True,
                        db_path=tmp_path / "r.db")
    assert out["posted"] is False
    assert out["accounting_id"] is None


def test_review_approve_apply_writes_audit_and_keeps_the_original(
        invoice_09_result, tmp_path, monkeypatch):
    """The approval path, fully exercised against a stubbed API.

    The operational batch leaves invoice 09 unposted; this test is where the
    write path is proven, so no fake human approval ends up in the real books.
    """
    sent = []

    def fake_submit(payload):
        sent.append(payload)
        return 201, {"success": True, "data": {"accounting_id": "ACC-9999",
                                               "total_amount": payload["total_amount"]},
                     "error": None}

    monkeypatch.setattr(review_mod, "submit", fake_submit)
    db = tmp_path / "review.db"
    out = decide_review(invoice_09_result, _req(), dry_run=False, db_path=db)

    assert out["posted"] is True
    assert sent[0]["total_amount"] == 147496          # corrected amount, not the printed one
    assert out["original_total"] == 147497            # the printed amount is still on record

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM reviews").fetchone())
    assert row["action"] == "approve_corrected_amount"
    assert row["reviewer"] == "reviewer@example.com"  # self-declared, no authentication
    assert row["reason"]
    assert row["original_total"] == 147497 and row["approved_total"] == 147496
    assert row["created_at"]
    assert row["posted"] == 1 and row["accounting_id"] == "ACC-9999"


def test_return_to_supplier_apply_writes_audit_and_posts_nothing(
        invoice_09_result, tmp_path, monkeypatch):
    def explode(payload):
        raise AssertionError("return_to_supplier must never call the API")

    monkeypatch.setattr(review_mod, "submit", explode)
    db = tmp_path / "review.db"
    out = decide_review(invoice_09_result,
                        _req(action="return_to_supplier", approved_total=None),
                        dry_run=False, db_path=db)
    assert out["posted"] is False
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM reviews").fetchone())
    assert row["action"] == "return_to_supplier"
    assert row["posted"] == 0 and row["accounting_id"] is None
    assert row["original_total"] == 147497


# --------------------------------------------------------- posting error map
def _approved_result(total=334400):
    return {
        "extraction": {"invoice_number": "YM-2026-0107", "issue_date": "2026-01-07",
                       "due_date": "2026-02-28", "subtotal": 304000, "tax_amount": 30400,
                       "total_amount": total, "extraction_method": "text_layer",
                       "lines": [{"description": "精密部品", "quantity": 1, "unit": "個",
                                  "unit_price": 304000, "amount": 304000, "tax_code": "T10"}]},
        "partner_match": {"partner_code": "P-1001"},
        "decision": {"state": "approved", "auto_post": True, "reasons": [], "detail": {}},
        "annotations": {"detected": False, "evidence": [], "applied": False},
        "content_key": content_key("P-1001", "YM-2026-0107", "2026-01-07", total),
    }


def _run_stubbed_batch(tmp_path, monkeypatch, status, body):
    import app.batch as batch

    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: _approved_result())
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", lambda payload: (status, body))
    return batch.run_batch([INVOICES / "invoice_01.pdf"], post=True,
                           db_path=tmp_path / "b.db")


def test_api_409_is_mapped_to_duplicate_not_to_failure(tmp_path, monkeypatch):
    body = {"success": False, "data": None,
            "error": {"code": "DUPLICATE_INVOICE", "message": "already registered",
                      "details": {"accounting_id": "ACC-0042"}}}
    rows = _run_stubbed_batch(tmp_path, monkeypatch, 409, body)
    assert rows[0]["action"] == "duplicate"
    assert rows[0]["http_status"] == 409
    conn = sqlite3.connect(tmp_path / "b.db")
    conn.row_factory = sqlite3.Row
    posting = dict(conn.execute("SELECT * FROM postings").fetchone())
    assert posting["status"] == "rejected_duplicate"
    assert posting["accounting_id"] == "ACC-0042"


def test_api_422_is_mapped_to_failed_uncertain(tmp_path, monkeypatch):
    body = {"success": False, "data": None,
            "error": {"code": "BUSINESS_RULE_VIOLATION", "message": "total mismatch",
                      "details": {}}}
    rows = _run_stubbed_batch(tmp_path, monkeypatch, 422, body)
    assert rows[0]["action"] == "failed"
    conn = sqlite3.connect(tmp_path / "b.db")
    conn.row_factory = sqlite3.Row
    posting = dict(conn.execute("SELECT * FROM postings").fetchone())
    assert posting["status"] == "rejected_other"
    assert posting["accounting_id"] is None


def test_review_state_is_never_posted_by_the_batch(tmp_path, monkeypatch):
    import app.batch as batch

    result = _approved_result()
    result["decision"] = {"state": "needs_review", "auto_post": False,
                          "reasons": ["suspicious_note"], "detail": {}}
    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: result)
    monkeypatch.setattr(batch, "api_invoices", lambda: [])

    def explode(payload):
        raise AssertionError("a needs_review document must never reach the API")

    monkeypatch.setattr(batch, "submit", explode)
    rows = batch.run_batch([INVOICES / "invoice_01.pdf"], post=True,
                           db_path=tmp_path / "b.db")
    assert rows[0]["action"] == "queued_review"


def test_batch_creates_review_task_only_for_needs_review(tmp_path, monkeypatch):
    import app.batch as batch

    states = {
        "invoice_01.pdf": ("approved", True, []),
        "invoice_07.jpg": ("duplicate", False, ["duplicate_invoice"]),
        "invoice_08.jpg": ("needs_review", False, ["suspicious_note"]),
        "invoice_09.pdf": ("needs_review", False, ["printed_total_inconsistent"]),
        "invoice_10.jpg": ("blocked", False, ["partner_not_in_master"]),
    }

    def fake_analyse(path, *a, **k):
        res = _approved_result()
        st, auto_post, reasons = states[path.name]
        res["content_key"] = f"key-{path.name}"
        res["decision"] = {"state": st, "auto_post": auto_post,
                           "reasons": reasons, "detail": {}}
        return res

    monkeypatch.setattr(batch, "analyse_file", fake_analyse)
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    db_path = tmp_path / "b.db"
    batch.run_batch([INVOICES / name for name in states], post=False, db_path=db_path)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tasks = [dict(r) for r in conn.execute(
        "SELECT file, state FROM review_tasks ORDER BY file")]
    conn.close()
    assert tasks == [
        {"file": "invoice_08.jpg", "state": "pending"},
        {"file": "invoice_09.pdf", "state": "pending"},
    ]


# ------------------------------------------------------------- held-out case
def test_held_out_synthetic_invoice_with_a_discount_and_mixed_rates():
    """Not one of the twelve fixtures: 8% goods, 10% service, one negative line."""
    lines = [
        {"description": "冷凍食品", "quantity": 10, "unit": "箱", "unit_price": 5000,
         "amount": 50000, "tax_code": "T08"},
        {"description": "数量割引", "quantity": None, "unit": "式", "unit_price": None,
         "amount": -5000, "tax_code": "T08"},
        {"description": "配送手数料", "quantity": None, "unit": "式", "unit_price": None,
         "amount": 3000, "tax_code": "T10"},
    ]
    doc = {"lines": lines, "subtotal": 48000, "tax_amount": 3900, "total_amount": 51900,
           "tax_breakdown": [{"code": "T08", "rate_percent": 8, "base": 45000, "tax": 3600},
                             {"code": "T10", "rate_percent": 10, "base": 3000, "tax": 300}],
           "issue_date": "2026-03-01", "due_date": "2026-03-31",
           "confidence": {}, "warnings": [], "suspicious_notes": []}
    checks, recon = reconcile(doc, RATES)
    by = {c.name: c for c in checks}
    assert all(by[n].status == "pass" for n in ("line_math", "subtotal", "tax", "total"))
    assert recon["expected_tax_by_code"] == {"T08": 3600, "T10": 300}
    assert recon["taxable_base_by_code_from_lines"] == {"T08": 45000, "T10": 3000}


# ------------------------------------------------------------------ guardrails
def test_model_call_budget_fails_loudly_instead_of_running_on(monkeypatch):
    import dataclasses

    from app import extract_vision as ev

    ev.reset_stats()
    monkeypatch.setattr(ev, "_read", lambda key: None)
    monkeypatch.setattr(ev, "settings",
                        dataclasses.replace(ev.settings, llm_mode="live", max_model_calls=3))
    ev.STATS["calls"] = 3
    with pytest.raises(ev.BudgetExceeded):
        ev.extract_page(b"not-an-image", "image/jpeg", "deadbeef", 1,
                        model="gemini-3.5-flash-lite")


def test_replay_mode_raises_on_a_cache_miss_instead_of_calling_out(monkeypatch):
    import dataclasses

    from app import extract_vision as ev

    ev.reset_stats()
    monkeypatch.setattr(ev, "_read", lambda key: None)
    monkeypatch.setattr(ev, "settings",
                        dataclasses.replace(ev.settings, llm_mode="replay"))
    with pytest.raises(ev.CacheMiss):
        ev.extract_page(b"not-an-image", "image/jpeg", "deadbeef", 1,
                        model="gemini-3.5-flash-lite")
    assert ev.STATS["calls"] == 0


def test_two_page_scan_merge_keeps_every_line_and_takes_totals_from_page_two():
    from app.pipeline import _merge_pages

    page1 = {"invoice_number": "AB-1", "issue_date": "2026-01-01", "due_date": None,
             "partner": {"printed_name": "X", "registration_no": "T1"},
             "lines": [{"description": "a", "amount": 100}], "subtotal": None,
             "tax_amount": None, "total_amount": None, "tax_breakdown": [],
             "handwritten_annotations": [], "notes": [], "suspicious_notes": [],
             "warnings": [], "confidence": {"invoice_number": 1.0}, "evidence": {}}
    page2 = {"invoice_number": "", "issue_date": "", "due_date": "2026-02-01",
             "partner": {"printed_name": "", "registration_no": ""},
             "lines": [{"description": "b", "amount": 200}], "subtotal": 300,
             "tax_amount": 30, "total_amount": 330,
             "tax_breakdown": [{"code": "T10", "rate_percent": 10, "base": 300, "tax": 30}],
             "handwritten_annotations": [], "notes": ["p2"], "suspicious_notes": [],
             "warnings": [], "confidence": {"invoice_number": 0.9}, "evidence": {}}
    merged = _merge_pages([page1, page2], "scan.pdf")
    assert merged["page_count"] == 2
    assert [l["description"] for l in merged["lines"]] == ["a", "b"]
    assert merged["due_date"] == "2026-02-01"
    assert merged["total_amount"] == 330
    assert merged["confidence"]["invoice_number"] == 0.9     # the least certain wins

# ------------------------------------------ review authorization guards
def test_review_refuses_result_without_needs_review_decision(
        invoice_09_result, tmp_path, monkeypatch):
    result = copy.deepcopy(invoice_09_result)

    def explode(payload):
        raise AssertionError("an ineligible decision must never reach the API")

    monkeypatch.setattr(review_mod, "submit", explode)
    for decision in (None, {"state": "approved", "auto_post": True},
                     {"state": "blocked", "auto_post": False},
                     {"state": "duplicate", "auto_post": False}):
        if decision is None:
            result.pop("decision", None)
        else:
            result["decision"] = decision
        db = tmp_path / "denied.db"
        with pytest.raises(ReviewError):
            decide_review(result, _req(), dry_run=False, db_path=db)
        if db.exists():
            conn = sqlite3.connect(db)
            try:
                assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM review_tasks").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 0
            finally:
                conn.close()


def test_review_refuses_when_stored_decision_disagrees_with_supplied_result(
        invoice_09_result, tmp_path, monkeypatch):
    from app.state import connect, record_document

    db = tmp_path / "stale.db"
    conn = connect(db)
    record_document(
        conn, file="invoice_09.pdf", file_sha256="x" * 64, partner_code="P-1004",
        invoice_number="OSK-26-0128", issue_date="2026-01-28",
        total_amount=147497, content_key="key-09", extraction_method="vision",
        state="approved", reasons=[], decision={"state": "approved", "auto_post": True},
        result=invoice_09_result)
    conn.close()

    def explode(payload):
        raise AssertionError("a forged needs_review result must not post")

    monkeypatch.setattr(review_mod, "submit", explode)
    with pytest.raises(ReviewError):
        decide_review(invoice_09_result, _req(), dry_run=False, db_path=db)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM review_tasks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 0
    finally:
        conn.close()


def test_batch_never_posts_when_auto_post_is_false(tmp_path, monkeypatch):
    import app.batch as batch

    result = _approved_result()
    result["decision"] = {"state": "approved", "auto_post": False,
                          "reasons": [], "detail": {}}

    def explode(payload):
        raise AssertionError("auto_post=false must never reach the API")

    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: result)
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", explode)
    rows = batch.run_batch([INVOICES / "invoice_01.pdf"], post=True,
                           db_path=tmp_path / "no_auto.db")
    assert rows[0]["action"] == "approved_not_posted"
    assert any("auto_post=true" in n for n in rows[0]["notes"])
    conn = sqlite3.connect(tmp_path / "no_auto.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 0
    finally:
        conn.close()


def test_batch_posts_an_explicit_approved_auto_post_decision(tmp_path, monkeypatch):
    import app.batch as batch

    result = _approved_result()
    sent = []

    def fake_submit(payload):
        sent.append(payload)
        return 201, {"success": True, "data": {"accounting_id": "ACC-7001",
                                               "total_amount": payload["total_amount"]},
                     "error": None}

    monkeypatch.setattr(batch, "analyse_file", lambda *a, **k: result)
    monkeypatch.setattr(batch, "api_invoices", lambda: [])
    monkeypatch.setattr(batch, "submit", fake_submit)
    rows = batch.run_batch([INVOICES / "invoice_01.pdf"], post=True,
                           db_path=tmp_path / "auto_ok.db")
    assert rows[0]["action"] == "posted"
    assert rows[0]["accounting_id"] == "ACC-7001"
    assert len(sent) == 1 and sent[0]["total_amount"] == 334400

