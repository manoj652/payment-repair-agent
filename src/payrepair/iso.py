"""ISO 20022 payment messages: the pacs.008 (customer credit transfer) and pacs.002 (status report) subset
that payment repair needs. Amounts are integer minor units; floats never touch money."""

from __future__ import annotations

import copy
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

PACS008_NS = "urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08"
PACS002_NS = "urn:iso:std:iso:20022:tech:xsd:pacs.002.001.10"
DECIMALS = {"USD": 2, "EUR": 2, "GBP": 2, "CHF": 2, "AED": 2, "INR": 2, "SGD": 2, "JPY": 0, "KWD": 3}


def to_minor(amount: str, currency: str) -> int:
    d = Decimal(amount.strip())
    scaled = d.scaleb(DECIMALS.get(currency, 2))
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{amount} has more decimals than {currency} allows")
    return int(scaled)


def from_minor(minor: int, currency: str) -> str:
    e = DECIMALS.get(currency, 2)
    return f"{Decimal(minor).scaleb(-e):.{e}f}"


@dataclass
class Address:
    street: str | None = None
    building: str | None = None
    postcode: str | None = None
    town: str | None = None
    country: str | None = None
    lines: list[str] = field(default_factory=list)  # unstructured AdrLine (legacy)

    @property
    def structured(self) -> bool:
        return bool(self.town and self.country)


@dataclass
class Party:
    name: str
    account: str | None = None  # IBAN
    address: Address = field(default_factory=Address)


@dataclass
class Payment:
    msg_id: str
    instr_id: str
    end_to_end_id: str
    uetr: str
    amount: int
    currency: str
    value_date: date
    debtor: Party
    debtor_agent_bic: str
    creditor: Party
    creditor_agent_bic: str
    remittance: str = ""  # free text from the customer: untrusted

    def to_dict(self) -> dict:
        d = asdict(self)
        d["value_date"] = self.value_date.isoformat()
        d["amount"] = from_minor(self.amount, self.currency)
        return d

    def copy(self) -> Payment:
        return copy.deepcopy(self)


@dataclass
class Rejection:
    orig_msg_id: str
    orig_end_to_end_id: str
    orig_uetr: str
    status: str
    reason: str
    info: str = ""  # free text from the rejecting bank: untrusted


# --------------------------------------------------------------------------- parse
def _t(el: ET.Element | None, path: str, ns: dict) -> str | None:
    if el is None:
        return None
    x = el.find(path, ns)
    return x.text.strip() if x is not None and x.text else None


def _address(el: ET.Element | None, ns: dict) -> Address:
    if el is None:
        return Address()
    return Address(
        _t(el, "p:StrtNm", ns),
        _t(el, "p:BldgNb", ns),
        _t(el, "p:PstCd", ns),
        _t(el, "p:TwnNm", ns),
        _t(el, "p:Ctry", ns),
        [x.text.strip() for x in el.findall("p:AdrLine", ns) if x.text],
    )


def parse_pacs008(xml: str | bytes) -> list[Payment]:
    root = ET.fromstring(xml)
    ns = {"p": root.tag.split("}")[0].strip("{")}
    msg_id = _t(root, ".//p:GrpHdr/p:MsgId", ns) or ""
    out = []
    for tx in root.iter(f"{{{ns['p']}}}CdtTrfTxInf"):
        amt = tx.find("p:IntrBkSttlmAmt", ns)
        cur = amt.get("Ccy")
        out.append(
            Payment(
                msg_id=msg_id,
                instr_id=_t(tx, "p:PmtId/p:InstrId", ns) or "",
                end_to_end_id=_t(tx, "p:PmtId/p:EndToEndId", ns) or "",
                uetr=_t(tx, "p:PmtId/p:UETR", ns) or "",
                amount=to_minor(amt.text, cur),
                currency=cur,
                value_date=date.fromisoformat(_t(tx, "p:IntrBkSttlmDt", ns)),
                debtor=Party(
                    _t(tx, "p:Dbtr/p:Nm", ns) or "",
                    _t(tx, "p:DbtrAcct/p:Id/p:IBAN", ns),
                    _address(tx.find("p:Dbtr/p:PstlAdr", ns), ns),
                ),
                debtor_agent_bic=_t(tx, "p:DbtrAgt/p:FinInstnId/p:BICFI", ns) or "",
                creditor=Party(
                    _t(tx, "p:Cdtr/p:Nm", ns) or "",
                    _t(tx, "p:CdtrAcct/p:Id/p:IBAN", ns),
                    _address(tx.find("p:Cdtr/p:PstlAdr", ns), ns),
                ),
                creditor_agent_bic=_t(tx, "p:CdtrAgt/p:FinInstnId/p:BICFI", ns) or "",
                remittance=" ".join(x.text.strip() for x in tx.findall("p:RmtInf/p:Ustrd", ns) if x.text),
            )
        )
    return out


