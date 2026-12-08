"""Run the supplier company's agent:  python -m supplier.main

  Agent Card (public):   http://127.0.0.1:8002/.well-known/agent-card.json
  A2A endpoint:          http://127.0.0.1:8002/a2a   (needs the X-Partner-Key header)
  Internal ops (UI):     http://127.0.0.1:8002/ops/...
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from common import a2a_kit, config, llm
from common.store import AUDIT_SCHEMA, connect, rows
from supplier import db
from supplier.agent import SKILLS, Supplier, SupplierExecutor

logging.basicConfig(level=logging.INFO, format="%(asctime)s supplier %(levelname)s %(message)s")
for noisy in ("httpx", "a2a", "mcp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
supplier = Supplier()

card = a2a_kit.build_card(
    name="Nova Components - Accounts Receivable Agent",
    description="Investigates and settles invoice disputes raised by Nova Components' customers.",
    org=db.COMPANY, base_url=config.SUPPLIER_URL, skills=SKILLS,
)


async def state(_: Request) -> JSONResponse:
    conn = connect(db.DB_PATH)
    invoices = rows(conn, "SELECT * FROM invoices ORDER BY invoice_number")
    credit_notes = rows(conn, "SELECT * FROM credit_notes ORDER BY cn_number")
    disputes = rows(conn, "SELECT * FROM disputes ORDER BY created_at")
    conn.close()
    for i in invoices:
        i["lines"] = json.loads(i["lines"])
    for d in disputes:
        for k in ("opening", "last_proposal", "outcome"):
            d[k] = json.loads(d[k]) if d[k] else None
    return JSONResponse({
        "company": db.COMPANY, "invoices": invoices, "credit_notes": credit_notes, "disputes": disputes,
        "audit": supplier.audit.recent(), "offline": supplier.offline, "llm": llm.providers() or ["template"],
        "mcp_tools": supplier.billing.tool_names,
    })


async def send_invoice(request: Request) -> JSONResponse:
    number = request.path_params["invoice_number"]
    supplier.audit("human", f"billing clerk sent {number}", {})
    return JSONResponse(await supplier.send_invoice(number))


async def set_offline(request: Request) -> JSONResponse:
    supplier.offline = bool((await _body(request)).get("on", False))
    supplier.audit("human", f"simulated outage {'ON' if supplier.offline else 'OFF'}", {})
    return JSONResponse({"offline": supplier.offline})


async def reset(_: Request) -> JSONResponse:
    db.reset()
    supplier.audit.conn.executescript(AUDIT_SCHEMA)
    supplier.offline = False
    return JSONResponse({"reset": True})


async def _body(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


@asynccontextmanager
async def lifespan(_app):
    await supplier.billing.start()
    supplier.audit("agent", "supplier agent started", {"mcp_tools": supplier.billing.tool_names,
                                                       "llm": llm.providers()})
    yield
    await supplier.billing.stop()


app = a2a_kit.build_app(
    card=card, executor=SupplierExecutor(supplier), task_db=db.TASK_DB, partner_key=config.SUPPLIER_PARTNER_KEY,
    offline=lambda: supplier.offline, audit=supplier.audit, lifespan=lifespan,
    extra_routes=[
        Route("/ops/state", state),
        Route("/ops/invoices/{invoice_number}/send", send_invoice, methods=["POST"]),
        Route("/ops/offline", set_offline, methods=["POST"]),
        Route("/ops/reset", reset, methods=["POST"]),
    ],
)

if __name__ == "__main__":
    uvicorn.run(app, host=config.SUPPLIER_HOST, port=config.SUPPLIER_PORT, log_level="warning")
