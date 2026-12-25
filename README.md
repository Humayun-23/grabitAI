# grabitAI

AI-native commerce layer. An AI buyer parses intent, scores merchant products
against it, and executes a bounded, gated transaction end to end.

```
Human
  ↓
AI Buyer
  ↓
grabitAI
  ↓
Merchant Catalog / Inventory / Policies
  ↓
Order
  ↓
Verified Purchase
```

## The idea

Traditional e-commerce is designed for humans to browse. grabitAI is designed
for AI to understand, decide, and transact.

Most merchant systems assume a human browsing a site: website → product page → cart → checkout → payment.
grabitAI flips this so an AI agent can:

1. **Understand** a natural-language shopping intent (intent extraction)
2. **Search** the merchant catalog and apply hard constraints (category, budget, stock)
3. **Rank** candidates with a **transparent, inspectable weighted rubric** — not a black-box model
4. **Offer** a deterministic upsell accessory (revenue growth)
5. **Propose** a purchase action — but never have authority to move money itself
6. **Authorize** that action against a signed, tamper-evident delegated policy
7. **Reserve** inventory under a row lock and create an order
8. **Confirm** the order once the gate authorizes and inventory is reserved
9. **Stream** every decision to a live audit-trail WebSocket (the judge-facing screen)

## The three layers

### Layer 1 — Agent Commerce Schema (`app/schemas/commerce.py`, `app/models/*.py`)

Universal, domain-agnostic commerce entities: Merchant, Product, Variant, Price,
Inventory, Policy, Fulfillment, Order, Payment. Domain-specific data (e.g.
electronics battery/gaming/RAM) lives in extensions; provenance tracking marks
which fields are merchant-provided vs AI-inferred so inference never silently
becomes a trusted business fact.

### Layer 2 — Intent-Aware Purchase Optimization

`app/services/intent_extraction.py` — single LLM call (Anthropic) that parses a
user message into `Intent`: hard constraints (budget, category) and soft
preferences (battery life vs gaming, etc.). This is the **only** LLM call in
the AI buyer path.

`app/services/optimizer.py` — pure arithmetic over min-max normalized features.
Weights come from `Intent.soft_preferences`; scoring is deterministic:
`score = sum(normalized(feature) × weight(feature))`. Every score emits an
audit-trail `optimizer_scored` event carrying the full calculation string, so
a judge can inspect exactly why product B beat product A.

Features: battery, price (inverted), gaming, merchant reliability,
return-policy quality. Missing values normalize to 0.0 without stretching the
min/max range; tiebreak is product-id ascending.

### Layer 2.5 — Revenue-Growth Upsell (`app/services/upsell.py`)

Before finalizing, the buyer checks the merchant's catalog for an in-stock
accessory/complement tagged to the picked product's category. It is offered,
never auto-added, and — if accepted — runs through the **same** bounded/gated
transaction check as the primary purchase. Deterministic DB lookup (cheapest
in-stock first); no LLM call.

### Layer 3 — Bounded Agentic Transaction (`app/services/transaction_controller.py`, `app/services/policy_engine.py`, `app/services/mandate_signing.py`)

The AI buyer only **proposes** a `ProposedAction` — a request with no money-moving
authority. The only path to execution is:

```
AI buyer/optimizer → ProposedAction → policy_engine.authorize()
                                           → transaction_controller.execute()
```

`ai_buyer.py`, `intent_extraction.py`, and `optimizer.py` never import any
payment module (AGENTS.md hard architectural rule).

`policy_engine.authorize()` evaluates a delegated policy against one action
with pure deterministic arithmetic, first failure wins:
mandate signature integrity → expiry → category allowlist → merchant
verification → per-transaction amount cap → per-delegation transaction cap.

The mandate is an Ed25519-signed delegated policy (AP2 Intent-Mandate analog):
signed once at creation, server-side, private key dropped immediately; only the
public key + signature persist. Any later mutation of stored constraints breaks
verification → `mandate_signature_invalid` blocked before any other rule.

`transaction_controller.execute()` then:
1. row-locks the delegated policy and the variant (`SELECT ... FOR UPDATE`)
2. checks stock, decrements, increments `transactions_used`
3. creates the order row (`confirmed`) atomically — no half-reserved limbo state

## Audit trail (`app/services/audit_trail.py`, `app/api/routes/audit_stream.py`)

Every money-moving or gate-keeping decision writes to `audit_events` at the
moment the decision is made and publishes on Redis channel `audit:{session_id}`.
`/ws/audit/{session_id}` streams that channel live and replays recent history
from Postgres on connect — this is the primary judge-facing screen, not
terminal logs.

