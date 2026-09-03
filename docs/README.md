# grabitAI — Engineering Docs

AI-native commerce layer built for Razorpay's "AI Growth & Agentic Commerce"
buildathon. An AI buyer parses a natural-language shopping request, scores the
merchant's catalog against it, offers an upsell, and executes the purchase
through a bounded, human-delegated policy gate into Razorpay test mode — with
every decision streamed live to an audit timeline.
Product rationale and design narrative live in [`PROJECT_CONTEXT.md`](../PROJECT_CONTEXT.md).
These docs cover what was built and how to run it.

| Doc | Contents |
|---|---|
| [architecture.md](architecture.md) | Layers, module map, the hard import rule, data model, transaction lifecycle |
| [technical-summary.md](technical-summary.md) | Implementation-level reference: algorithms, concurrency, seam contracts, trade-offs |
| [api.md](api.md) | Full HTTP + WebSocket surface with request/response examples |
| [audit-events.md](audit-events.md) | Audit event catalog, wire format, Redis pub/sub + live trace UI |
| [demo-script.md](demo-script.md) | The buildathon demo: four scripted scenarios, how to run them live |
| [judge-handout.md](judge-handout.md) | One-page bar → proof map: what to point at on screen, and the test that backs each claim |
| [development.md](development.md) | Setup, commands, env vars, testing conventions |
| [testing.md](testing.md) | How to test every functionality: pytest suite map, live HTTP smoke recipes, UI/E2E walkthrough, pre-delivery checklist |

## What was built (summary)

One domain — electronics, across THREE verified merchants
(TechBazaar, Apex Tech Store, QuickDeals Electronics; 13 laptops + 3
accessories, including the same Laptop B model sold by three competing
merchants) —
built end to end:

1. **Catalog & normalization** — machine-readable merchant catalog
   (products, variants, policies, fulfillment) with canonical category
   taxonomy resolution (`app/services/taxonomy.py`,
   `app/services/catalog_normalization.py`).
2. **Intent extraction** — one LLM call (Anthropic-compatible) turning a
   natural-language request into a structured `Intent`: category, hard
   constraints (budget), soft preference weights. The only LLM call in the
   buyer path (`intent_extraction.py`).
3. **Optimizer** — deterministic weighted-rubric ranking: min-max normalized
   features (battery, inverted price, gaming, merchant reliability) × intent
   weights, with per-candidate `score_breakdown` for explainability. Pure
   arithmetic, no LLM (`optimizer.py`).
4. **Upsell pass** — algorithmic complement suggestions
   (`accessory_for_categories` match, in-stock only, cheapest first), offered
   never auto-added (`upsell.py`).
5. **Policy engine + signed mandate** — the only place a money-moving decision
   is finalized. The delegated policy is an Ed25519-signed mandate (AP2
   Intent-Mandate analog): signed once at creation, its signature verified
   BEFORE every use, then per-transaction cap, category allowlist,
   verified-merchant requirement, transaction cap, expiry evaluated
   deterministically with the specific failed rule named (`policy_engine.py`,
   `mandate_signing.py`).
6. **Transaction controller + Razorpay** — atomic
   authorize → reserve → Razorpay order flow with savepoint isolation, no
   half-reserved limbo states, signature-gated idempotent
   confirm/fail handlers, webhook + checkout-callback verification with amount
   cross-check in paise (`transaction_controller.py`, `razorpay_client.py`).
7. **Audit trail + live trace** — every decision persisted to Postgres and
   published to Redis pub/sub at the moment it happens; `/ws/audit/{session_id}`
   streams it; `/static/audit.html` renders the judge-facing timeline
   (`audit_trail.py`, `api/routes/audit_stream.py`, `api/static/audit.html`).
8. **Demo orchestration** — `POST /api/demo/run` chains the entire flow in one
   request behind explicit user-confirmation and upsell-acceptance gates
   (`api/demo.py`). `GET /api/demo/mandate/{session_id}` projects the same
   session's recorded decisions into the AP2/x402-draft wire vocabulary
   (mandate id, gate authority incl. `mandate_signature: ed25519-verified`,
   sha256 intent hash, Razorpay settlement state) — the "View Machine Mandate
   JSON" button on the live trace.

Verification: **158 pytest cases passing, 1 skipped** (live-gated Razorpay
smoke), `ruff` clean; the demo-script integration tests in
`tests/test_demo.py` double as the live buildathon script, and
`tests/test_mandate_signing.py` pins the mandate-integrity contract
(tamper ⇒ `mandate_signature_invalid`).

The `frontend/` directory is an unused Vite scaffold; the judge-facing UI is
the backend-served pair `/static/index.html` (AgentCommerce command center)
and `/static/audit.html` (live decision trace).
