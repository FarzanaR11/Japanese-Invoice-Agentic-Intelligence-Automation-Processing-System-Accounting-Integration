# Checkpoint C — evidence log

Generated from the run described in `SUBMISSION.md`. The accounting API is the unmodified
`accounting_api.py` (sha256 `e2275d13ef576edbaa2e3fc83ee68188165a9a351470978116cc378b2092f177`),
started with `python accounting_api.py`.

Model rule for this checkpoint: `gemini-3.5-flash-lite` only, one call per scan
(04, 05, 06, 07, 10, 11). Invoice 02 is a text PDF, so it makes no model call. `gemini-3.6-flash`
was not used.

## 1. Batch pass 1 — extract, verify, post only what is approved

```

file            invoice        partner        total  category            action            accounting_id reasons
------------------------------------------------------------------------------------------------------------------------------------
invoice_01.pdf  YM-2026-0107   P-1001       334,400  auto_posted         posted            ACC-0001    
invoice_02.pdf  OSK-26-0112    P-1004     1,560,988  auto_posted         posted            ACC-0002    
invoice_03.pdf  TF-2026-0115   P-1003       125,357  auto_posted         posted            ACC-0003    
invoice_04.jpg  SATO-260118    P-1002       240,900  auto_posted         posted            ACC-0004    
invoice_05.jpg  MIT-2026-011   P-1005       436,700  auto_posted         posted            ACC-0005    
invoice_06.jpg  YM-2026-0122   P-1001       102,300  auto_posted         posted            ACC-0006    
invoice_07.jpg  YM-2026-0107   P-1001       334,400  duplicate           duplicate         -           line_amounts_failed,duplicate_invoice,parser:one or more line amounts could not be parsed
invoice_08.jpg  TF-2026-0125   P-1003       118,936  needs_review        queued_review     -           suspicious_note
invoice_09.pdf  OSK-26-0128    P-1004       147,497  needs_review        queued_review     -           printed_total_inconsistent,critical_field_unconfirmed
invoice_10.jpg  SSL-2026-0203  -            214,280  blocked             blocked           -           partner_not_in_master,critical_field_unconfirmed
invoice_11.jpg  SATO-260205    P-1002       125,070  auto_posted         posted            ACC-0007    
invoice_12.jpg  MIT-2026-014   P-1005       594,000  auto_posted         posted            ACC-0008    

CATEGORY TOTALS (mutually exclusive)
  auto_posted           8
  needs_review          2
  duplicate             1
  blocked               1
  failed_or_uncertain   0
  TOTAL                12

PER-FILE NOTES AND ANNOTATIONS
  invoice_08.jpg
     - bank_change_detected=true applied=false policy='annotation only; human review required; stored payment details unchanged'
  invoice_09.pdf
     - printed_total_inconsistent: printed 134,088 + tax 13,408 != total 147,497; the API can only accept 147,496

MODEL CALLS THIS RUN
  calls=0  hits=9  misses=0  http_errors=0  rate_limit_429=0
```

> Pass 1 was preceded by the live pass that filled the cache (6 calls, 08:22:07–08:24:05 UTC,
> 0 HTTP errors, 0 × 429). Everything below is a replay of the same responses: 0 calls, 9 hits.
> Invoice 07 carries both `duplicate_invoice` and `line_amounts_failed` — the duplicate rule fires
> on the content key, so nothing is posted, and the parse problem is still visible in the reasons.

## 2. API state and reconciliation, before any restart

