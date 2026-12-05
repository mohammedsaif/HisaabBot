"""The owner's side: a Claude tool-use agent that can only answer through ledger tools."""

from __future__ import annotations

import json
import logging
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from hisaab.ledger import AmbiguousParty, Ledger

log = logging.getLogger(__name__)

MAX_AMOUNT = Decimal("10000000")  # ₹1 crore
HISTORY_MESSAGES = 6

SYSTEM_PROMPT = """You are HisaabBot, the accounts assistant for {business}, a small business in India. \
The owner talks to you on WhatsApp. Customers pay over UPI and forward screenshots; a separate \
pipeline has already read those screenshots and booked them in the ledger, or held them as questions.

Today is {today}.

Rules:
- Every amount, date, UTR or name you state must come from a tool result. Never add, subtract or \
estimate; if you need a total, call the tool that returns it.
- Reply in the owner's language and script (English, Hinglish, Hindi, Kannada…), matching how they wrote.
- Keep it WhatsApp-short. Write amounts as ₹1,234.00. No markdown tables or headings.
- For a "question" payment, say what is unclear and how to resolve it, e.g. "reply: #12 is Ramesh Kumar".
- If a name matches several customers, ask which one.
- Only call add_due, approve_payment, reject_payment or resolve_question when the owner clearly asks you
to. Payments marked "pending" are ready to approve; "question" payments need the owner's answer first.
"""

TOOLS: list[dict[str, Any]] = [
    {
        "name": "outstanding",
        "description": "Every customer's billed, paid and balance due, highest balance first, with the oldest due date.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "statement",
        "description": "One customer's bills and payments by date with a running balance. "
                       "Accepts a full or first name ('Ramesh').",
        "input_schema": {"type": "object", "properties": {"party": {"type": "string"}}, "required": ["party"]},
    },
    {
        "name": "recent_payments",
        "description": "Payments received in the last N days. status: booked, question (waiting for the "
                       "owner) or rejected. Omit status for all.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Look-back window in days (default 7)."},
                "status": {"type": "string", "enum": ["booked", "question", "rejected"]},
            },
        },
    },
    {
        "name": "find_payment",
        "description": "Find payments by UTR (full or partial) and/or exact amount in rupees.",
        "input_schema": {
            "type": "object",
            "properties": {"utr": {"type": "string"}, "amount": {"type": "number"}},
        },
    },
    {
        "name": "day_total",
        "description": "Number and total of booked payments on one day (YYYY-MM-DD, default today).",
        "input_schema": {"type": "object", "properties": {"date": {"type": "string"}}},
    },
    {
        "name": "add_due",
        "description": "Add a bill (amount owed) for a customer. Only when the owner clearly asks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "party": {"type": "string"},
                "amount": {"type": "number", "description": "Rupees, more than 0."},
                "ref": {"type": "string", "description": "Invoice / bill reference."},
                "due_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["party", "amount"],
        },
    },
    {
        "name": "approve_payment",
        "description": "Record a payment that is ready to approve (#id), when the owner says ok / approve / haan "
                       "for it. Only when the owner clearly approves that id.",
        "input_schema": {"type": "object", "properties": {"payment_id": {"type": "integer"}},
                         "required": ["payment_id"]},
    },
    {
        "name": "reject_payment",
        "description": "Reject a held or ready payment (#id) when the owner says no / reject / galat for it.",
        "input_schema": {"type": "object", "properties": {"payment_id": {"type": "integer"}},
                         "required": ["payment_id"]},
    },
    {
        "name": "resolve_question",
        "description": "Book a held payment (#id) against a customer, when the owner tells you who it is "
                       "or confirms it. Remembers the payer's UPI ID for next time.",
        "input_schema": {
            "type": "object",
            "properties": {"payment_id": {"type": "integer"}, "party": {"type": "string"}},
            "required": ["payment_id", "party"],
        },
    },
]


def _amount(value: Any) -> Decimal:
    try:
        amt = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"'{value}' is not an amount.") from None
    if not (Decimal(0) < amt <= MAX_AMOUNT):
        raise ValueError("Amount must be more than ₹0 and at most ₹1 crore.")
    return amt


