"""Pure-Python parsing and checks. No model calls, no I/O.

Models only *point* at values. Everything here decides whether a value is real:
it must appear in the OCR text and parse cleanly.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any

# ── amounts ────────────────────────────────────────────────────────────────
# The (?<![a-z]) lookbehinds matter: without them "Trade*rs*\n9845012345"
# parses as Rs 98,45,01,23,45 (₹9.8 crore).
AMOUNT_RE = re.compile(
    r"(?:₹|(?<![a-z])rs\.?|(?<![a-z])inr)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_BARE_NUMBER_RE = re.compile(r"(?<![\d.])([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![\d])")
UTR_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
UPI_RE = re.compile(r"[a-z0-9][a-z0-9._\-]*@[a-z][a-z0-9]+", re.IGNORECASE)

PAISE = Decimal("0.01")


def _to_decimal(digits: str) -> Decimal | None:
    try:
        value = Decimal(digits.replace(",", "")).quantize(PAISE)
    except (InvalidOperation, ValueError):
        return None
    return value if value > 0 else None


def parse_amount(value: Any) -> Decimal | None:
    """'₹4,500' / 'Rs. 2450.5' / 'INR 12,000.00' / '4500' -> Decimal, else None."""
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return _to_decimal(str(value))
    s = str(value).strip()
    m = AMOUNT_RE.search(s)
    if m:
        return _to_decimal(m.group(1))
    # bare, or with a spoken unit after it: "4,800 rupees" (Whisper), "15000 रु" (GLiNER2 on Hindi)
    m = re.fullmatch(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:rupees?|rupaye|rupaiye|rs\.?|inr|/-|रु\S*|रुपय\S*)?", s, re.I)
    if m:
        return _to_decimal(m.group(1))
    return None


def amounts_in_text(text: str) -> list[Decimal]:
    """Every ₹/Rs/INR amount in the text, in order."""
    out = []
    for m in AMOUNT_RE.finditer(text or ""):
        d = _to_decimal(m.group(1))
        if d is not None:
            out.append(d)
    return out


def amount_in_text(amount: Decimal, text: str) -> bool:
    """True if this exact amount is written somewhere in the text."""
    if amount in amounts_in_text(text):
        return True
    for m in _BARE_NUMBER_RE.finditer(text or ""):
        if _to_decimal(m.group(1)) == amount:
            return True
    return False


def format_inr(amount: Decimal | int | float) -> str:
    """Decimal('120000') -> '₹1,20,000.00' (Indian digit grouping)."""
    d = Decimal(str(amount)).quantize(PAISE)
    sign = "-" if d < 0 else ""
    whole, frac = f"{abs(d):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{sign}₹{whole}.{frac}"


# ── identifiers ────────────────────────────────────────────────────────────
def parse_utr(value: Any) -> str | None:
    """Exactly 12 digits (spaces and dashes ignored). 13 digits is not a UTR."""
    if value is None:
        return None
    s = re.sub(r"[\s\-]", "", str(value))
    m = UTR_RE.search(s)
    return m.group(0) if m else None


def utrs_in_text(text: str) -> list[str]:
    seen: list[str] = []
    for m in UTR_RE.finditer(text or ""):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    return seen


def parse_upi(value: Any) -> str | None:
    if value is None:
        return None
    m = UPI_RE.search(str(value))
    return m.group(0).lower() if m else None


def upi_containing(fragment: Any, text: str) -> str | None:
    """'@okaxis' -> 'srilakshmitraders@okaxis' if exactly one UPI ID in the text contains it."""
    frag = re.sub(r"\s+", "", str(fragment or "")).lower()
    if len(frag) < 3 or "@" not in frag:
        return None
    hits = {m.group(0).lower() for m in UPI_RE.finditer(text or "") if frag in m.group(0).lower()}
    return hits.pop() if len(hits) == 1 else None


def clean_name(value: Any) -> str | None:
    """'Ramesh Kumar (HDFC Bank)' -> 'Ramesh Kumar'."""
    if value is None:
        return None
    s = re.sub(r"\(.*?\)", " ", str(value))
    s = re.sub(r"\s+", " ", s).strip(" :-,")
    return s or None


# ── dates ──────────────────────────────────────────────────────────────────
_DATE_PATTERNS = [
    re.compile(r"\d{1,2}:\d{2}\s?[ap]m\s+on\s+\d{1,2}\s+[a-z]{3,9},?\s+\d{4}", re.I),
    re.compile(r"\d{1,2}\s+[a-z]{3,9},?\s+\d{4}(?:,?\s*(?:at\s+)?\d{1,2}:\d{2}\s?[ap]m)?", re.I),
    re.compile(r"\d{1,2}/\d{1,2}/\d{4}(?:,?\s*\d{1,2}:\d{2}\s?[ap]m)?", re.I),
    re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?"),
]
_DATE_FORMATS = [
    "%d %b %Y %I:%M %p",
    "%d %B %Y %I:%M %p",
    "%I:%M %p on %d %b %Y",
    "%I:%M %p on %d %B %Y",
    "%d/%m/%Y %I:%M %p",
    "%d %b %Y",
    "%d %B %Y",
    "%d/%m/%Y",
]


def _try_formats(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    norm = re.sub(r",", " ", s)
    norm = re.sub(r"\bat\b", " ", norm, flags=re.I)
    norm = re.sub(r"(\d)\s?([ap])m\b", lambda m: f"{m.group(1)} {m.group(2).upper()}M", norm, flags=re.I)
    norm = re.sub(r"\s+", " ", norm).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(norm, fmt)
        except ValueError:
            continue
    return None


def parse_datetime(value: Any) -> datetime | None:
    """Parse the usual UPI-app date lines ('03 Dec 2026, 10:42 AM', '10:15 AM on 04 Dec 2026', ...)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    hit = _try_formats(s)
    if hit:
        return hit
    for pat in _DATE_PATTERNS:
        m = pat.search(s)
        if m:
            hit = _try_formats(m.group(0))
            if hit:
                return hit
    return None


