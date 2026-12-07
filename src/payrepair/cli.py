"""`payrepair` command line: run the agent on rejections, review and approve repairs, automate, evaluate."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, approvals
from .agent import RunReport, run
from .audit import AuditLog, verify
from .iso import parse_pacs002, parse_pacs008
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .refdata import RefData
from .store import Store

app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="AI repair agent for rejected ISO 20022 payments."
)
console = Console()
HOME = typer.Option(
    Path(os.environ.get("PAYREPAIR_HOME", ".payrepair")), "--home", help="cases.db, audit.jsonl, outbox/"
)
OFFLINE = typer.Option(False, "--offline", help="Use the deterministic offline repairer instead of Claude.")
BIC = os.environ.get("PAYREPAIR_BIC", "NOVAGB2LXXX")


def _backend(offline: bool) -> ModelBackend:
    return OfflineBackend() if offline else ClaudeBackend()


def _open(home: Path) -> tuple[Store, AuditLog]:
    home.mkdir(parents=True, exist_ok=True)
    return Store(home / "cases.db"), AuditLog(home / "audit.jsonl")


def _ref(refdata: Path | None) -> RefData:
    if refdata:
        return RefData.load(refdata)
    from .sample import refdata as sample_ref

    return sample_ref()


def _report(rep: RunReport) -> None:
    console.print(
        f"\n[bold]{rep.run_id}[/]  cases {rep.cases} · unmatched {rep.unmatched_rejections} · model "
        f"{rep.model} · turns {rep.turns} · cost ${rep.cost_usd:.4f}"
    )
    t = Table(header_style="bold")
    for col in ("case", "outcome", "proposal / detail"):
        t.add_column(col)
    for a in rep.actions:
        detail = a.get("proposal", "") + (" " + ", ".join(a["fields"]) if a.get("fields") else "")
        t.add_row(
            a["case_id"],
            a["action"] + (" (harness)" if a.get("by") == "harness" else ""),
            detail or a.get("queue", ""),
        )
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    pend = [p for p in rep.proposals if p["status"] == "pending"]
    if pend:
        console.print(f"[bold]{len(pend)} repair(s) await a checker:[/] " + ", ".join(p["id"] for p in pend))
        console.print(
            "  review with [bold]payrepair show RP-…[/], approve with [bold]payrepair approve RP-… --approver <name>[/]"
        )
    if rep.final_text:
        console.print(f"\n[dim]{rep.final_text}[/]")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(f"payrepair {__version__}")
        raise typer.Exit()


@app.command()
def examples(out: Path = typer.Argument(Path("examples"))) -> None:
    """Write the synthetic sample files (pacs.008 batch, pacs.002 rejections, reference data)."""
    from .sample import write_examples

    write_examples(out)
    console.print(f"[green]wrote[/] {out}/pacs008-outgoing.xml, pacs002-rejections.xml, refdata/")


@app.command()
def demo(home: Path = HOME, offline: bool = OFFLINE) -> None:
    """Work the 11 sample rejections."""
    from .sample import payments, refdata, rejections

    if home.exists():
        shutil.rmtree(home)
    store, audit = _open(home)
    rep = run(store, refdata(), payments(), rejections(), _backend(offline), audit)
    _report(rep)
    (home / "last_run.json").write_text(json.dumps(rep.to_dict(), indent=2, default=str), encoding="utf-8")


@app.command("run")
def run_cmd(
    pacs002: Path = typer.Argument(..., exists=True, help="Status report with rejections"),
    pacs008: list[Path] = typer.Option(..., "--original", exists=True, help="Original pacs.008 file(s)"),
    refdata: Path | None = typer.Option(
        None, "--refdata", help="Folder with bic_directory/beneficiaries/holidays JSON"
    ),
    home: Path = HOME,
    offline: bool = OFFLINE,
) -> None:
    """Repair the rejections in a pacs.002 file."""
    store, audit = _open(home)
    pays = [p for f in pacs008 for p in parse_pacs008(f.read_bytes())]
    _report(run(store, _ref(refdata), pays, parse_pacs002(pacs002.read_bytes()), _backend(offline), audit))


@app.command()
def watch(
    inbox: Path = typer.Argument(..., help="Folder receiving pacs.002 status reports"),
    sent: Path = typer.Option(..., "--sent", help="Folder with the original pacs.008 files"),
    refdata: Path | None = typer.Option(None, "--refdata"),
    home: Path = HOME,
    offline: bool = OFFLINE,
    interval: int = 30,
    once: bool = False,
) -> None:
    """Automation: repair every status report dropped into INBOX, then move it to INBOX/processed."""
    done = inbox / "processed"
    done.mkdir(parents=True, exist_ok=True)
    while True:
        for f in sorted(p for p in inbox.glob("*.xml") if p.is_file()):
            rejs = [r for r in parse_pacs002(f.read_bytes()) if r.status == "RJCT"]
            console.print(f"[bold]{f.name}[/]: {len(rejs)} rejection(s)")
            if rejs:
                pays = [p for s in sorted(sent.glob("*.xml")) for p in parse_pacs008(s.read_bytes())]
                store, audit = _open(home)
                _report(run(store, _ref(refdata), pays, rejs, _backend(offline), audit))
            shutil.move(str(f), done / f.name)
        if once:
            return
        time.sleep(interval)


@app.command()
def proposals(
    home: Path = HOME, status: str = typer.Option("pending", help="pending | resubmitted | rejected | all")
) -> None:
    """List repair proposals."""
    store, _ = _open(home)
    t = Table(header_style="bold")
    for col in ("id", "case", "status", "changes", "rationale"):
        t.add_column(col)
    for p in approvals.list_(store, None if status == "all" else status):
        t.add_row(
            p["id"],
            p["case_id"],
            p["status"],
            ", ".join(x["field"] for x in p["patches"]),
            p["rationale"][:60],
        )
    console.print(t)


@app.command()
def show(proposal_id: str, home: Path = HOME) -> None:
    """Field-by-field diff of a proposed repair, for the checker."""
    store, _ = _open(home)
    p = approvals.get(store, proposal_id)
    if p is None:
        console.print(f"[red]unknown {proposal_id}[/]")
        raise typer.Exit(1)
    case = store.case(p["case_id"])
    t = Table(
        title=f"{proposal_id} · {case['payment']['end_to_end_id']} · reason {case['reason']}",
        header_style="bold",
    )
    for col in ("field", "before", "after"):
        t.add_column(col)
    orig = case["payment"]
    for patch in p["patches"]:
        before = orig
        for part in patch["field"].split("."):
            before = before.get(part) if isinstance(before, dict) else None
        t.add_row(patch["field"], json.dumps(before), json.dumps(patch["value"]))
    console.print(t)
    console.print(f"rationale: {p['rationale']}\nmaker: {p['maker']}  status: {p['status']}")


@app.command()
def approve(
    proposal_id: str,
    approver: str = typer.Option(..., "--approver"),
    note: str = "",
    refdata: Path | None = typer.Option(None, "--refdata"),
    home: Path = HOME,
) -> None:
    """Checker approves: a repaired pacs.008 is written to the outbox for resubmission."""
    store, audit = _open(home)
    try:
        path = approvals.approve(
            store, proposal_id, approver, audit, _ref(refdata), home / "outbox", BIC, note
        )
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from None
    console.print(f"[green]resubmission ready[/] {path} (checker {approver})")


@app.command()
def reject(
    proposal_id: str,
    approver: str = typer.Option(..., "--approver"),
    note: str = typer.Option(..., "--note"),
    home: Path = HOME,
) -> None:
    """Checker rejects a repair; the case re-opens."""
    store, audit = _open(home)
    try:
        approvals.reject(store, proposal_id, approver, audit, note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from None
    console.print(f"rejected {proposal_id}")


@app.command("verify-audit")
def verify_audit(home: Path = HOME) -> None:
    """Check the audit log's hash chain."""
    problems = verify(home / "audit.jsonl")
    if problems:
        for p in problems:
            console.print(f"[red]✘[/] {p}")
        raise typer.Exit(1)
    console.print("[green]✔ audit chain intact[/]")


@app.command("eval")
def eval_cmd(
    live: bool = typer.Option(False, "--live"), out: Path = typer.Option(Path("reports/eval"), "--out")
) -> None:
    """Score the agent on the 11 planted rejections (offline always; Claude with --live)."""
    from .evals import markdown, run_eval, save

    results = [run_eval(OfflineBackend(), out / "offline")]
    if live:
        results.append(run_eval(ClaudeBackend(), out / "claude"))
    save(results, out)
    console.print(markdown(results))
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@app.command()
def serve(home: Path = HOME, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Approval queue web app (FastAPI)."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(home), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover
    app()