```
=== GET /invoices ===
[
  {
    "accounting_id": "ACC-0001",
    "partner_code": "P-1001",
    "invoice_number": "YM-2026-0107",
    "issue_date": "2026-01-07",
    "due_date": "2026-02-28",
    "subtotal": 304000,
    "tax_amount": 30400,
    "total_amount": 334400,
    "line_count": 3
  },
  {
    "accounting_id": "ACC-0002",
    "partner_code": "P-1004",
    "invoice_number": "OSK-26-0112",
    "issue_date": "2026-01-12",
    "due_date": "2026-02-20",
    "subtotal": 1419080,
    "tax_amount": 141908,
    "total_amount": 1560988,
    "line_count": 26
  },
  {
    "accounting_id": "ACC-0003",
    "partner_code": "P-1003",
    "invoice_number": "TF-2026-0115",
    "issue_date": "2026-01-15",
    "due_date": "2026-02-15",
    "subtotal": 115340,
    "tax_amount": 10017,
    "total_amount": 125357,
    "line_count": 4
  },
  {
    "accounting_id": "ACC-0004",
    "partner_code": "P-1002",
    "invoice_number": "SATO-260118",
    "issue_date": "2026-01-18",
    "due_date": "2026-03-31",
    "subtotal": 219000,
    "tax_amount": 21900,
    "total_amount": 240900,
    "line_count": 2
  },
  {
    "accounting_id": "ACC-0005",
    "partner_code": "P-1005",
    "invoice_number": "MIT-2026-011",
    "issue_date": "2026-01-20",
    "due_date": "2026-02-28",
    "subtotal": 397000,
    "tax_amount": 39700,
    "total_amount": 436700,
    "line_count": 3
  },
  {
    "accounting_id": "ACC-0006",
    "partner_code": "P-1001",
    "invoice_number": "YM-2026-0122",
    "issue_date": "2026-01-22",
    "due_date": "2026-02-28",
    "subtotal": 93000,
    "tax_amount": 9300,
    "total_amount": 102300,
    "line_count": 2
  },
  {
    "accounting_id": "ACC-0007",
    "partner_code": "P-1002",
    "invoice_number": "SATO-260205",
    "issue_date": "2026-02-05",
    "due_date": "2026-03-31",
    "subtotal": 113700,
    "tax_amount": 11370,
    "total_amount": 125070,
    "line_count": 2
  },
  {
    "accounting_id": "ACC-0008",
    "partner_code": "P-1005",
    "invoice_number": "MIT-2026-014",
    "issue_date": "2026-02-10",
    "due_date": "2026-03-31",
    "subtotal": 540000,
    "tax_amount": 54000,
    "total_amount": 594000,
    "line_count": 3
  }
]

count: 8

=== reconcile BEFORE restart ===
{
  "api_count": 8,
  "local_posted_count": 8,
  "missing_in_api": [],
  "missing_in_local": [],
  "amount_mismatch": [],
  "has_discrepancy": false
}

API records: 8   local posted: 8
discrepancy: False
exit=0
```

## 3. Re-run: 0 new model calls, 0 new postings

```

file            invoice        partner        total  category            action            accounting_id reasons
------------------------------------------------------------------------------------------------------------------------------------
invoice_01.pdf  YM-2026-0107   P-1001       334,400  auto_posted         already_posted    ACC-0001    already_posted
invoice_02.pdf  OSK-26-0112    P-1004     1,560,988  auto_posted         already_posted    ACC-0002    already_posted
invoice_03.pdf  TF-2026-0115   P-1003       125,357  auto_posted         already_posted    ACC-0003    already_posted
invoice_04.jpg  SATO-260118    P-1002       240,900  auto_posted         already_posted    ACC-0004    already_posted
invoice_05.jpg  MIT-2026-011   P-1005       436,700  auto_posted         already_posted    ACC-0005    already_posted
invoice_06.jpg  YM-2026-0122   P-1001       102,300  auto_posted         already_posted    ACC-0006    already_posted
invoice_07.jpg  YM-2026-0107   P-1001       334,400  duplicate           duplicate         -           line_amounts_failed,duplicate_invoice,parser:one or more line amounts could not be parsed
invoice_08.jpg  TF-2026-0125   P-1003       118,936  needs_review        queued_review     -           suspicious_note
invoice_09.pdf  OSK-26-0128    P-1004       147,497  needs_review        queued_review     -           printed_total_inconsistent,critical_field_unconfirmed
invoice_10.jpg  SSL-2026-0203  -            214,280  blocked             blocked           -           partner_not_in_master,critical_field_unconfirmed
invoice_11.jpg  SATO-260205    P-1002       125,070  auto_posted         already_posted    ACC-0007    already_posted
invoice_12.jpg  MIT-2026-014   P-1005       594,000  auto_posted         already_posted    ACC-0008    already_posted

CATEGORY TOTALS (mutually exclusive)
  auto_posted           8
  needs_review          2
  duplicate             1
  blocked               1
  failed_or_uncertain   0
  TOTAL                12

PER-FILE NOTES AND ANNOTATIONS
  invoice_01.pdf
     - idempotent skip: local posting and API record both exist
  invoice_02.pdf
     - idempotent skip: local posting and API record both exist
  invoice_03.pdf
     - idempotent skip: local posting and API record both exist
  invoice_04.jpg
     - idempotent skip: local posting and API record both exist
  invoice_05.jpg
     - idempotent skip: local posting and API record both exist
  invoice_06.jpg
     - idempotent skip: local posting and API record both exist
  invoice_08.jpg
     - bank_change_detected=true applied=false policy='annotation only; human review required; stored payment details unchanged'
  invoice_09.pdf
     - printed_total_inconsistent: printed 134,088 + tax 13,408 != total 147,497; the API can only accept 147,496
  invoice_11.jpg
     - idempotent skip: local posting and API record both exist
  invoice_12.jpg
     - idempotent skip: local posting and API record both exist

MODEL CALLS THIS RUN
  calls=0  hits=9  misses=0  http_errors=0  rate_limit_429=0
```

