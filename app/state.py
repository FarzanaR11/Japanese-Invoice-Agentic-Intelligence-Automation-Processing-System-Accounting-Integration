"""Local state: what the pipeline decided, what it posted, what a human decided.

SQLite at out/app.db (gitignored). This is the audit trail, and it is the
authority on "did we already post this invoice" — the mock API keeps records in
memory only, so it can lose them.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import ROOT

DB_PATH = ROOT / "out" / "app.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    file             TEXT PRIMARY KEY,
    file_sha256      TEXT NOT NULL,
    partner_code     TEXT,
    invoice_number   TEXT,
    issue_date       TEXT,
    total_amount     INTEGER,
    content_key      TEXT NOT NULL,
    extraction_method TEXT,
    state            TEXT NOT NULL,
    reasons          TEXT NOT NULL,
    decision_json    TEXT NOT NULL,
    result_json      TEXT,
    first_seen_at    TEXT NOT NULL,
    last_run_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS postings (
    content_key      TEXT PRIMARY KEY,
    file             TEXT NOT NULL,
    partner_code     TEXT NOT NULL,
    invoice_number   TEXT NOT NULL,
    accounting_id    TEXT,
    status           TEXT NOT NULL,        -- posted | rejected_duplicate | rejected_other
                                           --        | uncertain | not_posted
    http_status      INTEGER,
    payload          TEXT NOT NULL,
    response         TEXT,
    posted_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    file             TEXT NOT NULL,
    action           TEXT NOT NULL,        -- approve_corrected_amount | return_to_supplier | reject
    reviewer         TEXT NOT NULL,        -- self-declared; no authentication exists
    reason           TEXT NOT NULL,
    reason_code      TEXT,
    original_total   INTEGER,
    approved_total   INTEGER,
    revalidation     TEXT,
    posted           INTEGER NOT NULL DEFAULT 0,
    dry_run          INTEGER NOT NULL DEFAULT 0,
    accounting_id    TEXT,
    outcome          TEXT,                 -- posted | conflict | failed | uncertain | ...
    outcome_detail   TEXT,
    created_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_tasks (
    file             TEXT PRIMARY KEY,
    state            TEXT NOT NULL,        -- pending | approving | posted | dry_run_approved
                                           --        | rejected | returned | conflict
                                           --        | failed | uncertain
    reviewer         TEXT,
    reason           TEXT,
    accounting_id    TEXT,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_drafts (
    file             TEXT PRIMARY KEY,
    reviewer         TEXT,
    reason           TEXT,
    approved_total   INTEGER,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    action           TEXT NOT NULL,        -- reset_state | reopen | ...
    detail           TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
"""

