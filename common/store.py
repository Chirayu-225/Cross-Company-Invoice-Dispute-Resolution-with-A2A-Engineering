"""Database helpers shared by both companies: SQLite (the default) or Postgres.

A company's database is named by a "target" string:
    /path/to/buyer.db                                   SQLite file
    postgresql://user@host:5432/dbname?schema=buyer     Postgres, one schema per company

`connect(target)` returns something that behaves like a `sqlite3.Connection` for the small part of its
API this project uses (`execute`, `executemany`, `executescript`, `commit`, `rollback`, `close`, rows that
work as `row["col"]`, `row[0]` and `dict(row)`), so the rest of the code does not care which one it has.
Queries are written with `?` placeholders; the Postgres connection rewrites them to `%s`.

Postgres notes:
  * The password is never part of a target. libpq reads it from PGPASSWORD (or ~/.pgpass).
  * Connections come from a small pool per target and go back to it on `close()`.
  * Python's sqlite3 starts a transaction before INSERT/UPDATE/DELETE and ends it on commit(); a plain
    SELECT starts none. The Postgres connection does the same, so multi-statement tools stay atomic and no
    connection sits "idle in transaction" holding a table lock that would block a later DROP TABLE.
"""
from __future__ import annotations

import atexit
import functools
import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from common import config, obs

PG_PREFIXES = ("postgresql://", "postgres://")
_SCHEMA_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def is_postgres(target: str) -> bool:
    return str(target).startswith(PG_PREFIXES)


def split_target(target: str) -> tuple[str, str]:
    """('postgresql://user@host/db', 'schema') from a target; the schema defaults to "public"."""
    parts = urlsplit(target)
    query = parse_qsl(parts.query)
    schema = dict(query).get("schema") or "public"
    if not _SCHEMA_NAME.match(schema):
        raise ValueError(f"not a usable Postgres schema name: {schema!r}")
    rest = [(k, v) for k, v in query if k != "schema"]
    return urlunsplit(parts._replace(query=urlencode(rest))), schema