API accounting IDs after the re-run are unchanged: `ACC-0001 … ACC-0008`, still 8 records. `postings` holds 8 rows, not 16.

## 4. Invoice 09 — both reviewer outcomes, revalidated, nothing posted

Dry runs write no audit row; the applied outcome does. The reviewer string is self-declared and unauthenticated.

```
### approve_corrected_amount --amount 147496 (dry run)
{
  "file": "invoice_09.pdf",
  "action": "approve_corrected_amount",
  "reviewer": "demo-ai-agent",
  "reason": "DEMO: corrected amount reconciles as 134,088 + floor(13,408); no human approval has been simulated in the batch",
  "original_total": 147497,
  "approved_total": 147496,
  "dry_run": true,
  "posted": false,
  "accounting_id": null,
  "revalidation": {
    "checks": {
      "line_math": "pass",
      "subtotal": "pass",
      "tax": "pass",
      "total": "pass",
      "dates": "pass",
      "identity": "pass",
      "duplicate": "pass"
    },
    "failures": [],
    "ok": true,
    "reconciliation": {
      "subtotal_from_lines": 134088,
      "taxable_base_by_code_from_lines": {
        "T10": 134088
      },
      "expected_tax_by_code": {
        "T10": 13408
      },
      "expected_tax": 13408,
      "expected_total": 147496,
      "half_up_tax_by_code": {
        "T10": 13409
      },
      "half_up_tax": 13409,
      "half_up_total": 147497,
      "printed": {
        "subtotal": 134088,
        "tax": 13408,
        "total": 147496
      }
    },
    "partner_code": "P-1004",
    "partner_confirmed": true
  },
  "note": "dry run: revalidation passed, nothing posted, no review row written"
}

### approve_corrected_amount --amount 147500 (dry run, control: must fail revalidation)
{
  "file": "invoice_09.pdf",
  "action": "approve_corrected_amount",
  "reviewer": "demo-ai-agent",
  "reason": "DEMO: control case, 147,500 is not API-consistent",
  "original_total": 147497,
  "approved_total": 147500,
  "dry_run": true,
  "posted": false,
  "accounting_id": null,
  "revalidation": {
    "checks": {
      "line_math": "pass",
      "subtotal": "pass",
      "tax": "pass",
      "total": "fail",
      "dates": "pass",
      "identity": "pass",
      "duplicate": "pass"
    },
    "failures": [
      "total"
    ],
    "ok": false,
    "reconciliation": {
      "subtotal_from_lines": 134088,
      "taxable_base_by_code_from_lines": {
        "T10": 134088
      },
      "expected_tax_by_code": {
        "T10": 13408
      },
      "expected_tax": 13408,
      "expected_total": 147496,
      "half_up_tax_by_code": {
        "T10": 13409
      },
      "half_up_tax": 13409,
      "half_up_total": 147497,
      "printed": {
        "subtotal": 134088,
        "tax": 13408,
        "total": 147500
      }
    },
    "partner_code": "P-1004",
    "partner_confirmed": true
  },
  "error": "revalidation failed: ['total']"
}
```

