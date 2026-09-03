"""Live decision trace: /ws/audit/{session_id}.

Subscribes to the session's Redis pub/sub channel and streams every audit
event to connected clients as it is published. On connect, the most recent
events are replayed from Postgres first so a mid-demo refresh still shows the
full trace. Heartbeats keep idle connections honest.
"""

import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services import audit_trail

logger = logging.getLogger("grabitai.audit.ws")

router = APIRouter(tags=["audit"])

HEARTBEAT_SECONDS = 15.0


@router.websocket("/ws/audit/{session_id}")
async def audit_stream(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    pubsub = None
    try:
        # Subscribe BEFORE replaying: events logged while the history query
        # runs land in the pubsub queue and are de-duplicated below by
        # sequence number, closing the connect race.
        redis = await audit_trail.get_runtime_redis()
        pubsub = redis.pubsub()
        await pubsub.subscribe(audit_trail.channel_for(session_id))
        # swallow the subscribe confirmation so clients only see events/heartbeats
        await pubsub.get_message(ignore_subscribe_messages=False, timeout=HEARTBEAT_SECONDS)

        last_sent = 0
        for event in await audit_trail.recent_events(session_id):
            await websocket.send_json(audit_trail.serialize(event))
            last_sent = max(last_sent, event.sequence_number)
        logger.info("audit stream open for %s (replayed through seq %d)", session_id, last_sent)

        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=HEARTBEAT_SECONDS)
            if message is None:
                await websocket.send_json({"type": "heartbeat"})
                continue
            if message.get("type") != "message":
                continue
            frame = json.loads(message["data"])
            seq = frame.get("sequence_number")
            if seq is not None and seq <= last_sent:
                continue  # already replayed from history
            await websocket.send_json(frame)
            if seq is not None:
                last_sent = max(last_sent, seq)
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    except Exception as exc:
        logger.warning("audit stream error for %s: %s", session_id, exc)
    finally:
        if pubsub is not None:
            await pubsub.unsubscribe()
            await pubsub.aclose()

