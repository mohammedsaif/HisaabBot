"""All offline: no API keys, no network."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from hisaab import parse
from hisaab.agent import Agent, run_tool
from hisaab.cli import seed
from hisaab.config import load_rules
from hisaab.ledger import Ledger
from hisaab.pipeline import BOOKABLE, QUESTION, REJECTED, OfflineReader, read_screenshot
from hisaab.sample_data import make_data

NOW = datetime(2026, 12, 4, 15, 0)


@pytest.fixture(scope="session")
def rules():
    return load_rules()


@pytest.fixture(scope="session")
def shots(tmp_path_factory):
    paths = make_data(tmp_path_factory.mktemp("shots"), now=NOW)
    return {p.stem: p for p in paths}


@pytest.fixture
def reader(rules):
    return OfflineReader(rules)


def read(name, shots, reader, rules):
    p = shots[name]
    return read_screenshot(reader, p.read_bytes(), str(p), rules, now=NOW)


@pytest.fixture
def ledger():
    led = Ledger(":memory:")
    seed(led)
    yield led
    led.close()


# ── parse ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw, want", [
    ("₹4,500", Decimal("4500.00")),
    ("Rs. 2450.5", Decimal("2450.50")),
    ("INR 12,000.00", Decimal("12000.00")),
    ("4500", Decimal("4500.00")),
    ("garbage", None),
    ("₹0", None),
    ("", None),
])
def test_parse_amount(raw, want):
    assert parse.parse_amount(raw) == want


def test_traders_phone_number_is_not_an_amount():
    text = "Traders\n9845012345@ybl\n₹12,000"
    assert parse.amounts_in_text(text) == [Decimal("12000.00")]


def test_utr_is_exactly_12_digits():
    assert parse.parse_utr("UTR: 4182 0395 7716") == "418203957716"
    assert parse.parse_utr("418203957716") == "418203957716"
    assert parse.parse_utr("4182039577161") is None
    assert parse.parse_utr("41820395771") is None


def test_failed_beats_success(rules):
    assert parse.status_of("Payment pending. It will be successful soon", rules) == "failed"
    assert parse.status_of("Payment Successful", rules) == "success"
    assert parse.status_of("Anna tomorrow I will send balance", rules) == "unknown"


def test_in_text_ignores_case_and_spaces():
    assert parse.in_text("ramesh kumar", "From: RAMESH   KUMAR (HDFC)")
    assert parse.in_text("418203957716", "UTR 4182 0395 7716")
    assert not parse.in_text("Suresh", "From: Ramesh")


def test_parse_datetime_formats():
    assert parse.parse_datetime("03 Dec 2026, 10:42 AM") == datetime(2026, 12, 3, 10, 42)
    assert parse.parse_datetime("10:15 AM on 04 Dec 2026") == datetime(2026, 12, 4, 10, 15)
    assert parse.parse_datetime("04/12/2026 06:05 PM") == datetime(2026, 12, 4, 18, 5)
    assert parse.parse_datetime("Paid on 3 December 2026") == datetime(2026, 12, 3)
    assert parse.parse_datetime("not a date") is None


def test_is_business(rules):
    assert parse.is_business(None, "9845012345@ybl", rules)
    assert parse.is_business("SRI LAKSHMI TRADERS", None, rules)
    assert not parse.is_business("Manjunath Hardware", "manjuhardware@okicici", rules)


def test_indian_rupee_format():
    assert parse.format_inr(Decimal("12700")) == "₹12,700.00"
    assert parse.format_inr(Decimal("1234567.5")) == "₹12,34,567.50"


# ── pipeline ─────────────────────────────────────────────────────────────────
def test_case_01_bookable(shots, reader, rules):
    r = read("01_gpay_ramesh", shots, reader, rules)
    assert r.status == BOOKABLE, r.questions
    assert r.amount == Decimal("4500.00")
    assert r.utr == "418203957716"
    assert r.app == "Google Pay"
    assert r.paid_by == "Ramesh Kumar" and r.payer_upi == "ramesh.k@okhdfcbank"
    assert reader.calls == 3


def test_case_05_pending_rejected(shots, reader, rules):
    r = read("05_phonepe_pending", shots, reader, rules)
    assert r.status == REJECTED
    assert r.amount == Decimal("8000.00")  # still filled for display


def test_case_06_wrong_payee(shots, reader, rules):
    r = read("06_gpay_other_shop", shots, reader, rules)
    assert r.status == QUESTION
    assert any("Manjunath Hardware" in q for q in r.questions)


def test_case_08_too_old(shots, reader, rules):
    r = read("08_paytm_old", shots, reader, rules)
    assert r.status == QUESTION
    assert any("already recorded" in q for q in r.questions)


def test_case_09_chat_rejected(shots, reader, rules):
    r = read("09_chat_not_payment", shots, reader, rules)
    assert r.status == REJECTED
    assert r.amount is None


def test_hallucinated_amount_is_dropped(shots, rules):
    class Hallucinating(OfflineReader):
        def fields(self, text, item_id):
            out = super().fields(text, item_id)
            out["amount"] = "₹45,000"  # the screenshot says ₹4,500
            return out

    p = shots["01_gpay_ramesh"]
    r = read_screenshot(Hallucinating(rules), p.read_bytes(), str(p), rules, now=NOW)
    assert r.amount is None
    assert r.status == QUESTION
    assert any("amount" in q for q in r.questions)


def test_blurry_screenshot_is_a_question(rules):
    class Blurry(OfflineReader):
        def ocr(self, image, item_id):
            return "Pay"

    r = read_screenshot(Blurry(rules), b"", "x", rules, now=NOW)
    assert r.status == QUESTION and "blurry" in r.questions[0]


# ── ledger ───────────────────────────────────────────────────────────────────
def test_book_duplicate_balance(ledger, shots, reader, rules):
    assert ledger.balance("Ramesh Kumar") == 12_700_00
    first = ledger.record(read("01_gpay_ramesh", shots, reader, rules))
    assert first.status == "booked"
    assert ledger.balance("Ramesh Kumar") == 8_200_00
    assert "₹8,200.00" in first.message
    again = ledger.record(read("04_gpay_ramesh_again", shots, reader, rules))
    assert again.status == "duplicate"
    assert ledger.balance("Ramesh Kumar") == 8_200_00


def test_rejected_does_not_block_later_good_screenshot(ledger, shots, reader, rules):
    out = ledger.record(read("05_phonepe_pending", shots, reader, rules))
    assert out.status == "rejected"
    row = ledger.db.execute("SELECT utr FROM payments WHERE id = ?", (out.payment_id,)).fetchone()
    assert row["utr"] is None


def test_unknown_payer_then_resolve(ledger, shots, reader, rules):
    out = ledger.record(read("07_gpay_new_customer", shots, reader, rules))
    assert out.status == "question"
    assert "Who is Farhan Sheikh?" in out.message
    ledger.add_due("Farhan Sheikh", Decimal("5000"), "INV-2001")
    res = ledger.resolve(out.payment_id, "Farhan Sheikh")
    assert res["status"] == "booked"
    assert ledger.balance("Farhan Sheikh") == 3_200_00
    upis = ledger.db.execute("SELECT upi_ids FROM parties WHERE name = 'Farhan Sheikh'").fetchone()[0]
    assert "farhan.s@oksbi" in upis


def test_name_match_without_upi_on_file(ledger, shots, reader, rules):
    out = ledger.record(read("02_phonepe_anitha", shots, reader, rules))
    assert out.status == "booked"
    assert ledger.balance("Anitha Rao") == 0


def test_statement_running_balance(ledger, shots, reader, rules):
    ledger.record(read("01_gpay_ramesh", shots, reader, rules))
    st = ledger.statement("Ramesh Kumar")
    assert [ln["balance"] for ln in st["lines"]] == ["₹9,500.00", "₹12,700.00", "₹8,200.00"]
    assert st["balance"] == "₹8,200.00"


def test_first_name_lookup_then_ambiguous(ledger):
    assert ledger.statement("ramesh")["party"] == "Ramesh Kumar"
    ledger.add_party("Ramesh Shetty")
    st = ledger.statement("ramesh")
    assert st["ambiguous"]
    assert st["message"] == "'ramesh' matches several customers: Ramesh Kumar, Ramesh Shetty. Which one?"


def test_full_demo_outstanding(ledger, shots, reader, rules):
    for name in sorted(shots):
        ledger.record(read(name, shots, reader, rules))
    got = {r["party"]: r["balance"] for r in ledger.outstanding()}
    assert got == {"Ramesh Kumar": "₹8,200.00", "Suresh Gowda": "₹8,000.00",
                   "Kiran Hegde": "₹4,800.00", "Anitha Rao": "₹0.00"}
    waiting = sorted(p["payment_id"] for p in ledger.payments(days=None, status="question"))
    assert waiting == [5, 6, 7]


# ── agent ────────────────────────────────────────────────────────────────────
def test_add_due_rejects_bad_amounts(ledger):
    with pytest.raises(ValueError):
        run_tool(ledger, "add_due", {"party": "Ramesh Kumar", "amount": -500})
    with pytest.raises(ValueError):
        run_tool(ledger, "add_due", {"party": "Ramesh Kumar", "amount": 2_00_00_000})


def test_day_total(ledger, shots, reader, rules):
    ledger.record(read("01_gpay_ramesh", shots, reader, rules))  # paid 03 Dec
    out = run_tool(ledger, "day_total", {"date": "2026-12-03"})
    assert out["count"] == 1 and out["total"] == "₹4,500.00"
    assert run_tool(ledger, "day_total", {"date": "2026-12-01"})["count"] == 0


class StubMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def test_agent_tool_loop_with_stub_client(ledger, shots, reader, rules):
    ledger.record(read("01_gpay_ramesh", shots, reader, rules))
    tool_turn = SimpleNamespace(stop_reason="tool_use", content=[
        SimpleNamespace(type="text", text="Checking."),
        SimpleNamespace(type="tool_use", id="tu_1", name="statement", input={"party": "Ramesh"}),
    ])
    final = SimpleNamespace(stop_reason="end_turn", content=[
        SimpleNamespace(type="text", text="Ramesh Kumar ka ₹8,200.00 baaki hai."),
    ])
    stub = SimpleNamespace(messages=StubMessages([tool_turn, final]))
    agent = Agent(ledger, rules, client=stub)

    answer = agent.ask("Ramesh ka kitna baaki hai?", user="919000000000")
    assert answer == "Ramesh Kumar ka ₹8,200.00 baaki hai."

    second = stub.messages.calls[1]["messages"]
    result = second[-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu_1"
    assert "₹8,200.00" in result["content"] and "Ramesh Kumar" in result["content"]
    assert "_paise" not in result["content"]

    hist = agent.history["919000000000"]
    assert [m["role"] for m in hist] == ["user", "assistant"]
    assert all(isinstance(m["content"], str) for m in hist)


def test_agent_history_is_trimmed_to_text_pairs(ledger, rules):
    replies = [SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=f"a{i}")])
               for i in range(5)]
    agent = Agent(ledger, rules, client=SimpleNamespace(messages=StubMessages(replies)))
    for i in range(5):
        agent.ask(f"q{i}", user="u")
    hist = agent.history["u"]
    assert len(hist) == 6 and hist[0] == {"role": "user", "content": "q2"}


def test_agent_tool_error_is_reported(ledger, rules):
    tool_turn = SimpleNamespace(stop_reason="tool_use", content=[
        SimpleNamespace(type="tool_use", id="tu_9", name="add_due", input={"party": "Kiran", "amount": -1}),
    ])
    final = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Amount galat hai.")])
    stub = SimpleNamespace(messages=StubMessages([tool_turn, final]))
    Agent(ledger, rules, client=stub).ask("Kiran ko -1 add karo")
    result = stub.messages.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True


# ── webhook ──────────────────────────────────────────────────────────────────
@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "secret-token")
    monkeypatch.setenv("HISAAB_DB", str(tmp_path / "wa.db"))
    from hisaab import whatsapp

    whatsapp._state.clear()
    return TestClient(whatsapp.app)


def test_webhook_verify_ok(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "secret-token",
                                       "hub.challenge": "12345"})
    assert r.status_code == 200 and r.text == "12345"


def test_webhook_verify_bad_token(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "nope",
                                       "hub.challenge": "12345"})
    assert r.status_code == 403


def test_webhook_text_from_customer_always_200(client, monkeypatch):
    from hisaab import whatsapp

    sent = []
    monkeypatch.setattr(whatsapp, "send", lambda to, text: sent.append((to, text)))
    payload = {"entry": [{"changes": [{"value": {"messages": [
        {"id": "wamid.1", "from": "919111111111", "type": "text", "text": {"body": "hi"}}]}}]}]}
    assert client.post("/webhook", json=payload).status_code == 200
    assert sent == [("919111111111", whatsapp.SEND_SCREENSHOT)]
    assert client.post("/webhook", content=b"not json").status_code == 200


# ── SIE reader (fake client, no network) ─────────────────────────────────────
def test_sie_empty_result_is_not_a_failure(rules):
    from sie_sdk.client.errors import SIEError

    from hisaab.sie import ReadError, SIEReader

    class FakeClient:
        def __init__(self, exc):
            self.exc = exc

        def extract(self, model, items, **kwargs):
            raise self.exc

    empty = SIEReader(rules, client=FakeClient(SIEError(
        "HTTP 500: Inference completed without a valid conserved billing settlement")))
    assert empty.fields("some text", "x") == {}

    broken = SIEReader(rules, client=FakeClient(SIEError("HTTP 503: no capacity")))
    with pytest.raises(ReadError):
        broken.fields("some text", "x")


def test_sie_reader_parses_replies(rules):
    from hisaab.sie import SIEReader

    class FakeClient:
        def extract(self, model, items, **kwargs):
            if model == rules["models"]["ocr"]:
                return {"entities": [{"label": "markdown", "text": "## Google Pay\n**₹4,500**\n| Completed |"}]}
            if model == rules["models"]["decide"]:
                return {"data": {"screenshot_type": {"probabilities": {
                    "payment_success": 0.91, "payment_failed": 0.05, "not_payment": 0.04}}}}
            return {"data": {"amount": "₹4,500", "bogus": "x"}}

    sie = SIEReader(rules, client=FakeClient())
    from hisaab.sample_data import draw
    import io

    buf = io.BytesIO()
    draw("Google Pay", ["Google Pay", "₹4,500"]).save(buf, format="PNG")
    assert sie.ocr(buf.getvalue(), "x") == "Google Pay\n₹4,500\nCompleted"
    assert sie.screenshot_type("t", "x")[0] == "payment_success"
    assert sie.fields("t", "x") == {"amount": "₹4,500"}
    assert sie.calls == 3
    assert [t["model"] for t in sie.trace] == [rules["models"]["ocr"], rules["models"]["decide"],
                                               rules["models"]["extract"]]
    assert sie.trace[1]["result"].startswith("payment_success 0.91")
    assert sie.trace[2]["result"] == "amount=₹4,500"


def test_sie_trace_records_empty_result(rules):
    from sie_sdk.client.errors import SIEError

    from hisaab.sie import SIEReader

    class Empty:
        def extract(self, model, items, **kwargs):
            raise SIEError("Inference completed without a valid conserved billing settlement")

    sie = SIEReader(rules, client=Empty())
    assert sie.fields("t", "x") == {}
    assert sie.trace[0]["result"] == "nothing found (empty result)"


# ── free keyword fallback (no Anthropic key) ────────────────────────────────
@pytest.fixture
def demo_ledger(ledger, shots, reader, rules):
    for name in sorted(shots):
        ledger.record(read(name, shots, reader, rules))
    return ledger


def test_simple_balance_and_first_name(demo_ledger):
    from hisaab.simple import SimpleAgent

    bot = SimpleAgent(demo_ledger)
    assert "Balance due: ₹8,200.00" in bot.ask("Ramesh ka kitna baaki hai?")
    out = bot.ask("sabka baaki?")
    assert "Ramesh Kumar: ₹8,200.00" in out and "Total: ₹21,000.00" in out


def test_simple_waiting_and_resolve(demo_ledger):
    from hisaab.simple import SimpleAgent

    bot = SimpleAgent(demo_ledger)
    waiting = bot.ask("which payments are waiting for me?")
    assert "#5" in waiting and "#6" in waiting and "#7" in waiting
    assert "recorded against Farhan Sheikh" in bot.ask("#6 is Farhan Sheikh")
    assert "#6" not in bot.ask("waiting")


def test_simple_add_due_utr_and_unknown(demo_ledger):
    from hisaab.simple import SimpleAgent

    bot = SimpleAgent(demo_ledger)
    assert "Balance due: ₹13,200.00" in bot.ask("add 5000 for Ramesh INV-1080")
    assert "418203957716" in bot.ask("UTR 418203957716")
    assert "No customer called" in bot.ask("Zubair ka baaki")
    assert "I can help with" in bot.ask("help")


def test_make_agent_picks_fallback_without_key(ledger, rules, monkeypatch):
    from hisaab.simple import SimpleAgent, make_agent

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert isinstance(make_agent(ledger, rules), SimpleAgent)


# ── regressions from the first real SIE run (OCR text + fields replayed) ────
class Replay(OfflineReader):
    """Returns recorded SIE outputs so real-model quirks stay tested offline."""

    def __init__(self, rules, text, label, probs, fields):
        super().__init__(rules)
        self._text, self._label, self._probs, self._fields = text, label, probs, fields

    def ocr(self, image, item_id):
        return self._text

    def screenshot_type(self, text, item_id):
        return self._label, self._probs

    def fields(self, text, item_id):
        return dict(self._fields)


REAL_PAYTM_OLD = ("Paytm\nPayment Successful\n₹6,000\nTo: Sri Lakshmi Traders\nEmail: srilakshmitraders@okaxis\n"
                  "From: Anitha Rao\nUPI Ref No: 633087712045\nDate & Time: 26/09/2026 11:30 AM\n"
                  "Synthetic sample · HisaabBot demo")
REAL_GPAY = ("Google Pay\n₹4,500\nCompleted\nTo: SRI LAKSHMI TRADERS\nsrilakshmitraders@okaxis\n"
             "From: Ramesh Kumar (HDFC Bank)\nramesh.k@okhdfcbank\nDate & Time: 04 Dec 2026, 10:42 AM\n"
             "UPI transaction ID: 418203957716\nSynthetic sample · HisaabBot demo")
REAL_PENDING = ("PhonePe\nPayment Pending\nPaid to\nSri Lakshmi Traders\n9845012345@ybl\n₹8,000\n"
                "Debited from: Suresh Gowda\nUTR: 739120488813\nYour bank is processing this payment.\n"
                "11:10 AM on 05 Dec 2026\nSynthetic sample · HisaabBot demo")
SUCCESS = {"payment_success": 0.97, "not_payment": 0.02, "payment_failed": 0.01}


def test_real_paytm_missing_date_still_caught_as_too_old(rules):
    fields = {"amount": "₹6,000", "paid_to": "Sri Lakshmi Traders", "paid_by": "Anitha Rao",
              "payee_upi": "srilakshmitraders@okaxis", "payer_upi": "Anitha Rao", "utr": "633087712045"}
    r = read_screenshot(Replay(rules, REAL_PAYTM_OLD, "payment_success", SUCCESS, fields), b"", "x", rules, now=NOW)
    assert r.paid_at == datetime(2026, 9, 26, 11, 30)
    assert r.status == QUESTION and any("already recorded" in q for q in r.questions)


def test_real_gpay_partial_upi_is_expanded(rules):
    fields = {"amount": "₹4,500", "paid_to": "SRI LAKSHMI TRADERS", "paid_by": "Ramesh Kumar (HDFC Bank)",
              "payee_upi": "@okaxis", "payer_upi": "ramesh.k@okhdfcbank", "utr": "418203957716",
              "paid_at": "04 Dec 2026, 10:42 AM"}
    r = read_screenshot(Replay(rules, REAL_GPAY, "payment_success", SUCCESS, fields), b"", "x", rules, now=NOW)
    assert r.payee_upi == "srilakshmitraders@okaxis"
    assert r.status == BOOKABLE


def test_real_pending_rejected_as_pending_not_as_chat(rules):
    probs = {"not_payment": 0.55, "payment_success": 0.31, "payment_failed": 0.14}
    fields = {"amount": "₹8,000", "paid_by": "Suresh Gowda", "utr": "739120488813"}
    r = read_screenshot(Replay(rules, REAL_PENDING, "not_payment", probs, fields), b"", "x", rules, now=NOW)
    assert r.status == REJECTED
    assert "pending" in r.reason
    assert r.amount == Decimal("8000.00")


def test_upi_containing():
    assert parse.upi_containing("@okaxis", REAL_GPAY) == "srilakshmitraders@okaxis"
    assert parse.upi_containing("@ok", REAL_GPAY) is None  # matches two IDs: ambiguous
    assert parse.upi_containing("Anitha Rao", REAL_GPAY) is None
