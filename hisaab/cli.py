"""hisaab [--db PATH] make-data | seed | outstanding | ingest FILES… | text "…" | voice FILE | ask "…" | demo"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from pathlib import Path

import yaml

from hisaab.config import DATA, ROOT, SCREENSHOTS, load_rules
from hisaab.lang import LANG_NAMES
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
    return (f"Reader: Superlinked SIE — OCR {m['ocr']} · classify {m['decide']} · extract {m['extract']}"
            f" · speech {m['speech']} · guard {m['guard']}")


def print_trace(reader, seen: int) -> int:
    trace = getattr(reader, "trace", [])
    for t in trace[seen:]:
        result = " ".join(str(t["result"]).split())
        result = result if len(result) <= 110 else result[:107] + "..."
        print(f"    SIE {t['model']:<30} {t['ms']:>6} ms  {result}")
    return len(trace)


def ingest(ledger: Ledger, reader, rules: dict, files: list[Path], as_json: bool = False,
           trace: bool = False) -> list:
    results = []
    for path in files:
        seen = len(getattr(reader, "trace", []))
        receipt = read_screenshot(reader, path.read_bytes(), str(path), rules)
        outcome = ledger.record(receipt)
        results.append((path, receipt, outcome))
        if trace and not as_json:
            print_trace(reader, seen)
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
    from hisaab.simple import SimpleAgent

    text = SimpleAgent(ledger).waiting_text()
    print("\n" + text)


def print_handled(name: str, sender: str, kind: str, handled, reader, seen: int, trace: bool) -> int:
    print(f"\n── {name} · {kind} from +{sender}")
    if handled.receipt is not None and handled.receipt.kind != "screenshot":
        print(f"  heard/read: {handled.receipt.text}")
    if trace:
        seen = print_trace(reader, seen)
    if handled.outcome is not None:
        print(f"  decision: {handled.outcome.message}")
    for r in handled.replies:
        if r.role != "customer":
            continue
        verdict = (r.guard_verdict.splitlines() or ["?"])[0]
        sent = "sent" if r.sent else "BLOCKED"
        print(f"  → customer [{LANG_NAMES.get(r.lang, r.lang)} · guard: {verdict} · {sent}]: {r.text}")
    return len(getattr(reader, "trace", []))


def run_demo(db: Path, rules: dict, offline: bool, trace: bool, out_json: Path) -> int:
    from hisaab.inbox import Inbox
    from hisaab.sample_data import make_data

    if db.exists():
        db.unlink()
    ledger = Ledger.from_rules(db, rules)
    n_p, n_d = seed(ledger)
    print(f"Seeded {n_p} customers and {n_d} bills into {db.name}. Owner approval: "
          f"{'on' if ledger.require_approval else 'off'}.")
    files = {p.stem: p for p in make_data(SCREENSHOTS)}
    script = yaml.safe_load((DATA / "messages.yaml").read_text(encoding="utf-8"))
    owner = str(script["owner"]["phone"])
    reader = make_reader(rules, offline)
    print(reader_banner(reader, rules))

    outbox: list[tuple[str, str]] = []
    inbox = Inbox(ledger, reader, rules, owners={owner}, send=lambda to, text: outbox.append((to, text)))
    events: list[dict] = []
    seen = 0

    print("\n═══ 1. Screenshots ═══")
    for stem, sender in script["screenshots"].items():
        sender = str(sender)
        h = inbox.screenshot(sender, files[stem].read_bytes(), stem)
        seen = print_handled(stem, sender, "screenshot", h, reader, seen, trace)
        events.append({"id": stem, "from": sender, **h.as_json()})

    print("\n═══ 2. Voice notes and text messages ═══")
    for m in script["messages"]:
        sender = str(m["sender"])
        if m["kind"] == "voice":
            path = ROOT / m["file"]
            h = inbox.voice(sender, path.read_bytes(), path.suffix.lstrip(".") or "wav", m["id"])
        else:
            h = inbox.text(sender, m["text"], m["id"])
        seen = print_handled(m["id"], sender, m["kind"], h, reader, seen, trace)
        events.append({"id": m["id"], "from": sender, "shows": m.get("shows"), **h.as_json()})

    print("\n═══ 3. The owner replies on WhatsApp ═══")
    for said in script["owner"]["says"]:
        start = len(inbox.outbox)
        reply = inbox.owner(owner, said)
        print(f"\n  owner: {said}")
        if trace:
            seen = print_trace(reader, seen)
        print("  bot:   " + reply.text.replace("\n", "\n         "))
        told = [r for r in inbox.outbox[start:] if r.role == "customer"]
        for r in told:
            print(f"  → +{r.to} [{LANG_NAMES.get(r.lang, r.lang)} · guard: {r.guard_verdict.splitlines()[0]}]: {r.text}")
        events.append({"id": f"owner: {said}", "from": owner, "owner_reply": reply.as_json(),
                       "customers_told": [r.as_json() for r in told]})

    print("\n═══ Result ═══")
    print_outstanding(ledger)
    print_waiting(ledger)

    blocked = sum(not r.sent for r in inbox.outbox)
    out = {"business": rules["business"]["name"], "reader": type(reader).__name__,
           "model_calls": reader.calls, "messages_sent": len(inbox.outbox), "messages_blocked_by_guard": blocked,
           "events": events, "outstanding": ledger.outstanding(),
           "waiting": {"ready_to_approve": ledger.payments(days=None, status="pending"),
                       "need_answer": ledger.payments(days=None, status="question")}}
    out_json.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nStructured output: {out_json.relative_to(ROOT) if out_json.is_relative_to(ROOT) else out_json}")
    print(f"[{type(reader).__name__}: {reader.calls} model calls · {len(inbox.outbox)} messages, "
          f"{blocked} blocked by the guard]", file=sys.stderr)
    return 0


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
    p_txt = sub.add_parser("text", help="a customer's WhatsApp text claiming a payment")
    p_txt.add_argument("message")
    p_txt.add_argument("--from", dest="sender", default="919000000000", help="sender's phone")
    p_txt.add_argument("--offline", action="store_true")
    p_txt.add_argument("--trace", action="store_true")
    p_voice = sub.add_parser("voice", help="a customer's voice note (wav/ogg/mp3)")
    p_voice.add_argument("file", type=Path)
    p_voice.add_argument("--from", dest="sender", default="919000000000", help="sender's phone")
    p_voice.add_argument("--offline", action="store_true")
    p_voice.add_argument("--trace", action="store_true")
    p_ask = sub.add_parser("ask", help="ask the agent a question about the ledger")
    p_ask.add_argument("question")
    p_demo = sub.add_parser("demo", help="fresh demo.db: 9 screenshots, a voice note, 3 texts, owner approvals")
    p_demo.add_argument("--offline", action="store_true")
    p_demo.add_argument("--json-out", type=Path, default=ROOT / "demo_output.json")
    p_demo.add_argument("--trace", action="store_true", help="print every SIE call: model, latency, result")
    args = ap.parse_args(argv)

    rules = load_rules()

    if args.cmd == "make-data":
        for p in __import__("hisaab.sample_data", fromlist=["make_data"]).make_data():
            print(p)
        return 0

    if args.cmd == "demo":
        return run_demo(args.db or ROOT / "demo.db", rules, args.offline, args.trace, args.json_out)

    ledger = Ledger.from_rules(args.db or default_db(), rules)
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
    elif args.cmd in ("text", "voice"):
        from hisaab.inbox import Inbox

        reader = make_reader(rules, args.offline)
        inbox = Inbox(ledger, reader, rules, send=lambda to, text: None)
        sender = args.sender.lstrip("+")
        if args.cmd == "text":
            h = inbox.text(sender, args.message, "cli-text")
        else:
            h = inbox.voice(sender, args.file.read_bytes(), args.file.suffix.lstrip(".") or "wav", args.file.stem)
        print_handled(args.cmd, sender, args.cmd, h, reader, 0, args.trace)
        print(json.dumps(h.as_json(), ensure_ascii=False, indent=2, default=str))
    elif args.cmd == "ask":
        from hisaab.simple import make_agent

        bot = make_agent(ledger, rules)
        if getattr(bot, "uses_model", True) is False:
            print("(No ANTHROPIC_API_KEY: using the free keyword helper, no AI model.)", file=sys.stderr)
        print(bot.ask(args.question, user="cli"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
