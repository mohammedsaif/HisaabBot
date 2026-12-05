"""Free fallback for owner questions: keyword matching over the ledger, no AI model.

Used automatically when ANTHROPIC_API_KEY is not set. It covers the common owner
questions (balances, one customer, waiting payments, today's total, resolving a
held payment, adding a bill). Set the key to get the Claude agent back.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from hisaab import parse
from hisaab.ledger import AmbiguousParty, Ledger

HELP = (
    "I can help with:\n"
    "• baaki / outstanding: everyone's balance\n"
    "• Ramesh: one customer's statement\n"
    "• waiting: payments that need you\n"
    "• aaj / today (or kal / yesterday): money received\n"
    "• recent: payments in the last 7 days\n"
    "• a 12-digit UTR: find that payment\n"
    "• ok #3 (or ok 3 4): approve payments that are ready\n"
    "• no #3: reject one\n"
    "• #6 is Farhan Sheikh: record a held payment\n"
    "• add 5000 for Ramesh INV-1080: add a bill"
)

# Words that carry no customer name ("Ramesh ka kitna baaki hai?" -> "Ramesh").
FILLER = set("""
ka ki ke ko kitna kitni kitne baaki baki bakaya hai hain kya ho raha rahi balance due dues
outstanding how much does do owe owes owed statement of for what is the show me give tell
pay paid payment payments account hisaab hisab abhi ab please pls bhai sir anna ji
who kaun kis kiska kiski sab sabka sabki everyone all customers customer list money total
""".split())

APPROVE_RE = re.compile(r"^(?:ok|okay|approve|approved|yes|haan|ha|theek|done|confirm)\b[\s:]*((?:#?\s*\d+[\s,&]*(?:and\s+)?)+)[.!]?$", re.I)
REJECT_RE = re.compile(r"^(?:no|reject|nahi|cancel|wrong)\b[\s:]*((?:#?\s*\d+[\s,&]*(?:and\s+)?)+)[.!]?$", re.I)
RESOLVE_RE = re.compile(r"^#?\s*(\d+)\s*(?:is|=|->|hai|ka|:|se|from)\s+(.+?)\s*(?:hai)?[.!]?$", re.I)
ADD_DUE_RE = re.compile(
    r"^(?:add|bill|likho|jodo)\s+(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d{1,2})?)\s+(?:for|to|ko|ke liye)\s+"
    r"(.+?)(?:\s+(?:ref\s+)?([A-Z]{2,}[-/]?\d+))?\s*$",
    re.I,
)


def _has(text: str, *words: str) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text) for w in words)


class SimpleAgent:
    """Same interface as hisaab.agent.Agent: ask(text, user) -> reply."""

    uses_model = False

    def __init__(self, ledger: Ledger, rules: dict | None = None, notify=None):
        self.ledger = ledger
        self.rules = rules or {}
        self.notify = notify  # notify(view, status): tell the customer when the owner decides

    def ask(self, text: str, user: str = "owner") -> str:
        q = (text or "").strip()
        low = q.lower()
        if not q or _has(low, "help", "madad", "menu", "hi", "hello", "namaste"):
            return HELP
        try:
            return self._answer(q, low)
        except AmbiguousParty as exc:
            return str(exc)
        except (KeyError, ValueError) as exc:
            return (exc.args[0] if exc.args else str(exc)) + "\n\nSend 'help' to see what I can do."

    def _decide(self, ids: list[int], approve: bool) -> str:
        lines = []
        for pid in ids:
            try:
                v = self.ledger.approve(pid) if approve else self.ledger.reject(pid)
            except (KeyError, ValueError) as exc:
                lines.append(f"⚠️ #{pid}: {exc.args[0] if exc.args else exc}")
                continue
            if approve:
                lines.append(f"✅ #{pid} {v['amount']} recorded for {v['party']}. Balance due: {v['balance']}.")
            else:
                lines.append(f"🗑️ #{pid} {v['amount'] or ''} rejected. The customer will be asked for a screenshot.")
            if self.notify:
                self.notify(v, "booked" if approve else "rejected_by_owner")
        return "\n".join(lines)

    def _answer(self, q: str, low: str) -> str:
        for regex, approve in ((APPROVE_RE, True), (REJECT_RE, False)):
            m = regex.match(q)
            if m:
                return self._decide([int(n) for n in re.findall(r"\d+", m.group(1))], approve)

        m = RESOLVE_RE.match(q)
        if m:
            r = self.ledger.resolve(int(m.group(1)), m.group(2).strip())
            if self.notify:
                self.notify(r, "booked")
            return f"✅ #{r['payment_id']} {r['amount']} recorded against {r['party']}. Balance due: {r['balance']}."

        m = ADD_DUE_RE.match(q)
        if m:
            amount = parse.parse_amount(m.group(1))
            if amount is None or amount > 10_000_000:
                raise ValueError("Amount must be more than ₹0 and at most ₹1 crore.")
            r = self.ledger.add_due(m.group(2).strip(), amount, m.group(3))
            ref = f" ({r['ref']})" if r["ref"] else ""
            return f"🧾 Added {r['amount']}{ref} for {r['party']}. Balance due: {r['balance']}."

        utr = parse.parse_utr(q) if re.search(r"\d{12}", q.replace(" ", "")) else None
        if utr:
            return self._payments(self.ledger.find_payment(utr=utr), f"Nothing found for UTR {utr}.")

        if _has(low, "waiting", "pending", "question", "questions", "hold", "held", "confirm", "check", "approve"):
            return self.waiting_text()

        if _has(low, "aaj", "today", "kal", "yesterday"):
            day = date.today() - timedelta(days=1) if _has(low, "kal", "yesterday") else date.today()
            t = self.ledger.totals(day)
            label = "Today" if day == date.today() else "Yesterday"
            return f"{label} ({t['date']}): {t['count']} payment(s), {t['total']} received."

        if _has(low, "recent", "last", "latest", "payments"):
            return self._payments(self.ledger.payments(days=7, status="booked"),
                                  "No payments recorded in the last 7 days.")

        name = " ".join(w for w in re.findall(r"[a-zA-Z]+", q) if w.lower() not in FILLER)
        if name:
            return self._statement(name)

        if _has(low, "baaki", "baki", "outstanding", "due", "dues", "balance", "hisaab", "hisab", "total"):
            return self._outstanding()
        return HELP

    def waiting_text(self) -> str:
        ready = sorted(self.ledger.payments(days=None, status="pending"), key=lambda p: p["payment_id"])
        held = sorted(self.ledger.payments(days=None, status="question"), key=lambda p: p["payment_id"])
        if not ready and not held:
            return "Nothing is waiting for you. 👍"
        parts = []
        if ready:
            parts.append("Ready to approve (reply 'ok #id'):\n" + "\n".join(self._ready_line(p) for p in ready))
        if held:
            parts.append("Need your answer:\n" + "\n".join(self._waiting_line(p) for p in held))
        return "\n\n".join(parts)

    @staticmethod
    def _ready_line(p: dict[str, Any]) -> str:
        conf = f"{p['match_confidence']:.0%}" if p.get("match_confidence") is not None else "?"
        note = "" if p.get("kind") in (None, "screenshot") else f" · {p['kind']}, no receipt: check your bank app"
        return f"#{p['payment_id']} {p['amount']} from {p['party']} ({conf} match){note}"

    # ── formatting ──────────────────────────────────────────────────────────
    def _outstanding(self) -> str:
        rows = self.ledger.outstanding()
        lines = [f"• {r['party']}: {r['balance']}" for r in rows]
        total = sum(r["balance_paise"] for r in rows)
        from hisaab.ledger import rupees

        return "Baaki (balance due):\n" + "\n".join(lines) + f"\nTotal: {rupees(total)}"

    def _statement(self, name: str) -> str:
        st = self.ledger.statement(name)
        if st.get("ambiguous"):
            return st["message"]
        lines = []
        for ln in st["lines"]:
            sign = "+" if ln["kind"] == "bill" else "−"
            what = ln["ref"] or ln["kind"]
            lines.append(f"{ln['date']}  {sign}{ln['amount']}  {what}")
        body = "\n".join(lines) if lines else "No bills or payments yet."
        return f"{st['party']}\n{body}\nBalance due: {st['balance']}"

    @staticmethod
    def _waiting_line(p: dict[str, Any]) -> str:
        who = p.get("party") or p["payer_name"] or p["payer_upi"] or "unknown sender"
        why = " ".join(p["questions"])
        return f"#{p['payment_id']} {p['amount'] or '?'} from {who}: {why}\n   reply: #{p['payment_id']} is <customer name>"

    @staticmethod
    def _payments(rows: list[dict[str, Any]], empty: str) -> str:
        if not rows:
            return empty
        out = []
        for p in rows[:10]:
            who = p["party"] or p["payer_name"] or "?"
            when = (p["paid_at"] or "")[:10]
            utr = f" UTR {p['utr']}" if p["utr"] else ""
            out.append(f"#{p['payment_id']} {p['amount']} {who} {when}{utr} [{p['status']}]")
        return "\n".join(out)


def make_agent(ledger: Ledger, rules: dict, notify=None):
    """Claude agent if an Anthropic key is set, otherwise the free keyword fallback."""
    import os

    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        from hisaab.agent import Agent

        return Agent(ledger, rules, notify=notify)
    return SimpleAgent(ledger, rules, notify=notify)
