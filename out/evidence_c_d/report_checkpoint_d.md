# Checkpoint D — review UI evidence log

Scope: one server-rendered FastAPI review page, vanilla JS, no framework, no build step.
The accounting API is the unmodified `accounting_api.py` (sha256
`e2275d13ef576edbaa2e3fc83ee68188165a9a351470978116cc378b2092f177`).

Model rule: this checkpoint made **0 model calls**. The UI reads the extraction already stored in
`out/app.db` by the batch; `llm_cache/` still holds the same 9 entries (latest mtime 14:24:05, from
Checkpoint C). `gemini-3.6-flash` was not used.

## 1. What the page does

| Surface | Behaviour |
|---|---|
| `/` | Queue: all 12 files with gate decision, reasons, review state. 08 and 09 are actionable; 10 is blocked; 07 is a read-only duplicate; the 8 auto-posted files are read-only. |
| `/d/{file}` | Rendered page 1 of the original document beside identity, printed money, line table, failed/warning checks with expected vs received, the gate decision, the critical-field table, the annotation panel (08), the decision form, and the audit trail. |
| Approve & post | Re-runs every check against the amount to be registered, claims the task in `BEGIN IMMEDIATE`, writes the audit row and the posting in the same transaction. Refuses if any check fails. |
| Reject | Requires `reason` + reason code (`amount_mismatch`, `supplier_identity`, `illegible`, `duplicate_suspected`, `other`); posts nothing. |
| Return to supplier | Requires `reason`; posts nothing; the item is closed. |
| Save & next | Stores a draft and moves on; does not decide, does not post. |
| Money edit | `approved_total` is validated as an integer, re-reconciled, refused if it still does not add up. The printed total is always kept in `original_total`. |
| Hotkeys | `j`/`k` next/previous, `a` approve, `r` focus the reject reason. Disabled when the event target is an input, textarea, select or contenteditable. |
| Mode | `UI_DRY_RUN=1` (default): same validations, same audit row, no POST. `UI_DRY_RUN=0` enables the real write. |

Idempotency is server-side, not a disabled button: `claim_task` moves the row `pending -> approving`
inside a write transaction; a second request blocks on SQLite, then sees a non-pending state and is
told who already decided. The browser guard (`data-once`) is only there to avoid a pointless round
trip.

## 2. Screenshots

| File | What it shows |
|---|---|
| `out/screenshots/queue.png` | The queue after the rehearsal: 08/09 `needs_review`, 10 `blocked`, 07 `duplicate`; API 0 / local 8 divergence reported; counts line says 1 decision on record, 1 rehearsal. |
| `out/screenshots/invoice_09_dry_run.png` | 09 after the dry run: printed 147,497, API-consistent 147,496, `printed_total_inconsistent`, prefilled corrected amount with "printed 147,497 → registering 147496", audit rows #1 (return) and #2 (rehearsal). |
| `out/screenshots/invoice_08_bank_change.png` | 08: the annotation panel (`applied: false`, "does not validate or change payment details"), the reason requirement, and the absence of any bank field. |

Captured with headless Chrome 159 at 1500 px wide.

## 3. Per-invoice behaviour (observed, not planned)

### Invoice 08 — registration only, reason required

- Page states: "Approval covers registration of the verified amounts only. It does not validate,
  change or authorise payment details."
- There is **no checkbox**; Approve is a normal submit and the reason field is required
  (`MIN_REASON_CHARS = 8`).
- `post.build_payload` refuses keys containing bank/account/payee; the 08 write-path test asserts the
  payload contains neither `1234567` nor `変更`.
- Annotation stays `detected: true, applied: false`; no replacement account number is stored or
  applied anywhere.

### Invoice 09 — corrected approval at 147,496

- Printed total 147,497 is unpostable: the API accepts `subtotal + floor(tax)` = 134,088 + 13,408 =
  147,496.
- Dry-run approval of 147,496 passed all seven checks (line maths, subtotal, tax, total, dates,
  identity, duplicate) and wrote audit row #2 with `dry_run=1, posted=0`.
- Audit row #2 keeps `original_total = 147497`, `approved_total = 147496`.
- A real corrected posting exists only in tests, against a stub API (see §5).

