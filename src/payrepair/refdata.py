"""Reference data the agent may consult: BIC directory, the customer's verified beneficiary master, and
currency holiday calendars. All bundled data is synthetic."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

# Where the bank code sits inside each country's IBAN (start, end).
IBAN_BANK_CODE = {"GB": (4, 8), "DE": (4, 12), "NL": (4, 8), "FR": (4, 9), "AE": (4, 7), "CH": (4, 9)}


@dataclass
class Beneficiary:
    id: str
    name: str
    iban: str
    bic: str
    street: str | None
    building: str | None
    postcode: str | None
    town: str
    country: str
    verified: bool  # confirmed with the customer through a call-back or signed instruction


@dataclass
class RefData:
    bic_directory: dict[str, dict] = field(default_factory=dict)  # BIC11 -> {name, country, iban_bank_code}
    beneficiaries: list[Beneficiary] = field(default_factory=list)
    holidays: dict[str, set[str]] = field(default_factory=dict)  # currency -> ISO dates

    def bic(self, code: str) -> dict | None:
        c = (code or "").upper()
        if len(c) == 8:
            c += "XXX"
        return self.bic_directory.get(c)

    def bic_for_iban(self, iban: str) -> str | None:
        s = (iban or "").replace(" ", "").upper()
        span = IBAN_BANK_CODE.get(s[:2])
        if not span:
            return None
        key = f"{s[:2]}:{s[span[0] : span[1]]}"
        return next((bic for bic, d in self.bic_directory.items() if d.get("iban_bank_code") == key), None)

    def find_beneficiaries(self, name: str | None = None, iban: str | None = None) -> list[Beneficiary]:
        n = _norm(name or "")
        out = []
        for b in self.beneficiaries:
            if (
                iban
                and b.iban.replace(" ", "") == iban.replace(" ", "").upper()
                or n
                and (_norm(b.name) == n or _norm(b.name) in n or n in _norm(b.name))
            ):
                out.append(b)
        return out

    @classmethod
    def load(cls, folder: str | Path) -> RefData:
        f = Path(folder)
        bic = json.loads((f / "bic_directory.json").read_text(encoding="utf-8"))
        bens = [Beneficiary(**b) for b in json.loads((f / "beneficiaries.json").read_text(encoding="utf-8"))]
        hol = {k: set(v) for k, v in json.loads((f / "holidays.json").read_text(encoding="utf-8")).items()}
        return cls(bic, bens, hol)


_SUFFIXES = {"ltd", "limited", "gmbh", "bv", "sa", "sas", "plc", "inc", "llc", "ag", "nv", "co"}


def _norm(s: str) -> str:
    words = "".join(ch if ch.isalnum() else " " for ch in s.lower()).split()
    return " ".join(w for w in words if w not in _SUFFIXES)
