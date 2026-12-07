"""SQLite store for repair cases (one per rejected payment), proposals and outcomes."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

from .iso import Address, Party, Payment, Rejection

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, reason TEXT NOT NULL, info TEXT, payment TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', outcome TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, case_id TEXT NOT NULL, patches TEXT NOT NULL,
  rationale TEXT NOT NULL, repaired TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', maker TEXT NOT NULL,
  checker TEXT, decided_at TEXT, decision_note TEXT, content_hash TEXT NOT NULL, resubmission TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS one_resubmission ON proposals(case_id) WHERE status = 'resubmitted';
"""


def payment_from_dict(d: dict) -> Payment:
    from .iso import to_minor

    def party(x: dict) -> Party:
        return Party(x["name"], x.get("account"), Address(**x.get("address", {})))

    return Payment(
        d["msg_id"],
        d["instr_id"],
        d["end_to_end_id"],
        d["uetr"],
        to_minor(d["amount"], d["currency"]),
        d["currency"],
        date.fromisoformat(d["value_date"]),
        party(d["debtor"]),
        d["debtor_agent_bic"],
        party(d["creditor"]),
        d["creditor_agent_bic"],
        d.get("remittance", ""),
    )


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def add_case(self, run_id: str, rej: Rejection, p: Payment) -> str:
        n = self.db.execute("SELECT COUNT(*) FROM cases").fetchone()[0] + 1
        cid = f"CASE-{n:05d}"
        with self.db:
            self.db.execute(
                "INSERT INTO cases (id, run_id, reason, info, payment) VALUES (?,?,?,?,?)",
                (cid, run_id, rej.reason, rej.info, json.dumps(p.to_dict())),
            )
        return cid

    def case(self, cid: str) -> dict | None:
        r = self.db.execute("SELECT * FROM cases WHERE id = ?", (cid,)).fetchone()
        return None if r is None else dict(r) | {"payment": json.loads(r["payment"])}

    def cases(self, run_id: str | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM cases WHERE 1=1", []
        if run_id:
            sql += " AND run_id = ?"
            args.append(run_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return [
            dict(r) | {"payment": json.loads(r["payment"])}
            for r in self.db.execute(sql + " ORDER BY id", args)
        ]

    def set_case(self, cid: str, status: str, outcome: str) -> None:
        with self.db:
            self.db.execute("UPDATE cases SET status = ?, outcome = ? WHERE id = ?", (status, outcome, cid))
