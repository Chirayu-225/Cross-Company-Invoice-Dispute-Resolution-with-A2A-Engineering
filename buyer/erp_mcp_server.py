"""Buyer's ERP exposed as an MCP server (stdio).

The buyer's agent reaches purchase orders, goods receipts and its invoice ledger ONLY through
these tools. Run it on its own to try it in MCP Inspector:

    npx @modelcontextprotocol/inspector python -m buyer.erp_mcp_server
"""
from __future__ import annotations

import json
import os
from typing import Literal

from mcp.server.mcpserver import MCPServer

from buyer import db
from common.store import connect, now, row, rows, serialized_tools

mcp = MCPServer(
    "acme-erp",
    instructions="Acme Retail ERP: purchase orders, goods receipts (GRN), supplier invoices and disputes.",
)
conn = connect(os.environ.get("COMPANY_DB", db.DB_PATH))
tool = serialized_tools(mcp)  # every tool call runs alone on the shared connection


InvoiceStatus = Literal["received", "matched", "on_hold", "disputed", "approved_for_payment", "rejected_duplicate"]


def _invoice(r: dict | None) -> dict | None:
    if r:
        r["lines"] = json.loads(r["lines"] or "[]")
        r["match_result"] = json.loads(r["match_result"]) if r.get("match_result") else None
        r["decision"] = json.loads(r["decision"]) if r.get("decision") else None
    return r


def _content_key(po_number: str, lines: list[dict], total: float) -> str:
    """What makes two submissions 'the same invoice': PO, lines and total (not descriptions)."""
    key_lines = sorted((l["sku"], int(l["qty"]), round(float(l["unit_price"]), 2)) for l in lines)
    return json.dumps([po_number, key_lines, round(float(total), 2)])


@tool
def get_purchase_order(po_number: str) -> dict:
    """Return a purchase order with its lines, date and commercial terms."""
    po = row(conn, "SELECT * FROM purchase_orders WHERE po_number=?", po_number)
    if not po:
        return {"found": False, "po_number": po_number}
    po["lines"] = rows(conn, "SELECT sku, description, qty, unit_price FROM po_lines WHERE po_number=?", po_number)
    return {"found": True, **po}


@tool
def get_goods_receipt(po_number: str) -> dict:
    """Return what the warehouse actually received against a purchase order."""
    grn = row(conn, "SELECT * FROM goods_receipts WHERE po_number=?", po_number)
    if not grn:
        return {"found": False, "po_number": po_number}
    grn["lines"] = rows(conn, "SELECT sku, qty_received FROM grn_lines WHERE grn_number=?", grn["grn_number"])
    return {"found": True, **grn}


@tool
def find_invoices_for_po(po_number: str) -> list[dict]:
    """List invoices already booked against a purchase order (used for duplicate checks)."""
    found = rows(conn, "SELECT * FROM invoices WHERE po_number=? ORDER BY received_at", po_number)
    return [inv for inv in (_invoice(r) for r in found) if inv]


@tool
def record_invoice(invoice_number: str, supplier: str, po_number: str, invoice_date: str,
                   lines: list[dict], total: float, trace_id: str = "") -> dict:
    """Book an incoming supplier invoice with status 'received'. The invoice number is the idempotency key:
    a second submission is not booked again; the answer says whether its content is the same and returns
    the decision already made, if any."""
    existing = _invoice(row(conn, "SELECT * FROM invoices WHERE invoice_number=?", invoice_number))
    if existing:
        same = _content_key(existing["po_number"], existing["lines"], existing["total"]) == \
            _content_key(po_number, lines, total)
        return {"recorded": False, "reason": "invoice number already booked", "same_content": same,
                "status": existing["status"], "decision": existing["decision"]}
    conn.execute(
        "INSERT INTO invoices (invoice_number, supplier, po_number, invoice_date, lines, total, status, received_at,"
        " trace_id) VALUES (?,?,?,?,?,?,?,?,?)",
        (invoice_number, supplier, po_number, invoice_date, json.dumps(lines), total, "received", now(), trace_id),
    )
    conn.commit()
    return {"recorded": True}


