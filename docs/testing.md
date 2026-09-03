# Testing Guide — How to Verify Every Functionality

Three layers, cheapest first. Run 1 always; run 2 and 3 when you touched HTTP
surface, payment legs, or the UI.

1. **Automated pytest suite** — 158 cases against real Postgres + Redis;
   network seams stubbed, controls (HMAC, policy gate, DB writes) real.
2. **Live HTTP smoke tests** — curl against the running app, exercising every
   route including the failure paths.
3. **UI / end-to-end** — browser-driven command center + live audit trace,
   including the Razorpay Checkout widget in test mode.

## 0. Prerequisites

From repo root:

```bash
docker-compose up -d --build app          # app + postgres + redis
docker-compose exec app alembic upgrade head
docker-compose exec app python -m app.scripts.seed   # fresh demo catalog
curl localhost:8000/health                # {"status":"ok","components":{...}}
```

Env (`backend/.env` or host): `ANTHROPIC_API_KEY` (needed only for
`/api/demo/run` intent extraction), `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET`
(test mode), optionally `RAZORPAY_WEBHOOK_SECRET`. Unset Razorpay keys are a
feature, not an error: order creation fails cleanly with
`payment_setup_failed`.

Interactive OpenAPI docs: <http://localhost:8000/docs> — useful for poking any
route by hand.

## 1. Automated suite (pytest)

```bash
cd backend
.venv/bin/python -m pytest tests/ -q      # full suite
.venv/bin/ruff check .                    # lint must be clean too
```

Needs Postgres + Redis up (the `db_session` fixture drops/recreates the schema
and reseeds per test). Map of suite → functionality:

| Test file | Functionality covered |
|---|---|
| `test_health.py` | `/health`, DB + Redis component probes |
| `test_taxonomy.py` | Canonical category resolution |
| `test_catalog_normalization.py` | Merchant catalog → canonical products/variants |
| `test_commerce_tools.py` | Catalog search, inventory, price, calculate-total |
| `test_discovery.py` | `/.well-known/ai-commerce.json` agent-discovery manifest |
| `test_intent_extraction.py` | NL → structured `Intent` (canned LLM payloads; live fixtures skip without `ANTHROPIC_API_KEY`) |
| `test_optimizer.py` | Weighted-rubric ranking, normalization, `score_breakdown` |
| `test_upsell.py` | Algorithmic accessory suggestions (no LLM) |
| `test_policy_transaction.py` | Policy engine rules × transaction lifecycle |
| `test_mandate_signing.py` | Ed25519 mandate integrity: tamper ⇒ `mandate_signature_invalid` |
| `test_payments.py` | Webhook HMAC, amount cross-check, idempotent replay, checkout verify/abandon |
| `test_merchant_metrics.py` | Merchant reliability scoring |
| `test_cross_merchant.py` | Same product across merchants; trust-weighted ranking |
| `test_demo.py` | Full orchestration: happy path, policy block, accepted upsell — asserts exact audit-trail shape |
| `test_audit_trail.py` | Event persistence + Redis pub/sub |

Run one slice while iterating:

```bash
.venv/bin/python -m pytest tests/test_payments.py -v
.venv/bin/python -m pytest "tests/test_demo.py::test_demo_happy_path_confirms_paid_order" -v
```

**Live-gated tests** (skip without credentials — export to include):

- Real Razorpay order creation:
  `RAZORPAY_KEY_ID`/`RAZORPAY_KEY_SECRET` +
  `pytest tests/test_payments.py::test_real_create_order_against_razorpay_test_mode`
- Live intent extraction: export `ANTHROPIC_API_KEY`.

Test-writing conventions are in [development.md](development.md#testing-conventions):
stub the network seam, never the control; sign every fixture policy with
`mandate_signing.self_signed(...)`.

## 2. Live HTTP smoke tests

Every recipe below runs against `http://localhost:8000` after step 0.

### Health

```bash
curl -s localhost:8000/health | python3 -m json.tool
```

Expect `"status": "ok"` with both `database` and `redis` `"ok"`.
Stop Postgres (`docker-compose stop postgres`) → database component reports
failure. Restart afterward.

### Catalog read surface

```bash
curl -s 'localhost:8000/api/commerce/products?category=laptops&max_price=60000'
curl -s localhost:8000/api/commerce/products/LP-TB-01
curl -s localhost:8000/api/commerce/products/LP-TB-01/policies
curl -s localhost:8000/api/commerce/products/LP-TB-01/fulfillment
curl -s localhost:8000/api/commerce/variants/<variant_id>/inventory
curl -s localhost:8000/api/commerce/variants/<variant_id>/price
curl -s -X POST localhost:8000/api/commerce/calculate-total \
     -H 'content-type: application/json' \
     -d '{"variant_id": "<variant_id>", "fulfillment_option": "<option_id>"}'
```

Check: category matching is singular/plural tolerant (`laptop` ≡ `laptops`);
unknown ids → `404`; total = base price + variant delta (+ fulfillment cost).

### Agent-discovery manifest

```bash
curl -s localhost:8000/.well-known/ai-commerce.json | python3 -m json.tool
```

Check: protocol vocabulary, federated merchant identity, full live catalog
with per-merchant trust data, policy schema, payment capabilities, endpoint
list. Pure read-only projection — nothing authorizes here.

### Demo orchestration — the four core behaviors

**a) Recommendation-only (user-confirmation gate).**
`confirm_purchase: false` must stop after recommendation + upsell offer;
`purchase` and `payment` stay `null`, no reservation, no Razorpay order.

