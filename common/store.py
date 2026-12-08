"""Small SQLite helpers shared by both companies (each company has its own database file)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any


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


AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,      -- agent | mcp | a2a-in | a2a-out | human | llm
  event TEXT NOT NULL,
  detail TEXT NOT NULL
);
"""


class Audit:
    """Append-only audit trail. Every A2A message, MCP tool call, decision and human click lands here."""

    def __init__(self, db_path: str):
        self.conn = connect(db_path)
        self.conn.executescript(AUDIT_SCHEMA)

    def __call__(self, actor: str, event: str, detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit (ts, actor, event, detail) VALUES (?,?,?,?)",
            (now(), actor, event, json.dumps(detail or {}, default=str)),
        )
        self.conn.commit()

    def recent(self, limit: int = 200) -> list[dict]:
        out = rows(self.conn, "SELECT * FROM audit ORDER BY id DESC LIMIT ?", limit)
        for r in out:
            r["detail"] = json.loads(r["detail"])
        return out
