"""Each MCP server shares one SQLite connection. Concurrent tool calls (several invoices in flight)
used to interleave on it and fail or return broken rows. Found by scripts/benchmark.py."""
import asyncio

from buyer import db
from common.mcp_tools import MCPTools


def test_concurrent_mcp_tool_calls_do_not_corrupt_each_other(tmp_path, monkeypatch):
    path = str(tmp_path / "buyer.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.ensure()
    events = []

    async def run():
        erp = MCPTools("buyer.erp_mcp_server", path, lambda *a, **k: events.append(a))
        await erp.start()
        try:
            async def one(i: int):
                d = f"DSP-{i}"
                await erp.call("upsert_dispute", dispute_id=d, fields={"invoice_number": f"INV-{i}", "status": "open",
                                                                        "rounds": 0, "last_proposal": {"round": i}})
                for _ in range(5):
                    got = await erp.call("get_dispute", dispute_id=d)
                    assert got["found"] and got["status"] == "open" and got["last_proposal"] == {"round": i}
                    await erp.call("get_purchase_order", po_number="PO-5001")
            await asyncio.gather(*(one(i) for i in range(40)))
        finally:
            await erp.stop()

    asyncio.run(run())


def test_mcp_tools_still_refuse_an_unknown_invoice_status(tmp_path, monkeypatch):
    """The lock wrapper keeps each tool's signature, so MCP still validates its arguments (fix 6)."""
    import pytest
    path = str(tmp_path / "buyer.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.ensure()

    async def run():
        erp = MCPTools("buyer.erp_mcp_server", path, lambda *a, **k: None)
        await erp.start()
        try:
            await erp.call("set_invoice_status", invoice_number="X", status="approved_for_payment")
            with pytest.raises(RuntimeError):
                await erp.call("set_invoice_status", invoice_number="X", status="paid_in_full_trust_me")
            with pytest.raises(RuntimeError):
                await erp.call("upsert_dispute", dispute_id="D", fields={"status": "made_up"})
        finally:
            await erp.stop()

    asyncio.run(run())
