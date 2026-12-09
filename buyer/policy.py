"""Buyer's rules: three-way match and how to answer a supplier proposal.

Pure functions, no I/O. Every decision the buyer agent makes comes from here, not from an LLM.
"""
from __future__ import annotations

from common import config


def three_way_match(invoice: dict, po: dict, grn: dict, earlier_invoices: list[dict]) -> dict:
    """Compare invoice vs purchase order vs goods receipt.

    Returns {"status": "match" | "mismatch" | "duplicate", "type", "issues", "lines", "claim_amount"}.
    claim_amount is how much the invoice is over what the buyer owes.
    """
    if not po.get("found"):
        return {"status": "mismatch", "type": "unknown_po", "issues": [f"No purchase order {invoice['po_number']}"],
                "lines": [], "claim_amount": invoice["total"]}

    for other in earlier_invoices:
        if other["invoice_number"] == invoice["invoice_number"]:
            continue
        if other["status"] == "rejected_duplicate":
            continue
        if _same_lines(other["lines"], invoice["lines"]):
            return {"status": "duplicate", "type": "duplicate_invoice",
                    "issues": [f"Same PO and lines as {other['invoice_number']} already booked"],
                    "duplicate_of": other["invoice_number"], "lines": [], "claim_amount": invoice["total"]}

    po_lines = {l["sku"]: l for l in po["lines"]}
    received = {l["sku"]: l["qty_received"] for l in grn.get("lines", [])} if grn.get("found") else {}
    issues, lines, claim = [], [], 0.0
    price_issue = qty_issue = False
    for il in invoice["lines"]:
        sku = il["sku"]
        pl = po_lines.get(sku)
        if not pl:
            issues.append(f"{sku} is not on the PO")
            claim += il["qty"] * il["unit_price"]
            continue
        got = received.get(sku, 0)
        owed = min(il["qty"], got, pl["qty"]) * pl["unit_price"]
        billed = il["qty"] * il["unit_price"]
        line = {"sku": sku, "po_qty": pl["qty"], "received_qty": got, "invoiced_qty": il["qty"],
                "po_price": pl["unit_price"], "invoiced_price": il["unit_price"], "over_by": round(billed - owed, 2)}
        lines.append(line)
        if il["unit_price"] - pl["unit_price"] > config.PRICE_TOLERANCE:
            price_issue = True
            issues.append(f"{sku}: billed INR {il['unit_price']:,.2f}/unit, PO says INR {pl['unit_price']:,.2f}")
        if il["qty"] > got:
            qty_issue = True
            issues.append(f"{sku}: billed {il['qty']} units, warehouse received {got}")
        if il["qty"] > pl["qty"]:  # found by tests/test_properties.py: over-delivery was billed and paid
            qty_issue = True
            issues.append(f"{sku}: billed {il['qty']} units, PO ordered {pl['qty']}")
        claim += max(0.0, billed - owed)

    if not issues:
        return {"status": "match", "type": None, "issues": [], "lines": lines, "claim_amount": 0.0}
    kind = "price_and_quantity" if price_issue and qty_issue else "price_mismatch" if price_issue else "quantity_mismatch"
    return {"status": "mismatch", "type": kind, "issues": issues, "lines": lines, "claim_amount": round(claim, 2)}


def _line_key(lines: list[dict]) -> list[tuple]:
    return sorted((l["sku"], l["qty"], round(l["unit_price"], 2)) for l in lines)


def _same_lines(a: list[dict], b: list[dict]) -> bool:
    return _line_key(a) == _line_key(b)


def needs_human(amount: float) -> bool:
    return amount > config.AUTO_APPROVE_LIMIT


def respond_to_proposal(dispute: dict, proposal: dict, rounds_done: int, po: dict, grn: dict,
                        notices_received: dict[str, dict] | None = None) -> dict:
    """Decide how to answer the supplier's latest proposal.

    Only facts from the buyer's OWN records decide. The supplier's evidence says which records to look at
    (for example a notice id), never what they contain: `notices_received` holds the price notices as the
    buyer logged them, keyed by notice id, and the date that counts is when a notice reached the buyer.

    Returns {"action": "accept" | "counter" | "withdraw" | "escalate", ...}.
    """
    claim = dispute["claim_amount"]
    res = proposal.get("resolution", {})
    can_counter = rounds_done < config.MAX_ROUNDS
    notices_received = notices_received or {}

    def counter_or_escalate(why: str, escalate_why: str) -> dict:
        if can_counter:
            return {"action": "counter", "why": why, "evidence": _our_evidence(po, grn), "requested_amount": claim}
        return {"action": "escalate", "why": escalate_why}

    if res.get("action") == "void_invoice" and dispute["type"] == "duplicate_invoice":
        return {"action": "accept", "amount": 0.0, "why": "Supplier voids the duplicate invoice."}

    if res.get("action") == "credit_note":
        amount = float(res.get("amount", 0))
        if amount >= claim - config.PRICE_TOLERANCE:
            return {"action": "accept", "amount": amount, "why": f"Credit of INR {amount:,.2f} covers the full claim."}
        return counter_or_escalate(f"Credit INR {amount:,.2f} is below the claim of INR {claim:,.2f}.",
                                   "Partial credit offered and no rounds left.")

    # Supplier rejected the claim. Check the evidence it points to against our own records.
    for ev in proposal.get("evidence", []):
        if ev.get("type") == "price_notice":
            nid = ev.get("notice_id")
            ours = notices_received.get(nid)
            po_date = po.get("po_date") or ""
            if not ours:
                return counter_or_escalate(
                    f"We have no record of receiving price notice {nid}. PO prices are firm.",
                    f"Supplier relies on price notice {nid}, which we have no record of receiving.")
            received = ours.get("received_date") or ""
            if not po_date or received > po_date:
                return counter_or_escalate(
                    f"Price notice {nid} reached us on {received}, after our PO date {po_date}. PO prices are firm.",
                    "Supplier keeps applying a price notice we received after the PO.")
            return {"action": "withdraw",
                    "why": f"Price notice {nid} reached us on {received}, before our PO of {po_date}; the price is valid."}

    return counter_or_escalate("Supplier rejected the claim; sending our receipt and PO evidence.",
                               f"No agreement after {rounds_done} rounds.")


def _our_evidence(po: dict, grn: dict) -> list[dict]:
    ev = [{"type": "po_terms", "po_number": po.get("po_number"), "po_date": po.get("po_date"), "terms": po.get("terms")}]
    if grn.get("found"):
        ev.append({"type": "goods_receipt", "grn_number": grn["grn_number"], "received_date": grn["received_date"],
                   "lines": grn["lines"], "remarks": grn.get("remarks", "")})
    return ev
