# Technical Summary

Implementation-level reference: what each module actually does, the
algorithms and concurrency mechanisms, and the trade-offs taken. For the
product narrative see [`README.md`](README.md) and
[`../PROJECT_CONTEXT.md`](../PROJECT_CONTEXT.md).

## Stack

Python 3.11+ (dev venv 3.14, container `python:3.12-slim`), FastAPI 0.141 /
Uvicorn, SQLAlchemy 2.0.52 async over asyncpg, PostgreSQL 17, Redis 7
(redis-py 8.1 async + sync), Pydantic v2 + pydantic-settings, Alembic,
razorpay 2.0.1 SDK, Anthropic SDK, `cryptography` (Ed25519 mandate signing),
pytest + pytest-asyncio (auto mode),
ruff (`E,F,I,UP,B`, line 120).

## End-to-end flow

```
POST /api/demo/run {message, session_id, policy, confirm_purchase, accept_upsell}
  │ sign policy server-side if unsigned (Ed25519 over canonical constraints;
  │   private key dropped) → merge DelegatedPolicyModel (persisted row = authority)
  ▼
extract_intent ──1 LLM call──▶ Intent{category, hard_constraints, soft_preferences}
  ▼
search_products(category, max_price)       match set from canonical taxonomy
  ▼
filter_candidates(hard constraints; ∩ in-stock product ids)
  ▼
score_candidates ──▶ ScoredCandidate[...]  (winner = max score, id tiebreak)
  ▼
suggest_upsell(winner)                     offer only; never auto-added
  ▼ [confirm_purchase]
execute(action, policy)                    verify mandate signature → authorize → reserve → Razorpay order
  ▼ [awaiting_payment]
_payment_leg: HMAC(order|payment) → verify_and_confirm_checkout
  ▼ [accept_upsell ∧ primary confirmed]
execute(accessory action) → _payment_leg   second, fully gated transaction
```

## Module technical notes

### Intent extraction (`services/intent_extraction.py`)

- One `AsyncAnthropic.messages.create` call, `max_tokens=1024`; client
  resolved lazily from settings so import never requires the key.
