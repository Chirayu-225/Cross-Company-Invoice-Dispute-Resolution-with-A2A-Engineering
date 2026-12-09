"""Fix 7: the audit trail is append-only for the application and tamper-evident for everyone else."""
import sqlite3

import pytest

from common import obs
from common.store import Audit, connect


@pytest.fixture
def audit(tmp_path):
    a = Audit(str(tmp_path / "company.db"))
    obs.set_trace("trace-1")
    for i in range(5):
        a("agent", f"event {i}", {"n": i})
    return a


def test_a_fresh_chain_verifies(audit):
    v = audit.verify()
    assert v["ok"] and v["rows"] == 5 and len(v["head_hash"]) == 64


def test_the_application_cannot_edit_or_delete_audit_rows(audit):
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        audit.conn.execute("UPDATE audit SET event='nothing happened' WHERE id=2")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        audit.conn.execute("DELETE FROM audit WHERE id=2")


def _tamper(audit, sql):
    """Someone with direct write access to the file: drops the triggers first."""
    audit.conn.executescript("DROP TRIGGER audit_no_update; DROP TRIGGER audit_no_delete;")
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


def test_an_old_unchained_audit_table_is_upgraded_and_then_protected(tmp_path):
    path = str(tmp_path / "old.db")
    conn = connect(path)
    conn.executescript("CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
                       "actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);"
                       "INSERT INTO audit (ts, actor, event, detail) VALUES ('t', 'agent', 'legacy', '{}');")
    conn.commit()
    a = Audit(path)
    a("agent", "new", {})
    assert a.verify()["ok"] and a.verify()["rows"] == 2
    with pytest.raises(sqlite3.DatabaseError):
        a.conn.execute("DELETE FROM audit")