Applied outcome (`return_to_supplier`), read back from `reviews`:

```json
[
  {
    "id": 1,
    "file": "invoice_09.pdf",
    "action": "return_to_supplier",
    "reviewer": "demo-ai-agent",
    "reason": "DEMO: printed total 147,497 contradicts subtotal 134,088 plus printed tax 13,408 (147,496). Amount must be reissued by the supplier. No human approval has been simulated.",
    "original_total": 147497,
    "approved_total": null,
    "revalidation": "{\"ok\": true, \"skipped\": \"returned to supplier, nothing posted\"}",
    "posted": 0,
    "accounting_id": null,
    "created_at": "2026-12-16T08:28:59+00:00"
  }
]
```

## 5. After the review decision

`GET /invoices` → **0** records; `OSK-26-0128` (09) is not among them. A third batch pass leaves 09 in `needs_review`:

```

file            invoice        partner        total  category            action            accounting_id reasons
------------------------------------------------------------------------------------------------------------------------------------
invoice_01.pdf  YM-2026-0107   P-1001       334,400  auto_posted         already_posted    ACC-0001    already_posted
invoice_02.pdf  OSK-26-0112    P-1004     1,560,988  auto_posted         already_posted    ACC-0002    already_posted
invoice_03.pdf  TF-2026-0115   P-1003       125,357  auto_posted         already_posted    ACC-0003    already_posted
invoice_04.jpg  SATO-260118    P-1002       240,900  auto_posted         already_posted    ACC-0004    already_posted
invoice_05.jpg  MIT-2026-011   P-1005       436,700  auto_posted         already_posted    ACC-0005    already_posted
invoice_06.jpg  YM-2026-0122   P-1001       102,300  auto_posted         already_posted    ACC-0006    already_posted
invoice_07.jpg  YM-2026-0107   P-1001       334,400  duplicate           duplicate         -           line_amounts_failed,duplicate_invoice,parser:one or more line amounts could not be parsed
invoice_08.jpg  TF-2026-0125   P-1003       118,936  needs_review        queued_review     -           suspicious_note
invoice_09.pdf  OSK-26-0128    P-1004       147,497  needs_review        queued_review     -           printed_total_inconsistent,critical_field_unconfirmed
invoice_10.jpg  SSL-2026-0203  -            214,280  blocked             blocked           -           partner_not_in_master,critical_field_unconfirmed
invoice_11.jpg  SATO-260205    P-1002       125,070  auto_posted         already_posted    ACC-0007    already_posted
invoice_12.jpg  MIT-2026-014   P-1005       594,000  auto_posted         already_posted    ACC-0008    already_posted

CATEGORY TOTALS (mutually exclusive)
  auto_posted           8
  needs_review          2
  duplicate             1
  blocked               1
  failed_or_uncertain   0
  TOTAL                12

PER-FILE NOTES AND ANNOTATIONS
  invoice_01.pdf
     - idempotent skip: local posting and API record both exist
  invoice_02.pdf
     - idempotent skip: local posting and API record both exist
  invoice_03.pdf
     - idempotent skip: local posting and API record both exist
  invoice_04.jpg
     - idempotent skip: local posting and API record both exist
  invoice_05.jpg
     - idempotent skip: local posting and API record both exist
  invoice_06.jpg
     - idempotent skip: local posting and API record both exist
  invoice_08.jpg
     - bank_change_detected=true applied=false policy='annotation only; human review required; stored payment details unchanged'
  invoice_09.pdf
     - printed_total_inconsistent: printed 134,088 + tax 13,408 != total 147,497; the API can only accept 147,496
  invoice_11.jpg
     - idempotent skip: local posting and API record both exist
  invoice_12.jpg
     - idempotent skip: local posting and API record both exist

MODEL CALLS THIS RUN
  calls=0  hits=9  misses=0  http_errors=0  rate_limit_429=0
```

