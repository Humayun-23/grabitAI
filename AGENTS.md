# grabitAI — Agent Instructions

Full product context and design rationale: see `PROJECT_CONTEXT.md`. Read it
when you need the "why" behind a decision — don't re-read it every turn.

## What this is

AI-native commerce layer built for Razorpay's "AI Growth & Agentic Commerce"
buildathon track. An AI buyer parses intent, scores merchant products against
it, and executes a bounded, gated transaction through Razorpay test mode.

## Scope — read before building anything new

We are building ONE domain (electronics) fully. Everything else in
PROJECT_CONTEXT.md beyond that is a talking point for the pitch, not a build
target. Do not create a second merchant domain, a general-purpose intent
parser, or UI for the merchant-vs-ai-inferred distinction unless explicitly
asked. See PROJECT_CONTEXT.md Section 18 for the full scope cut.

## Stack

Python 3.11+, FastAPI, SQLAlchemy 2.0 (async, asyncpg), Pydantic v2,
PostgreSQL, Redis, Docker Compose, Alembic for migrations, pytest, ruff.
Razorpay Python SDK in test mode.

## Commands

Python commands run from `backend/`; `docker-compose.yml` lives at the repo root.

- `docker-compose up` — app + postgres + redis
- `pytest` — run all tests; write/run tests for every service you add
- `ruff check .` — lint before considering anything done
- `alembic revision --autogenerate -m "..."` then `alembic upgrade head` — migrations
- `python -m app.scripts.seed` — reseed demo catalog

## Hard architectural rule — do not violate

`app/services/ai_buyer.py`, `app/services/intent_extraction.py`, and
`app/services/optimizer.py` must NEVER import `app/services/razorpay_client.py`
or call it directly or indirectly. The only path to Razorpay is:

```
AI buyer/optimizer -> ProposedAction -> policy_engine.authorize()
                                      -> transaction_controller.execute()
                                      -> razorpay_client
```

This is a load-bearing part of the project's pitch ("the LLM can't move
money because it's not even in its import graph"). If a task seems to need
the AI buyer to touch payment logic directly, stop and flag it instead of
finding a workaround.

## Conventions

- Business logic lives in `app/services/`, kept out of route handlers in
  `app/api/`. Routes call services; services don't import FastAPI.
- Every money-moving or decision-making step logs to
  `app/services/audit_trail.py` (`log_event`) at the point the decision is
  made — not retrofitted afterward. If you add a new decision point, add its
  audit log call in the same commit.
- Optimizer scoring must stay pure arithmetic over normalized features —
  no LLM calls inside `optimizer.py`.
- LLM calls are allowed in exactly two places: `intent_extraction.py` (intent
  parsing) and the seller/buyer negotiation in `upsell.py` (accessory pitch +
  advisory worth verdict). The negotiation LLM never decides alone:
  the seller LLM may only choose among in-stock DB candidates (unknown ids
  fall back to cheapest-first; price always comes from the DB row, never the
  LLM), the buyer LLM's `worth_it` is AND-ed with deterministic budget/cap
  guards, any LLM failure falls back to the deterministic path, and the human
  (`accept_upsell`) plus the policy gate still have the final say.
- New Pydantic schemas go in `app/schemas/`, SQLAlchemy models in
  `app/models/` — don't conflate the two into one file.
- Write pytest tests alongside every service function you add. Don't mark a
  prompt/task done until its tests pass.

## Demo-critical paths — don't break these silently

- A policy-blocked transaction must produce a clean audit trail entry and a
  clear failure result — never a raw exception surfaced to the user.
- A failed Razorpay payment must release any reserved inventory and leave
  order state consistent — never a half-reserved limbo state.
- The audit trail WebSocket stream must keep working end to end; it's the
  primary judge-facing screen.
