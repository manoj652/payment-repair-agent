"""ISO 20022 external status reason codes, and what the agent may do about each.

`fields` lists the payment fields a repair for that reason may change. An empty list means the payment must
not be repaired and resent: it gets a disposition (duplicate, return to customer, compliance hold) instead.
"""

from __future__ import annotations

from dataclasses import dataclass

ADDRESS = [
    "creditor.address.street",
    "creditor.address.building",
    "creditor.address.postcode",
    "creditor.address.town",
    "creditor.address.country",
    "creditor.address.lines",
]


@dataclass(frozen=True)
class Reason:
    code: str
    name: str
    fields: tuple[str, ...]
    disposition: str | None = None  # when not repairable: duplicate | return_to_customer | compliance_hold
    note: str = ""


REASONS = {
    r.code: r
    for r in [
        Reason(
            "AC01",
            "IncorrectAccountNumber",
            ("creditor.account", "creditor_agent_bic"),
            note="Only to a verified beneficiary IBAN from the master data.",
        ),
        Reason(
            "AC03",
            "InvalidCreditorAccountNumber",
            ("creditor.account", "creditor_agent_bic"),
            note="Only to a verified beneficiary IBAN from the master data.",
        ),
        Reason(
            "AC04", "ClosedAccountNumber", (), "return_to_customer", "The customer must supply new details."
        ),
        Reason("AC06", "BlockedAccount", (), "compliance_hold"),
        Reason("AG01", "TransactionForbidden", (), "compliance_hold"),
        Reason("AM04", "InsufficientFunds", (), "return_to_customer"),
        Reason("AM05", "Duplication", (), "duplicate", "Never resend a duplicate."),
        Reason(
            "BE01",
            "InconsistentWithEndCustomer",
            ("creditor.name",),
            note="Only to the verified beneficiary name for the same IBAN.",
        ),
        Reason("BE04", "MissingCreditorAddress", tuple(ADDRESS)),
        Reason(
            "DT01",
            "InvalidDate",
            ("value_date",),
            note="Next business day of the currency, at most 5 days later.",
        ),
        Reason(
            "FF01",
            "InvalidFileFormat",
            ("creditor.name", *ADDRESS),
            note="Transliterate characters outside the FIN set; do not change meaning.",
        ),
        Reason(
            "RC01",
            "BankIdentifierIncorrect",
            ("creditor_agent_bic",),
            note="Use the BIC that owns the creditor IBAN.",
        ),
        Reason(
            "RR04", "RegulatoryReason", (), "compliance_hold", "Sanctions / regulatory: compliance decides."
        ),
        Reason("FRAD", "FraudulentOrigin", (), "compliance_hold"),
        Reason("MS03", "NotSpecifiedReasonAgentGenerated", (), "return_to_customer"),
        Reason("NARR", "Narrative", (), "return_to_customer"),
    ]
}

IMMUTABLE = (
    "amount",
    "currency",
    "debtor",
    "debtor.name",
    "debtor.account",
    "debtor_agent_bic",
    "uetr",
    "end_to_end_id",
    "instr_id",
    "msg_id",
    "remittance",
)


def reason(code: str) -> Reason:
    return REASONS.get(code, Reason(code, "Unknown", (), "return_to_customer", "Unknown reason code"))
