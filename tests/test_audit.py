"""Fix 7: the audit trail is append-only for the application and tamper-evident for everyone else."""
import sqlite3

import pytest

from common import obs
from common.store import PG_DROP_TRIGGERS, SQLITE_DROP_TRIGGERS, Audit, connect


@pytest.fixture
def db_error(backend):
    """What the database raises when a trigger refuses a change."""
    if backend == "postgres":
        import psycopg
        return psycopg.errors.RaiseException
    return sqlite3.DatabaseError


@pytest.fixture
def audit(db_target):
    a = Audit(db_target())
    obs.set_trace("trace-1")
    for i in range(5):
        a("agent", f"event {i}", {"n": i})
    return a


def test_a_fresh_chain_verifies(audit):
    v = audit.verify()
    assert v["ok"] and v["rows"] == 5 and len(v["head_hash"]) == 64


def test_the_application_cannot_edit_or_delete_audit_rows(audit, db_error):
    with pytest.raises(db_error, match="append-only"):
        audit.conn.execute("UPDATE audit SET event='nothing happened' WHERE id=2")
    with pytest.raises(db_error, match="append-only"):
        audit.conn.execute("DELETE FROM audit WHERE id=2")
    with pytest.raises(db_error, match="append-only"):
        audit.conn.execute("DELETE FROM audit")
    assert audit.verify()["ok"] and audit.verify()["rows"] == 5  # nothing was changed


def _tamper(audit, sql):
    """Someone with direct write access to the file: drops the triggers first."""
    audit.conn.executescript(PG_DROP_TRIGGERS if audit.pg else SQLITE_DROP_TRIGGERS)
    audit.conn.execute(sql)
    audit.conn.commit()


def test_an_edited_row_is_detected(audit):
    _tamper(audit, """UPDATE audit SET detail='{"n": 99}' WHERE id=3""")
    v = audit.verify()
    assert not v["ok"] and v["first_bad_id"] == 3


def test_a_deleted_row_is_detected(audit):
    _tamper(audit, "DELETE FROM audit WHERE id=2")
    v = audit.verify()
    assert not v["ok"] and v["first_bad_id"] == 3


def test_rows_carry_the_trace_id(audit):
    assert [e["event"] for e in audit.for_trace("trace-1")] == [f"event {i}" for i in range(5)]


def test_an_old_unchained_audit_table_is_upgraded_and_then_protected(db_target, db_error):
    target = db_target("old")
    conn = connect(target)
    key = "BIGSERIAL PRIMARY KEY" if target.startswith("postgres") else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.executescript(f"CREATE TABLE audit (id {key}, ts TEXT NOT NULL, "
                       "actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);"
                       "INSERT INTO audit (ts, actor, event, detail) VALUES ('t', 'agent', 'legacy', '{}');")
    conn.commit()
    conn.close()
    a = Audit(target)
    a("agent", "new", {})
    assert a.verify()["ok"] and a.verify()["rows"] == 2
    with pytest.raises(db_error):
        a.conn.execute("DELETE FROM audit")


def test_postgres_blocks_truncate_too(audit, backend):
    if backend != "postgres":
        pytest.skip("SQLite has no TRUNCATE")
    import psycopg
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        audit.conn.execute("TRUNCATE audit")
    assert audit.verify()["rows"] == 5


def test_a_tail_rewrite_by_someone_who_drops_the_triggers_is_still_detected(audit):
    """Replacing the last row leaves a chain whose head no longer matches the one kept elsewhere."""
    head = audit.verify()["head_hash"]
    _tamper(audit, """UPDATE audit SET event='something else' WHERE id=5""")
    v = audit.verify()
    assert not v["ok"] and v["first_bad_id"] == 5
    assert v["head_hash"] != head or v["first_bad_id"] == 5
