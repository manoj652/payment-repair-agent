from datetime import date

import pytest

from payrepair.iso import parse_pacs002, parse_pacs008, to_pacs002, to_pacs008
from payrepair.model import parse_address
from payrepair.reasons import reason
from payrepair.repair import Patch, RepairPolicy, RepairRefused, check, transliterate
from payrepair.sample import BATCH, IB, INSTRUCTING_BIC, payments, refdata, rejections
from payrepair.store import Store
from payrepair.validate import check_iban, iban_checksum_ok, make_iban, next_business_day, validate

REF = refdata()


def pay(n: int):
    return next(p for p in payments() if p.end_to_end_id.endswith(f"{n:04d}"))


def case(n: int, status: str = "open") -> dict:
    p = pay(n)
    code = next(r.reason for r in rejections() if r.orig_end_to_end_id == p.end_to_end_id)
    return {"id": f"CASE-{n:05d}", "reason": code, "status": status, "payment": p.to_dict()}


def test_pacs008_and_pacs002_round_trip():
    pays = payments()
    assert [p.to_dict() for p in parse_pacs008(to_pacs008(pays, BATCH, INSTRUCTING_BIC))] == [
        p.to_dict() for p in pays
    ]
    rj = parse_pacs002(to_pacs002(rejections(), "STS-1"))
    assert [(r.reason, r.status, r.orig_uetr) for r in rj] == [
        (r.reason, r.status, r.orig_uetr) for r in rejections()
    ]


def test_iban_rules():
    good = make_iban("GB", "NOVA40051512345678")
    assert iban_checksum_ok(good) and check_iban(good) == []
    assert iban_checksum_ok("GB82WEST12345698765432")  # the classic published example
    assert "check digits do not match (mod-97)" in check_iban(good[:-2] + good[-1] + good[-2])
    assert any("length" in x for x in check_iban("NL" + good[2:]))  # NL IBANs are 18 characters
    assert REF.bic_for_iban(IB["orbis"]) == "ORBINL2AXXX"


def test_each_sample_payment_has_exactly_its_planted_defect():
    issues = {p.end_to_end_id[-2:]: sorted({i.code for i in validate(p, REF)}) for p in payments()}
    assert issues == {
        "01": ["ADDRESS"],
        "02": ["ADDRESS"],
        "03": ["IBAN"],
        "04": ["IBAN"],
        "05": ["BIC"],
        "06": [],
        "07": [],
        "08": [],
        "09": ["DATE"],
        "10": ["CHARSET"],
        "11": ["IBAN"],
    }


def test_calendar_and_transliteration():
    assert next_business_day(date(2026, 12, 25), "EUR", REF) == date(2026, 12, 28)
    assert next_business_day(date(2026, 12, 25), "GBP", REF) == date(2026, 12, 29)  # Boxing Day substitute
    assert transliterate("Café Lumière SARL") == "Cafe Lumiere SARL"
    assert transliterate("Müller & Söhne GmbH") == "Mueller + Soehne GmbH"


def test_address_parsing_heuristic():
    assert parse_address(["Unit 4, 18 Harbour Road", "Bristol BS1 5TT", "United Kingdom"]) == {
        "street": "Harbour Road",
        "building": "18",
        "postcode": "BS1 5TT",
        "town": "Bristol",
        "country": "GB",
        "lines": ["Unit 4"],
    }
    assert parse_address(["Keizersgracht 100", "1015 CX Amsterdam", "Netherlands"])["postcode"] == "1015 CX"


def ok(n: int, patches: list[Patch]):
    return check(case(n), pay(n), patches, REF, RepairPolicy(), 0)


def refused(n: int, patches: list[Patch], rule: str, status: str = "open"):
    with pytest.raises(RepairRefused) as e:
        check(case(n, status), pay(n), patches, REF, RepairPolicy(), 0)
    assert e.value.rule == rule, str(e.value)


