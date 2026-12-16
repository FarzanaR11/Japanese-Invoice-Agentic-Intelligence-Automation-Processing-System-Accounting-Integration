"""Command line entry points."""
from __future__ import annotations

import argparse
import json
import sys

from .config import settings
from .pipeline import analyse_file


def analyse(path: str) -> dict:
    return analyse_file(path)


def _print_human(result: dict) -> None:
    ex = result["extraction"]
    print("\n=== EXTRACTION SUMMARY ===")
    print(f"partner        {ex['partner']['printed_name']}  ({ex['partner']['registration_no']})")
    print(f"invoice        {ex['invoice_number']}")
    print(f"dates          issue {ex['issue_date']}   due {ex['due_date']}")
    print(f"lines          {len(ex['lines'])}")
    for i, l in enumerate(ex["lines"]):
        amount = f"{l['amount']:>9,}" if l["amount"] is not None else "     None"
        print(f"  [{i}] {l['description']:<22} qty={l['quantity']!s:<5} unit={l['unit']!s:<3} "
              f"price={l['unit_price']!s:<7} amount={amount} tax={l['tax_code']}")
    print(f"printed        subtotal={ex['subtotal']:,}  tax={ex['tax_amount']:,}  total={ex['total_amount']:,}")

    r = result["reconciliation"]
    print("\n=== RECONCILIATION (recomputed, not copied) ===")
    print(f"subtotal from lines   {r['subtotal_from_lines']:,}   printed {r['printed']['subtotal']:,}")
    print(f"tax by code           {r['expected_tax_by_code']}   printed "
          f"{ {t['code']: t['tax'] for t in ex['tax_breakdown'] if t.get('code')} }")
    print(f"  expected tax        {r['expected_tax']:,}   printed {r['printed']['tax']:,}")
    print(f"  expected total      {r['expected_total']:,}   printed {r['printed']['total']:,}")

    print("\n=== CHECKS ===")
    for c in result["checks"]:
        print(f"  {c['name']:<12} {c['status'].upper():<5} {json.dumps(c['detail'], ensure_ascii=False)}")

    print("\n=== CRITICAL FIELDS ===")
    for name, info in result["critical_fields"].items():
        mark = "OK  " if info["confirmed"] else "FAIL"
        print(f"  {mark} {name:<15} source={info['source']:<26} {info['detail']}")

    d = result["decision"]
    print("\n=== DECISION ===")
    print(f"  state={d['state']}  auto_post={d['auto_post']}  reasons={d['reasons']}")


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="extract, verify and decide for one file")
    p_parse.add_argument("path")
    p_parse.add_argument("--json-only", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "parse":
        result = analyse(args.path)
        if not args.json_only:
            _print_human(result)
            print("\n=== FULL JSON ===")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