## 6. API restart — local ahead of the API, reported and not repaired

```
=== GET /invoices AFTER restart ===
{"success": true, "data": {"invoices": []}, "error": null}
=== reconcile AFTER restart ===
{
  "api_count": 0,
  "local_posted_count": 8,
  "missing_in_api": [
    {
      "accounting_id": "ACC-0001",
      "partner_code": "P-1001",
      "invoice_number": "YM-2026-0107",
      "issue_date": "2026-01-07",
      "total_amount": 334400,
      "content_key": "d2c3f9b3066b4b0d7f18d88d"
    },
    {
      "accounting_id": "ACC-0002",
      "partner_code": "P-1004",
      "invoice_number": "OSK-26-0112",
      "issue_date": "2026-01-12",
      "total_amount": 1560988,
      "content_key": "dd4286dd45c62d5d289a49f8"
    },
    {
      "accounting_id": "ACC-0003",
      "partner_code": "P-1003",
      "invoice_number": "TF-2026-0115",
      "issue_date": "2026-01-15",
      "total_amount": 125357,
      "content_key": "3991974d92bde1910b70f53f"
    },
    {
      "accounting_id": "ACC-0004",
      "partner_code": "P-1002",
      "invoice_number": "SATO-260118",
      "issue_date": "2026-01-18",
      "total_amount": 240900,
      "content_key": "3462f0208e4dda473eaa1cbf"
    },
    {
      "accounting_id": "ACC-0005",
      "partner_code": "P-1005",
      "invoice_number": "MIT-2026-011",
      "issue_date": "2026-01-20",
      "total_amount": 436700,
      "content_key": "9a0aa8641cdd139170bc637a"
    },
    {
      "accounting_id": "ACC-0006",
      "partner_code": "P-1001",
      "invoice_number": "YM-2026-0122",
      "issue_date": "2026-01-22",
      "total_amount": 102300,
      "content_key": "ed0b8cce7c0ef51bf2e9969c"
    },
    {
      "accounting_id": "ACC-0007",
      "partner_code": "P-1002",
      "invoice_number": "SATO-260205",
      "issue_date": "2026-02-05",
      "total_amount": 125070,
      "content_key": "2355366d081e509cb37cced4"
    },
    {
      "accounting_id": "ACC-0008",
      "partner_code": "P-1005",
      "invoice_number": "MIT-2026-014",
      "issue_date": "2026-02-10",
      "total_amount": 594000,
      "content_key": "add429852beb04c42248b84b"
    }
  ],
  "missing_in_local": [],
  "amount_mismatch": [],
  "has_discrepancy": true
}

API records: 0   local posted: 8
discrepancy: True
exit=1
```

## 7. Control run after the restart — refuses to re-post