- Response parsing strips optional ```` ```json ```` fences, `json.loads`,
  requires an object → `IntentExtractionError` otherwise.
- `soft_preferences` sanitized: non-numeric/non-positive/bool entries
  dropped, keys lowercased, weights renormalized to sum 1.
- Category normalized lowercase; downstream matching is number-tolerant.

### Optimizer (`services/optimizer.py`)

- `filter_candidates`: category (canonical taxonomy compare), `max_price` inclusive
  ceiling, `available_product_ids` intersection when provided.
- `feature_weights`: preference keys map to features by substring
  (`battery_life → battery`); weights for preferences with no scorable
  feature are redistributed pro rata; renormalized to Σ=1, rounded 6 dp.
- `_score` (pure, sync): per feature, min-max normalize across survivors —
  `span == 0 → all 0.0` (uniformity must not manufacture a winner); missing
  values → 0.0 without stretching the range; price enters negated (cheaper
  is better). `score = Σ round(norm × weight, 6)`.
- Ordering: score desc, product id asc — deterministic, same inputs → same
  output. `score_breakdown` per candidate feeds the audit event and UI.
- Async `score_candidates` wraps `_score` and emits `optimizer_scored`
  (weights, survivor count, winner, breakdown) — arithmetic stays pure.

### Upsell (`services/upsell.py`)

- Candidates: same merchant, `id != selected`, `accessory_for_categories`
  contains canonically-matched selected category; kept only if ≥1 variant with
  `stock_qty > 0`; chosen by `(base_price, id)`.
- Returns standalone `UpsellSuggestion` (`requires_policy_check` hard-coded
  `True`); decline paths emit `upsell_declined` with the reason.

### Taxonomy (`services/taxonomy.py`)

Single source of truth for category identity. `normalize_category` trims +
lowercases, resolves explicit aliases for the supported electronics domain
(laptops/laptop, accessories/accessory, batteries/battery, electronics,
mice/mouse, …), then applies rule-based inflection for unknown terms
(`-ies → -y`, `-sses/-ches/-shes/-xes/-zes` shortened, bare `-s` dropped) without
producing malformed tokens. `category_match_set(name)` returns every stored
spelling denoting the same category (canonical + plural + aliases) for SQL
`IN` filters; `categories_match` is the two-sided comparison used by the
policy schema, optimizer filter, and upsell tag matching. The former
`app/core/text.singularize` slice heuristic is deleted.

### Mandate signing (`services/mandate_signing.py`)

The delegated policy is an Ed25519-signed mandate — AP2's Intent-Mandate
concept (signed authorization scoping what an agent may spend, set once,
verified before every use), deliberately NOT the full AP2 spec: no OAuth2
delegation, no W3C Verifiable Credentials.

- `canonical_policy_bytes`: `json.dumps({max_transaction_amount,
  allowed_categories (sorted), allowed_merchant_verified_only,
  max_transactions, expires_at (UTC-normalized ISO)}, sort_keys=True,
  separators=(",", ":"))` — deterministic regardless of field order or tz
  spelling. The policy `id` is addressing, not a scoped constraint, and is
  unsigned.
- `generate_keypair` / `sign_mandate`: Ed25519 (`cryptography`), raw 32-byte
  public key, 64-byte signature. The private key exists only inside the
  request that creates the policy and is NEVER persisted.
- `verify_mandate(policy, signature?, public_key?) -> bool`: re-canonicalize
  and verify. SECURITY FEED — returns `False` on tampered fields, wrong key,
  malformed/absent material, undecodable base64; never raises past the gate.
  Accepts base64 str (the Pydantic wire form) or raw bytes.
- `self_signed(policy)`: server-side creation convenience used by the demo
  route and tests — keypair generated in-request, public material attached,
  private key dropped.

### Policy engine (`services/policy_engine.py`)
Pure `authorize(action, policy, transactions_used, now)`, first failure wins:
`mandate_signature_invalid` (Ed25519 verification over the canonical bytes —
short-circuits before every other rule, so a tampered mandate is refused even
if it would also be expired or within limits) → `expired` (naive datetimes
tolerated as UTC) → `category_not_allowed` (canonical allowlist compare; empty
= unrestricted) → `merchant_not_verified` → `amount_exceeds_limit` (strict
`>`; inclusive ceiling) → `transaction_limit_reached`. Returns
`AuthorizationResult` with the specific `failed_rule` and a demo-ready human
reason.

### Transaction controller (`services/transaction_controller.py`)

`execute()` transaction discipline:

- Caller owns a transaction (`session.in_transaction()`) → everything runs in
  `begin_nested()` (SAVEPOINT); otherwise the controller opens its own
  `session.begin()`.
- Gate sequence under those semantics: `SELECT … FOR UPDATE` on the
  delegated policy row → mandate signature verification (`mandate_verified`
  / `mandate_invalid` audit, its own timeline line) → `authorize` (persisted
  row is authoritative, public key + signature included) →
  inventory check → `SELECT … FOR UPDATE` variant → `stock_qty -= 1`,
  `transactions_used += 1`, insert order (`reserved`, carries `session_id`)
  → `inventory_reserved` audit (caller tx) → `razorpay_client.create_order`
  → order `awaiting_payment`.
- `create_order` failure raises `RazorpayError` → savepoint/transaction
  rollback restores stock + counter; `_record_setup_failure` then writes a
  durable `payment_setup_failed` audit event in a fresh transaction and
  returns `status="failed"`. No half-reserved limbo.

Outcome handlers (signature-verified callers only):

- `confirm_payment`: `awaiting → confirmed`, stores `razorpay_payment_id`,
  idempotent (`already_confirmed`), `unknown_order` otherwise.
- `fail_payment`: `awaiting → failed`, `stock_qty += 1`,
  `transactions_used = max(0, used-1)`, `failure_reason[:2000]`;
  `refused_confirmed` for captured orders (never releases captured money);
  `already_failed` idempotence.
- `verify_and_confirm_checkout`: `verify_payment_signature` →
  `get_payment_status` (SDK errors normalized upstream) → `payment_verified`
  audit → confirm. Bad signature / non-captured / unfetchable payment →
  `fail_payment` with the specific top-level status (`invalid_signature`,
  `payment_not_captured`, `payment_status_unavailable`).

### Audit trail (`services/audit_trail.py`)

- `log_event(session_id, step, detail, *, status, message, db)`: with `db`,
  the row joins the caller's transaction (flush only) so the event commits
  atomically with the state change; without it, an own-session insert +
  commit + refresh. Publish then fires on the serialized frame.
- Publish is best-effort (`logger.error`, never raises): Redis outage
  degrades the live feed only; the DB row is the truth and the WebSocket
  handler replays it.
- Deterministic ordering: each event's `sequence_number` is allocated at
  log-call time by an autonomous `INSERT … ON CONFLICT DO UPDATE … RETURNING`
  upsert on `audit_session_counters` — atomic across mixed transaction
  contexts (caller-tx vs own-session writes), monotonic and gap-tolerant
  under rollback. `recent_events` orders by `(sequence_number, id)`; the WS
  handler subscribes before replay and drops frames at/below the replayed
  high-water mark; the browser buffers live frames and releases them in
  sequence order.
- Per-event-loop runtime: engines and Redis clients cached in
  `WeakKeyDictionary` keyed by `asyncio.get_running_loop()` — one pool per
  loop in production, no cross-loop futures in the loop-per-test suite;
  `release_loop_resources()` disposes the current loop's pair.

### Razorpay seam (`services/razorpay_client.py`)

- Amount convention: codebase speaks rupees; `create_order` converts via
  `Decimal(str(amount)) * 100`, rejecting sub-paise precision; sends
  `payment_capture: 1`; our order id doubles as the receipt. SDK import is
  lazy — a missing package degrades to a clean setup failure, not an import
  error.
- Failure normalization: config problems, missing package, SDK and network
  errors all cross the seam as the single `razorpay_client.RazorpayError`
  (cause preserved) — both `create_order` and `get_payment_status`.
- Signature schemes (always verified server-side):
  - checkout callback: `HMAC-SHA256("{order_id}|{payment_id}", key_secret)`
  - webhook: `HMAC-SHA256(raw_body, webhook_secret)`, fails closed when the
    secret is unset.
- Blocking SDK calls (`order.create`, `payment.fetch`) run via
  `asyncio.to_thread` through dedicated `_*_sync` worker functions — the
  event loop is never blocked; thread-raised exceptions propagate with cause
  intact into the single `RazorpayError` normalization. HMAC verification
  stays on-loop: pure CPU, deterministic, fail-closed.

### Live trace (`api/routes/audit_stream.py`, `app/static/audit.html`)

WS handler: accept → subscribe `audit:{session_id}` → drain the subscribe ACK
→ replay `recent_events` (history) → loop `get_message(timeout=15)`: message →
drop frames at/below the replayed sequence high-water mark, else forward JSON
frame; timeout → `{"type": "heartbeat"}` keepalive; disconnect → unsubscribe +
close.
Client (vanilla JS, no build step): auto-connect from `?session=`, exponential
reconnect backoff (1s→8s), timeline rows (timestamp / step badge / summary /
status), status-colored dots and left borders, click-to-expand pretty-printed
`detail`, autoscroll that yields to manual scrolling.

### Demo orchestration (`api/demo.py`, `schemas/demo.py`)

- Route is choreography only; each step's decision (and audit event) belongs
  to its service.
- `session.merge(DelegatedPolicyModel(...))` makes the request policy the
  authoritative row (`transactions_used=0`) — idempotent re-runs. If the
  request policy carries no `public_key`/`signature`,
  `mandate_signing.self_signed` generates the keypair and signs it in the
  same request (private key dropped); caller-supplied public material is
  persisted as-is and verified by the gate — that is the tamper-demo seam.
- Payment leg computes the checkout-callback HMAC with `key_secret` and calls
  `verify_and_confirm_checkout` — identical verification to the widget path.
- On `confirmed`, the response `purchase`/`upsell_purchase` is
  `model_copy(update={"status": "confirmed"})` so the API reports final state
  rather than the gate's intermediate `awaiting_payment`.
- Upsell execution is gated on the primary payment confirming; a single
  `session.commit()` covers the whole request.

## Data model

| Table | Key columns |
|---|---|
| `merchants` | id, name, verified, reliability_score, return_policy_summary, avg_fulfillment_days |
| `products` | id PK, merchant_id FK (idx), category (idx), base_price NUMERIC(12,2), currency, images/extensions/provenance JSON, `accessory_for_categories` JSON |
| `variants` | id PK, product_id FK (idx), attributes JSON, price_delta NUMERIC(12,2), stock_qty, restock_eta |
| `policies` | product_id PK/FK, return_window_days, refund_type, cancellation_allowed |
| `fulfillment_options` | id, product_id FK (idx), method, eta_days, cost |
| `delegated_policies` | id PK, max_transaction_amount, allowed_categories JSON, allowed_merchant_verified_only, max_transactions, transactions_used, expires_at, public_key BYTEA(32), signature BYTEA(64) — Ed25519 mandate over the canonical constraints |
| `orders` | id PK (= Razorpay receipt), policy_id, variant_id (idx), product_id (idx), amount NUMERIC(12,2), currency, status (idx), razorpay_order_id (idx), razorpay_payment_id, session_id (idx), failure_reason, created/updated_at |
| `audit_events` | id, created_at, session_id (idx), sequence_number, step, message, detail JSONB, status; composite idx `(session_id, sequence_number)` |
| `audit_session_counters` | session_id PK, last_sequence — atomic per-session sequence allocator |

Seven Alembic revisions; head `a4f1d2e8c907` (Ed25519 mandate columns on
`delegated_policies`). Earlier: `c7e41a09f5b2` (per-session audit sequence
ordering: `sequence_number` + composite index + counter table);
`b3f7c2d91e04` (audit stream fields + order session attribution,
`event_type → step`, `detail → JSONB`).

## Error-handling strategy

- Domain errors are typed: `IntentExtractionError`, `commerce_tools.NotFound`
  (→ 404), `razorpay_client.RazorpayError` (the single payment-seam type),
  `PaymentSetupError`-style recovery via the controller's rollback path.
- Raw exceptions never reach users on money paths: gate failures become
  audit-backed `TransactionResult`s; payment verification failures become
  order failures with released reservations; webhook rejections are 200s with
  `{"status": "invalid_signature"}`.
- `TransactionResult.message` is sanitized (never empty, no tracebacks).

## Testing strategy

158 passing, 1 skipped. Real Postgres + Redis via docker-compose; the
`db_session` fixture recreates the schema and reseeds per test. `api_client`
(conftest) serves the real routes with `get_db` overridden to the test
session — the app's module-level engine is loop-bound and must not leak.
Stubs sit only on network seams (Razorpay order creation/status, canned LLM
payloads); HMAC verification, Ed25519 mandate signing/verification, policy
evaluation, SQL, and audit persistence run for real. Coverage by module:
catalog/normalization, commerce tools, intent extraction (deterministic +
live-gated), optimizer (hand-computed rubrics, determinism, filtering),
upsell, policy + gated transaction (including the no-limbo setup-failure
regression), mandate signing (`tests/test_mandate_signing.py`: roundtrip,
canonical determinism, per-field tamper, wrong key, malformed input without
raising, full gate chain, tampered-DB-row e2e), payments (webhook
captured/failed/forged/mismatch/replay + checkout paths + SDK-wrap
regression), audit trail (persistence, publish, WS history+live), and the
demo-script integration tests asserting exact audit sequences.

## Known trade-offs / limitations

- Razorpay SDK calls are offloaded with `asyncio.to_thread`, so the loop
  never blocks on payment I/O; the sync SDK remains isolated behind the seam
  if a native async client is wanted later.
- Automated confirmed-payment paths stub the authoritative status check:
  real capture requires an actual test-mode payment (dashboard/checkout) —
  by design, not a gap; the webhook completes the flow live.
- Audit publish ordering: own-session events are durable immediately, so the
  controller emits `inventory_reserved` before the Razorpay handoff to keep
  the narrative order stable; per-session `sequence_number` allocation makes
  the final ordering deterministic regardless.
- Mandate keys are generated server-side at policy creation and the private
  key is dropped in the same request — this demonstrates tamper-evident
  delegation (AP2 Intent-Mandate concept), not user-held keys, OAuth2
  delegation, or W3C Verifiable Credentials. Honest demo scope, stated as
  such on stage.
- One domain (electronics), one merchant, one LLM call per request — the
  deliberate buildathon scope cut (PROJECT_CONTEXT.md §18).
