"""Property tests: Hypothesis generates thousands of invoices, POs, receipts and proposals and checks
rules that must hold for ALL of them, not just the hand-picked examples in test_policies.py."""
from hypothesis import given, settings
from hypothesis import strategies as st

from buyer import policy as bp
from common import config
from supplier import policy as sp

SKUS = st.sampled_from(["A", "B", "C"])
QTY = st.integers(min_value=1, max_value=1000)
PRICE = st.integers(min_value=1, max_value=5000).map(float)


@st.composite
def scenario(draw):
    """A PO, a goods receipt and an invoice that may disagree with both in any way."""
    skus = draw(st.lists(SKUS, min_size=1, max_size=3, unique=True))
    po_lines = [{"sku": s, "qty": draw(QTY), "unit_price": draw(PRICE)} for s in skus]
    po = {"found": True, "po_number": "PO-1", "po_date": "2026-10-20", "terms": "firm", "lines": po_lines}
    grn = {"found": draw(st.booleans()), "grn_number": "GRN-1", "received_date": "2026-11-01",
           "lines": [{"sku": s, "qty_received": draw(st.integers(0, 1200))} for s in skus]}
    inv_skus = draw(st.lists(st.sampled_from(skus + ["Z"]), min_size=1, max_size=3, unique=True))
    lines = [{"sku": s, "qty": draw(QTY), "unit_price": draw(PRICE)} for s in inv_skus]
    invoice = {"invoice_number": "INV-1", "po_number": "PO-1", "invoice_date": "2026-11-15", "lines": lines,
               "total": sum(l["qty"] * l["unit_price"] for l in lines)}
    return invoice, po, grn


def owed(invoice, po, grn):
    """What the buyer really owes: each line at the PO price, for no more than was ordered and received."""
    po_lines = {l["sku"]: l for l in po["lines"]}
    received = {l["sku"]: l["qty_received"] for l in grn["lines"]} if grn["found"] else {}
    total = 0.0
    for il in invoice["lines"]:
        pl = po_lines.get(il["sku"])
        if pl:
            total += min(il["qty"], received.get(il["sku"], 0), pl["qty"]) * min(il["unit_price"], pl["unit_price"])
    return total


@settings(max_examples=2000, deadline=None)
@given(scenario())
def test_claim_is_never_negative_and_never_above_the_invoice(s):
    invoice, po, grn = s
    m = bp.three_way_match(invoice, po, grn, [])
    assert 0 <= m["claim_amount"] <= invoice["total"] + 0.01


@settings(max_examples=2000, deadline=None)
@given(scenario())
def test_a_match_means_nothing_is_overbilled(s):
    """If the buyer approves an invoice for payment, it must not be paying for anything it did not
    order, did not receive, or at a price above the PO (beyond the rounding tolerance)."""
    invoice, po, grn = s
    m = bp.three_way_match(invoice, po, grn, [])
    if m["status"] == "match":
        tolerance = config.PRICE_TOLERANCE * sum(l["qty"] for l in invoice["lines"])
        assert invoice["total"] <= owed(invoice, po, grn) + tolerance + 0.01


@settings(max_examples=500, deadline=None)
@given(scenario())
def test_matching_is_deterministic(s):
    invoice, po, grn = s
    assert bp.three_way_match(invoice, po, grn, []) == bp.three_way_match(invoice, po, grn, [])


PROPOSALS = st.fixed_dictionaries({
    "resolution": st.fixed_dictionaries({
        "action": st.sampled_from(["credit_note", "void_invoice", "none"]),
        "amount": st.floats(min_value=0, max_value=1e6, allow_nan=False)}),
    "evidence": st.lists(st.fixed_dictionaries({
        "type": st.sampled_from(["price_notice", "proof_of_delivery", "contract_price"]),
        "notice_id": st.sampled_from(["PN-1", "PN-2"]),
        "sent_date": st.sampled_from(["2026-01-01", "2026-12-31"])}), max_size=3),
})


@settings(max_examples=2000, deadline=None)
@given(PROPOSALS, st.floats(min_value=1, max_value=1e6, allow_nan=False), st.integers(1, 6),
       st.sampled_from(["price_mismatch", "quantity_mismatch", "duplicate_invoice"]))
def test_buyer_never_accepts_less_than_its_claim_and_respects_the_round_limit(proposal, claim, rounds, kind):
    po = {"po_number": "PO-1", "po_date": "2026-06-01", "terms": "firm"}
    d = bp.respond_to_proposal({"type": kind, "claim_amount": claim}, proposal, rounds, po, {"found": False})
    assert d["action"] in {"accept", "counter", "withdraw", "escalate"}
    if d["action"] == "accept" and proposal["resolution"]["action"] == "credit_note":
        assert d["amount"] >= claim - config.PRICE_TOLERANCE
    if rounds >= config.MAX_ROUNDS:
        assert d["action"] != "counter"
    # Only the buyer's own record of a notice can make it give up its claim, and none is given here.
    assert d["action"] != "withdraw"


@settings(max_examples=2000, deadline=None)
@given(st.integers(1, 1000), PRICE, PRICE, st.integers(0, 1000), st.integers(0, 1000))
def test_supplier_credit_is_never_negative_or_above_the_invoice(qty, price, contract, shipped, pod):
    invoice = {"invoice_number": "INV-1", "invoice_date": "2026-11-15",
               "lines": [{"sku": "A", "qty": qty, "unit_price": price}]}
    facts = {"invoice": invoice, "sales_order": {"order_date": "2026-10-20"}, "contract_prices": {"A": contract},
             "notices": {"A": []}, "other_invoices": [invoice],
             "shipments": [{"sku": "A", "qty_shipped": shipped, "pod_signed_qty": pod, "carrier": "X"}]}
    p = sp.propose({"type": "price_and_quantity", "lines": []}, facts, [], 1)
    amount = p["resolution"]["amount"]
    assert 0 <= amount <= qty * price + 0.01
    assert (amount > 0) == (p["resolution"]["action"] == "credit_note")