Events are `ok` / `blocked` / `failed` and include: `intent_extracted`,
`candidates_filtered`, `optimizer_scored`, `upsell_suggested`, `mandate_verified`,
`policy_check`, `inventory_reserved`, `order_confirmed`, `inventory_miss`,
`mandate_invalid`.

## API surface

- `POST /api/demo/run` — full demo flow: intent → catalog → filter → score → upsell → gated purchase → order confirmation. `confirm_purchase` toggles whether the purchase runs.
- `POST /api/demo/upsell` — deferred accessory leg for a confirmed primary.
- `GET /api/demo/mandate/{session_id}` — judge-facing mandate view (read-only projection of the audit trail).
- `POST /api/commerce/*` — product search, inventory, price, etc.
- `GET /ws/audit/{session_id}` — live decision trace.
- `GET /console` — the static judge-facing console UI.

## Stack

- Python 3.11+, FastAPI
- SQLAlchemy 2.0 (async, asyncpg), PostgreSQL
- Redis + Docker Compose
- Alembic migrations
- Pydantic v2
- Anthropic SDK for intent extraction
- pytest, ruff

## Commands (run from `backend/`)

```
pip install -r requirements.txt
docker-compose up -d postgres redis     # backing services
pytest                                   # run all tests
ruff check .                             # lint
alembic revision --autogenerate -m "..." # migrations
alembic upgrade head
python -m app.scripts.seed               # reseed demo catalog
```

## Tests

`142 passed, 4 errors` — the 4 errors are pre-existing `TestLiveFixtureQueries`
that need a live `ANTHROPIC_API_KEY` (not configured in this environment);
unrelated to the codebase. Every service function has tests; no task is
considered done until its tests pass and `ruff check` is clean.

## Hard architectural rules (do not violate)

1. **The AI cannot move money:** `ai_buyer.py`, `intent_extraction.py`, and
   `optimizer.py` must never import or call any payment module. The only path
   to execution is `ProposedAction → policy_engine.authorize() →
   transaction_controller.execute()`.
2. **Audit at the decision point:** every money-moving or gate-keeping step
   logs to `audit_trail.log_event` where the decision is made, not retrofitted
   afterward.
3. **Optimizer is pure arithmetic:** no LLM calls inside `optimizer.py`.
4. **Upsell is algorithmic:** DB lookups only (`accessory_for_categories`,
   co-purchase frequency), no LLM call.
5. **No half-reserved limbo:** a failed transaction leaves order state
   consistent; a policy-blocked transaction produces a clean audit entry and
   failure result, never a raw exception.

## Repository layout

```
grabitAI/
  backend/
    app/
      api/
        router.py            # mounts demo, commerce, health
        demo.py              # AI-buyer demo orchestration
        routes/
          commerce.py        # catalog/inventory/price HTTP surface
          health.py
          audit_stream.py    # /ws/audit/{session_id} live trace
      main.py                # FastAPI app + static console
      core/
        config.py            # pydantic-settings (DB, Redis, Anthropic)
        db.py                # async engine/session, Base.metadata
        redis.py             # Redis client lifecycle
      models/                # SQLAlchemy ORM (ProductModel, VariantModel, MerchantModel, OrderModel, DelegatedPolicyModel, AuditEventModel, ...)
      schemas/               # Pydantic v2 (commerce, transaction, upsell, checkout, demo, optimizer)
      services/
        ai_buyer.py          # intent → catalog → filter → score → upsell → ProposedAction (no payment module)
        intent_extraction.py # single LLM call → Intent (hard constraints + soft preferences)
        optimizer.py         # deterministic weighted-rubric scoring
        upsell.py            # Layer 2.5 algorithmic accessory offer
        policy_engine.py     # authorize() — the only money-moving decision point
        mandate_signing.py   # Ed25519-signed delegated policy mandate
        transaction_controller.py  # authorize → reserve → order
        audit_trail.py       # append-only decision log (Postgres + Redis pub/sub)
        taxonomy.py          # category normalization / matching
        catalog_normalization.py
      scripts/
        seed.py              # demo catalog seeder
      static/                # judge-facing console UI (index.html, audit.html)
    alembic/                 # migrations
    tests/                   # pytest suite
  docker-compose.yml         # app + postgres + redis
  PROJECT_CONTEXT.md         # full product context & design rationale
  AGENTS.md                  # agent instructions + conventions
```