# ---------------------------------------------------------------- Postgres connection
class _Row(dict):
    """A result row that works like sqlite3.Row: by name, by position, and as a dict."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: _Row(zip(names, values, strict=True))


_pools: dict[str, Any] = {}
_pools_lock = threading.Lock()


def _pool_for(target: str):
    """One small connection pool per target, created on first use."""
    with _pools_lock:
        pool = _pools.get(target)
        if pool is None:
            import psycopg
            from psycopg import sql
            from psycopg_pool import ConnectionPool
            url, schema = split_target(target)
            with psycopg.connect(url, autocommit=True, connect_timeout=15) as admin:
                admin.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            pool = ConnectionPool(
                url, min_size=1, max_size=config.DB_POOL_MAX, open=False, timeout=30, name=f"a2a-{schema}",
                check=ConnectionPool.check_connection,
                # autocommit + our own implicit BEGIN: see the module docstring. No auto-prepare: tables are
                # dropped and recreated by the demo's reset, which would invalidate cached plans.
                kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": _row_factory,
                        "options": f'-c search_path="{schema}"', "connect_timeout": 15})
            pool.open(wait=True, timeout=30)
            _pools[target] = pool
        return pool


def drop_schema(target: str) -> None:
    """Remove a schema made for a test or benchmark run (never called on a configured company schema)."""
    import psycopg
    from psycopg import sql
    url, schema = split_target(target)
    with _pools_lock:
        pool = _pools.pop(target, None)
    if pool is not None:
        pool.close()
    with psycopg.connect(url, autocommit=True, connect_timeout=15) as admin:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def close_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


atexit.register(close_pools)


class PgConnection:
    """The slice of sqlite3.Connection this project uses, on a pooled psycopg connection."""

    kind = "postgres"

    def __init__(self, target: str):
        self._pool = _pool_for(target)
        self._conn = self._pool.getconn()

    def _in_tx(self) -> bool:
        from psycopg.pq import TransactionStatus
        return bool(self._conn.info.transaction_status != TransactionStatus.IDLE)

    def _begin_for(self, sql: str) -> None:
        if sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE") and not self._in_tx():
            self._conn.execute("BEGIN")

    def execute(self, sql: str, params: tuple | list = ()):
        self._begin_for(sql)
        try:
            if params:
                return self._conn.execute(sql.replace("%", "%%").replace("?", "%s"), params)
            return self._conn.execute(sql)
        except Exception:
            self.rollback()  # Postgres aborts the whole transaction on an error; leave a usable connection
            raise

    def executemany(self, sql: str, seq) -> None:
        self._begin_for(sql)
        try:
            with self._conn.cursor() as cur:
                cur.executemany(sql.replace("%", "%%").replace("?", "%s"), list(seq))
        except Exception:
            self.rollback()
            raise

    def executescript(self, script: str) -> None:
        self.commit()  # like sqlite3: a script first ends any open transaction
        self._conn.execute(script)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._conn is not None:
            self._pool.putconn(self._conn)  # the pool rolls back anything left open
            self._conn = None


def connect(target: str) -> Any:
    """A connection to a company's database. SQLite is opened as before; Postgres comes from a pool."""
    if is_postgres(target):
        return PgConnection(target)
    conn = sqlite3.connect(target, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rows(conn: Any, sql: str, *args: Any) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def row(conn: Any, sql: str, *args: Any) -> dict | None:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def table_exists(conn: Any, name: str) -> bool:
    if isinstance(conn, PgConnection):
        return conn.execute("SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() "
                            "AND table_name=?", (name,)).fetchone() is not None
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def column_names(conn: Any, table: str) -> list[str]:
    if isinstance(conn, PgConnection):
        return [r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND table_name=? ORDER BY ordinal_position", (table,)).fetchall()]
    return [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]


def serialized_tools(mcp) -> Callable:
    """Decorator factory for MCP tools that share one database connection.

    The MCP server may run several tool calls at once (one per invoice in flight). A sqlite3 connection
    is not safe to use from several threads at the same time: calls interleaved and returned broken rows
    (found by scripts/benchmark.py, pinned by tests/test_concurrency.py). One re-entrant lock per server
    makes every tool call run alone; re-entrant because some tools call other tools.

    The lock stays on Postgres too, even though the pool could serve several connections: several tools read
    and then write (record_invoice, upsert_dispute, issue_credit_note numbering), and the lock is what makes
    those sequences safe against each other."""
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

PG_AUDIT_TABLE = AUDIT_TABLE.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")

# The application can only add rows. (Someone with direct write access to the file can still drop the
# triggers; the hash chain is what lets verify() detect that kind of edit afterwards.)
AUDIT_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit trail is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit trail is append-only'); END;
"""

# Postgres: one function, three triggers. TRUNCATE is blocked as well (it would bypass the row triggers).
PG_AUDIT_TRIGGERS = """
CREATE OR REPLACE FUNCTION audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'audit trail is append-only';
END
$fn$;
DO $do$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_no_update' AND tgrelid = 'audit'::regclass) THEN
    CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit FOR EACH ROW EXECUTE FUNCTION audit_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_no_delete' AND tgrelid = 'audit'::regclass) THEN
    CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit FOR EACH ROW EXECUTE FUNCTION audit_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_no_truncate' AND tgrelid = 'audit'::regclass) THEN
    CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON audit FOR EACH STATEMENT EXECUTE FUNCTION audit_append_only();
  END IF;
END
$do$;
"""

PG_DROP_TRIGGERS = ("DROP TRIGGER IF EXISTS audit_no_update ON audit; DROP TRIGGER IF EXISTS audit_no_delete ON audit; "
                    "DROP TRIGGER IF EXISTS audit_no_truncate ON audit;")
SQLITE_DROP_TRIGGERS = "DROP TRIGGER IF EXISTS audit_no_update; DROP TRIGGER IF EXISTS audit_no_delete;"


def _canonical(ts: str, actor: str, event: str, detail: str, trace_id: str | None) -> bytes:
    return json.dumps([ts, actor, event, detail, trace_id], separators=(",", ":"), ensure_ascii=True).encode()


def chain_hash(prev_hash: str, ts: str, actor: str, event: str, detail: str, trace_id: str | None) -> str:
    """hash_n = sha256(hash_{n-1} || canonical row). Changing or removing any row breaks every hash after it."""
    return hashlib.sha256(prev_hash.encode() + _canonical(ts, actor, event, detail, trace_id)).hexdigest()


class Audit:
    """Append-only, hash-chained audit trail. Every A2A message, MCP tool call, decision and human
    click lands here, tagged with the trace id of the invoice it belongs to."""

    def __init__(self, target: str):
        self.conn = connect(target)
        self.pg = isinstance(self.conn, PgConnection)
        self.lock = threading.Lock()
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """Create the table, or upgrade one made before the hash chain existed. Rows written before the
        upgrade were never protected; they are hashed now so the chain covers them from here on."""
        with self.lock:
            self.conn.executescript(PG_AUDIT_TABLE if self.pg else AUDIT_TABLE)
            cols = column_names(self.conn, "audit")
            for col in ("trace_id", "prev_hash", "hash"):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE audit ADD COLUMN {col} TEXT")
            self.conn.execute("CREATE INDEX IF NOT EXISTS audit_trace ON audit(trace_id)")
            unhashed = self.conn.execute("SELECT COUNT(*) FROM audit WHERE hash IS NULL").fetchone()[0]
            if unhashed:
                self.conn.executescript(PG_DROP_TRIGGERS if self.pg else SQLITE_DROP_TRIGGERS)
                prev = GENESIS
                for r in self.conn.execute("SELECT * FROM audit ORDER BY id").fetchall():
                    if r["hash"] is None:
                        h = chain_hash(prev, r["ts"], r["actor"], r["event"], r["detail"], r["trace_id"])
                        self.conn.execute("UPDATE audit SET prev_hash=?, hash=? WHERE id=?", (prev, h, r["id"]))
                        prev = h
                    else:
                        prev = r["hash"]
            self.conn.executescript(PG_AUDIT_TRIGGERS if self.pg else AUDIT_TRIGGERS)
            self.conn.commit()

    def __call__(self, actor: str, event: str, detail: dict | None = None) -> None:
        ts, body, tid = now(), json.dumps(detail or {}, default=str), obs.trace_id()
        with self.lock:
            if self.pg:
                # One writer at a time per company's audit table, also across processes.
                self.conn.execute("BEGIN")
                self.conn.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema() || '.audit'))")
            else:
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
        for r in self.conn.execute("SELECT * FROM audit ORDER BY id").fetchall():
            n += 1
            expected = chain_hash(prev, r["ts"], r["actor"], r["event"], r["detail"], r["trace_id"])
            if r["prev_hash"] != prev or r["hash"] != expected:
                return {"ok": False, "rows": n, "first_bad_id": r["id"], "head_hash": prev}
            prev = r["hash"]
        return {"ok": True, "rows": n, "first_bad_id": None, "head_hash": prev}
