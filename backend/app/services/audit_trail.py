"""Audit trail: append-only decision log, persisted to Postgres AND published
live over Redis pub/sub.

Every money-moving or gate-keeping decision writes here AT THE MOMENT the
decision is made. Each event is:
1. stored in `audit_events` (session_id, timestamp, step, detail JSONB,
   status), either inside the caller's transaction (`db=` given -> the event
   commits atomically with the state change it describes) or in a short-lived
   own session (standalone decision points such as intent extraction);
2. published as JSON on the Redis channel `audit:{session_id}` ->
   /ws/audit/{session_id} streams it to the judge-facing live trace.

Publishing is deliberately best-effort (a Redis hiccup must never break a
payment gate): the database row is the durable source of truth and the
WebSocket handler replays recent history from it on connect. A failed audit
WRITE still propagates -- an unlogged money movement is the one failure this
project cannot tolerate (AGENTS.md demo-critical paths).

Runtime note: engines/redis clients are cached PER EVENT LOOP (weakly). The
app runs on one loop; tests spin one loop per test, so a single module-global
client would explode with 'Future attached to a different loop'.
"""

import asyncio
import hashlib
import json
import logging
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.redis import create_redis_client
from app.models.transaction import AuditEventModel, AuditSessionCounterModel

logger = logging.getLogger("grabitai.audit")

AuditStatus = Literal["ok", "blocked", "failed"]
HISTORY_LIMIT = 100


def channel_for(session_id: str) -> str:
    """Redis pub/sub channel carrying one session's live decision trace."""
    return f"audit:{session_id}"

def serialize(event: AuditEventModel) -> dict:
    """Wire format shared by Redis publishes and WebSocket frames."""
    created = event.created_at or datetime.now(UTC)
    return {
        "id": event.id,
        "sequence_number": event.sequence_number,
        "session_id": event.session_id,
        "ts": created.isoformat(),
        "step": event.step,
        "status": event.status,
        "message": event.message,
        "detail": event.detail or {},
        "prev_hash": event.prev_hash,
        "event_hash": event.event_hash,
    }


# --- per-event-loop runtime (engine + redis client) ------------------------------


_engines: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_redis_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _engine_for_current_loop():
    loop = asyncio.get_running_loop()
    engine = _engines.get(loop)
    if engine is None:
        engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
        _engines[loop] = engine
    return engine


async def get_runtime_redis() -> Redis:
    loop = asyncio.get_running_loop()
    client: Redis | None = _redis_clients.get(loop)
    if client is None:
        client = create_redis_client()
        _redis_clients[loop] = client
    return client


async def release_loop_resources() -> None:
    """Dispose this loop's cached engine/redis client (test teardown)."""
    loop = asyncio.get_running_loop()
    client: Redis | None = _redis_clients.pop(loop, None)
    if client is not None:
        await client.aclose()
    engine = _engines.pop(loop, None)
    if engine is not None:
        await engine.dispose()


@asynccontextmanager
async def own_session() -> AsyncIterator[AsyncSession]:
    """Fresh session on this loop's engine; closed when the block exits."""
    factory = async_sessionmaker(_engine_for_current_loop(), expire_on_commit=False)
    async with factory() as session:
        yield session


# --- sequence allocation ---------------------------------------------------------


async def _next_sequence(session_id: str) -> int:
    """Atomically advance and return the session's monotonic counter.

    Runs in an AUTONOMOUS transaction even when the event itself will be
    written inside a caller's transaction: the allocator commits instantly,
    so (a) mixed-context events -- caller-tx and own-session -- interleave
    by log-call order, (b) a rolled-back caller transaction leaves a gap
    instead of allowing sequence reuse, and (c) no counter row lock is held
    for the lifetime of an outer transaction. Monotonic, not gapless.
    """
    async with own_session() as s:
        stmt = (
            pg_insert(AuditSessionCounterModel)
            .values(session_id=session_id, last_sequence=1)
            .on_conflict_do_update(
                index_elements=[AuditSessionCounterModel.session_id],
                set_={"last_sequence": AuditSessionCounterModel.last_sequence + 1},
            )
            .returning(AuditSessionCounterModel.last_sequence)
        )
        seq = (await s.execute(stmt)).scalar_one()
        await s.commit()
        return seq


# --- tamper-evident hash chain -----------------------------------------------------
#
# event_hash = SHA256(canonical event bytes + prev_hash), genesis prev is
# "GENESIS:{session_id}". Fork-free for single-context sessions (one writer,
# one transaction context — true of the demo and MCP purchase flows);
# mixed-context sessions can fork when an own-session write cannot yet see an
# uncommitted caller-tx predecessor, and verify reports the fork.

def genesis_prev(session_id: str) -> str:
    """Chain anchor for a session with no predecessor yet."""
    return f"GENESIS:{session_id}"


