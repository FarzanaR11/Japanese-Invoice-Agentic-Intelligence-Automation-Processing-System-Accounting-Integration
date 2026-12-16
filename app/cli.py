"""Command line entry points."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import ROOT, settings
from .extract_vision import STATS, reset_stats
from .pipeline import analyse_file
from .state import all_audit, all_postings, connect, reset as reset_state

CATEGORY = {
    "posted": "auto_posted",
    "already_posted": "auto_posted",
    "queued_review": "needs_review",
    "duplicate": "duplicate",
    "blocked": "blocked",
    "failed": "failed_or_uncertain",
    "uncertain": "failed_or_uncertain",
    "error": "failed_or_uncertain",
    "local_ahead_of_api": "failed_or_uncertain",
    "approved_not_posted": "failed_or_uncertain",
}
CATEGORY_ORDER = ("auto_posted", "needs_review", "duplicate", "blocked", "failed_or_uncertain")


def _money(v) -> str:
    return f"{v:,}" if isinstance(v, int) else "-"


def _print_human(result: dict) -> None:
    ex = result["extraction"]
    print("\n=== EXTRACTION SUMMARY ===")
    print(f"partner        {ex['partner']['printed_name']}  ({ex['partner']['registration_no']})")
    print(f"invoice        {ex['invoice_number']}")
    print(f"dates          issue {ex['issue_date']}   due {ex['due_date']}")
    print(f"lines          {len(ex['lines'])}")
    for i, l in enumerate(ex["lines"]):
        print(f"  [{i}] {l['description']:<22} qty={l['quantity']!s:<5} unit={l['unit']!s:<3} "
              f"price={l['unit_price']!s:<7} amount={_money(l['amount']):>10} tax={l['tax_code']}")
    print(f"printed        subtotal={_money(ex['subtotal'])}  tax={_money(ex['tax_amount'])}  "
          f"total={_money(ex['total_amount'])}")

    print("\n=== CHECKS ===")
    for c in result["checks"]:
        print(f"  {c['name']:<10} {c['status'].upper():<5} {json.dumps(c['detail'], ensure_ascii=False)[:150]}")

    print("\n=== CRITICAL FIELDS ===")
    for name, info in result["critical_fields"].items():
        print(f"  {'OK  ' if info['confirmed'] else 'FAIL'} {name:<15} "
              f"{info['source']:<45} {info['detail']}")

    d = result["decision"]
    print(f"\n=== DECISION ===\n  state={d['state']}  auto_post={d['auto_post']}  "
          f"reasons={d['reasons']}")


def cmd_parse(args) -> int:
    result = analyse_file(args.path)
    if not args.json_only:
        _print_human(result)
        print("\n=== FULL JSON ===")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_batch(args) -> int:
    from .batch import invoice_paths, run_batch

    reset_stats()
    paths = invoice_paths(args.dir)
    if args.limit:
        paths = paths[: args.limit]
    rows = run_batch(paths, model=args.model, post=not args.no_post, db_path=args.db)

    print(f"\n{'file':<16}{'invoice':<15}{'partner':<9}{'total':>11}  "
          f"{'category':<20}{'action':<22}{'accounting_id':<12} reasons")
    print("-" * 140)
    for r in rows:
        cat = CATEGORY.get(r["action"], "failed_or_uncertain")
        print(f"{r['file']:<16}{(r['invoice_number'] or '-'):<15}"
              f"{(r['partner_code'] or '-'):<9}{_money(r['total_amount']):>11}  "
              f"{cat:<20}{r['action']:<22}{(r['accounting_id'] or '-'):<12}"
              f"{','.join(r['reasons'])}")

    print("\nCATEGORY TOTALS (mutually exclusive)")
    counts = {c: 0 for c in CATEGORY_ORDER}
    for r in rows:
        counts[CATEGORY.get(r["action"], "failed_or_uncertain")] += 1
    for c in CATEGORY_ORDER:
        print(f"  {c:<20}{counts[c]:>3}")
    print(f"  {'TOTAL':<20}{sum(counts.values()):>3}")

    print("\nPER-FILE NOTES AND ANNOTATIONS")
    for r in rows:
        extra = list(r["notes"])
        ann = r.get("annotations") or {}
        if ann.get("detected"):
            extra.append(f"bank_change_detected=true applied=false "
                         f"policy='{ann['policy']}'")
        detail = r.get("detail") or {}
        if "printed_total_inconsistent" in detail:
            d = detail["printed_total_inconsistent"]
            extra.append(f"printed_total_inconsistent: printed {d['printed_subtotal']:,} + "
                         f"tax {d['printed_tax']:,} != total {d['printed_total']:,}; the API can "
                         f"only accept {d['api_expected_total']:,}")
        if extra:
            print(f"  {r['file']}")
            for e in extra:
                print(f"     - {e}")

    print("\nMODEL CALLS THIS RUN")
    errs = STATS["errors"]
    n429 = sum(1 for e in errs if e.get("status") == 429)
    print(f"  calls={STATS['calls']}  hits={STATS['hits']}  misses={STATS['misses']}  "
          f"http_errors={len(errs)}  rate_limit_429={n429}")
    for t in STATS["tokens"]:
        print(f"    page {t['page']} key={t['key']} prompt={t['prompt_tokens']} "
              f"image={t['image_tokens']} out={t['output_tokens']} "
              f"think={t['thought_tokens']} total={t['total_tokens']}")
    return 0


def cmd_reconcile(args) -> int:
    from .reconcile_state import reconcile_state

    rec = reconcile_state(args.db)
    print(json.dumps({k: v for k, v in rec.items()
                      if k not in ("api_rows", "local_rows")}, ensure_ascii=False, indent=2))
    print(f"\nAPI records: {rec['api_count']}   local posted: {rec['local_posted_count']}")
    print(f"discrepancy: {rec['has_discrepancy']}")
    return 1 if rec["has_discrepancy"] else 0


def cmd_review(args) -> int:
    from .review import INVOICE_DIR, ReviewError, ReviewRequest, decide_review

    path = Path(args.path)
    try:
        if path.resolve().parent != INVOICE_DIR.resolve():
            raise ReviewError(f"{args.path!r} is not in the invoice input set")
        result = analyse_file(path)
        req = ReviewRequest(file=path.name, action=args.action,
                            reviewer=args.reviewer, reason=args.reason,
                            approved_total=args.amount)
        out = decide_review(result, req, dry_run=not args.apply, db_path=args.db)
    except ReviewError as exc:
        print(json.dumps({"success": False, "file": path.name,
                          "action": getattr(args, "action", None),
                          "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    if out.get("error"):
        print(json.dumps({"success": False, **out}, ensure_ascii=False, indent=2,
                         default=str))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_reset(args) -> int:
    conn = connect(args.db)
    audit_id = reset_state(conn, args.reason)
    print(f"local state cleared ({args.db or 'out/app.db'})")
    print(f"audit entry #{audit_id}: {args.reason}")
    return 0


def cmd_audit(args) -> int:
    conn = connect(args.db)
    print(json.dumps(all_audit(conn), ensure_ascii=False, indent=2))
    return 0


def cmd_state(args) -> int:
    conn = connect(args.db)
    print(json.dumps(all_postings(conn), ensure_ascii=False, indent=2, default=str))
    return 0


def _http_ok(url: str, headers: dict | None = None) -> bool:
    import httpx
    try:
        return httpx.get(url, headers=headers or {}, timeout=1.5).status_code < 500
    except Exception:                             # noqa: BLE001 - "not answering yet"
        return False


def _spawn(cmd: list[str], log: Path) -> int:
    import subprocess
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fh:
        p = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                             stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
    return p.pid


def _wait_until(check, seconds: float = 25.0) -> bool:
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.3)
    return False


def cmd_up(args) -> int:
    """One command: make sure the API and the UI are up, run the batch, summarise.

    It never reposts: if the local audit trail already says an invoice was posted
    and the API has lost it, the batch reports `local_ahead_of_api` and stops
    there, exactly as it does when run by hand.
    """
    from .reconcile_state import reconcile_state

    headers = {"X-API-Key": settings.api_key}
    mode = "replay" if settings.llm_mode != "live" else "live"
    print(f"LLM_MODE={mode}   UI_DRY_RUN={os.environ.get('UI_DRY_RUN', '1')}")

    if _http_ok(f"{settings.api_base_url}/partners", headers):
        print(f"accounting API already answering on {settings.api_base_url} - reusing it")
    else:
        pid = _spawn([sys.executable, str(ROOT / "accounting_api.py")], ROOT / "out" / "api.log")
        if not _wait_until(lambda: _http_ok(f"{settings.api_base_url}/partners", headers)):
            print(f"accounting API did not come up (pid {pid}); see out/api.log")
            return 1
        print(f"accounting API started on {settings.api_base_url} (pid {pid})")

    ui_url = f"http://127.0.0.1:{args.port}"
    if _http_ok(ui_url + "/"):
        print(f"review UI already answering on {ui_url} - reusing it")
    else:
        pid = _spawn([sys.executable, "-m", "app.cli", "ui", "--port", str(args.port)],
                     ROOT / "out" / "ui.log")
        if not _wait_until(lambda: _http_ok(ui_url + "/")):
            print(f"review UI did not come up (pid {pid}); see out/ui.log")
            return 1
        print(f"review UI started on {ui_url} (pid {pid})")

    rc = cmd_batch(argparse.Namespace(dir=None, limit=None, model=None,
                                      no_post=False, db=None))

    rec = reconcile_state(None)
    print("\n=== FINAL STATE ===")
    print(f"  GET /invoices  {rec['api_count']} records")
    print(f"  local audit    {rec['local_posted_count']} posted")
    print(f"  discrepancy    {rec['has_discrepancy']} (never repaired automatically)")
    print(f"  review UI      {ui_url}")
    return rc


def cmd_ui(args) -> int:
    import uvicorn

    from .web import app as web_app

    print(f"review UI on http://{args.host}:{args.port}  "
          f"(dry_run={os.environ.get('UI_DRY_RUN', '1') != '0'})")
    uvicorn.run(web_app, host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument("--db", default=None, help="local state database (default out/app.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("parse", help="extract, verify and decide for one file")
    p.add_argument("path")
    p.add_argument("--json-only", action="store_true")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("batch", help="run every invoice and post the approved ones")
    p.add_argument("--dir", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--no-post", action="store_true")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("reconcile", help="compare local audit trail with the API")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("review", help="record a human decision (dry run unless --apply)")
    p.add_argument("path")
    p.add_argument("--action", required=True,
                   choices=["approve_corrected_amount", "return_to_supplier"])
    p.add_argument("--reviewer", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--amount", type=int, default=None)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("reset-state", help="clear local state and log why")
    p.add_argument("--reason", required=True,
                   help="why the working state is being wiped; kept in the audit log")
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("audit", help="print the append-only audit log")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("state", help="dump local postings")
    p.set_defaults(func=cmd_state)

    p = sub.add_parser("ui", help="serve the review UI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=settings.ui_port)
    p.set_defaults(func=cmd_ui)

    p = sub.add_parser("up", help="start API + UI if needed, run the batch, print the summary")
    p.add_argument("--port", type=int, default=settings.ui_port)
    p.set_defaults(func=cmd_up)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
