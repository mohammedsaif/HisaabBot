"""hisaab [--db PATH] make-data | seed | outstanding | ingest FILES… | ask "…" | demo"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from pathlib import Path

from hisaab.config import DATA, ROOT, SCREENSHOTS, load_rules
from hisaab.ledger import Ledger, rupees
from hisaab.pipeline import OfflineReader, read_screenshot


def default_db() -> Path:
    return Path(os.environ.get("HISAAB_DB") or ROOT / "hisaab.db")


def make_reader(rules: dict, offline: bool):
    from hisaab.sie import SIEReader, sie_configured

    if offline:
        return OfflineReader(rules)
    if not sie_configured():
        print("SIE_API_KEY / SIE_BASE_URL not set — using the offline reader.", file=sys.stderr)
        return OfflineReader(rules)
    return SIEReader(rules)


def seed(ledger: Ledger, data_dir: Path = DATA) -> tuple[int, int]:
    with open(data_dir / "customers.csv", encoding="utf-8", newline="") as f:
        parties = list(csv.DictReader(f))
    for row in parties:
        ledger.add_party(row["name"], row.get("phone") or None, row.get("upi_ids") or "")
    with open(data_dir / "dues.csv", encoding="utf-8", newline="") as f:
        dues = list(csv.DictReader(f))
    for row in dues:
        ledger.add_due(row["party"], row["amount"], row.get("ref") or None, row.get("due_date") or None)
    return len(parties), len(dues)


def reader_banner(reader, rules: dict) -> str:
    m = rules["models"]
    if isinstance(reader, OfflineReader):
        return "Reader: OFFLINE stand-in (no SIE calls — for tests and demos without keys)"
    return (f"Reader: Superlinked SIE — OCR {m['ocr']} · classify {m['decide']} · extract {m['extract']}")


def ingest(ledger: Ledger, reader, rules: dict, files: list[Path], as_json: bool = False,
           trace: bool = False) -> list:
    results = []
    for path in files:
        seen = len(getattr(reader, "trace", []))
        receipt = read_screenshot(reader, path.read_bytes(), str(path), rules)
        outcome = ledger.record(receipt)
        results.append((path, receipt, outcome))
        if trace and not as_json:
            for t in getattr(reader, "trace", [])[seen:]:
                result = t["result"] if len(t["result"]) <= 110 else t["result"][:107] + "..."
                print(f"    SIE {t['model']:<28} {t['ms']:>6} ms  {result}")
        if as_json:
            print(json.dumps({"file": path.name, "outcome": outcome.status, "payment_id": outcome.payment_id,
                              "message": outcome.message, "receipt": receipt.as_json()},
                             ensure_ascii=False, indent=2))
        else:
            print(f"{path.stem:<24} {outcome.message}")
    return results


def print_outstanding(ledger: Ledger) -> None:
    rows = ledger.outstanding()
    print(f"\n{'Customer':<16}{'Billed':>14}{'Paid':>14}{'Balance':>14}   Oldest due")
    print("-" * 72)
    for r in rows:
        print(f"{r['party']:<16}{r['billed']:>14}{r['paid']:>14}{r['balance']:>14}   {r['oldest_due'] or '-'}")
    total = sum(r["balance_paise"] for r in rows)
    print("-" * 72)
    print(f"{'Total due':<16}{'':>28}{rupees(total):>14}")


def print_waiting(ledger: Ledger) -> None:
    waiting = ledger.payments(days=None, status="question")
    if not waiting:
        return
    print("\nWaiting for you:")
    for p in sorted(waiting, key=lambda p: p["payment_id"]):
        who = p["payer_name"] or p["payer_upi"] or "unknown sender"
        print(f"  #{p['payment_id']}  {p['amount'] or '?'} from {who}: {' '.join(p['questions'])}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # ₹ and emoji on Windows consoles
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    ap = argparse.ArgumentParser(prog="hisaab", description="Forward the screenshot. The agent keeps the hisaab.")
    ap.add_argument("--db", type=Path, help="SQLite ledger path (default: $HISAAB_DB or ./hisaab.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("make-data", help="write the 9 synthetic screenshots")
    sub.add_parser("seed", help="load data/customers.csv and data/dues.csv")
    sub.add_parser("outstanding", help="who owes what")
    p_ing = sub.add_parser("ingest", help="read screenshots and book them")
    p_ing.add_argument("files", nargs="+", type=Path)
    p_ing.add_argument("--offline", action="store_true", help="no SIE: read the synthetic text instead")
    p_ing.add_argument("--json", action="store_true")
    p_ing.add_argument("--trace", action="store_true", help="print every SIE call: model, latency, result")
    p_ask = sub.add_parser("ask", help="ask the agent a question about the ledger")
    p_ask.add_argument("question")
    p_demo = sub.add_parser("demo", help="fresh demo.db: seed, make data, ingest all 9 samples")
    p_demo.add_argument("--offline", action="store_true")
    p_demo.add_argument("--trace", action="store_true", help="print every SIE call: model, latency, result")
    args = ap.parse_args(argv)

    rules = load_rules()

    if args.cmd == "make-data":
        for p in __import__("hisaab.sample_data", fromlist=["make_data"]).make_data():
            print(p)
        return 0

    if args.cmd == "demo":
        from hisaab.sample_data import make_data

        db = args.db or ROOT / "demo.db"
        if db.exists():
            db.unlink()
        ledger = Ledger(db)
        n_p, n_d = seed(ledger)
        print(f"Seeded {n_p} customers and {n_d} bills into {db.name}.")
        files = make_data(SCREENSHOTS)
        print(f"Made {len(files)} screenshots in {SCREENSHOTS.relative_to(ROOT)}.\n")
        reader = make_reader(rules, args.offline)
        print(reader_banner(reader, rules) + "\n")
        ingest(ledger, reader, rules, files, trace=args.trace)
        print_outstanding(ledger)
        print_waiting(ledger)
        print(f"\n[{type(reader).__name__}: {reader.calls} model calls]", file=sys.stderr)
        return 0

    ledger = Ledger(args.db or default_db())
    if args.cmd == "seed":
        n_p, n_d = seed(ledger)
        print(f"Seeded {n_p} customers and {n_d} bills.")
    elif args.cmd == "outstanding":
        print_outstanding(ledger)
        print_waiting(ledger)
    elif args.cmd == "ingest":
        reader = make_reader(rules, args.offline)
        if not args.json:
            print(reader_banner(reader, rules))
        ingest(ledger, reader, rules, args.files, as_json=args.json, trace=args.trace)
        print(f"[{type(reader).__name__}: {reader.calls} model calls]", file=sys.stderr)
    elif args.cmd == "ask":
        from hisaab.simple import make_agent

        bot = make_agent(ledger, rules)
        if getattr(bot, "uses_model", True) is False:
            print("(No ANTHROPIC_API_KEY: using the free keyword helper, no AI model.)", file=sys.stderr)
        print(bot.ask(args.question, user="cli"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
