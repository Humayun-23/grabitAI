# grabitAI — AI-Native Agentic Commerce Layer

[![Track](https://img.shields.io/badge/Razorpay%20Buildathon-Track%2001%3A%20AI%20Growth%20%26%20Agentic%20Commerce-blue?style=flat-square)](https://razorpay.com)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17%20(asyncpg)-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://www.postgresql.org)
[![Redis](https://img.shields.io/badge/Redis-7%20(Pub%2FSub)-DC382D?style=flat-square&logo=redis&logoColor=white)](https://redis.io)
[![Razorpay](https://img.shields.io/badge/Razorpay-Test%20Mode-0C2340?style=flat-square&logo=razorpay&logoColor=white)](https://razorpay.com)
[![MCP](https://img.shields.io/badge/MCP-Model%20Context%20Protocol-8A2BE2?style=flat-square)](https://modelcontextprotocol.io)
[![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)

> **"Traditional e-commerce is designed for humans to browse. grabitAI is designed for AI to understand, decide, and transact."**

grabitAI transforms ordinary merchant catalogs into machine-readable commerce interfaces and gives autonomous AI buyers a safe, bounded, and gated transaction layer to execute real purchases through Razorpay test mode.

---

## 🎯 The Buildathon Challenge: Track 01 — AI Growth & Agentic Commerce

> **THE BAR:** *Every money action must be explainable, bounded, and gated. Must show the audit trail. Must show one failure handled gracefully.*

grabitAI was architected specifically to fulfill **THE BAR** while simultaneously demonstrating **Layer 2.5 merchant revenue growth**:

| Requirement | How grabitAI Fulfills It | Live Verification |
|---|---|---|
| **Explainable** | Intent parsed into normalized mathematical weights → deterministic weighted-rubric scoring in [`optimizer.py`](backend/app/services/optimizer.py) with exact per-candidate arithmetic breakdowns (battery, price, gaming, returns, reliability). | `optimizer_scored` event with full score breakdown in the live audit stream. |
| **Bounded** | Delegated spend ceilings enforced deterministically via **Ed25519-signed mandates** (AP2 / x402 analog). The gate halts any overspend immediately. | Scenario 2: Cap breach ₹2,000 blocks ₹5,480 laptop; zero stock reserved, zero money moved. |
| **Bounded Against Rogue Agent** | The mandate signature is verified cryptographically before every transaction. A self-dealing agent modifying its spend limit in the DB gets halted before the gate. | Scenario 4: `mandate_invalid` event stops execution cold. |
| **Gated (Zero-Import Rule)** | **Hard Architectural Isolation:** The AI buyer, intent parser, and optimizer have **zero Razorpay imports**. Money only moves through `ProposedAction` → `policy_engine.authorize()` → `transaction_controller.execute()`. | Verified structurally by automated test `test_hard_architectural_rule`. |
| **Audit Trail** | Append-only audit ledger with monotonic sequence numbers, real-time WebSocket broadcast, and a **SHA-256 tamper-evident hash chain** (`GENESIS` → linked event hashes). | Live at `/static/audit.html`; verified via `GET /api/audit/verify/{session_id}`. |
| **Graceful Failure** | Resilient against three distinct failure vectors: user jailbreak, rogue agent tampering, and forged webhook replay (`payment_failed` releases reserved stock with zero limbo). | Full suite in `tests/test_policy_abuse.py` and `tests/test_refunds.py`. |
| **Merchant Revenue Growth** | **Layer 2.5 Upsell Pass:** Algorithmic complement pairing (in-stock accessory sleeve) offered honestly without auto-adding. Increases merchant Average Order Value (AOV) by **+6.7%**. | Real-time merchant dashboard at `/static/merchant.html`. |
| **Foreign Agent Interop** | Official **Model Context Protocol (MCP)** server mounted at `/mcp`. External agents (Claude Desktop, Cursor, scripts) can search, inspect, evaluate, and purchase. | Scenario 5 & `python -m app.scripts.mcp_demo`. |

---

## 🏛️ System Architecture

```mermaid
flowchart TD
    subgraph Buyer ["1. AI Buyer Layer (Unprivileged)"]
        User["User Shopping Intent"] --> Intent["intent_extraction.py<br/>(LLM-parsed weights)"]
        Intent --> Optimizer["optimizer.py<br/>(Pure Arithmetic Rubric)"]
        ExternalAgent["External AI Agent<br/>(via MCP /mcp)"] --> MCP["mcp_tools.py<br/>(Read Catalog & Pitch)"]
    end

    subgraph Boundary ["Hard Import Boundary (Zero Payment Imports)"]
        Optimizer --> Proposed["ProposedAction<br/>(DB-verified price & variant)"]
        MCP --> Proposed
    end

    subgraph Security ["2. Cryptographic Security & Policy Gate"]
        Mandate["Ed25519 Mandate Verification<br/>(mandate_signing.py)"] --> Policy["policy_engine.py<br/>(Spend Cap, Categories, Verification)"]
        Proposed --> Mandate
    end

    subgraph Controller ["3. Transaction Controller & Settlement"]
        Policy -- "Authorized" --> TxCtrl["transaction_controller.py<br/>(Atomic DB Reserve + Idempotency)"]
        TxCtrl --> Razorpay["razorpay_client.py<br/>(Razorpay Orders / Checkout / Refunds)"]
    end

    subgraph Audit ["4. Tamper-Evident Hash-Chained Ledger"]
        TxCtrl -. "log_event()" .-> AuditLedger["audit_trail.py<br/>(PostgreSQL + SHA-256 Chaining)"]
        AuditLedger --> RedisPubSub["Redis Pub/Sub"]
        RedisPubSub --> WS["WebSocket /ws/audit/{session_id}"]
        WS --> TraceUI["Live Audit UI (/static/audit.html)"]
    end

    classDef secure fill:#1e293b,stroke:#38bdf8,stroke-width:2px,color:#fff;
    classDef gate fill:#312e81,stroke:#818cf8,stroke-width:2px,color:#fff;
    classDef payment fill:#064e3b,stroke:#34d399,stroke-width:2px,color:#fff;
    classDef audit fill:#701a75,stroke:#f472b6,stroke-width:2px,color:#fff;

    class Buyer,Boundary secure;
    class Security gate;
    class Controller payment;
    class Audit audit;
```

### The Hard Architectural Rule

> `app/services/ai_buyer.py`, `app/services/intent_extraction.py`, and `app/services/optimizer.py` **never** import `razorpay_client.py` or touch payment mechanisms.
>
> The LLM literally cannot move money because payments are not even present in its module import graph.

---

## ⚡ Quickstart

### Prerequisites
- Docker & Docker Compose
- Python 3.11+ (if running tests locally)

### 1. Launch Services
Clone the repository and spin up PostgreSQL, Redis, and FastAPI:

```bash
git clone https://github.com/Humayun-23/grabitAI.git
cd grabitAI

# Copy environment variables
cp backend/.env.example backend/.env

# Start app + database + cache
docker-compose up -d
```

### 2. Run Database Migrations & Seed Demo Catalog
```bash
# Run database migrations
docker-compose exec app alembic upgrade head

# Seed catalog (3 competing merchants, 13 laptops, accessories, test history)
docker-compose exec app python -m app.scripts.seed
```

### 3. Open the User Interfaces
Once running, open the three judge-facing screens in your browser:

- **Command Center & Scenario Stepper:** [`http://localhost:8000/static/index.html`](http://localhost:8000/static/index.html) (or [`/console`](http://localhost:8000/console))
- **Live Cryptographic Audit Trace:** [`http://localhost:8000/static/audit.html`](http://localhost:8000/static/audit.html)
- **Merchant Growth Console (Layer 2.5 Metrics):** [`http://localhost:8000/static/merchant.html`](http://localhost:8000/static/merchant.html)
- **Agent Discovery Manifest:** [`http://localhost:8000/.well-known/ai-commerce.json`](http://localhost:8000/.well-known/ai-commerce.json)

---

## 🎬 5 Built-in Demo Scenarios

The interactive **Command Center** ([`index.html`](backend/app/static/index.html)) includes a one-click stepper to demonstrate all requirements to judges:

1. **Scenario 1 — Explainable Selection & Gated Settlement (Happy Path)**
   - AI buyer parses: *"Find me a good laptop for college under ₹6,000. Battery life matters more than gaming."*
   - Optimizer balances specs → Ed25519 mandate verified → stock reserved → Razorpay order created.
2. **Scenario 2 — Bounded AI: Spend Ceiling Breach (Policy Block)**
   - Buyer attempts to purchase Laptop B (₹5,480), but delegation has a ₹2,000 cap.
   - Policy engine cleanly blocks the transaction with `amount_exceeds_limit`. Zero stock reserved, zero money moved.
3. **Scenario 3 — Layer 2.5 Revenue Growth (Accessory Upsell)**
   - Merchant offers an intent-matched protective sleeve. The buyer evaluates utility; when accepted, it executes as its own independent, gated Razorpay transaction.
   - Live Growth Console shows +6.7% Average Order Value (AOV) uplift.
4. **Scenario 4 — Cryptographic Mandate Defense (Rogue Agent Prevention)**
   - Simulates a compromised agent tampering with its own spend limit in the DB (tamper ₹2,000 → ₹60,000).
   - Ed25519 cryptographic verification fails with `mandate_invalid` before the policy engine even evaluates.
5. **Scenario 5 — Foreign AI Agent via Model Context Protocol (MCP)**
   - An external autonomous agent connects over standard MCP, discovers products, negotiates accessories, dry-runs authorization (`confirm=False`), and settles (`confirm=True`).
   - Run from terminal: `docker-compose exec app python -m app.scripts.mcp_demo`

---

## 🧪 Testing & Verification

Run the comprehensive automated test suite (over 200 unit and integration tests):

```bash
# Inside the docker container:
docker-compose exec app pytest -q

# Or locally (from backend directory):
cd backend
.venv/bin/pytest
```

Run code formatting and lint checks:
```bash
cd backend
.venv/bin/ruff check .
```

Verify the tamper-evident hash chain for any session:
```bash
curl -s http://localhost:8000/api/audit/verify/demo-happy | jq .
# Returns: {"session_id": "demo-happy", "ok": true, "checked": 11, "reason": "ok"}
```

---

## 📚 Deep Dive Documentation

Detailed architectural notes, threat models, API references, and demo scripts are available in [`docs/`](docs/):

| Document | Description |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Component layers, domain modeling, state machine, and hard architectural rule. |
| [`docs/audit-events.md`](docs/audit-events.md) | Catalog of audit events, payload schemas, and SHA-256 hash chaining specifications. |
| [`docs/demo-script.md`](docs/demo-script.md) | Complete step-by-step judge presentation script with voiceover prompts. |
| [`docs/judge-handout.md`](docs/judge-handout.md) | 1-page "Bar → Proof" mapping for rapid judge evaluation. |
| [`docs/adversarial-demo.md`](docs/adversarial-demo.md) | The triple-beat attack demonstration: jailbreak, rogue agent DB tamper, forged webhook. |
| [`docs/api.md`](docs/api.md) | Complete REST, WebSocket, and MCP endpoints reference. |
| [`docs/technical-summary.md`](docs/technical-summary.md) | Deep dive into optimizer normalization arithmetic, concurrency locks, and consensus. |

---

## 🛡️ License

MIT License. Built for Razorpay's AI Growth & Agentic Commerce Buildathon.
