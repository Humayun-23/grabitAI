# Development

## Layout

```
backend/          FastAPI app (this is the product)
  app/services/   business logic (no FastAPI imports)
  app/api/        thin routes; demo.py is orchestration-only
  app/schemas/    Pydantic models
  app/models/     SQLAlchemy models
  app/static/     audit.html (judge-facing live trace)
  alembic/        migrations
  tests/          pytest suite (async, real Postgres + Redis)
frontend/         unused Vite scaffold — ignore
docker-compose.yml  app + postgres + redis
```

## Commands

Run from `backend/` unless noted. Python 3.11+ (venv at `backend/.venv`).

```bash
docker-compose up -d --build app          # from repo root; app + postgres + redis
docker-compose exec app alembic upgrade head
docker-compose exec app python -m app.scripts.seed   # reseed demo catalog
docker-compose exec app python -m app.scripts.tamper_demo   # mandate-tamper demo beat

.venv/bin/python -m pytest tests/ -q      # full suite (needs Postgres + Redis up)
.venv/bin/ruff check .                    # lint (line length 120)
.venv/bin/ruff check . --fix              # auto-fix import order etc.
```

## Environment

`app/core/config.py` reads env vars (a `backend/.env` file works for local
runs; `docker-compose.yml` passes selected vars into the container):

| Var | Purpose | Default |
|---|---|---|
| `DATABASE_URL` | asyncpg DSN | `postgresql+asyncpg://grabitai:grabitai@localhost:5432/grabitai` |
| `REDIS_URL` | pub/sub + live trace | `redis://localhost:6379/0` |
| `ANTHROPIC_API_KEY` | intent extraction LLM | — (required for `/api/demo/run`) |
| `ANTHROPIC_BASE_URL` / `ANTHROPIC_MODEL` | gateway/model override | Anthropic default / `claude-sonnet-4-6` |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | test-mode API; order creation + checkout HMAC | — (unset → clean `payment_setup_failed`) |
| `RAZORPAY_WEBHOOK_SECRET` | webhook HMAC; unset fails closed | — |

## Testing conventions

- Tests run against the real Postgres/Redis from `docker-compose`; the
  `db_session` fixture drops/recreates the schema and reseeds per test.
- `api_client` (conftest) drives the real routes over ASGI with `get_db`
  overridden to the test session — the app's module-level engine is bound to
  one event loop and must not leak across tests.
- Network seams are stubbed, never the controls: fake Razorpay order
  creation/payment status, canned LLM payloads — but every HMAC check, policy
  evaluation, and DB write runs for real.
- Live-gated tests skip without credentials:
  `test_real_create_order_against_razorpay_test_mode` (export
  `RAZORPAY_KEY_ID`/`RAZORPAY_KEY_SECRET`) and the intent-extraction live
  fixtures (export `ANTHROPIC_API_KEY`).
- Every service function ships with tests in the same change; audit-trail
  shape is asserted exactly where the demo depends on it
  (`tests/test_demo.py`).
- `DelegatedPolicy` fixtures must be signed — the gate rejects unsigned
  policies with `mandate_signature_invalid`. Build them with
  `mandate_signing.self_signed(...)` and persist `public_key`/`signature`
  (base64-decoded) on `DelegatedPolicyModel`; see `make_policy` in
  `tests/test_policy_transaction.py` / `tests/test_mandate_signing.py`.

## Migrations

```bash
alembic revision --autogenerate -m "..."   # inspect before running
alembic upgrade head
```

Note: the pytest suite recreates the schema from ORM metadata on every run,
so a dev database that has been test-run already matches head; if
`alembic upgrade` then reports a redundant change, `alembic stamp head`
realigns the version table.

## Conventions (enforced by AGENTS.md)

- Business logic lives in services; routes parse and delegate.
- Every decision point audit-logs in the same change that adds it.
- The optimizer stays pure arithmetic; only `intent_extraction.py` may call
  the LLM; only `razorpay_client.py` may talk to Razorpay (see
  [architecture.md](architecture.md)).
- New Pydantic schemas → `app/schemas/`; new ORM models → `app/models/`.
