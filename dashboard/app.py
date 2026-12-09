"""Demo dashboard: buyer on the left, supplier on the right, the A2A conversation in between.

    streamlit run dashboard/app.py

The dashboard is an observer for the demo. It talks to each company only through that company's
own /ops endpoints; the two agents talk to each other only over A2A.
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import config, net  # noqa: E402

B, S = config.BUYER_URL, config.SUPPLIER_URL
# Sent to each company's /ops endpoints. The agents record approvals under the name that owns this token.
HEADERS = {"Authorization": f"Bearer {config.OPS_TOKEN}"} if config.OPS_TOKEN else {}
st.set_page_config(page_title="Procure-to-Pay A2A", layout="wide")


def get(url: str) -> dict | None:
    try:
        r = httpx.get(url, headers=HEADERS, timeout=10, verify=net.ssl_context())
        if r.status_code == 401:
            st.error("The agent refused the dashboard's token. Set OPS_TOKEN to one of the OPS_USERS tokens.")
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def post(url: str, body: dict | None = None) -> dict:
    try:
        return httpx.post(url, json=body or {}, headers=HEADERS, timeout=180, verify=net.ssl_context()).json()
    except Exception as exc:
        return {"error": str(exc)}


buyer, supplier = get(f"{B}/ops/state"), get(f"{S}/ops/state")

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Agents")
    for name, url, state in (("Buyer: Acme Retail", B, buyer), ("Supplier: Nova Components", S, supplier)):
        ok = state is not None
        st.markdown(f"**{name}**  \n{'🟢 running' if ok else '🔴 not reachable'}"
                    + (" · ⚠️ simulated outage" if ok and state.get("offline") else ""))
        st.caption(f"[Agent Card]({url}/.well-known/agent-card.json)")
    if not (buyer and supplier):
        st.error("Start both agents first: `python run_all.py`")
        st.stop()
    st.divider()
    st.caption(f"LLM notes: {', '.join(buyer['llm'])}")
    st.caption(f"Auto-approve limit: INR {buyer['auto_approve_limit']:,.0f} · Max rounds: {buyer['max_rounds']}")
    st.divider()
    outage = st.toggle("Simulate supplier outage", value=supplier["offline"],
                       help="The supplier's A2A endpoint returns 503, so the buyer's dispute calls fail.")
    if outage != supplier["offline"]:
        post(f"{S}/ops/offline", {"on": outage})
        st.rerun()
    if st.button("Reset demo data", width="stretch"):
        post(f"{B}/ops/reset"), post(f"{S}/ops/reset")
        st.session_state.pop("last", None)
        st.session_state.pop("flash", None)
        st.rerun()
    if st.button("Refresh", width="stretch"):
        st.rerun()

st.title("Procure-to-Pay: two companies, two agents, one A2A channel")
st.caption("Acme Retail (buyer) and Nova Components (supplier) each run their own agent, database and MCP server. "
           "They share nothing except A2A messages.")

# ------------------------------------------------------------------ step 1: supplier sends invoices
st.subheader("1 · Supplier's billing clerk sends an invoice")
drafts = supplier["invoices"]
cols = st.columns(len(drafts))
for col, inv in zip(cols, drafts, strict=True):
    with col:
        st.markdown(f"**{inv['invoice_number']}**  \n{inv['customer_po']} · INR {inv['total']:,.0f}")
        st.caption(inv["status"])
        if st.button("Send", key=f"send-{inv['invoice_number']}", disabled=inv["status"] != "draft",
                     width="stretch"):
            with st.spinner(f"Agents working on {inv['invoice_number']}..."):
                st.session_state["last"] = (inv["invoice_number"], post(f"{S}/ops/invoices/{inv['invoice_number']}/send"))
            st.rerun()
with st.expander("What each invoice tests"):
    from supplier.db import SEED_INVOICES  # scenario notes are for people only; the agents never read them
    for number, po, _d, _l, note in SEED_INVOICES:
        st.markdown(f"- **{number}** ({po}): {note}")

if "last" in st.session_state:
    number, out = st.session_state["last"]
    res = out.get("result", {})
    box = st.success if res.get("decision") in ("approved_for_payment", "resolved") else st.warning
    box(f"{number} → **{res.get('decision', out.get('error', 'error'))}**")
    with st.expander("Live progress streamed back over A2A", expanded=True):
        for line in out.get("progress", []):
            st.markdown(f"- {line}")

# ------------------------------------------------------------------ step 2: approvals
def decide(dispute_id: str, action: str) -> None:
    """Approve, reject or retry, and remember what to tell the user after the page reloads."""
    out = post(f"{B}/ops/disputes/{dispute_id}/{action}", {"approver": "finance.manager"})
    if out.get("decision") == "supplier_unreachable":
        st.session_state["flash"] = (st.warning, f"{dispute_id}: the supplier agent is unreachable. "
                                                 "Your decision is saved; press Retry once the supplier is back.")
    elif "error" in out:
        st.session_state["flash"] = (st.error, f"{dispute_id}: {out['error']}")
    else:
        st.session_state["flash"] = (st.success, f"{dispute_id} → {out.get('decision')}")
    st.rerun()


pending = [d for d in buyer["disputes"] if d["status"] == "pending_approval"]
stuck = [d for d in buyer["disputes"] if d["status"] == "supplier_unreachable"]
st.subheader("2 · Human approval queue (buyer)")
if "flash" in st.session_state:
    box, text = st.session_state.pop("flash")
    box(text)
if not pending and not stuck:
    st.caption("Nothing waiting. Credits above the limit appear here.")
for d in pending:
    with st.container(border=True):
        st.markdown(f"**{d['dispute_id']}** on {d['invoice_number']} · agreed credit "
                    f"**INR {d['agreed_amount']:,.2f}** after {d['rounds']} round(s)")
        st.write(d["approver_summary"])
        a, r, _ = st.columns([1, 1, 4])
        if a.button("Approve", key=f"ap-{d['dispute_id']}", type="primary"):
            decide(d["dispute_id"], "approve")
        if r.button("Reject", key=f"rj-{d['dispute_id']}"):
            decide(d["dispute_id"], "reject")

for d in stuck:
    p = d["pending_message"]
    with st.container(border=True):
        st.markdown(f"⚠️ **{d['dispute_id']}** on {d['invoice_number']} · **not yet sent to the supplier**")
        st.write(f"Decision '{p['action']}' by {p['decided_by']} at {p['decided_at']} is saved. "
                 "The supplier agent was unreachable.")
        if st.button("Retry", key=f"rt-{d['dispute_id']}", type="primary"):
            decide(d["dispute_id"], "retry")

# ------------------------------------------------------------------ step 3: both companies side by side
st.subheader("3 · Each company's own view")
left, right = st.columns(2)

with left:
    st.markdown("### 🏬 Acme Retail (buyer)")
    st.caption("MCP tools: " + ", ".join(buyer["mcp_tools"]))
    if buyer["invoices"]:
        st.markdown("**Invoice ledger**")
        st.dataframe(pd.DataFrame([{k: i[k] for k in ("invoice_number", "po_number", "total", "status", "note")}
                                   for i in buyer["invoices"]]), hide_index=True, width="stretch")
    if buyer["disputes"]:
        st.markdown("**Disputes**")
        st.dataframe(pd.DataFrame([{"dispute": d["dispute_id"], "invoice": d["invoice_number"], "type": d["type"],
                                    "claim": d["claim_amount"], "agreed": d["agreed_amount"], "rounds": d["rounds"],
                                    "status": d["status"]} for d in buyer["disputes"]]),
                     hide_index=True, width="stretch")

with right:
    st.markdown("### 🏭 Nova Components (supplier)")
    st.caption("MCP tools: " + ", ".join(supplier["mcp_tools"]))
    st.markdown("**Invoices**")
    st.dataframe(pd.DataFrame([{k: i[k] for k in ("invoice_number", "customer_po", "total", "status")}
                               for i in supplier["invoices"]]), hide_index=True, width="stretch")
    if supplier["credit_notes"]:
        st.markdown("**Credit notes issued**")
        st.dataframe(pd.DataFrame(supplier["credit_notes"]), hide_index=True, width="stretch")

# ------------------------------------------------------------------ step 4: audit trails
st.subheader("4 · Audit trails")
tab_flow, tab_b, tab_s = st.tabs(["A2A messages (both sides)", "Buyer audit", "Supplier audit"])


def table(events: list[dict]) -> pd.DataFrame:
    return pd.DataFrame([{"time": e["ts"][11:19], "actor": e["actor"], "event": e["event"],
                          "detail": str(e["detail"])[:240]} for e in events])


with tab_flow:
    flow = [{**e, "side": "Acme"} for e in buyer["audit"] if e["actor"].startswith("a2a")] + \
           [{**e, "side": "Nova"} for e in supplier["audit"] if e["actor"].startswith("a2a")]
    flow.sort(key=lambda e: (e["ts"], e["id"]), reverse=True)
    if flow:
        df = table(flow)
        df.insert(1, "side", [e["side"] for e in flow])
        st.dataframe(df, hide_index=True, width="stretch")
with tab_b:
    st.dataframe(table(buyer["audit"]), hide_index=True, width="stretch")
with tab_s:
    st.dataframe(table(supplier["audit"]), hide_index=True, width="stretch")