# Columns added after the first release. `conn` from an older run still opens:
# SQLite has no IF NOT EXISTS for columns, so add them when they are missing.
MIGRATIONS = (
    ("documents", "result_json", "TEXT"),
    ("reviews", "reason_code", "TEXT"),
    ("reviews", "dry_run", "INTEGER NOT NULL DEFAULT 0"),
    ("reviews", "outcome", "TEXT"),
    ("reviews", "outcome_detail", "TEXT"),
    ("review_tasks", "approved_total", "INTEGER"),
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, column, decl in MIGRATIONS:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.commit()
    return conn


def record_document(conn: sqlite3.Connection, *, file: str, file_sha256: str,
                    partner_code: str | None, invoice_number: str | None,
                    issue_date: str | None, total_amount: int | None,
                    content_key: str, extraction_method: str, state: str,
                    reasons: list[str], decision: dict,
                    result: dict | None = None) -> None:
    ts = now()
    existing = conn.execute("SELECT first_seen_at FROM documents WHERE file = ?",
                            (file,)).fetchone()
    conn.execute(
        """INSERT INTO documents (file, file_sha256, partner_code, invoice_number, issue_date,
                                  total_amount, content_key, extraction_method, state, reasons,
                                  decision_json, result_json, first_seen_at, last_run_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(file) DO UPDATE SET
              file_sha256=excluded.file_sha256, partner_code=excluded.partner_code,
              invoice_number=excluded.invoice_number, issue_date=excluded.issue_date,
              total_amount=excluded.total_amount, content_key=excluded.content_key,
              extraction_method=excluded.extraction_method, state=excluded.state,
              reasons=excluded.reasons, decision_json=excluded.decision_json,
              result_json=coalesce(excluded.result_json, documents.result_json),
              last_run_at=excluded.last_run_at""",
        (file, file_sha256, partner_code, invoice_number, issue_date, total_amount,
         content_key, extraction_method, state, json.dumps(reasons, ensure_ascii=False),
         json.dumps(decision, ensure_ascii=False),
         json.dumps(result, ensure_ascii=False) if result is not None else None,
         existing["first_seen_at"] if existing else ts, ts),
    )
    conn.commit()


def get_posting(conn: sqlite3.Connection, content_key: str) -> dict | None:
    row = conn.execute("SELECT * FROM postings WHERE content_key = ?",
                       (content_key,)).fetchone()
    return dict(row) if row else None


def claim_posting_attempt(conn: sqlite3.Connection, *, content_key: str, file: str,
                          partner_code: str, invoice_number: str, payload: dict,
                          commit: bool = True) -> tuple[bool, dict | None]:
    """Persist an ambiguous posting attempt *before* calling POST /invoices.

    This is the single durable claim used by both batch and human review. The
    caller must run it inside a write transaction (BEGIN IMMEDIATE) so two
    concurrent attempts on the same content_key serialize: the winner inserts
    an `uncertain` row with the exact effective payload, and the loser sees it.

    Existing `uncertain` (in-flight/recovery-needed) or `posted` rows are never
    overwritten and return (False, prior). Confirmed rejections may be replaced
    by a fresh attempt. If the API accepts the invoice but the local result
    transaction then fails, this row keeps the partner, invoice number and
    payload (including any approved total) so reconciliation can confirm it
    through GET /invoices without re-posting.
    """
    row = conn.execute("SELECT * FROM postings WHERE content_key = ?",
                       (content_key,)).fetchone()
    prior = dict(row) if row else None
    if prior and prior["status"] in ("uncertain", "posted"):
        return False, prior
    conn.execute(
        """INSERT INTO postings (content_key, file, partner_code, invoice_number,
                                 accounting_id, status, http_status, payload, response, posted_at)
           VALUES (?,?,?,?,NULL,'uncertain',NULL,?,NULL,?)
           ON CONFLICT(content_key) DO UPDATE SET
             file=excluded.file, partner_code=excluded.partner_code,
             invoice_number=excluded.invoice_number, accounting_id=NULL,
             status='uncertain', http_status=NULL, payload=excluded.payload,
             response=NULL, posted_at=excluded.posted_at""",
        (content_key, file, partner_code, invoice_number,
         json.dumps(payload, ensure_ascii=False), now()),
    )
    if commit:
        conn.commit()
    return True, prior


def record_posting(conn: sqlite3.Connection, *, content_key: str, file: str,
                   partner_code: str, invoice_number: str, accounting_id: str | None,
                   status: str, http_status: int | None, payload: dict,
                   response: dict | None, commit: bool = True) -> None:
    conn.execute(
        """INSERT INTO postings (content_key, file, partner_code, invoice_number,
                                 accounting_id, status, http_status, payload, response, posted_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(content_key) DO UPDATE SET
             accounting_id=excluded.accounting_id, status=excluded.status,
             http_status=excluded.http_status, response=excluded.response,
             posted_at=excluded.posted_at""",
        (content_key, file, partner_code, invoice_number, accounting_id, status,
         http_status, json.dumps(payload, ensure_ascii=False),
         json.dumps(response, ensure_ascii=False) if response else None, now()),
    )
    if commit:
        conn.commit()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK for cross-process serialization."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def tx_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    conn = connect(db_path)
    conn.isolation_level = None      # we drive BEGIN/COMMIT ourselves
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def record_review(conn: sqlite3.Connection, *, file: str, action: str, reviewer: str,
                  reason: str, original_total: int | None, approved_total: int | None,
                  revalidation: dict, posted: bool, accounting_id: str | None,
                  reason_code: str | None = None, dry_run: bool = False,
                  outcome: str | None = None, outcome_detail: str | None = None,
                  commit: bool = True) -> int:
    cur = conn.execute(
        """INSERT INTO reviews (file, action, reviewer, reason, reason_code, original_total,
                                approved_total, revalidation, posted, dry_run, accounting_id,
                                outcome, outcome_detail, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (file, action, reviewer, reason, reason_code, original_total, approved_total,
         json.dumps(revalidation, ensure_ascii=False), int(posted), int(dry_run),
         accounting_id, outcome, outcome_detail, now()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def update_review_outcome(conn: sqlite3.Connection, *, review_id: int, posted: bool,
                          accounting_id: str | None, outcome: str,
                          outcome_detail: str | None, commit: bool = True) -> None:
    """Finalize the pre-POST review row in the same transaction as the posting."""
    conn.execute(
        "UPDATE reviews SET posted = ?, accounting_id = ?, outcome = ?, "
        "outcome_detail = ? WHERE id = ?",
        (int(posted), accounting_id, outcome, outcome_detail, review_id),
    )
    if commit:
        conn.commit()


# ------------------------------------------------------------------ review tasks
def ensure_task(conn: sqlite3.Connection, file: str) -> dict:
    """Every document that is waiting for a human gets exactly one task row."""
    conn.execute(
        "INSERT INTO review_tasks (file, state, updated_at) VALUES (?, 'pending', ?) "
        "ON CONFLICT(file) DO NOTHING", (file, now()))
    conn.commit()
    row = conn.execute("SELECT * FROM review_tasks WHERE file = ?", (file,)).fetchone()
    return dict(row)


def get_task(conn: sqlite3.Connection, file: str) -> dict | None:
    row = conn.execute("SELECT * FROM review_tasks WHERE file = ?", (file,)).fetchone()
    return dict(row) if row else None


def claim_task(conn: sqlite3.Connection, file: str, reviewer: str) -> bool:
    """Atomically move pending -> approving. False means someone else got there first.

    The caller must hold a write transaction (BEGIN IMMEDIATE) so that a second
    request blocks here, then sees `approving` and is told the task is taken.
    """
    conn.execute(
        "INSERT INTO review_tasks (file, state, updated_at) VALUES (?, 'pending', ?) "
        "ON CONFLICT(file) DO NOTHING", (file, now()))
    cur = conn.execute(
        "UPDATE review_tasks SET state = 'approving', reviewer = ?, updated_at = ? "
        "WHERE file = ? AND state = 'pending'", (reviewer, now(), file))
    return cur.rowcount == 1


def finish_task(conn: sqlite3.Connection, file: str, state: str, reviewer: str,
                reason: str, accounting_id: str | None) -> None:
    conn.execute(
        "UPDATE review_tasks SET state = ?, reviewer = ?, reason = ?, accounting_id = ?, "
        "updated_at = ? WHERE file = ?",
        (state, reviewer, reason, accounting_id, now(), file))


# ---------------------------------------------------------------------- drafts
def save_draft(conn: sqlite3.Connection, *, file: str, reviewer: str | None,
               reason: str | None, approved_total: int | None) -> None:
    conn.execute(
        """INSERT INTO review_drafts (file, reviewer, reason, approved_total, updated_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(file) DO UPDATE SET
             reviewer=excluded.reviewer, reason=excluded.reason,
             approved_total=excluded.approved_total, updated_at=excluded.updated_at""",
        (file, reviewer, reason, approved_total, now()))
    conn.commit()


def get_draft(conn: sqlite3.Connection, file: str) -> dict | None:
    row = conn.execute("SELECT * FROM review_drafts WHERE file = ?", (file,)).fetchone()
    return dict(row) if row else None


def reviews_for(conn: sqlite3.Connection, file: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM reviews WHERE file = ? ORDER BY id", (file,))]


def all_reviews(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM reviews ORDER BY id")]


def all_postings(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM postings ORDER BY posted_at")]


def all_documents(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM documents ORDER BY file")]


def record_audit(conn: sqlite3.Connection, action: str, detail: str,
                 commit: bool = True) -> int:
    """Append-only: nothing in the pipeline updates or deletes these rows."""
    cur = conn.execute(
        "INSERT INTO audit_log (action, detail, created_at) VALUES (?,?,?)",
        (action, detail, now()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def all_audit(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id")]


def reset(conn: sqlite3.Connection, reason: str | None = None) -> int | None:
    """Clear the working state. `audit_log` survives on purpose.

    A reset is itself an event that has to be explainable later, so the reason is
    written after the wipe and is the one record the wipe cannot remove.
    """
    for table in ("documents", "postings", "reviews", "review_tasks", "review_drafts"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    if reason:
        return record_audit(conn, "reset_state", reason)
    return None
