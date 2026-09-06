# Buildathon Demo Script

Four scripted scenarios — the first three identical to
`backend/tests/test_demo.py`, the fourth to
`backend/tests/test_mandate_signing.py` — which
must be green before going on stage. Each run streams its decision trace to
`/static/audit.html` in real time; that browser tab is the judge-facing
screen.

## Setup (once, before the audience)

```bash
docker-compose up -d --build app     # app + postgres + redis
docker-compose exec app alembic upgrade head
docker-compose exec app python -m app.scripts.seed   # fresh TechBazaar catalog
curl localhost:8000/health           # {"status": "ok", ...}
```

Environment (host env or `backend/.env`): `ANTHROPIC_API_KEY` (real intent
extraction), `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` (test mode — real
order creation), optionally `RAZORPAY_WEBHOOK_SECRET` for the webhook leg.

Open the judge screen: `http://localhost:8000/static/audit.html` and keep it
beside the terminal. Type a session id per scenario and hit Connect.

## Scenario 1 — Happy path (the college laptop)

Session id: `demo-happy`.

```bash
curl -X POST localhost:8000/api/demo/run -H 'content-type: application/json' -d '{
  "message": "Find me a laptop for college under ₹60,000. Battery life matters more than gaming.",
  "session_id": "demo-happy",
  "policy": {"id": "delegation-demo", "max_transaction_amount": 60000,
             "allowed_categories": ["laptops", "accessories"],
             "allowed_merchant_verified_only": true, "max_transactions": 3,
             "expires_at": "2026-08-26T23:59:59Z"},
  "confirm_purchase": true, "accept_upsell": false
}'
```

Narrate the timeline as it fills: intent parsed → hard constraints keep N of M
→ winner with its `score_breakdown` (click the `optimizer_scored` row to show
it) → upsell offered but NOT accepted → `mandate_verified` (the delegation's
Ed25519 signature checked before the gate) → policy allows → unit reserved →
Razorpay order created → payment verified → **confirmed**. Then replay the
captured webhook and point at `already_confirmed`:

```bash
# order/payment ids come from the run response (purchase.razorpay_order_id)
BODY='{"event":"payment.captured","payload":{"payment":{"entity":{"id":"pay_replay","order_id":"order_…","amount":<amount_paise>}}}}'
SIG=$(python3 -c "import hmac,hashlib,sys; print(hmac.new(b'$WEBHOOK_SECRET', b'$BODY', hashlib.sha256).hexdigest())")
curl -s -X POST localhost:8000/api/webhooks/razorpay -H "X-Razorpay-Signature: $SIG" -H 'content-type: application/json' -d "$BODY"
```

Equivalent automated proof: `pytest backend/tests/test_demo.py::test_demo_happy_path_confirms_paid_order`.

With real test-mode keys the live payment leg reports
`payment_status_unavailable` (no actual payment was made) and the order is
failed with its reservation released — the honest no-limbo behavior. The
fully green confirmed trace is what the fixtures assert; on stage, complete
the payment in the Razorpay dashboard and let the webhook flip the trace.

## Scenario 2 — Policy block (bounded AI in action)

Session id: `demo-blocked`. Same query, but the delegation caps a single
transaction at ₹10,000 — below every laptop.

```bash
curl -X POST localhost:8000/api/demo/run -H 'content-type: application/json' -d '{
  "message": "Find me a laptop for college under ₹60,000. Battery life matters more than gaming.",
  "session_id": "demo-blocked",
  "policy": {"id": "delegation-demo", "max_transaction_amount": 10000,
             "allowed_categories": ["laptops", "accessories"],
             "allowed_merchant_verified_only": true, "max_transactions": 3,
             "expires_at": "2026-08-26T23:59:59Z"},
  "confirm_purchase": true
}'
```

The trace runs green through the recommendation, then `policy_check BLOCKED`
— *"Amount INR 52,990.00 exceeds the delegated per-transaction cap of INR
10,000.00; no money moved."* Point out what did NOT happen: no Razorpay
order, no reservation, no cap consumed. The AI wanted to buy; the delegation
said no; the trail proves it.

Automated proof: `…::test_demo_policy_block_stops_before_money_moves`.

## Scenario 3 — Upsell (revenue growth, same gate)

Session id: `demo-upsell`. Happy path again, with `"accept_upsell": true`.

The trace shows the primary purchase confirm (10 green events, including
`mandate_verified`), then the
accessory running through its OWN authorized transaction: policy check →
reserve → Razorpay order → payment verified → confirmed. Both orders in the
response are `confirmed`; the cap counts both (`transactions_used: 2`); the
sleeve's stock drops by one.

