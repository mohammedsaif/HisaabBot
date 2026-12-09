"""Turn a real HisaabBot run (demo_output.json) into the data the showcase console replays.

    uv run python console/build_replay.py            # reads demo_output.json, writes console/replay.json

Nothing here is invented: every text, score, extracted field, match, check, reply and guard
verdict is copied from the run's structured output. The script only works out which SIE model
produced each piece (OCR / Whisper / Decide / GLiNER2 / Qwen3Guard) so the console can show
the calls step by step, and it checks that its count matches the run's own total.
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent
LANG = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "kn": "Kannada"}

# The order the story is told in, and how long the console lingers on each event (seconds).
STORY = [
    ("01_gpay_ramesh", 15), ("02_phonepe_anitha", 7), ("03_paytm_kiran", 7),
    ("04_gpay_ramesh_again", 10), ("05_phonepe_pending", 11), ("06_gpay_other_shop", 12),
    ("07_gpay_new_customer", 11), ("08_paytm_old", 10), ("09_chat_not_payment", 9),
    ("10_voice_kiran", 15), ("11_text_suresh_hinglish", 12), ("12_text_anitha_hindi", 13),
    ("13_text_ramesh_unclear", 10), ("owner: waiting", 12), ("owner: ok #1 #2 #3", 14),
]

CAPTIONS = {
    "01_gpay_ramesh": "Ramesh pays ₹4,500 on Google Pay and forwards the screenshot. Three SIE models read it; Python checks every value is really on the receipt; it waits for the owner's OK.",
    "02_phonepe_anitha": "Anitha's PhonePe receipt: same pipeline, matched by phone number and name.",
    "03_paytm_kiran": "Kiran on Paytm: matched by the UPI ID already on file.",
    "04_gpay_ramesh_again": "Ramesh forwards the same screenshot again. Same UTR, so it is never counted twice.",
    "05_phonepe_pending": "A PhonePe screenshot that says Pending. Not a payment yet, so the customer is told to resend once it's successful.",
    "06_gpay_other_shop": "A real payment, but to Manjunath Hardware. HisaabBot asks the owner instead of guessing.",
    "07_gpay_new_customer": "Farhan isn't a customer yet. The owner is asked who he is.",
    "08_paytm_old": "A screenshot from 70 days ago, for more than Anitha owes. Two questions for the owner.",
    "09_chat_not_payment": "Not every screenshot is a payment. Decide spots a chat and the bot asks for the receipt.",
    "10_voice_kiran": "A voice note. Whisper on SIE transcribes it, 'Kieran Hedge' still matches Kiran Hegde, and with no receipt the owner is told to check the bank app first.",
    "11_text_suresh_hinglish": "A Hinglish text: 'Suresh G ka 8000 bhej diya'. The reply comes back in Hinglish.",
    "12_text_anitha_hindi": "Anitha writes in Hindi that she sent ₹15,000, but she owes nothing. A business rule holds it: advance, or a mistake? Her reply is in Hindi.",
    "13_text_ramesh_unclear": "No amount, no UTR. Nothing to record, so the owner gets a specific question.",
    "owner: waiting": "The owner asks what is waiting. Ready-to-approve payments on top, questions below.",
    "owner: ok #1 #2 #3": "The owner replies 'ok #1 #2 #3'. Only now does money move in the khata, and each customer is told in their own language.",
}


def sie_steps(e: dict, models: dict, min_score: float) -> list[dict]:
    """The SIE calls behind one event, rebuilt from what the run recorded."""
    steps: list[dict] = []
    inp = e.get("input")
    if inp:
        kind = inp["kind"]
        if kind == "screenshot":
            steps.append({"kind": "ocr", "model": models["ocr"], "title": "Read the screenshot",
                          "out": inp["text"]})
        elif kind == "voice":
            steps.append({"kind": "speech", "model": models["speech"], "title": "Transcribe the voice note",
                          "out": inp["text"]})
        c = inp.get("classifier") or {}
        steps.append({"kind": "decide", "model": models["decide"], "title": "What is this message?",
                      "label": c.get("label"), "score": c.get("score")})
        # Same early exit as hisaab/pipeline.py: a screenshot Decide confidently calls "not_payment"
        # (and that isn't a pending/failed receipt) stops before GLiNER2.
        stopped = (kind == "screenshot" and c.get("label") == "not_payment"
                   and (c.get("score") or 0) >= min_score and e.get("decision") == "rejected"
                   and not (e.get("payment") or {}).get("amount"))
        if not stopped:
            p = e.get("payment") or {}
            fields = {k: v for k, v in p.items() if v and k not in ("currency", "paid_at")}
            steps.append({"kind": "extract", "model": models["extract"], "title": "Pull out the payment",
                          "fields": fields})
        for r in e.get("replies", []):
            steps.append({"kind": "guard", "model": models["guard"], "title": f"Safe to send to the {r['role']}?",
                          "verdict": r["guard"]["verdict"], "safe": r["guard"]["safe"]})
    else:
        replies = [e["owner_reply"], *e.get("customers_told", [])]
        for r in replies:
            steps.append({"kind": "guard", "model": models["guard"], "title": f"Safe to send to the {r['role']}?",
                          "verdict": r["guard"]["verdict"], "safe": r["guard"]["safe"]})
    return steps


def main() -> None:
    src = ROOT / (sys.argv[1] if len(sys.argv) > 1 else "demo_output.json")
    run = json.loads(src.read_text(encoding="utf-8"))
    rules = yaml.safe_load((ROOT / "rules.yaml").read_text(encoding="utf-8"))
    models = rules["models"]
    by_id = {e["id"]: e for e in run["events"]}

    assets = OUT / "assets"
    assets.mkdir(exist_ok=True)
    customers = {}
    with open(ROOT / "data" / "customers.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            customers[row["phone"]] = row["name"]
    owner_phone = None

    events = []
    total_calls = 0
    for eid, dwell in STORY:
        e = by_id[eid]
        steps = sie_steps(e, models, rules["thresholds"]["min_type_score"])
        total_calls += len(steps)
        item = {"id": eid, "dwell": dwell, "caption": CAPTIONS.get(eid, ""), "from": e["from"],
                "sender": customers.get(e["from"]), "steps": steps}
        if "input" in e:
            kind = e["input"]["kind"]
            item.update(kind=kind, language=LANG.get(e["input"]["language"], e["input"]["language"]),
                        text=e["input"]["text"], decision=e["decision"], payment_id=e.get("payment_id"),
                        payment=e.get("payment"), match=e.get("match"), checks=e.get("checks", []),
                        questions=e.get("questions", []), owner_message=e.get("owner_message"),
                        balance_due=e.get("balance_due"),
                        replies=[{**r, "language": LANG.get(r["language"], r["language"])} for r in e.get("replies", [])])
            if kind == "screenshot":
                img = ROOT / "data" / "screenshots" / f"{eid}.png"
                shutil.copy(img, assets / img.name)
                item["media"] = f"assets/{img.name}"
            elif kind == "voice":
                wav = ROOT / "data" / "voice" / f"{eid}.wav"
                shutil.copy(wav, assets / wav.name)
                item["media"] = f"assets/{wav.name}"
        else:
            owner_phone = e["from"]
            item.update(kind="owner", text=eid.split(": ", 1)[1],
                        owner_reply={**e["owner_reply"], "language": LANG.get(e["owner_reply"]["language"])},
                        customers_told=[{**r, "language": LANG.get(r["language"], r["language"]),
                                         "name": customers.get(r["to"])} for r in e.get("customers_told", [])])
        events.append(item)

    if total_calls != run["model_calls"]:
        sys.exit(f"Rebuilt {total_calls} SIE calls but the run reports {run['model_calls']}; not writing a replay that disagrees with the run.")

    opening = {}
    with open(ROOT / "data" / "dues.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            opening[row["party"]] = opening.get(row["party"], 0) + int(float(row["amount"]) * 100)

    replay = {
        "business": run["business"],
        "reader": run["reader"],
        # The run's own latest payment timestamp, not the file date (copies change mtimes).
        "recorded": max(datetime.fromisoformat(e["payment"]["paid_at"]) for e in run["events"]
                        if (e.get("payment") or {}).get("paid_at")).strftime("%d %b %Y"),
        "model_calls": run["model_calls"],
        "messages_sent": run["messages_sent"],
        "messages_blocked": run["messages_blocked_by_guard"],
        "models": models,
        "owner_phone": owner_phone,
        "opening": [{"party": p, "balance_paise": v} for p, v in opening.items()],
        "closing": run["outstanding"],
        "events": events,
    }
    (OUT / "replay.json").write_text(json.dumps(replay, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"console/replay.json: {len(events)} events, {total_calls} SIE calls (matches the run), recorded {replay['recorded']}")


if __name__ == "__main__":
    main()