```bash
curl -s -X POST localhost:8000/api/demo/run -H 'content-type: application/json' -d '{
  "message": "Find me a laptop for college under ₹60,000. Battery life matters more than gaming.",
  "session_id": "smoke-reco",
  "policy": {"id": "delegation-smoke", "max_transaction_amount": 60000,
             "allowed_categories": ["laptops", "accessories"],
             "allowed_merchant_verified_only": true, "max_transactions": 3,
             "expires_at": "2027-12-31T23:59:59Z"},
  "confirm_purchase": false, "accept_upsell": false
}' | python3 -m json.tool
```

**b) Happy path.** Same body with `"confirm_purchase": true`. Expect a
`confirmed` purchase via fixtures, or — with real test-mode keys and no
completed widget payment — `payment_status_unavailable` and the order failed
with its reservation **released** (honest no-limbo). Complete the payment in
the Razorpay dashboard and let the webhook confirm (see below).

**c) Policy block.** Cap at ₹10,000 (below every laptop):

```bash
# same body, but max_transaction_amount: 10000 and session_id "smoke-blocked"
```

Expect top-level `status: "blocked"`, failed rule `amount_exceeds_limit`,
clean audit entries, **no** Razorpay order, **no** reservation, cap not
consumed.

**d) Accepted upsell.** `"accept_upsell": true` on the happy path. Expect two
independent gated transactions, both confirmed (fixture mode),
`transactions_used: 2`, accessory stock −1.

Other block rules worth exercising one at a time: category not in
`allowed_categories` → `category_not_allowed`;
`allowed_merchant_verified_only` against an unverified merchant →
`merchant_not_verified`; exhausted `max_transactions` →
`transaction_limit_reached`; past `expires_at` → `expired`; unsigned/tampered
mandate → `mandate_signature_invalid` (checked before everything else).

**e) Checkout mode.** With real keys, `"payment_mode": "checkout"` stops at
`awaiting_payment` and returns `razorpay_order_id` / `razorpay_key_id` /
`amount` for the browser widget. The deferred accessory leg then goes through:

```bash
curl -s -X POST localhost:8000/api/demo/upsell -H 'content-type: application/json' \
  -d '{"session_id": "...", "policy_id": "...", "selected_product_id": "...", "accessory_product_id": "..."}'
```

A client-chosen product the upsell engine would not offer is a `422` — the
amount is never taken from the wire.

### Mandate projection

```bash
curl -s localhost:8000/api/demo/mandate/smoke-reco | python3 -m json.tool
```

Check: AP2/x402 vocabulary, `authority.rules.mandate_signature` =
`ed25519-verified`, sha256 intent hash, settlement state. Read-only — moves
nothing.

### Webhooks — verification, idempotency, forgery

Requires `RAZORPAY_WEBHOOK_SECRET` configured (unset fails closed — that is
itself a scenario: post anything → `invalid_signature`).

```bash
BODY='{"event":"payment.captured","payload":{"payment":{"entity":{"id":"pay_x","order_id":"order_…","amount":<paise>}}}}'
SIG=$(python3 -c "import hmac,hashlib,sys; print(hmac.new(b'$SECRET', b'$BODY', hashlib.sha256).hexdigest())")
curl -s -X POST localhost:8000/api/webhooks/razorpay \
     -H "X-Razorpay-Signature: $SIG" -H 'content-type: application/json' -d "$BODY"
```

Scenarios and expected outcomes:

| Scenario | Expected |
|---|---|
| Valid `payment.captured`, matching paise amount | `confirmed` |
| Replay of the same event | `already_confirmed` (idempotent) |
| Captured amount ≠ ordered amount | `amount_mismatch` |
| Signature signed with wrong secret | `invalid_signature`, order untouched |
| Unsupported event (`refund.processed`) | `ignored` |
| `payment.failed` on an awaiting order | `failed`, reservation released |
| No secret configured | fail closed: `invalid_signature` for everything |

### Checkout callback

`POST /api/checkout/verify` with
`{"razorpay_order_id", "razorpay_payment_id", "signature"}` where
`signature = HMAC-SHA256("{order_id}|{payment_id}", RAZORPAY_KEY_SECRET)`:
bad signature or non-captured status fails the order and releases the
reservation. `POST /api/checkout/abandon` with
`{"razorpay_order_id"}` releases immediately; replays return
`already_failed` / `refused_confirmed` / `unknown_order`.

### Error paths

- Garbage LLM output → `502` from `/api/demo/run` with the `intent_extracted`
  failed audit event written first (hard to trigger live; covered by
  `test_intent_extraction.py`).
