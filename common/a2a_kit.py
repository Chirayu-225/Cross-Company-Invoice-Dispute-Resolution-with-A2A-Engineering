"""A2A plumbing shared by both companies: Agent Cards, the server app, partner-key checks and a client.

Spec: A2A 1.0 (a2a-sdk 1.x). Transport: JSON-RPC 2.0 over HTTP with Server-Sent Events streaming.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import DatabaseTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    APIKeySecurityScheme,
    GetTaskRequest,
    Role,
    SecurityRequirement,
    SecurityScheme,
    SendMessageRequest,
    StringList,
    TaskState,
)
from sqlalchemy.ext.asyncio import create_async_engine

log = logging.getLogger("a2a_kit")

A2A_PATH = "/a2a"
KEY_HEADER = "X-Partner-Key"
TERMINAL = {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"}


# ---------------------------------------------------------------- Agent Card
def build_card(*, name: str, description: str, org: str, base_url: str, skills: list[AgentSkill]) -> AgentCard:
    return AgentCard(
        name=name,
        description=description,
        version="1.0.0",
        provider=AgentProvider(organization=org, url=base_url),
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(protocol_binding="JSONRPC", url=base_url + A2A_PATH, protocol_version="1.0")
        ],
        security_schemes={
            "partnerKey": SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    name=KEY_HEADER, location="header",
                    description="Key issued to each trading partner during onboarding.",
                )
            )
        },
        security_requirements=[SecurityRequirement(schemes={"partnerKey": StringList(list=[])})],
        skills=skills,
    )


# ---------------------------------------------------------------- Server
class PartnerGate(BaseHTTPMiddleware):
    """Only a partner holding our key may call the A2A endpoint. The Agent Card stays public.
    `offline()` lets the demo simulate this agent being down (HTTP 503)."""

    def __init__(self, app, *, key: str, offline: Callable[[], bool], audit):
        super().__init__(app)
        self.key, self.offline, self.audit = key, offline, audit

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith(A2A_PATH):
            if self.offline():
                return JSONResponse({"error": "agent offline (simulated outage)"}, status_code=503)
            if request.headers.get(KEY_HEADER) != self.key:
                self.audit("a2a-in", "rejected call with missing or wrong partner key",
                           {"client": request.client.host if request.client else None})
                return JSONResponse({"error": "unknown partner"}, status_code=401)
        return await call_next(request)


def build_app(
    *, card: AgentCard, executor: AgentExecutor, task_db: str, partner_key: str,
    offline: Callable[[], bool], audit, extra_routes: list[Route], lifespan,
) -> Starlette:
    engine = create_async_engine(f"sqlite+aiosqlite:///{Path(task_db).as_posix()}")  # forward slashes work on Windows too
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=DatabaseTaskStore(engine),  # tasks survive a restart (not in-memory)
        agent_card=card,
    )
    routes = create_agent_card_routes(card) + create_jsonrpc_routes(handler, A2A_PATH) + extra_routes
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(PartnerGate, key=partner_key, offline=offline, audit=audit)
    return app


# ---------------------------------------------------------------- Client
@dataclass
class Reply:
    """Everything one A2A call produced, flattened for the agent's own logic."""
    task_id: str = ""
    context_id: str = ""
    state: str = ""
    status_notes: list[str] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)  # artifact name -> its data part

    @property
    def done(self) -> bool:
        return self.state in TERMINAL


async def fetch_card(base_url: str) -> AgentCard:
    async with httpx.AsyncClient(timeout=10) as h:
        return await A2ACardResolver(httpx_client=h, base_url=base_url).get_agent_card()


async def send(
    base_url: str, partner_key: str, data: dict, *, task_id: str | None = None,
    context_id: str | None = None, on_event: Callable[[str, Any], None] | None = None,
    retries: int = 3,
) -> Reply:
    """Send one JSON message to a partner agent and stream the reply.

    Discovery happens here: the card is fetched from /.well-known/agent-card.json and the client
    uses the interface it lists. Network errors are retried with backoff; after that the error
    is raised so the caller can escalate."""
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return await _send_once(base_url, partner_key, data, task_id, context_id, on_event)
        except Exception as exc:
            last = exc
            if on_event:
                on_event("retry", {"attempt": attempt, "final": attempt == retries, "error": str(exc)[:200]})
            if attempt < retries:
                await asyncio.sleep(0.5 * 2 ** (attempt - 1))
    raise ConnectionError(f"partner agent at {base_url} unreachable after {retries} attempts: {last}")


async def _send_once(base_url, partner_key, data, task_id, context_id, on_event) -> Reply:
    card = await fetch_card(base_url)
    http = httpx.AsyncClient(headers={KEY_HEADER: partner_key}, timeout=60)
    client = await create_client(agent=card, client_config=ClientConfig(streaming=True, httpx_client=http))
    reply = Reply(task_id=task_id or "", context_id=context_id or "")
    message = new_data_message(data, role=Role.ROLE_USER, task_id=task_id, context_id=context_id)
    try:
        async for chunk in client.send_message(SendMessageRequest(message=message)):
            kind = chunk.WhichOneof("payload")
            if kind == "task":
                reply.task_id, reply.context_id = chunk.task.id, chunk.task.context_id
                reply.state = TaskState.Name(chunk.task.status.state)
            elif kind == "status_update":
                su = chunk.status_update
                reply.task_id, reply.context_id = su.task_id, su.context_id
                reply.state = TaskState.Name(su.status.state)
                notes = get_text_parts(su.status.message.parts)
                reply.status_notes += notes
                if on_event:
                    on_event("status", {"state": reply.state, "note": " ".join(notes)})
            elif kind == "artifact_update":
                art = chunk.artifact_update.artifact
                parts = get_data_parts(art.parts)
                reply.artifacts[art.name] = parts[0] if parts else get_text_parts(art.parts)
                if on_event:
                    on_event("artifact", {"name": art.name, "data": reply.artifacts[art.name]})
            elif kind == "message":
                parts = get_data_parts(chunk.message.parts)
                reply.artifacts["message"] = parts[0] if parts else get_text_parts(chunk.message.parts)
    finally:
        await client.close()
        await http.aclose()
    return reply


async def fetch_task(base_url: str, partner_key: str, task_id: str) -> Reply:
    """Ask the partner where one of our tasks stands, without sending it a new message."""
    card = await fetch_card(base_url)
    http = httpx.AsyncClient(headers={KEY_HEADER: partner_key}, timeout=60)
    client = await create_client(agent=card, client_config=ClientConfig(streaming=True, httpx_client=http))
    try:
        task = await client.get_task(GetTaskRequest(id=task_id))
    finally:
        await client.close()
        await http.aclose()
    reply = Reply(task_id=task.id, context_id=task.context_id, state=TaskState.Name(task.status.state))
    for art in task.artifacts:
        parts = get_data_parts(art.parts)
        reply.artifacts[art.name] = parts[0] if parts else get_text_parts(art.parts)
    return reply


def first_data(parts) -> dict:
    found = get_data_parts(parts)
    return found[0] if found and isinstance(found[0], dict) else {}


def num(x: Any) -> Any:
    """google.protobuf.Value stores numbers as doubles; turn 4500.0 back into 4500."""
    if isinstance(x, float) and x.is_integer():
        return int(x)
    if isinstance(x, dict):
        return {k: num(v) for k, v in x.items()}
    if isinstance(x, list):
        return [num(v) for v in x]
    return x
