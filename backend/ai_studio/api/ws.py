"""WebSocket endpoints: event stream for the UI."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..util import logging as log

logger = log.get(__name__)
router = APIRouter()


@router.websocket("/ws/events")
async def events_ws(ws: WebSocket) -> None:
    await ws.accept()
    bus = ws.app.state.bus
    # Send a short replay so a reconnecting UI isn't blank.
    try:
        recent = await bus.replay(limit=50)
        for ev in recent:
            await ws.send_json(ev.model_dump(mode="json"))
    except Exception:
        logger.exception("replay failed")

    try:
        async for ev in bus.subscribe():
            await ws.send_json(ev.model_dump(mode="json"))
    except WebSocketDisconnect:
        return
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover
        logger.exception("events_ws crashed")
        try:
            await ws.close()
        except Exception:
            pass