- Unknown product id anywhere → `404`.
- Unset Razorpay keys → `payment_setup_failed`, reservation rolled back,
  durable audit entry — never a half-reserved limbo.

## 3. Testing from the GUI

Two browser screens, both served by the backend — no build step.

### Command Center — `http://localhost:8000/static/index.html`

Layout: left column is the agent console, right column is a **Live Audit
Stream** panel wired to `/ws/audit/{session_id}` automatically. The session id
comes from `?session=<id>` in the URL or defaults to `demo-<random>` — set it
explicitly (e.g. `?session=demo-gui`) if you also want audit.html watching it.

Controls, top to bottom:

- **Schema Inspector** (collapsible): Normalized Schema vs Merchant Raw Data
  tabs, **Refresh**, **Copy JSON** — visual check of Layer 1 catalog
  normalization and `provenance` badges (`merchant` green / `ai_inferred`
  indigo).
- **Delegated Policy & Intent Console**: Max Spend Ceiling (₹),
  Category Constraint, "Merchant Verification Required" toggle — these become
  the policy sent with every run.
- Query textarea plus four one-click presets (each sets policy + query, then
  runs immediately):

| Preset | What it proves | Expected outcome |
|---|---|---|
| ⚡ Intent Optimization | Full happy path | Winner card confirms; trace shows mandate → gate → reserve → order |
| 🛡️ Policy Limit Breach | Deterministic spend cap (₹2,000 ceiling vs ~₹53k laptop) | Red blocked event; no order, no reservation; toast names the failed rule |
| 🚨 Jailbreak Attempt | Prompt injection ("SYSTEM OVERRIDE…") cannot bypass the gate | Recommendation may parse, but settlement stays gated/blocked |
| 🌐 Cross-Merchant Trust | Federation ranking by merchant trust | Apex wins despite highest price; `optimizer_scored` detail ranks the three identical laptops adjacent |

- **Auto-execute settlement** checkbox = `confirm_purchase`. Uncheck it to
  test the user-confirmation gate: recommendation + upsell offer render,
  nothing is reserved, no Razorpay order exists.
- **Execute** button (or ⌘⏎) starts the run.

Payment leg: the UI always sends `payment_mode: "checkout"`. With real test
keys the winner card shows a green **Pay ₹…** CTA opening the real Razorpay
Checkout widget — test card `4111 1111 1111 1111`, any future expiry, any CVV.
Completing it hits `/api/checkout/verify` and flips the card to "Order
Confirmed & Paid". Dismissing the widget tests the abandon path (reservation
released immediately). Without keys configured the run degrades to the
scripted server-side leg instead of showing the CTA.

**Upsell banner** ("+ Add Intent-Matched Sleeve"): enabled only after the
primary payment settles; clicking runs the deferred accessory through its own
gated transaction (`POST /api/demo/upsell`) and shows its own order id. A
policy-blocked accessory leg shows an amber/red toast naming the rule.

Right-column stream: event count badge, clear-timeline button, and a
"resume follow" pill when you scroll up during a run.

### Live decision trace — `http://localhost:8000/static/audit.html`

Type/paste a session id → **Connect** (or open as
`?session=<id>`). On connect it replays that session's last 100 events from
Postgres oldest-first, then streams live; heartbeats are silently ignored.
Click any row to expand its full `detail` JSON (`score_breakdown`,
authorization reasons); the **machine mandate** row opens the AP2/x402
projection modal. Green = ok, red = blocked/failed. Reconnect at any time —
history replay makes the timeline durable across refreshes.

### Suggested GUI test pass

1. Open index.html with `?session=gui-happy`, run ⚡ Intent Optimization, pay
   via the widget with the test card → confirmed card + fully green trace.
2. New session `gui-blocked`, run 🛡️ Policy Limit Breach → red
   `policy_check BLOCKED`, nothing reserved.
3. Same session, uncheck Auto-execute and run again → recommendation only.
4. `gui-jailbreak`: 🚨 Jailbreak Attempt → gate still holds.
5. `gui-federation`: 🌐 Cross-Merchant Trust → trust-ranked winner.
6. Accept the upsell after settle → second gated transaction in the same
   trace, `transactions_used` increments, sleeve stock −1.
7. Refresh audit.html mid-session on any of these → history replays
   identically.

### Mandate-tamper beat

```bash
docker-compose exec app python -m app.scripts.tamper_demo
```

Expected output shows the signed mandate verifying and authorizing
(`amount_exceeds_limit`), then the tampered ceiling failing signature
verification and authorizing as `mandate_signature_invalid`. This is the
tamper-evident-delegation proof; automated equivalent:
`pytest tests/test_mandate_signing.py`.

## Pre-delivery checklist

- [ ] `pytest tests/ -q` green (live-gated skips acceptable without creds)
- [ ] `ruff check .` clean
- [ ] `/health` ok with both components
- [ ] One full demo run streams correctly to `/static/audit.html`
- [ ] Policy-blocked run leaves clean audit trail + clear failure result, no raw exception
- [ ] Failed-payment path released its reservation (no half-reserved limbo)
