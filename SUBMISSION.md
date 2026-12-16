# Submission

- Name: Farzana Rahman
- Submission date (YYYY-MM-DD): 2026-12-16
- Hours actually spent: 6 hours
- Repository / how to run it: this directory. `.venv/bin/python -m app.cli up` (or
  `python -m app.cli up`) starts the accounting API (port 8080) and review UI (port 8000) if
  needed, runs the 12-invoice batch in `replay` mode, and compares local state with the API.
  Individual commands: `python -m app.cli batch` runs the 12 invoices and posts only what the
  gate approves; `python -m app.cli reconcile` compares the local audit trail with the API;
  `python -m app.cli audit` prints the append-only audit log (including `reset-state --reason`);
  `python -m app.cli ui` serves the review UI on http://127.0.0.1:8000. Start
  `python accounting_api.py` first (unmodified, port 8080) if running commands individually.
  `LLM_MODE=replay` (the default) uses the committed `llm_cache/` and never calls the network, so
  the whole batch reproduces with no API key. `LLM_MODE=live` needs `GEMINI_API_KEY` in `.env`.
  The UI is dry-run by default (`UI_DRY_RUN=1`): validations and audit rows are real, nothing is
  posted. Set `UI_DRY_RUN=0` to let an approval reach `POST /invoices`.
  Tests: `.venv/bin/python -m pytest -q` (final verified count: **139 passed, 1 warning**,
  offline — no network, no model calls; browser QA is separate manual verification).

## 1. Understanding the request

The client describes a typing problem: 12 supplier invoices a month, keyed by hand, backlog at
month end, and a re-keyed invoice that reached the books twice.

I did not build a faster typist. A wrong number in the accounting system is worse than a late
one, and the mock API accepts any total that adds up internally — it cannot tell that the total
is not what the paper says. So the problem I set out to solve is **the decision**: for each
document, post it, hold it for a human, or refuse it, and be able to show why. Extraction is the
easy half and the half that fails quietly. The gate, the audit trail and the duplicate rule are
the product.

Concretely, a document is posted only when the money reconciles to the printed lines, the supplier
is identified by 登録番号 *and* name against the master, and the invoice number and issue date come
from a deterministic parse (text PDFs) or from a model transcription with confidence ≥ 0.85 and a
valid shape (scans). Everything else is a review case or a refusal — never a guess.

## 2. What you would have asked the client

| What you wanted to ask | The assumption you made | Why |
|---|---|---|
| What counts as "verified" before a posting? | Money must reconcile to the printed lines *and* satisfy the API's own floor rule; supplier from 登録番号 + name; number/date from deterministic parse, or ≥ 0.85 confidence plus a format check on scans. | The brief asks for verification but sets no threshold. A gate with no stated rule cannot be audited, and a silent threshold is how bad postings get in. |
| Do scans without a text layer need OCR? | No. Render the page and let a vision model transcribe it. "No text layer" is a property of the file, not a defect in the invoice. | The brief says a missing text layer must never by itself send an invoice to review. Routing on technique rather than evidence would hold every scan forever. |
| Is a re-scan of the same invoice a duplicate? | Yes, if partner + invoice number + issue date + total match, regardless of file bytes. | The client's incident was a re-keyed invoice, not a re-uploaded file. A hash comparison would have passed the incident straight through. |
| A hand-written bank change on a scan — apply it? | Never. Record it as an annotation, route the document to review, and store no replacement account number anywhere. | Changing payment details from a photo is unrecoverable if the handwriting is misread, and the accounting API has no field for it anyway. |
| Tax that does not match the printed rate — floor or half-up? | The API floors (that is its rule). A supplier whose document internally adds up but rounds half-up is a *rounding difference*. A document whose own lines contradict each other is a *data error*. | These two look almost identical numerically and need opposite handling. Conflating them turns a supplier mistake into an automatic correction. |
| Supplier not in the master (invoice 10)? | Block. Do not invent a partner code, do not post "on account". | Without a partner code there is no correct posting, and a wrong code silently corrupts a supplier ledger. |
| The mock API keeps records in memory and loses them on restart. Repair that? | No. Report the divergence, leave local state alone, and require an operator. | Auto-repairing destroys the evidence that the books lost data, and would re-post anything that had genuinely been deleted. |
| Who may approve a held invoice? | A named reviewer typed into the review page (or the CLI). The identity is **self-declared and unverified** — there is no authentication behind it. | Section 6 of the brief asks for human judgement on 08/09; this submission provides the mechanism and the audit row, not an identity provider. |
| May the UI "fix" the API count after the restart? | No. It shows the divergence, keeps a read-only count, and offers no re-post action. | Re-posting to make the numbers agree would hide the data loss that the restart test was meant to expose. |

