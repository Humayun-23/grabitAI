"""Audit trail tests: persistence fields, sequence ordering, Redis publish,
WebSocket stream."""

import asyncio
import json

from sqlalchemy import select

from app.models.transaction import AuditEventModel
from app.services import audit_trail


async def _all_events(db_session):
    rows = await db_session.scalars(
        select(AuditEventModel).order_by(AuditEventModel.sequence_number, AuditEventModel.id)
    )
    return list(rows)


# --- persistence -----------------------------------------------------------------


async def test_log_event_persists_step_status_detail(db_session) -> None:
    await audit_trail.log_event(
        "s-persist",
        "policy_check",
        {"failed_rule": "amount_exceeds_limit"},
        status="blocked",
        message="over cap",
        db=db_session,
    )
    await db_session.flush()

    events = await _all_events(db_session)
    assert len(events) == 1
    ev = events[0]
    assert ev.session_id == "s-persist"
    assert ev.step == "policy_check"
    assert ev.status == "blocked"
    assert ev.message == "over cap"
    assert ev.detail == {"failed_rule": "amount_exceeds_limit"}
    assert ev.sequence_number == 1
    assert ev.created_at is not None


async def test_log_event_own_session_commits_standalone(db_session) -> None:
    """No `db` given -> event commits through the audit runtime's own session."""
    await audit_trail.log_event("s-solo", "intent_extracted", {"category": "laptops"}, message="parsed")

    await db_session.rollback()  # prove it was not written through OUR session
    events = await _all_events(db_session)
    assert [e.step for e in events] == ["intent_extracted"]
    assert events[0].status == "ok"


# --- sequence ordering ------------------------------------------------------------


async def test_mixed_context_events_replay_in_call_order(db_session) -> None:
    """The regression this exists for: events logged from MIXED transaction
    contexts -- flushed inside the caller's transaction and committed through
    the audit runtime's own session -- must replay in exact log-call order by
    sequence_number, regardless of when each INSERT lands or commits."""
    sid = "s-mixed"

    await audit_trail.log_event(sid, "intent_extracted", {"n": 1}, db=db_session)  # flushed, uncommitted
    await audit_trail.log_event(sid, "policy_check", {"n": 2})  # own session, committed
    await audit_trail.log_event(sid, "inventory_reserved", {"n": 3}, db=db_session)  # flushed
    await audit_trail.log_event(sid, "razorpay_order_created", {"n": 4})  # own session, committed
    await db_session.commit()

    replay = await audit_trail.recent_events(sid)
    assert [(e.step, e.sequence_number) for e in replay] == [
        ("intent_extracted", 1),
        ("policy_check", 2),
        ("inventory_reserved", 3),
        ("razorpay_order_created", 4),
    ]
    seqs = [e.sequence_number for e in replay]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


async def test_concurrent_loggers_get_unique_monotonic_sequences(db_session) -> None:
    """Parallel loggers on separate connections (own-session path) allocate
    distinct, gap-tolerant, monotonically increasing sequence numbers via the
    atomic counter upsert. Concurrent tasks may claim sequences in a different
    order than their task index, so only set equality holds per step."""
    sid = "s-concurrent"

    async def _log(i: int):
        await audit_trail.log_event(sid, f"step_{i}", {"i": i})

    await asyncio.gather(*(_log(i) for i in range(10)))

    events = await _all_events(db_session)
    assert len(events) == 10
    seqs = [e.sequence_number for e in events]
    assert sorted(seqs) == list(range(1, 11))  # unique, contiguous, monotonic
    assert {e.step for e in events} == {f"step_{i}" for i in range(10)}
    assert seqs == sorted(seqs)  # replay is strictly sequence-ordered


async def test_replay_orders_by_sequence_not_insertion_id(db_session) -> None:
    """recent_events orders strictly by (sequence_number, id): rows whose
    physical insertion id order disagrees with their sequence order still
    replay chronologically."""
    for seq, step in ((3, "third"), (1, "first"), (2, "second")):
        db_session.add(
            AuditEventModel(
                session_id="s-order",
                sequence_number=seq,
                step=step,
                message=step,
                detail={},
                status="ok",
            )
        )
    await db_session.commit()

    replay = await audit_trail.recent_events("s-order")
    assert [e.step for e in replay] == ["first", "second", "third"]
    assert [e.sequence_number for e in replay] == [1, 2, 3]


# --- redis publish ---------------------------------------------------------------


async def test_log_event_publishes_to_session_channel(db_session) -> None:
    redis = await audit_trail.get_runtime_redis()
    pubsub = redis.pubsub()
    await pubsub.subscribe(audit_trail.channel_for("s-live"))
    # drain the subscribe ACK: with ignore_subscribe_messages=True the very
    # first get_message would otherwise swallow it and return None
    ack = await pubsub.get_message(ignore_subscribe_messages=False, timeout=5.0)
    assert ack is not None and ack["type"] == "subscribe"
    try:
        event = await audit_trail.log_event(
            "s-live",
            "razorpay_order_created",
            {"razorpay_order_id": "order_X", "amount_paise": 5299000},
            message="created",
            db=db_session,
        )
        await db_session.flush()

        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
        assert message is not None and message["type"] == "message"
        payload = json.loads(message["data"])
        assert payload["session_id"] == "s-live"
        assert payload["step"] == "razorpay_order_created"
        assert payload["sequence_number"] == event.sequence_number
        assert payload["detail"]["razorpay_order_id"] == "order_X"
    finally:
        await pubsub.unsubscribe()
        await pubsub.aclose()


# --- websocket stream ------------------------------------------------------------


async def test_websocket_replays_history_and_streams_live(db_session) -> None:
    """History first (from Postgres), then live frames off the Redis channel.

    The client runs on a worker thread (TestClient spins its own portal loop);
    the live frame is published through a SEPARATE synchronous Redis client --
    same broker, different connection, no event-loop sharing anywhere.
    """
    from fastapi.testclient import TestClient
    from redis import Redis as SyncRedis

    from app.core.config import get_settings
    from app.main import app

    await audit_trail.log_event("s-ws", "intent_extracted", {"n": 1}, message="first")
    await audit_trail.log_event(
        "s-ws", "policy_check", {"failed_rule": "expired"}, status="blocked", message="second"
    )

    def _drive_client():
        with TestClient(app) as client, client.websocket_connect("/ws/audit/s-ws") as ws:
            replayed = [ws.receive_json(), ws.receive_json()]
            assert [e["step"] for e in replayed] == ["intent_extracted", "policy_check"]
            assert replayed[1]["status"] == "blocked"
            assert [e["sequence_number"] for e in replayed] == [1, 2]

            sync_redis = SyncRedis.from_url(get_settings().redis_url, decode_responses=True)
            try:
                live = {
                    "id": None,
                    "sequence_number": 3,
                    "session_id": "s-ws",
                    "ts": "2026-08-25T12:00:00+00:00",
                    "step": "order_confirmed",
                    "status": "ok",
                    "message": "third",
                    "detail": {"order_id": "ord_1"},
                }
                sync_redis.publish(audit_trail.channel_for("s-ws"), json.dumps(live))
                third = ws.receive_json()
                assert third["step"] == "order_confirmed"
                assert third["sequence_number"] == 3
            finally:
                sync_redis.close()

    await asyncio.to_thread(_drive_client)
