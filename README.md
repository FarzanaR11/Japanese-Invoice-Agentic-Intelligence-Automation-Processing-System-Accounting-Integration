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

77 tests, about 6 s, no network, no model calls. The accounting API is stubbed at the `submit`
boundary where a write path is being proven.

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
| `live` | `LLM_MODE=live` plus `GEMINI_API_KEY` in `.env` | Scans are sent to `gemini-3.5-flash-lite` (one call per page) and each response is written to `llm_cache/` immediately. Text PDFs never call the model. `MAX_MODEL_CALLS_PER_RUN` (default 25) aborts the run loudly if exceeded. |

`GEMINI_API_KEY` is only ever read from `.env` (gitignored) or the environment, never logged or
printed. `gemini-3.6-flash` is reserved for a single final-quality pass and is not used by the batch,
the CLI, the UI or the tests.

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
