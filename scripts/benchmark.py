"""Benchmark: push N synthetic invoices through both real agents over A2A and measure what happens.

    python -m scripts.benchmark                          # 200 invoices, 4 at a time
    python -m scripts.benchmark --invoices 500 --concurrency 8 --out benchmark.json

It starts both agents on spare ports with a temporary data folder (your data/ folder is not touched),
seeds purchase orders, receipts, contracts, shipments and invoices for six scenarios, sends every
invoice from the supplier to the buyer, and checks each one ends the way its scenario should.
No LLM keys are used: notes come from templates, so the numbers measure the system, not a model.

Reports latency (p50/p95/max) overall and per scenario, throughput, the outcome mix, whether both audit
chains still verify, and the buyer's dispute analytics computed from the Parquet export.
Exits non-zero if any invoice errors or ends differently from its scenario, so CI can run it.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import httpx

from analytics import export, report
from common import config, net
from common.store import connect
from scripts.harness import OPS_TOKEN, drop_run_schemas, start_agents, stop_agents

AUTH = {"Authorization": f"Bearer {OPS_TOKEN}"}
CUSTOMER, SUPPLIER = "Acme Retail Pvt Ltd", "Nova Components Ltd"
SCENARIOS = {  # share of invoices; duplicates are extra invoices raised against clean ones
    "clean": 0.60, "billing_error": 0.15, "short_shipment": 0.10, "pod_dispute": 0.05, "late_notice": 0.05,
    "duplicate": 0.05,
}
INVOICE_DATE = "2026-11-15"


def _expected_for_credit(credit: float, limit: float) -> str:
    return "pending_approval" if credit > limit else "resolved"


def seed(targets: dict[str, str], n: int, rng: random.Random, limit: float) -> list[dict]:
    """Write synthetic records into BOTH companies' databases. Returns one plan entry per invoice."""
    buyer, supplier = connect(targets["buyer"]), connect(targets["supplier"])
    names = list(SCENARIOS)
    weights = [SCENARIOS[s] for s in names]
    plans: list[dict] = []
    originals: list[dict] = []
    for i in range(n):
        scenario = rng.choices(names, weights)[0]
        if scenario == "duplicate" and not originals:
            scenario = "clean"
        if scenario == "duplicate":
            first = rng.choice(originals)
            originals.remove(first)
            number = f"INV-B{i:05d}"
            supplier.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?)",
                             (number, CUSTOMER, first["po"], "2026-11-20", json.dumps(first["lines"]), first["total"],
                              "draft", "benchmark duplicate"))
            plans.append({"invoice": number, "scenario": "duplicate", "expected": "resolved", "phase": 2})
            continue

        po, sku = f"PO-B{i:05d}", f"SKU-B{i:05d}"
        qty, price = rng.randint(10, 200), float(rng.randint(100, 2000))
        po_date = date(2026, 9, 1) + timedelta(days=rng.randint(0, 60))
        received = shipped = pod = qty
        billed_price, expected = price, "approved_for_payment"
        if scenario == "billing_error":
            billed_price = price + rng.randint(5, 60)
            expected = _expected_for_credit((billed_price - price) * qty, limit)
        elif scenario == "short_shipment":
            short = rng.randint(1, max(1, qty // 5))
            received = shipped = pod = qty - short
            expected = _expected_for_credit(short * price, limit)
        elif scenario == "pod_dispute":
            received = qty - rng.randint(1, max(1, qty // 5))   # warehouse counted fewer; carrier POD says all
            expected = "escalated"
        elif scenario == "late_notice":
            billed_price = price + rng.randint(10, 80)
            sent = po_date + timedelta(days=3)
            notice = f"PN-B{i:05d}"
            supplier.execute("INSERT INTO price_notices VALUES (?,?,?,?,?)",
                             (notice, sku, billed_price, sent.isoformat(), "2026-11-01"))
            buyer.execute("INSERT INTO price_notices_received VALUES (?,?,?,?,?)",
                          (notice, SUPPLIER, sku, billed_price, (sent + timedelta(days=1)).isoformat()))
            expected = _expected_for_credit((billed_price - price) * qty, limit)

        # Buyer's ERP: the PO and what the warehouse received.
        buyer.execute("INSERT INTO purchase_orders VALUES (?,?,?,?,?)",
                      (po, SUPPLIER, po_date.isoformat(), "PO prices are firm.", "open"))
        buyer.execute("INSERT INTO po_lines VALUES (?,?,?,?,?)", (po, sku, "Benchmark part", qty, price))
        buyer.execute("INSERT INTO goods_receipts VALUES (?,?,?,?)", (f"GRN-B{i:05d}", po, "2026-11-10", ""))
        buyer.execute("INSERT INTO grn_lines VALUES (?,?,?)", (f"GRN-B{i:05d}", sku, received))
        # Supplier's billing system: contract, sales order, shipment, the invoice draft.
        supplier.execute("INSERT INTO contracts VALUES (?,?,?,?,?)", (CUSTOMER, sku, price, "2026-01-01", "2026-12-31"))
        supplier.execute("INSERT INTO sales_orders VALUES (?,?,?,?)", (f"SO-B{i:05d}", CUSTOMER, po, po_date.isoformat()))
        supplier.execute("INSERT INTO shipments VALUES (?,?,?,?,?,?,?,?)",
                         (f"SH-B{i:05d}", po, sku, shipped, "2026-11-08", pod, "BlueDart", ""))
        lines = [{"sku": sku, "description": "Benchmark part", "qty": qty, "unit_price": billed_price}]
        number, total = f"INV-B{i:05d}", qty * billed_price
        supplier.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?)",
                         (number, CUSTOMER, po, INVOICE_DATE, json.dumps(lines), total, "draft", "benchmark"))
        plans.append({"invoice": number, "scenario": scenario, "expected": expected, "phase": 1})
        if scenario == "clean":
            originals.append({"po": po, "lines": lines, "total": total})
    for conn in (buyer, supplier):
        conn.commit()
        conn.close()
    return plans


async def run(urls: dict, plans: list[dict], concurrency: int) -> list[dict]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(headers=AUTH, timeout=600) as client:
        async def one(plan: dict) -> dict:
            async with sem:
                started = time.perf_counter()
                try:
                    r = await client.post(f"{urls['supplier']}/ops/invoices/{plan['invoice']}/send")
                    body = r.json()
                    result = body.get("result") or {}
                    error = body.get("error") or (None if r.status_code == 200 else f"HTTP {r.status_code}")
                except Exception as exc:  # noqa: BLE001 - recorded as an error, the run continues
                    result, error = {}, f"{type(exc).__name__}: {exc}"
                return {**plan, "seconds": time.perf_counter() - started, "decision": result.get("decision"),
                        "rounds": result.get("rounds"), "error": error}

        out = await asyncio.gather(*(one(p) for p in plans if p["phase"] == 1))
        out += await asyncio.gather(*(one(p) for p in plans if p["phase"] == 2))  # duplicates after originals
    return list(out)


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def summarise(results: list[dict], wall: float) -> dict:
    by = defaultdict(list)
    for r in results:
        by[r["scenario"]].append(r)
    secs = [r["seconds"] for r in results]
    return {
        "invoices": len(results),
        "wall_seconds": round(wall, 2),
        "invoices_per_second": round(len(results) / wall, 2) if wall else None,
        "latency_seconds": {"p50": round(pct(secs, 0.5), 3), "p95": round(pct(secs, 0.95), 3),
                            "max": round(max(secs), 3) if secs else 0, "mean": round(statistics.fmean(secs), 3)},
        "errors": sum(1 for r in results if r["error"]),
        "unexpected_outcomes": sum(1 for r in results if not r["error"] and r["decision"] != r["expected"]),
        "outcomes": dict(Counter(r["decision"] for r in results)),
        "by_scenario": {
            s: {"count": len(rs), "p50_seconds": round(pct([r["seconds"] for r in rs], 0.5), 3),
                "p95_seconds": round(pct([r["seconds"] for r in rs], 0.95), 3),
                "outcomes": dict(Counter(r["decision"] for r in rs))}
            for s, rs in sorted(by.items())},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Benchmark both agents with synthetic invoices.")
    ap.add_argument("--invoices", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--db-url", default="", help="Postgres URL, no password (PGPASSWORD is read from the env); default SQLite")
    ap.add_argument("--out", type=Path, help="write the full result as JSON")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="a2a-bench-") as tmp:
        data_dir = Path(tmp)
        urls, procs = start_agents(data_dir, db_url=args.db_url)
        try:
            plans = seed(urls["db"], args.invoices, random.Random(args.seed), config.AUTO_APPROVE_LIMIT)
            print(f"Seeded {len(plans)} invoices. Sending {args.concurrency} at a time...")
            started = time.perf_counter()
            results = asyncio.run(run(urls, plans, args.concurrency))
            summary = summarise(results, time.perf_counter() - started)
            audits = {side: httpx.get(f"{urls[side]}/ops/audit/verify", headers=AUTH, timeout=60, verify=net.ssl_context()).json()
                      for side in ("buyer", "supplier")}
        finally:
            stop_agents(procs)
        lake = data_dir / "lake"
        for company in ("buyer", "supplier"):
            export.export(company, urls["db"][company], lake)
        analytics = report.report("buyer", lake)
        drop_run_schemas(urls)

    summary["audit_chains_verify"] = {side: v["ok"] for side, v in audits.items()}
    summary["audit_rows"] = {side: v["rows"] for side, v in audits.items()}
    summary["buyer_analytics"] = {k: analytics[k] for k in (
        "touchless_rate", "escalation_rate", "avg_rounds_to_resolve", "credit_recovered_inr",
        "auto_approved_settlements", "human_approved_settlements", "disputes_by_type")}
    summary["settings"] = {"invoices": args.invoices, "concurrency": args.concurrency, "seed": args.seed,
                           "llm": "none (template notes)", "auto_approve_limit": config.AUTO_APPROVE_LIMIT,
                           "python": sys.version.split()[0], "backend": "postgres" if args.db_url else "sqlite"}
    bad = [r for r in results if r["error"] or r["decision"] != r["expected"]]
    if bad:
        summary["first_problems"] = bad[:5]
    print(json.dumps(summary, indent=2))
    if args.out:
        args.out.write_text(json.dumps({"summary": summary, "invoices": results}, indent=2))
    ok = not bad and all(summary["audit_chains_verify"].values())
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
