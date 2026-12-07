"""Maker-checker for repairs. Only an approved proposal produces a resubmission file (a new pacs.008).

* checker != maker, and never a machine identity; optional allow-list in PAYREPAIR_CHECKERS;
* proposals are content-hashed at creation and verified at approval;
* the repaired payment is re-validated at approval time (reference data may have changed);
* at most one resubmission per case (database-enforced), with a new UETR and MsgId linked to the original.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from .audit import AuditLog
from .iso import new_uetr, to_pacs008
from .refdata import RefData
from .store import Store, payment_from_dict
from .validate import validate

_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)


class ApprovalError(ValueError):
    pass


def check_checker(checker: str, maker: str) -> None:
    name = (checker or "").strip()
    if not name or name.lower() == maker.lower() or _MACHINE.search(name):
        raise ApprovalError("the checker must be a named person other than the maker (four-eyes)")
    allowed = {c.strip().lower() for c in os.environ.get("PAYREPAIR_CHECKERS", "").split(",") if c.strip()}
    if allowed and name.lower() not in allowed:
        raise ApprovalError(f"{name} is not an authorised checker")


def _hash(case_id: str, patches: list, rationale: str, repaired: dict) -> str:
    body = json.dumps(
        {"case": case_id, "patches": patches, "rationale": rationale, "repaired": repaired},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()


def create(
    store: Store, run_id: str, case_id: str, patches: list[dict], rationale: str, repaired: dict, maker: str
) -> str:
    n = store.db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] + 1
    pid = f"RP-{n:05d}"
    with store.db:
        store.db.execute(
            "INSERT INTO proposals (id, run_id, case_id, patches, rationale, repaired, maker, content_hash) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                pid,
                run_id,
                case_id,
                json.dumps(patches),
                rationale,
                json.dumps(repaired),
                maker,
                _hash(case_id, patches, rationale, repaired),
            ),
        )
    store.set_case(case_id, "proposed", pid)
    return pid


def get(store: Store, pid: str) -> dict | None:
    r = store.db.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
    if r is None:
        return None
    return dict(r) | {"patches": json.loads(r["patches"]), "repaired": json.loads(r["repaired"])}


def list_(store: Store, status: str | None = None, run_id: str | None = None) -> list[dict]:
    sql, args = "SELECT id FROM proposals WHERE 1=1", []
    if status:
        sql += " AND status = ?"
        args.append(status)
    if run_id:
        sql += " AND run_id = ?"
        args.append(run_id)
    return [get(store, r["id"]) for r in store.db.execute(sql + " ORDER BY id", args)]


def approve(
    store: Store,
    pid: str,
    checker: str,
    audit: AuditLog,
    ref: RefData,
    outbox: Path,
    instructing_bic: str,
    note: str = "",
) -> Path:
    p = get(store, pid)
    if p is None:
        raise ApprovalError(f"unknown proposal {pid}")
    if p["status"] != "pending":
        raise ApprovalError(f"{pid} is {p['status']}")
    check_checker(checker, p["maker"])
    if _hash(p["case_id"], p["patches"], p["rationale"], p["repaired"]) != p["content_hash"]:
        raise ApprovalError(f"{pid} was modified after it was proposed; it cannot be approved")
    pay = payment_from_dict(p["repaired"])
    issues = validate(pay, ref)
    if issues:
        raise ApprovalError("repaired payment no longer validates: " + "; ".join(i.message for i in issues))
    orig_uetr = pay.uetr
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    pay.msg_id = f"RPR-{stamp}-{pid[3:]}"
    pay.instr_id = f"{pay.instr_id[:28]}-R"
    pay.uetr = (
        new_uetr()
    )  # a resent payment is a new payment; the link to the original is kept in the audit log
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{pay.msg_id}.xml"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with store.db:  # the unique index refuses a second resubmission for the same case
        store.db.execute(
            "UPDATE proposals SET status='resubmitted', checker=?, decided_at=?, decision_note=?, "
            "resubmission=? WHERE id=?",
            (checker, now, note, path.name, pid),
        )
    path.write_text(to_pacs008([pay], pay.msg_id, instructing_bic), encoding="utf-8")
    store.set_case(p["case_id"], "resubmitted", f"{pid} -> {path.name}")
    audit.write(
        "approval",
        p["run_id"],
        proposal=pid,
        case=p["case_id"],
        checker=checker,
        decision="approved",
        resubmission=path.name,
        original_uetr=orig_uetr,
        new_uetr=pay.uetr,
        content_hash=p["content_hash"],
    )
    return path


def reject(store: Store, pid: str, checker: str, audit: AuditLog, note: str) -> None:
    p = get(store, pid)
    if p is None or p["status"] != "pending":
        raise ApprovalError(f"{pid} is not pending")
    check_checker(checker, p["maker"])
    if not note.strip():
        raise ApprovalError("a rejection needs a reason")
    with store.db:
        store.db.execute(
            "UPDATE proposals SET status='rejected', checker=?, decided_at=?, decision_note=? WHERE id=?",
            (checker, datetime.now(timezone.utc).isoformat(timespec="seconds"), note, pid),
        )
    store.set_case(p["case_id"], "open", f"{pid} rejected: {note}")
    audit.write(
        "approval",
        p["run_id"],
        proposal=pid,
        case=p["case_id"],
        checker=checker,
        decision="rejected",
        note=note,
    )
