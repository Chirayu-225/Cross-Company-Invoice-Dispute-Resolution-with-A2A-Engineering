# Procure-to-Pay A2A: two companies' agents settle invoice disputes

Two companies, each with its own AI agent, database and MCP server. The supplier's agent sends
invoices; the buyer's agent checks them against its purchase orders and goods receipts (three-way
match). When something doesn't match, the two agents negotiate over **A2A** until they agree, a
person approves, or the case is escalated. Neither agent can see the other company's data.

```
        ACME RETAIL (buyer)                                 NOVA COMPONENTS (supplier)
 ┌──────────────────────────────┐                     ┌──────────────────────────────┐
 │ Accounts Payable Agent :8001 │  ◄── submit_invoice ─│ Accounts Receivable Agent    │
 │  - three-way match           │                      │                       :8002  │
 │  - negotiation policy        │ ── resolve_invoice ─►│  - dispute policy            │
 │  - approval limit            │     _dispute (multi- │  - credit notes / voids      │
 │        │ MCP (stdio)         │     turn A2A task)   │        │ MCP (stdio)         │
 │  ┌─────▼──────────┐          │                      │  ┌─────▼──────────────┐      │
 │  │ acme-erp       │ buyer.db │   A2A 1.0, JSON-RPC  │  │ nova-billing       │ supplier.db
 │  │ POs, GRNs,     │          │   + SSE streaming,   │  │ contracts, notices,│      │
 │  │ invoices       │          │   partner API keys   │  │ shipments, CNs     │      │
 │  └────────────────┘          │                      │  └────────────────────┘      │
 └──────────────────────────────┘                     └──────────────────────────────┘
                 ▲                                                   ▲
                 └────────── Streamlit dashboard :8501 (observer) ───┘
```

- **A2A between companies.** Each agent publishes an Agent Card at `/.well-known/agent-card.json`
  and accepts calls only with that company's partner key. A dispute is **one A2A task** that moves
  `submitted → working → input-required → … → completed`, staying open between negotiation rounds.
- **MCP inside each company.** Each agent reaches its own records only through its own MCP server,
  just as it would reach a real ERP or billing system.
- **Rules decide, LLM writes.** Every decision comes from plain, unit-tested policy code. The
  optional LLM (Gemini or Groq free tier) only writes the human-readable notes. Text from the other
  company is never used to make a decision, which blocks prompt injection across the trust boundary.

## Setup (Windows, macOS or Linux)

You need **Python 3.10 or newer**. Nothing in this project costs money.

```bash
# 1. Unzip, then open a terminal in the project folder
cd procure-a2a

# 2. Create a virtual environment
python -m venv .venv
.venv\Scripts\activate            # Windows (PowerShell or cmd)
# source .venv/bin/activate       # macOS / Linux

# 3. Install
pip install -r requirements.txt

# 4. (Optional) LLM keys for nicer notes
copy .env.example .env            # Windows
# cp .env.example .env            # macOS / Linux
#   then put GEMINI_API_KEY and/or GROQ_API_KEY in .env

# 5. Start both agents and the dashboard
python run_all.py
```

Open **http://localhost:8501**. Press `Ctrl+C` in the terminal to stop everything.

If PowerShell blocks `activate`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

### Other ways to run

| What | Command |
|---|---|
| Agents only (no UI) | `python run_all.py --no-ui` |
| Every scenario in the terminal (agents must be running) | `python -m scripts.demo` |
| Unit tests | `python -m pytest -q` |
| Each piece in its own terminal | `python -m supplier.main`, `python -m buyer.main`, `streamlit run dashboard/app.py` |
| Docker (each company in its own container) | `docker compose up --build` |
| Inspect an MCP server on its own | `npx @modelcontextprotocol/inspector python -m buyer.erp_mcp_server` |

## Demo script (about 3 minutes)

In the dashboard, click **Send** on each invoice in order:

