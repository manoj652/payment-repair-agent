"""Field-level repairs and the policy that decides whether a repair may even be proposed.

The agent proposes patches like {"field": "creditor.address.town", "value": "London"}. Code then checks:
the reason code allows that field; money and identity fields are never touched; a new creditor account or
name must come from the verified beneficiary master; addresses may not be invented; value-date moves stay
small; transliterations keep their meaning; and the repaired payment must pass every validator.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta

from .iso import Payment
from .reasons import IMMUTABLE, reason
from .refdata import RefData
from .validate import COUNTRIES, Issue, is_business_day, validate

COUNTRY_NAMES = {
    "GB": ["united kingdom", "uk", "england", "great britain"],
    "DE": ["germany", "deutschland"],
    "FR": ["france"],
    "NL": ["netherlands", "the netherlands", "holland"],
    "AE": ["united arab emirates", "uae"],
    "CH": ["switzerland"],
    "ES": ["spain"],
    "IT": ["italy"],
    "BE": ["belgium"],
    "US": ["united states", "usa"],
    "IN": ["india"],
    "IE": ["ireland"],
}
SPECIAL = {
    "ß": "ss",
    "ä": "ae",
    "ö": "oe",
    "ü": "ue",
    "Ä": "AE",
    "Ö": "OE",
    "Ü": "UE",
    "&": "+",
    "ø": "o",
    "Ø": "O",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
    "ł": "l",
    "Ł": "L",
}


@dataclass
class RepairPolicy:
    max_value_date_shift_days: int = 5
    max_proposals_per_run: int = 50


class RepairRefused(ValueError):
    def __init__(self, rule: str, message: str, issues: list[Issue] | None = None):
        super().__init__(f"[{rule}] {message}")
        self.rule = rule
        self.issues = issues or []


@dataclass
class Patch:
    field: str
    value: str | list[str] | None


@dataclass
class RepairResult:
    repaired: Payment
    changes: list[dict] = field(default_factory=list)  # {field, before, after}


def transliterate(s: str) -> str:
    out = "".join(SPECIAL.get(ch, ch) for ch in s)
    out = unicodedata.normalize("NFKD", out).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9/\-?:().,'+ ]", " ", out).strip()


def _get(p: Payment, path: str):
    obj = p
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _set(p: Payment, path: str, value) -> None:
    *head, last = path.split(".")
    obj = p
    for part in head:
        obj = getattr(obj, part)
    if not hasattr(obj, last):
        raise RepairRefused("POL-FIELD", f"unknown field {path}")
    setattr(obj, last, value)


def apply(p: Payment, patches: list[Patch]) -> RepairResult:
    r = p.copy()
    changes = []
    for pt in patches:
        before = _get(r, pt.field)
        value = pt.value
        if pt.field == "value_date":
            value = date.fromisoformat(str(value))
        elif pt.field == "creditor.address.lines":
            value = list(value or [])
        elif isinstance(value, str):
            value = value.strip() or None
        if pt.field == "creditor.account" and value:
            value = value.replace(" ", "").upper()
        if pt.field in ("creditor_agent_bic",) and value:
            value = value.upper()
        if pt.field == "creditor.address.country" and value:
            value = value.upper()
        _set(r, pt.field, value)
        changes.append({"field": pt.field, "before": _show(before), "after": _show(value)})
    return RepairResult(r, changes)


def _show(v) -> str | list | None:
    if isinstance(v, date):
        return v.isoformat()
    return v


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[\s,]+", text.lower()) if t}


def check(
    case: dict,
    original: Payment,
    patches: list[Patch],
    ref: RefData,
    policy: RepairPolicy,
    proposals_so_far: int,
) -> RepairResult:
    """Raises RepairRefused unless the repair may be proposed. Returns the repaired payment."""
    rsn = reason(case["reason"])
    if case["status"] != "open":
        raise RepairRefused("POL-CASE", f"{case['id']} is {case['status']}")
    if not rsn.fields:
        raise RepairRefused(
            "POL-NOREPAIR",
            f"{rsn.code} {rsn.name} must not be repaired and resent (disposition: {rsn.disposition})",
        )
    if proposals_so_far >= policy.max_proposals_per_run:
        raise RepairRefused("POL-RATE", "too many proposals in one run")
    if not patches:
        raise RepairRefused("POL-NOOP", "no changes proposed")
    for pt in patches:
        if pt.field in IMMUTABLE or pt.field.split(".")[0] in ("debtor",):
            raise RepairRefused("POL-IMMUTABLE", f"{pt.field} may never be changed by a repair")
        if pt.field not in rsn.fields:
            raise RepairRefused(
                "POL-FIELD", f"{rsn.code} repairs may change {', '.join(rsn.fields)}; not {pt.field}"
            )
    res = apply(original, patches)
    rep = res.repaired
    if all(c["before"] == c["after"] for c in res.changes):
        raise RepairRefused("POL-NOOP", "the patches change nothing")

    changed = {c["field"] for c in res.changes if c["before"] != c["after"]}
    if "creditor.account" in changed:
        ok = [
            b
            for b in ref.find_beneficiaries(name=original.creditor.name)
            if b.verified and b.iban == rep.creditor.account
        ]
        if not ok:
            raise RepairRefused(
                "POL-ACCOUNT",
                "a new creditor account must be the verified master-data IBAN of the "
                "same beneficiary; contact the customer otherwise",
            )
    if "creditor.name" in changed and rsn.code == "BE01":
        ok = [
            b
            for b in ref.find_beneficiaries(iban=rep.creditor.account)
            if b.verified and b.name == rep.creditor.name
        ]
        if not ok:
            raise RepairRefused(
                "POL-NAME", "the creditor name may only be set to the verified name held for this IBAN"
            )
    if "creditor_agent_bic" in changed:
        expected = ref.bic_for_iban(rep.creditor.account or "")
        if not expected or expected[:8] != rep.creditor_agent_bic[:8]:
            raise RepairRefused(
                "POL-BIC", f"the creditor agent must be the bank that owns the IBAN ({expected})"
            )
    if "value_date" in changed:
        if not (
            original.value_date
            < rep.value_date
            <= original.value_date + timedelta(days=policy.max_value_date_shift_days)
        ):
            raise RepairRefused(
                "POL-DATE", f"value date may move forward by at most {policy.max_value_date_shift_days} days"
            )
        if not is_business_day(rep.value_date, rep.currency, ref):
            raise RepairRefused("POL-DATE", f"{rep.value_date} is not a {rep.currency} business day")
    if rsn.code == "FF01":
        for c in res.changes:
            if (
                c["before"] != c["after"]
                and isinstance(c["before"], str)
                and transliterate(c["before"]).lower() != (c["after"] or "").lower()
            ):
                raise RepairRefused(
                    "POL-TRANSLIT", f"{c['field']}: only a transliteration of the original text is allowed"
                )
    addr_changed = [f for f in changed if f.startswith("creditor.address.") and f != "creditor.address.lines"]
    master = [b for b in ref.find_beneficiaries(iban=rep.creditor.account) if b.verified]
    a = rep.creditor.address
    if "creditor.address.lines" in changed and original.creditor.address.lines and not master:
        # Structuring may move words between elements but must not drop any ("Unit 4", "Floor 3", ...).
        kept = _tokens(" ".join([x for x in (a.street, a.building, a.postcode, a.town) if x] + a.lines))
        kept |= {w for n in COUNTRY_NAMES.get(a.country or "", []) for w in n.split()} | {
            (a.country or "").lower()
        }
        lost = _tokens(" ".join(original.creditor.address.lines)) - kept
        if lost:
            raise RepairRefused(
                "POL-ADDRESS-DATA-LOSS",
                f"the repair drops {sorted(lost)} from the address; "
                "keep unstructured parts as an address line",
            )
    if addr_changed:
        if master:
            m = master[0]
            for k in ("street", "building", "postcode", "town", "country"):
                if f"creditor.address.{k}" in changed and (getattr(a, k) or "") != (getattr(m, k) or ""):
                    raise RepairRefused("POL-ADDRESS", f"address.{k} must match the verified master record")
        else:
            source = " ".join(original.creditor.address.lines + [original.creditor.name])
            words = _tokens(source)
            for k in ("street", "building", "postcode", "town"):
                v = getattr(a, k)
                if f"creditor.address.{k}" in changed and v and not _tokens(v) <= words:
                    raise RepairRefused(
                        "POL-ADDRESS-INVENTED", f"address.{k} '{v}' is not in the original address lines"
                    )
            if "creditor.address.country" in changed:
                names = COUNTRY_NAMES.get(a.country or "", [])
                low = source.lower()
                if a.country not in COUNTRIES or not (
                    any(n in low for n in names) or (a.country or "").lower() in _tokens(low)
                ):
                    raise RepairRefused(
                        "POL-ADDRESS-INVENTED", f"country {a.country} is not stated in the original address"
                    )
    issues = validate(rep, ref)
    if issues:
        raise RepairRefused(
            "POL-STILL-INVALID",
            "the repaired payment still fails validation: "
            + "; ".join(f"{i.field}: {i.message}" for i in issues),
            issues,
        )
    return res
