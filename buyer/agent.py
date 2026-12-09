"""Buyer agent (Accounts Payable, Acme Retail).

A2A server skill: submit_invoice   - the supplier sends invoices here.
A2A client:        resolve_invoice_dispute on the supplier's agent, when an invoice does not match.
MCP client:        the buyer's own ERP (buyer.erp_mcp_server).
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from a2a.helpers import new_data_part, new_task_from_user_message, new_text_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import AgentSkill, TaskState

from buyer import db, policy
from common import a2a_kit, config, llm, messages, obs
from common.mcp_tools import MCPTools
from common.store import Audit, now

log = logging.getLogger("buyer")

SKILLS = [
    AgentSkill(
        id="submit_invoice",
        name="Submit invoice",
        description="Send a supplier invoice to Acme Retail accounts payable. The agent books it, runs a "
                    "three-way match (PO, goods receipt, invoice) and either approves it for payment or opens "
                    "a dispute with your dispute agent.",
        tags=["accounts-payable", "invoice", "procure-to-pay"],
        input_modes=["application/json"],
        output_modes=["application/json"],
        examples=['{"kind": "invoice", "invoice": {"invoice_number": "INV-1", "po_number": "PO-1", "lines": [...]}}'],
    )
]


def _decision(action: str, decided_by: str, message: dict, why: str = "") -> dict:
    """A decision that still has to reach the supplier. Saved as-is if the supplier is unreachable."""
    return {"action": action, "decided_by": decided_by, "decided_at": now(), "why": why, "message": message}


PARTNER_GAVE_UP = {"TASK_STATE_FAILED", "TASK_STATE_REJECTED", "TASK_STATE_CANCELED"}


def _same_outcome(action: str, reply: a2a_kit.Reply) -> bool:
    """Did the supplier's finished task end the way this decision would have ended it?"""
    done = reply.artifacts.get("resolution", {}).get("action")
    if action == "accept":
        return done in ("credit_note", "void_invoice", "none")
    if action == "withdraw":
        return done is None
    return done == "escalated"  # escalate, reject