Automated proof: `…::test_demo_accepted_upsell_runs_own_authorized_transaction`.

## Scenario 4 — Mandate tamper (the agent rewrites its own limits)

The delegation is now an Ed25519-signed mandate: signed once at creation,
verified before every use. This beat shows what happens when the agent (or
anything else) edits the stored spend ceiling AFTER signing:

```bash
docker-compose exec app python -m app.scripts.tamper_demo
```

Output:

```
1. signed mandate (ceiling INR 2,000):
   signature verifies: True
   authorize: amount_exceeds_limit
2. tampered mandate (ceiling bumped to INR 60,000, NOT re-signed):
   signature verifies: False
   authorize: mandate_signature_invalid
   reason:    Policy mandate failed integrity check — refusing to authorize. …
```

Narration: *"The agent wants a ₹52,990 laptop but its mandate caps it at
₹2,000. So it quietly raises its own ceiling to ₹60,000 — without the
private key, which no longer exists. The signature check catches it before
any other rule runs."* On the live trace this is its own red `mandate_invalid`
line ahead of the blocked `policy_check`. The private key is generated
server-side at policy creation and dropped immediately — only the public key
and signature persist — so nobody can re-sign a tampered mandate. Honest
scope: this demonstrates tamper-evident delegation (AP2 Intent-Mandate
concept), not user-held keys or W3C Verifiable Credentials.

Automated proof: `pytest backend/tests/test_mandate_signing.py` (tampered
field, wrong key, malformed signature, full gate chain) and
`…::test_execute_with_tampered_row_blocks_and_audits_mandate_invalid` for the
end-to-end DB-row tamper.

## Scenario 5 — Foreign MCP Agent (the agentic commerce beat)

Session id: `mcp-foreign-demo`.

An external autonomous agent (Claude Desktop, Cursor, or foreign script) connects
to grabitAI's official MCP server endpoint mounted at `/mcp` (or runs via SDK).
The foreign agent drives the entire commerce cycle without touching our web UI:
searches products → inspects live catalog detail → receives the seller's complement
pitch → runs advisory evaluation against its human's spend ceiling → dry-runs authorization
(`confirm=False`) → executes confirmed purchase (`confirm=True`).

To run the full beat live on stage:

```bash
docker-compose exec app python -m app.scripts.mcp_demo mcp-foreign-demo
```

Narration: *"Here is an external AI agent using Model Context Protocol to interact with
our merchant federation. Notice how the agent reads products, gets a complementary
sleeve pitch from the merchant, and checks its mandate. When it decides to purchase,
it calls `purchase(policy_id, variant_id, confirm=True)`. The agent never passes a
price over the wire — the gate reads the DB row directly, verifies the Ed25519 mandate,
reserves the physical stock, and creates the Razorpay test order. The judge watches
the entire timeline fill live in `audit.html`, and we close with cryptographic proof:
`GET /api/audit/verify/mcp-foreign-demo` returns `ok: true`."*

Automated proof: `pytest backend/tests/test_mcp.py` (18 tests verifying read tools,
cap blocks, confirmed stock decrements, and full-session hash chaining).

## UI preset — Cross-Merchant Trust (federation showcase)

The demo UI's emerald **Cross-Merchant Trust** preset button tells the
federation story in one click: the same Book B 14 hardware, three sellers
(Apex 0.95 / TechBazaar 0.87 / QuickDeals 0.70 reliability), and a query that
de-emphasizes specs and price — so merchant trust, return policy, and
delivery decide. The optimizer picks Apex despite it being the most
expensive; the `optimizer_scored` audit detail shows all three identical
laptops ranked adjacent by merchant factors.

## Fallback if the LLM is rate-limited on stage

The demo endpoint needs `ANTHROPIC_API_KEY` only for step 1. If the provider
is down, run the same scenarios via pytest — they use a canned LLM
payload and assert the identical audit-trail shape:

```bash
cd backend && .venv/bin/python -m pytest tests/test_demo.py -v
```

## Failure beats (optional, if judges push)

- **Forged webhook**: POST a `payment.captured` body signed with the wrong
  secret → `invalid_signature`, order untouched, red `webhook_rejected` event.
- **No webhook secret configured**: every webhook fails closed.
- **Razorpay down**: unset the keys, re-run scenario 1 → `payment_setup_failed`,
  reservation rolled back, durable audit entry, no limbo.
