"""Supplier's billing and logistics system exposed as an MCP server (stdio).

    npx @modelcontextprotocol/inspector python -m supplier.billing_mcp_server
"""
from __future__ import annotations

import json
import os
from typing import Literal

from mcp.server.mcpserver import MCPServer

from common.store import connect, now, row, rows, serialized_tools
from supplier import db

mcp = MCPServer(
    "nova-billing",
    instructions="Nova Components billing: invoices, customer contracts, price notices, shipments, credit notes.",
)
conn = connect(os.environ.get("COMPANY_DB", db.DB_PATH))
tool = serialized_tools(mcp)  # every tool call runs alone on the shared connection


@tool
def get_invoice(invoice_number: str) -> dict:
    """Return one of our invoices with its lines and status."""
    inv = row(conn, "SELECT * FROM invoices WHERE invoice_number=?", invoice_number)
    if not inv:
        return {"found": False}
    inv["lines"] = json.loads(inv["lines"])
    return {"found": True, **inv}


@tool
def list_invoices_for_po(customer_po: str) -> list[dict]:
    """All of our invoices raised against a customer's PO (to spot duplicates)."""
    out = rows(conn, "SELECT * FROM invoices WHERE customer_po=? ORDER BY invoice_date", customer_po)
    for r in out:
        r["lines"] = json.loads(r["lines"])
    return out


@tool
def get_contract_price(customer: str, sku: str, on_date: str) -> dict:
    """Agreed contract price for a customer and SKU on a given date."""
    c = row(conn, "SELECT * FROM contracts WHERE customer=? AND sku=? AND valid_from<=? AND valid_to>=?",
            customer, sku, on_date, on_date)
    return {"found": bool(c), **(c or {})}


@tool
def get_price_notices(sku: str) -> list[dict]:
    """Price-change notices sent to customers for a SKU."""
    return rows(conn, "SELECT * FROM price_notices WHERE sku=? ORDER BY effective_date", sku)


@tool
def get_sales_order(customer_po: str) -> dict:
    """Our sales order for a customer PO, including the order date."""
    so = row(conn, "SELECT * FROM sales_orders WHERE customer_po=?", customer_po)
    return {"found": bool(so), **(so or {})}


@tool
def get_shipments(customer_po: str) -> list[dict]:
    """Shipments against a customer PO, with quantity shipped and proof-of-delivery (POD) quantity."""
    return rows(conn, "SELECT * FROM shipments WHERE customer_po=?", customer_po)


InvoiceStatus = Literal["draft", "sent", "accepted", "disputed", "adjusted", "voided", "settled"]


@tool
def set_invoice_status(invoice_number: str, status: InvoiceStatus, note: str = "") -> dict:
    """Update our invoice: draft | sent | accepted | disputed | adjusted | voided | settled."""
    conn.execute("UPDATE invoices SET status=?, note=COALESCE(NULLIF(?, ''), note) WHERE invoice_number=?",
                 (status, note, invoice_number))
    conn.commit()
    return {"ok": True}


@tool
def issue_credit_note(invoice_number: str, amount: float, reason: str) -> dict:
    """Issue a credit note against one of our invoices. Asking again for the same reason returns the same note."""
    existing = row(conn, "SELECT * FROM credit_notes WHERE invoice_number=? AND reason=?", invoice_number, reason)
    if existing:
        return {"cn_number": existing["cn_number"], "invoice_number": invoice_number, "amount": existing["amount"]}
    n = conn.execute("SELECT COUNT(*) FROM credit_notes").fetchone()[0]
    cn = f"CN-{7001 + n}"
    conn.execute("INSERT INTO credit_notes VALUES (?,?,?,?,?)", (cn, invoice_number, amount, reason, now()))
    conn.execute("UPDATE invoices SET status='adjusted' WHERE invoice_number=?", (invoice_number,))
    conn.commit()
    return {"cn_number": cn, "invoice_number": invoice_number, "amount": amount}


@tool
def void_invoice(invoice_number: str, reason: str) -> dict:
    """Cancel an invoice that should not have been raised."""
    conn.execute("UPDATE invoices SET status='voided', note=? WHERE invoice_number=?", (reason, invoice_number))
    conn.commit()
    return {"voided": True, "invoice_number": invoice_number}


@tool
def save_dispute(a2a_task_id: str, fields: dict) -> dict:
    """Create or update our record of a dispute the customer opened (keyed by the A2A task id)."""
    allowed = {"dispute_id", "invoice_number", "type", "status", "rounds", "opening", "last_proposal", "outcome"}
    data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items() if k in allowed}
    if not row(conn, "SELECT a2a_task_id FROM disputes WHERE a2a_task_id=?", a2a_task_id):
        conn.execute("INSERT INTO disputes (a2a_task_id, rounds, created_at, updated_at) VALUES (?,0,?,?)",
                     (a2a_task_id, now(), now()))
    for key, value in data.items():
        conn.execute(f"UPDATE disputes SET {key}=?, updated_at=? WHERE a2a_task_id=?", (value, now(), a2a_task_id))
    conn.commit()
    return get_dispute(a2a_task_id)


@tool
def get_dispute(a2a_task_id: str) -> dict:
    """Our record of a dispute, by A2A task id."""
    d = row(conn, "SELECT * FROM disputes WHERE a2a_task_id=?", a2a_task_id)
    if not d:
        return {"found": False}
    for key in ("opening", "last_proposal", "outcome"):
        if d.get(key):
            d[key] = json.loads(d[key])
    return {"found": True, **d}


if __name__ == "__main__":
    mcp.run()
