"""Chain verification surface: recompute a session's tamper-evident audit chain.

Read-only by construction: verification never logs an event (logging would
mutate the chain it is checking).
"""

from fastapi import APIRouter

from app.services import audit_trail

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("/verify/{session_id}")
async def verify_session_chain(session_id: str) -> dict:
    """Recompute the hash chain for one session.

    ok=True with checked=N means N events re-hashed cleanly from genesis.
    ok=False names broken_at (first failing sequence) and reason: no_events |
    unchained_legacy | prev_mismatch | hash_mismatch.
    """
    return await audit_trail.verify_chain(session_id)