def chain_hash(
    session_id: str,
    sequence_number: int,
    step: str,
    status: str,
    message: str,
    detail: dict,
    prev_hash: str,
) -> str:
    """Pure hash over the canonical event bytes chained to the predecessor."""
    canonical = json.dumps(
        {
            "session_id": session_id,
            "sequence_number": sequence_number,
            "step": step,
            "status": status,
            "message": message,
            "detail": detail,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256((canonical + prev_hash).encode()).hexdigest()


async def _predecessor_hash(session: AsyncSession, session_id: str, seq: int) -> str | None:
    """Hash of the latest same-session event below `seq`, if it is chained."""
    return await session.scalar(
        select(AuditEventModel.event_hash)
        .where(AuditEventModel.session_id == session_id, AuditEventModel.sequence_number < seq)
        .order_by(AuditEventModel.sequence_number.desc(), AuditEventModel.id.desc())
        .limit(1)
    )

# --- write path ------------------------------------------------------------------


async def _publish(event_data: dict) -> None:
    try:
        redis = await get_runtime_redis()
        await redis.publish(
            channel_for(event_data["session_id"] or ""), json.dumps(event_data, default=str)
        )
    except Exception as exc:  # live feed is best-effort by design; DB row is truth
        logger.error("audit publish failed for %s: %s", event_data.get("step"), exc)


async def log_event(
    session_id: str,
    step: str,
    detail: dict | None = None,
    *,
    status: AuditStatus = "ok",
    message: str = "",
    db: AsyncSession | None = None,
) -> AuditEventModel:
    """Record one decision: persist (caller's tx when `db` given, else own
    session), then publish to the session's live channel.

    The per-session `sequence_number` is allocated atomically at log-call
    time, giving replay and live streams a deterministic order across mixed
    transaction contexts. The event is hash-chained to its predecessor so
    the timeline is tamper-evident (see `verify_chain`)."""
    seq = await _next_sequence(session_id)
    body = detail or {}

    async def _build(session: AsyncSession) -> AuditEventModel:
        prev = await _predecessor_hash(session, session_id, seq) or genesis_prev(session_id)
        return AuditEventModel(
            session_id=session_id,
            sequence_number=seq,
            step=step,
            message=message,
            detail=body,
            status=status,
            prev_hash=prev,
            event_hash=chain_hash(session_id, seq, step, status, message, body, prev),
        )

    if db is not None:
        event = await _build(db)
        db.add(event)
        await db.flush()
    else:
        async with own_session() as s:
            event = await _build(s)
            s.add(event)
            await s.commit()
            await s.refresh(event)  # pull server-managed id/created_at

    event_data = serialize(event)
    await _publish(event_data)
    logger.info("audit[%s/%s] %s %s", session_id, status, step, message)
    return event

async def recent_events(session_id: str, *, limit: int = HISTORY_LIMIT) -> list[AuditEventModel]:
    """Events for a session ordered by (sequence_number, id) — oldest first
    by decision order, not insertion order (for WS replay)."""
    async with own_session() as s:
        rows = (
            await s.scalars(
                select(AuditEventModel)
                .where(AuditEventModel.session_id == session_id)
                .order_by(AuditEventModel.sequence_number.asc(), AuditEventModel.id.asc())
                .limit(limit)
            )
        ).all()
    return list(rows)

async def verify_chain(session_id: str) -> dict:
    """Recompute one session's hash chain; read-only, never logs an event.

    Returns {"session_id", "ok", "checked", "broken_at", "reason"} where
    `broken_at` is the first failing sequence_number (None when ok) and
    `reason` is one of "ok" | "no_events" | "unchained_legacy" |
    "prev_mismatch" | "hash_mismatch"."""
    events = await recent_events(session_id, limit=10_000)
    if not events:
        return {"session_id": session_id, "ok": False, "checked": 0, "broken_at": None, "reason": "no_events"}
    prev = genesis_prev(session_id)
    for checked, event in enumerate(events):
        if not event.prev_hash or not event.event_hash:
            return {
                "session_id": session_id,
                "ok": False,
                "checked": checked,
                "broken_at": event.sequence_number,
                "reason": "unchained_legacy",
            }
        if event.prev_hash != prev:
            return {
                "session_id": session_id,
                "ok": False,
                "checked": checked,
                "broken_at": event.sequence_number,
                "reason": "prev_mismatch",
            }
        expected = chain_hash(
            session_id,
            event.sequence_number,
            event.step,
            event.status,
            event.message,
            event.detail or {},
            prev,
        )
        if event.event_hash != expected:
            return {
                "session_id": session_id,
                "ok": False,
                "checked": checked,
                "broken_at": event.sequence_number,
                "reason": "hash_mismatch",
            }
        prev = event.event_hash
    return {"session_id": session_id, "ok": True, "checked": len(events), "broken_at": None, "reason": "ok"}
