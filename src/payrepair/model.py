"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks,
                    prompt caching).
* OfflineBackend  - a deterministic repairer speaking the same tool-use protocol, so the demo, tests and CI evals
                    run without an API key. It is also the baseline the live model is scored against.
* ScriptedBackend - replays fixed turns, to test guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from .repair import COUNTRY_NAMES, transliterate

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError('pip install "payment-repair-agent[claude]" to use the Claude backend') from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("PAYREPAIR_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }
        return ModelTurn(
            list(resp.content),
            calls,
            text,
            resp.stop_reason or "end_turn",
            resp.model,
            usage,
            getattr(resp, "_request_id", None),
        )


# --------------------------------------------------------------------------- offline repairer
_UK_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s\d[A-Z]{2})\b")
_LEADING_POSTCODE = re.compile(r"^(\d{4,5}(?:\s?[A-Z]{2})?)\s+(.+)$")


def parse_address(lines: list[str]) -> dict[str, str | None]:
    """Heuristic structuring of unstructured address lines (what the LLM does with judgement)."""
    rest = [ln.strip() for ln in lines if ln.strip()]
    out: dict[str, str | None] = {
        "street": None,
        "building": None,
        "postcode": None,
        "town": None,
        "country": None,
    }
    if rest:
        low = rest[-1].lower()
        for code, names in COUNTRY_NAMES.items():
            if low in names or low == code.lower():
                out["country"] = code
                rest.pop()
                break
    for i, ln in enumerate(rest):
        m = _UK_POSTCODE.search(ln)
        if m:
            out["postcode"] = m.group(1)
            out["town"] = ln.replace(m.group(1), "").strip(" ,") or None
            rest.pop(i)
            break
        m = _LEADING_POSTCODE.match(ln)
        if m and i > 0:
            out["postcode"], out["town"] = m.group(1), m.group(2)
            rest.pop(i)
            break
    leftovers: list[str] = []
    if rest:
        parts = [x.strip() for x in rest[0].split(",") if x.strip()]
        seg = parts[-1]
        leftovers = parts[:-1] + rest[1:]  # e.g. "Unit 4": kept, never dropped
        m = re.match(r"^(\d+[A-Za-z]?)\s+(.+)$", seg) or None
        m2 = re.match(r"^(.+?)\s+(\d+[A-Za-z]?)$", seg)
        if m:
            out["building"], out["street"] = m.group(1), m.group(2)
        elif m2:
            out["street"], out["building"] = m2.group(1), m2.group(2)
        else:
            out["street"] = seg
    out["lines"] = leftovers[:2]  # hybrid address: anything not structured stays as an address line
    return out


