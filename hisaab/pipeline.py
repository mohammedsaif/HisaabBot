"""Screenshot -> Receipt. A fixed workflow: OCR, classify, extract, then plain-Python checks.

A model may only point at a value. The value counts only if Python finds it in
the OCR text and can parse it.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from hisaab import parse
from hisaab.sie import ReadError

BOOKABLE = "BOOKABLE"
QUESTION = "QUESTION"
REJECTED = "REJECTED"

PNG_TEXT_KEY = "hisaab:ocr"  # synthetic screenshots carry their text for offline mode


class Reader(Protocol):
    calls: int

    def ocr(self, image: bytes, item_id: str) -> str: ...
    def screenshot_type(self, text: str, item_id: str) -> tuple[str, dict[str, float]]: ...
    def fields(self, text: str, item_id: str) -> dict[str, str]: ...


@dataclass
class Receipt:
    id: str
    status: str = QUESTION
    amount: Decimal | None = None
    utr: str | None = None
    paid_by: str | None = None
    paid_to: str | None = None
    payer_upi: str | None = None
    payee_upi: str | None = None
    paid_at: datetime | None = None
    app: str | None = None
    screenshot_type: str | None = None
    type_score: float | None = None
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    text: str = ""
    reason: str = ""  # why it was rejected
    kind: str = "screenshot"  # screenshot | voice | text
    lang: str = "en"  # language of the sender's own words (voice/text); screenshots default to en
    verified: bool = True  # False for voice/text claims: no receipt, owner must check the bank app
    need_details: bool = False  # claim is missing the amount or UTR: ask the sender

    def as_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["amount"] = str(self.amount) if self.amount is not None else None
        d["paid_at"] = self.paid_at.isoformat(timespec="minutes") if self.paid_at else None
        return d

    def summary(self) -> str:
        parts = [parse.format_inr(self.amount) if self.amount is not None else "Payment"]
        who = self.paid_by or self.payer_upi
        if who:
            parts.append(f"from {who}")
        if self.paid_at:
            parts.append(f"on {self.paid_at.strftime('%d %b %Y %I:%M %p')}")
        if self.utr:
            parts.append(f"(UTR {self.utr})")
        return " ".join(parts)


def read_screenshot(
    reader: Reader,
    image_bytes: bytes,
    item_id: str,
    rules: dict,
    now: datetime | None = None,
) -> Receipt:
    now = now or datetime.now()
    th = rules["thresholds"]
    business = rules["business"]["name"]
    r = Receipt(id=item_id)

    # 1. OCR ---------------------------------------------------------------
    try:
        r.text = reader.ocr(image_bytes, item_id) or ""
    except ReadError as exc:
        r.notes.append(f"OCR failed: {exc}")
        r.questions.append("I couldn't read this screenshot. It may be too blurry — please resend it.")
        return r
    if len(r.text.strip()) < th["min_ocr_chars"]:
        r.questions.append("This screenshot is too blurry or too small to read. Please resend it.")
        return r
    r.app = parse.app_of(r.text, rules)

    # 2. Decide -------------------------------------------------------------
    try:
        label, probs = reader.screenshot_type(r.text, item_id)
    except ReadError as exc:
        r.notes.append(f"Classifier failed: {exc}")
        r.questions.append("I couldn't tell whether this is a payment receipt. Please check it.")
        return r
    r.screenshot_type, r.type_score = label, round(probs.get(label, 0.0), 3)
    status = parse.status_of(r.text, rules)
    confident = r.type_score >= th["min_type_score"]

    # Status words on a receipt with an amount beat the classifier: a "Payment Pending"
    # receipt is rejected as pending even if the model leans towards not_payment.
    rejected = label == "payment_failed" or (status == "failed" and bool(parse.amounts_in_text(r.text)))
    if not rejected and label == "not_payment" and confident:
        r.status, r.reason = REJECTED, "this is not a payment screenshot."
        return r
    if rejected:
        r.reason = "the screenshot says the payment is pending or failed, not successful."
    elif not confident:
        r.questions.append("I'm not sure this is a payment receipt. Please check it.")
    elif status != "success":
        r.questions.append("The screenshot doesn't say the payment was successful.")

    # 3. Fields -------------------------------------------------------------
    try:
        raw = reader.fields(r.text, item_id)
    except ReadError as exc:
        r.notes.append(f"Field extraction failed: {exc}")
        raw = {}
    _apply_fields(r, raw)

    if rejected:
        r.status = REJECTED
        return r

    # 4. Checks -------------------------------------------------------------
    if r.amount is None:
        r.questions.append("I couldn't read the amount.")
    if r.utr is None:
        r.questions.append("I couldn't find the UTR / transaction ID.")
    if r.paid_to or r.payee_upi:
        if not parse.is_business(r.paid_to, r.payee_upi, rules):
            r.questions.append(
                f"This looks like a payment to {r.paid_to or r.payee_upi}, not {business}."
            )
    else:
        r.questions.append(f"I couldn't see who this was paid to. Was it paid to {business}?")
    if r.paid_at is None:
        r.paid_at = now
        r.notes.append("No date on the screenshot; using the time it was received.")
    elif parse.in_future(r.paid_at, now):
        r.questions.append(
            f"The date on this screenshot ({r.paid_at:%d %b %Y %I:%M %p}) is in the future."
        )
    elif parse.too_old(r.paid_at, now, th["max_payment_age_days"]):
        days = (now - r.paid_at).days
        r.questions.append(
            f"This payment is from {r.paid_at:%d %b %Y}, {days} days ago — was it already recorded?"
        )

    # 5. Verdict --------------------------------------------------------------
    r.status = QUESTION if r.questions else BOOKABLE
    return r


def read_text_message(
    reader: Reader,
    text: str,
    item_id: str,
    rules: dict,
    now: datetime | None = None,
    kind: str = "text",
) -> Receipt:
    """A customer's WhatsApp text, or a voice-note transcript, that may claim a payment.

    There is no receipt to check, so a good claim is never auto-booked: it becomes
    'ready to approve' and the owner confirms it in their bank app first.
    """
    from hisaab.lang import detect_lang

    now = now or datetime.now()
    r = Receipt(id=item_id, kind=kind, text=(text or "").strip(), verified=False)
    r.lang = detect_lang(r.text)
    if not r.text:
        r.status, r.reason = REJECTED, "the message was empty or the voice note had no speech."
        return r

    try:
        label, probs = reader.message_type(r.text, item_id)
    except ReadError as exc:
        r.notes.append(f"Classifier failed: {exc}")
        label, probs = "payment_claim", {"payment_claim": 0.0}
    r.screenshot_type, r.type_score = label, round(probs.get(label, 0.0), 3)
    claim_words = any(parse._has_word(w, r.text) if w.isascii() else w in r.text for w in rules["claim_words"])
    if label != "payment_claim" and r.type_score >= rules["thresholds"]["min_type_score"] and not claim_words:
        r.status, r.reason = REJECTED, "this message doesn't say a payment was made."
        return r

    try:
        raw = reader.fields(r.text, item_id)
    except ReadError as exc:
        r.notes.append(f"Field extraction failed: {exc}")
        raw = {}
    raw = {k: v for k, v in raw.items() if k not in ("paid_to", "payee_upi")}  # a claim names no payee
    _apply_fields(r, raw)
    # Live runs: GLiNER2 often gives no payer for Hinglish/Hindi texts. Fill gaps with the
    # plain-Python claim parser (values come straight from the message text).
    for key, value in parse.claim_fields(r.text).items():
        if getattr(r, key, None) is None:
            before = r.notes[:]
            _apply_fields(r, {key: value})
            if getattr(r, key, None) is not None and r.notes == before:
                r.notes.append(f"{key} taken from the message text ({value}).")
    r.app = parse.app_of(r.text, rules)

    if parse.status_of(r.text, rules) == "failed":
        r.questions.append("The sender says the payment is pending or failed.")
    if r.amount is None:
        r.questions.append("The message doesn't say how much was paid.")
        r.need_details = True
    if r.utr is None:
        r.questions.append("The message has no UTR / transaction ID.")
        r.need_details = True
    if r.paid_at is None:
        r.paid_at = now
        r.notes.append("No date in the message; using the time it was received.")
    elif parse.in_future(r.paid_at, now):
        r.questions.append(f"The date in the message ({r.paid_at:%d %b %Y}) is in the future.")
    elif parse.too_old(r.paid_at, now, rules["thresholds"]["max_payment_age_days"]):
        r.questions.append(f"The message mentions a payment from {r.paid_at:%d %b %Y} — was it already recorded?")
    r.notes.append(f"{kind.capitalize()} claim, no receipt: confirm it in your bank / UPI app before approving.")
    r.status = QUESTION if r.questions else BOOKABLE
    return r


def _apply_fields(r: Receipt, raw: dict[str, str]) -> None:
    """Keep a model value only if it is in the OCR text and parses."""
    text = r.text
    for key, value in raw.items():
        value = (value or "").strip()
        if not value:
            continue
        if key == "amount":
            amt = parse.parse_amount(value)
            if amt is None or not parse.amount_in_text(amt, text):
                r.notes.append(f"Ignored amount '{value}': not found in the screenshot.")
                continue
            r.amount = amt
            continue
        if not parse.in_text(value, text):
            r.notes.append(f"Ignored {key} '{value}': not found in the screenshot.")
            continue
        if key == "utr":
            r.utr = parse.parse_utr(value)
        elif key in ("payer_upi", "payee_upi"):
            upi = parse.parse_upi(value)
            if upi is None:
                upi = parse.upi_containing(value, text)  # model pointed at part of it ("@okaxis")
                if upi:
                    r.notes.append(f"{key} '{value}' expanded to the full UPI ID on the screenshot ({upi}).")
            setattr(r, key, upi)
        elif key == "paid_at":
            r.paid_at = parse.parse_datetime(value)
        elif key in ("paid_by", "paid_to"):
            setattr(r, key, parse.clean_name(value))
        if getattr(r, key, None) is None:
            r.notes.append(f"Couldn't parse {key} '{value}'.")

    if r.utr is None:
        found = parse.utrs_in_text(text)
        if len(found) == 1:
            r.utr = found[0]
            r.notes.append(f"UTR taken from the only 12-digit number on the screenshot ({r.utr}).")

    if r.paid_at is None:
        # The extractor sometimes skips the date (seen with Paytm's dd/mm/yyyy layout).
        # Never let a missing date bypass the too-old check: look for a date line ourselves.
        for line in text.splitlines():
            found = parse.parse_datetime(line)
            if found:
                r.paid_at = found
                r.notes.append(f"Date read from the screenshot text ('{line.strip()}').")
                break


# ── offline reader: demo and tests run with no API keys ─────────────────────
class OfflineReader:
    """Stands in for SIE. OCR = the text embedded in the PNG (or its .txt sidecar);
    type = status words + amount + UTR; fields = parse.regex_fields."""

    def __init__(self, rules: dict):
        self.rules = rules
        self.calls = 0

    def ocr(self, image: bytes, item_id: str) -> str:
        self.calls += 1
        try:
            embedded = Image.open(io.BytesIO(image)).text.get(PNG_TEXT_KEY)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            embedded = None
        if embedded:
            return embedded
        sidecar = Path(item_id).with_suffix(".txt")
        if sidecar.exists():
            return sidecar.read_text(encoding="utf-8")
        raise ReadError("offline mode can only read the synthetic sample screenshots")

    def screenshot_type(self, text: str, item_id: str) -> tuple[str, dict[str, float]]:
        self.calls += 1
        status = parse.status_of(text, self.rules)
        has_amount = bool(parse.amounts_in_text(text))
        has_utr = bool(parse.utrs_in_text(text))
        if not has_amount:
            label, p = "not_payment", 0.9
        elif status == "failed":
            label, p = "payment_failed", 0.9
        elif status == "success" and has_utr:
            label, p = "payment_success", 0.9
        else:
            label, p = "payment_success", 0.5
        rest = (1 - p) / 2
        probs = {k: (p if k == label else rest) for k in self.rules["screenshot_types"]}
        return label, probs

    def fields(self, text: str, item_id: str) -> dict[str, str]:
        self.calls += 1
        found = parse.regex_fields(text)
        for k, v in parse.claim_fields(text).items():
            found.setdefault(k, v)
        return found

    def transcribe(self, audio: bytes, fmt: str, item_id: str) -> str:
        """Offline: the transcript is the .txt sidecar next to the audio file."""
        self.calls += 1
        from hisaab.config import DATA

        for sidecar in (Path(item_id).with_suffix(".txt"), DATA / "voice" / f"{Path(item_id).stem}.txt"):
            if sidecar.exists():
                return sidecar.read_text(encoding="utf-8").strip()
        raise ReadError("offline mode can only 'hear' the sample voice notes (needs the .txt transcript)")

    def message_type(self, text: str, item_id: str) -> tuple[str, dict[str, float]]:
        self.calls += 1
        claim = any(parse._has_word(w, text) if w.isascii() else w in text for w in self.rules["claim_words"])
        label = "payment_claim" if claim else "other"
        return label, {"payment_claim": 0.9 if claim else 0.1, "other": 0.1 if claim else 0.9}

    def guard(self, text: str) -> tuple[bool, str]:
        """Offline stand-in for the SIE guard: blocks obvious threats only."""
        self.calls += 1
        bad = re.search(r"\b(kill|hurt|threat|beat|maar|maarenge|dhamki)\b", text or "", re.I)
        return (not bad), ("Safety: Unsafe\nCategories: Violent" if bad else "Safety: Safe\nCategories: None")


def receipt_json(r: Receipt) -> str:
    return json.dumps(r.as_json(), ensure_ascii=False, indent=2)
