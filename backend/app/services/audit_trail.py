"""Audit trail: append-only decision log (Prompt 9 streams this to the UI).

Every money-moving or gate-keeping decision writes here AT THE MOMENT the
decision is made -- policy blocks, inventory reservations, payment handoffs.
Services call `log_event` with the session they already hold so each event
commits atomically with the state change it describes.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import AuditEventModel

logger = logging.getLogger("grabitai.audit")


async def log_event(
    session: AsyncSession,
    *,
    event_type: str,
    message: str,
    detail: dict | None = None,
) -> None:
    """Append one audit event using the caller's transaction.

    A failed audit write propagates: an unlogged money movement is the one
    failure this project cannot tolerate (AGENTS.md demo-critical paths).
    """
    event = AuditEventModel(event_type=event_type, message=message, detail=detail or {})
    session.add(event)
    await session.flush()
    logger.info("audit[%s] %s", event_type, message)