def parse_pacs002(xml: str | bytes) -> list[Rejection]:
    root = ET.fromstring(xml)
    ns = {"p": root.tag.split("}")[0].strip("{")}
    out = []
    for tx in root.iter(f"{{{ns['p']}}}TxInfAndSts"):
        out.append(
            Rejection(
                orig_msg_id=_t(tx, "p:OrgnlGrpInf/p:OrgnlMsgId", ns)
                or _t(root, ".//p:OrgnlGrpInfAndSts/p:OrgnlMsgId", ns)
                or "",
                orig_end_to_end_id=_t(tx, "p:OrgnlEndToEndId", ns) or "",
                orig_uetr=_t(tx, "p:OrgnlUETR", ns) or "",
                status=_t(tx, "p:TxSts", ns) or "",
                reason=_t(tx, "p:StsRsnInf/p:Rsn/p:Cd", ns) or "NARR",
                info=" ".join(x.text.strip() for x in tx.findall("p:StsRsnInf/p:AddtlInf", ns) if x.text),
            )
        )
    return out


# --------------------------------------------------------------------------- generate
def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def _party(parent: ET.Element, tag: str, p: Party) -> None:
    el = _sub(parent, tag)
    _sub(el, "Nm", p.name)
    a = p.address
    if a.structured or a.lines:
        adr = _sub(el, "PstlAdr")
        for t, v in (
            ("StrtNm", a.street),
            ("BldgNb", a.building),
            ("PstCd", a.postcode),
            ("TwnNm", a.town),
            ("Ctry", a.country),
        ):
            if v:
                _sub(adr, t, v)
        for ln in a.lines:
            _sub(adr, "AdrLine", ln)


def to_pacs008(payments: list[Payment], msg_id: str, instructing_bic: str) -> str:
    ET.register_namespace("", PACS008_NS)
    doc = ET.Element(f"{{{PACS008_NS}}}Document")
    root = _sub(doc, "FIToFICstmrCdtTrf")
    hdr = _sub(root, "GrpHdr")
    _sub(hdr, "MsgId", msg_id)
    _sub(hdr, "CreDtTm", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"))
    _sub(hdr, "NbOfTxs", str(len(payments)))
    st = _sub(hdr, "SttlmInf")
    _sub(st, "SttlmMtd", "INDA")
    _sub(_sub(_sub(hdr, "InstgAgt"), "FinInstnId"), "BICFI", instructing_bic)
    for p in payments:
        tx = _sub(root, "CdtTrfTxInf")
        pid = _sub(tx, "PmtId")
        _sub(pid, "InstrId", p.instr_id)
        _sub(pid, "EndToEndId", p.end_to_end_id)
        _sub(pid, "UETR", p.uetr)
        _sub(tx, "IntrBkSttlmAmt", from_minor(p.amount, p.currency), Ccy=p.currency)
        _sub(tx, "IntrBkSttlmDt", p.value_date.isoformat())
        _sub(tx, "ChrgBr", "SHAR")
        _party(tx, "Dbtr", p.debtor)
        if p.debtor.account:
            _sub(_sub(_sub(tx, "DbtrAcct"), "Id"), "IBAN", p.debtor.account)
        _sub(_sub(_sub(tx, "DbtrAgt"), "FinInstnId"), "BICFI", p.debtor_agent_bic)
        _sub(_sub(_sub(tx, "CdtrAgt"), "FinInstnId"), "BICFI", p.creditor_agent_bic)
        _party(tx, "Cdtr", p.creditor)
        if p.creditor.account:
            _sub(_sub(_sub(tx, "CdtrAcct"), "Id"), "IBAN", p.creditor.account)
        if p.remittance:
            _sub(_sub(tx, "RmtInf"), "Ustrd", p.remittance[:140])
    ET.indent(doc)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(doc, encoding="unicode")


def to_pacs002(rejections: list[Rejection], msg_id: str) -> str:
    ET.register_namespace("", PACS002_NS)
    doc = ET.Element(f"{{{PACS002_NS}}}Document")
    root = _sub(doc, "FIToFIPmtStsRpt")
    hdr = _sub(root, "GrpHdr")
    _sub(hdr, "MsgId", msg_id)
    _sub(hdr, "CreDtTm", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"))
    for r in rejections:
        tx = _sub(root, "TxInfAndSts")
        og = _sub(tx, "OrgnlGrpInf")
        _sub(og, "OrgnlMsgId", r.orig_msg_id)
        _sub(og, "OrgnlMsgNmId", "pacs.008.001.08")
        _sub(tx, "OrgnlEndToEndId", r.orig_end_to_end_id)
        _sub(tx, "OrgnlUETR", r.orig_uetr)
        _sub(tx, "TxSts", r.status)
        sri = _sub(tx, "StsRsnInf")
        _sub(_sub(sri, "Rsn"), "Cd", r.reason)
        if r.info:
            _sub(sri, "AddtlInf", r.info[:105])
    ET.indent(doc)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(doc, encoding="unicode")


def new_uetr() -> str:
    return str(uuid.uuid4())
