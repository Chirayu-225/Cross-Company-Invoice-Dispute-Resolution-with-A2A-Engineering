"""Fix 1: neither company takes the other's word for a fact it can check in its own records.

Each test plays a counterparty that lies about a date and checks the lie gains nothing."""
from buyer import policy as bp
from supplier import policy as sp

PO = {"found": True, "po_number": "PO-1", "po_date": "2026-10-20", "terms": "firm",
      "lines": [{"sku": "A", "qty": 100, "unit_price": 10.0}]}
GRN = {"found": True, "grn_number": "GRN-1", "received_date": "2026-11-01", "lines": [{"sku": "A", "qty_received": 100}]}
CLAIM = {"type": "price_mismatch", "claim_amount": 200}


def notice_proposal(sent_date: str, notice_id: str = "PN-07") -> dict:
    return {"resolution": {"action": "none", "amount": 0},
            "evidence": [{"type": "price_notice", "notice_id": notice_id, "sku": "A", "new_price": 12.0,
                          "sent_date": sent_date, "effective_date": "2026-11-01"}]}


# ---------------------------------------------------------------- a supplier that backdates a notice
def test_buyer_ignores_a_backdated_sent_date_and_uses_when_the_notice_reached_it():
    ours = {"PN-07": {"notice_id": "PN-07", "received_date": "2026-10-26"}}  # after the PO
    d = bp.respond_to_proposal(CLAIM, notice_proposal("2026-09-01"), 1, PO, GRN, ours)  # claims before the PO
    assert d["action"] == "counter" and "2026-10-26" in d["why"]


def test_buyer_does_not_concede_to_a_notice_it_never_received():
    d = bp.respond_to_proposal(CLAIM, notice_proposal("2026-01-01", "PN-99"), 1, PO, GRN, {})
    assert d["action"] == "counter" and "no record" in d["why"]


def test_unrecorded_notice_on_the_last_round_goes_to_people_not_to_the_supplier():
    d = bp.respond_to_proposal(CLAIM, notice_proposal("2026-01-01", "PN-99"), 3, PO, GRN, {})
    assert d["action"] == "escalate"


# ---------------------------------------------------------------- a buyer that backdates its PO
def facts(order_date: str | None):
    invoice = {"invoice_number": "INV-1", "invoice_date": "2026-11-15",
               "lines": [{"sku": "A", "qty": 100, "unit_price": 12.0}]}
    notice = {"notice_id": "PN-07", "sku": "A", "new_price": 12.0, "sent_date": "2026-10-25",
              "effective_date": "2026-11-01"}
    return {"invoice": invoice, "sales_order": {"order_date": order_date} if order_date else {},
            "contract_prices": {"A": 10.0}, "notices": {"A": [notice]}, "other_invoices": [invoice],
            "shipments": [{"sku": "A", "qty_shipped": 100, "pod_signed_qty": 100, "carrier": "X"}]}


def test_supplier_ignores_a_backdated_po_date_and_uses_its_own_sales_order():
    lie = [{"type": "po_terms", "po_date": "2026-01-01"}]  # buyer claims the PO came long before the notice
    p = sp.propose({"type": "price_mismatch", "lines": []}, facts(order_date="2026-10-28"), lie, 2)
    assert p["reason_code"] == "price_notice_applies" and p["resolution"]["amount"] == 0


def test_supplier_concedes_when_its_own_sales_order_predates_the_notice():
    claim = [{"type": "po_terms", "po_date": "2026-10-20"}]
    p = sp.propose({"type": "price_mismatch", "lines": []}, facts(order_date="2026-10-20"), claim, 2)
    assert p["resolution"] == {"action": "credit_note", "amount": 200}


def test_supplier_without_a_sales_order_keeps_its_notice():
    claim = [{"type": "po_terms", "po_date": "2026-01-01"}]
    p = sp.propose({"type": "price_mismatch", "lines": []}, facts(order_date=None), claim, 2)
    assert p["reason_code"] == "price_notice_applies"
