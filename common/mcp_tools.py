"""A long-lived MCP client that an agent uses to reach its OWN company's systems.

Each company runs its MCP server as a child process over stdio. The agent never opens the
database directly for business data; it goes through these MCP tools, the same way it would
talk to a real ERP or billing system.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any

from mcp import Client, StdioServerParameters

from . import config


class MCPTools:
    def __init__(self, module: str, db_path: str, audit: Callable[[str, str, dict], None]):
        self.module = module
        self.db_path = db_path
        self.audit = audit
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self.tool_names: list[str] = []

    async def start(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(config.ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["COMPANY_DB"] = self.db_path
        params = StdioServerParameters(
            command=sys.executable, args=["-m", self.module], env=env, cwd=str(config.ROOT)
        )
        self._stack = AsyncExitStack()
        self._client = await self._stack.enter_async_context(Client(params))
        listing = await self._client.list_tools()
        self.tool_names = [t.name for t in listing.tools]

    async def stop(self) -> None:
        if self._stack:
            await self._stack.aclose()
            self._stack = None

    async def call(self, tool: str, **args: Any) -> Any:
        if self._client is None:
            raise RuntimeError("MCP client is not started")
        started = time.perf_counter()
        result = await self._client.call_tool(tool, args)
        ms = round((time.perf_counter() - started) * 1000)
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            self.audit("mcp", f"tool {tool} failed", {"args": args, "error": text, "ms": ms})
            raise RuntimeError(f"MCP tool {tool} failed: {text}")
        data = result.structured_content
        if data is None:
            text = "".join(getattr(c, "text", "") for c in result.content)
            data = json.loads(text) if text else None
        # FastMCP-style servers wrap non-dict returns as {"result": ...}
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        self.audit("mcp", f"tool {tool}", {"args": args, "ms": ms})
        return data