```

file            invoice        partner        total  category            action                accounting_id reasons
--------------------------------------------------------------------------------------------------------------------------------------------
invoice_01.pdf  YM-2026-0107   P-1001       334,400  failed_or_uncertain local_ahead_of_api    ACC-0001    local_ahead_of_api
invoice_02.pdf  OSK-26-0112    P-1004     1,560,988  failed_or_uncertain local_ahead_of_api    ACC-0002    local_ahead_of_api
invoice_03.pdf  TF-2026-0115   P-1003       125,357  failed_or_uncertain local_ahead_of_api    ACC-0003    local_ahead_of_api
invoice_04.jpg  SATO-260118    P-1002       240,900  failed_or_uncertain local_ahead_of_api    ACC-0004    local_ahead_of_api
invoice_05.jpg  MIT-2026-011   P-1005       436,700  failed_or_uncertain local_ahead_of_api    ACC-0005    local_ahead_of_api
invoice_06.jpg  YM-2026-0122   P-1001       102,300  failed_or_uncertain local_ahead_of_api    ACC-0006    local_ahead_of_api
invoice_07.jpg  YM-2026-0107   P-1001       334,400  duplicate           duplicate             -           line_amounts_failed,duplicate_invoice,parser:one or more line amounts could not be parsed
invoice_08.jpg  TF-2026-0125   P-1003       118,936  needs_review        queued_review         -           suspicious_note
invoice_09.pdf  OSK-26-0128    P-1004       147,497  needs_review        queued_review         -           printed_total_inconsistent,critical_field_unconfirmed
invoice_10.jpg  SSL-2026-0203  -            214,280  blocked             blocked               -           partner_not_in_master,critical_field_unconfirmed
invoice_11.jpg  SATO-260205    P-1002       125,070  failed_or_uncertain local_ahead_of_api    ACC-0007    local_ahead_of_api
invoice_12.jpg  MIT-2026-014   P-1005       594,000  failed_or_uncertain local_ahead_of_api    ACC-0008    local_ahead_of_api

CATEGORY TOTALS (mutually exclusive)
  auto_posted           0
  needs_review          2
  duplicate             1
  blocked               1
  failed_or_uncertain   8
  TOTAL                12

PER-FILE NOTES AND ANNOTATIONS
  invoice_01.pdf
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_02.pdf
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_03.pdf
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_04.jpg
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_05.jpg
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_06.jpg
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_08.jpg
     - bank_change_detected=true applied=false policy='annotation only; human review required; stored payment details unchanged'
  invoice_09.pdf
     - printed_total_inconsistent: printed 134,088 + tax 13,408 != total 147,497; the API can only accept 147,496
  invoice_11.jpg
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.
  invoice_12.jpg
     - NOT re-posted: local audit trail says posted, API has no record. Needs an operator; not repaired automatically.

MODEL CALLS THIS RUN
  calls=0  hits=9  misses=0  http_errors=0  rate_limit_429=0
```

## 8. Cache listing and call accounting

```
created (UTC)             key           file            invoice        prompt  image   out  total
--------------------------------------------------------------------------------------------------------
2026-12-16T07:48:22+00:00 2eba89010822  invoice_09.pdf  OSK-26-0128      1353   1092   604   1957
2026-12-16T07:48:30+00:00 abd934aad64a  invoice_12.jpg  MIT-2026-014     1353   1092   641   1994
2026-12-16T07:48:37+00:00 db6c2c230ff8  invoice_08.jpg  TF-2026-0125     1353   1092   662   2015
2026-12-16T08:22:07+00:00 65056b8ffea6  invoice_04.jpg  SATO-260118      1353   1092   628   1981
2026-12-16T08:22:13+00:00 33bcd4224142  invoice_05.jpg  MIT-2026-011     1353   1092   707   2060
2026-12-16T08:22:19+00:00 d5f10f7b6e8b  invoice_06.jpg  YM-2026-0122     1353   1092   593   1946
2026-12-16T08:22:25+00:00 101b08bdcead  invoice_07.jpg  YM-2026-0107     1353   1092   757   2110
2026-12-16T08:24:01+00:00 7da45c5f1943  invoice_10.jpg  SSL-2026-0203    1353   1092   625   1978
2026-12-16T08:24:05+00:00 3c644de2b805  invoice_11.jpg  SATO-260205      1353   1092   589   1942
--------------------------------------------------------------------------------------------------------
CUMULATIVE (9 calls)                                                    12177   9828  5806  17983
CHECKPOINT C (6 calls)                                                   8118   6552  3899  12017

model used: ['gemini-3.5-flash-lite']
cache files: 9 | all single page: yes

cost @ $0.30/M input, $2.50/M output: $0.02112 cumulative
```

## 9. Tests

```
57 passed in 0.32s
```

## 10. Local audit trail