def too_old(paid_at: datetime, now: datetime, days: int) -> bool:
    return (now - paid_at) > timedelta(days=days)


def in_future(paid_at: datetime, now: datetime) -> bool:
    return paid_at > now + timedelta(hours=1)


# ── text checks ────────────────────────────────────────────────────────────
def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def in_text(value: Any, text: str) -> bool:
    """Substring match ignoring case and whitespace."""
    v = _squash(str(value)) if value is not None else ""
    return bool(v) and v in _squash(text)


def _has_word(word: str, text: str) -> bool:
    return re.search(r"(?<![a-z])" + re.escape(word.lower()) + r"(?![a-z])", text.lower()) is not None


def status_of(text: str, rules: dict) -> str:
    """'success' | 'failed' | 'unknown'. Failed wins: 'pending… will be successful' is failed."""
    words = rules["status_words"]
    if any(_has_word(w, text) for w in words["failed"]):
        return "failed"
    if any(_has_word(w, text) for w in words["success"]):
        return "success"
    return "unknown"


def app_of(text: str, rules: dict) -> str | None:
    low = (text or "").lower()
    for app, keys in rules["apps"].items():
        if any(_has_word(k, low) for k in keys):
            return app
    return None


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()


def name_ratio(a: str | None, b: str | None) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, _norm_name(a), _norm_name(b)).ratio()


def is_business(name: str | None, upi: str | None, rules: dict) -> bool:
    biz = rules["business"]
    if upi and upi.lower() in {u.lower() for u in biz["upi_ids"]}:
        return True
    if name and any(name_ratio(name, n) >= 0.85 for n in biz["names"]):
        return True
    return False


