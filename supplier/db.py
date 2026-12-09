"""Supplier company (Nova Components Ltd): its own billing and logistics database.
The buyer can never read this."""
from __future__ import annotations

import json

from common import config
from common.store import connect, table_exists

DB_PATH = config.company_db("supplier")  # SQLite file, or a Postgres URL when DB_URL is set
TASK_DB = str(config.DATA_DIR / "supplier_a2a_tasks.db")
COMPANY = "Nova Components Ltd"
CUSTOMER = "Acme Retail Pvt Ltd"

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (customer TEXT, sku TEXT, unit_price DOUBLE PRECISION, valid_from TEXT, valid_to TEXT);
CREATE TABLE IF NOT EXISTS price_notices (
  notice_id TEXT PRIMARY KEY, sku TEXT, new_price DOUBLE PRECISION, sent_date TEXT, effective_date TEXT
);
CREATE TABLE IF NOT EXISTS sales_orders (so_number TEXT PRIMARY KEY, customer TEXT, customer_po TEXT, order_date TEXT);
CREATE TABLE IF NOT EXISTS shipments (
  shipment_id TEXT PRIMARY KEY, customer_po TEXT, sku TEXT, qty_shipped INTEGER, ship_date TEXT,
  pod_signed_qty INTEGER, carrier TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS invoices (
  invoice_number TEXT PRIMARY KEY, customer TEXT, customer_po TEXT, invoice_date TEXT,
  lines TEXT, total DOUBLE PRECISION, status TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS credit_notes (
  cn_number TEXT PRIMARY KEY, invoice_number TEXT, amount DOUBLE PRECISION, reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS disputes (
  a2a_task_id TEXT PRIMARY KEY, dispute_id TEXT, invoice_number TEXT, type TEXT, status TEXT,
  rounds INTEGER, opening TEXT, last_proposal TEXT, outcome TEXT, created_at TEXT, updated_at TEXT
);
"""


def _line(sku, desc, qty, price):
    return {"sku": sku, "description": desc, "qty": qty, "unit_price": price}


# The six demo invoices. Each one triggers a different path on the buyer's side.
SEED_INVOICES = [
    # invoice, po, date, lines, scenario note (for people only; the agents never read this)
    ("INV-1001", "PO-5001", "2026-11-12", [_line("SKU-100", "Steel mounting bracket", 200, 500.0)],
     "Clean invoice: matches PO and receipt."),
    ("INV-1002", "PO-5002", "2026-11-14", [_line("SKU-200", "Concealed door hinge", 150, 320.0)],
     "Billing error: list price used instead of contract price."),
    ("INV-1003", "PO-5003", "2026-11-15", [_line("SKU-300", "Motor housing (cast)", 600, 1225.0)],
     "Price increase applied to a PO placed before the notice. Credit is above the auto-approve limit."),
    ("INV-1004", "PO-5004", "2026-11-16", [_line("SKU-400", "Cable assembly 2m", 100, 450.0)],
     "Short delivery: only 90 shipped, 10 backordered, but 100 invoiced."),
    ("INV-1005", "PO-5001", "2026-11-20", [_line("SKU-100", "Steel mounting bracket", 200, 500.0)],
     "Duplicate of INV-1001 raised by mistake."),
    ("INV-1006", "PO-5006", "2026-11-18", [_line("SKU-500", "Control panel unit", 50, 2000.0)],
     "Buyer says 45 received; carrier proof of delivery says 50. Agents cannot agree."),
    ("INV-1007", "PO-5007", "2026-11-21", [_line("SKU-100", "Steel mounting bracket", 100, 510.0)],
     "Small billing error. Use it with 'Simulate supplier outage' to see retries and escalation."),
]


def reset() -> None:
    conn = connect(DB_PATH)
    for t in ("contracts", "price_notices", "sales_orders", "shipments", "invoices", "credit_notes", "disputes", "audit"):
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.executescript(SCHEMA)
    for sku, price in (("SKU-100", 500.0), ("SKU-200", 300.0), ("SKU-300", 1200.0), ("SKU-400", 450.0), ("SKU-500", 2000.0)):
        conn.execute("INSERT INTO contracts VALUES (?,?,?,?,?)", (CUSTOMER, sku, price, "2026-01-01", "2026-12-31"))
    conn.execute("INSERT INTO price_notices VALUES (?,?,?,?,?)", ("PN-07", "SKU-300", 1225.0, "2026-10-25", "2026-11-01"))
    for so, po, date in (("SO-801", "PO-5001", "2026-11-02"), ("SO-802", "PO-5002", "2026-11-05"),
                         ("SO-803", "PO-5003", "2026-10-20"), ("SO-804", "PO-5004", "2026-11-08"),
                         ("SO-806", "PO-5006", "2026-11-10"), ("SO-807", "PO-5007", "2026-11-12")):
        conn.execute("INSERT INTO sales_orders VALUES (?,?,?,?)", (so, CUSTOMER, po, date))
    shipments = [
        ("SH-9001", "PO-5001", "SKU-100", 200, "2026-11-10", 200, "BlueDart", ""),
        ("SH-9002", "PO-5002", "SKU-200", 150, "2026-11-12", 150, "BlueDart", ""),
        ("SH-9003", "PO-5003", "SKU-300", 600, "2026-11-10", 600, "Delhivery", ""),
        ("SH-9004", "PO-5004", "SKU-400", 90, "2026-11-14", 90, "Delhivery", "10 units backordered"),
        ("SH-9006", "PO-5006", "SKU-500", 50, "2026-11-16", 50, "VRL Logistics", "POD signed by receiver for 50"),
        ("SH-9007", "PO-5007", "SKU-100", 100, "2026-11-18", 100, "BlueDart", ""),
    ]
    conn.executemany("INSERT INTO shipments VALUES (?,?,?,?,?,?,?,?)", shipments)
    for inv, po, date, lines, note in SEED_INVOICES:
        total = sum(l["qty"] * l["unit_price"] for l in lines)
        conn.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?)",
                     (inv, CUSTOMER, po, date, json.dumps(lines), total, "draft", note))
    conn.commit()
    conn.close()


def ensure() -> None:
    conn = connect(DB_PATH)
    exists = table_exists(conn, "invoices")
    conn.close()
    if not exists:
        reset()
