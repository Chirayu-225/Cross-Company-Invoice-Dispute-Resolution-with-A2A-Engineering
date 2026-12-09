"""Supplier outages while a decision is on its way: nothing is lost, and Retry finishes the job.

The first tests run both real agents on spare ports with a temporary data folder. The last one drives
the buyer's negotiation directly, to cover the decisions the agent takes by itself.
"""
import asyncio

import httpx
import pytest

from buyer import db, policy
from buyer.agent import Buyer
from common import a2a_kit, config
from tests.conftest import get, post, reset

APPROVER = {"approver": "someone.else"}  # ignored: the approver is whoever owns the /ops token


def outage(agents, on: bool) -> None:
    post(f"{agents['supplier']}/ops/offline", {"on": on})


def pending_inv_1003(agents) -> str:
    """Fresh data, then INV-1003 up to the point where it waits for a person."""
    reset(agents)
    result = post(f"{agents['supplier']}/ops/invoices/INV-1003/send").json()["result"]
    assert result["decision"] == "pending_approval"
    return result["dispute_id"]


def look(agents, dispute_id: str):
    buyer = get(f"{agents['buyer']}/ops/state").json()
    supplier = get(f"{agents['supplier']}/ops/state").json()
    dispute = next(d for d in buyer["disputes"] if d["dispute_id"] == dispute_id)
    invoice = next(i for i in buyer["invoices"] if i["invoice_number"] == dispute["invoice_number"])
    return dispute, invoice, supplier["credit_notes"], buyer["audit"]


def act(agents, dispute_id: str, action: str) -> httpx.Response:
    return post(f"{agents['buyer']}/ops/disputes/{dispute_id}/{action}", APPROVER)


def test_outage_at_approval_then_retry_completes(agents):
    dsp = pending_inv_1003(agents)
    outage(agents, True)
    r = act(agents, dsp, "approve")
    assert r.status_code == 202 and r.json()["decision"] == "supplier_unreachable"

    dispute, invoice, notes, audit = look(agents, dsp)
    assert dispute["status"] == "supplier_unreachable" and invoice["status"] == "on_hold"
    assert dispute["pending_message"]["message"] == {"kind": "accept_proposal", "approved_by": "priya.finance"}
    assert notes == []
    saved = next(e for e in audit if "saved, supplier unreachable" in e["event"])
    assert saved["actor"] == "human" and saved["ts"]
    assert saved["detail"]["decided_by"] == "priya.finance" and saved["detail"]["decision"] == "accept"
    assert saved["detail"]["decided_at"]

    outage(agents, False)
    r = act(agents, dsp, "retry")
    assert r.status_code == 200 and r.json()["decision"] == "resolved"
    dispute, invoice, notes, _ = look(agents, dsp)
    assert dispute["status"] == "resolved" and dispute["pending_message"] is None
    assert dispute["outcome"]["approved_by"] == "priya.finance"
    assert invoice["status"] == "approved_for_payment"
    assert [n["amount"] for n in notes] == [15000]


def test_outage_persists_dispute_stays_recoverable(agents):
    dsp = pending_inv_1003(agents)
    outage(agents, True)
    act(agents, dsp, "approve")
    first = look(agents, dsp)[0]["pending_message"]

    for _ in range(2):
        r = act(agents, dsp, "retry")
        assert r.status_code == 202
        dispute, invoice, notes, _ = look(agents, dsp)
        assert dispute["status"] == "supplier_unreachable" and invoice["status"] == "on_hold"
        assert dispute["pending_message"] == first  # same decision, same original time
        assert notes == []
    # The saved decision cannot be overwritten by another click.
    assert act(agents, dsp, "approve").status_code == 409
    assert act(agents, dsp, "reject").status_code == 409

    outage(agents, False)
    assert act(agents, dsp, "retry").json()["decision"] == "resolved"


