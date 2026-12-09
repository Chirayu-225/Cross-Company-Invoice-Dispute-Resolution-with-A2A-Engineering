"""Unit tests for both companies' decision rules. No network, no LLM.   python -m pytest -q"""
from buyer import policy as bp
from supplier import policy as sp

PO = {"found": True, "po_number": "PO-1", "po_date": "2026-10-20", "terms": "firm",
      "lines": [{"sku": "A", "qty": 100, "unit_price": 10.0}]}
GRN = {"found": True, "grn_number": "GRN-1", "received_date": "2026-11-01", "lines": [{"sku": "A", "qty_received": 100}]}


def inv(number="INV-1", qty=100, price=10.0):
    return {"invoice_number": number, "po_number": "PO-1", "invoice_date": "2026-11-15",
            "lines": [{"sku": "A", "qty": qty, "unit_price": price}], "total": qty * price}


# ---------------------------------------------------------------- buyer: three-way match
def test_clean_match():
    assert bp.three_way_match(inv(), PO, GRN, [])["status"] == "match"


def test_price_mismatch_claim():
    m = bp.three_way_match(inv(price=12.0), PO, GRN, [])
    assert m["type"] == "price_mismatch" and m["claim_amount"] == 200


def test_short_receipt_claim():
    grn = {**GRN, "lines": [{"sku": "A", "qty_received": 90}]}
    m = bp.three_way_match(inv(), PO, grn, [])
    assert m["type"] == "quantity_mismatch" and m["claim_amount"] == 100


def test_duplicate_detected():
    first = {**inv("INV-1"), "status": "approved_for_payment"}
    m = bp.three_way_match(inv("INV-2"), PO, GRN, [first])
    assert m["status"] == "duplicate" and m["duplicate_of"] == "INV-1"


def test_unknown_po():
    assert bp.three_way_match(inv(), {"found": False}, GRN, [])["type"] == "unknown_po"


# ---------------------------------------------------------------- buyer: answering proposals
def test_accepts_full_credit():
    d = {"type": "price_mismatch", "claim_amount": 200}
    p = {"resolution": {"action": "credit_note", "amount": 200}}
    assert bp.respond_to_proposal(d, p, 1, PO, GRN)["action"] == "accept"


def test_counters_late_price_notice():
    d = {"type": "price_mismatch", "claim_amount": 200}
    p = {"resolution": {"action": "none"}, "evidence": [{"type": "price_notice", "sent_date": "2026-10-25"}]}
    assert bp.respond_to_proposal(d, p, 1, PO, GRN)["action"] == "counter"


def test_withdraws_when_our_records_show_notice_predates_po():
    d = {"type": "price_mismatch", "claim_amount": 200}
    p = {"resolution": {"action": "none"},
         "evidence": [{"type": "price_notice", "notice_id": "PN", "sent_date": "2026-10-01"}]}
    ours = {"PN": {"notice_id": "PN", "received_date": "2026-10-02"}}
    assert bp.respond_to_proposal(d, p, 1, PO, GRN, ours)["action"] == "withdraw"


def test_escalates_after_max_rounds():
    d = {"type": "quantity_mismatch", "claim_amount": 100}
    p = {"resolution": {"action": "none"}, "evidence": [{"type": "proof_of_delivery"}]}
    assert bp.respond_to_proposal(d, p, 3, PO, GRN)["action"] == "escalate"


def test_human_needed_above_limit():
    assert bp.needs_human(15000) and not bp.needs_human(3000)


# ---------------------------------------------------------------- supplier
def facts(price=12.0, shipped=100, pod=100, notices=None, others=None):
    invoice = {"invoice_number": "INV-1", "invoice_date": "2026-11-15",
               "lines": [{"sku": "A", "qty": 100, "unit_price": price}], "status": "disputed"}
    return {"invoice": invoice, "sales_order": {"order_date": "2026-10-20"}, "contract_prices": {"A": 10.0},
            "notices": {"A": notices or []},
            "shipments": [{"sku": "A", "qty_shipped": shipped, "pod_signed_qty": pod, "carrier": "X"}],
            "other_invoices": others or [invoice]}


def test_supplier_credits_billing_error():
    p = sp.propose({"type": "price_mismatch", "lines": []}, facts(), [], 1)
    assert p["resolution"] == {"action": "credit_note", "amount": 200}


def test_supplier_defends_notice_then_concedes():
    notice = [{"notice_id": "PN", "sku": "A", "new_price": 12.0, "sent_date": "2026-10-25", "effective_date": "2026-11-01"}]
    r1 = sp.propose({"type": "price_mismatch", "lines": []}, facts(notices=notice), [], 1)
    assert r1["reason_code"] == "price_notice_applies"
    r2 = sp.propose({"type": "price_mismatch", "lines": []}, facts(notices=notice),
                    [{"type": "po_terms", "po_date": "2026-10-20"}], 2)
    assert r2["resolution"]["amount"] == 200


def test_supplier_credits_unshipped_units():
    p = sp.propose({"type": "quantity_mismatch", "lines": []}, facts(price=10.0, shipped=90, pod=90), [], 1)
    assert p["resolution"] == {"action": "credit_note", "amount": 100}


def test_supplier_holds_on_pod():
    lines = [{"sku": "A", "invoiced_qty": 100, "received_qty": 90}]
    p = sp.propose({"type": "quantity_mismatch", "lines": lines}, facts(price=10.0), [], 1)
    assert p["reason_code"] == "pod_confirms_full_delivery"


def test_supplier_voids_duplicate():
    first = {"invoice_number": "INV-0", "invoice_date": "2026-11-01", "status": "accepted",
             "lines": [{"sku": "A", "qty": 100, "unit_price": 12.0}]}
    f = facts()
    f["other_invoices"] = [first, f["invoice"]]
    p = sp.propose({"type": "duplicate_invoice"}, f, [], 1)
    assert p["resolution"]["action"] == "void_invoice"


def test_billing_more_than_ordered_is_a_mismatch():
    """Regression, found by Hypothesis: 3 billed and 3 received on a PO for 1 used to be approved."""
    po = {**PO, "lines": [{"sku": "A", "qty": 1, "unit_price": 10.0}]}
    grn = {**GRN, "lines": [{"sku": "A", "qty_received": 3}]}
    m = bp.three_way_match(inv(qty=3), po, grn, [])
    assert m["status"] == "mismatch" and m["claim_amount"] == 20
