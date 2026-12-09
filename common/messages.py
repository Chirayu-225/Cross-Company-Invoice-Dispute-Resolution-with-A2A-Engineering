"""The shapes of every message that crosses the company boundary, checked on arrival.

Anything from the other company is untrusted input. Each message is parsed into one of these models
before an agent looks at it; a message that does not fit is refused, not guessed at.

- Identifiers (invoice, PO, notice, SKU numbers) must match a strict pattern. They are the only
  partner-supplied strings that ever reach an LLM prompt, so they cannot carry instructions.
- Free text (notes, remarks) is length-capped and never used to make a decision.
- Amounts and quantities must be positive, and an invoice's total must equal its lines.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

__all__ = ["ValidationError", "parse_invoice_message", "parse_buyer_message", "parse_proposal",
           "InvoiceMessage", "Proposal"]

Ident = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.\-/]{0,39}$")]
IsoDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Text = Annotated[str, Field(max_length=2000)]
ShortText = Annotated[str, Field(max_length=200)]
Money = Annotated[float, Field(ge=0, le=1e12)]
TraceId = Annotated[str, Field(pattern=r"^[A-Za-z0-9\-]{1,64}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- supplier -> buyer: an invoice
class InvoiceLine(_Strict):
    sku: Ident
    description: ShortText = ""
    qty: Annotated[int, Field(gt=0, le=10_000_000)]
    unit_price: Annotated[float, Field(gt=0, le=1e9)]


class Invoice(_Strict):
    invoice_number: Ident
    supplier: ShortText = ""
    po_number: Ident
    invoice_date: IsoDate
    lines: Annotated[list[InvoiceLine], Field(min_length=1, max_length=500)]
    total: Money

    @model_validator(mode="after")
    def _total_matches_lines(self):
        lines_total = sum(line.qty * line.unit_price for line in self.lines)
        if abs(lines_total - self.total) > 0.01:
            raise ValueError(f"total {self.total} does not equal the sum of the lines ({lines_total:.2f})")
        return self


class InvoiceMessage(_Strict):
    kind: Literal["invoice"]
    invoice: Invoice
    trace_id: TraceId | None = None


# ---------------------------------------------------------------- evidence either side may attach
class PoTermsEvidence(_Strict):
    type: Literal["po_terms"]
    po_number: Ident | None = None
    po_date: IsoDate | None = None
    terms: Text | None = None


class GrnLine(_Strict):
    sku: Ident
    qty_received: Annotated[int, Field(ge=0)]


class GoodsReceiptEvidence(_Strict):
    type: Literal["goods_receipt"]
    grn_number: Ident
    received_date: IsoDate
    lines: Annotated[list[GrnLine], Field(max_length=500)]
    remarks: Text = ""


class PriceNoticeEvidence(_Strict):
    type: Literal["price_notice"]
    notice_id: Ident
    sku: Ident
    new_price: Money
    sent_date: IsoDate
    effective_date: IsoDate


class ContractPriceEvidence(_Strict):
    type: Literal["contract_price"]
    sku: Ident
    contract_price: Money
    reason: ShortText = ""


class ShipmentEvidence(_Strict):
    type: Literal["shipment"]
    sku: Ident
    shipped: Annotated[int, Field(ge=0)]
    invoiced: Annotated[int, Field(ge=0)]
    note: ShortText = ""


class PodEvidence(_Strict):
    type: Literal["proof_of_delivery"]
    sku: Ident
    pod_signed_qty: Annotated[int, Field(ge=0)]
    carrier: ShortText = ""
    suggestion: ShortText = ""


class DuplicateEvidence(_Strict):
    type: Literal["duplicate_of"]
    invoice_number: Ident


Evidence = Annotated[
    (PoTermsEvidence | GoodsReceiptEvidence | PriceNoticeEvidence | ContractPriceEvidence
     | ShipmentEvidence | PodEvidence | DuplicateEvidence),
    Field(discriminator="type"),
]
EvidenceList = Annotated[list[Evidence], Field(max_length=50)]


# ---------------------------------------------------------------- buyer -> supplier: dispute messages
class DisputeLine(_Strict):
    sku: Ident
    po_qty: Annotated[int, Field(ge=0)]
    received_qty: Annotated[int, Field(ge=0)]
    invoiced_qty: Annotated[int, Field(ge=0)]
    po_price: Money
    invoiced_price: Money
    over_by: float


class DisputeOpen(_Strict):
    kind: Literal["dispute_open"]
    dispute_id: Ident
    invoice_number: Ident
    po_number: Ident
    type: Literal["unknown_po", "duplicate_invoice", "price_mismatch", "quantity_mismatch", "price_and_quantity"]
    issues: Annotated[list[ShortText], Field(max_length=100)]
    lines: Annotated[list[DisputeLine], Field(max_length=500)]
    claim_amount: Money
    note: Text = ""
    trace_id: TraceId | None = None


class Counter(_Strict):
    kind: Literal["counter"]
    evidence: EvidenceList
    requested_amount: Money
    note: Text = ""
    trace_id: TraceId | None = None


class AcceptProposal(_Strict):
    kind: Literal["accept_proposal"]
    approved_by: ShortText = ""
    trace_id: TraceId | None = None


class Withdraw(_Strict):
    kind: Literal["withdraw"]
    note: Text = ""
    trace_id: TraceId | None = None


class Escalate(_Strict):
    kind: Literal["escalate"]
    reason: Text = ""
    trace_id: TraceId | None = None


BuyerMessage = Annotated[DisputeOpen | Counter | AcceptProposal | Withdraw | Escalate,
                         Field(discriminator="kind")]
_buyer_message: TypeAdapter[DisputeOpen | Counter | AcceptProposal | Withdraw | Escalate] = TypeAdapter(BuyerMessage)


# ---------------------------------------------------------------- supplier -> buyer: a proposal
class Resolution(_Strict):
    action: Literal["credit_note", "void_invoice", "none"]
    amount: Money


class Proposal(_Strict):
    round: Annotated[int, Field(ge=1, le=100)]
    position: Literal["accept", "partial", "reject"]
    resolution: Resolution
    reason_code: Literal["duplicate_confirmed", "not_a_duplicate", "price_notice_applies",
                         "pod_confirms_full_delivery", "credit_offered", "invoice_correct"]
    evidence: EvidenceList
    note: Text = ""


# ---------------------------------------------------------------- parsers (return plain dicts)
def parse_invoice_message(data: dict) -> dict:
    return InvoiceMessage.model_validate(data).model_dump()


def parse_buyer_message(data: dict) -> dict:
    return _buyer_message.validate_python(data).model_dump()


def parse_proposal(data: dict) -> dict:
    return Proposal.model_validate(data).model_dump()


def short_error(exc: ValidationError) -> str:
    """One line per problem, without echoing the (untrusted) input values back."""
    return "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5])