class Buyer:
    """Everything the buyer company runs: audit trail, MCP connection to its ERP, and the negotiation logic."""

    def __init__(self) -> None:
        db.ensure()
        self.audit = Audit(db.DB_PATH)
        self.erp = MCPTools("buyer.erp_mcp_server", db.DB_PATH, self.audit)
        self.offline = False
        self.locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ helpers
    async def note(self, prompt: str, fallback: str) -> str:
        text, source = await asyncio.to_thread(llm.write, prompt, fallback)
        if source != "template":
            self.audit("llm", f"note written by {source}", {"text": text})
        return text

    async def send_to_supplier(self, data: dict, task_id: str | None, context_id: str | None, say) -> a2a_kit.Reply:
        self.audit("a2a-out", f"to supplier: {data['kind']}", {"task_id": task_id, "data": data})

        def on_event(kind, info):
            if kind == "status" and info.get("note"):
                say(f"Supplier: {info['note']}")
            if kind == "retry":
                step = "retrying"
                if info["final"]:
                    # A failed dispute_open or counter is escalated; anything else is saved for a retry.
                    step = ("giving up and escalating" if data["kind"] in ("dispute_open", "counter")
                            else "giving up and saving the message for retry")
                self.audit("a2a-out", f"supplier unreachable, {step}", info)
                say(f"Supplier agent not reachable (attempt {info['attempt']}), {step}...")

        reply = await a2a_kit.send(config.SUPPLIER_URL, config.SUPPLIER_PARTNER_KEY, data,
                                   task_id=task_id, context_id=context_id, on_event=on_event)
        reply.artifacts = a2a_kit.num(reply.artifacts)
        self.audit("a2a-in", f"supplier task {reply.state}",
                   {"task_id": reply.task_id, "artifacts": reply.artifacts})
        return reply

    # ------------------------------------------------------------------ main flow
    async def handle_invoice(self, inv: dict, say) -> dict:
        """Book, match and settle one invoice. The invoice number is the idempotency key: a repeated
        submission (for example the supplier's client retrying after a timeout) gets the stored answer,
        and is never matched or disputed a second time."""
        number = inv["invoice_number"]
        booked = await self.erp.call("record_invoice", invoice_number=number, supplier=inv.get("supplier") or db.SUPPLIER,
                                     po_number=inv["po_number"], invoice_date=inv["invoice_date"],
                                     lines=inv["lines"], total=inv["total"], trace_id=obs.trace_id() or "")
        if not booked["recorded"]:
            return self._replay(number, booked)
        try:
            result = await self._process(inv, say)
        except Exception as exc:
            await self._hold_after_error(number, exc)
            raise
        await self.erp.call("save_invoice_decision", invoice_number=number, decision=result)
        return result

    def _replay(self, number: str, booked: dict) -> dict:
        if not booked.get("same_content"):
            self.audit("agent", f"refused {number}: number already used for a different invoice", {})
            return {"invoice_number": number, "decision": "rejected_conflict",
                    "note": "This invoice number is already booked with different lines or total."}
        if booked.get("decision"):
            self.audit("agent", f"repeat submission of {number}: returned the stored decision", {})
            return {**booked["decision"], "replayed": True, "invoice_status": booked["status"]}
        return {"invoice_number": number, "decision": "in_progress",
                "note": "Already received and still being processed.", "invoice_status": booked["status"]}

    async def _hold_after_error(self, number: str, exc: Exception) -> None:
        """Something broke mid-way. Leave nothing half-done: hold the invoice, end any open dispute with
        the supplier (escalate), and remember the answer so a repeat submission gets the same one."""
        error = f"{type(exc).__name__}: {exc}"[:300]
        log.exception("invoice %s failed", number)
        self.audit("agent", f"processing {number} failed; held for a person", {"error": error})
        try:
            await self.erp.call("set_invoice_status", invoice_number=number, status="on_hold",
                                note="The agent hit an error; a person must review this invoice.")
            d = await self.erp.call("get_dispute_for_invoice", invoice_number=number)
            if d.get("found") and d["status"] in ("open", "negotiating"):
                if d.get("a2a_task_id"):
                    await self.deliver(d["dispute_id"], _decision(
                        "escalate", "agent", {"kind": "escalate", "reason": "Buyer agent error; people will take over."},
                        "agent error"), lambda _m: None)
                else:
                    await self.erp.call("upsert_dispute", dispute_id=d["dispute_id"], fields={
                        "status": "escalated", "outcome": {"why": "agent error", "error": error}})
            await self.erp.call("save_invoice_decision", invoice_number=number, decision={
                "invoice_number": number, "decision": "on_hold", "why": "held for a person after an agent error"})
        except Exception:
            log.exception("could not finish holding %s after an error", number)

    async def _process(self, inv: dict, say) -> dict:
        number = inv["invoice_number"]
        say(f"Booked {number}. Running three-way match against {inv['po_number']}.")
        po = await self.erp.call("get_purchase_order", po_number=inv["po_number"])
        grn = await self.erp.call("get_goods_receipt", po_number=inv["po_number"])
        earlier = await self.erp.call("find_invoices_for_po", po_number=inv["po_number"])
        match = policy.three_way_match(inv, po, grn, earlier)
        self.audit("agent", f"three-way match: {match['status']}", {"invoice": number, **match})

        if match["status"] == "match":
            await self.erp.call("set_invoice_status", invoice_number=number, status="approved_for_payment",
                                note="PO, receipt and invoice agree.", match_result=match)
            say("PO, goods receipt and invoice agree. Approved for payment.")
            return {"invoice_number": number, "decision": "approved_for_payment", "amount_payable": inv["total"]}

        dispute_id = f"DSP-{uuid.uuid4().hex[:8].upper()}"
        await self.erp.call("set_invoice_status", invoice_number=number, status="disputed",
                            note="; ".join(match["issues"]), match_result=match)
        await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
            "invoice_number": number, "type": match["type"], "status": "open",
            "claim_amount": match["claim_amount"], "rounds": 0})
        say(f"Mismatch ({match['type']}): {'; '.join(match['issues'])}. Opening dispute {dispute_id}.")
        result = await self.negotiate(dispute_id, inv, match, po, grn, say)
        return {"invoice_number": number, "dispute_id": dispute_id, **result}

    async def _check_proposal(self, dispute_id: str, inv: dict, reply: a2a_kit.Reply,
                              say) -> tuple[dict | None, dict | None]:
        """(proposal, None) when the supplier's proposal is well formed. (None, result) when the dispute
        ended here instead: the supplier's task failed, or its proposal did not fit the agreed format
        (escalated to people, never guessed at)."""
        if reply.state in PARTNER_GAVE_UP:
            return None, await self._unreachable(dispute_id, inv, f"supplier task ended: {reply.state}", say,
                                                 why="supplier agent could not process the dispute")
        try:
            return messages.parse_proposal(reply.artifacts.get("proposal") or {}), None
        except messages.ValidationError as exc:
            why = f"Supplier proposal did not match the agreed format ({messages.short_error(exc)})."
            self.audit("a2a-in", "refused malformed proposal", {"dispute": dispute_id, "error": why})
            return None, await self.deliver(dispute_id, _decision(
                "escalate", "agent", {"kind": "escalate", "reason": "Malformed proposal; people will take over."},
                why), say)

    async def _notices_for(self, proposal: dict) -> dict[str, dict]:
        """Look up, in OUR records, every price notice the supplier's proposal points to."""
        out = {}
        for ev in proposal.get("evidence", []):
            if ev.get("type") == "price_notice":
                found = await self.erp.call("get_price_notice_received", notice_id=ev["notice_id"])
                if found.get("found"):
                    out[ev["notice_id"]] = found
        return out

    async def negotiate(self, dispute_id: str, inv: dict, match: dict, po: dict, grn: dict, say) -> dict:
        lock = self.locks.setdefault(dispute_id, asyncio.Lock())
        async with lock:
            dispute = {"dispute_id": dispute_id, "type": match["type"], "claim_amount": match["claim_amount"]}
            opening_note = await self.note(
                f"Explain to the supplier why invoice {inv['invoice_number']} cannot be paid as billed. "
                f"Facts: {match['issues']}. Amount in question: INR {match['claim_amount']:,.2f}.",
                f"Invoice {inv['invoice_number']} does not match our records: {'; '.join(match['issues'])}. "
                f"Amount in question: INR {match['claim_amount']:,.2f}.")
            try:
                reply = await self.send_to_supplier({
                    "kind": "dispute_open", "dispute_id": dispute_id, "invoice_number": inv["invoice_number"],
                    "po_number": inv["po_number"], "type": match["type"], "issues": match["issues"],
                    "lines": match["lines"], "claim_amount": match["claim_amount"], "note": opening_note,
                }, None, None, say)
            except ConnectionError as exc:
                return await self._unreachable(dispute_id, inv, str(exc), say)

            rounds = 1
            await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
                "a2a_task_id": reply.task_id, "a2a_context_id": reply.context_id, "rounds": rounds,
                "status": "negotiating", "last_proposal": reply.artifacts.get("proposal", {})})

            while True:
                proposal, ended = await self._check_proposal(dispute_id, inv, reply, say)
                if proposal is None:
                    return ended or {"decision": "escalated"}
                notices = await self._notices_for(proposal)
                decision = policy.respond_to_proposal(dispute, proposal, rounds, po, grn, notices)
                self.audit("agent", f"round {rounds}: {decision['action']}", {"dispute": dispute_id,
                           "proposal": proposal, "decision": decision})
                say(f"Round {rounds}: supplier proposed {proposal.get('resolution', {})}; buyer decides to {decision['action']}.")

                if decision["action"] == "accept":
                    amount = decision["amount"]
                    if policy.needs_human(amount):
                        summary = await self.note(
                            f"Write a 2-sentence summary for a finance approver. Dispute {dispute_id} on invoice "
                            f"{inv['invoice_number']}: supplier offers a credit of INR {amount:,.2f} after "
                            f"{rounds} rounds. Reason: {decision['why']}",
                            f"Supplier offers a credit note of INR {amount:,.2f} on {inv['invoice_number']} after "
                            f"{rounds} round(s). It is above the INR {config.AUTO_APPROVE_LIMIT:,.0f} auto-approve "
                            f"limit, so a person must approve.")
                        await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
                            "status": "pending_approval", "agreed_amount": amount, "approver_summary": summary})
                        await self.erp.call("set_invoice_status", invoice_number=inv["invoice_number"],
                                            status="on_hold", note="Waiting for human approval of the agreed credit.")
                        say(f"Agreed credit INR {amount:,.2f} is above the limit. Waiting for a person to approve.")
                        return {"decision": "pending_approval", "agreed_credit": amount, "rounds": rounds}
                    return await self.finalize(dispute_id, approved_by="agent (within limit)", say=say)

                if decision["action"] == "counter":
                    text = await self.note(
                        f"Write a reply to the supplier rejecting their position. Our reason: {decision['why']}",
                        decision["why"])
                    try:
                        reply = await self.send_to_supplier({
                            "kind": "counter", "evidence": decision["evidence"],
                            "requested_amount": decision["requested_amount"], "note": text},
                            reply.task_id, reply.context_id, say)
                    except ConnectionError as exc:
                        return await self._unreachable(dispute_id, inv, str(exc), say)
                    rounds += 1
                    await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
                        "rounds": rounds, "last_proposal": reply.artifacts.get("proposal", {})})
                    continue

                if decision["action"] == "withdraw":
                    return await self.deliver(dispute_id, _decision(
                        "withdraw", "agent", {"kind": "withdraw", "note": decision["why"]}, decision["why"]), say)

                # escalate
                return await self.deliver(dispute_id, _decision(
                    "escalate", "agent", {"kind": "escalate", "reason": decision["why"]}, decision["why"]), say)

    async def finalize(self, dispute_id: str, approved_by: str, say=lambda _m: None) -> dict:
        """Tell the supplier we accept its last proposal; it issues the credit note or voids the invoice."""
        return await self.deliver(dispute_id, _decision(
            "accept", approved_by, {"kind": "accept_proposal", "approved_by": approved_by}), say)

    async def reject_by_human(self, dispute_id: str, who: str) -> dict:
        why = f"Proposal rejected by approver {who}."
        return await self.deliver(dispute_id, _decision("reject", who, {"kind": "escalate", "reason": why}, why),
                                  lambda _m: None)

    # ------------------------------------------------------------------ people's clicks
    # Each returns None if the dispute is not in the right state. The lock stops a double click
    # from sending the same decision twice.
    async def approve(self, dispute_id: str, who: str) -> dict | None:
        async with self.locks.setdefault(dispute_id, asyncio.Lock()):
            d = await self.erp.call("get_dispute", dispute_id=dispute_id)
            if not d.get("found") or d["status"] != "pending_approval":
                return None
            self.audit("human", f"{who} approved {dispute_id}", {"amount": d["agreed_amount"]})
            return await self.finalize(dispute_id, approved_by=who)

    async def reject(self, dispute_id: str, who: str) -> dict | None:
        async with self.locks.setdefault(dispute_id, asyncio.Lock()):
            d = await self.erp.call("get_dispute", dispute_id=dispute_id)
            if not d.get("found") or d["status"] != "pending_approval":
                return None
            self.audit("human", f"{who} rejected {dispute_id}", {})
            return await self.reject_by_human(dispute_id, who)

    async def retry(self, dispute_id: str, who: str) -> dict | None:
        async with self.locks.setdefault(dispute_id, asyncio.Lock()):
            d = await self.erp.call("get_dispute", dispute_id=dispute_id)
            if not d.get("found") or d["status"] != "supplier_unreachable" or not d.get("pending_message"):
                return None
            pending = d["pending_message"]
            self.audit("human", f"{who} retried {dispute_id}", {"pending": pending})
            return await self.deliver(dispute_id, pending, lambda _m: None)

    # ------------------------------------------------------------------ delivering a decision
    async def deliver(self, dispute_id: str, pending: dict, say) -> dict:
        """Send a decision to the supplier and book the result, or save it if the supplier is unreachable."""
        d = await self.erp.call("get_dispute", dispute_id=dispute_id)
        try:
            reply = None
            if d["status"] == "supplier_unreachable":
                reply = await self._already_done(d, pending["action"])
            if reply is None:
                reply = await self.send_to_supplier(pending["message"], d["a2a_task_id"], d["a2a_context_id"], say)
                if reply.state != "TASK_STATE_COMPLETED":
                    raise ConnectionError(f"supplier did not complete the task: {reply.state}")
        except ConnectionError as exc:
            return await self._save_for_retry(dispute_id, d, pending, str(exc), say)
        return await self._apply(dispute_id, d, pending, reply, say)

    async def _already_done(self, d: dict, action: str) -> a2a_kit.Reply | None:
        """The supplier may have acted on an earlier send whose answer never reached us. If so, use that
        answer: sending again would be refused, and must not produce a second credit note."""
        try:
            reply = await a2a_kit.fetch_task(config.SUPPLIER_URL, config.SUPPLIER_PARTNER_KEY, d["a2a_task_id"])
        except Exception:
            return None  # still unreachable; the normal send makes its 3 attempts
        reply.artifacts = a2a_kit.num(reply.artifacts)
        if reply.state != "TASK_STATE_COMPLETED" or not _same_outcome(action, reply):
            return None
        self.audit("a2a-in", "supplier had already completed this task, not re-sending",
                   {"task_id": reply.task_id, "artifacts": reply.artifacts})
        return reply

    async def _save_for_retry(self, dispute_id: str, d: dict, pending: dict, error: str, say) -> dict:
        who, action = pending["decided_by"], pending["action"]
        await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
            "status": "supplier_unreachable", "pending_message": pending,
            "outcome": {"why": "supplier agent unreachable", "error": error}})
        await self.erp.call("set_invoice_status", invoice_number=d["invoice_number"], status="on_hold",
                            note=f"Supplier agent unreachable. Decision '{action}' by {who} is saved; retry to send it.")
        self.audit("agent" if who.startswith("agent") else "human",
                   f"decision '{action}' by {who} saved, supplier unreachable",
                   {"dispute": dispute_id, "decided_by": who, "decision": action,
                    "decided_at": pending["decided_at"], "message": pending["message"], "error": error})
        say("Supplier agent unreachable after 3 attempts. Decision saved; retry from the dashboard.")
        return {"decision": "supplier_unreachable", "pending_action": action, "rounds": d["rounds"]}

    async def _apply(self, dispute_id: str, d: dict, pending: dict, reply: a2a_kit.Reply, say) -> dict:
        """The supplier has the decision: update our dispute and invoice."""
        action, who, why = pending["action"], pending["decided_by"], pending["why"]
        inv_no = d["invoice_number"]

        async def book(dispute: dict, status: str, note: str) -> None:
            await self.erp.call("upsert_dispute", dispute_id=dispute_id,
                                fields={**dispute, "pending_message": None})
            await self.erp.call("set_invoice_status", invoice_number=inv_no, status=status, note=note)

        if action == "accept":
            res = reply.artifacts.get("resolution", {})
            if res.get("action") == "void_invoice":
                status, note = "rejected_duplicate", f"Supplier voided {inv_no} as a duplicate."
            else:
                status, note = "approved_for_payment", (f"Pay net of credit note {res.get('cn_number')} "
                                                         f"(INR {res.get('amount', 0):,.2f}).")
            await book({"status": "resolved", "agreed_amount": res.get("amount", 0),
                        "outcome": {**res, "approved_by": who}}, status, note)
            self.audit("agent", f"dispute {dispute_id} resolved", {"resolution": res, "approved_by": who})
            say(f"Resolved: {note}")
            return {"decision": "resolved", "resolution": res, "invoice_status": status, "rounds": d["rounds"]}

        if action == "withdraw":
            await book({"status": "withdrawn", "outcome": {"why": why}}, "approved_for_payment", why)
            return {"decision": "approved_for_payment", "why": why, "rounds": d["rounds"]}

        if action == "escalate":
            await book({"status": "escalated", "outcome": {"why": why}}, "on_hold",
                       "Escalated to people on both sides: " + why)
            say(f"Escalated to people: {why}")
            return {"decision": "escalated", "why": why, "rounds": d["rounds"]}

        await book({"status": "rejected_by_approver", "outcome": {"rejected_by": who}}, "on_hold",
                   f"Approver {who} rejected the proposed settlement.")
        return {"decision": "rejected_by_approver"}

    async def _unreachable(self, dispute_id: str, inv: dict, error: str, say,
                           why: str = "supplier agent unreachable") -> dict:
        await self.erp.call("upsert_dispute", dispute_id=dispute_id, fields={
            "status": "escalated", "outcome": {"why": why, "error": error}})
        await self.erp.call("set_invoice_status", invoice_number=inv["invoice_number"], status="on_hold",
                            note=f"{why[:1].upper()}{why[1:]}; escalated to a person.")
        self.audit("agent", f"{why}, escalated", {"dispute": dispute_id, "error": error})
        say(f"{why[:1].upper()}{why[1:]}. Invoice on hold, escalated to a person.")
        return {"decision": "escalated", "why": why}


