"""SQLite ledger. Money is stored as integer paise, never floats.

Every incoming payment gets a decision with reasons and a match confidence. When
approval is required (rules.yaml: approval.required), nothing changes a balance until
the owner says "ok #id".
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from hisaab import parse
from hisaab.pipeline import BOOKABLE, REJECTED, Receipt

PARTIES_SQL = """
CREATE TABLE IF NOT EXISTS parties (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    phone    TEXT,
    upi_ids  TEXT NOT NULL DEFAULT '',
    lang     TEXT
);"""
DUES_SQL = """
CREATE TABLE IF NOT EXISTS dues (
    id            INTEGER PRIMARY KEY,
    party_id      INTEGER NOT NULL REFERENCES parties(id),
    ref           TEXT,
    amount_paise  INTEGER NOT NULL CHECK (amount_paise > 0),
    due_date      TEXT,
    created_at    TEXT NOT NULL
);"""
PAYMENTS_SQL = """
CREATE TABLE IF NOT EXISTS payments (
    id                INTEGER PRIMARY KEY,
    utr               TEXT UNIQUE,
    party_id          INTEGER REFERENCES parties(id),
    amount_paise      INTEGER,
    paid_at           TEXT,
    received_at       TEXT NOT NULL,
    payer_name        TEXT,
    payer_upi         TEXT,
    app               TEXT,
    source_phone      TEXT,
    status            TEXT NOT NULL CHECK (status IN ('booked', 'pending', 'question', 'rejected')),
    questions         TEXT NOT NULL DEFAULT '[]',
    receipt_id        TEXT,
    kind              TEXT,
    lang              TEXT,
    match_confidence  REAL,
    match_method      TEXT,
    decision          TEXT
);"""
PAYMENT_COLS_V1 = ("id, utr, party_id, amount_paise, paid_at, received_at, payer_name, payer_upi, app, "
                   "source_phone, status, questions, receipt_id")
INDEX_SQL = "CREATE INDEX IF NOT EXISTS payments_party ON payments(party_id, status);"

NAME_MATCH_MIN = 0.80
HONORIFICS = {"ji", "bhai", "bhaiya", "sir", "anna", "sahab", "saab", "madam", "akka", "didi", "mr", "mrs", "shri"}


def to_paise(amount: Decimal | int | float | str) -> int:
    return int((Decimal(str(amount)).quantize(parse.PAISE) * 100).to_integral_value())


def rupees(paise: int | None) -> str:
    """12700_00 -> '₹12,700.00'."""
    return parse.format_inr(Decimal(paise or 0) / 100)


def _iso(d: datetime | None) -> str | None:
    return d.isoformat(timespec="seconds") if d else None


def _digits(s: str | None) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def _same_phone(a: str | None, b: str | None) -> bool:
    a, b = _digits(a), _digits(b)
    return bool(a) and bool(b) and a[-10:] == b[-10:]


class AmbiguousParty(LookupError):
    def __init__(self, query: str, names: list[str]):
        self.query, self.names = query, names
        super().__init__(f"'{query}' matches several customers: {', '.join(names)}. Which one?")


@dataclass
class Match:
    party_id: int | None
    party: str | None
    confidence: float  # 0..1
    method: str  # human-readable evidence, e.g. "UPI ID on file + sender's number"
    conflict: str = ""  # set when two pieces of evidence point at different customers


@dataclass
class Outcome:
    status: str  # booked | pending | duplicate | question | rejected
    message: str  # for the owner
    payment_id: int | None = None
    record: dict[str, Any] = field(default_factory=dict)  # structured JSON for this decision


class Ledger:
    def __init__(self, path: str | Path = ":memory:", require_approval: bool = False,
                 min_match_confidence: float = NAME_MATCH_MIN):
        self.path = str(path)
        self.require_approval = require_approval
        self.min_match_confidence = min_match_confidence
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(PARTIES_SQL + DUES_SQL + PAYMENTS_SQL)
        self._migrate()
        self.db.executescript(INDEX_SQL)

    @classmethod
    def from_rules(cls, path: str | Path, rules: dict) -> "Ledger":
        appr = rules.get("approval") or {}
        return cls(path, require_approval=bool(appr.get("required", False)),
                   min_match_confidence=float(appr.get("min_match_confidence", NAME_MATCH_MIN)))

    def _migrate(self) -> None:
        """Bring a database made by an earlier version up to date."""
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(parties)")}
        if "lang" not in cols:
            self.db.execute("ALTER TABLE parties ADD COLUMN lang TEXT")
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'").fetchone()[0]
        if "'pending'" not in sql:
            self.db.executescript(
                "PRAGMA foreign_keys = OFF; ALTER TABLE payments RENAME TO payments_v1;"
                + PAYMENTS_SQL
                + f"INSERT INTO payments ({PAYMENT_COLS_V1}) SELECT {PAYMENT_COLS_V1} FROM payments_v1;"
                "DROP TABLE payments_v1; PRAGMA foreign_keys = ON;")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ── parties ──────────────────────────────────────────────────────────
    def add_party(self, name: str, phone: str | None = None, upi_ids: list[str] | str | None = None,
                  lang: str | None = None) -> int:
        name = name.strip()
        if isinstance(upi_ids, str):
            upi_ids = [u for u in upi_ids.replace(";", ",").split(",")]
        upis = [u.strip().lower() for u in (upi_ids or []) if u and u.strip()]
        row = self.db.execute("SELECT id, phone, upi_ids FROM parties WHERE name = ?", (name,)).fetchone()
        if row:
            merged = [u for u in row["upi_ids"].split(",") if u]
            merged += [u for u in upis if u not in merged]
            self.db.execute(
                "UPDATE parties SET phone = COALESCE(?, phone), upi_ids = ?, lang = COALESCE(?, lang) WHERE id = ?",
                (phone or None, ",".join(merged), lang, row["id"]),
            )
            self.db.commit()
            return row["id"]
        cur = self.db.execute(
            "INSERT INTO parties (name, phone, upi_ids, lang) VALUES (?, ?, ?, ?)",
            (name, phone or None, ",".join(upis), lang),
        )
        self.db.commit()
        return cur.lastrowid

    def _party_name(self, party_id: int | None) -> str | None:
        if party_id is None:
            return None
        row = self.db.execute("SELECT name FROM parties WHERE id = ?", (party_id,)).fetchone()
        return row["name"] if row else None

    def party_by_phone(self, phone: str | None) -> sqlite3.Row | None:
        if not phone:
            return None
        for p in self.db.execute("SELECT * FROM parties"):
            if _same_phone(p["phone"], phone):
                return p
        return None

    def set_lang(self, phone: str | None, lang: str) -> None:
        """Remember the language a customer writes in, for replies to their screenshots."""
        p = self.party_by_phone(phone)
        if p is not None and lang:
            self.db.execute("UPDATE parties SET lang = ? WHERE id = ?", (lang, p["id"]))
            self.db.commit()

    def lang_for(self, phone: str | None) -> str | None:
        p = self.party_by_phone(phone)
        return p["lang"] if p is not None else None

    def party_id(self, name: str) -> int:
        """Owner lookup: exact -> fuzzy -> first-name/token match. Raises KeyError or AmbiguousParty."""
        q = (name or "").strip()
        if not q:
            raise KeyError("Which customer?")
        row = self.db.execute("SELECT id FROM parties WHERE name = ?", (q,)).fetchone()
        if row:
            return row["id"]
        parties = self.db.execute("SELECT id, name FROM parties").fetchall()

        scored = sorted(((parse.name_ratio(q, p["name"]), p) for p in parties), key=lambda t: -t[0])
        good = [(s, p) for s, p in scored if s >= NAME_MATCH_MIN]
        if good:
            if len(good) == 1 or good[0][0] - good[1][0] > 0.05:
                return good[0][1]["id"]
            raise AmbiguousParty(q, [p["name"] for _, p in good])

        qtok = set(parse._norm_name(q).split()) - HONORIFICS
        subset = [p for p in parties if qtok and qtok <= set(parse._norm_name(p["name"]).split())]
        if len(subset) == 1:
            return subset[0]["id"]
        if len(subset) > 1:
            raise AmbiguousParty(q, [p["name"] for p in subset])
        raise KeyError(f"No customer called '{q}'.")

    def _name_evidence(self, name: str, parties: list[sqlite3.Row]) -> tuple[sqlite3.Row, float, str] | None:
        """Best customer for a written name, with a confidence. None when nothing fits or it's ambiguous."""
        q = parse._norm_name(name)
        qtok = [t for t in q.split() if t not in HONORIFICS]
        if not qtok:
            return None
        cands: list[tuple[float, sqlite3.Row, str]] = []
        for p in parties:
            ptok = parse._norm_name(p["name"]).split()
            ratio = parse.name_ratio(" ".join(qtok), p["name"])
            best: tuple[float, str] | None = None
            if ratio >= NAME_MATCH_MIN:
                best = (round(ratio, 2), f"name '{name}' ≈ '{p['name']}' ({ratio:.0%} similar)")
            # "Suresh G" -> "Suresh Gowda": first name exact, every other token is an initial/prefix
            if len(qtok) >= 2 and qtok[0] == ptok[0] and len(ptok) >= len(qtok) and all(
                    ptok[i].startswith(t) for i, t in enumerate(qtok[1:], start=1)):
                if best is None or best[0] < 0.85:
                    best = (0.85, f"name '{name}' = first name + initial of '{p['name']}'")
            # "Hegde ji" -> the only customer with that surname / first name
            if best is None and set(qtok) <= set(ptok):
                best = (0.75, f"'{name}' matches part of '{p['name']}' only")
            if best:
                cands.append((best[0], p, best[1]))
        if not cands:
            return None
        cands.sort(key=lambda c: -c[0])
        if len(cands) > 1 and cands[1][0] >= cands[0][0] - 0.05:
            return None  # two customers fit about equally well: don't pick one
        conf, p, why = cands[0]
        return p, conf, why

    def match_party(self, receipt: Receipt, source_phone: str | None = None) -> Match:
        """Combine every piece of evidence (UPI ID, sender phone, written name) into one match."""
        parties = self.db.execute("SELECT * FROM parties").fetchall()
        evidence: list[tuple[sqlite3.Row, float, str]] = []
        if receipt.payer_upi:
            for p in parties:
                if receipt.payer_upi.lower() in p["upi_ids"].split(","):
                    evidence.append((p, 1.0, f"UPI ID {receipt.payer_upi} on file"))
        if source_phone:
            for p in parties:
                if _same_phone(p["phone"], source_phone):
                    evidence.append((p, 0.90, "sent from the customer's own WhatsApp number"))
        if receipt.paid_by:
            hit = self._name_evidence(receipt.paid_by, parties)
            if hit:
                evidence.append(hit)
        if not evidence:
            return Match(None, None, 0.0, "no UPI ID, phone number or name matches a customer")
        ids = {p["id"] for p, _, _ in evidence}
        if len(ids) > 1:
            names = sorted({p["name"] for p, _, _ in evidence})
            detail = "; ".join(why for _, _, why in evidence)
            return Match(None, None, 0.0, detail, conflict=f"The evidence points to different customers: "
                                                            f"{', '.join(names)} ({detail}).")
        p = evidence[0][0]
        miss = 1.0
        for _, conf, _ in evidence:
            miss *= (1 - conf)
        confidence = round(1 - miss, 2)
        return Match(p["id"], p["name"], confidence, " + ".join(why for _, _, why in evidence))

    # ── dues ─────────────────────────────────────────────────────────────
    def add_due(self, party: str, amount: Decimal | int | float | str, ref: str | None = None,
                due_date: str | date | None = None) -> dict[str, Any]:
        paise = to_paise(amount)
        if paise <= 0:
            raise ValueError("Amount must be more than zero.")
        try:
            pid = self.party_id(party)
        except KeyError:
            pid = self.add_party(party)
        if isinstance(due_date, date):
            due_date = due_date.isoformat()
        cur = self.db.execute(
            "INSERT INTO dues (party_id, ref, amount_paise, due_date, created_at) VALUES (?, ?, ?, ?, ?)",
            (pid, ref, paise, due_date, _iso(datetime.now())),
        )
        self.db.commit()
        return {"due_id": cur.lastrowid, "party": self._party_name(pid), "amount": rupees(paise),
                "ref": ref, "due_date": due_date, "balance": rupees(self.balance(pid))}

    # ── payments ─────────────────────────────────────────────────────────
    def record(self, receipt: Receipt, source_phone: str | None = None) -> Outcome:
        now = datetime.now()
        checks = list(receipt.notes)
        if receipt.status == REJECTED:
            # No UTR stored, so a later good screenshot of the same payment isn't blocked.
            pid = self._insert(receipt, None, "rejected", [receipt.reason], source_phone, now, utr=None,
                               decision=f"Rejected: {receipt.reason}")
            what = f" ({receipt.summary()})" if receipt.amount is not None else ""
            out = Outcome("rejected", f"⛔ Not recorded — {receipt.reason}{what}", pid)
            out.record = self._record_json(receipt, out, None, [receipt.reason], checks)
            return out

        if receipt.utr:
            dup = self.db.execute("SELECT id, status FROM payments WHERE utr = ?", (receipt.utr,)).fetchone()
            if dup:
                out = Outcome("duplicate",
                              f"🔁 Already have this payment (UTR {receipt.utr}, ref #{dup['id']}). Not counted twice.",
                              dup["id"])
                out.record = self._record_json(receipt, out, None, [], checks + [f"UTR already on #{dup['id']}"])
                return out

        match = self.match_party(receipt, source_phone)
        questions = list(receipt.questions)
        if match.conflict:
            questions.append(match.conflict)
        elif match.party_id is None and not receipt.need_details:
            who = receipt.paid_by or receipt.payer_upi or (f"+{_digits(source_phone)}" if source_phone else "the sender")
            questions.append(f"Who is {who}? I don't have them as a customer.")
        elif match.party_id is not None and match.confidence < self.min_match_confidence:
            questions.append(f"Is this {match.party}? I'm only {match.confidence:.0%} sure ({match.method}).")

        # Rule: a payment bigger than what the customer still owes is held (advance or mistake?).
        if match.party_id is not None and receipt.amount is not None:
            due = self.balance(match.party_id) - self._pending_paise(match.party_id)
            if to_paise(receipt.amount) > due:
                questions.append(
                    f"{match.party} owes only {rupees(max(due, 0))} (after payments already waiting for you), "
                    f"but this is {parse.format_inr(receipt.amount)}. Advance, or a mistake?")
            else:
                checks.append(f"Amount {parse.format_inr(receipt.amount)} ≤ balance due {rupees(due)}")
        if match.party_id is not None:
            checks.append(f"Matched {match.party} ({match.confidence:.0%}): {match.method}")

        if questions:
            decision = "Held for the owner: " + " ".join(questions)
            pid = self._insert(receipt, match.party_id, "question", questions, source_phone, now,
                               utr=receipt.utr, match=match, decision=decision)
            out = Outcome("question", f"❓ Not recorded yet — {receipt.summary()}. {' '.join(questions)} (ref #{pid})",
                          pid)
            out.record = self._record_json(receipt, out, match, questions, checks)
            return out

        if self.require_approval:
            decision = "Ready to approve: every check passed." + (
                "" if receipt.verified else " No receipt — confirm in the bank / UPI app first.")
            pid = self._insert(receipt, match.party_id, "pending", [], source_phone, now, utr=receipt.utr,
                               match=match, decision=decision)
            after = self.balance(match.party_id) - to_paise(receipt.amount)
            unverified = "" if receipt.verified else " ⚠️ No receipt: check your bank app first."
            out = Outcome("pending",
                          f"🕒 Ready to approve #{pid}: {receipt.summary()} from {match.party} "
                          f"({match.confidence:.0%} match). Balance would become {rupees(after)}.{unverified} "
                          f"Reply 'ok #{pid}' to record it.", pid)
            out.record = self._record_json(receipt, out, match, [], checks)
            return out

        pid = self._insert(receipt, match.party_id, "booked", [], source_phone, now, utr=receipt.utr,
                           match=match, decision="Recorded: every check passed.")
        out = Outcome("booked",
                      f"✅ Recorded {receipt.summary()} against {match.party}. "
                      f"Balance due: {rupees(self.balance(match.party_id))}.", pid)
        out.record = self._record_json(receipt, out, match, [], checks)
        return out

    def _pending_paise(self, party_id: int) -> int:
        return self.db.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) FROM payments WHERE party_id = ? AND status = 'pending'",
            (party_id,)).fetchone()[0]

    def _insert(self, r: Receipt, party: int | None, status: str, questions: list[str],
                source_phone: str | None, now: datetime, utr: str | None, match: Match | None = None,
                decision: str = "") -> int:
        cur = self.db.execute(
            """INSERT INTO payments (utr, party_id, amount_paise, paid_at, received_at, payer_name, payer_upi,
                   app, source_phone, status, questions, receipt_id, kind, lang, match_confidence,
                   match_method, decision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (utr, party, to_paise(r.amount) if r.amount is not None else None, _iso(r.paid_at), _iso(now),
             r.paid_by, r.payer_upi, r.app, source_phone, status,
             json.dumps(questions, ensure_ascii=False), r.id, r.kind, r.lang,
             match.confidence if match else None, match.method if match else None, decision),
        )
        self.db.commit()
        return cur.lastrowid

    def _record_json(self, r: Receipt, out: Outcome, match: Match | None, questions: list[str],
                     checks: list[str]) -> dict[str, Any]:
        balance = rupees(self.balance(match.party_id)) if match and match.party_id else None
        return {
            "payment_id": out.payment_id,
            "decision": out.status,
            "input": {"kind": r.kind, "language": r.lang, "verified_receipt": r.verified,
                      "classifier": {"label": r.screenshot_type, "score": r.type_score}},
            "payment": {"amount": str(r.amount) if r.amount is not None else None, "currency": "INR",
                        "utr": r.utr, "paid_by": r.paid_by, "payer_upi": r.payer_upi, "paid_to": r.paid_to,
                        "payee_upi": r.payee_upi,
                        "paid_at": r.paid_at.isoformat(timespec="minutes") if r.paid_at else None, "app": r.app},
            "match": ({"party": match.party, "confidence": match.confidence, "evidence": match.method}
                      if match else None),
            "balance_due": balance,
            "questions": questions,
            "checks": checks,
            "owner_message": out.message,
        }

    def _get_payment(self, payment_id: int) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM payments WHERE id = ?", (int(payment_id),)).fetchone()
        if not row:
            raise KeyError(f"No payment #{payment_id}.")
        return row

    def approve(self, payment_id: int) -> dict[str, Any]:
        """Owner says 'ok #id': a payment that passed every check is recorded."""
        row = self._get_payment(payment_id)
        if row["status"] == "booked":
            raise ValueError(f"Payment #{payment_id} is already recorded.")
        if row["status"] == "question":
            raise ValueError(f"Payment #{payment_id} has an open question: "
                             f"{' '.join(json.loads(row['questions']))} Reply '#{payment_id} is <customer name>' "
                             f"to record it anyway.")
        if row["status"] == "rejected":
            raise ValueError(f"Payment #{payment_id} was not a successful payment; ask for a new screenshot.")
        self.db.execute("UPDATE payments SET status = 'booked', decision = decision || ' Approved by the owner.' "
                        "WHERE id = ?", (row["id"],))
        self.db.commit()
        return self._approved_view(row["id"])

    def reject(self, payment_id: int) -> dict[str, Any]:
        """Owner says 'no #id'. The UTR is released so a correct screenshot can come in later."""
        row = self._get_payment(payment_id)
        if row["status"] == "booked":
            raise ValueError(f"Payment #{payment_id} is already recorded; add a correction bill instead.")
        self.db.execute("UPDATE payments SET status = 'rejected', utr = NULL, "
                        "decision = COALESCE(decision, '') || ' Rejected by the owner.' WHERE id = ?", (row["id"],))
        self.db.commit()
        v = self._approved_view(row["id"])
        v["utr"] = row["utr"]
        return v

    def _approved_view(self, payment_id: int) -> dict[str, Any]:
        row = self._get_payment(payment_id)
        bal = rupees(self.balance(row["party_id"])) if row["party_id"] else None
        return {"payment_id": row["id"], "party": self._party_name(row["party_id"]),
                "amount": rupees(row["amount_paise"]) if row["amount_paise"] is not None else None,
                "utr": row["utr"], "status": row["status"], "balance": bal,
                "customer_phone": row["source_phone"], "lang": row["lang"]}

    def resolve(self, payment_id: int, party: str) -> dict[str, Any]:
        """Owner answers a question: book the payment to this party and remember the payer's UPI."""
        row = self._get_payment(payment_id)
        if row["status"] == "booked":
            raise ValueError(f"Payment #{payment_id} is already recorded.")
        if row["status"] == "rejected":
            raise ValueError(f"Payment #{payment_id} was not a successful payment; ask for a new screenshot.")
        if not row["amount_paise"]:
            raise ValueError(f"Payment #{payment_id} has no readable amount; ask for a clearer screenshot.")
        try:
            pid = self.party_id(party)
        except KeyError:
            pid = self.add_party(party)
        if row["payer_upi"]:
            self.add_party(self._party_name(pid), upi_ids=[row["payer_upi"]])
        self.db.execute("UPDATE payments SET party_id = ?, status = 'booked', questions = '[]', "
                        "decision = COALESCE(decision, '') || ' Owner confirmed the customer.' WHERE id = ?",
                        (pid, row["id"]))
        self.db.commit()
        return {**self._approved_view(row["id"]), "party": self._party_name(pid)}

    # ── reports ──────────────────────────────────────────────────────────
    def balance(self, party: int | str) -> int:
        pid = party if isinstance(party, int) else self.party_id(party)
        billed = self.db.execute("SELECT COALESCE(SUM(amount_paise), 0) FROM dues WHERE party_id = ?",
                                 (pid,)).fetchone()[0]
        paid = self.db.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) FROM payments WHERE party_id = ? AND status = 'booked'",
            (pid,)).fetchone()[0]
        return billed - paid

    def outstanding(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """SELECT p.id, p.name,
                      COALESCE((SELECT SUM(amount_paise) FROM dues d WHERE d.party_id = p.id), 0) AS billed,
                      COALESCE((SELECT SUM(amount_paise) FROM payments x
                                 WHERE x.party_id = p.id AND x.status = 'booked'), 0) AS paid,
                      (SELECT MIN(due_date) FROM dues d WHERE d.party_id = p.id) AS oldest_due
               FROM parties p"""
        ).fetchall()
        out = [{
            "party": r["name"], "billed_paise": r["billed"], "paid_paise": r["paid"],
            "balance_paise": r["billed"] - r["paid"], "billed": rupees(r["billed"]), "paid": rupees(r["paid"]),
            "balance": rupees(r["billed"] - r["paid"]), "oldest_due": r["oldest_due"],
        } for r in rows]
        out.sort(key=lambda d: (-d["balance_paise"], d["oldest_due"] or "9999", d["party"]))
        return out

    def statement(self, party: str) -> dict[str, Any]:
        try:
            pid = self.party_id(party)
        except AmbiguousParty as exc:
            return {"ambiguous": True, "message": str(exc), "matches": exc.names}
        lines = []
        for d in self.db.execute("SELECT * FROM dues WHERE party_id = ?", (pid,)):
            lines.append({"date": d["due_date"] or d["created_at"][:10], "kind": "bill", "ref": d["ref"],
                          "paise": d["amount_paise"]})
        for p in self.db.execute("SELECT * FROM payments WHERE party_id = ? AND status = 'booked'", (pid,)):
            lines.append({"date": (p["paid_at"] or p["received_at"])[:10], "kind": "payment",
                          "ref": f"#{p['id']} UTR {p['utr']}" if p["utr"] else f"#{p['id']}",
                          "paise": -p["amount_paise"]})
        lines.sort(key=lambda x: (x["date"], x["kind"] != "bill"))
        running = 0
        for ln in lines:
            running += ln["paise"]
            ln["amount"] = rupees(abs(ln.pop("paise")))
            ln["balance"] = rupees(running)
        return {"party": self._party_name(pid), "lines": lines, "balance": rupees(running),
                "balance_paise": running}

    def _payment_view(self, r: sqlite3.Row) -> dict[str, Any]:
        return {"payment_id": r["id"], "status": r["status"], "party": self._party_name(r["party_id"]),
                "payer_name": r["payer_name"], "payer_upi": r["payer_upi"],
                "amount": rupees(r["amount_paise"]) if r["amount_paise"] is not None else None,
                "utr": r["utr"], "paid_at": r["paid_at"], "received_at": r["received_at"], "app": r["app"],
                "kind": r["kind"], "lang": r["lang"], "match_confidence": r["match_confidence"],
                "match": r["match_method"], "decision": r["decision"],
                "questions": json.loads(r["questions"] or "[]")}

    def payments(self, days: int | None = 7, status: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM payments WHERE 1=1", []
        if days:
            sql += " AND received_at >= ?"
            args.append(_iso(datetime.now() - timedelta(days=int(days))))
        if status:
            sql += " AND status = ?"
            args.append(status)
        return [self._payment_view(r) for r in self.db.execute(sql + " ORDER BY id DESC", args)]

    def find_payment(self, utr: str | None = None, amount: Decimal | str | float | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM payments WHERE 1=1", []
        if utr:
            sql += " AND utr LIKE ?"
            args.append(f"%{_digits(str(utr))}%")
        if amount is not None:
            sql += " AND amount_paise = ?"
            args.append(to_paise(amount))
        if not args:
            raise ValueError("Give a UTR or an amount to search for.")
        return [self._payment_view(r) for r in self.db.execute(sql + " ORDER BY id DESC LIMIT 20", args)]

    def totals(self, day: date | str | None = None) -> dict[str, Any]:
        day = (day or date.today())
        day_s = day.isoformat() if isinstance(day, date) else str(day)[:10]
        row = self.db.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(amount_paise), 0) AS total FROM payments
               WHERE status = 'booked' AND substr(COALESCE(paid_at, received_at), 1, 10) = ?""",
            (day_s,)).fetchone()
        return {"date": day_s, "count": row["n"], "total": rupees(row["total"]), "total_paise": row["total"]}


def strip_honorifics(name: str) -> str:
    return " ".join(w for w in re.findall(r"\S+", name or "") if w.lower() not in HONORIFICS)
