# AgentCommerce (grabitAI) — Architectural Deep Dive

Authoritative technical reference for the entire system. Every claim in this
document is grounded in the actual source under `backend/app/`. Read
`docs/architecture.md` for the one-page summary; this document is the full
machinery.

---

## 1. High-Level Architecture & Paradigm Shift

### 1.1 The core thesis: human-centric commerce pipelines fail for agents

Traditional e-commerce is a **UI protocol**. Its contract with the buyer is:

1. Render HTML product pages and let a human eyeball them.
2. Accumulate a cart through manual clicks.
3. Ask the human to re-authorize every single purchase.

Every step assumes a **human in the loop with unlimited attention**. An
autonomous AI buyer breaks every one of those assumptions:

| Human assumption | Why it fails for an agent |
|---|---|
| Browse rendered pages | An agent consumes structured data, not DOM. Scraping HTML is lossy, slow, brittle. |
| Manual cart assembly | An agent evaluates hundreds of candidates per request; cart-click latency dominates and adds no decision quality. |
| Per-purchase manual approval | Kills autonomy — the entire value of an agent shopper disappears if a human clicks "buy". |
| Trust the agent because it *says* it will obey | A prompted LLM has no enforced authority boundary. Prompt injection or hallucination can produce any action. |
| Human-readable returns policies as prose | Agents need machine-comparable policy features (return window days, refund type) to rank offers deterministically. |

AgentCommerce therefore inverts the stack: the merchant exposes a **machine-
native catalog + a signed spending mandate + a deterministic authorization
gate**, and the buying agent's LLM is confined to exactly one job it is good
at — turning natural language into structured intent. Everything downstream of
that parse is deterministic Python arithmetic and SQL.

The pitch in one sentence: **the LLM cannot move money because money movement
is not in its import graph.**

### 1.2 System interaction loop

```mermaid
flowchart TD
    A["POST /api/demo/run<br/>(natural-language message + DelegatedPolicy)"] --> B["Intent Extraction<br/>services/intent_extraction.py<br/>ONE Anthropic call → Intent(category, hard_constraints, soft_preferences)"]
    B --> C["Product Discovery<br/>commerce_tools.search_products()<br/>taxonomy-normalized SQL filter"]
    C --> D["Hard-Constraint Filter<br/>optimizer.filter_candidates()<br/>category / max_price / in-stock"]
    D --> E["Weighted Rubric Scoring<br/>optimizer.score_candidates()<br/>min-max normalization × weights, pure arithmetic"]
    E --> F{"Layer 2.5 Upsell<br/>services/upsell.py"}
    F --> G["ProposedAction<br/>(a REQUEST, never authority)"]
    G --> H["Policy Engine authorize()<br/>Ed25519 mandate verify → expiry → category →<br/>merchant verified → amount cap → tx cap"]
    H -- blocked --> K["Clean audit entry + failure result.<br/>NO Razorpay call."]
    H -- authorized --> I["Transaction Controller execute()<br/>begin_nested savepoint · FOR UPDATE row locks<br/>stock−1, transactions_used+1, order row"]
    I --> J["Razorpay Seam<br/>razorpay_client.create_order() (test mode,<br/>asyncio.to_thread, RazorpayError seam)"]
    J --> L["Checkout callback / webhook<br/>HMAC-SHA256(order_id|payment_id) verify<br/>→ confirm_payment / fail_payment"]
    L --> M["Order confirmed: reservation becomes sale.<br/>Failure: reservation released, counter refunded."]
    B & D & E & F & H & I & J & L -.-> N["audit_trail.log_event()<br/>Postgres audit_events (truth)<br/>+ Redis pub/sub audit:{session_id} (best-effort)"]
    N --> O["GET /ws/audit/{session_id}<br/>replay from Postgres + live pub/sub frames + heartbeats"]
```

Note the shape: the loop is **linear and bounded**. There is no agentic
tool-calling loop; there are exactly six phases per run, each emitting one or
more audit events at the moment its decision is made.

### 1.3 Separation of concerns: where the LLM is allowed to exist

The codebase enforces a strict capability partition:

**LLM-permitted (exactly one place):**
- `services/intent_extraction.py` — one Anthropic `claude-sonnet-4-6` call that
  maps the user message to `{category, hard_constraints, soft_preferences}`.
  That's it. One shot, no retries-with-tools, no conversation.

**Deterministic-only (LLM calls prohibited by design):**
- `services/optimizer.py` — scoring is min-max normalization × weights,
  rounded to 6 decimals. Docstring: *"Pure arithmetic; no LLM."*
- `services/upsell.py` — accessory suggestions are SQL lookups over
  `accessory_for_categories` tags. No model inference.
- `services/policy_engine.py` — `authorize()` is pure synchronous Python over
  the proposed action vs. the delegated policy. No I/O at all.
- `services/transaction_controller.py`, `services/razorpay_client.py` — state
  machines and SDK seams.