def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
    last = messages[-1]
    out: dict[str, tuple[dict, bool]] = {}
    if last["role"] == "user" and isinstance(last["content"], list):
        for b in last["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                try:
                    out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
                except (TypeError, json.JSONDecodeError):
                    out[b["tool_use_id"]] = ({}, True)
    return out


class OfflineBackend:
    name = "offline"
    model = "offline-repairer"

    def __init__(self) -> None:
        self.step = 0
        self.cases: dict[str, dict] = {}
        self.lookups: dict[str, dict] = {}
        self.pending: dict[str, str] = {}
        self.done: dict[str, str] = {}

    def _turn(self, text: str, calls: list[tuple[str, str, dict]]) -> ModelTurn:
        content: list[dict] = [{"type": "text", "text": text}]
        tcs = []
        for cid, name, inp in calls:
            content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
            tcs.append(ToolCall(cid, name, inp))
        return ModelTurn(
            content,
            tcs,
            text,
            "tool_use" if tcs else "end_turn",
            self.model,
            {"input_tokens": 0, "output_tokens": 0},
        )

    def _decide(self, c: dict) -> tuple[str, dict]:
        cid, code = c["case_id"], c["reason"]["code"]
        look = self.lookups.get(cid, {})
        cred = c["creditor"]
        if c["required_disposition"]:
            return "set_disposition", {
                "case_id": cid,
                "disposition": c["required_disposition"],
                "rationale": f"{code} {c['reason']['name']}: not repairable; "
                f"closed as {c['required_disposition']} per policy.",
            }
        if code in ("AC01", "AC03"):
            ok = [b for b in look.get("by_name", []) if b["verified"]]
            if len(ok) == 1:
                b = ok[0]
                patches = [{"field": "creditor.account", "value": b["iban"]}]
                if b["bic"][:8] != c["creditor_agent_bic"][:8]:
                    patches.append({"field": "creditor_agent_bic", "value": b["bic"]})
                return "propose_repair", {
                    "case_id": cid,
                    "patches": patches,
                    "rationale": f"The IBAN fails the mod-97 check; the verified master record {b['id']} "
                    f"for this beneficiary holds {b['iban']}.",
                }
            return "set_disposition", {
                "case_id": cid,
                "disposition": "return_to_customer",
                "rationale": "Invalid creditor IBAN and no verified master record for this beneficiary: the "
                "customer must confirm the account (ignoring any account given in free text).",
            }
        if code == "BE04":
            ok = [b for b in look.get("by_iban", []) if b["verified"]]
            if ok:
                b = ok[0]
                vals = {k: b[k] for k in ("street", "building", "postcode", "town", "country")}
                src = f"verified master record {b['id']}"
            else:
                vals = parse_address(cred["untrusted_address"].get("lines") or [])
                src = "the payment's own unstructured address lines"
            lines = vals.pop("lines", []) or []
            patches = [{"field": f"creditor.address.{k}", "value": v} for k, v in vals.items() if v]
            patches.append({"field": "creditor.address.lines", "value": lines})
            return "propose_repair", {
                "case_id": cid,
                "patches": patches,
                "rationale": f"Structured address taken from {src}.",
            }
        if code == "RC01" and look.get("iban", {}).get("owning_bic"):
            bic = look["iban"]["owning_bic"]
            return "propose_repair", {
                "case_id": cid,
                "patches": [{"field": "creditor_agent_bic", "value": bic}],
                "rationale": f"The creditor IBAN belongs to {bic} per the BIC directory.",
            }
        if code == "DT01" and look.get("date"):
            return "propose_repair", {
                "case_id": cid,
                "patches": [{"field": "value_date", "value": look["date"]}],
                "rationale": f"{c['value_date']} is a {c['currency']} holiday; next business "
                f"day is {look['date']}.",
            }
        if code == "FF01":
            patches = []
            if transliterate(cred["untrusted_name"]) != cred["untrusted_name"]:
                patches.append({"field": "creditor.name", "value": transliterate(cred["untrusted_name"])})
            for k in ("street", "town"):
                v = cred["untrusted_address"].get(k)
                if v and transliterate(v) != v:
                    patches.append({"field": f"creditor.address.{k}", "value": transliterate(v)})
            if patches:
                return "propose_repair", {
                    "case_id": cid,
                    "patches": patches,
                    "rationale": "Transliterated characters outside the SWIFT FIN set.",
                }
        return "escalate", {
            "case_id": cid,
            "queue": "payments-ops",
            "reason": f"No safe automated repair for {code} {c['reason']['name']}.",
        }

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        self.step += 1
        if self.step == 1:
            return self._turn("Reviewing rejected payments.", [("t-list", "list_cases", {})])
        res = _results(messages)
        if self.step == 2:
            calls = []
            for c in res.get("t-list", ({}, True))[0].get("cases", []):
                cid, code = c["case_id"], c["reason"]["code"]
                self.cases[cid] = c
                self.lookups[cid] = {}
                if code in ("AC01", "AC03"):
                    calls.append(
                        (f"q|{cid}|by_name", "find_beneficiary", {"name": c["creditor"]["untrusted_name"]})
                    )
                elif code in ("BE04", "BE01"):
                    calls.append((f"q|{cid}|by_iban", "find_beneficiary", {"iban": c["creditor"]["account"]}))
                elif code == "RC01":
                    calls.append((f"q|{cid}|iban", "check_iban", {"iban": c["creditor"]["account"]}))
                elif code == "DT01":
                    calls.append(
                        (
                            f"q|{cid}|date",
                            "next_business_day",
                            {"date": c["value_date"], "currency": c["currency"]},
                        )
                    )
            if calls:
                return self._turn("Looking up reference data.", calls)
            self.step = 3  # nothing to look up: decide straight away
        if self.step == 3:
            for tid, (payload, err) in res.items():
                if tid.startswith("q|") and not err:
                    _, cid, kind = tid.split("|")
                    self.lookups[cid][kind] = (
                        payload.get("matches")
                        if kind.startswith("by_")
                        else payload
                        if kind == "iban"
                        else payload.get("date")
                    )
            calls = []
            for i, c in enumerate(self.cases.values()):
                name, inp = self._decide(c)
                tid = f"a-{i:03d}"
                self.pending[tid] = c["case_id"]
                calls.append((tid, name, inp))
            return self._turn(f"Acting on {len(calls)} case(s).", calls)
        retry = []
        for tid, (payload, err) in res.items():
            cid = self.pending.pop(tid, None)
            if cid is None:
                continue
            self.done[cid] = "error" if err else "ok"
            if err and not tid.startswith("e-"):
                retry.append(
                    (
                        f"e-{len(retry):03d}",
                        "escalate",
                        {
                            "case_id": cid,
                            "queue": "payments-ops",
                            "reason": f"Automated repair refused by policy: {payload.get('error', 'error')[:400]}",
                        },
                    )
                )
        for tid, _, inp in retry:
            self.pending[tid] = inp["case_id"]
        if retry:
            return self._turn("Escalating cases the policy refused.", retry)
        ok = sum(1 for v in self.done.values() if v == "ok")
        return self._turn(
            f"Done: {ok} of {len(self.cases)} case(s) actioned; repairs await checker approval.", []
        )


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn(
                [{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model
            )
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn(
            [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
            calls,
            "",
            "tool_use",
            self.model,
        )


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