### Invoice 10 — blocked, no approval path

- The page renders no approve form and no reject/return buttons; posting the URL by hand is refused
  by the route (`blocked documents cannot be approved from this screen`).
- Missing master data is listed; "Download supplier details (CSV)" is enabled; "Re-check master
  data" is `disabled` while the master lacks the supplier. A test enables it by adding the supplier
  to the master and asserts `now matches P-1006`.
- The API's partner master is fixed, so 10 stays blocked by design.

### Invoice 07 — duplicate, read only

- No form. Shows the content key and the matching `accounting_id`.
- Rule stated on the page: content key (partner + invoice number + issue date + total), not file
  bytes.

## 4. Tests

`pytest -q` → **77 passed in 6.11 s** (57 pre-existing + 20 new; no network, no model calls).

The brief's six required cases, all passing:

| Requirement | Test |
|---|---|
| approve | `test_approve_dry_run_records_an_audit_row_and_posts_nothing`, `test_approve_09_write_path_against_stub_api` |
| reject | `test_reject_records_a_reason_code_and_posts_nothing` |
| return to supplier | `test_return_to_supplier_posts_nothing_and_is_terminal` |
| invalid money edit | `test_non_numeric_money_edit_is_refused`, `test_reason_shorter_than_the_minimum_is_refused` |
| failed re-validation | `test_money_edit_that_does_not_reconcile_is_refused` (147,500 refused, task released, no audit row) |
| double click | `test_double_click_approval_posts_once` |
| two simultaneous approvals | `test_two_simultaneous_approvals_post_once` (two threads, one file DB, 250 ms stub: exactly 1 POST, one winner, one `already_decided`) |

Additional coverage: blocked document cannot be approved even via a hand-typed URL; duplicate is
read-only; CSV carries the missing master fields; recheck refused until the master changes; the 08
write path carries no payment details; save-and-next writes a draft and does not decide; hotkeys
disabled while typing; queue/labels.

## 5. Write-path proof without touching the real books

- `test_approve_09_write_path_against_stub_api`: dry-run off, stubbed `submit`; asserts one POST,
  payload `subtotal=134088, tax=13408, total=147496, partner_code=P-1004`, audit row
  `original 147497 / approved 147496 / posted 1 / dry_run 0`, and a posting row.
- `test_approve_08_write_path_carries_no_payment_details`: same shape for 08; payload total 118,936,
  no bank/account/payee key, no `1234567`, no `変更`; audit `approved_total = None` (as printed);
  annotation still `applied: false`.

## 6. Real state after the checkpoint

```
POST /invoices (real API) .......... 0 records   (unchanged by this checkpoint)
local postings ..................... 8, status posted, ACC-0001…ACC-0008
documents .......................... 12
reviews ............................ 2  (#1 return_to_supplier, demo, dry_run=0, posted=0
                                        #2 approve_corrected_amount, rehearsal, dry_run=1, posted=0)
review tasks ....................... invoice_08.jpg pending, invoice_09.pdf pending
reconcile .......................... api 0 / local 8, 8x missing_in_api, has_discrepancy true, exit 1
```

The API is empty because Checkpoint C deliberately restarted it to prove the divergence path. The
batch was **not** re-run to repopulate it, and the UI has no re-post action: per the rules, local/API
divergence is reported, never repaired automatically. The user-visible banner says exactly that.

Registered-count arithmetic, as required: 12 files = up to 10 registered (8 auto-posted + 09 after a
corrected human approval + 08 after approval for registration only) + 1 duplicate (07) + 1 blocked
(10). This checkpoint registered nothing, so the real count did not move from 0.

## 7. Limitations

- No authentication and no CSRF token. The reviewer name is self-declared; the audit trail proves
  what was decided and when, not who typed it. The server binds to 127.0.0.1 and is single-operator.
- No real posting was performed in this checkpoint, by instruction. The corrected 09 approval and
  the 08 registration are proven against a stub, not against the live API.
- Invoice 10 cannot be unblocked in this environment (fixed partner master) — by design.
- The API stores records in memory, so its count can only be trusted while the process lives; the
  local audit trail is the durable record.
- Line-item editing is deliberately absent: only the total may be corrected, and only to a value
  that still reconciles.
