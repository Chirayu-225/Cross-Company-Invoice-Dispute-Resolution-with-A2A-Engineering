"""Dispute analytics from the Parquet export (run analytics.export first).

    python -m analytics.report --company buyer
    python -m analytics.report --company supplier --json report.json

Buyer (accounts payable): how invoices end, which mismatches cause disputes, how many rounds and how
long a settlement takes, how much credit was recovered, and how much needed a person.
Supplier (accounts receivable): credit notes issued and why, and how disputes end.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from analytics.export import DEFAULT_LAKE


def _counts(series: pd.Series) -> dict:
    return {str(k): int(v) for k, v in series.value_counts(dropna=False).items()}


def buyer_report(lake: Path) -> dict:
    inv = pd.read_parquet(lake / "buyer" / "invoices.parquet")
    dsp = pd.read_parquet(lake / "buyer" / "disputes.parquet")
    resolved = dsp[dsp["status"] == "resolved"]
    credits = resolved.loc[resolved["resolution_action"] == "credit_note", "agreed_amount"].fillna(0)
    approvals = resolved["approved_by"].dropna()
    return {
        "invoices": int(len(inv)),
        "invoice_value_inr": round(float(inv["total"].sum()), 2),
        "invoices_by_status": _counts(inv["status"]),
        # Settled with no dispute at all (an invoice paid net of a credit note was still disputed).
        "touchless_rate": round(float((~inv["invoice_number"].isin(dsp["invoice_number"])).mean()), 3)
        if len(inv) else None,
        "disputes": int(len(dsp)),
        "disputes_by_type": _counts(dsp["type"]),
        "disputes_by_outcome": _counts(dsp["status"]),
        "escalation_rate": round(float((dsp["status"] == "escalated").mean()), 3) if len(dsp) else None,
        "avg_rounds_to_resolve": round(float(resolved["rounds"].mean()), 2) if len(resolved) else None,
        "median_seconds_to_resolve": round(float(resolved["seconds_open"].median()), 2) if len(resolved) else None,
        "credit_recovered_inr": round(float(credits.sum()), 2),
        "auto_approved_settlements": int(approvals.str.startswith("agent").sum()),
        "human_approved_settlements": int((~approvals.str.startswith("agent")).sum()),
        "claimed_inr_by_type": {k: round(float(v), 2) for k, v in dsp.groupby("type")["claim_amount"].sum().items()},
    }


def supplier_report(lake: Path) -> dict:
    cn = pd.read_parquet(lake / "supplier" / "credit_notes.parquet")
    dsp = pd.read_parquet(lake / "supplier" / "disputes.parquet")
    return {
        "disputes_received": int(len(dsp)),
        "disputes_by_outcome": _counts(dsp["status"]),
        "credit_notes": int(len(cn)),
        "credit_issued_inr": round(float(cn["amount"].sum()), 2) if len(cn) else 0.0,
        "credit_by_reason": {k: round(float(v), 2) for k, v in
                             cn.assign(reason_code=cn["reason"].str.split(": ").str[-1])
                             .groupby("reason_code")["amount"].sum().items()} if len(cn) else {},
        "last_position_counts": _counts(dsp["last_position"]),
    }


def audit_activity(lake: Path, company: str) -> dict:
    audit = pd.read_parquet(lake / company / "audit")
    return {"audit_events": int(len(audit)), "events_by_actor": _counts(audit["actor"]),
            "traces": int(audit["trace_id"].nunique())}


def report(company: str, lake: Path | None = None) -> dict:
    lake = Path(lake or DEFAULT_LAKE)
    body = buyer_report(lake) if company == "buyer" else supplier_report(lake)
    return {"company": company, **body, **audit_activity(lake, company)}


def _print(rep: dict) -> None:
    print(f"\n{rep['company'].upper()} REPORT")
    for key, value in rep.items():
        if key != "company":
            print(f"  {key:<28} {json.dumps(value) if isinstance(value, dict) else value}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--company", choices=["buyer", "supplier"], required=True)
    ap.add_argument("--lake", type=Path)
    ap.add_argument("--json", type=Path, help="also write the report as JSON")
    args = ap.parse_args(argv)
    rep = report(args.company, args.lake)
    _print(rep)
    if args.json:
        args.json.write_text(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()
