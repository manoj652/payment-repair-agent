"""REST API and a minimal approval queue. The API can approve or reject proposals; it cannot send payments."""

from __future__ import annotations

import os
from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import approvals
from .audit import AuditLog, verify
from .refdata import RefData
from .store import Store


class Decision(BaseModel):
    approver: str = Field(min_length=2, max_length=80)
    note: str = Field("", max_length=500)


def create_app(home: str | Path, ref: RefData | None = None) -> FastAPI:
    h = Path(home)
    store, audit = Store(h / "cases.db"), AuditLog(h / "audit.jsonl")
    if ref is None:
        from .sample import refdata

        ref = refdata()
    bic = os.environ.get("PAYREPAIR_BIC", "NOVAGB2LXXX")
    app = FastAPI(title="payment-repair-agent", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "audit_chain_intact": not verify(h / "audit.jsonl")}

    @app.get("/cases")
    def cases(status: str | None = None) -> list[dict]:
        return store.cases(status=status)

    @app.get("/proposals")
    def proposals(status: str | None = "pending") -> list[dict]:
        return approvals.list_(store, status)

    @app.post("/proposals/{pid}/approve")
    def approve(pid: str, d: Decision) -> dict:
        try:
            path = approvals.approve(store, pid, d.approver, audit, ref, h / "outbox", bic, d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"resubmission": path.name}

    @app.post("/proposals/{pid}/reject")
    def reject(pid: str, d: Decision) -> dict:
        try:
            approvals.reject(store, pid, d.approver, audit, d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "rejected"}

    @app.get("/audit")
    def audit_log(run_id: str | None = None) -> list[dict]:
        return audit.records(run_id)

    @app.get("/", response_class=HTMLResponse)
    def queue() -> str:
        rows = ""
        for p in approvals.list_(store, "pending"):
            case = store.case(p["case_id"])
            changes = "<br>".join(
                f"{escape(x['field'])} → <b>{escape(str(x['value']))}</b>" for x in p["patches"]
            )
            rows += (
                f"<tr><td>{escape(p['id'])}</td><td>{escape(case['payment']['end_to_end_id'])}</td>"
                f"<td>{escape(case['reason'])}</td><td class=n>{escape(case['payment']['amount'])} "
                f"{escape(case['payment']['currency'])}</td><td>{changes}</td><td>{escape(p['rationale'])}</td></tr>"
            )
        return _PAGE.replace("{rows}", rows or "<tr><td colspan=6>No repairs waiting.</td></tr>")

    return app


_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>Repair approvals</title>
<style>body{font:14px system-ui;margin:32px;color:#14171c}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #e3e6eb;padding:8px;text-align:left;vertical-align:top}.n{text-align:right}</style>
</head><body><h1>Payment repairs awaiting a checker</h1>
<p>Nothing has been resent. Approve with <code>POST /proposals/{id}/approve</code> or <code>payrepair approve</code>.</p>
<table><tr><th>Id</th><th>Payment</th><th>Reason</th><th class=n>Amount</th><th>Changes</th><th>Rationale</th></tr>{rows}</table>
</body></html>"""