class BuyerExecutor(AgentExecutor):
    """A2A entry point: one task per invoice received."""

    def __init__(self, buyer: Buyer):
        self.buyer = buyer

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None:  # the SDK always sends one; refuse to guess if it ever does not
            raise ValueError("A2A request without a message")
        task = context.current_task or new_task_from_user_message(context.message)
        if not context.current_task:
            await event_queue.enqueue_event(task)
        up = TaskUpdater(event_queue, task.id, task.context_id)
        raw = a2a_kit.num(a2a_kit.first_data(context.message.parts))
        obs.set_trace(raw.get("trace_id"))
        self.buyer.audit("a2a-in", f"from supplier: {str(raw.get('kind', 'unknown'))[:40]}", {"task_id": task.id, "data": raw})

        try:
            data = messages.parse_invoice_message(raw)
        except messages.ValidationError as exc:
            why = messages.short_error(exc)
            self.buyer.audit("a2a-in", "refused malformed invoice message", {"task_id": task.id, "error": why})
            await up.reject(message=new_text_message(f"Invoice refused: {why}"))
            return

        async def emit(text: str) -> None:
            await up.update_status(TaskState.TASK_STATE_WORKING, message=new_text_message(text))

        pending: list[asyncio.Task] = []
        say = lambda text: pending.append(asyncio.ensure_future(emit(text)))  # noqa: E731
        await up.start_work(message=new_text_message("Invoice received by Acme accounts payable agent."))
        try:
            result = await self.buyer.handle_invoice(data["invoice"], say)
        except Exception:
            # Never leave the task hanging in 'working': the supplier is told, and the invoice is on hold.
            await asyncio.gather(*pending, return_exceptions=True)
            await up.failed(message=new_text_message(
                "Acme's agent could not process this invoice automatically. It is on hold for a person."))
            return
        await asyncio.gather(*pending)
        await up.add_artifact(parts=[new_data_part(result)], name="invoice_decision")
        await up.complete(message=new_text_message(f"Decision: {result['decision']}"))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Invoices cannot be cancelled once submitted.")
