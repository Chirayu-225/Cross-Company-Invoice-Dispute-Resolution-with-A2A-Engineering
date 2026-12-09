"""Run every scenario from the terminal (both agents must be running).

    python -m scripts.demo            # all scenarios
    python -m scripts.demo --no-reset # keep existing data
"""
from __future__ import annotations

import sys
import time

import httpx

from common import config, net

B, S = config.BUYER_URL, config.SUPPLIER_URL
HEADERS = {"Authorization": f"Bearer {config.OPS_TOKEN}"} if config.OPS_TOKEN else {}


def post(url: str, body: dict | None = None) -> dict:
    r = httpx.post(url, json=body or {}, headers=HEADERS, timeout=120, verify=net.ssl_context())
    return r.json()


def show(title: str, out: dict, secs: float) -> None:
    res = out.get("result", out)
    print(f"\n=== {title}  ({secs:.1f}s)")
    for line in out.get("progress", []):
        print(f"   - {line}")
    print(f"   RESULT: {res}")


def send(inv: str, title: str) -> dict:
    t = time.perf_counter()
    out = post(f"{S}/ops/invoices/{inv}/send")
    show(f"{inv}: {title}", out, time.perf_counter() - t)
    return out.get("result", {})


def main() -> None:
    if "--no-reset" not in sys.argv:
        post(f"{B}/ops/reset"), post(f"{S}/ops/reset")
        print("Both companies reset to seed data.")

    send("INV-1001", "clean invoice")
    send("INV-1002", "billing error, small credit (auto)")
    pending = send("INV-1003", "late price notice, 2 rounds, credit above limit")
    send("INV-1004", "short delivery")
    send("INV-1005", "duplicate invoice")
    send("INV-1006", "agents disagree -> escalation")

    if pending.get("decision") == "pending_approval":
        t = time.perf_counter()
        out = post(f"{B}/ops/disputes/{pending['dispute_id']}/approve", {"approver": "priya.finance"})
        show(f"Human approves {pending['dispute_id']}", out, time.perf_counter() - t)

    post(f"{S}/ops/offline", {"on": True})
    send("INV-1007", "supplier agent offline -> retries -> escalation")
    post(f"{S}/ops/offline", {"on": False})

    buyer = httpx.get(f"{B}/ops/state", headers=HEADERS, verify=net.ssl_context()).json()
    supplier = httpx.get(f"{S}/ops/state", headers=HEADERS, verify=net.ssl_context()).json()
    print("\n=== Buyer invoice ledger")
    for i in buyer["invoices"]:
        print(f"   {i['invoice_number']}  {i['status']:<22} {i['note'] or ''}")
    print("\n=== Supplier credit notes")
    for c in supplier["credit_notes"]:
        print(f"   {c['cn_number']}  {c['invoice_number']}  INR {c['amount']:,.2f}  {c['reason']}")


if __name__ == "__main__":
    main()
