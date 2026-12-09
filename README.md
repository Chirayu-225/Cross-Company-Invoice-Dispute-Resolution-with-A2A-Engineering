# Procure-to-Pay A2A: two companies' agents settle invoice disputes

[![ci](https://github.com/Chirayu-225/Cross-Company-Invoice-Dispute-Resolution-with-A2A-Engineering/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Chirayu-225/Cross-Company-Invoice-Dispute-Resolution-with-A2A-Engineering/actions)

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
- **Own records decide.** Neither side takes the other's word for a fact it can check itself. When the
  supplier cites a price notice, the buyer uses the date the notice reached *its* procurement desk, not
  the "sent" date the supplier quotes; the supplier checks the buyer's PO argument against *its own*
  sales order. A counterparty that backdates a document gains nothing (`tests/test_trust.py`).

## Engineering at a glance

| Concern | What the code does | Proof |
|---|---|---|
| Untrusted messages | Every A2A message is parsed into a strict Pydantic model (`common/messages.py`): identifiers match a pattern, amounts are positive, an invoice total must equal its lines, unknown fields are refused | `test_end_to_end.py`, `test_injection.py` |
| Prompt injection | Decisions ignore all free text (Hypothesis feeds attack strings into every note and remark); partner identifiers that reach a prompt cannot carry instructions; an LLM that obeys an attacker changes no decision | `test_injection.py` |
| Errors mid-dispute | A failing agent ends its A2A task as `failed` (never stuck in `working`), holds the invoice and escalates the open dispute | `test_failures.py` |
| Retries and duplicates | The invoice number is an idempotency key: a resent invoice gets the stored answer; the same number with different content is refused | `test_end_to_end.py` |
| Concurrency | MCP tool calls are serialised on each company's SQLite connection (several invoices can be in flight) | `test_concurrency.py` |
| Partner auth | Constant-time key check; an agent reachable from other machines refuses to start with a demo key | `test_security.py` |
| Staff auth | `/ops` needs a per-person token; an approval is recorded under the token's owner, never a name in the request; reset and outage controls exist only in `DEMO_MODE` | `test_security.py` |
| Audit | Append-only (SQLite triggers) and hash-chained; `/ops/audit/verify` finds the first edited or deleted row | `test_audit.py` |
| Tracing | One trace id follows an invoice through both companies' logs and audit trails (`/ops/trace/{id}`); `LOG_FORMAT=json` for log pipelines | `test_end_to_end.py` |
| Rule correctness | Property tests check thousands of generated invoices, POs and receipts (they found a real bug: billing more than was ordered used to be approved) | `test_properties.py` |
| Analytics | Each company exports its own records to Parquet (audit partitioned by day) and reports dispute KPIs | `test_analytics.py` |
| Load | `scripts/benchmark.py` drives hundreds of synthetic invoices through both real agents and checks every outcome; CI runs it | see [Benchmark](#benchmark) |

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
| All tests (81: unit, property, injection, end-to-end) | `pip install -r requirements-dev.txt`, then `python -m pytest -q` |
| Lint and type checks (as CI runs them) | `ruff check .` and `mypy` |
| Benchmark: N synthetic invoices through both agents | `python -m scripts.benchmark --invoices 200` |
| Analytics: export to Parquet, then report | `python -m analytics.export --company buyer`, then `python -m analytics.report --company buyer` |
| Each piece in its own terminal | `python -m supplier.main`, `python -m buyer.main`, `streamlit run dashboard/app.py` |
| Docker (each company in its own container) | `docker compose up --build` |
| Inspect an MCP server on its own | `npx @modelcontextprotocol/inspector python -m buyer.erp_mcp_server` |

## Demo script (about 3 minutes)

In the dashboard, click **Send** on each invoice in order:

| Invoice | What happens | Shows |
|---|---|---|
| INV-1001 | PO, receipt and invoice agree → approved for payment | Happy path, no LLM or dispute needed |
| INV-1002 | Billed ₹320 vs contract ₹300 → supplier offers ₹3,000 credit → auto-accepted | One-round A2A dispute, credit note issued |
| INV-1003 | Supplier cites price notice PN-07 → buyer's own log shows the notice arrived after its PO, so it counters → supplier's own sales order confirms the PO came first, so it concedes ₹15,000 → **waits for a person** | Multi-round negotiation checked against each side's own records, task held in `input-required`, human approval |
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
curl http://127.0.0.1:8001/ops/audit/verify             # → {"ok": true, ...}: the audit chain is intact
```

Every send returns a `trace_id`. `GET /ops/trace/{trace_id}` on either agent shows everything that company
recorded for that invoice, so the two audit trails can be read side by side.

### Running it for more than a local demo

On `127.0.0.1` everything works out of the box. On any other address (Docker, a server) the agents refuse to
start until you set, in `.env`: new `BUYER_PARTNER_KEY` / `SUPPLIER_PARTNER_KEY`, `OPS_USERS=name:token,...`
(who may approve), `OPS_TOKEN` for the dashboard, and `DEMO_MODE=false` to remove reset and outage controls.

## Project map

```
common/
  a2a_kit.py        Agent Card builder, A2A server app, partner-key and /ops gates, streaming A2A client with retries
  messages.py       strict models for every message that crosses the company boundary
  mcp_tools.py      long-lived MCP client (stdio) with every tool call written to the audit trail
  llm.py            Gemini → Groq → template failover (writes notes only)
  store.py          SQLite helpers, the hash-chained append-only audit trail, serialised MCP tools
  obs.py            logging (text or JSON) and the trace id that follows an invoice
  config.py         settings, read from environment or .env, and the fail-closed startup check
buyer/
  main.py           buyer server: A2A routes + /ops endpoints for the dashboard
  agent.py          invoice handling, negotiation loop, approval hold, finalisation
  policy.py         three-way match and how to answer each proposal (pure functions)
  erp_mcp_server.py MCP server: purchase orders, goods receipts, invoices, disputes
  db.py             schema and seed data
supplier/
  main.py, agent.py, policy.py, billing_mcp_server.py, db.py   (same layout)
dashboard/app.py    Streamlit observer
analytics/          Parquet export of one company's records, and the dispute report
scripts/demo.py     runs all scenarios from the terminal
scripts/benchmark.py  N synthetic invoices through both real agents: latency, outcomes, audit, analytics
scripts/harness.py  starts both agents on spare ports with their own data folder (tests and benchmark)
tests/              81 tests: policies, properties, trust, injection, failures, security, audit, end-to-end
.github/workflows/  CI: ruff, mypy, tests on Python 3.10 and 3.12, benchmark smoke run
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
model names, partner keys, `OPS_USERS` and `OPS_TOKEN`, `DEMO_MODE`, `LOG_FORMAT`, and the two agents' URLs.

## Optional Postgres backend

SQLite is the default and needs nothing. To keep both companies' records in Postgres instead, set `DB_URL`
**without a password** and give libpq the password through the environment:

```
export PGPASSWORD='<your-password>'          # PowerShell: $env:PGPASSWORD = '<your-password>'
export DB_URL=postgresql://postgres@localhost:5432/a2a
python run_all.py --no-ui
```

* Each company gets its own **schema** (`buyer`, `supplier`) in that database, so the trust boundary is the same
  as with two SQLite files. The database itself must already exist; the schemas are created on first start.
* The audit log is append-only and hash-chained on Postgres too: triggers raise an error on `UPDATE`, `DELETE`
  and `TRUNCATE`, and `/ops/audit/verify` recomputes the chain.
* Connections come from a small pool (`DB_POOL_MAX`, default 4 per process). The A2A SDK's own task store stays
  in SQLite files under `DATA_DIR`: its async driver for Postgres does not run on every platform.
* Never put the password in `DB_URL`, `.env.example`, compose files or CI. In the local, git-ignored `.env`
  a `PGPASSWORD=...` line is fine.
* Tests and benchmark: `python -m pytest -q --db=postgres` (database `a2a_test` on localhost, or set
  `A2A_TEST_PG_URL`; every test uses throwaway schemas) and
  `python -m scripts.benchmark --db-url postgresql://postgres@localhost:5432/a2a_test`.

## Benchmark

`python -m scripts.benchmark --invoices 200 --concurrency 4`: 200 synthetic invoices across six scenarios
(60% clean, billing errors, short shipments, proof-of-delivery disputes, late price notices, duplicates),
sent through both real agents over A2A with **no LLM calls** (template notes).

**These numbers come from a single local machine, one run, on 9 December 2026:** Windows 11 Home (10.0.26300,
64-bit), Intel Core i7-11800H (8 cores / 16 threads, 2.3 GHz), 15.7 GB RAM, Python 3.11.9, SQLite backend,
both agents and the load generator on that one machine. Your timings will differ, so quote your own run.

| Result | Value |
|---|---|
| Invoices / errors / outcomes different from their scenario | 200 / 0 / 0 |
| Throughput | 12.8 invoices per second (15.7 s wall) |
| Latency p50 / p95 / max | 0.27 s / 0.60 s / 1.26 s |
| Clean invoice p50 · proof-of-delivery dispute (escalated) p50 | 0.19 s · 0.52 s |
| Settled with no dispute (touchless) | 60.5% |
| Credit recovered, all auto-approved within the limit | ₹1,80,779 across 59 settlements |
| Audit rows written / chains verified | 2,598 buyer + 2,928 supplier / both intact |

The benchmark found a real bug on its first run: each MCP server shared one SQLite connection across
threads, so with several invoices in flight, tool calls interleaved and returned broken rows. The old demo
sent one invoice at a time and never hit it. Fixed, and pinned by `tests/test_concurrency.py`.

## Known limits (honest list for judges)

- Partner authentication is a shared API key per company. A production setup would use OAuth2 client
  credentials or mTLS, which A2A Agent Cards can also declare.
- `/ops` tokens are static strings from `.env`; a real deployment would use the company's single sign-on.
- A whole negotiation runs inside the supplier's `submit_invoice` call. Repeat submissions are safe
  (idempotent), but a long-running task with push notifications would suit slow human approvals better.
- Each company stores its data in SQLite. That keeps the demo free and dependency-light; one writer per
  company is plenty for it, and the benchmark shows where it sits. Postgres would be the next step for many
  concurrent agents.
- The audit chain is tamper-evident, not tamper-proof: someone who rewrites the whole file consistently
  is not detected unless `head_hash` from `/ops/audit/verify` was kept somewhere else.
- Invoices arrive as structured JSON. Reading PDF invoices with an LLM would be the next step.
- In Docker the sidebar's Agent Card links use container names; open `localhost:8001` and `:8002` instead.
- Benchmark timings come from one machine with simulated company systems, not from real ERPs.

## Ideas to extend

- Add a third agent (a logistics carrier) and let the buyer open a transit claim over A2A for INV-1006.
- Parse PDF invoices with Gemini, then run the same three-way match.
- Swap SQLite for Postgres, or expose the MCP servers over Streamable HTTP instead of stdio.
- Export the trace id as OpenTelemetry spans (the A2A SDK has an OpenTelemetry plugin) to see both
  companies' timings in Jaeger.
