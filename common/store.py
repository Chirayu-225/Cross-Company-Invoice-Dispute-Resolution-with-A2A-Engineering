"""Small SQLite helpers shared by both companies (each company has its own database file)."""
from __future__ import annotations

import functools
import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from common import obs


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rows(conn: sqlite3.Connection, sql: str, *args: Any) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def row(conn: sqlite3.Connection, sql: str, *args: Any) -> dict | None:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def serialized_tools(mcp) -> Callable:
    """Decorator factory for MCP tools that share one SQLite connection.

    The MCP server may run several tool calls at once (one per invoice in flight). A sqlite3 connection
    is not safe to use from several threads at the same time: calls interleaved and returned broken rows
    (found by scripts/benchmark.py, pinned by tests/test_concurrency.py). One re-entrant lock per server
    makes every tool call run alone; re-entrant because some tools call other tools."""
    lock = threading.RLock()

    def tool(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            with lock:
                return fn(*args, **kwargs)
        return mcp.tool()(wrapped)
    return tool


GENESIS = "0" * 64

AUDIT_TABLE = """
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,      -- agent | mcp | a2a-in | a2a-out | human | llm
  event TEXT NOT NULL,
  detail TEXT NOT NULL,
  trace_id TEXT,
  prev_hash TEXT,
  hash TEXT
);
"""

# The application can only add rows. (Someone with direct write access to the file can still drop the
# triggers; the hash chain is what lets verify() detect that kind of edit afterwards.)
AUDIT_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit trail is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit trail is append-only'); END;
"""


def _canonical(ts: str, actor: str, event: str, detail: str, trace_id: str | None) -> bytes:
    return json.dumps([ts, actor, event, detail, trace_id], separators=(",", ":"), ensure_ascii=True).encode()


def chain_hash(prev_hash: str, ts: str, actor: str, event: str, detail: str, trace_id: str | None) -> str:
    """hash_n = sha256(hash_{n-1} || canonical row). Changing or removing any row breaks every hash after it."""
    return hashlib.sha256(prev_hash.encode() + _canonical(ts, actor, event, detail, trace_id)).hexdigest()


class Audit:
    """Append-only, hash-chained audit trail. Every A2A message, MCP tool call, decision and human
    click lands here, tagged with the trace id of the invoice it belongs to."""

    def __init__(self, db_path: str):
        self.conn = connect(db_path)
        self.lock = threading.Lock()
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """Create the table, or upgrade one made before the hash chain existed. Rows written before the
        upgrade were never protected; they are hashed now so the chain covers them from here on."""
        with self.lock:
            self.conn.executescript(AUDIT_TABLE)
            cols = [c[1] for c in self.conn.execute("PRAGMA table_info(audit)")]
            for col in ("trace_id", "prev_hash", "hash"):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE audit ADD COLUMN {col} TEXT")
            self.conn.execute("CREATE INDEX IF NOT EXISTS audit_trace ON audit(trace_id)")
            unhashed = self.conn.execute("SELECT COUNT(*) FROM audit WHERE hash IS NULL").fetchone()[0]
            if unhashed:
                self.conn.executescript("DROP TRIGGER IF EXISTS audit_no_update; DROP TRIGGER IF EXISTS audit_no_delete;")
                prev = GENESIS
                for r in self.conn.execute("SELECT * FROM audit ORDER BY id").fetchall():
                    if r["hash"] is None:
                        h = chain_hash(prev, r["ts"], r["actor"], r["event"], r["detail"], r["trace_id"])
                        self.conn.execute("UPDATE audit SET prev_hash=?, hash=? WHERE id=?", (prev, h, r["id"]))
                        prev = h
                    else:
                        prev = r["hash"]
            self.conn.executescript(AUDIT_TRIGGERS)
            self.conn.commit()

    def __call__(self, actor: str, event: str, detail: dict | None = None) -> None:
        ts, body, tid = now(), json.dumps(detail or {}, default=str), obs.trace_id()
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")  # also serialises writers in other processes
            try:
                last = self.conn.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
                prev = last["hash"] if last and last["hash"] else GENESIS
                self.conn.execute(
                    "INSERT INTO audit (ts, actor, event, detail, trace_id, prev_hash, hash) VALUES (?,?,?,?,?,?,?)",
                    (ts, actor, event, body, tid, prev, chain_hash(prev, ts, actor, event, body, tid)),
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def recent(self, limit: int = 200) -> list[dict]:
        out = rows(self.conn, "SELECT id, ts, actor, event, detail, trace_id FROM audit ORDER BY id DESC LIMIT ?", limit)
        for r in out:
            r["detail"] = json.loads(r["detail"])
        return out

    def for_trace(self, trace_id: str) -> list[dict]:
        out = rows(self.conn, "SELECT id, ts, actor, event, detail, trace_id FROM audit WHERE trace_id=? ORDER BY id",
                   trace_id)
        for r in out:
            r["detail"] = json.loads(r["detail"])
        return out

    def verify(self) -> dict:
        """Recompute the chain. Reports the first row whose content or link does not match."""
        prev, n = GENESIS, 0
        for r in self.conn.execute("SELECT * FROM audit ORDER BY id"):
            n += 1
            expected = chain_hash(prev, r["ts"], r["actor"], r["event"], r["detail"], r["trace_id"])
            if r["prev_hash"] != prev or r["hash"] != expected:
                return {"ok": False, "rows": n, "first_bad_id": r["id"], "head_hash": prev}
            prev = r["hash"]
        return {"ok": True, "rows": n, "first_bad_id": None, "head_hash": prev}