# ── claims in plain words ("Suresh G ka 8000 bhej diya, UTR …") ─────────────
_CLAIM_AMOUNT_RE = re.compile(r"(?<![\d,.])(\d{1,3}(?:,\d{2,3})+|\d{3,7})(?:\.\d{1,2})?(?![\d,])")
_NOT_NAMES = {"bhaiya", "bhai", "sir", "anna", "ji", "hello", "hi", "namaste", "payment", "ok", "please",
              "maine", "humne", "the", "my", "i", "utr", "gpay", "phonepe", "paytm", "upi", "google"}
_CLAIM_NAME_RES = [
    re.compile(r"\b(?:this is|i am|i'm|it's|main)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]*\.?)?)"),
    re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]*\.?)?)\s+(?:here|ka|ki|ke|ji)\b"),
    re.compile(r"[-–—]\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s*[.!]?\s*$"),
    re.compile(r"[-–—]\s*([ऀ-ॿ]+(?:\s+[ऀ-ॿ]+)?)\s*[।.!]?\s*$"),
]


def claim_fields(text: str) -> dict[str, str]:
    """Offline extraction for a typed or spoken claim. Used only by the offline reader."""
    out: dict[str, str] = {}
    m = AMOUNT_RE.search(text or "")
    if m:
        out["amount"] = m.group(0).strip()
    else:
        nums = [n for n in _CLAIM_AMOUNT_RE.finditer(text or "")]
        if nums:
            out["amount"] = nums[0].group(0)
    utrs = utrs_in_text(text)
    if utrs:
        out["utr"] = utrs[0]
    for pat in _CLAIM_NAME_RES:
        for nm in pat.finditer(text or ""):
            name = nm.group(1).strip(" .")
            if name and name.split()[0].lower() not in _NOT_NAMES:
                out["paid_by"] = name
                break
        if "paid_by" in out:
            break
    return out


# ── offline fallback extraction ────────────────────────────────────────────
_LABELS = {
    "paid_to": ["paid to", "to"],
    "paid_by": ["debited from", "paid by", "from"],
    "utr": ["upi transaction id", "upi ref no", "upi ref", "utr no", "utr", "transaction id", "ref no"],
}


def _label_match(line: str) -> tuple[str, str | None] | None:
    """('paid_to', 'SRI LAKSHMI TRADERS') for 'To: SRI LAKSHMI TRADERS'; ('paid_to', None) for 'Paid to'."""
    for field, labels in _LABELS.items():
        for label in labels:
            m = re.fullmatch(re.escape(label) + r"\s*(?::\s*(.+))?", line.strip(), flags=re.I)
            if m:
                return field, (m.group(1) or "").strip() or None
    return None


def regex_fields(text: str) -> dict[str, str]:
    """Dumb labelled-line extraction. Used only by the offline reader, never in production."""
    out: dict[str, str] = {}
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    role: str | None = None  # last party label seen: 'paid_to' or 'paid_by'
    pending: str | None = None  # label seen with its value on the next line
    for line in lines:
        if pending:
            out.setdefault(pending, line)
            pending = None
            if not parse_upi(line):
                continue
        hit = _label_match(line)
        if hit:
            field, value = hit
            if field in ("paid_to", "paid_by"):
                role = field
            if value is None:
                pending = field
            else:
                out.setdefault(field, value)
            upi_inline = parse_upi(value) if value else None
            if upi_inline and field in ("paid_to", "paid_by"):
                out.setdefault("payee_upi" if field == "paid_to" else "payer_upi", upi_inline)
            continue
        upi = parse_upi(line)
        if upi and role and line.lower() == upi:
            out.setdefault("payee_upi" if role == "paid_to" else "payer_upi", line)
            continue
        if "paid_at" not in out and parse_datetime(line):
            out["paid_at"] = line
    if "utr" in out and not parse_utr(out["utr"]):
        del out["utr"]
    m = AMOUNT_RE.search(text or "")
    if m:
        out["amount"] = m.group(0).strip()
    return out
