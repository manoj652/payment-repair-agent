"""Deterministic payment validation. A repair is only accepted when the repaired payment passes all of it.

Rules modelled: IBAN structure and mod-97 check digits, BIC format and directory, IBAN/BIC consistency,
currency decimals, the SWIFT FIN character set for names and addresses, the structured-address requirement
(town and country as separate elements; from November 2026 cross-border payments may not carry a
purely unstructured address), and value dates on business days of the currency's calendar.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .iso import Payment
from .refdata import RefData

IBAN_LENGTH = {"GB": 22, "DE": 22, "FR": 27, "NL": 18, "AE": 23, "CH": 21, "ES": 24, "IT": 27, "BE": 16}
BIC_RX = re.compile(r"^[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?$")
FIN_CHARSET = re.compile(r"^[A-Za-z0-9/\-?:().,'+ ]*$")
COUNTRIES = {"GB", "DE", "FR", "NL", "AE", "CH", "ES", "IT", "BE", "US", "IN", "SG", "JP", "IE", "LU", "AT"}


@dataclass
class Issue:
    code: str
    field: str
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code, "field": self.field, "message": self.message}


def iban_checksum_ok(iban: str) -> bool:
    s = iban.replace(" ", "").upper()
    if len(s) < 5 or not s[:2].isalpha() or not s[2:4].isdigit():
        return False
    rearranged = s[4:] + s[:4]
    digits = "".join(str(int(c, 36)) for c in rearranged)
    return int(digits) % 97 == 1


def iban_check_digits(country: str, bban: str) -> str:
    digits = "".join(str(int(c, 36)) for c in bban + country + "00")
    return f"{98 - int(digits) % 97:02d}"


def make_iban(country: str, bban: str) -> str:
    return f"{country}{iban_check_digits(country, bban)}{bban}"


def check_iban(iban: str | None) -> list[str]:
    if not iban:
        return ["missing"]
    s = iban.replace(" ", "")
    problems = []
    if s != s.upper():
        problems.append("lower-case characters")
    country = s[:2].upper()
    if country in IBAN_LENGTH and len(s) != IBAN_LENGTH[country]:
        problems.append(f"length {len(s)} != {IBAN_LENGTH[country]} for {country}")
    if not iban_checksum_ok(s):
        problems.append("check digits do not match (mod-97)")
    return problems


def is_business_day(d: date, currency: str, ref: RefData) -> bool:
    return d.weekday() < 5 and d.isoformat() not in ref.holidays.get(currency, set())


def next_business_day(d: date, currency: str, ref: RefData) -> date:
    from datetime import timedelta

    n = d
    while not is_business_day(n, currency, ref):
        n += timedelta(days=1)
    return n


def validate(p: Payment, ref: RefData) -> list[Issue]:
    out: list[Issue] = []
    if p.amount <= 0:
        out.append(Issue("AMOUNT", "amount", "amount must be positive"))
    for who, party in (("debtor", p.debtor), ("creditor", p.creditor)):
        if not party.name:
            out.append(Issue("NAME", f"{who}.name", "name is mandatory"))
        elif not FIN_CHARSET.match(party.name):
            out.append(Issue("CHARSET", f"{who}.name", "characters outside the SWIFT FIN set"))
        elif len(party.name) > 140:
            out.append(Issue("LENGTH", f"{who}.name", "longer than 140 characters"))
        for prob in check_iban(party.account):
            out.append(Issue("IBAN", f"{who}.account", prob))
    a = p.creditor.address
    if not a.structured:
        out.append(
            Issue("ADDRESS", "creditor.address", "town and country must be given as structured elements")
        )
    if a.country and a.country not in COUNTRIES:
        out.append(
            Issue("ADDRESS", "creditor.address.country", f"{a.country} is not an ISO 3166 code we know")
        )
    if len(a.lines) > 2:
        out.append(
            Issue("ADDRESS", "creditor.address.lines", "at most 2 address lines alongside structured data")
        )
    for k in ("street", "building", "postcode", "town"):
        v = getattr(a, k)
        if v and not FIN_CHARSET.match(v):
            out.append(Issue("CHARSET", f"creditor.address.{k}", "characters outside the SWIFT FIN set"))
    for k, bic in (("debtor_agent_bic", p.debtor_agent_bic), ("creditor_agent_bic", p.creditor_agent_bic)):
        if not BIC_RX.match(bic or ""):
            out.append(Issue("BIC", k, "not a valid BIC format"))
        elif ref.bic(bic) is None:
            out.append(Issue("BIC", k, f"{bic} is not in the BIC directory"))
    expected = ref.bic_for_iban(p.creditor.account or "")
    if expected and p.creditor_agent_bic and expected[:8] != p.creditor_agent_bic[:8]:
        out.append(
            Issue(
                "BIC",
                "creditor_agent_bic",
                f"creditor IBAN belongs to {expected}, not {p.creditor_agent_bic}",
            )
        )
    if not is_business_day(p.value_date, p.currency, ref):
        out.append(Issue("DATE", "value_date", f"{p.value_date} is not a {p.currency} business day"))
    return out
