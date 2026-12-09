"""Fix 2: when an agent hits an error, the A2A task ends as FAILED (never stuck in 'working'), and the
buyer leaves nothing half-done: the invoice is on hold and a repeat submission gets the same answer."""
import asyncio
import threading
import time

import httpx
import pytest
import uvicorn

from buyer import db
from buyer.agent import SKILLS, Buyer, BuyerExecutor
from common import a2a_kit, config
from supplier.agent import SupplierExecutor
from tests.conftest import free_port

KEY = "test-failure-key"


class _Broken:
    """Stands in for a company whose own systems throw an error on every call."""

    def __init__(self):
        self.events = []
        self.audit = lambda actor, event, detail=None: self.events.append(event)

    async def handle_invoice(self, inv, say):
        raise RuntimeError("ERP database is locked")

    class billing:  # noqa: N801 - mimics Supplier.billing
        @staticmethod
        async def call(tool, **_):
            raise RuntimeError(f"billing system down ({tool})")


@pytest.fixture
def serve(tmp_path):
    """Run an A2A app in a background thread; yields a function that starts one and returns its URL."""
    servers = []

    def start(executor) -> str:
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        card = a2a_kit.build_card(name="test", description="test", org="test", base_url=url, skills=SKILLS)
        app = a2a_kit.build_app(card=card, executor=executor, task_db=str(tmp_path / f"tasks{port}.db"),
                                partner_key=KEY, offline=lambda: False, audit=lambda *a, **k: None,
                                extra_routes=[], lifespan=None)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        servers.append(server)
        end = time.time() + 10
        while time.time() < end:
            try:
                httpx.get(url + "/.well-known/agent-card.json", timeout=1).raise_for_status()
                return url
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError("test server did not start")

    yield start
    for s in servers:
        s.should_exit = True


INVOICE = {"kind": "invoice", "invoice": {
    "invoice_number": "INV-9", "supplier": "Nova", "po_number": "PO-5001", "invoice_date": "2026-11-12",
    "lines": [{"sku": "SKU-100", "qty": 1, "unit_price": 500.0}], "total": 500.0}}
DISPUTE = {"kind": "dispute_open", "dispute_id": "DSP-1", "invoice_number": "INV-9", "po_number": "PO-5001",
           "type": "price_mismatch", "issues": [], "lines": [], "claim_amount": 10.0}


def test_buyer_task_fails_cleanly_when_the_agent_breaks(serve):
    broken = _Broken()
    url = serve(BuyerExecutor(broken))
    reply = asyncio.run(a2a_kit.send(url, KEY, INVOICE))
    assert reply.state == "TASK_STATE_FAILED"
    assert any("on hold" in n for n in reply.status_notes)


def test_supplier_task_fails_cleanly_when_its_billing_system_breaks(serve):
    broken = _Broken()
    url = serve(SupplierExecutor(broken))
    reply = asyncio.run(a2a_kit.send(url, KEY, DISPUTE))
    assert reply.state == "TASK_STATE_FAILED"
    assert "dispute processing failed; account managers will take over" in broken.events


def test_buyer_holds_the_invoice_after_an_error_and_replays_that_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "buyer.db"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "GROQ_API_KEY", "")

    async def run():
        buyer = Buyer()
        await buyer.erp.start()
        real_call = buyer.erp.call

        async def flaky(tool, **args):
            if tool == "get_goods_receipt":
                raise RuntimeError("warehouse system timed out")
            return await real_call(tool, **args)

        try:
            buyer.erp.call = flaky
            with pytest.raises(RuntimeError):
                await buyer.handle_invoice(INVOICE["invoice"], lambda _m: None)
            buyer.erp.call = real_call
            invoice = (await real_call("find_invoices_for_po", po_number="PO-5001"))[0]
            again = await buyer.handle_invoice(INVOICE["invoice"], lambda _m: None)
            return invoice, again
        finally:
            await buyer.erp.stop()

    invoice, again = asyncio.run(run())
    assert invoice["status"] == "on_hold" and invoice["decision"]["decision"] == "on_hold"
    assert again["decision"] == "on_hold" and again["replayed"] is True