def test_no_duplicate_credit_note_after_retry(agents):
    dsp = pending_inv_1003(agents)
    dispute = look(agents, dsp)[0]
    # The supplier receives the acceptance and issues the credit note, but the buyer never hears back.
    asyncio.run(a2a_kit.send(agents["supplier"], agents["key"], {"kind": "accept_proposal", "approved_by": "x"},
                             task_id=dispute["a2a_task_id"], context_id=dispute["a2a_context_id"]))
    assert len(look(agents, dsp)[2]) == 1

    assert act(agents, dsp, "approve").status_code == 202  # a finished task refuses another message
    r = act(agents, dsp, "retry")
    assert r.status_code == 200 and r.json()["decision"] == "resolved"
    dispute, invoice, notes, _ = look(agents, dsp)
    assert len(notes) == 1 and r.json()["resolution"]["cn_number"] == notes[0]["cn_number"]
    assert invoice["status"] == "approved_for_payment"
    assert act(agents, dsp, "retry").status_code == 409
    assert len(look(agents, dsp)[2]) == 1


def test_outage_at_rejection_then_retry(agents):
    dsp = pending_inv_1003(agents)
    outage(agents, True)
    assert act(agents, dsp, "reject").status_code == 202
    assert look(agents, dsp)[0]["pending_message"]["action"] == "reject"
    outage(agents, False)
    assert act(agents, dsp, "retry").json()["decision"] == "rejected_by_approver"
    dispute, invoice, notes, _ = look(agents, dsp)
    assert dispute["status"] == "rejected_by_approver" and invoice["status"] == "on_hold" and notes == []


VALID_PROPOSAL = {"round": 1, "position": "reject", "resolution": {"action": "none", "amount": 0},
                  "reason_code": "invoice_correct", "evidence": [], "note": ""}


@pytest.mark.parametrize("action", ["accept", "withdraw", "escalate"])
def test_agent_decision_is_saved_then_retried(action, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "buyer.db"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")  # no LLM calls from tests
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    monkeypatch.setattr(policy, "respond_to_proposal",
                        lambda *_a: {"action": action, "why": "test", "amount": 100})

    up = False
    resolution = {"accept": {"action": "credit_note", "amount": 100, "cn_number": "CN-T"},
                  "escalate": {"action": "escalated"}}.get(action)

    async def fake_supplier(self, data, task_id, context_id, say):
        if data["kind"] == "dispute_open":
            return a2a_kit.Reply(task_id="t1", context_id="c1", state="TASK_STATE_INPUT_REQUIRED",
                                 artifacts={"proposal": VALID_PROPOSAL})
        if not up:
            raise ConnectionError("down")
        return a2a_kit.Reply(task_id="t1", context_id="c1", state="TASK_STATE_COMPLETED",
                             artifacts={"resolution": resolution} if resolution else {})

    async def no_task_yet(*_a):
        raise ConnectionError("not finished")

    monkeypatch.setattr(Buyer, "send_to_supplier", fake_supplier)
    monkeypatch.setattr(a2a_kit, "fetch_task", no_task_yet)

    async def run():
        nonlocal up
        buyer = Buyer()
        await buyer.erp.start()
        try:
            result = await buyer.handle_invoice({
                "invoice_number": "INV-T", "po_number": "PO-5002", "invoice_date": "2026-11-15",
                "lines": [{"sku": "SKU-200", "qty": 150, "unit_price": 320.0}], "total": 48000}, lambda _m: None)
            held = await buyer.erp.call("get_dispute", dispute_id=result["dispute_id"])
            up = True
            retried = await buyer.retry(result["dispute_id"], "priya.finance")
            return result, held, retried, await buyer.erp.call("get_dispute", dispute_id=result["dispute_id"])
        finally:
            await buyer.erp.stop()

    result, dispute, retried, after = asyncio.run(run())
    assert result["decision"] == "supplier_unreachable"
    assert dispute["status"] == "supplier_unreachable"
    assert dispute["pending_message"]["action"] == action
    assert dispute["pending_message"]["decided_by"].startswith("agent")

    expected = {"accept": ("resolved", "resolved"), "withdraw": ("approved_for_payment", "withdrawn"),
                "escalate": ("escalated", "escalated")}[action]
    assert (retried["decision"], after["status"]) == expected
    assert after["pending_message"] is None