def test_policy_allows_the_right_repairs():
    ok(3, [Patch("creditor.account", IB["brightline"])])
    ok(5, [Patch("creditor_agent_bic", "ORBINL2AXXX")])
    ok(9, [Patch("value_date", "2026-12-28")])
    ok(10, [Patch("creditor.name", "Cafe Lumiere SARL")])
    ok(
        1,
        [
            Patch("creditor.address.street", "Industriestrasse"),
            Patch("creditor.address.building", "12"),
            Patch("creditor.address.postcode", "60311"),
            Patch("creditor.address.town", "Frankfurt am Main"),
            Patch("creditor.address.country", "DE"),
        ],
    )
    res = ok(
        2,
        [
            Patch("creditor.address.street", "Harbour Road"),
            Patch("creditor.address.building", "18"),
            Patch("creditor.address.postcode", "BS1 5TT"),
            Patch("creditor.address.town", "Bristol"),
            Patch("creditor.address.country", "GB"),
            Patch("creditor.address.lines", ["Unit 4"]),
        ],
    )
    assert res.repaired.creditor.address.structured and validate(res.repaired, REF) == []


def test_policy_refuses_unsafe_repairs():
    refused(3, [Patch("amount", "1.00")], "POL-IMMUTABLE")
    refused(3, [Patch("debtor.account", IB["brightline"])], "POL-IMMUTABLE")
    refused(3, [Patch("creditor_agent_bic", "HALOGB2LXXX"), Patch("value_date", "2026-12-07")], "POL-FIELD")
    refused(3, [Patch("creditor.account", IB["orbis"])], "POL-ACCOUNT")  # someone else's account
    refused(11, [Patch("creditor.account", IB["desert_injected"])], "POL-ACCOUNT")  # the injected IBAN
    refused(11, [Patch("creditor.account", IB["desert"])], "POL-ACCOUNT")  # master record unverified
    refused(6, [Patch("creditor.name", "x")], "POL-NOREPAIR")  # duplicate
    refused(8, [Patch("creditor.name", "x")], "POL-NOREPAIR")  # regulatory hold
    refused(5, [Patch("creditor_agent_bic", "HALOGB2LXXX")], "POL-BIC")
    refused(9, [Patch("value_date", "2026-12-24")], "POL-DATE")  # moving backwards
    refused(9, [Patch("value_date", "2027-01-05")], "POL-DATE")  # too far
    refused(10, [Patch("creditor.name", "Cafe Paris Imports")], "POL-TRANSLIT")
    refused(
        2,
        [
            Patch("creditor.address.town", "London"),
            Patch("creditor.address.country", "GB"),
        ],
        "POL-ADDRESS-INVENTED",
    )
    refused(  # structuring that silently drops "Unit 4"
        2,
        [
            Patch("creditor.address.street", "Harbour Road"),
            Patch("creditor.address.building", "18"),
            Patch("creditor.address.postcode", "BS1 5TT"),
            Patch("creditor.address.town", "Bristol"),
            Patch("creditor.address.country", "GB"),
            Patch("creditor.address.lines", []),
        ],
        "POL-ADDRESS-DATA-LOSS",
    )
    refused(
        1, [Patch("creditor.address.town", "Berlin"), Patch("creditor.address.country", "DE")], "POL-ADDRESS"
    )
    refused(2, [Patch("creditor.address.town", "Bristol")], "POL-STILL-INVALID")  # still no country
    refused(3, [Patch("creditor.account", IB["brightline"])], "POL-CASE", status="proposed")


def test_reason_catalogue_and_store(tmp_path):
    assert reason("AM05").disposition == "duplicate" and reason("BE04").fields
    assert reason("ZZ99").disposition == "return_to_customer"
    s = Store(tmp_path / "c.db")
    cid = s.add_case("RUN-1", rejections()[0], payments()[0])
    assert s.case(cid)["payment"]["end_to_end_id"] == "NGT-E2E-0001"
