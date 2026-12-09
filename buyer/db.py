"""Buyer company (Acme Retail Pvt Ltd): its own ERP database. The supplier can never read this."""
from __future__ import annotations

from common import config
from common.store import column_names, connect, table_exists

DB_PATH = config.company_db("buyer")  # SQLite file, or a Postgres URL when DB_URL is set
TASK_DB = str(config.DATA_DIR / "buyer_a2a_tasks.db")
COMPANY = "Acme Retail Pvt Ltd"
SUPPLIER = "Nova Components Ltd"

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_orders (
  po_number TEXT PRIMARY KEY, supplier TEXT, po_date TEXT, terms TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS po_lines (
  po_number TEXT, sku TEXT, description TEXT, qty INTEGER, unit_price DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS goods_receipts (
  grn_number TEXT PRIMARY KEY, po_number TEXT, received_date TEXT, remarks TEXT
);
CREATE TABLE IF NOT EXISTS grn_lines (grn_number TEXT, sku TEXT, qty_received INTEGER);
CREATE TABLE IF NOT EXISTS invoices (
  invoice_number TEXT PRIMARY KEY, supplier TEXT, po_number TEXT, invoice_date TEXT,
  lines TEXT, total DOUBLE PRECISION, status TEXT, received_at TEXT, match_result TEXT, note TEXT,
  decision TEXT, trace_id TEXT
);
-- Price-change notices as WE received them. The date that counts is the day a notice reached us,
-- never the "sent" date a supplier quotes in a dispute.
CREATE TABLE IF NOT EXISTS price_notices_received (
  notice_id TEXT PRIMARY KEY, supplier TEXT, sku TEXT, new_price DOUBLE PRECISION, received_date TEXT
);
CREATE TABLE IF NOT EXISTS disputes (
  dispute_id TEXT PRIMARY KEY, invoice_number TEXT, type TEXT, status TEXT,
  claim_amount DOUBLE PRECISION, agreed_amount DOUBLE PRECISION, rounds INTEGER DEFAULT 0,
  a2a_task_id TEXT, a2a_context_id TEXT, last_proposal TEXT, outcome TEXT,
  approver_summary TEXT, created_at TEXT, updated_at TEXT, pending_message TEXT
);
"""

# PN-07 was sent by the supplier on 2026-10-25 and logged by our procurement desk the next day.
SEED_NOTICES = [("PN-07", SUPPLIER, "SKU-300", 1225.0, "2026-10-26")]

PO_TERMS = "Clause 4.2: unit prices on this PO are firm for its full life; price notices apply to new POs only."

SEED_POS = [
    # po_number, po_date, [(sku, description, qty, unit_price)], [(sku, qty_received)], remarks
    ("PO-5001", "2026-11-02", [("SKU-100", "Steel mounting bracket", 200, 500.0)], [("SKU-100", 200)], ""),
    ("PO-5002", "2026-11-05", [("SKU-200", "Concealed door hinge", 150, 300.0)], [("SKU-200", 150)], ""),
    ("PO-5003", "2026-10-20", [("SKU-300", "Motor housing (cast)", 600, 1200.0)], [("SKU-300", 600)], ""),
    ("PO-5004", "2026-11-08", [("SKU-400", "Cable assembly 2m", 100, 450.0)], [("SKU-400", 90)],
     "10 units not received"),
    ("PO-5006", "2026-11-10", [("SKU-500", "Control panel unit", 50, 2000.0)], [("SKU-500", 45)],
     "5 cartons missing at unloading; noted on GRN"),
    ("PO-5007", "2026-11-12", [("SKU-100", "Steel mounting bracket", 100, 500.0)], [("SKU-100", 100)], ""),
]


def reset() -> None:
    conn = connect(DB_PATH)
    conn.executescript(
        "DROP TABLE IF EXISTS purchase_orders; DROP TABLE IF EXISTS po_lines; DROP TABLE IF EXISTS goods_receipts;"
        "DROP TABLE IF EXISTS grn_lines; DROP TABLE IF EXISTS invoices; DROP TABLE IF EXISTS disputes;"
        "DROP TABLE IF EXISTS price_notices_received; DROP TABLE IF EXISTS audit;"
    )
    conn.executescript(SCHEMA)
    for po, date, lines, received, remarks in SEED_POS:
        conn.execute("INSERT INTO purchase_orders VALUES (?,?,?,?,?)", (po, SUPPLIER, date, PO_TERMS, "open"))
        for sku, desc, qty, price in lines:
            conn.execute("INSERT INTO po_lines VALUES (?,?,?,?,?)", (po, sku, desc, qty, price))
        grn = "GRN-" + po.split("-")[1]
        conn.execute("INSERT INTO goods_receipts VALUES (?,?,?,?)", (grn, po, date, remarks))
        for sku, qty in received:
            conn.execute("INSERT INTO grn_lines VALUES (?,?,?)", (grn, sku, qty))
    conn.executemany("INSERT INTO price_notices_received VALUES (?,?,?,?,?)", SEED_NOTICES)
    conn.commit()
    conn.close()


def ensure() -> None:
    conn = connect(DB_PATH)
    exists = table_exists(conn, "purchase_orders")
    if exists:  # upgrade databases made by earlier versions
        if "pending_message" not in column_names(conn, "disputes"):
            conn.execute("ALTER TABLE disputes ADD COLUMN pending_message TEXT")
        inv_cols = column_names(conn, "invoices")
        for col in ("decision", "trace_id"):
            if col not in inv_cols:
                conn.execute(f"ALTER TABLE invoices ADD COLUMN {col} TEXT")
        if not table_exists(conn, "price_notices_received"):
            conn.executescript(SCHEMA)
            conn.executemany("INSERT INTO price_notices_received VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING", SEED_NOTICES)
        conn.commit()
    conn.close()
    if not exists:
        reset()
