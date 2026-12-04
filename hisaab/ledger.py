"""SQLite ledger. Money is stored as integer paise, never floats."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from hisaab import parse
from hisaab.pipeline import BOOKABLE, REJECTED, Receipt

SCHEMA = """
CREATE TABLE IF NOT EXISTS parties (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    phone    TEXT,
    upi_ids  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS dues (
    id            INTEGER PRIMARY KEY,
    party_id      INTEGER NOT NULL REFERENCES parties(id),
    ref           TEXT,
    amount_paise  INTEGER NOT NULL CHECK (amount_paise > 0),
    due_date      TEXT,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id            INTEGER PRIMARY KEY,
    utr           TEXT UNIQUE,
    party_id      INTEGER REFERENCES parties(id),
    amount_paise  INTEGER,
    paid_at       TEXT,
    received_at   TEXT NOT NULL,
    payer_name    TEXT,
    payer_upi     TEXT,
    app           TEXT,
    source_phone  TEXT,
    status        TEXT NOT NULL CHECK (status IN ('booked', 'question', 'rejected')),
    questions     TEXT NOT NULL DEFAULT '[]',
    receipt_id    TEXT
);
CREATE INDEX IF NOT EXISTS payments_party ON payments(party_id, status);
"""

NAME_MATCH_MIN = 0.80


def to_paise(amount: Decimal | int | float | str) -> int:
    return int((Decimal(str(amount)).quantize(parse.PAISE) * 100).to_integral_value())


def rupees(paise: int | None) -> str:
    """12700_00 -> '₹12,700.00'."""
    return parse.format_inr(Decimal(paise or 0) / 100)


def _iso(d: datetime | None) -> str | None:
    return d.isoformat(timespec="seconds") if d else None


class AmbiguousParty(LookupError):
    def __init__(self, query: str, names: list[str]):
        self.query, self.names = query, names
        super().__init__(f"'{query}' matches several customers: {', '.join(names)}. Which one?")


@dataclass
class Outcome:
    status: str  # booked | duplicate | question | rejected
    message: str
    payment_id: int | None = None


class Ledger:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ── parties ──────────────────────────────────────────────────────────
    def add_party(self, name: str, phone: str | None = None, upi_ids: list[str] | str | None = None) -> int:
        name = name.strip()
        if isinstance(upi_ids, str):
            upi_ids = [u for u in upi_ids.replace(";", ",").split(",")]
        upis = [u.strip().lower() for u in (upi_ids or []) if u and u.strip()]
        row = self.db.execute("SELECT id, phone, upi_ids FROM parties WHERE name = ?", (name,)).fetchone()
        if row:
            merged = [u for u in row["upi_ids"].split(",") if u]
            merged += [u for u in upis if u not in merged]
            self.db.execute(
                "UPDATE parties SET phone = COALESCE(?, phone), upi_ids = ? WHERE id = ?",
                (phone or None, ",".join(merged), row["id"]),
            )
            self.db.commit()
            return row["id"]
        cur = self.db.execute(
            "INSERT INTO parties (name, phone, upi_ids) VALUES (?, ?, ?)",
            (name, phone or None, ",".join(upis)),
        )
        self.db.commit()
        return cur.lastrowid

    def _party_name(self, party_id: int | None) -> str | None:
        if party_id is None:
            return None
        row = self.db.execute("SELECT name FROM parties WHERE id = ?", (party_id,)).fetchone()
        return row["name"] if row else None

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

        qtok = set(parse._norm_name(q).split())
        subset = [p for p in parties if qtok and qtok <= set(parse._norm_name(p["name"]).split())]
        if len(subset) == 1:
            return subset[0]["id"]
        if len(subset) > 1:
            raise AmbiguousParty(q, [p["name"] for p in subset])
        raise KeyError(f"No customer called '{q}'.")

    def match_party(self, receipt: Receipt, source_phone: str | None = None) -> int | None:
        """Payment lookup, stricter: payer UPI exact -> payer name fuzzy -> sender phone."""
        parties = self.db.execute("SELECT id, name, phone, upi_ids FROM parties").fetchall()
        if receipt.payer_upi:
            for p in parties:
                if receipt.payer_upi.lower() in p["upi_ids"].split(","):
                    return p["id"]
        if receipt.paid_by:
            best = max(parties, key=lambda p: parse.name_ratio(receipt.paid_by, p["name"]), default=None)
            if best is not None and parse.name_ratio(receipt.paid_by, best["name"]) >= NAME_MATCH_MIN:
                return best["id"]
        if source_phone:
            digits = "".join(c for c in source_phone if c.isdigit())
            for p in parties:
                pd = "".join(c for c in (p["phone"] or "") if c.isdigit())
                if pd and digits and (pd.endswith(digits[-10:]) or digits.endswith(pd[-10:])):
                    return p["id"]
        return None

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
        if receipt.status == REJECTED:
            # No UTR stored, so a later good screenshot of the same payment isn't blocked.
            pid = self._insert(receipt, None, "rejected", [receipt.reason], source_phone, now, utr=None)
            what = f" ({receipt.summary()})" if receipt.amount is not None else ""
            return Outcome("rejected", f"⛔ Not recorded — {receipt.reason}{what}", pid)

        if receipt.utr:
            dup = self.db.execute("SELECT id, status FROM payments WHERE utr = ?", (receipt.utr,)).fetchone()
            if dup:
                return Outcome("duplicate",
                               f"🔁 Already have this payment (UTR {receipt.utr}, ref #{dup['id']}). Not counted twice.",
                               dup["id"])

        party = self.match_party(receipt, source_phone)
        questions = list(receipt.questions)
        if receipt.status == BOOKABLE and party is None:
            who = receipt.paid_by or receipt.payer_upi or "the sender"
            questions.append(f"Who is {who}? I don't have them as a customer.")

        if questions:
            pid = self._insert(receipt, party, "question", questions, source_phone, now, utr=receipt.utr)
            return Outcome("question", f"❓ Not recorded yet — {receipt.summary()}. {' '.join(questions)} (ref #{pid})", pid)

        pid = self._insert(receipt, party, "booked", [], source_phone, now, utr=receipt.utr)
        name = self._party_name(party)
        return Outcome("booked",
                       f"✅ Recorded {receipt.summary()} against {name}. Balance due: {rupees(self.balance(party))}.",
                       pid)

    def _insert(self, r: Receipt, party: int | None, status: str, questions: list[str],
                source_phone: str | None, now: datetime, utr: str | None) -> int:
        cur = self.db.execute(
            """INSERT INTO payments (utr, party_id, amount_paise, paid_at, received_at, payer_name,
                   payer_upi, app, source_phone, status, questions, receipt_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (utr, party, to_paise(r.amount) if r.amount is not None else None, _iso(r.paid_at), _iso(now),
             r.paid_by, r.payer_upi, r.app, source_phone, status,
             json.dumps(questions, ensure_ascii=False), r.id),
        )
        self.db.commit()
        return cur.lastrowid

    def resolve(self, payment_id: int, party: str) -> dict[str, Any]:
        """Owner answers a question: book the payment to this party and remember the payer's UPI."""
        row = self.db.execute("SELECT * FROM payments WHERE id = ?", (int(payment_id),)).fetchone()
        if not row:
            raise KeyError(f"No payment #{payment_id}.")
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
        self.db.execute("UPDATE payments SET party_id = ?, status = 'booked', questions = '[]' WHERE id = ?",
                        (pid, row["id"]))
        self.db.commit()
        return {"payment_id": row["id"], "party": self._party_name(pid), "amount": rupees(row["amount_paise"]),
                "status": "booked", "balance": rupees(self.balance(pid))}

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
            args.append(f"%{''.join(c for c in str(utr) if c.isdigit())}%")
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