## 3. Scoping decisions

**What you built**

1. Text-PDF parser (pymupdf only, column-aware, multi-page) — deterministic, no model, full
   evidence (page + bbox) per field.
2. Vision extraction for scans and images, one call per page, every response cached to disk the
   moment it arrives, hard per-run call budget that raises instead of continuing.
3. Reconciliation gate: line maths, subtotal, tax per rate code floored to the API's rule, total,
   dates — plus the distinction between `printed_total_inconsistent` and `supplier_rounding_differs`.
4. Supplier matching on 登録番号 first, then exact/alias name (RapidFuzz), with the printed name
   kept verbatim.
5. Critical-field confirmation policy and a mutually exclusive decision state machine
   (`approved | blocked | duplicate | needs_review`).
6. Duplicate detection on a normalised content key, not a file hash.
7. SQLite audit trail (documents, postings, reviews, review tasks, drafts) and a `reconcile`
   command that never repairs.
8. Review UI: one server-rendered FastAPI page per document, vanilla JS, no build step. The invoice
   image sits beside the extracted fields, the failed checks with expected vs received values, and
   the decision reason. Actions are Approve & post, Reject (reason code), Return to supplier and
   Save & next. A money edit requires a reason, shows printed vs corrected, and logs the
   reviewer name, timestamp and reason. The page renders the stored extraction as-is, so the UI
   cannot drift from what the gate decided, and every action goes back through the same reviewer
   code path (revalidation, claim, audit) rather than reimplementing it in the browser.
9. 139 tests in the final offline suite (**139 passed, 1 warning**; `.venv/bin/python -m pytest -q`):
   the automated review-UI cases the brief names (approve, reject, return, invalid money edit,
   failed re-validation, double click, two simultaneous approvals) plus reconciliation, both
   rounding cases, duplicate-by-content, idempotent re-runs, batch `review_tasks` creation for
   `needs_review` only, API error mapping and crash-recovery reconciliation, budget and replay
   guards, negative controls, a synthetic held-out arithmetic test (no new vision call), one
   stub-API write-path test each for 08 and 09, 17 mocked provider-fallback tests, and 19 mocked
   batch-safety tests (uncertain outcomes, reconciliation, atomic claims, partial completion).
   Browser QA is a separate manual pass (Section 5).

**What you left out, and why**

- *Editing line items, or any free-form field, in the UI.* The only corrections that matter for
  these 12 are "the total is wrong" (09) and "the supplier must reissue" (08/09). Both are covered
  without letting anyone rewrite the arithmetic the gate re-checks.
- *Bounding-box highlighting in the UI.* The evidence is already stored per field; drawing it is
  presentation work, and the page shows the rendered document beside the values instead.
- *An approval path for a blocked document (10).* Offering one would mean guessing a partner code.
  The page shows the missing master data and exports it as CSV; Re-check stays disabled until the
  accounting master really contains that supplier.
- *A confirmation tick box for 08.* A tick is not a reason. The form has no checkbox, and posting
  stays unavailable until a human types a reason, which is logged with their name and the time.
- *Vision re-extraction of text PDFs as a second opinion.* Doubles cost to re-check what a
  deterministic parse already decided; the reconciliation gate is a better second opinion.
