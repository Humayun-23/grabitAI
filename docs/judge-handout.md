# Judge Handout — the bar, proven live

**The bar:** every money action must be *explainable, bounded, and gated*; the
audit trail must be visible; one failure must be handled gracefully.
Every claim below is a thing you can point at on screen during the demo —
each audit row is stamped with a wall-clock `ts` and a per-session sequence
number the moment the decision is made (never written retroactively).

**Judge screen:** `http://localhost:8000/static/audit.html?session=<id>` —
live WebSocket timeline; click any row to expand its full decision JSON.

| Bar clause | Point at (audit step) | Where it happens | Automated proof |
|---|---|---|---|
| **Explainable** | `intent_extracted` → parsed category, hard constraints, LLM-derived preference weights. `optimizer_scored` → expandable `score_breakdown`, `merchant_factors`, per-candidate arithmetic strings, weights summing to 1.0 | Scenario 1 (`demo-happy`), trace rows 1–3, seconds after Execute | `test_demo.py::test_demo_happy_path_confirms_paid_order` |
| **Bounded** | `mandate_verified` — Ed25519 signature over the delegation checked *before* the gate. `policy_check BLOCKED` — "INR 52,990 exceeds the ₹10,000 cap; no money moved": no Razorpay order, no reservation, no cap consumed | Scenario 2 (`demo-blocked`), the red `policy_check` row; Scenario 3 shows the cap counting both orders (`transactions_used: 2`) | `test_demo.py::test_demo_policy_block_stops_before_money_moves` |
| **Bounded against its own agent** | `mandate_invalid` (red, fires before any other rule) — stored spend ceiling tampered ₹2,000 → ₹60,000 after signing; private key no longer exists, so it cannot be re-signed | Scenario 4 (`app.scripts.tamper_demo`), its own red line ahead of the blocked `policy_check` | `test_mandate_signing.py` + `test_execute_with_tampered_row_blocks_and_audits_mandate_invalid` |
| **Gated** | Fixed chain, no shortcuts: mandate → policy → reserve → Razorpay order → signature-verified capture → confirmed. The AI buyer never imports payment code — the only path is `ProposedAction → policy_engine.authorize() → transaction_controller → razorpay_client` | Every scenario; the trace *is* the gate order | `test_demo.py` (full chain asserted) |
| **Audit trail** | The timeline itself: append-only `audit_events`, per-session monotonic sequence numbers, green `ok` / red `blocked`+`failed`, history replayed on every connect | All scenarios, `/static/audit.html` | `test_audit_trail.py` |
| **Tamper-evident ledger** | Cryptographic SHA-256 hash chaining (`GENESIS` → linked event hashes). `GET /api/audit/verify/{session_id}` confirms unmanipulated history (`ok: true`, `checked: N`) | Live verification button on trace; all completed flows | `test_audit_chain.py` |
| **Foreign Agent (MCP)** | Model Context Protocol server mounted at `/mcp`: external agents search catalog, negotiate accessories, dry-run authorization (`confirm=False`), and settle (`confirm=True`) without touching payment internals | Scenario 5 (`app.scripts.mcp_demo`), audit events `mcp_search` → `mcp_purchase` | `test_mcp.py` (18 tests) |
| **Graceful failure** | `payment_failed` → reservation released (`released: true`), cap refunded — no limbo. `webhook_rejected` → forged webhook fails closed, order untouched. `payment_setup_failed` → Razorpay outage rolls the reservation back, durable entry remains | Failure beats: replay a captured webhook (Scenario 1), unset keys and re-run Scenario 1 | `test_payments.py`, `test_policy_transaction.py` |

**Revenue half of the track (Layer 2.5):**
`/static/merchant.html` — Growth Console projecting the *same* gated order
rows: confirmed revenue, AOV uplift from algorithmic accessory attach
(₹50,662 with vs ₹47,499 without ≈ +6.7%), honest attach rate
(3 settled / 6 recorded offers). No parallel books.

**Federation bonus (one click):** the emerald **Cross-Merchant Trust**
preset — same laptop, three sellers (Apex 0.95 / TechBazaar 0.87 /
QuickDeals 0.70 reliability); the optimizer picks the most expensive because
trust, returns, and delivery decide. `optimizer_scored` shows all three
ranked adjacent. External agents discover all of it via
`GET /.well-known/ai-commerce.json`.

*Fallback: if the LLM is rate-limited on stage, `pytest backend/tests/test_demo.py`
runs the identical audit-trail shape with a canned payload.*
