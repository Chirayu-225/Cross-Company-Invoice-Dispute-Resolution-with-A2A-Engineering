"""Supplier's rules for answering a dispute. Pure functions, no I/O, no LLM decisions.

Only the supplier's OWN records decide. What the buyer sends (PO dates, quantities received) can
prompt a second look at those records, but its values are never taken as fact.
"""
from __future__ import annotations


def propose(dispute: dict, facts: dict, buyer_evidence: list[dict], round_no: int) -> dict:
    """Build the supplier's proposal for this round.

    dispute: what the buyer sent (type, invoice_number, lines, claim_amount).
    facts:   what the supplier found in its own systems via MCP
             (invoice, sales_order, contract_prices, notices, shipments, other_invoices).
    buyer_evidence: evidence the buyer attached to a counter-offer (empty in round 1).
    """
    kind = dispute["type"]
    inv = facts["invoice"]

    if kind == "duplicate_invoice":
        for other in facts["other_invoices"]:
            if (other["invoice_number"] != inv["invoice_number"] and other["status"] != "voided"
                    and other["invoice_date"] <= inv["invoice_date"] and _same_lines(other["lines"], inv["lines"])):
                return _p(round_no, "accept", "void_invoice", 0.0, "duplicate_confirmed",
                          [{"type": "duplicate_of", "invoice_number": other["invoice_number"]}])
        return _p(round_no, "reject", "none", 0.0, "not_a_duplicate", [])

    credit, evidence, holds = 0.0, [], []
    # The buyer arguing "our PO came first" makes us re-check, against OUR sales order's date.
    buyer_cites_po_terms = any(e.get("type") == "po_terms" for e in buyer_evidence)
    order_date = facts["sales_order"].get("order_date") or ""

    for line in inv["lines"]:
        sku, qty, price = line["sku"], line["qty"], line["unit_price"]
        contract = facts["contract_prices"].get(sku)

        # Price part.
        if contract is not None and price > contract + 0.5:
            notice = next((n for n in facts["notices"].get(sku, [])
                           if n["effective_date"] <= inv["invoice_date"] and n["new_price"] == price), None)
            # No sales order on file means we cannot show the order predates the notice: keep the notice.
            po_before_notice = bool(notice and order_date and order_date < notice["sent_date"])
            if notice and not (buyer_cites_po_terms and po_before_notice):
                holds.append("price_notice_applies")
                evidence.append({"type": "price_notice", **{k: notice[k] for k in
                                 ("notice_id", "sku", "new_price", "sent_date", "effective_date")}})
            else:
                credit += (price - contract) * qty
                evidence.append({"type": "contract_price", "sku": sku, "contract_price": contract,
                                 "reason": "PO placed before price notice" if notice else "billing error"})

        # Quantity part.
        shipped = sum(s["qty_shipped"] for s in facts["shipments"] if s["sku"] == sku)
        pod = sum((s["pod_signed_qty"] or 0) for s in facts["shipments"] if s["sku"] == sku)
        claimed_short = any(l["sku"] == sku and l["invoiced_qty"] > l["received_qty"] for l in dispute.get("lines", []))
        if shipped < qty:
            credit += (qty - shipped) * min(price, contract or price)
            evidence.append({"type": "shipment", "sku": sku, "shipped": shipped, "invoiced": qty,
                             "note": "invoiced more than shipped"})
        elif claimed_short and pod >= qty:
            holds.append("pod_confirms_full_delivery")
            evidence.append({"type": "proof_of_delivery", "sku": sku, "pod_signed_qty": pod,
                             "carrier": facts["shipments"][0]["carrier"] if facts["shipments"] else "",
                             "suggestion": "raise a transit claim with the carrier"})

    if holds and credit == 0:
        return _p(round_no, "reject", "none", 0.0, holds[0], evidence)
    if credit > 0:
        return _p(round_no, "accept" if not holds else "partial", "credit_note", round(credit, 2),
                  "credit_offered", evidence)
    return _p(round_no, "reject", "none", 0.0, "invoice_correct", evidence)


def _p(round_no, position, action, amount, reason_code, evidence):
    return {"round": round_no, "position": position, "resolution": {"action": action, "amount": amount},
            "reason_code": reason_code, "evidence": evidence}


def _line_key(lines: list[dict]) -> list[tuple]:
    return sorted((l["sku"], l["qty"], round(l["unit_price"], 2)) for l in lines)


def _same_lines(a: list[dict], b: list[dict]) -> bool:
    return _line_key(a) == _line_key(b)
