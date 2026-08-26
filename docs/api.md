# HTTP + WebSocket API

Base URL: `http://localhost:8000` (docker-compose). Interactive docs at
`/docs` (FastAPI/OpenAPI).

## Demo orchestration

### `POST /api/demo/run`

Chains the full agentic purchase: intent → search → hard filter → score →
upsell offer → (on confirmation) gated purchase → Razorpay payment leg →
confirmation. Every step is audit-logged under `session_id`.

```json
// Request
{
  "message": "Find me a laptop for college under ₹60,000. Battery life matters more than gaming.",
  "session_id": "demo-judge",
  "policy": {
    "id": "delegation-demo",
    "max_transaction_amount": 60000.0,
    "allowed_categories": ["laptops", "accessories"],
    "allowed_merchant_verified_only": true,
    "max_transactions": 3,
    "expires_at": "2026-08-26T23:59:59Z",
    "public_key": null,
    "signature": null
  },
  "confirm_purchase": true,
  "accept_upsell": false,
  "payment_mode": "checkout"
}
```

The policy is an Ed25519-signed mandate (AP2 Intent-Mandate analog). If
`public_key`/`signature` are `null` (the normal case — the UI sends no key
material), the server generates a keypair and signs the policy's canonical
constraints in the same request, then persists only the public key +
signature; the private key is dropped immediately. Callers MAY supply their
own base64 `public_key` (raw 32-byte Ed25519) and `signature` — e.g. the
tamper demo — and the gate verifies whatever is persisted before every use.

- `confirm_purchase: false` stops after the recommendation + upsell offer
  (`purchase`, `payment` are `null`) — the user-confirmation gate.
- `confirm_purchase: true` executes the purchase. The gate may still block
  it; the response then carries `status: "blocked"` with the failed rule —
  `mandate_signature_invalid` (tampered/unsigned mandate, checked before
  everything else), `amount_exceeds_limit`, `category_not_allowed`,
  `merchant_not_verified`, `transaction_limit_reached`, `expired`.
- `accept_upsell: true` runs the offered accessory through its own separate
  gated transaction after the primary purchase confirms.
- `payment_mode: "checkout"` stops at `awaiting_payment` and hands the UI
  the widget material (`purchase.razorpay_order_id` / `razorpay_key_id` /
  `amount`): the browser opens the real Razorpay Checkout widget and the
  callback lands on `POST /api/checkout/verify`. Degrades to the scripted
  server-side leg when no key id is configured. In this mode the accessory
  leg is deferred to `POST /api/demo/upsell` (called after the widget
  confirms the primary order).

### `POST /api/demo/upsell`

Deferred accessory leg for checkout mode:
`{"session_id", "policy_id", "selected_product_id", "accessory_product_id"}`.
Loads the persisted (authoritative) mandate row, re-derives the Layer 2.5
suggestion, prices the accessory from the catalog, and runs the SAME
authorize → reserve → Razorpay-order gate pass. Returns
`{"purchase": TransactionResult}`; an `awaiting_payment` result carries the
widget material for a second Checkout session. A client-chosen product the
upsell engine would not offer is a `422` — the amount is never taken from
the wire.

### `GET /api/demo/mandate/{session_id}`

Read-only projection of the session's recorded decisions into AP2/x402-draft
vocabulary (the "View Machine Mandate JSON" button). `authority.rules` now
includes `mandate_signature: "ed25519-verified" | "absent"` alongside the
gate constraints; `mandate_id` is the delegated policy id. It authorizes and
moves nothing.

```json
// Response (abridged)
{
  "session_id": "demo-judge",
  "intent": {"category": "laptops", "hard_constraints": {"max_price": 60000},
             "soft_preferences": {"battery_life": 0.6, "price": 0.4}},
  "considered": 7,
  "recommendation": {
    "product": {"id": "LP-TB-01", "name": "...", "base_price": 52990.0, "...": "..."},
    "score": 0.71,
    "score_breakdown": {"battery": 0.42, "price": 0.29},
    "explanation": "..."
  },
  "upsell": {"product": {"id": "AC-TB-SLEEVE", "...": "..."},
             "reason": "Frequently bought with ...",
             "price": 1299.0, "requires_policy_check": true},
  "purchase": {"status": "confirmed", "authorization": {"authorized": true},
               "order_id": "ord_…", "razorpay_order_id": "order_…",
               "razorpay_key_id": "rzp_test_…", "amount": 52990.0},
  "payment": {"status": "confirmed", "order_id": "ord_…"},
  "upsell_purchase": null,
  "upsell_payment": null
}
```