- *ETag/If-Match idempotency keys.* The API has no such contract, so idempotency is enforced
  locally on the content key and verified by re-running.
- *Email/mailbox ingestion, multi-currency, 軽減税率 bookkeeping beyond code selection.*

Order was deliberate: gate and audit trail first, because they are what makes an automatic posting
defensible; extraction breadth second; presentation last.

## 4. Design and technology choices

```
file ──classify──┬─ text layer ──► deterministic parser (0 model calls) ──┐
                 └─ scan/image ──► render page ──► Gemini vision (cached) ─┤
                                                                          ▼
                        partner match (登録番号 + name) ──► reconciliation ──► critical-field
                                                                              confirmations
                                                                                   │
                        duplicate check (content key) ─────────────────────────► decision
                                                                                   │
                        approved ──► payload (no bank fields) ──► POST /invoices ─┤
                        blocked / duplicate / needs_review ──► audit trail, no POST
```

- **pymupdf for text PDFs.** The text layer gives exact characters and coordinates; three of the
  twelve are text PDFs and any model call on them would be pure risk. Column bucketing by x-centre
  handles the shared right-hand column (totals, tax lines) without a template per supplier.
- **Gemini vision for scans, one call per page.** Chosen over Tesseract (no Japanese handwriting,
  no tables) and over a hosted document-AI service (per-page pricing, another vendor's schema, and
  I would still have to write the same reconciliation gate). `gemini-3.5-flash-lite` is what the
  iteration ran on: cheap, fast, and good enough on clean scans. `gemini-3.6-flash` is reserved for
  one final-quality pass and is not used by the batch, the CLI or the tests.
- **Provider configuration and fallback.** Gemini remains primary (`GEMINI_MODEL`, default
  `gemini-3.5-flash-lite`, sent to `v1beta/models/{model}:generateContent` with `GEMINI_API_KEY`).
  On transient provider failures only — HTTP 429, 5xx, timeout or connection error — the pipeline
  makes at most one fallback attempt through OpenRouter using dedicated `OPENROUTER_API_KEY` and
  the free vision model `google/gemma-4-31b-it:free` (override with `OPENROUTER_MODEL`, which must
  end in `:free`; paid models are rejected). HTTP 400/401/403/404, malformed responses, invalid
  invoice data and deterministic validation/reconciliation failures never fall back. Provider and
  model are recorded per extraction page; if both providers fail the invoice is held as
  `extraction_failed` for human review and never posted. A live text-only OpenRouter check on
  2026-12-16 authenticated successfully but returned HTTP 429 (temporary upstream rate limit on
  the free model); live invoice-image fallback has been verified only with mocked tests, not live.
