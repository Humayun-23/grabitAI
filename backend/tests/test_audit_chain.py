"""Audit hash-chain tests: chaining, tamper detection, legacy reporting, endpoint."""

from sqlalchemy import func, select, update

from app.models.transaction import AuditEventModel
from app.services import audit_trail


async def _session_rows(db_session, sid: str) -> list:
    rows = await db_session.scalars(
        select(AuditEventModel)
        .where(AuditEventModel.session_id == sid)
        .order_by(AuditEventModel.sequence_number.asc(), AuditEventModel.id.asc())
    )
    return list(rows)


async def test_fresh_session_verifies(db_session) -> None:
    sid = "chain-fresh"
    for step in ("intent_extracted", "policy_check", "order_confirmed"):
        await audit_trail.log_event(sid, step, {"n": step}, message=step)
    result = await audit_trail.verify_chain(sid)
    assert result == {"session_id": sid, "ok": True, "checked": 3, "broken_at": None, "reason": "ok"}
    rows = await _session_rows(db_session, sid)
    assert [r.sequence_number for r in rows] == [1, 2, 3]
    assert rows[0].prev_hash == f"GENESIS:{sid}"
    assert all(r.prev_hash and r.event_hash for r in rows)
    assert [r.prev_hash for r in rows[1:]] == [r.event_hash for r in rows[:-1]]


async def test_caller_tx_session_verifies(db_session) -> None:
    sid = "chain-callertx"
    await audit_trail.log_event(sid, "intent_extracted", {"n": 1}, db=db_session)
    await audit_trail.log_event(sid, "policy_check", {"n": 2}, db=db_session)
    await db_session.commit()
    result = await audit_trail.verify_chain(sid)
    assert result["ok"] is True and result["checked"] == 2


async def test_tampered_message_fails_at_sequence(db_session) -> None:
    sid = "chain-tamper"
    for step in ("intent_extracted", "policy_check", "order_confirmed"):
        await audit_trail.log_event(sid, step, {"n": step})
    rows = await _session_rows(db_session, sid)
    victim = rows[1]
    await db_session.execute(
        update(AuditEventModel).where(AuditEventModel.id == victim.id).values(message="forged")
    )
    await db_session.commit()
    result = await audit_trail.verify_chain(sid)
    assert result["ok"] is False
    assert result["broken_at"] == victim.sequence_number
    assert result["reason"] == "hash_mismatch"
    assert result["checked"] == 1


async def test_legacy_null_row_reports_unchained(db_session) -> None:
    sid = "chain-legacy"
    db_session.add(AuditEventModel(session_id=sid, sequence_number=1, step="x", message="old"))
    await db_session.commit()
    result = await audit_trail.verify_chain(sid)
    assert result["ok"] is False
    assert result["broken_at"] == 1
    assert result["reason"] == "unchained_legacy"


async def test_sessions_isolated(db_session) -> None:
    await audit_trail.log_event("chain-a", "intent_extracted", {})
    await audit_trail.log_event("chain-b", "intent_extracted", {})
    assert (await audit_trail.verify_chain("chain-a"))["checked"] == 1
    assert (await audit_trail.verify_chain("chain-b"))["checked"] == 1


async def test_verify_is_read_only(db_session) -> None:
    sid = "chain-readonly"
    await audit_trail.log_event(sid, "intent_extracted", {})
    before = await db_session.scalar(select(func.count()).select_from(AuditEventModel))
    await audit_trail.verify_chain(sid)
    after = await db_session.scalar(select(func.count()).select_from(AuditEventModel))
    assert before == after


async def test_verify_endpoint(db_session, api_client) -> None:
    sid = "chain-http"
    await audit_trail.log_event(sid, "intent_extracted", {"category": "laptops"})
    await audit_trail.log_event(sid, "policy_check", {})
    resp = await api_client.get(f"/api/audit/verify/{sid}")
    assert resp.status_code == 200
    assert resp.json() == {"session_id": sid, "ok": True, "checked": 2, "broken_at": None, "reason": "ok"}
    missing = await api_client.get("/api/audit/verify/no-such-session")
    assert missing.json()["reason"] == "no_events"
