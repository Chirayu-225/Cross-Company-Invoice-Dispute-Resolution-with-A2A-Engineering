"""Export one company's records to Parquet: the analytics copy of its operational SQLite database.

    python -m analytics.export --company buyer      # writes data/lake/buyer/...
    python -m analytics.export --company supplier

Each company exports only its OWN database, so the trust boundary holds for analytics too. JSON
columns are flattened into typed columns (agreed amount, approver, rounds, resolution action), and
the audit trail is partitioned by day, the usual layout for an append-only event table.
Re-running an export replaces that company's files, so it is safe to repeat.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sqlite3
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from common import config
from common.store import connect, is_postgres

TABLES = {
    "buyer": ["invoices", "disputes", "audit"],
    "supplier": ["invoices", "disputes", "credit_notes", "audit"],
}
DEFAULT_LAKE = config.DATA_DIR / "lake"


def _db_path(company: str) -> str:
    return config.company_db(company)


def _read_table(conn, table: str) -> pd.DataFrame:
    cur = conn.execute(f"SELECT * FROM {table}")  # nosec B608 - fixed table names
    cols = [d[0] for d in cur.description]
    return pd.DataFrame([list(r.values()) if isinstance(r, dict) else tuple(r) for r in cur.fetchall()], columns=cols)


def _json(value):
    try:
        return json.loads(value) if isinstance(value, str) and value else None
    except json.JSONDecodeError:
        return None


def _seconds_between(start: pd.Series, end: pd.Series) -> pd.Series:
    return (pd.to_datetime(end, utc=True, errors="coerce") - pd.to_datetime(start, utc=True, errors="coerce")
            ).dt.total_seconds()


def _flatten_disputes(df: pd.DataFrame, company: str) -> pd.DataFrame:
    outcome = df["outcome"].map(_json)
    proposal = df["last_proposal"].map(_json)
    df = df.assign(
        resolution_action=outcome.map(lambda o: (o or {}).get("action")),
        approved_by=outcome.map(lambda o: (o or {}).get("approved_by") or (o or {}).get("approved_by_buyer")),
        outcome_reason=outcome.map(lambda o: (o or {}).get("why") or (o or {}).get("reason")),
        last_position=proposal.map(lambda p: (p or {}).get("position")),
        last_reason_code=proposal.map(lambda p: (p or {}).get("reason_code")),
        seconds_open=_seconds_between(df["created_at"], df["updated_at"]),
    )
    if company == "buyer":
        df["auto_approved"] = df["approved_by"].fillna("").str.startswith("agent")
    keep = [c for c in df.columns if c not in ("outcome", "last_proposal", "opening", "pending_message",
                                                "approver_summary")]
    return df[keep]


def _flatten_invoices(df: pd.DataFrame) -> pd.DataFrame:
    lines = df["lines"].map(lambda v: _json(v) or [])
    df = df.assign(line_count=lines.map(len), units=lines.map(lambda ls: sum(l.get("qty", 0) for l in ls)))
    if "decision" in df:
        df["decision_value"] = df["decision"].map(lambda d: (_json(d) or {}).get("decision"))
    return df.drop(columns=[c for c in ("lines", "match_result", "decision") if c in df])


def export(company: str, db_path: Path | str | None = None, lake: Path | None = None) -> dict:
    """Write the company's tables to Parquet. Returns {table: row count}.
    `db_path` is a SQLite file or a Postgres target (see common.store); default: this deployment's database."""
    target = str(db_path or _db_path(company))
    out_dir = Path(lake or DEFAULT_LAKE) / company
    if not is_postgres(target) and not Path(target).exists():
        raise FileNotFoundError(f"{target} does not exist. Start the agents and run some invoices first.")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    counts = {}
    # SQLite is opened read-only: never touch live data. closing(): `with sqlite3.connect()` only ends a
    # transaction and leaves the file open, which on Windows blocks deleting or moving the database afterwards.
    # Postgres is only ever sent SELECTs here.
    if is_postgres(target):
        conn = connect(target)
    else:
        conn = sqlite3.connect(f"file:{Path(target).as_posix()}?mode=ro", uri=True)
    with contextlib.closing(conn):
        for table in TABLES[company]:
            df = _read_table(conn, table)
            if table == "disputes":
                df = _flatten_disputes(df, company)
            elif table == "invoices":
                df = _flatten_invoices(df)
            if table == "audit":
                df = df.drop(columns=[c for c in ("prev_hash",) if c in df])
                df["day"] = df["ts"].str.slice(0, 10)
                ds.write_dataset(pa.Table.from_pandas(df, preserve_index=False), out_dir / "audit", format="parquet",
                                 partitioning=["day"], partitioning_flavor="hive", existing_data_behavior="overwrite_or_ignore")
            else:
                pq.write_table(pa.Table.from_pandas(df, preserve_index=False), out_dir / f"{table}.parquet")
            counts[table] = len(df)
    return counts


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--company", choices=sorted(TABLES), required=True)
    ap.add_argument("--db", help="SQLite file or Postgres URL (default: this deployment's database)")
    ap.add_argument("--lake", type=Path, help="output folder (default: data/lake)")
    args = ap.parse_args(argv)
    print(json.dumps(export(args.company, args.db, args.lake)))


if __name__ == "__main__":
    main()