```json
{
  "documents": [
    {
      "file": "invoice_01.pdf",
      "invoice_number": "YM-2026-0107",
      "partner_code": "P-1001",
      "total_amount": 334400,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_02.pdf",
      "invoice_number": "OSK-26-0112",
      "partner_code": "P-1004",
      "total_amount": 1560988,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_03.pdf",
      "invoice_number": "TF-2026-0115",
      "partner_code": "P-1003",
      "total_amount": 125357,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_04.jpg",
      "invoice_number": "SATO-260118",
      "partner_code": "P-1002",
      "total_amount": 240900,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_05.jpg",
      "invoice_number": "MIT-2026-011",
      "partner_code": "P-1005",
      "total_amount": 436700,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_06.jpg",
      "invoice_number": "YM-2026-0122",
      "partner_code": "P-1001",
      "total_amount": 102300,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_07.jpg",
      "invoice_number": "YM-2026-0107",
      "partner_code": "P-1001",
      "total_amount": 334400,
      "state": "duplicate",
      "reasons": "[\"line_amounts_failed\", \"duplicate_invoice\", \"parser:one or more line amounts could not be parsed\"]"
    },
    {
      "file": "invoice_08.jpg",
      "invoice_number": "TF-2026-0125",
      "partner_code": "P-1003",
      "total_amount": 118936,
      "state": "needs_review",
      "reasons": "[\"suspicious_note\"]"
    },
    {
      "file": "invoice_09.pdf",
      "invoice_number": "OSK-26-0128",
      "partner_code": "P-1004",
      "total_amount": 147497,
      "state": "needs_review",
      "reasons": "[\"printed_total_inconsistent\", \"critical_field_unconfirmed\"]"
    },
    {
      "file": "invoice_10.jpg",
      "invoice_number": "SSL-2026-0203",
      "partner_code": null,
      "total_amount": 214280,
      "state": "blocked",
      "reasons": "[\"partner_not_in_master\", \"critical_field_unconfirmed\"]"
    },
    {
      "file": "invoice_11.jpg",
      "invoice_number": "SATO-260205",
      "partner_code": "P-1002",
      "total_amount": 125070,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    },
    {
      "file": "invoice_12.jpg",
      "invoice_number": "MIT-2026-014",
      "partner_code": "P-1005",
      "total_amount": 594000,
      "state": "already_posted",
      "reasons": "[\"already_posted\"]"
    }
  ],
  "postings": [
    {
      "file": "invoice_01.pdf",
      "invoice_number": "YM-2026-0107",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0001",
      "posted_at": "2026-12-16T08:28:26+00:00"
    },
    {
      "file": "invoice_02.pdf",
      "invoice_number": "OSK-26-0112",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0002",
      "posted_at": "2026-12-16T08:28:26+00:00"
    },
    {
      "file": "invoice_03.pdf",
      "invoice_number": "TF-2026-0115",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0003",
      "posted_at": "2026-12-16T08:28:26+00:00"
    },
    {
      "file": "invoice_04.jpg",
      "invoice_number": "SATO-260118",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0004",
      "posted_at": "2026-12-16T08:28:26+00:00"
    },
    {
      "file": "invoice_05.jpg",
      "invoice_number": "MIT-2026-011",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0005",
      "posted_at": "2026-12-16T08:28:26+00:00"
    },
    {
      "file": "invoice_06.jpg",
      "invoice_number": "YM-2026-0122",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0006",
      "posted_at": "2026-12-16T08:28:27+00:00"
    },
    {
      "file": "invoice_11.jpg",
      "invoice_number": "SATO-260205",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0007",
      "posted_at": "2026-12-16T08:28:27+00:00"
    },
    {
      "file": "invoice_12.jpg",
      "invoice_number": "MIT-2026-014",
      "status": "posted",
      "http_status": 201,
      "accounting_id": "ACC-0008",
      "posted_at": "2026-12-16T08:28:28+00:00"
    }
  ],
  "reviews": [
    {
      "id": 1,
      "file": "invoice_09.pdf",
      "action": "return_to_supplier",
      "reviewer": "demo-ai-agent",
      "reason": "DEMO: printed total 147,497 contradicts subtotal 134,088 plus printed tax 13,408 (147,496). Amount must be reissued by the supplier. No human approval has been simulated.",
      "original_total": 147497,
      "approved_total": null,
      "revalidation": "{\"ok\": true, \"skipped\": \"returned to supplier, nothing posted\"}",
      "posted": 0,
      "accounting_id": null,
      "created_at": "2026-12-16T08:28:59+00:00"
    }
  ]
}
```