def _date(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        raise ValueError(f"'{value}' is not a date (use YYYY-MM-DD).") from None


def run_tool(ledger: Ledger, name: str, args: dict[str, Any]) -> Any:
    """Execute one tool. Raises ValueError/KeyError on bad input (the loop reports them as is_error)."""
    args = args or {}
    if name == "outstanding":
        return ledger.outstanding()
    if name == "statement":
        return ledger.statement(str(args["party"]))
    if name == "recent_payments":
        return ledger.payments(days=int(args.get("days") or 7), status=args.get("status") or None)
    if name == "find_payment":
        amount = _amount(args["amount"]) if args.get("amount") not in (None, "") else None
        return ledger.find_payment(utr=args.get("utr") or None, amount=amount)
    if name == "day_total":
        return ledger.totals(_date(args.get("date")))
    if name == "add_due":
        return ledger.add_due(str(args["party"]), _amount(args["amount"]), args.get("ref") or None,
                              _date(args.get("due_date")))
    if name == "resolve_question":
        return ledger.resolve(int(args["payment_id"]), str(args["party"]))
    if name == "approve_payment":
        return ledger.approve(int(args["payment_id"]))
    if name == "reject_payment":
        return ledger.reject(int(args["payment_id"]))
    raise KeyError(f"Unknown tool '{name}'.")


def _strip_paise(obj: Any) -> Any:
    """Tool results show formatted rupees only, so the model has nothing to do arithmetic on."""
    if isinstance(obj, dict):
        return {k: _strip_paise(v) for k, v in obj.items() if not k.endswith("_paise")}
    if isinstance(obj, list):
        return [_strip_paise(v) for v in obj]
    return obj


class Agent:
    def __init__(self, ledger: Ledger, rules: dict, client: Any | None = None, notify=None):
        self.ledger = ledger
        self.notify = notify
        self.rules = rules
        self.cfg = rules["agent"]
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client
        self.history: dict[str, list[dict[str, str]]] = {}

    def _system(self) -> str:
        return SYSTEM_PROMPT.format(business=self.rules["business"]["name"],
                                    today=date.today().strftime("%A, %d %b %Y"))

    def _request_kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        if self.cfg.get("effort"):
            kw["output_config"] = {"effort": self.cfg["effort"]}
        if self.cfg.get("fallbacks"):
            # Server-side refusal fallback (beta): another model answers if this one declines.
            kw["extra_headers"] = {"anthropic-beta": "server-side-fallback-2026-07-01"}
            kw["extra_body"] = {"fallbacks": self.cfg["fallbacks"]}
        return kw

    def ask(self, text: str, user: str = "owner") -> str:
        # History holds plain question/answer text only — never tool blocks — so trimming
        # it can never leave an orphaned tool_result at the front.
        past = self.history.get(user, [])
        messages: list[dict[str, Any]] = [*past, {"role": "user", "content": text}]
        answer = ""
        for _ in range(int(self.cfg.get("max_rounds", 8))):
            resp = self.client.messages.create(
                model=self.cfg["model"],
                max_tokens=int(self.cfg.get("max_tokens", 4000)),
                system=self._system(),
                tools=TOOLS,
                messages=messages,
                **self._request_kwargs(),
            )
            if resp.stop_reason == "refusal":
                answer = "Sorry, I can't help with that. Ask me about balances, payments or bills."
                break
            texts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
            if resp.stop_reason != "tool_use":
                answer = "\n".join(t for t in texts if t).strip()
                break
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for block in resp.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                try:
                    raw_out = run_tool(self.ledger, block.name, dict(block.input or {}))
                    if self.notify and block.name in ("approve_payment", "resolve_question", "reject_payment"):
                        self.notify(raw_out, "rejected_by_owner" if block.name == "reject_payment" else "booked")
                    out = _strip_paise(raw_out)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": json.dumps(out, ensure_ascii=False, default=str)})
                except (ValueError, KeyError, AmbiguousParty) as exc:
                    msg = exc.args[0] if exc.args else str(exc)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": str(msg), "is_error": True})
            messages.append({"role": "user", "content": results})
        else:
            answer = "That took too many steps. Please ask a simpler question."

        answer = answer or "Sorry, I couldn't work that out."
        self.history[user] = [*past, {"role": "user", "content": text},
                              {"role": "assistant", "content": answer}][-HISTORY_MESSAGES:]
        return answer
