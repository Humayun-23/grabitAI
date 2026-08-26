# Architecture

## The one rule that matters

```
AI buyer / optimizer / intent extraction / upsell
        │  ProposedAction (a request, never authority)
        ▼
policy_engine.authorize()          ← the ONLY place a money-moving decision is finalized;
                                   │   first verifies the policy's Ed25519 mandate signature
                                   │
        ▼
transaction_controller.execute()   ← authorize → reserve → Razorpay order, atomically
        ▼
razorpay_client                    ← the ONLY path to Razorpay (SDK seam)
```

`app/services/ai_buyer.py`, `intent_extraction.py`, `optimizer.py`, and
`upsell.py` must never import `razorpay_client`, directly or transitively.
The LLM cannot move money because it is not in its import graph — this is
load-bearing for the pitch (PROJECT_CONTEXT.md §11).

## Layers

| Layer | Modules | Rules |
|---|---|---|
| Schemas | `app/schemas/` | Pydantic only; `DelegatedPolicy`, `ProposedAction`, `AuthorizationResult`, `TransactionResult`, commerce/upsell/optimizer/demo models |
| ORM | `app/models/` | SQLAlchemy 2.0 typed mappings; migrations in `alembic/versions/` |
| Services | `app/services/` | All business logic; no FastAPI imports; audit-logged at each decision point |
| API | `app/api/` | Thin routes: parse → call service → serialize. `demo.py` is orchestration-only |
| Runtime | `app/core/` | Settings (`pydantic-settings`), async engine, Redis client |

## Module map

| Module | Responsibility |
|---|---|
| `services/catalog_normalization.py` | Merchant feed ingestion: field inference + provenance tracking |
| `services/taxonomy.py` | Canonical category identity: aliases + inflection, `normalize_category` / `category_match_set` / `categories_match` |
| `services/commerce_tools.py` | The controlled catalog capability set: search (category tolerant, budget-capped), product/policy/fulfillment reads, inventory, price, first-variant, in-stock ids |
| `services/intent_extraction.py` | Natural language → `Intent` via one Anthropic-compatible LLM call; JSON-fence-tolerant parsing; logs `intent_extracted` |
| `services/optimizer.py` | `filter_candidates` (hard constraints) + `_score` (pure min-max × weighted rubric); async `score_candidates` wraps the pure scorer with the `optimizer_scored` audit event |
| `services/upsell.py` | Complement suggestions from `accessory_for_categories`, in-stock, cheapest-first; logs `upsell_suggested` / `upsell_declined` |
| `services/policy_engine.py` | Pure `authorize()`: **mandate signature integrity →** expiry → category → merchant verification → per-transaction cap → transaction cap; first failure wins |
| `services/mandate_signing.py` | Ed25519 mandate integrity: keypair generation, canonical policy bytes (sorted keys, UTC-normalized), `sign_mandate` / `verify_mandate` (never raises — feeds the gate); private key never persisted |
| `services/transaction_controller.py` | The gate (see lifecycle below); payment outcome handlers |
| `services/razorpay_client.py` | SDK seam: order creation (₹→paise), checkout-callback + webhook HMAC verification, payment status. All failures normalized to `RazorpayError` |
| `services/audit_trail.py` | `log_event()`: persist to Postgres + publish to Redis `audit:{session_id}`; per-event-loop engine/client cache |
| `api/demo.py` | One-request orchestration of the full chain |
| `api/routes/audit_stream.py` | `WS /ws/audit/{session_id}`: history replay + live Redis fan-out |
| `app/static/audit.html` | Judge-facing live trace (vanilla JS, no build step) |

## Data model (Postgres)

- `merchants`, `products`, `variants`, `policies`, `fulfillment_options` — the
  federated catalog — 3 verified merchants, 12 laptops (TechBazaar's 10 plus
  the same "Laptop B" sold by Apex Tech Store at ₹56,000 and QuickDeals
  Electronics at ₹53,500) and 3 accessories — seeded by
  `python -m app.scripts.seed`.
- `delegated_policies` — one bounded delegation per buyer session, stored as
  an Ed25519-signed mandate (AP2 Intent-Mandate analog):
  `max_transaction_amount`, `allowed_categories`,
  `allowed_merchant_verified_only`, `max_transactions`, `transactions_used`
  (incremented under a row lock inside the reservation transaction, so the
  cap is race-safe), `expires_at`, plus `public_key` and `signature` over the
  canonical constraint bytes. The private key exists only at creation time
  (server-side, same request) and never persists. The persisted row is
  authoritative; the request-supplied policy is only a template. Any
  out-of-band mutation of the constraints breaks signature verification and
  the gate refuses with `mandate_signature_invalid`.
- `orders` — one gated purchase attempt:
  `reserved → awaiting_payment → confirmed | failed` with `failure_reason`,
  `razorpay_order_id`, `razorpay_payment_id`, and `session_id` so
  signature-verified payment events attribute back to a session channel.
- `audit_events` — append-only decision log: `session_id`, `created_at`,
  `step`, `detail` (JSONB), `status` (`ok|blocked|failed`), `message`.

## Transaction lifecycle

`execute(action, policy, *, session, session_id)`:

1. Row-lock the delegated policy; verify its mandate signature
   (`mandate_verified` / `mandate_invalid` audit step), then authorize.
   Failure → `policy_check` (blocked) audit, `TransactionResult(status=
   "blocked", failed_rule=…)`, nothing touched.
2. Inventory check. Gone → `inventory_miss` (blocked), clean `out_of_stock`.
3. Row-lock the variant, decrement stock, increment `transactions_used`,
   insert the order row (`reserved`), log `inventory_reserved` — all inside
   the caller's transaction (savepoint when the caller owns one, own
   transaction otherwise).
4. Create the Razorpay order (₹ → paise at the seam). Order →
   `awaiting_payment`. Any failure here raises `RazorpayError`; the
   savepoint/transaction rolls back stock + counter, and a durable
   `payment_setup_failed` (failed) audit entry is written — never a
   half-reserved limbo state.

Payment outcomes (only from signature-verified events):

- `confirm_payment` — awaiting → confirmed, idempotent (`already_confirmed`).
- `fail_payment` — awaiting → failed, releases stock, refunds the cap;
  refuses to touch confirmed orders (`refused_confirmed`); idempotent.
- `verify_and_confirm_checkout` — HMAC(order|payment) + authoritative
  `captured` status; bad signature or uncaptured/unfetchable payment fails
  and releases. Logs `payment_verified` before confirming.

Webhook path (`POST /api/webhooks/razorpay`) verifies the raw-body HMAC
(fails closed without `RAZORPAY_WEBHOOK_SECRET`), cross-checks the captured
amount in paise against the ordered amount (`amount_mismatch` → fail +
release), and is idempotent under replay.

## Audit pipeline

`log_event(session_id, step, detail, *, status, message, db)`:

1. Persist — inside the caller's transaction when `db` is given (the event
   commits atomically with the state change it describes), otherwise through
   the audit runtime's own session (standalone decision points).
2. Publish — JSON frame to Redis channel `audit:{session_id}`. Best-effort by
   design: a Redis hiccup must never break a payment gate; the DB row is the
   durable source of truth and the WebSocket handler replays recent history
   from it on connect.

Engines and Redis clients are cached per event loop (weakly) so the test
suite's loop-per-test model cannot produce cross-loop futures.

## Deliberate scope cut

One domain (electronics), one merchant, one LLM call per request, no real
payment capture in the automated path (Razorpay test mode requires an actual
payment instrument to capture; the demo script stubs the status seam and
verifies everything else for real). See PROJECT_CONTEXT.md §18.