**Enforced module-boundary rule** (`AGENTS.md` hard rule, restated in
`policy_engine.py`'s docstring):

```
ai_buyer / optimizer / intent_extraction / upsell
        │ ProposedAction (a request, never authority)
        ▼
policy_engine.authorize()          ← imports NO payment module
        ▼
transaction_controller.execute()   ← imports policy_engine AND razorpay_client
        ▼
razorpay_client                    ← the ONLY path to Razorpay
```

`intent_extraction.py`, `optimizer.py`, and `upsell.py` must never import
`razorpay_client` directly or transitively. This is why "the LLM can't move
money" is a **structural property, not a prompt instruction**: even a fully
jailbroken model output can only alter the `Intent` object; converting an
intent into a payment requires passing through pure-Python gates the LLM never
executes.

Why this beats "agent with tools in a loop": see §5.4 (defense playbook).

---

## 2. End-to-End Execution Trace: `POST /api/demo/run`

Handler: `app/api/demo.py::run_demo` (`@router.post("/run",
response_model=DemoRunResponse)`). Request payload carries:

```json
{
  "message": "I need a laptop under ₹60,000 for gaming; battery life matters more than gaming performance.",
  "session_id": "sess_abc123",
  "accept_upsell": true,
  "payment_mode": "checkout",
  "policy": {
    "id": "pol_demo",
    "max_transaction_amount": 70000.0,
    "allowed_categories": ["laptop", "accessory"],
    "allowed_merchant_verified_only": true,
    "max_transactions": 2,
    "expires_at": "2026-12-31T23:59:59Z"
  }
}
```

### Phase 0 — Mandate creation (before anything else)

```python
policy = request.policy
if policy.signature is None or policy.public_key is None:
    policy = mandate_signing.self_signed(policy)

await session.merge(DelegatedPolicyModel(...))
await session.flush()
```

`mandate_signing.self_signed()` generates an **Ed25519 keypair**, signs the
canonical policy bytes, attaches base64 public key + signature, and **drops
the private key on return** — it is never persisted. The signature covers
exactly five scoped fields via `canonical_policy_bytes()`:

```python
payload = {
    "allowed_categories": sorted(policy.allowed_categories),
    "allowed_merchant_verified_only": bool(...),
    "expires_at": expires.astimezone(UTC).isoformat(),
    "max_transaction_amount": float(...),
    "max_transactions": int(...),
}
return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
```

Sorted keys + compact separators + UTC-normalized timestamp ⇒ the same logical
policy always yields identical bytes, so verification is reproducible. Any
later mutation of the stored row (e.g., an agent bumping its own spend cap)
breaks the Ed25519 verification and the gate refuses before evaluating any
other rule. Honest scope note (from the module docstring): this demonstrates
*tamper-evident delegation*, not user-held keys or AP2 compliance.

### Phase 1 — Intent extraction (`services/intent_extraction.py`)

One LLM call:

```python
response = await anthropic_client.messages.create(
    model=settings.anthropic_model,   # claude-sonnet-4-6
    max_tokens=1024,
    system=SYSTEM_PROMPT,
    messages=[{"role": "user", "content": user_message}],
)
```

**Prompt structure.** `SYSTEM_PROMPT` demands JSON only ("no markdown fences,
no preamble") matching `{category, hard_constraints, soft_preferences}`, and
encodes three semantic rules:
1. `hard_constraints` = satisfiable yes/no filters; budget phrasing maps to
   `"max_price"` as a number (`"under ₹60,000"` → `{"max_price": 60000}`).
2. `soft_preferences` = ranking weights; phrasing like *"battery matters more
   than gaming"* must yield `battery_life > gaming_performance`.
3. Weights need not sum to 1 — **only relative magnitude matters; the caller
   normalizes**.

**JSON fence stripping** (`_parse_json_payload`): models frequently emit
fences anyway despite the instruction, so parsing is fence-tolerant:

```python
fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL)
if fence_match:
    cleaned = fence_match.group(1)
data = json.loads(cleaned)
```

Malformed output raises `IntentExtractionError`, which the handler converts to
HTTP 502 after writing a failed `intent_extracted` audit event.

**Constraint sanitization** (`_normalize_preferences`): drops non-numeric,
boolean, and non-positive entries, lowercases keys, then renormalizes:

$$w_i^{'} = \frac{w_i}{\sum_j w_j}, \qquad \sum_i w_i^{'} = 1.0$$

```python
cleaned = {str(k).strip().lower(): float(v) for k, v in raw.items()
           if isinstance(v, int | float) and not isinstance(v, bool) and v > 0}
total = sum(cleaned.values())
return {key: weight / total for key, weight in cleaned.items()}
```

Category passes through `normalize_category()` (§2 taxonomy below). The result
is a Pydantic `Intent` and an `intent_extracted` audit event carrying the full
parsed structure.

### Phase 2 — Catalog search & hard-constraint filtering

**Candidate retrieval** — `commerce_tools.search_products(intent.category,
max_price)` runs a single SQL query whose category predicate resolves both
sides through the canonical taxonomy:

```python
forms = category_match_set(category)          # {"laptop", "laptops"} etc.
stmt = select(ProductModel).where(func.lower(ProductModel.category).in_(forms))
if max_price is not None:
    stmt = stmt.where(ProductModel.base_price <= max_price)
stmt = stmt.order_by(ProductModel.base_price)  # ascending price — stable contract
```

**Taxonomy normalization** (`services/taxonomy.py`): every category comparison
anywhere in the pipeline (intent vs catalog rows, policy allowlist vs action,
accessory tag vs selected product) goes through `normalize_category` — trim,
lowercase, explicit alias table, English inflection fallback. Canonical form
is the singular noun (`laptop`, `battery`, `accessory`); mass nouns keep their
plural-looking form (`electronics`). This exists because LLM-produced category
strings are not consistently pluralized, and naive suffix-stripping produces
malformed tokens (`"accessorie"` — which is itself an accepted legacy alias
that self-heals on read).

**Boundary checks** — `optimizer.filter_candidates()` applies three hard cuts,
each documented as inclusive/exclusive:

1. Wrong canonical category — skipped entirely when `intent.category` is empty
   (no stated category ⇒ search everything).
2. Over budget: `max_price` is an **inclusive ceiling**
   (`product.base_price > max_price ⇒ drop`).
3. Out of stock: enforced only when the caller passes
   `available_product_ids` — stock lives on variants, not products, so
   `commerce_tools.in_stock_product_ids()` precomputes
   `SELECT DISTINCT product_id FROM variants WHERE stock_qty > 0`.

A `candidates_filtered` audit event records `searched` vs `survivors`.

### Phase 3 — Rubric scoring engine (`services/optimizer.py`)

**Feature mapping.** Free-form preference names collapse onto five scorable
features via substring matching (`_FEATURE_KEYS`, first match wins):
`battery` ← contains "batter"; `price`; `gaming`; `reliability` ← "reliab";
`return_policy` ← "return"|"refund"|"hassle". Multiple preferences mapping to
one feature have their weights summed, then renormalized to Σ=1 (rounded to 6
decimals).

**Raw feature series** (`_raw_feature_series`) — per-feature vectors keyed by
product id:
- `battery` ← `extensions.electronics.battery_hours` (missing extension ⇒ `None`)
- `price` ← **negated**: `-base_price`, so "higher is better" holds uniformly
  across all features (the inverted-metric penalty)
- `gaming` ← `gaming_benchmark_score`
- `reliability` ← merchant's `reliability_score` (join via `merchant_id`)
- `return_policy` ← `_policy_score(policies[product.id])`:

$$\text{policy\_score} = \text{return\_window\_days} + \underbrace{(\text{full}=30,\ \text{partial}=10,\ \text{none}=0)}_{\text{refund bonus}} + \underbrace{(15 \text{ if cancellable else } 0)}_{\text{cancellation bonus}}$$

Monotonic in every dimension, so it is valid input to min-max.

**Min-max normalization** (`_min_max`):

$$x_i^{norm} = \frac{x_i - \min(x)}{\max(x) - \min(x)}$$

Edge handling, exactly as implemented:
- All values missing for a feature ⇒ every product gets $0.0$.
- **Uniform span** ($\max = \min$, span $= 0.0$): division by zero avoided by
  returning $0.0$ for everyone — a feature that doesn't differentiate cannot
  contribute, rather than arbitrarily rewarding one product.
- Missing individual value (`None`) ⇒ $0.0$ **without stretching the range**:
  the min/max are computed over present values only, so absent data scores
  floor but does not distort the scale for products that do report the metric.

**Scoring** — per candidate:

$$\text{score} = \sum_f x_f^{norm} \cdot w_f$$

rounded to 6 decimals per term and in total. Every candidate carries:
- `score_breakdown`: `{feature: norm × weight}` dict (stored on the audit event),
- `calculation` string — the judge-facing arithmetic, e.g.
  `battery (1.000 x 0.400) + price (0.812 x 0.600) = 0.887` — proof the score
  is reproducible by hand,
- a generated explanation naming the top contributing feature.

**Ranking & tiebreaker**: sort key `(-score, product_id)` — descending score,
**ascending product id as deterministic tiebreak**. When top two scores are
equal, `evaluation["tiebreaker_applied"] = True` is surfaced in the audit event
so judges never mistake ordering for judgment.

If survivors exist but no weights were extracted, every survivor scores 0.0
and ordering is purely id-ascending; explanation reads "Passed hard
constraints; no stated priority differentiated this candidate."

An `optimizer_scored` audit event carries derived weights, per-candidate
raw/normalized/calculation, winner id/score/breakdown, plus raw
`merchant_factors` (reliability, return-policy score of the winner) for the
live trace.

### Phase 3.5 — No-survivor early exit

Zero candidates ⇒ commit, return `recommendation=None` with `considered=N`.
Clean response, no exception.

### Layer 2.5 — Revenue growth upsell (`services/upsell.py`)

`suggest_upsell(winner.product, winner.product.merchant_id)` answers one
question: does the same merchant carry a complement tagged for the selected
category?

**Accessory discovery rule** — SQL fetch of the merchant's other products,
filtered in Python by tag intersection:

```python
complements = [p for p in rows
               if wanted and any(normalize_category(c) == wanted
                                 for c in (p.accessory_for_categories or []))]
```

A laptop sleeve survives because its row carries
`accessory_for_categories: ["laptops"]` and `normalize_category("laptops")
== normalize_category("laptop") == "laptop"`.

**Stock verification** — a second query collects `(product_id, stock_qty)`
for all complement variants; only products with ≥1 variant where `qty > 0`
survive. Both decline paths (`no complement-tagged products`,
`complements out of stock`) write `upsell_declined` audit events — absence of
an offer is itself logged.

**Deterministic choice**: cheapest in-stock complement wins;
`(base_price, id)` ascending tiebreak.

**Why offered, never auto-added** — three reasons baked into the contract:
1. **Revenue ethics/transparency**: the primary recommendation was chosen by
   the user's own weighted rubric; silently inflating the order would corrupt
   the trust story that is the whole pitch.
2. **Gate integrity**: the suggestion object carries
   `requires_policy_check=True` hard-coded — there is deliberately no lighter
   path. An accepted accessory goes through `transaction_controller.execute()`
   against the same mandate: same amount cap, same category allowlist, same
   transaction counter. If the accessory exceeds the cap, it blocks like
   anything else.
3. **Auditability**: `upsell_suggested` / `upsell_declined` /
   (on acceptance) a second fully gated transaction leg appear as distinct
   timeline lines.

In `/run` with auto-confirm mode (`payment_mode != "checkout"`), acceptance
(`request.accept_upsell`) executes the accessory leg only after the primary
payment confirmed; in live-checkout mode it is deferred to
`POST /api/demo/upsell`, called post-confirm.

### Phase 5 — Transaction controller & safe checkout (`services/transaction_controller.py`)

`execute(action, policy, session, session_id)` — the transaction discipline:

```python
try:
    if session.in_transaction():
        async with session.begin_nested():          # SAVEPOINT
            return await _run_gated(session, action, policy.id, session_id)
    async with session.begin():
        return await _run_gated(session, action, policy.id, session_id)
except razorpay_client.RazorpayError as exc:
    return await _record_setup_failure(session, action, policy.id, exc, session_id)
```

**Savepoint (`begin_nested`) discipline.** The route handler owns an open
transaction for the whole demo run (FastAPI `Depends(get_db)` session). The
gate runs inside a SAVEPOINT so that a Razorpay setup failure rolls back only
the gate's writes (stock decrement, counter increment, order row) while the
caller's broader work — earlier audit events, the merged policy row — stays
intact. If no outer transaction is open, the gate opens and commits its own.

**Explicit row locks** inside `_run_gated`, in order:

```sql
-- 1. the policy row: authoritative live transactions_used + Ed25519 material
SELECT * FROM delegated_policies WHERE id = :policy_id FOR UPDATE;
-- ...later...
-- 2. the variant row: serialize concurrent buyers on this exact unit
SELECT * FROM variants WHERE id = :variant_id FOR UPDATE;

UPDATE variants SET stock_qty = stock_qty - 1 ...;      -- via ORM
UPDATE delegated_policies SET transactions_used = transactions_used + 1 ...;
INSERT INTO orders (id, status='reserved', ...);
```

Locking the policy row makes the per-mandate transaction cap race-safe: two
concurrent purchases on one policy serialize on the row lock, so
`transactions_used >= max_transactions` can never double-spend. Locking the
variant row makes overselling impossible: the stock check-and-decrement is
atomic under the lock.

**Authorization first.** `policy_engine.authorize()` evaluates rules in a
fixed order, first failure wins so reasons stay singular:
1. `mandate_signature_invalid` — Ed25519 verify over canonical bytes (tampered
   evidence refused before anything else)
2. `expired`
3. `category_not_allowed`
4. `merchant_not_verified`
5. `amount_exceeds_limit`
6. `transaction_limit_reached`

Each refusal writes a `policy_check` audit event (status `blocked`) carrying
the failed rule name and the full policy snapshot; signature failures also get
a dedicated `mandate_invalid` timeline line. **No Razorpay call happens on any
refusal** — this is the designated graceful-failure demo path.

**Pre-authorization inventory check**: `commerce_tools.check_inventory()` (a
plain read) catches the common case early and produces a friendly
`out_of_stock` result with restock ETA; the authoritative protection is the
subsequent `FOR UPDATE` lock.

**Razorpay handoff** (`razorpay_client.create_order`):
- Amount converted rupees→paise via `Decimal`; sub-paise precision raises
  `RazorpayError` — money is never silently rounded.
- The blocking SDK call runs on a worker thread (`asyncio.to_thread`) so the
  FastAPI event loop never stalls.
- Order payload: `{"amount": paise, "currency": "INR", "receipt": order_id,
  "payment_capture": 1}` — our local `orders.id` doubles as the Razorpay receipt.
- **Every** failure mode (missing config, missing package, SDK error, network
  error) crosses the seam as exactly one type, `RazorpayError`, cause chain
  preserved.

**The no-limbo rollback path.** On `RazorpayError`, the savepoint unwinds —
stock restores, `transactions_used` restores, the reserved order row vanishes
— and `_record_setup_failure` writes a durable `payment_setup_failed` audit
event (opening its own short transaction if the caller's was already torn
down) and returns `status="failed"` with message *"inventory reservation
released, no money moved."* There is no half-reserved state anywhere in the
state machine.

**Payment confirmation.** Order lifecycle: `reserved → awaiting_payment →
confirmed | failed`. Confirmation requires a signature-verified event via
`verify_and_confirm_checkout(order_id, payment_id, signature)`:

1. **HMAC-SHA256 verify** — checkout-callback scheme:
   `expected = HMAC_SHA256(key_secret, f"{order_id}|{payment_id}").hexdigest()`,
   compared with `hmac.compare_digest` (constant time). Failure ⇒
   `fail_payment(reason="checkout callback signature verification failed")`.
2. **Authoritative status check** — `razorpay_client.get_payment_status()`
   fetches the payment from Razorpay (again via worker thread); anything other
   than `"captured"` fails the order and releases the reservation. We do not
   hold units hostage to a payment we cannot trust.
3. `confirm_payment()` — loads the order `FOR UPDATE`, idempotent replays
   return `already_confirmed`, sets `status="confirmed"` +
   `razorpay_payment_id`, logs `payment_verified` then `order_confirmed`.

`fail_payment()` is equally defensive: loads order `FOR UPDATE`;
**refuses to touch confirmed orders** (money captured ⇒ never release stock);
idempotent for repeated failure notifications; releases stock (`stock_qty +=
1`) and refunds the mandate counter (`transactions_used = max(0, used - 1)`)
under locks, marks `status="failed"` with truncated `failure_reason`, logs
`payment_failed`.

In demo auto-confirm mode the `_payment_leg()` helper synthesizes exactly what
the real widget would send — it computes the correct HMAC locally with
`key_secret` — so the production verification path is exercised end-to-end.

---

## 3. Concurrency, Data Integrity & Resilience Engineering

### 3.1 Event-loop isolation (`WeakKeyDictionary` runtime cache)

`services/audit_trail.py` owns the shared SQLAlchemy engine and Redis client
for the whole app — but caches them **per asyncio event loop**:

```python
_engines: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_redis_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

def _engine_for_current_loop():
    loop = asyncio.get_running_loop()
    engine = _engines.get(loop)
    if engine is None:
        engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
        _engines[loop] = engine
    return engine
```

**Why.** asyncpg connections and redis.asyncio clients bind their futures,
transports, and locks to the loop that created them. A connection pool created
on loop A cannot serve coroutines running on loop B. Production is easy — one
uvicorn loop, one pool. Tests are not: **pytest-asyncio spins up a fresh event
loop per test**, so a naive module-global singleton produces the classic
failure: test 1 creates the pool on loop 1; test 2 borrows it from loop 2 and
dies with `RuntimeError: Task got Future attached to a different loop`
(typically surfacing deep inside `pool.connect()` or the redis reader task).
Per-loop caching makes every loop get its own engine/client automatically.

**Why weak keys**: the `WeakKeyDictionary` is keyed by the loop object itself;
when pytest discards a loop, the cache entry becomes garbage-collectable with
no manual eviction bookkeeping in production code paths.
`release_loop_resources()` provides explicit teardown (aclose the Redis
client, dispose the engine) for test fixtures that need deterministic cleanup.

### 3.2 Dual-storage audit architecture

Every decision writes through `audit_trail.log_event(session_id, step,
detail, *, status, message, db=None)` which performs two independent actions:

**1. Persist (authoritative).** If the caller passes `db=session` (every
in-transaction decision point in the gate does), the `AuditEventModel` is
added to the caller's session and flushed — so the audit row **commits
atomically with the very state change it describes**. A stock decrement and
its `inventory_reserved` log line can never diverge: both commit together or
both roll back. Standalone decision points (intent extraction, Razorpay order
creation) omit `db=` and get a short-lived own session committed immediately.

**2. Publish (best-effort).** After persistence, the serialized frame is
published to Redis channel `audit:{session_id}`:

```python
except Exception as exc:  # live feed is best-effort by design; DB row is truth
    logger.error("audit publish failed for %s: %s", event_data.get("step"), exc)
```

Redis failures are swallowed — a pub/sub hiccup must never break a payment
gate. Postgres remains the sole source of truth; the WebSocket handler
reconstructs anything missed from DB replay (§3.3).

Asymmetry is deliberate: a failed audit *write* still propagates (raises),
because an unlogged money movement is the one failure this project cannot
tolerate; a failed audit *publish* degrades gracefully.

**Sequence numbers.** Ordering is not trusted to insertion timestamps (clock
skew; concurrent transactions commit out of call order). Instead
`audit_session_counters` allocates a per-session monotonic number via an
atomic upsert:

```sql
INSERT INTO audit_session_counters (session_id, last_sequence)
VALUES (:sid, 1)
ON CONFLICT (session_id)
DO UPDATE SET last_sequence = audit_session_counters.last_sequence + 1
RETURNING last_sequence;
```

The allocator commits **autonomously** (own session) even when the event lands
in a caller's transaction, giving three properties (per the docstring): mixed
contexts interleave by log-call order; a rolled-back caller transaction leaves
a gap instead of allowing sequence reuse; no counter row lock is held for the
lifetime of an outer transaction. Monotonic, deliberately **not gapless**.

### 3.3 WebSocket streaming & replay (`api/routes/audit_stream.py`)

`WS /ws/audit/{session_id}` reconciles history and liveness:

1. **Subscribe BEFORE replaying** — events logged while the Postgres history
   query runs land in the pub/sub queue. This closes the connect race: nothing
   can be published between "read history" and "start listening" that would be
   lost.
2. Swallow the subscribe confirmation frame so clients see only
   events/heartbeats.
3. **Replay** `recent_events()` from Postgres ordered by
   `(sequence_number, id)` — decision order, not insertion order — tracking
   `last_sent`.
4. **Live loop**: each pub/sub frame with `sequence_number <= last_sent` is
   dropped (already replayed); newer frames pass through and advance
   `last_sent`.
5. **Heartbeats**: idle pub/sub timeout of 15 s emits `{"type":
   "heartbeat"}` — keeps proxies/load balancers from killing the judge-facing
   screen mid-demo and proves liveness when nothing is happening.

Wire format (shared by publish and WS frames, `audit_trail.serialize`):

```json
{
  "id": 42, "sequence_number": 7, "session_id": "sess_abc123",
  "ts": "2026-08-26T10:15:30.123456+00:00",
  "step": "inventory_reserved", "status": "ok",
  "message": "Reserved 1x 'var_lap_pro_1' for INR 58,990.00 (1/2 used); handing off to Razorpay.",
  "detail": {"action": {...}, "order_id": "ord_...", "remaining_qty": 4}
}
```

---

## 4. Database Schema & Data Models

Migrations: `backend/alembic/versions/` (7 revisions, latest adds Ed25519
mandate columns). Schemas (Pydantic) live in `app/schemas/`; ORM models in
`app/models/` — never conflated (repo convention).

### 4.1 Commerce core (`models/commerce.py`)

**`merchants`**
| Column | Type | Notes |
|---|---|---|
| `id` | String(64) PK | |
| `name` | String(255) | |
| `verified` | Boolean | feeds `allowed_merchant_verified_only` gate |
| `reliability_score` | Float | optimizer reliability feature |
| `return_policy_summary` | Text | display only |
| `avg_fulfillment_days` | Integer nullable | |

**`products`**
| Column | Type | Notes |
|---|---|---|
| `id` | String(64) PK | |
| `merchant_id` | FK→merchants.id, **indexed** | |
| `category` | String(64), **indexed** | stored spelling varies; matched via `category_match_set` |
| `base_price` | Numeric(12,2) | exact decimal money column |
| `images` | JSON list | |
| `extensions` | JSON dict | domain payloads: `electronics.battery_hours`, `gaming_benchmark_score`, … |
| `accessory_for_categories` | JSON list | e.g. `["laptops"]` — drives upsell discovery |
| `provenance` | JSON dict | feed-ingestion metadata from `catalog_normalization.py` |

**`variants`**
| Column | Type | Notes |
|---|---|---|
| `id` | String(64) PK | |
| `product_id` | FK→products.id, **indexed** | |
| `attributes` | JSON dict | color/storage/etc. |
| `price_delta` | Numeric(12,2) | variant price = `base_price + price_delta` (`get_price`) |
| `stock_qty` | Integer | decremented under `FOR UPDATE`; the oversell guard |
| `restock_eta` | String(32) nullable | surfaced in out-of-stock messaging |

**`policies`** — per-product returns data: `product_id` FK **as PK** (1:1),
`return_window_days` Integer, `refund_type` String(16) ∈ {full, partial,
none}, `cancellation_allowed` Boolean. Feeds `_policy_score` in the optimizer.

**`fulfillment_options`** — surrogate Integer PK, `product_id` FK indexed,
`method`, `eta_days` Float, `cost` Numeric(12,2). Consumed by
`calculate_total` (subtotal + fulfillment cost).

### 4.2 Transaction layer (`models/transaction.py`)

**`delegated_policies`** — the signed spending mandate.
- `id` String(64) PK; `max_transaction_amount` Numeric(12,2);
  `allowed_categories` JSON list; `allowed_merchant_verified_only` Boolean;
  `max_transactions` Integer; **`transactions_used` Integer** — incremented
  under the row lock inside the reservation transaction (race-safe cap);
  `expires_at` timestamptz.
- Mandate integrity: `public_key` LargeBinary(32) (raw Ed25519 encoding),
  `signature` LargeBinary(64). Only public material persists; the signing key
  exists solely at creation time.

**`orders`** — one gated purchase attempt; lifecycle
`reserved → awaiting_payment → confirmed | failed`.
- `id` String(64) PK — doubles as the Razorpay receipt.
- `policy_id`, `variant_id` (idx), `product_id` (idx), `amount` Numeric(12,2),
  `currency` default INR.
- `status` String(24) **indexed**; `razorpay_order_id` **indexed** (webhook
  lookups hit this); `razorpay_payment_id`; `session_id` (idx);
  `failure_reason` Text; `created_at`/`updated_at` server-managed.
- Invariant: stock becomes a committed sale **only** on `confirmed`, which
  requires a signature-verified Razorpay event; a failed order has released
  its reservation.

**`audit_events`** — append-only decision timeline.
- Surrogate Integer PK; `created_at` server default now();
  `session_id` String(64) nullable **indexed**; `sequence_number` Integer NOT
  NULL; composite **index `ix_audit_events_session_seq (session_id,
  sequence_number)`** — this exact index serves the WS replay query
  (`WHERE session_id = :sid ORDER BY sequence_number ASC LIMIT 100`);
  `step` String(64); `message` Text; `detail` **JSONB** (queryable decision
  payloads); `status` String(16) ∈ ok/blocked/failed.

**`audit_session_counters`** — `session_id` PK, `last_sequence` Integer; the
atomic allocator of §3.2.

### 4.3 JSON/JSONB vs relational: the split criterion

**Relational columns** = anything a query filters, joins, sorts, locks, or
does arithmetic on: prices (`Numeric(12,2)` — exact money math, never float),
`stock_qty` (row-locked), `transactions_used`, `status`, foreign keys, index
targets, `reliability_score` (min-max normalized in SQL-free Python but
per-row read).

**JSON columns** = schema-flexible payloads read wholesale, never filtered or
joined on:
- `products.extensions` — domain spec sheets (`electronics` block); the
  optimizer reads fields off it generically (`getattr(ext, field)`), missing
  fields become `None` and score 0.0.
- `products.accessory_for_categories` — list scanned per-row in Python during
  upsell (catalog is small; no index needed).
- `products.provenance` / `images`, `variants.attributes` — display/ingestion
  metadata.
- `audit_events.detail` (**JSONB**, not JSON) — arbitrary per-step payloads
  (`ProposedAction` dumps, score breakdowns, failed-rule diagnostics). JSONB
  chosen so judges/devs *can* query decisions later (`detail->>'failed_rule'`),
  though the hot path never does.
- `delegated_policies.allowed_categories` — small allowlist deserialized into
  the Pydantic policy each gate evaluation.

Rule of thumb applied consistently: **decision inputs and invariants are typed
columns; decision evidence and vendor-shaped blobs are JSONB.**

---

## 5. Failure Modes, Edge Cases & Defense Playbook

### 5.1 The three core handled failure modes

**FM-1: Policy limit exceeded.** Any of the six `authorize()` rules fail ⇒
`TransactionResult(status="blocked", failed_rule=<name>)` with a singular,
judge-readable reason ("Amount INR 75,000.00 exceeds the delegated
per-transaction cap…"), a `policy_check` audit event with status `blocked`,
and **zero network calls to Razorpay**. Demo script uses this deliberately
(e.g., `scripts/tamper_demo.py` mutates a signed policy to trigger
`mandate_signature_invalid`). Never a raw exception surfaced.

**FM-2: Out-of-stock / Razorpay setup failure rollback.** Two layers:
pre-gate `check_inventory` gives the friendly `out_of_stock` result with
restock ETA; the authoritative path is the `FOR UPDATE` variant lock +
decrement. If `create_order` raises anything, the savepoint rolls the
reservation back completely (stock restored, counter restored, order row gone)
and `_record_setup_failure` writes a durable `payment_setup_failed` audit row
and returns `status="failed"`. Post-payment failure (decline at the widget)
goes through `fail_payment`: release stock + refund counter under fresh row
locks, refuse-if-confirmed, idempotent.

**FM-3: Signature mismatch.** Two independent cryptographic checks:
- Checkout callback: `hmac.compare_digest(HMAC_SHA256(key_secret,
  "{order_id}|{payment_id}"), provided)` — constant-time; mismatch ⇒ order
  FAILED, reservation released, `invalid_signature` returned.
- Webhook path: `verify_webhook_signature(raw_body, sig)` against the
  per-webhook secret; missing secret configured ⇒ **fails closed** (reject).
Additionally the Ed25519 mandate check guards the *authority* side: a tampered
policy row is refused before any rule evaluation.

Bonus edge cases covered elsewhere: sub-paise amounts rejected (never round
money); uniform feature spans score 0.0 (no divide-by-zero, no fake
differentiation); missing spec values floor at 0.0 without stretching the
normalization range; empty category searches all; zero survivors returns a
clean null-recommendation; equal top scores resolved by documented id tiebreak
with `tiebreaker_applied` surfaced; duplicate webhooks/replays are no-ops.

### 5.2 Defense playbook

**Q: "Why not let an LLM agent use tool calling in a loop to buy the product?"**

A: Three reasons, in increasing weight.
1. *Reliability*: an agentic loop multiplies LLM invocations, and each is a
   nondeterminism multiplier — wrong tool args, hallucinated product ids,
   retry loops. Our pipeline is six phases with exactly one LLM call; the
   outcome is auditable arithmetic.
2. *Authority*: tool calling grants the model execution authority. In our
   design the model's entire world-output is a typed `Intent` proposal;
   converting proposals into payments requires passing `policy_engine.authorize()`
   — pure Python the model cannot influence beyond its parsed inputs. With an
   autonomous tool loop you'd have to build that gate anyway; we simply made
   it the *only* path and removed the unguarded one.
3. *Auditability*: bounded phases map 1:1 to audit events a regulator can
   replay. An open-ended agent loop produces traces that differ run-to-run;
   ours produce the same timeline for the same inputs (see the `calculation`
   strings — a judge can redo the math by hand).
Tool calling isn't forbidden forever — it's deferred until each tool is itself
behind the same mandate gate. The gate is the contribution, not the absence
of agency.

**Q: "How do you prevent double-spend or race condition overselling?"**

A: Row-level database locks, not optimistic hopes:
- `SELECT … FOR UPDATE` on the `delegated_policies` row means concurrent
  buyers on one mandate serialize; the `transactions_used >= max_transactions`
  check and the increment happen inside the same locked critical section, so
  N concurrent requests cannot exceed the cap (two requests both read used=1
  of 2? Impossible — the second waits on the lock and re-reads after the
  first commits).
- `SELECT … FOR UPDATE` on the `variants` row makes check-and-decrement atomic
  per physical unit: stock 1 + two buyers ⇒ exactly one gets past
  `stock_qty -= 1` with positive stock.
- Payment confirmation/failure likewise locks the `orders` row, making
  webhook + callback races idempotent (`already_confirmed` /
  `already_failed` / `refused_confirmed` states).
- Audit ordering uses an atomic `INSERT … ON CONFLICT DO UPDATE RETURNING`
  counter, immune to the same races.
Demo-able: fire parallel `/run` requests against a max_transactions=1 mandate;
exactly one succeeds, the other blocks with `transaction_limit_reached`.

**Q: "Why is your weighted rubric superior to an end-to-end learned ranking
model?"**

A: For *this* use case — agent-mediated purchases of a few dozen candidates —
learned ranking is the wrong tradeoff:
1. *Explainability is contractual*: the buyer agent must justify a spend to
   its principal (and we must justify it to a judge). Our `score_breakdown`
   and calculation strings give per-term receipts (`battery (1.000 × 0.400) +
   price (0.812 × 0.600) = 0.887`). A neural ranker outputs a score with no
   decomposition; "the model felt strongly" is not an acceptable answer to
   "why did my agent spend ₹60k?"
2. *Determinism*: same inputs ⇒ same winner, bit-for-bit (6-decimal rounding,
   documented tiebreak). Learned models drift with versions and serving
   infrastructure; a purchase pipeline needs replayability.
3. *Data*: a learned ranker wants click/purchase feedback at volumes a demo
   catalog cannot generate. Min-max + elicited preference weights uses the
   signal we actually have — the user's own stated priorities.
4. *Correctness surface*: rubric failure modes are enumerable (uniform span ⇒
   0, missing data ⇒ floor, inverted metric ⇒ negate) and tested
   (`tests/test_optimizer.py`); learned-model failure modes are silent.
5. The LLM's judgment is *not discarded* — it's spent where it pays:
   interpreting "battery matters more than gaming" into weights. Ranking
   arithmetic over normalized specs is not intelligence-sensitive; delegating
   it to a model would add risk without adding capability.

---

## Appendix A — Module responsibility map

| Module | Role | May import razorpay? |
|---|---|---|
| `api/demo.py` | Orchestration only: mandate merge → intent → search → score → upsell → gate → payment leg | No (routes call services) |
| `services/intent_extraction.py` | The single LLM call; JSON parsing; weight normalization | **Never** |
| `services/taxonomy.py` | Canonical category identity (aliases + inflection) | Never |
| `services/commerce_tools.py` | Controlled catalog capability set (search/inventory/price/policy reads) | Never |
| `services/catalog_normalization.py` | Merchant feed ingestion + provenance | Never |
| `services/optimizer.py` | Hard-filter + weighted-rubric scoring, pure arithmetic | **Never** (hard rule) |
| `services/upsell.py` | Accessory-tag complement lookup, offered-not-auto-added | **Never** (hard rule) |
| `services/policy_engine.py` | Pure `authorize()`; the only money-decision finalizer | Never (by definition) |
| `services/mandate_signing.py` | Ed25519 canonical sign/verify; private key never persisted | Never |
| `services/transaction_controller.py` | Savepoint-gated reserve→order→confirm/fail state machine | Yes (only controller) |
| `services/razorpay_client.py` | SDK seam; `asyncio.to_thread`; single `RazorpayError` type; HMAC verify | Is Razorpay |
| `services/audit_trail.py` | Dual-storage decision log + per-loop runtime caching | Never |
| `api/routes/audit_stream.py` | WS: subscribe-before-replay, seq dedup, heartbeats | Never |

## Appendix B — Settings (`core/config.py`)

`database_url` (postgresql+asyncpg), `redis_url`, `debug`,
`razorpay_key_id`/`razorpay_key_secret`/`razorpay_webhook_secret`,
`anthropic_api_key`/`anthropic_base_url` (gateway-compatible)/`anthropic_model`
(default `claude-sonnet-4-6`). Loaded via pydantic-settings from env/`.env`,
`lru_cache`d behind `get_settings()`. Missing Razorpay keys raise
`RazorpayError` lazily at first use — the demo degrades to a clean setup-failure
result, never a crash.
