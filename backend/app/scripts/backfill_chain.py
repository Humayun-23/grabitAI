"""Backfill hash chains for pre-migration audit sessions.

Run: docker compose exec app python -m app.scripts.backfill_chain

Only sessions whose rows are ALL unchained (event_hash IS NULL) are filled,
in (sequence_number, id) order from their genesis anchor. Sessions that
straddle the migration keep their post-migration rows untouched and continue
to verify as `unchained_legacy` — rewriting already-published hashes would
falsify the live feed. In practice: reseed dev, use fresh sessions on stage.
"""

import asyncio
import logging

from sqlalchemy import distinct, select

from app.core.db import session_factory
from app.models.transaction import AuditEventModel
from app.services.audit_trail import chain_hash, genesis_prev

logger = logging.getLogger("grabitai.backfill_chain")


async def main() -> dict:
    chained_sessions = 0
    chained_events = 0
    skipped_sessions: list[str] = []
    async with session_factory() as session:
        session_ids = (
            await session.scalars(
                select(distinct(AuditEventModel.session_id)).order_by(AuditEventModel.session_id)
            )
        ).all()
        for sid in session_ids:
            if sid is None:
                continue
            rows = (
                await session.scalars(
                    select(AuditEventModel)
                    .where(AuditEventModel.session_id == sid)
                    .order_by(AuditEventModel.sequence_number.asc(), AuditEventModel.id.asc())
                )
            ).all()
            if any(r.event_hash for r in rows):
                skipped_sessions.append(sid)
                continue
            prev = genesis_prev(sid)
            for row in rows:
                row.prev_hash = prev
                row.event_hash = chain_hash(
                    sid, row.sequence_number, row.step, row.status or "ok",
                    row.message or "", row.detail or {}, prev,
                )
                prev = row.event_hash
                chained_events += 1
            chained_sessions += 1
        await session.commit()
    summary = {
        "chained_sessions": chained_sessions,
        "chained_events": chained_events,
        "skipped_sessions": skipped_sessions,
    }
    logger.info("backfill_chain: %s", summary)
    print(summary)
    return summary


if __name__ == "__main__":
    asyncio.run(main())
