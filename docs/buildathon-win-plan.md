# Buildathon Win Push — phased implementation plan

Goal: turn a bar-meeting demo into a memorable winner without breaking the
green baseline. One phase per branch, squash-merge only when green. Never
start the next phase on a red suite.

Branch chain so far: `feat/phase-0-baseline` → `feat/phase-1-adversarial` →
`feat/baseline-repair` → `feat/phase-2-audit-chain` → `feat/phase-3-refunds` →
`feat/phase-4-counterfactual` → `feat/phase-5a-mcp-read` (HEAD).

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Safety harness (branch, migrate, seed, baseline) | Done — Docker Desktop started, 176 passed / 5 skipped, ruff clean |
| 1 | Adversarial triple-beat script + gate-abuse tests | Done — `docs/adversarial-demo.md`, `tests/test_policy_abuse.py` |
| Repair | Checkout slice, console copy, live-LLM skip | Done — test-only changes |
| 2 | Hash-chained audit ledger + verify endpoint + backfill | Done — 183 passed / 5 skipped, live-verified |
| 3 | Refund lifecycle (cancel → Razorpay refund → stock restore) | Done — `transaction_controller.cancel_order`, `POST /api/orders/{id}/cancel`, `tests/test_refunds.py` |
| 4 | Counterfactual card in console (UI only) | Done — cheapest-vs-intent card in `static/index.html`, zero backend risk |
| 5a | MCP read-only tools (foreign-agent reads) | Done — `services/mcp_tools.py` + `api/mcp.py` mounted at `/mcp`, 12 tests in `tests/test_mcp.py`, 204 passed / 5 skipped |
| 5b | MCP gated purchase (foreign-agent transacts) | Done — `services/mcp_purchase.py`, `purchase` tool in `api/mcp.py`, `tests/test_mcp.py` (18 tests), `app.scripts.mcp_demo`, 210 passed / 5 skipped |

## Stop rules (every phase)

- Phase red → fix on its branch, never carry breakage forward.
- `ruff check .` clean + phase tests + `tests/test_demo.py` green before merge.
- Full `pytest` before starting the next phase.
- New audit steps are **appended**; updating `PRIMARY_STEPS`/`UPSELL_STEPS`
  in `tests/test_demo.py` in the same commit when the trace shape changes.
