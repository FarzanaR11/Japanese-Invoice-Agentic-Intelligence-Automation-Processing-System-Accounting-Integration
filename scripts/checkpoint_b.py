"""Checkpoint B report: 01, 03 (deterministic) and 09, 12, 08 (one vision pass each).

Prints reconciliation tables, confirmation sources and decisions, and reports the
model-call accounting. Never posts anything.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from app import extract_vision
from app.config import ROOT, settings
from app.extract_vision import CACHE_DIR, STATS, reset_stats
from app.pipeline import analyse_file

OUT = Path("/tmp/opencode/checkpoint_b")
INVOICES = Path("take-home/invoices")

ORDER = [
    ("invoice_01.pdf", "text"),
    ("invoice_03.pdf", "text"),
    ("invoice_09.pdf", "vision"),
    ("invoice_12.jpg", "vision"),
    ("invoice_08.jpg", "vision"),
]


def h(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def money(v) -> str:
    return f"{v:,}" if isinstance(v, int) else str(v)


def show_reconciliation(result: dict, doc: dict) -> None:
    r = result["reconciliation"]
    printed_bases = {t["code"]: t.get("base") for t in doc["tax_breakdown"] if t.get("code")}
    printed_tax = {t["code"]: t.get("tax") for t in doc["tax_breakdown"] if t.get("code")}

    print(f"\n  {'field':<26}{'derived from lines':>20}{'printed':>12}   result")
    print(f"  {'-'*26}{'-'*20}{'-'*12}   {'-'*6}")
    d, p = r["subtotal_from_lines"], doc["subtotal"]
    print(f"  {'subtotal':<26}{money(d):>20}{money(p):>12}   "
          f"{'MATCH' if d == p else 'MISMATCH'}")
    for code in sorted(set(r["expected_tax_by_code"]) | set(printed_tax)):
        bd, bp = r["taxable_base_by_code_from_lines"].get(code), printed_bases.get(code)
        td, tp = r["expected_tax_by_code"].get(code), printed_tax.get(code)
        print(f"  {code + ' taxable base':<26}{money(bd):>20}{money(bp):>12}   "
              f"{'MATCH' if bd == bp else 'MISMATCH'}")
        print(f"  {code + ' tax (floored)':<26}{money(td):>20}{money(tp):>12}   "
              f"{'MATCH' if td == tp else 'MISMATCH'}")
    d, p = r["expected_total"], doc["total_amount"]
    extra = ""
    total_check = next(c for c in result["checks"] if c["name"] == "total")
    if total_check["detail"].get("delta") is not None:
        extra = f"   delta={total_check['detail']['delta']:+d}"
        if total_check["detail"].get("supplier_rounding_differs"):
            extra += " -> supplier_rounding_differs"
    print(f"  {'total':<26}{money(d):>20}{money(p):>12}   "
          f"{'MATCH' if d == p else 'MISMATCH'}{extra}")


def show_confirmations(result: dict) -> None:
    print("\n  critical field      conf  source / detail")
    print("  " + "-" * 74)
    for name, info in result["critical_fields"].items():
        mark = "OK  " if info["confirmed"] else "FAIL"
        detail = info["detail"]
        if name == "supplier":
            detail = info["detail"]
        print(f"  {name:<18} {mark}  {info['source']}")
        print(f"  {'':<18}       {detail}")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    reset_stats()

    print(f"LLM_MODE={settings.llm_mode}  GEMINI_MODEL={settings.gemini_model}  "
          f"budget={settings.max_model_calls}  critical_conf>={settings.critical_confidence}")

    results: dict[str, dict] = {}
    for name, kind in ORDER:
        before = dict(STATS)
        before_tokens = len(STATS["tokens"])
        path = INVOICES / name
        h(f"{name}  (expected path: {kind})")
        result = analyse_file(path)
        doc = json.loads(json.dumps(result["extraction"]))
        results[name] = result
        (OUT / f"{path.stem}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        ex = result["extraction"]
        print(f"  method={ex['extraction_method']}  pages={ex['page_count']}  "
              f"partner={ex['partner']['printed_name']}  reg={ex['partner']['registration_no']}")
        print(f"  invoice={ex['invoice_number']}  issue={ex['issue_date']}  due={ex['due_date']}")
        print(f"  lines={len(ex['lines'])}")
        for i, l in enumerate(ex["lines"]):
            print(f"    [{i}] {l['description']:<24} qty={l['quantity']!s:<6} "
                  f"price={l['unit_price']!s:<8} amount={money(l['amount']):>10}  {l['tax_code']}")

        show_reconciliation(result, doc)

        print("\n  checks: " + ", ".join(f"{c['name']}={c['status']}" for c in result["checks"]))
        if ex.get("handwritten_annotations") or ex.get("suspicious_notes") or ex.get("notes"):
            print("\n  annotations")
            print(f"    handwritten          : {ex.get('handwritten_annotations')}")
            print(f"    suspicious_notes     : {ex.get('suspicious_notes')}")
            print(f"    notes                : {ex.get('notes')}")
        show_confirmations(result)
        d = result["decision"]
        print(f"\n  DECISION: state={d['state']}  auto_post={d['auto_post']}")
        print(f"  reasons={d['reasons']}")

        new_tokens = STATS["tokens"][before_tokens:]
        print(f"\n  calls this invoice: {STATS['calls'] - before['calls']}  "
              f"cache hits: {STATS['hits'] - before['hits']}  "
              f"misses: {STATS['misses'] - before['misses']}")
        for t in new_tokens:
            print(f"    call -> page {t['page']} key={t['key']} model={t['model']} "
                  f"prompt={t['prompt_tokens']} (image {t['image_tokens']}) "
                  f"output={t['output_tokens']} thoughts={t['thought_tokens']} "
                  f"total={t['total_tokens']}")

    h("MODEL CALL ACCOUNTING")
    print(f"  total model calls  : {STATS['calls']}")
    print(f"  cache hits         : {STATS['hits']}")
    print(f"  cache misses       : {STATS['misses']}")
    print(f"  errors (429/other) : {STATS['errors'] or 'none'}")
    print(f"  budget limit        : {settings.max_model_calls}")
    if STATS["tokens"]:
        tp = sum(t["prompt_tokens"] or 0 for t in STATS["tokens"])
        ti = sum(t["image_tokens"] or 0 for t in STATS["tokens"])
        to = sum(t["output_tokens"] or 0 for t in STATS["tokens"])
        tt = sum(t["thought_tokens"] or 0 for t in STATS["tokens"])
        print(f"  tokens this run    : prompt={tp} (image {ti})  output={to}  thoughts={tt}")

    h("llm_cache LISTING")
    files = sorted(CACHE_DIR.glob("*.json")) if CACHE_DIR.exists() else []
    for f in files:
        e = json.loads(f.read_text(encoding="utf-8"))
        u = e["usage"]
        print(f"  {f.name}  {e['model']:<24} page={e['page']} "
              f"prompt={u['prompt_tokens']} out={u['output_tokens']}  {e['created_utc']}")
    print(f"  {len(files)} cache file(s) in {CACHE_DIR.relative_to(ROOT)}")

    h("DECISION SUMMARY")
    for name, _ in ORDER:
        r = results[name]
        print(f"  {name:<16} {r['decision']['state']:<13} "
              f"auto_post={str(r['decision']['auto_post']):<5} {r['decision']['reasons']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
