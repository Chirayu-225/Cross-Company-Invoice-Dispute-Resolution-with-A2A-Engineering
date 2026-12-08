"""Buyer's ERP exposed as an MCP server (stdio).

The buyer's agent reaches purchase orders, goods receipts and its invoice ledger ONLY through
these tools. Run it on its own to try it in MCP Inspector:

    npx @modelcontextprotocol/inspector python -m buyer.erp_mcp_server
"""
from __future__ import annotations

import json
import os

from mcp.server.mcpserver import MCPServer

from buyer import db
from common.store import connect, now, row, rows

mcp = MCPServer(
    "acme-erp",
    instructions="Acme Retail ERP: purchase orders, goods receipts (GRN), supplier invoices and disputes.",
)
conn = connect(os.environ.get("COMPANY_DB", db.DB_PATH))


def _invoice(r: dict | None) -> dict | None:
    if r:
        r["lines"] = json.loads(r["lines"] or "[]")
        r["match_result"] = json.loads(r["match_result"]) if r.get("match_result") else None
    return r


@mcp.tool()
def get_purchase_order(po_number: str) -> dict:
    """Return a purchase order with its lines, date and commercial terms."""
    po = row(conn, "SELECT * FROM purchase_orders WHERE po_number=?", po_number)
    if not po:
        return {"found": False, "po_number": po_number}
    po["lines"] = rows(conn, "SELECT sku, description, qty, unit_price FROM po_lines WHERE po_number=?", po_number)
    return {"found": True, **po}


@mcp.tool()
def get_goods_receipt(po_number: str) -> dict:
    """Return what the warehouse actually received against a purchase order."""
    grn = row(conn, "SELECT * FROM goods_receipts WHERE po_number=?", po_number)
    if not grn:
        return {"found": False, "po_number": po_number}
    grn["lines"] = rows(conn, "SELECT sku, qty_received FROM grn_lines WHERE grn_number=?", grn["grn_number"])
    return {"found": True, **grn}


@mcp.tool()
def find_invoices_for_po(po_number: str) -> list[dict]:
    """List invoices already booked against a purchase order (used for duplicate checks)."""
    return [_invoice(r) for r in rows(conn, "SELECT * FROM invoices WHERE po_number=? ORDER BY received_at", po_number)]


@mcp.tool()
def record_invoice(invoice_number: str, supplier: str, po_number: str, invoice_date: str,
                   lines: list[dict], total: float) -> dict:
    """Book an incoming supplier invoice into the ledger with status 'received'."""
    existing = row(conn, "SELECT invoice_number FROM invoices WHERE invoice_number=?", invoice_number)
    if existing:
        return {"recorded": False, "reason": "invoice number already booked"}
    conn.execute(
        "INSERT INTO invoices (invoice_number, supplier, po_number, invoice_date, lines, total, status, received_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (invoice_number, supplier, po_number, invoice_date, json.dumps(lines), total, "received", now()),
    )
    conn.commit()
    return {"recorded": True}


@mcp.tool()
def set_invoice_status(invoice_number: str, status: str, note: str = "", match_result: dict | None = None) -> dict:
    """Update an invoice: received | matched | on_hold | disputed | approved_for_payment | rejected_duplicate."""
    if match_result is not None:
        conn.execute("UPDATE invoices SET match_result=? WHERE invoice_number=?", (json.dumps(match_result), invoice_number))
    conn.execute("UPDATE invoices SET status=?, note=? WHERE invoice_number=?", (status, note, invoice_number))
    conn.commit()
    return {"ok": True, "invoice_number": invoice_number, "status": status}


@mcp.tool()
def upsert_dispute(dispute_id: str, fields: dict) -> dict:
    """Create or update a dispute record (status, rounds, A2A task id, proposals, outcome)."""
    allowed = {"invoice_number", "type", "status", "claim_amount", "agreed_amount", "rounds", "a2a_task_id",
               "a2a_context_id", "last_proposal", "outcome", "approver_summary", "pending_message"}
    data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items() if k in allowed}
    if not row(conn, "SELECT dispute_id FROM disputes WHERE dispute_id=?", dispute_id):
        conn.execute("INSERT INTO disputes (dispute_id, created_at, updated_at) VALUES (?,?,?)", (dispute_id, now(), now()))
    for key, value in data.items():
        conn.execute(f"UPDATE disputes SET {key}=?, updated_at=? WHERE dispute_id=?", (value, now(), dispute_id))
    conn.commit()
    return get_dispute(dispute_id)


@mcp.tool()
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