| Invoice | What happens | Shows |
|---|---|---|
| INV-1001 | PO, receipt and invoice agree → approved for payment | Happy path, no LLM or dispute needed |
| INV-1002 | Billed ₹320 vs contract ₹300 → supplier offers ₹3,000 credit → auto-accepted | One-round A2A dispute, credit note issued |
| INV-1003 | Supplier cites price notice PN-07 → buyer counters (PO was placed before the notice) → supplier concedes ₹15,000 → **waits for a person** | Multi-round negotiation, task held in `input-required`, human approval |
| INV-1004 | Billed 100, received 90 → supplier's shipment shows 90 → ₹4,500 credit | Supplier checks its own logistics via MCP |
| INV-1005 | Same lines as INV-1001 → supplier voids it | Duplicate detection on both sides |
| INV-1006 | Buyer received 45, carrier POD says 50 → 3 rounds, no agreement → escalated | Bounded negotiation, escalation |
| INV-1007 | Turn on **Simulate supplier outage** first → buyer makes 3 attempts → invoice on hold | Failure handling |

Then approve INV-1003 in the **Human approval queue** and watch credit note CN-700x appear on the
supplier's side. The **A2A messages** tab shows the conversation from both companies' audit trails.
**Reset demo data** in the sidebar starts over.

If the supplier is unreachable while the buyer is accepting, withdrawing, escalating or rejecting, the
decision is saved (dispute status `supplier_unreachable`). Press **Retry** in the dashboard, or
`POST /ops/disputes/{id}/retry` on the buyer, once the supplier is back.

Try the trust boundary yourself: calling the A2A endpoint without the partner key fails.
```bash
curl -X POST http://127.0.0.1:8002/a2a -d "{}"          # → 401 unknown partner
curl http://127.0.0.1:8002/.well-known/agent-card.json  # → the public Agent Card
```

## Project map

```
common/
  a2a_kit.py        Agent Card builder, A2A server app, partner-key gate, streaming A2A client with retries
  mcp_tools.py      long-lived MCP client (stdio) with every tool call written to the audit trail
  llm.py            Gemini → Groq → template failover (writes notes only)
  store.py          SQLite helpers and the append-only audit trail
  config.py         settings, read from environment or .env
buyer/
  main.py           buyer server: A2A routes + /ops endpoints for the dashboard
  agent.py          invoice handling, negotiation loop, approval hold, finalisation
  policy.py         three-way match and how to answer each proposal (pure functions)
  erp_mcp_server.py MCP server: purchase orders, goods receipts, invoices, disputes
  db.py             schema and seed data
supplier/
  main.py, agent.py, policy.py, billing_mcp_server.py, db.py   (same layout)
dashboard/app.py    Streamlit observer
scripts/demo.py     runs all scenarios from the terminal
tests/              15 unit tests for both policies
```

### A2A messages used

All messages are JSON data parts. Buyer → supplier, inside one dispute task:

| `kind` | Sent when | Supplier replies |
|---|---|---|
| `dispute_open` | mismatch found | artifact `proposal`, state `input-required` |
| `counter` | buyer disagrees, attaches PO terms / goods receipt evidence | new `proposal`, `input-required` |
| `accept_proposal` | buyer accepts (or a person approved) | issues credit note or voids, artifact `resolution`, `completed` |
| `withdraw` | buyer finds the supplier was right | `completed` |
| `escalate` | rounds used up or a person rejected | `completed` with escalation |

Supplier → buyer: `{"kind": "invoice", ...}` to the `submit_invoice` skill; the buyer streams
progress back and ends with an `invoice_decision` artifact.

## Settings

All in `.env` (see `.env.example`): `AUTO_APPROVE_LIMIT` (₹10,000), `MAX_ROUNDS` (3), LLM keys and
model names, partner keys, and the two agents' URLs.

## Known limits (honest list for judges)

- The `/ops` endpoints that drive the dashboard have no login. They are for a local demo; put them
  behind authentication before sharing the app anywhere.
- Partner authentication is a shared API key per company. A production setup would use OAuth2 client
  credentials or mTLS, which A2A Agent Cards can also declare.
- Invoices arrive as structured JSON. Reading PDF invoices with an LLM would be the next step.
- In Docker the sidebar's Agent Card links use container names; open `localhost:8001` and `:8002` instead.
- Timings in the demo are from a simulation on one machine, not from real company systems.

## Ideas to extend

- Add a third agent (a logistics carrier) and let the buyer open a transit claim over A2A for INV-1006.
- Parse PDF invoices with Gemini, then run the same three-way match.
- Swap SQLite for Postgres, or expose the MCP servers over Streamable HTTP instead of stdio.
- Tracing with Langfuse or OpenTelemetry (the A2A SDK has an OpenTelemetry extra).
