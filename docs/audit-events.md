# Audit Events

Every money-moving or gate-keeping decision writes one audit event **at the
moment the decision is made** — never retrofitted. Each event is persisted to
`audit_events` and published to Redis channel `audit:{session_id}`;
`WS /ws/audit/{session_id}` fans both history and live events out to the
judge-facing timeline.

## Wire format

```json
{
  "id": 42,
  "sequence_number": 7,
  "session_id": "demo-judge",
  "ts": "2026-08-25T21:00:55.312000+00:00",
  "step": "razorpay_order_created",
  "status": "ok",
  "message": "Razorpay order order_TU3Kk8pvyEtpNx created for INR 52,990.00.",
  "detail": {
    "razorpay_order_id": "order_TU3Kk8pvyEtpNx",
    "amount_paise": 5299000,
    "receipt": "ord_ab12cd34ef56aa00"
  }
}
```

`status` ∈ `ok | blocked | failed`. `message` is the human-readable one-line
summary shown in the timeline; `detail` is the expandable JSON (score
breakdowns, failed policy rules, order ids, …). `sequence_number` is a
per-session monotonic counter allocated at log-call time — it, not the
physical insertion id, defines trace order. Every event also carries
`prev_hash` / `event_hash`: `event_hash =
SHA256(canonical(session_id, sequence_number, step, status, message, detail) +
prev_hash)`, genesis `prev_hash = "GENESIS:{session_id}"` — see Chain
verification below.

## Event catalog

Emitted in chain order for a successful `POST /api/demo/run` with upsell
acceptance:

| # | Step | Emitted by | Status | Detail highlights |
|---|---|---|---|---|
| 1 | `intent_extracted` | `intent_extraction` | ok / **failed** (unparseable LLM output) | category, hard constraints, soft preference weights |
| 2 | `candidates_filtered` | `api/demo.py` | ok | category, searched vs. survivors after hard constraints + stock |
| 3 | `optimizer_scored` | `optimizer` | ok | feature `weights`, survivor count, winner id/score, full `score_breakdown`, `merchant_factors`, plus the machine-checkable evaluation (`derived_weights` summing to 1.0, per-candidate `raw`/`normalized`/`calculation` strings, `tiebreaker_applied`) (`merchant_id`, raw reliability, raw return-policy score) for cross-merchant comparison |
| 4 | `upsell_suggested` / `upsell_declined` | `upsell` (seller agent) | ok | selected product, offered product + price, pitch + `reason_source` (`llm` / `template` / `llm_fallback`; price always from DB) |
| 4b | `buyer_verdict` | `upsell` (buyer agent, advisory) | ok | `worth_it`, price ratio, budget/cap guards, rationale + `source` (`llm` / `deterministic` / `llm_fallback`) — guards can veto an LLM yes; never blocks; the human decides via `accept_upsell` |
| 5a | `mandate_verified` | `transaction_controller` | ok | policy id, `scheme: ed25519`, the five signed fields — signature over the canonical constraint bytes verified before the gate runs |
| 5b | `mandate_invalid` | `transaction_controller` | **blocked** | policy id, `signature_present`/`public_key_present` — emitted when the persisted policy no longer matches its Ed25519 signature (`mandate_signature_invalid`): tampered, unsigned, or malformed |
| 6 | `policy_check` | `transaction_controller` | ok / **blocked** | policy snapshot, `transactions_used/max`; on block: the `failed_rule` (`mandate_signature_invalid`, `amount_exceeds_limit`, `category_not_allowed`, `merchant_not_verified`, `transaction_limit_reached`, `expired`, `unknown_policy`) |
| 7 | `inventory_miss` | `transaction_controller` | **blocked** | variant, restock ETA |
| 8 | `inventory_reserved` | `transaction_controller` | ok | order id, remaining qty (written inside the reservation transaction) |
| 9 | `razorpay_order_created` | `razorpay_client` | ok | Razorpay order id, amount in paise, receipt |
| 11 | `order_confirmed` | `transaction_controller` | ok | order/payment ids, captured amount — reservation becomes a committed sale |
| 12 | `payment_failed` | `transaction_controller` | **failed** | reason, whether stock was released (never for captured money) |
| 13 | `payment_setup_failed` | `transaction_controller` | **failed** | Razorpay order creation failed; reservation rolled back, nothing moved |
| 14 | `webhook_rejected` | `api/routes/payments.py` | **blocked** | signature prefix; forged/untrusted webhook, order untouched |
| 15 | `razorpay_refund_issued` | `razorpay_client` | ok | SDK-level fact: payment id, refund id, exact paise — emitted before the state transition |
| 16 | `order_refunded` | `transaction_controller` | ok | order/payment/refund ids, amount, `released: true` — stock + delegation cap restored; money moved back |
| 17 | `refund_failed` | `transaction_controller` | **failed** | order stays `confirmed`, nothing moved — retry later; reason (`missing_payment_id`, SDK error) |
| 18 | `mcp_search` | `mcp_tools` (foreign MCP client) | ok / **failed** | category, max_price, `result_count` + `result_ids` (cheapest-first) |
| 19 | `mcp_product_detail` | `mcp_tools` | ok / **failed** | product id, name, merchant, DB base price |
| 20 | `mcp_stock` | `mcp_tools` | ok / **failed** | variant availability (`in_stock`, `qty`) |
| 21 | `mcp_price_total` | `mcp_tools` | ok / **failed** | variant, fulfillment method, subtotal/fulfillment/total breakdown |
| 22 | `mcp_policies` | `mcp_tools` | ok / **failed** | return window, refund type, cancellation flag |
| 23 | `mcp_purchase_preview` | `mcp_purchase` (foreign MCP client) | ok / **blocked** / **failed** | policy id, action, authz detail (`confirm=False` dry-run; no stock reserved, no money moved) |
| 24 | `mcp_purchase` | `mcp_purchase` | ok / **blocked** / **failed** | policy id, action (`confirm=True` initiation); gate runs immediately after on the same single context |

