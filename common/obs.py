"""Logging and the trace id that follows one invoice across both companies.

A trace id is created when the supplier sends an invoice. It travels inside every A2A message about
that invoice (the `trace_id` field), each agent puts it in its log lines and audit rows, so one
search for it shows the whole story from both sides.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import uuid
from datetime import datetime, timezone

_trace: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
_VALID = re.compile(r"^[A-Za-z0-9\-]{1,64}$")


def new_trace_id() -> str:
    return uuid.uuid4().hex


def set_trace(trace_id: str | None) -> str:
    """Use the partner's trace id when it is well formed, otherwise start a new one. Returns the id in use."""
    tid = trace_id if isinstance(trace_id, str) and _VALID.match(trace_id) else new_trace_id()
    _trace.set(tid)
    return tid


def trace_id() -> str | None:
    return _trace.get()


class _TraceFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = trace_id() or "-"
        return True


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname, "service": self.service, "logger": record.name,
            "trace_id": getattr(record, "trace_id", "-"), "msg": record.getMessage(),
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def setup_logging(service: str, fmt: str = "text") -> None:
    handler = logging.StreamHandler()
    handler.addFilter(_TraceFilter())
    if fmt == "json":
        handler.setFormatter(JsonFormatter(service))
    else:
        handler.setFormatter(logging.Formatter(f"%(asctime)s {service} %(levelname)s [%(trace_id)s] %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "a2a", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