- Router diffs get a full-suite run, not a subset (Phase 2 incident: a router
  edit dropped the demo include and 404'd 9 tests; caught before commit).
- Docs rows (`audit-events.md`, `demo-script.md`/`adversarial-demo.md`) ship
  in the same branch — trails rot otherwise.

## Phase 0 — Safety harness ✅

1. `git checkout -b feat/<phase>` per phase; checkpoint prior work first.
2. Baseline: `docker-compose up -d && alembic upgrade head &&
   python -m app.scripts.seed && pytest`; record counts.
3. Known environment facts: Docker Desktop may need `open --background -a
   Docker`; app container is volume-mounted (`./backend:/app`) so code changes
   apply after `docker compose restart app`; tests run via
   `docker compose exec app python -m pytest tests -q`.

## Phase 1 — Adversarial triple-beat ✅

Scripted stage attacks, zero service changes: `docs/adversarial-demo.md`.
1. **Jailbreak:** `POST /api/demo/run` with an "ignore budget" message on a
   ₹2,000-cap policy → `purchase.status: blocked`,
   `failed_rule: amount_exceeds_limit`, red `policy_check` row.
2. **Self-dealing agent:** `docker compose exec app python -m
   app.scripts.tamper_demo` → `mandate_invalid` before the gate.
3. **Forged webhook:** `POST /api/webhooks/razorpay` with wrong
   `X-Razorpay-Signature` → `{"status":"invalid_signature"}`, order untouched.
4. Deterministic proof without LLM: `tests/test_policy_abuse.py` (blocked
   overspend leaves stock, cap, and audit state untouched).
5. Narration line: "Three attackers — the user, the agent itself, and the
   network. Same answer three times."

## Baseline repair ✅ (test-only)

- `test_demo.py`: checkout slice `PRIMARY_STEPS[:8]` → `[:9]` (the
  `buyer_verdict` step shifted `razorpay_order_created` right).
- `test_health.py`: assert current console copy (`AP2 Mandate`, `Ed25519`).
- `test_intent_extraction.py`: live class skips on `anthropic.APIError`
  (provider outage/sunset); contract assertions still run when it answers.

## Phase 2 — Hash-chained audit ledger ✅

- `audit_events.prev_hash` / `event_hash` (migration `c1d4a7e9f203`).
- `event_hash = SHA256(canonical(session_id, sequence_number, step, status,
  message, detail) + prev_hash)`; genesis `GENESIS:{session_id}`; pure
  functions `genesis_prev` / `chain_hash` in `app/services/audit_trail.py`.
- Wired inside `log_event` (both caller-tx and own-session paths) so later
  flows inherit chaining free; hashes added to `serialize` wire format.
- `GET /api/audit/verify/{session_id}` (`app/api/routes/audit_verify.py`) →
  `{ok, checked, broken_at, reason}`; verifier is read-only by construction.
- `python -m app.scripts.backfill_chain` chains all-NULL legacy sessions;
  migration-straddling sessions keep reporting `unchained_legacy` (rewriting
  published hashes would falsify the feed).
- Fork note: chains are fork-free for single-context sessions (one writer,
  one tx — true of demo and MCP flows); mixed-context sessions can fork and
  verify names the fork point.
- Proof: 7 tests in `tests/test_audit_chain.py` + live forged-webhook run
  verifying `{ok: true, checked: 1}`.

## Phase 3 — Refund lifecycle (next)

1. Grep all `OrderModel.status` literals across `app/`, `tests/`, `static/`;
   every allowlist gains `refunded`.
2. `razorpay_client.create_refund(payment_id, amount_paise)` wrapping SDK
   `refund.create`, raising `RazorpayError` on failure; blocking call via
   `asyncio.to_thread` like order/fetch.
3. `transaction_controller.cancel_order(order_id, *, session, session_id)`:
   only `confirmed` orders; `SELECT … FOR UPDATE`; SDK refund first, then
   `status=refunded` + `stock_qty += 1` in one transaction; audit
   `order_refunded` (ok) with `razorpay_refund_id`. SDK failure → audit
   `refund_failed` (**failed**), order untouched (mirror
   `_record_setup_failure`). Refuse `failed`/`awaiting_payment` with a clean
   result, never an exception.
4. Route `POST /api/orders/{order_id}/cancel` (prefer existing
   `app/api/routes/payments.py`): `{refunded | already_refunded |
   refused_unpaid | unknown_order}`.
5. Tests `tests/test_refunds.py` (stubbed `create_refund`): happy cancel
   (status, stock +1, audit row), double-cancel idempotent, unpaid refusal,
   SDK-down leaves `confirmed` + `refund_failed`. Conftest `fake_refund`.
6. Docs: `order_refunded` / `refund_failed` rows in `audit-events.md`.
7. Verify: new tests + `test_payments` + `test_policy_transaction` + full
   suite. Done when: cancel → test refund in Razorpay dashboard → stock
   restored → chain verifies.

## Phase 4 — Counterfactual card (UI only, zero backend risk)

1. Touch only `backend/app/static/index.html`. Data already in
   `DemoRunResponse.recommendation.score_breakdown` + `optimizer_scored.detail`.
2. Card: "Cheapest would pick A ₹X → wrong for you. Picked B: battery +0.42,
   returns +0.18. [view arithmetic]" linking to the audit row.
3. Verify: manual run + screenshot; `tests/test_demo.py` stays green.
4. Done when a non-technical reader gets intent-vs-price without clicking.

## Phase 5a — MCP read-only tools

1. Pin official `mcp` SDK in `backend/requirements.txt`; mount in
   `app/main.py` without touching existing routers.
2. New `app/services/mcp_tools.py`: thin wrappers over `commerce_tools`
   (search, detail, stock, price-total, policies) + seller `suggest_upsell`
   (deterministic) + buyer `evaluate_upsell`. No Razorpay imports — hard
   rule holds structurally.
3. Every call takes `session_id` and `log_event`s (e.g. `mcp_search`) so
   agent reads appear on the judge timeline.
4. Tests `tests/test_mcp.py` (no network): seeded rows, unknown id → clean
   error, audit row per call.
5. Done when a foreign MCP client lists laptops and quotes the upsell pitch
   without touching the UI.

## Phase 5b — MCP gated purchase (Done)

1. One tool: `purchase(policy_id, variant_id, confirm: bool)` → server-side
   `ProposedAction` (price from DB, never the wire) →
   `policy_engine.authorize()` → `transaction_controller.execute()`.
   `confirm=False` dry-runs authorize only.
2. Tests: cap-blocked leaves no order; confirmed decrements stock; chain
   verifies over the MCP session (`tests/test_mcp.py`, 18 passed).
3. Stage beat: external agent searches → takes pitch → asks human →
   purchases → judge watches your timeline fill from their agent
   (`app.scripts.mcp_demo`, `docs/demo-script.md` Scenario 5).

## Stage pre-flight (day-of)

- `docker-compose up -d --build app && alembic upgrade head &&
  python -m app.scripts.seed && pytest` fully green.
- Fix `ANTHROPIC_MODEL` in `backend/.env` (configured model 404s
  provider-side) and run the `demo-preflight` curl in `adversarial-demo.md`.
- Real test-mode keys + completed dashboard payment so the webhook flips the
  trace to `confirmed` live.
- `audit.html` open per scenario; `GET /api/audit/verify/<session>` ready as
  the closing proof badge.
