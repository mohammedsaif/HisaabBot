"""One front door for every incoming message, shared by the WhatsApp webhook and the demo.

customer screenshot / voice note / text  ->  read  ->  ledger decision  ->  replies
owner text                               ->  agent (Claude or the free helper)  ->  reply

Every outgoing message, to customers and to the owner, goes through the SIE guard
first. If the guard says Unsafe, or can't be reached, the message is not sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from hisaab.lang import EN, customer_reply, detect_lang
from hisaab.ledger import Ledger, Outcome
from hisaab.pipeline import Receipt, read_screenshot, read_text_message

log = logging.getLogger(__name__)

SendFn = Callable[[str, str], None]


@dataclass
class Reply:
    to: str
    role: str  # customer | owner
    lang: str
    text: str
    guard_safe: bool
    guard_verdict: str
    sent: bool

    def as_json(self) -> dict[str, Any]:
        return {"to": self.to, "role": self.role, "language": self.lang, "text": self.text,
                "guard": {"safe": self.guard_safe, "verdict": self.guard_verdict}, "sent": self.sent}


@dataclass
class Handled:
    receipt: Receipt | None
    outcome: Outcome | None
    replies: list[Reply] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        rec = dict(self.outcome.record) if self.outcome else {}
        if self.receipt is not None:
            rec.setdefault("input", {})["text"] = self.receipt.text
        rec["replies"] = [r.as_json() for r in self.replies]
        return rec


def _customer_status(receipt: Receipt, outcome: Outcome) -> str:
    if outcome.status == "rejected":
        if receipt.kind != "screenshot":
            return "not_payment"  # a greeting, a question, an empty voice note
        return "not_payment" if "not a payment" in receipt.reason or "doesn't say" in receipt.reason else "rejected"
    if outcome.status == "question" and receipt.need_details:
        return "need_details"
    return outcome.status  # booked | pending | duplicate | question


class Inbox:
    def __init__(self, ledger: Ledger, reader: Any, rules: dict, owners: set[str] | None = None,
                 send: SendFn | None = None, agent: Any | None = None):
        self.ledger = ledger
        self.reader = reader
        self.rules = rules
        self.owners = {o.lstrip("+") for o in (owners or set())}
        self._send = send or (lambda to, text: log.info("would send to %s: %s", to, text))
        if agent is None:
            from hisaab.simple import make_agent

            agent = make_agent(ledger, rules, notify=self.notify_customer)
        else:
            agent.notify = self.notify_customer
        self.agent = agent
        self.outbox: list[Reply] = []

    # ── sending, always through the guard ───────────────────────────────────
    def deliver(self, to: str, text: str, lang: str = EN, role: str = "customer") -> Reply:
        safe, verdict = self.reader.guard(text)
        if not safe and role == "owner" and _pii_only(verdict):
            # The owner's own ledger data (phone numbers, UTRs) is meant for them: the live
            # guard rated it "Controversial / PII". Anything else not Safe is still held.
            safe = True
        reply = Reply(to=to, role=role, lang=lang, text=text, guard_safe=safe, guard_verdict=verdict, sent=False)
        if safe:
            self._send(to, text)
            reply.sent = True
        else:
            log.warning("guard blocked a message to %s: %s | %s", to, verdict, text)
            for owner in self.owners:
                if owner != to:
                    self._send(owner, f"⚠️ The safety check stopped a message to +{to} ({verdict.splitlines()[0]}). "
                                      f"Please reply to them yourself.")
        self.outbox.append(reply)
        return reply

    def notify_customer(self, view: dict[str, Any], status: str) -> None:
        """Called when the owner approves or rejects: tell the customer, in their language."""
        phone = view.get("customer_phone")
        if not phone or phone in self.owners:
            return
        lang = self.ledger.lang_for(phone) or view.get("lang") or EN  # their latest language
        text = customer_reply(status, lang, amount=view.get("amount") or "", utr=view.get("utr"),
                              balance=view.get("balance") or "")
        self.deliver(phone, text, lang)

    # ── customers ─────────────────────────────────────────────────────────
    def screenshot(self, sender: str, image: bytes, item_id: str, now: datetime | None = None) -> Handled:
        receipt = read_screenshot(self.reader, image, item_id, self.rules, now=now)
        receipt.lang = self.ledger.lang_for(sender) or EN
        return self._finish(sender, receipt)

    def voice(self, sender: str, audio: bytes, fmt: str, item_id: str, now: datetime | None = None) -> Handled:
        from hisaab.sie import ReadError

        try:
            text = self.reader.transcribe(audio, fmt, item_id)
        except ReadError as exc:
            log.warning("transcription failed: %s", exc)
            text = ""
        receipt = read_text_message(self.reader, text, item_id, self.rules, now=now, kind="voice")
        return self._finish(sender, receipt)

    def text(self, sender: str, text: str, item_id: str, now: datetime | None = None) -> Handled:
        receipt = read_text_message(self.reader, text, item_id, self.rules, now=now, kind="text")
        return self._finish(sender, receipt)

    def _finish(self, sender: str, receipt: Receipt) -> Handled:
        if receipt.kind != "screenshot" and receipt.text:
            self.ledger.set_lang(sender, receipt.lang)
        outcome = self.ledger.record(receipt, source_phone=sender)
        handled = Handled(receipt, outcome)
        if sender in self.owners:  # the owner forwarded it: they get the full decision
            handled.replies.append(self.deliver(sender, outcome.message, EN, role="owner"))
            return handled
        status = _customer_status(receipt, outcome)
        bal = outcome.record.get("balance_due") or ""
        text = customer_reply(status, receipt.lang,
                              amount=_fmt_amount(receipt), utr=receipt.utr, balance=bal)
        handled.replies.append(self.deliver(sender, text, receipt.lang))
        if outcome.status in ("question", "pending"):
            for owner in self.owners:
                handled.replies.append(self.deliver(owner, f"From +{sender}: {outcome.message}", EN, role="owner"))
        return handled

    # ── owner ─────────────────────────────────────────────────────────────
    def owner(self, sender: str, text: str) -> Reply:
        answer = self.agent.ask(text, user=sender)
        return self.deliver(sender, answer, detect_lang(text), role="owner")


def _pii_only(verdict: str) -> bool:
    v = verdict or ""
    cats = next((ln.split(":", 1)[1] for ln in v.splitlines() if ln.lower().startswith("categories:")), "")
    return "safety: controversial" in v.lower() and {c.strip().lower() for c in cats.split(",") if c.strip()} == {"pii"}


def _fmt_amount(r: Receipt) -> str:
    from hisaab.parse import format_inr

    return format_inr(r.amount) if r.amount is not None else ""