MCP upsell reads reuse their domain steps instead of double-logging: the
seller pitch emits `upsell_suggested` / `upsell_declined` (deterministic,
cheapest-first, price from the DB) and the advisory verdict emits
`buyer_verdict`. MCP purchase calls derive `ProposedAction` price and merchant
details strictly from database rows (never client parameters). One foreign-agent
call, one row — misses are typed `NotFound` errors with a **failed** row, never
a 500.
Guarantees worth pointing at during the demo:
- A **blocked** transaction leaves stock, cap, and Razorpay untouched — the
  trail shows exactly which rule stopped it and why no money moved.
- A **tampered mandate** — the stored spend ceiling edited after signing —
  fails `mandate_invalid` BEFORE any other rule: the agent cannot alter its
  own delegation, and the trail proves the attempt.
- A **failed** payment releases the reservation and refunds the cap
  (`payment_failed` with `released: true`); a failure notification arriving
  *after* capture is refused (`refused_confirmed`) — captured money is never
  given back by a later event.
- A Razorpay outage mid-gate rolls the reservation back and still leaves a
  durable `payment_setup_failed` entry — no half-reserved limbo.

## Storage & streaming internals

- Table `audit_events(session_id, created_at, sequence_number, step, message,
  detail JSONB, status)`, indexed on `(session_id, sequence_number)`.
- Ordering allocator: `audit_session_counters(session_id, last_sequence)`,
  advanced by an atomic `INSERT … ON CONFLICT DO UPDATE … RETURNING` upsert in
  an autonomous transaction at every `log_event` call. Events from mixed
  contexts — the caller's transaction vs the audit runtime's own session —
  therefore interleave strictly by log-call order; a rolled-back transaction
  leaves a gap rather than reusing a number (monotonic, not gapless).
- Publish channel: `audit:{session_id}`. Publishing is best-effort (a Redis
  outage degrades the live feed, never the gate); the database row is the
  source of truth. The WebSocket handler subscribes BEFORE replaying history
  and drops any live frame whose sequence ≤ the replayed high-water mark —
  no connect-race gap, no duplicates. The browser client buffers live frames
  and releases them in sequence order (800 ms gap-flush), so out-of-band
  events that arrive early still render in decision order.
- Engines/Redis clients are cached per event loop inside `audit_trail`;
  `release_loop_resources()` disposes the current loop's pair (used by the
  test suite).

## Live UI

`/static/audit.html?session=<id>` — vertical timeline: timestamp, step badge,
one-line summary, status color (green `ok`, red `blocked`/`failed`); click a
row to expand the full `detail` JSON. Auto-reconnects with backoff, replays
history on every connect, and follows the tail unless you scroll up.

## Chain verification

`GET /api/audit/verify/{session_id}` recomputes the session's hash chain from
genesis and returns `{ok, checked, broken_at, reason}`. The verifier is
read-only — it never logs an event, since logging would mutate the chain it
checks. `reason` ∈ `ok | no_events | unchained_legacy | prev_mismatch |
hash_mismatch`. Pre-migration rows have NULL hashes and report
`unchained_legacy`; `python -m app.scripts.backfill_chain` chains
all-NULL sessions in place (sessions straddling the migration keep
reporting legacy — rewriting published hashes would falsify the feed).
Chains are fork-free for single-context sessions (one writer, one
transaction — true of the demo and MCP purchase flows); mixed-context
sessions can fork and verify names the fork point.
