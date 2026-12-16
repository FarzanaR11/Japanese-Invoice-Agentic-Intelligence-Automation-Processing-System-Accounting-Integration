# Japanese invoice pipeline

Reads the 12 supplier invoices in `take-home/invoices/`, verifies them, and registers only what
passes a deterministic gate into the mock accounting API. Everything else is held for a human, or
refused. `SUBMISSION.md` explains the reasoning; this file is the operator's manual.

Result on this data set: 8 auto-posted, 2 for human review (08, 09), 1 duplicate (07), 1 blocked
(10 — supplier not in the API's fixed master).

## Requirements

- Python 3.12 (developed on 3.12.3, Ubuntu 24.04).
- No network and no API key for the default `replay` mode: the nine model responses are committed
  in `llm_cache/`.
- Port 8080 for the accounting API and 8000 for the review UI.

## Install

```bash
cd "Japanese Invoice Agentic Intelligence Automation System"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## One command

```bash
.venv/bin/python -m app.cli up
```

`up` starts the accounting API and the review UI if they are not already answering, runs the full
batch in `replay` mode, prints the per-file table, the mutually-exclusive category totals, the model
call counters, and a final `GET /invoices` / local-audit comparison. Servers it starts keep running
in the background; logs go to `out/api.log` and `out/ui.log`.

It is safe to run repeatedly. It never re-posts: if the local audit trail says an invoice was posted
and the API has lost it (the API keeps records in memory), the batch reports `local_ahead_of_api` and
stops there.

## The commands

| Command | What it does |
|---|---|
| `.venv/bin/python accounting_api.py` | The unmodified mock API. Port 8080, records in memory. |
| `.venv/bin/python -m app.cli up` | Start API + UI if needed, run the batch, print the summary. |
| `.venv/bin/python -m app.cli batch` | Run the 12 invoices. `--no-post` to decide without posting; `--limit N`. |
| `.venv/bin/python -m app.cli reconcile` | Compare the local audit trail with `GET /invoices`; exits 1 on divergence. Never repairs. |
| `.venv/bin/python -m app.cli ui` | Serve the review UI on http://127.0.0.1:8000 (does not run the batch). |
| `.venv/bin/python -m app.cli audit` | Print the append-only audit log (resets included). |
| `.venv/bin/python -m app.cli state` | Dump the local posting rows as JSON. |
| `.venv/bin/python -m app.cli reset-state --reason "…"` | Wipe working state and write the reason into the audit log. `--reason` is required. |
| `.venv/bin/python -m app.cli parse <file>` | Extract and verify one file without posting. |

## Tests

```bash
.venv/bin/python -m pytest -q
```

139 tests pass (1 warning, about 20–30 s): fully offline, no network and no model calls. The
warning is the pre-existing Starlette/httpx deprecation warning. The accounting API is stubbed at
the `submit` boundary where a write path is being proven; provider fallback is covered by mocked
tests, not a live invoice-image check.

## Dry run vs real approval in the UI

The review UI is **dry-run by default**.

| `UI_DRY_RUN` | Approve & post does |
|---|---|
| `1` (default) | Runs every check, writes an audit row with `dry_run=1` and `posted=0`, posts nothing. The task stays `pending` so a real approval is still possible. |
| `0` | Same checks, then `POST /invoices`, and writes the audit row and the posting in one transaction. |

```bash
# rehearsal (default)
.venv/bin/python -m app.cli ui

# real approvals enabled
UI_DRY_RUN=0 .venv/bin/python -m app.cli ui
```

Reject and Return to supplier never post in either mode. Invoice 10 (blocked) and 07 (duplicate)
have no approval path at all. Approving an invoice registers the verified amounts; it does not
authorise or change payment, and no screen accepts bank details.

## Cached replay vs live model calls

| Mode | How to select | What happens |
|---|---|---|
| `replay` (default) | nothing, or `LLM_MODE=replay` | Every scan is looked up in `llm_cache/` by `sha256(file, page, prompt version, model)`. Nine responses are committed, so the batch reproduces with **0 network calls and no key**. A cache miss in replay mode raises instead of calling the API. |
| `live` | `LLM_MODE=live` plus `GEMINI_API_KEY` in `.env` | Scans are sent to `gemini-3.5-flash-lite` (one call per page) and each response is written to `llm_cache/` immediately. On transient Gemini failures only (HTTP 429, 5xx, timeout, connection error), one fallback attempt uses `OPENROUTER_API_KEY` with the free vision model `google/gemma-4-31b-it:free` (override with `OPENROUTER_MODEL`, which must end in `:free`). 400/401/403/404 and validation failures never fall back. Text PDFs never call the model. `MAX_MODEL_CALLS_PER_RUN` (default 25) aborts the run loudly if exceeded. |

`GEMINI_API_KEY` and `OPENROUTER_API_KEY` are only ever read from `.env` (gitignored) or the
environment, never logged or printed. Provider and model metadata are stored with each cached
vision extraction. If both providers fail, the invoice is held for human review instead of being
posted. `gemini-3.6-flash` is reserved for a single final-quality pass and is not used by the batch,
the CLI, the UI or the tests.

A live text-only OpenRouter check on 2026-12-16 authenticated successfully but returned HTTP 429
(temporary upstream rate limit on the free model). Live invoice-image fallback has not been
verified live; it is covered only by mocked tests.

## Screenshots / Evidence

`screenshots/` contains four local review-UI captures. They document the test/mock accounting API
workflow and UI decisions; they are not evidence of production accounting transactions.

- `dashboard.png` — review queue/dashboard after the test run: 10 registered in the local mock
  accounting API, 10 local audit rows, invoices 08/09 posted, 07 duplicate and 10 blocked.
- `invoice_10 blocked_unknown supplier.png` — invoice 10 blocked because the supplier is not in
  the fixed test partner master; no approval path is offered.
- `invoice_07 duplicate detection.png` — invoice 07 duplicate read-only detail with failed-check
  and duplicate-match evidence against the existing content key.
- `invoice_08 bank-change warning_human review.png` — invoice 08 handwritten payment-note
  warning (`applied: false`), human-review approval, local test posting result (`ACC-0009`) and
  audit trail.

## What is committed, what is not

- `llm_cache/` — committed on purpose, so replay needs no key.
- `out/evidence_c_d/` — the preserved Checkpoints C/D reports, screenshots and SQLite snapshot.
- `out/app.db` — **not** committed: local working state, recreated by `batch`.
- `.env` — **not** committed.

## Reading the result

- `out/app.db` holds the durable audit trail: documents, postings (with the exact payload sent),
  reviews, review tasks, drafts, and the reset log.
- `reconcile` tells you whether the API and the audit trail agree. A divergence is evidence of data
  loss, not something to patch automatically.
