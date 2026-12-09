"""Run the buyer company's agent:  python -m buyer.main

  Agent Card (public):   http://127.0.0.1:8001/.well-known/agent-card.json
  A2A endpoint:          http://127.0.0.1:8001/a2a   (needs the X-Partner-Key header)
  Internal ops (UI):     http://127.0.0.1:8001/ops/...
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from buyer import db
from buyer.agent import SKILLS, Buyer, BuyerExecutor
from common import a2a_kit, config, llm, obs
from common.store import connect, rows

obs.setup_logging("buyer", config.LOG_FORMAT)
buyer = Buyer()

card = a2a_kit.build_card(
    name="Acme Retail - Accounts Payable Agent",
    description="Receives supplier invoices, runs three-way matching and negotiates disputes for Acme Retail.",
    org=db.COMPANY, base_url=config.BUYER_URL, skills=SKILLS,
)


async def state(_: Request) -> JSONResponse:
    conn = connect(db.DB_PATH)
    invoices = rows(conn, "SELECT * FROM invoices ORDER BY received_at")
    disputes = rows(conn, "SELECT * FROM disputes ORDER BY created_at")
    pos = rows(conn, "SELECT * FROM purchase_orders ORDER BY po_number")
    conn.close()
    for i in invoices:
        i["lines"] = json.loads(i["lines"] or "[]")
        i["match_result"] = json.loads(i["match_result"]) if i["match_result"] else None
        i["decision"] = json.loads(i["decision"]) if i.get("decision") else None
    for d in disputes:
        for k in ("last_proposal", "outcome", "pending_message"):
            d[k] = json.loads(d[k]) if d[k] else None
    return JSONResponse({
        "company": db.COMPANY, "invoices": invoices, "disputes": disputes, "purchase_orders": pos,
        "audit": buyer.audit.recent(), "offline": buyer.offline, "llm": llm.providers() or ["template"],
        "auto_approve_limit": config.AUTO_APPROVE_LIMIT, "max_rounds": config.MAX_ROUNDS,
        "mcp_tools": buyer.erp.tool_names, "demo_mode": config.DEMO_MODE,
    })


async def _decide(request: Request, action) -> dict | None:
    """approve / reject / retry. The person acting comes from their /ops token; a name in the body
    counts only in open local-demo mode, and is then recorded as unverified."""
    who, verified = a2a_kit.ops_identity(request, await _body(request))
    if not verified:
        buyer.audit("human", f"unverified approver name '{who}' (OPS_USERS not set)", {})
    return await action(request.path_params["dispute_id"], who)


async def approve(request: Request) -> JSONResponse:
    return _decided(await _decide(request, buyer.approve), "dispute is not waiting for approval")


async def reject(request: Request) -> JSONResponse:
    return _decided(await _decide(request, buyer.reject), "dispute is not waiting for approval")


async def retry(request: Request) -> JSONResponse:
    return _decided(await _decide(request, buyer.retry), "dispute has no saved message to retry")


def _decided(result: dict | None, conflict: str) -> JSONResponse:
    if result is None:
        return JSONResponse({"error": conflict}, status_code=409)
    # 202: the decision is saved but the supplier does not have it yet.
    return JSONResponse(result, status_code=202 if result["decision"] == "supplier_unreachable" else 200)


async def set_offline(request: Request) -> JSONResponse:
    buyer.offline = bool((await _body(request)).get("on", False))
    buyer.audit("human", f"simulated outage {'ON' if buyer.offline else 'OFF'}", {})
    return JSONResponse({"offline": buyer.offline})


async def reset(_: Request) -> JSONResponse:
    db.reset()
    buyer.audit.ensure_schema()
    buyer.offline = False
    return JSONResponse({"reset": True})


async def verify_audit(_: Request) -> JSONResponse:
    """Recompute the audit hash chain. Keep `head_hash` somewhere else to detect a rewritten tail later."""
    return JSONResponse(buyer.audit.verify())


async def trace(request: Request) -> JSONResponse:
    """Everything this company recorded for one invoice's trace id."""
    return JSONResponse({"company": db.COMPANY, "events": buyer.audit.for_trace(request.path_params["trace_id"])})


async def _body(request: Request) -> dict:
    try:
        return await request.json()
    except Exception:
        return {}


@asynccontextmanager
async def lifespan(_app):
    await buyer.erp.start()
    buyer.audit("agent", "buyer agent started", {"mcp_tools": buyer.erp.tool_names, "llm": llm.providers()})
    yield
    await buyer.erp.stop()


app = a2a_kit.build_app(
    card=card, executor=BuyerExecutor(buyer), task_db=db.TASK_DB, partner_key=config.BUYER_PARTNER_KEY,
    offline=lambda: buyer.offline, audit=buyer.audit, lifespan=lifespan,
    extra_routes=[
        Route("/ops/state", state),
        Route("/ops/disputes/{dispute_id}/approve", approve, methods=["POST"]),
        Route("/ops/disputes/{dispute_id}/reject", reject, methods=["POST"]),
        Route("/ops/disputes/{dispute_id}/retry", retry, methods=["POST"]),
        Route("/ops/offline", a2a_kit.demo_only(set_offline), methods=["POST"]),
        Route("/ops/reset", a2a_kit.demo_only(reset), methods=["POST"]),
        Route("/ops/audit/verify", verify_audit),
        Route("/ops/trace/{trace_id}", trace),
    ],
)

if __name__ == "__main__":
    config.check_startup(config.BUYER_HOST, config.BUYER_PARTNER_KEY, config.DEMO_BUYER_KEY)
    uvicorn.run(app, host=config.BUYER_HOST, port=config.BUYER_PORT, log_level="warning")