@tool
def save_invoice_decision(invoice_number: str, decision: dict) -> dict:
    """Store the answer given to the supplier for an invoice, so a repeated submission gets the same answer."""
    conn.execute("UPDATE invoices SET decision=? WHERE invoice_number=?", (json.dumps(decision), invoice_number))
    conn.commit()
    return {"ok": True}


@tool
def get_price_notice_received(notice_id: str) -> dict:
    """A supplier price notice as our procurement desk logged it, with the date it reached us."""
    n = row(conn, "SELECT * FROM price_notices_received WHERE notice_id=?", notice_id)
    return {"found": True, **n} if n else {"found": False, "notice_id": notice_id}


@tool
def get_dispute_for_invoice(invoice_number: str) -> dict:
    """The most recent dispute opened on an invoice, if any."""
    d = row(conn, "SELECT dispute_id FROM disputes WHERE invoice_number=? ORDER BY created_at DESC LIMIT 1",
            invoice_number)
    return get_dispute(d["dispute_id"]) if d else {"found": False}


@tool
def set_invoice_status(invoice_number: str, status: InvoiceStatus, note: str = "",
                       match_result: dict | None = None) -> dict:
    """Update an invoice: received | matched | on_hold | disputed | approved_for_payment | rejected_duplicate."""
    if match_result is not None:
        conn.execute("UPDATE invoices SET match_result=? WHERE invoice_number=?", (json.dumps(match_result), invoice_number))
    conn.execute("UPDATE invoices SET status=?, note=? WHERE invoice_number=?", (status, note, invoice_number))
    conn.commit()
    return {"ok": True, "invoice_number": invoice_number, "status": status}


DISPUTE_STATUSES = {"open", "negotiating", "pending_approval", "resolved", "withdrawn", "escalated",
                    "rejected_by_approver", "supplier_unreachable"}


@tool
def upsert_dispute(dispute_id: str, fields: dict) -> dict:
    """Create or update a dispute record (status, rounds, A2A task id, proposals, outcome)."""
    if "status" in fields and fields["status"] not in DISPUTE_STATUSES:
        raise ValueError(f"unknown dispute status {fields['status']!r}")
    allowed = {"invoice_number", "type", "status", "claim_amount", "agreed_amount", "rounds", "a2a_task_id",
               "a2a_context_id", "last_proposal", "outcome", "approver_summary", "pending_message"}
    data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items() if k in allowed}
    if not row(conn, "SELECT dispute_id FROM disputes WHERE dispute_id=?", dispute_id):
        conn.execute("INSERT INTO disputes (dispute_id, created_at, updated_at) VALUES (?,?,?)", (dispute_id, now(), now()))
    for key, value in data.items():
        conn.execute(f"UPDATE disputes SET {key}=?, updated_at=? WHERE dispute_id=?", (value, now(), dispute_id))
    conn.commit()
    return get_dispute(dispute_id)


@tool
def get_dispute(dispute_id: str) -> dict:
    """Return one dispute record."""
    d = row(conn, "SELECT * FROM disputes WHERE dispute_id=?", dispute_id)
    if not d:
        return {"found": False}
    for key in ("last_proposal", "outcome", "pending_message"):
        if d.get(key):
            d[key] = json.loads(d[key])
    return {"found": True, **d}


@mcp.resource("erp://approval-policy")
def approval_policy() -> str:
    """The buyer's approval policy, readable by any MCP client."""
    from common import config
    return (f"Credits or adjustments up to INR {config.AUTO_APPROVE_LIMIT:,.0f} are approved by the agent. "
            f"Above that a person must approve. Disputes escalate after {config.MAX_ROUNDS} rounds.")


if __name__ == "__main__":
    mcp.run()