`purchase.status` ∈ `awaiting_payment | confirmed | blocked | out_of_stock |
failed`. With real Razorpay test-mode keys and no completed payment, the
payment leg reports `payment_status_unavailable` and the order is failed with
its reservation released (the no-limbo guarantee); the confirmed ending is
reached via a completed test-mode payment and the webhook below, or via the
demo fixtures (`tests/test_demo.py`).

Errors: `502` when the LLM output cannot be parsed (the `intent_extracted`
failed audit event is written first), `404` for unknown catalog ids.

## Catalog (read-only capability surface)

| Route | Purpose |
|---|---|
| `GET /api/commerce/products?category=laptops&max_price=60000` | Search; category matching is singular/plural tolerant |
| `GET /api/commerce/products/{product_id}` | Product detail |
| `GET /api/commerce/products/{product_id}/policies` | Return/refund/cancellation policy |
| `GET /api/commerce/products/{product_id}/fulfillment` | Fulfillment options |
| `GET /api/commerce/variants/{variant_id}/inventory` | Stock + restock ETA |
| `GET /api/commerce/variants/{variant_id}/price` | Base price + variant delta |
| `POST /api/commerce/calculate-total` | `{variant_id, fulfillment_option}` → total |


### `GET /.well-known/ai-commerce.json`

Agent-discovery manifest for external AI buyers: protocol vocabulary
(NPCI UAP / AP2 Intent-Mandate / x402-style settlement), the federated
merchant identity, the full live catalog with per-merchant trust data
(verified, reliability score), the mandate policy schema, Razorpay test-mode
payment capabilities and guarantees, and every agent-facing endpoint.
No auth; a pure projection of the products + merchants tables.

## Payments

### `POST /api/webhooks/razorpay`

Server-to-server events. Verifies `X-Razorpay-Signature` =
`HMAC-SHA256(raw_body, RAZORPAY_WEBHOOK_SECRET)` — fails closed when the
secret is not configured. `payment.captured` cross-checks the captured amount
in paise against the ordered amount before confirming; `payment.failed`
fails the order and releases the reservation. Idempotent under replay.

```json
// 200 responses
{"status": "ok", "outcome": "confirmed", "order_id": "ord_…"}
{"status": "ok", "outcome": "already_confirmed", "order_id": "ord_…"}
{"status": "ok", "outcome": "failed", "order_id": "ord_…"}
{"status": "ok", "outcome": "refused_confirmed", "order_id": "ord_…"}
{"status": "amount_mismatch", "order_id": "ord_…"}
{"status": "invalid_signature"}
{"status": "ignored", "reason": "unsupported event 'refund.processed'"}

### `POST /api/checkout/abandon`

Widget dismissed without paying: `{"razorpay_order_id"}` → the reservation
is released immediately and the order fails with reason "checkout abandoned
before payment" — the no-limbo guarantee holds on the live-checkout path.
Idempotent: replays return `already_failed` / `refused_confirmed` /
`unknown_order`.

```json
// 200 responses
{"status": "ok", "outcome": "confirmed", "order_id": "ord_…"}
{"status": "ok", "outcome": "already_confirmed", "order_id": "ord_…"}
{"status": "ok", "outcome": "failed", "order_id": "ord_…"}
{"status": "ok", "outcome": "refused_confirmed", "order_id": "ord_…"}
{"status": "amount_mismatch", "order_id": "ord_…"}
{"status": "invalid_signature"}
{"status": "ignored", "reason": "unsupported event 'refund.processed'"}
```


### `POST /api/checkout/verify`

Checkout-widget callback: `{"razorpay_order_id", "razorpay_payment_id",
"signature"}` where `signature = HMAC-SHA256("{order_id}|{payment_id}",
RAZORPAY_KEY_SECRET)`. Verifies the HMAC, then Razorpay's authoritative
payment status; a bad signature or a non-`captured` payment fails the order
and releases the reservation. Top-level `status` ∈ `confirmed |
invalid_signature | payment_not_captured | payment_status_unavailable |
failed | already_confirmed | refused_confirmed | unknown_order`.

## Live audit trace

### `WS /ws/audit/{session_id}`

1. On connect: replays the session's most recent 100 events (oldest first)
   from Postgres.
2. Then streams every new event published to Redis channel
   `audit:{session_id}` in real time.
3. `{"type": "heartbeat"}` frames every 15 idle seconds; clients ignore them.

Event frame format is documented in [audit-events.md](audit-events.md).

### `GET /static/audit.html?session=<id>`

Judge-facing timeline UI. Enter/prefill a session id, connect, watch decisions
arrive live; click an event to expand its full `detail` JSON. Green = `ok`,
red = `blocked`/`failed`.

## Health

`GET /health` → `{"status": "ok", "components": {"database": "ok",
"redis": "ok"}}`.
