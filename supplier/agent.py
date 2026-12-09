"""Supplier agent (Accounts Receivable, Nova Components).

A2A server skill: resolve_invoice_dispute - the buyer opens disputes here; one A2A task per dispute,
                  kept open in INPUT_REQUIRED between rounds.
A2A client:        submit_invoice on the buyer's agent.
MCP client:        the supplier's own billing system (supplier.billing_mcp_server).
"""
from __future__ import annotations

import asyncio
import logging

from a2a.helpers import new_data_part, new_task_from_user_message, new_text_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import AgentSkill

from common import a2a_kit, config, llm, messages, obs
from common.mcp_tools import MCPTools
from common.store import Audit
from supplier import db, policy

log = logging.getLogger("supplier")

SKILLS = [
    AgentSkill(
        id="resolve_invoice_dispute",
        name="Resolve invoice dispute",
        description="Open a dispute on a Nova Components invoice (price, quantity or duplicate). The agent "
                    "checks contracts, price notices and shipments, then proposes a credit note, a void, or "
                    "explains why the invoice stands. Multi-turn: the task waits in input-required for your "
                    "counter, acceptance or escalation.",
        tags=["accounts-receivable", "dispute", "credit-note", "procure-to-pay"],
        input_modes=["application/json"],
        output_modes=["application/json"],
        examples=['{"kind": "dispute_open", "invoice_number": "INV-1", "type": "price_mismatch", ...}',
                  '{"kind": "counter", "evidence": [...]}', '{"kind": "accept_proposal"}'],
    )
]


class Supplier:
    def __init__(self) -> None:
        db.ensure()
        self.audit = Audit(db.DB_PATH)
        self.billing = MCPTools("supplier.billing_mcp_server", db.DB_PATH, self.audit)
        self.offline = False

    async def note(self, prompt: str, fallback: str) -> str:
        text, source = await asyncio.to_thread(llm.write, prompt, fallback)
        if source != "template":
            self.audit("llm", f"note written by {source}", {"text": text})
        return text

    # ------------------------------------------------------------- outgoing: send an invoice
    async def send_invoice(self, invoice_number: str) -> dict:
        trace = obs.set_trace(None)  # a new trace id follows this invoice through both companies
        inv = await self.billing.call("get_invoice", invoice_number=invoice_number)
        if not inv["found"]:
            return {"error": f"unknown invoice {invoice_number}"}
        payload = {"kind": "invoice", "invoice": {
            "invoice_number": inv["invoice_number"], "supplier": db.COMPANY, "po_number": inv["customer_po"],
            "invoice_date": inv["invoice_date"], "lines": inv["lines"], "total": inv["total"]}}
        await self.billing.call("set_invoice_status", invoice_number=invoice_number, status="sent")
        self.audit("a2a-out", f"to buyer: invoice {invoice_number}", payload)
        progress: list[str] = []
        try:
            reply = await a2a_kit.send(
                config.BUYER_URL, config.BUYER_PARTNER_KEY, payload,
                on_event=lambda kind, info: progress.append(info.get("note", "")) if kind == "status" else None)
        except ConnectionError as exc:
            await self.billing.call("set_invoice_status", invoice_number=invoice_number, status="draft")
            self.audit("a2a-out", "buyer unreachable", {"error": str(exc)})
            return {"error": str(exc)}
        if reply.state != "TASK_STATE_COMPLETED":
            note = " ".join(reply.status_notes[-1:]) or reply.state
            self.audit("a2a-in", f"buyer could not process {invoice_number}", {"state": reply.state, "note": note})
            return {"buyer_task_id": reply.task_id, "state": reply.state, "trace_id": trace,
                    "error": f"buyer agent ended the task as {reply.state}: {note}"[:300],
                    "progress": [p for p in progress if p]}
        result = a2a_kit.num(reply.artifacts.get("invoice_decision", {}))
        if not isinstance(result, dict) or not isinstance(result.get("decision"), str):
            result = {"decision": "unknown"}
        self.audit("a2a-in", f"buyer decision: {result.get('decision')}", {"task_id": reply.task_id, "result": result})
        current = await self.billing.call("get_invoice", invoice_number=invoice_number)
        if result.get("decision") == "approved_for_payment" and current["status"] == "sent":
            await self.billing.call("set_invoice_status", invoice_number=invoice_number, status="accepted")
        return {"buyer_task_id": reply.task_id, "state": reply.state, "result": result, "trace_id": trace,
                "progress": [p for p in progress if p]}

    # ------------------------------------------------------------- incoming: dispute rounds
    async def gather_facts(self, invoice_number: str) -> dict:
        inv = await self.billing.call("get_invoice", invoice_number=invoice_number)
        po = inv["customer_po"]
        so = await self.billing.call("get_sales_order", customer_po=po)
        contracts, notices = {}, {}
        for line in inv["lines"]:
            sku = line["sku"]
            c = await self.billing.call("get_contract_price", customer=inv["customer"], sku=sku,
                                        on_date=so.get("order_date", inv["invoice_date"]))
            contracts[sku] = c.get("unit_price") if c.get("found") else None
            notices[sku] = await self.billing.call("get_price_notices", sku=sku)
        return {
            "invoice": inv, "sales_order": so, "contract_prices": contracts, "notices": notices,
            "shipments": await self.billing.call("get_shipments", customer_po=po),
            "other_invoices": await self.billing.call("list_invoices_for_po", customer_po=po),
        }

    async def make_proposal(self, task_id: str, dispute: dict, buyer_evidence: list[dict], round_no: int) -> dict:
        facts = await self.gather_facts(dispute["invoice_number"])
        proposal = policy.propose(dispute, facts, buyer_evidence, round_no)
        res = proposal["resolution"]
        proposal["note"] = await self.note(
            f"Write the supplier's reply in a dispute about invoice {dispute['invoice_number']}. "
            f"Our position: {proposal['position']} ({proposal['reason_code']}). Resolution offered: {res}. "
            f"Evidence: {proposal['evidence']}",
            _template_note(proposal))
        self.audit("agent", f"round {round_no} proposal: {proposal['position']}", proposal)
        await self.billing.call("save_dispute", a2a_task_id=task_id, fields={
            "rounds": round_no, "last_proposal": proposal, "status": "awaiting_buyer"})
        return proposal