- **The model transcribes, the code decides.** The prompt forbids arithmetic ("do not calculate,
  correct, round or reconcile"), and the response schema has no computed fields. All money checks
  are integer arithmetic in Python against the API's floor rule.
- **Cache on disk, keyed by content.** `sha256(file_sha256, page, prompt_version, model)`. Written
  immediately, so a crash or a fixed parser bug costs zero extra calls, and the whole batch is
  reproducible in `replay` mode with no key. Committed on purpose.
- **SQLite for state.** The API keeps records in memory; the audit trail must not. One file, no
  server, and the unique content key gives idempotency at the storage layer as well as the gate.
- **The review UI is a thin surface over the same decision code.** FastAPI + Jinja, no JavaScript
  framework: the page renders the stored extraction and posts a form back to `app.review`, which
  re-runs every check, claims the task inside `BEGIN IMMEDIATE`, and writes the audit row in the
  same transaction as the posting. The double-click guarantee is therefore server-side — a browser
  button guard is a nicety, not the control — and two simultaneous approvals block on the
  transaction, with the loser told who already decided. `UI_DRY_RUN=1` is the default, so the demo
  exercises validations and audit rows without money leaving the building.
- **Rejected:** hashing files for duplicate detection (defeated by a re-scan), letting the model
  compute tax (it cannot be audited), auto-correcting a 1-yen gap (that is a supplier question, not
  an arithmetic one), and repairing local/API divergence automatically (it hides data loss).
- **Rejected in the UI:** a checkbox instead of a typed reason for 08, an approval button on a
  blocked or duplicate document, any bank/account field, and any action that re-posts behind an
  operator's back to "fix" the API count.

## 5. How you used AI, and how you checked it

**What you delegated to AI**

The implementation was written with an AI coding agent under explicit constraints that I set from
the brief: never modify `TAKE_HOME.md`, the fixtures or `accounting_api.py`; no Tesseract; a call
budget that fails loudly; never log the API key; cache every response immediately; report true
outcomes rather than predicted ones. Each checkpoint ended with me reading the diff, not the
summary.

**How you verified the output**

Verification has two distinct layers, kept separate here so the counts are not conflated:

- **Final automated checkpoint:** the final verified pytest run was 139 tests (**139 passed,
  1 warning**) with `.venv/bin/python -m pytest -q`, run offline with no network or model calls
  (the warning is the pre-existing Starlette/httpx deprecation warning). Those tests cover the
  automated review-UI cases the brief names, reconciliation, both rounding cases,
  duplicate-by-content, idempotent re-runs, batch `review_tasks` creation, batch/human posting
  error mapping and crash recovery, budget and replay guards, negative controls, a synthetic
  held-out arithmetic test (no new vision call), one stub-API write-path test each for 08 and 09,
  17 mocked provider-fallback tests, and 19 mocked batch-safety tests. The provider-fallback
  tests mock both providers for Gemini success, transient failures → OpenRouter success,
  non-fallback 4xx, both-failure safe review, text/image paths, invalid fallback data and paid
  model rejection; live invoice-image fallback was not verified live (the one live text-only
  OpenRouter check authenticated but returned HTTP 429 upstream rate limit).
- **Separate manual browser QA:** I drove the running UI in headless Chrome against
  `python -m app.cli ui` and read the rendered pages: queue, 08's annotation panel, 09 before
  and after the rehearsal, and later the approved states. Screenshots are in `out/screenshots/`
  (including the browser-QA pass in `out/screenshots/qa/`). This is manual evidence, not part
  of the 139-test automated count; its unresolved findings are limitations recorded in
  Section 7 and are not fixed here.
- **Manual document and arithmetic review:** I opened all eight automatically posted invoices
  and compared the extracted total, subtotal, tax and supplier against the paper, line by line,
  at 3× zoom. That is how 09's 1-yen gap was caught, and how the handwritten annotation on 08
  was found. I re-derived every automatically posted total by hand across the 8 auto-posted
  invoices (01, 02, 03, 04, 05, 06, 11, 12): 304,000 + 30,400 = 334,400 (01);
  1,419,080 + 141,908 = 1,560,988 (02); 75,840 + 6,067 and 39,500 + 3,950 = 125,357 (03);
  219,000 + 21,900 = 240,900 (04); 397,000 + 39,700 = 436,700 (05); 93,000 + 9,300 = 102,300
  (06); 113,700 + 11,370 = 125,070 (11); 540,000 + 54,000 = 594,000 (12).
- **Human approvals:** after the 8 automatic postings, named human reviewers approved 08
  (→ `ACC-0009`, ¥118,936 unchanged) and 09 (→ `ACC-0010`, printed ¥147,497, approved
  ¥147,496) through the review path. I inspected the resulting `reviews`, `review_tasks` and
  `postings` rows in `out/app.db`: final count is 8 automatic + 2 human = 10 registrations.
- **API rules and negative controls:** trusted the API as the oracle: read `_check_shape` and
  `_check_business_rules` before writing the payload builder, and mapped batch-path 409 and 422
  to different outcomes with tests. Corrupting one line amount on `invoice_01.pdf` (`150,900`)
  causes four checks (`line_math`, `subtotal`, `tax`, `total`) to fail; deleting a line amount
  fails `line_amounts` instead of crashing; and a review approval of `147,500` on
  `invoice_09.pdf` is refused by revalidation.
- **Held-out verification:** tested with a synthetic arithmetic invoice (mixed 8% and 10% tax
  rates plus a negative discount line); no new vision model run was made in order to respect
  the call budget.
- **Replay idempotency:** re-ran the batch with the cache in `replay` mode: 0 model calls,
  0 new postings, identical accounting IDs.

**Screenshot evidence (`screenshots/`)**

The four PNGs in `screenshots/` are local review-UI captures of the test/mock accounting API
workflow; they are not production accounting transactions.

| File | What the capture shows |
|---|---|
| `dashboard.png` | Review queue/dashboard after the test run: 10 registered in the local mock accounting API and 10 local audit rows, with 08/09 posted, 07 duplicate and 10 blocked. |
| `invoice_10 blocked_unknown supplier.png` | Invoice 10 blocked because the supplier is not in the fixed test partner master; no approval path is offered. |
| `invoice_07 duplicate detection.png` | Invoice 07 duplicate read-only detail with failed `line_amounts` and duplicate-match evidence against the existing content key. |
| `invoice_08 bank-change warning_human review.png` | Invoice 08 handwritten payment-note warning (`applied: false`), human-review approval, local test posting result (`ACC-0009`) and audit trail. |

**A case where the AI got it wrong**

Invoice 08. The model transcribed `普通 1234567` and the handwritten `5 に変更` into a single
merged string, which reads as if the account number were `1234567 5`. I read the scan myself: the
old number is struck through in red pen and the replacement is written beside it. The merge is
exactly the failure mode that makes handwriting dangerous, so the pipeline never turns that string
into a field: it is stored as an annotation, `applied: false`, and the document is routed to
human review rather than auto-posted.
The second case is my own reasoning: I first classified 09 as `supplier_rounding_differs`, then
checked the two printed tax figures against each other and saw the document contradicts itself
(134,088 + 13,408 ≠ 147,497), which is a data error, not a rounding convention. The label was wrong
and the code now distinguishes the two by testing whether the document is self-consistent.

## 6. Integrating with the accounting system

| Invoice | Result | How you handled it |
|---|---|---|
| 01 | posted automatically, ACC-0001 | Text PDF. 3 lines, 304,000 + 30,400 = 334,400. |
| 02 | posted automatically, ACC-0002 | Text PDF, 2 pages, 26 lines; totals and the お支払期日 label sit on page 2, so the parser reads every page and takes each field from where it is printed. |
| 03 | posted automatically, ACC-0003 | Two tax rates (8% and 10%). Tax computed per code and floored: 6,067 + 3,950 = 10,017; total 125,357. |
| 04 | posted automatically, ACC-0004 | Scan with a handwritten 受領 1/20 経理 stamp. Transcribed as an annotation, not a bank change, so posting was not blocked. |
| 05 | posted automatically, ACC-0005 | Scan with 式 lines that carry no quantity or unit price; the line amount is still checked, so the reconciliation is unaffected. |
| 06 | posted automatically, ACC-0006 | Printed name ヤマダ製作所 vs master 株式会社山田製作所. Matched on 登録番号 T1010001000101, not fuzzy name alone. |
| 07 | duplicate, not posted | A re-scan of 01: different bytes, same partner + number + issue date + total. Caught on the content key, so the API never saw it. |
| 08 | approved by human, ACC-0009 | Scan held for review because of a handwritten note: printed account number struck through, `5 に変更` written beside it. Recorded as an annotation with `applied: false`; no replacement account number is extracted, normalised or stored, and the bank change is not applied or sent. A named reviewer approved registration of the verified amount **¥118,936 unchanged** (original total = approved total; no money edit), with a typed reason noting the handwritten change, that payment details are not validated or changed here, and that it must be confirmed with the supplier before payment. Posted as `ACC-0009`. The UI states that approval covers registration of the verified amounts only and requires the typed reason (no tick box). This is the human-review boundary: a human must call the supplier. |
| 09 | approved by human, ACC-0010 | Held for review: the printed total **¥147,497** contradicts the printed subtotal and tax (**134,088 + 13,408 = 147,496**), so `printed_total_inconsistent`, and the API can only accept 147,496 (147,497 is unpostable). A named reviewer explicitly approved the corrected total **¥147,496** with a typed reason recording the one-yen correction; every check is re-run before posting. The retained review record keeps the printed original **¥147,497**, approved total **¥147,496**, reviewer, reason, UTC timestamp, revalidation checks and `ACC-0010` (`reviews` row, `review_tasks` state `posted`, `postings` row). Earlier dry-run/return history from Checkpoint C/D remains in `out/evidence_c_d/app.db`. |
| 10 | blocked, not posted | 新星ロジスティクス株式会社 / T9090009000909 is not in the master. Identified, refused, nothing posted — no partner code was guessed. |
| 11 | posted automatically, ACC-0007 | 令和8年2月5日 and 令和8年3月31日 converted to 2026-02-05 / 2026-03-31; 113,700 + 11,370 = 125,070. |
| 12 | posted automatically, ACC-0008 | Discount line (△30,000) handled as printed: 540,000 + 54,000 = 594,000. |

**Registration is not payment authorisation.** A posting registers the verified amounts in the
accounting system. It does not authorise, schedule or change a payment, and the payload has no bank
field: `build_payload` refuses any key containing bank/account/payee terms, and no screen accepts
one. The two steps are separate on purpose, and the 08 screen says so in as many words.

**Where the reviewer comes from.** The review form and the review command require a reviewer string
and a reason, and write both, with a UTC timestamp, the original total and the approved total, into
`reviews`. That string is **self-declared**: there is no authentication, no directory lookup and no
session behind it, so it records who *claimed* the decision, not who made it. Real deployment needs
an authenticated approver before this table can be treated as evidence.

**Registered count, stated exactly.** The final verified state is **10** registrations in the
accounting API: **8 automatic postings** from the clean `replay` batch (`ACC-0001`–`ACC-0008`:
`01`, `02`, `03`, `04`, `05`, `06`, `11`, `12`) plus **2 human-authorized postings** (`08` →
`ACC-0009`, `09` → `ACC-0010`, approved through the review path with a typed reason and
reviewer name; see Section 6). So **10 is not 10 automatic postings**: it is 8 automatic + 2
human. `07` (`duplicate`) and `10` (`blocked`) remain unposted. The final rows are in
`out/app.db` (`postings` has 10 rows including `ACC-0009`/`ACC-0010`; `reviews` and
`review_tasks` retain both human decisions, including 09's printed ¥147,497 vs approved
¥147,496).

Historical test checkpoints (not the final count): at the earlier clean-`replay` checkpoint the
real API held **8** records while `08`/`09` were still `needs_review`; earlier still, after the
in-memory API was restarted it held **0** records against **8** local postings, and `up` /
`reconcile` reported `local_ahead_of_api` (`discrepancy: True`, exit 1) without reposting. A
fresh-clone replay test at commit `f73b09c` (new venv, no `.env` or API key) reproduced the same
8-posted / 2-review / 1-duplicate / 1-blocked batch with 0 model calls. Those **8-record** and
**0-record** figures are historical only. Earlier Checkpoint C/D logs, screenshots and SQLite
state remain preserved in `out/evidence_c_d/` (commit `f73b09c`), and the reset actions are
recorded in the append-only `audit_log` (`python -m app.cli audit`).

## 7. Cost, limits, and risk in production

- **Cost per invoice:** ≈ **$0.0024** for a scan (one page: 1,353 prompt + 1,092 image + ~650 output
  tokens on `gemini-3.5-flash-lite` at $0.30/M input and $2.50/M output). **$0** for a text PDF,
  which makes no model call. Checkpoint C's six calls cost $0.0142; all nine calls so far, $0.0211.
- **Monthly cost at 1,000 invoices per month:** ≈ **$2.40** if every invoice were a one-page scan —
  less in practice, since text PDFs are free, and a multi-page scan costs one call per page. The
  human-review minutes dominate: at 1,000/month, even a 5% review rate is ~50 documents.
- **Processing time per invoice:** text PDF ≈ **0.1 s** end to end (about 5 ms to parse 26 lines;
  the rest is three small API calls); scan ≈ **5–7 s**, almost all of it the model call (5.6 s
  measured end to end on a single-page scan while choosing a model). The full 12-file batch, all
  cache hits, runs in 2.2 s including interpreter start. Review UI: the queue renders in
  **20–40 ms** and a document page in **40 ms** (local, no model call — it reads the stored
  extraction).
- **Where this breaks first:** skewed or photographed scans. Invoice 07 is such a scan: its first
  line's amount is displaced by the skew and the model returned it as a separate, description-less
  line, which `line_amounts` flags as a failure. It did not matter here because 07 is a duplicate,
  but a *new* invoice in that condition would go to review every time — safe, and expensive in
  human time. Second failure mode: a wrong total that still reconciles to the extracted lines
  (a misread digit read consistently) cannot be caught by arithmetic; only the supplier master,
  the duplicate key and a human can catch it. Third: the reviewer identity is self-declared, so the
  audit trail proves *what* was decided, not *who* decided it. Fourth: the UI has no CSRF token and
  no login; it binds to localhost and is single-operator by design. A real deployment needs SSO, a
  CSRF token, and an approval permission — the transaction and audit code underneath does not
  change, but none of that exists here.
- **Known coverage gaps and unfixed limitations.** The final automated suite (139 tests) is
  not exhaustive. It **does** cover mocked Gemini/OpenRouter error paths and batch/claim safety,
  but it does **not** cover: live provider or invoice-image fallback (the one live text-only
  OpenRouter check hit HTTP 429 upstream after successful authentication); low-confidence
  extraction thresholds (the ≥ 0.85 rule is in code, but boundary/low-confidence behaviour is
  untested); prompt injection or adversarial instructions embedded in documents; every Japanese
  era-date conversion or partner-matching branch (only the fixture/test cases are exercised); or
  browser hotkeys. In the separate manual browser QA, the `j` (next), `k` (previous) and `r`
  (focus reject reason) hotkeys did not work; only `a` (approve) worked. The automated hotkey
  test only checks that the keydown guard is present in the page, not that the hotkeys function.
  These hotkey defects are **not fixed**.
- **How you would find out if something was registered incorrectly:** `python -m app.cli reconcile`
  compares the local audit trail with `GET /invoices` and exits non-zero on any divergence; every
  posting row carries the exact payload that was sent and the API response; every held document
  carries its reasons and evidence; and each model response is frozen in `llm_cache/`, so a wrong
  extraction can be traced back to the exact transcription that produced it. What is missing is an
  external check (supplier statement or bank debit), which is the only thing that catches a
  consistently misread digit.

## 8. What you would do with another 8 hours

1. **Authenticated review identity (SSO) and a CSRF token.** The UI records a typed name; that is
   enough to prove the decision *was* made by a person at a time, not to prove *which* person. This
   is first because it is the difference between an audit trail and a claim, and it is small: the
   reviewer field becomes a session subject, the transaction and audit code stay as they are.
2. **Deskew and per-page quality scoring before extraction**, so photographed invoices like 07 stop
   losing line amounts. Second because it converts a recurring review cost into an automatic pass,
   and the failing case is already measured.
3. **An external reconciliation feed** (supplier statement or bank debit) to catch the one class of
   error this design cannot: a digit misread consistently on both the line and the total, and to
   make the local/API divergence observable without an operator reading a report. It depends on
   systems outside this repository.