def _template_note(p: dict) -> str:
    res = p["resolution"]
    if res["action"] == "credit_note":
        return f"We agree to issue a credit note of INR {res['amount']:,.2f}."
    if res["action"] == "void_invoice":
        return "Confirmed duplicate. We will void this invoice."
    reasons = {"price_notice_applies": "The new price applies under our price notice.",
               "pod_confirms_full_delivery": "The carrier's proof of delivery shows the full quantity was signed for. "
                                             "Please raise a transit claim with the carrier.",
               "not_a_duplicate": "This is not a duplicate invoice.",
               "invoice_correct": "Our records support the invoice as billed."}
    return reasons.get(p["reason_code"], "We cannot accept the claim.")


class SupplierExecutor(AgentExecutor):
    def __init__(self, supplier: Supplier):
        self.s = supplier

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None:  # the SDK always sends one; refuse to guess if it ever does not
            raise ValueError("A2A request without a message")
        s = self.s
        raw = a2a_kit.num(a2a_kit.first_data(context.message.parts))
        obs.set_trace(raw.get("trace_id"))
        task = context.current_task or new_task_from_user_message(context.message)
        is_new = not context.current_task
        if is_new:
            await event_queue.enqueue_event(task)
        up = TaskUpdater(event_queue, task.id, task.context_id)
        s.audit("a2a-in", f"from buyer: {str(raw.get('kind', 'unknown'))[:40]}", {"task_id": task.id, "data": raw})

        try:
            data = messages.parse_buyer_message(raw)
        except messages.ValidationError as exc:
            why = messages.short_error(exc)
            s.audit("a2a-in", "refused malformed message", {"task_id": task.id, "error": why})
            if is_new:
                await up.reject(message=new_text_message(f"Message refused: {why}"))
            else:  # keep the open dispute waiting for a valid message
                await up.requires_input(message=new_text_message(f"Message refused: {why}"))
            return

        try:
            await self._handle(s, up, task.id, data, is_new)
        except Exception as exc:
            # Never leave the dispute hanging in 'working': record it and end the task as failed.
            error = f"{type(exc).__name__}: {exc}"[:300]
            log.exception("dispute task %s failed", task.id)
            s.audit("agent", "dispute processing failed; account managers will take over", {"error": error})
            try:
                await s.billing.call("save_dispute", a2a_task_id=task.id, fields={
                    "status": "error", "outcome": {"error": error}})
            except Exception:
                log.exception("could not record the failure of %s", task.id)
            await up.failed(message=new_text_message(
                "Nova's agent could not process this dispute. Our account managers will contact you."))

    async def _handle(self, s: Supplier, up: TaskUpdater, task_id: str, data: dict, is_new: bool) -> None:
        kind = data["kind"]
        if is_new:  # a new dispute
            if kind != "dispute_open":
                await up.reject(message=new_text_message('Start a dispute with {"kind": "dispute_open", ...}.'))
                return
            await up.start_work(message=new_text_message(
                f"Nova dispute agent checking {data['invoice_number']} against contracts and shipments."))
            await s.billing.call("save_dispute", a2a_task_id=task_id, fields={
                "dispute_id": data["dispute_id"], "invoice_number": data["invoice_number"], "type": data["type"],
                "status": "investigating", "opening": data})
            await s.billing.call("set_invoice_status", invoice_number=data["invoice_number"], status="disputed")
            proposal = await s.make_proposal(task_id, data, [], 1)
            await up.add_artifact(parts=[new_data_part(proposal)], name="proposal")
            await up.requires_input(message=new_text_message(f"Proposal round 1: {proposal['note']}"))
            return

        record = await s.billing.call("get_dispute", a2a_task_id=task_id)
        if not record.get("found"):
            raise LookupError(f"no dispute record for task {task_id}")
        if kind == "dispute_open":
            await up.requires_input(message=new_text_message("This dispute is already open; send a counter, "
                                                             "acceptance, withdrawal or escalation."))
            return
        if kind == "counter":
            round_no = int(record["rounds"]) + 1
            await up.start_work(message=new_text_message(f"Reviewing buyer's evidence (round {round_no})."))
            dispute = record["opening"]  # the buyer's original claim (lines, type, amount)
            proposal = await s.make_proposal(task_id, dispute, data.get("evidence", []), round_no)
            await up.add_artifact(parts=[new_data_part(proposal)], name="proposal")
            await up.requires_input(message=new_text_message(f"Proposal round {round_no}: {proposal['note']}"))
            return

        if kind == "accept_proposal":
            p = record["last_proposal"]
            res = p["resolution"]
            inv = record["invoice_number"]
            if res["action"] == "credit_note":
                out = await s.billing.call("issue_credit_note", invoice_number=inv, amount=res["amount"],
                                           reason=f"Dispute {record['dispute_id']}: {p['reason_code']}")
                outcome = {"action": "credit_note", **out}
            elif res["action"] == "void_invoice":
                out = await s.billing.call("void_invoice", invoice_number=inv,
                                           reason=f"Duplicate, dispute {record['dispute_id']}")
                outcome = {"action": "void_invoice", **out}
            else:
                outcome = {"action": "none"}
            outcome["approved_by_buyer"] = data.get("approved_by", "")
            await s.billing.call("save_dispute", a2a_task_id=task_id, fields={"status": "resolved", "outcome": outcome})
            s.audit("agent", "resolution applied", outcome)
            await up.add_artifact(parts=[new_data_part(outcome)], name="resolution")
            await up.complete(message=new_text_message("Resolution applied. Dispute closed."))
            return

        if kind == "withdraw":
            await s.billing.call("save_dispute", a2a_task_id=task_id, fields={
                "status": "withdrawn_by_buyer", "outcome": {"note": data.get("note", "")}})
            await s.billing.call("set_invoice_status", invoice_number=record["invoice_number"], status="accepted")
            await up.complete(message=new_text_message("Buyer withdrew the dispute. Invoice stands."))
            return

        # escalate
        await s.billing.call("save_dispute", a2a_task_id=task_id, fields={
            "status": "escalated", "outcome": {"reason": data.get("reason", "")}})
        await s.billing.call("set_invoice_status", invoice_number=record["invoice_number"], status="disputed",
                             note="Escalated to account managers.")
        await up.add_artifact(parts=[new_data_part({"action": "escalated", "reason": data.get("reason", "")})],
                              name="resolution")
        await up.complete(message=new_text_message("Escalated to account managers on both sides."))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Disputes end by acceptance, withdrawal or escalation, not cancellation.")
