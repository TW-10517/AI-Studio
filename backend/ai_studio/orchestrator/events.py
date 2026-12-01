"""In-process async event bus. Persists via the Database and fans out to
subscribers (WebSocket sessions, the resource monitor's local recorder, etc)."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, AsyncIterator

from ..storage import Database
from ..storage.models import EventIn, EventOut
from ..util import logging as log

logger = log.get(__name__)


class EventBus:
    def __init__(self, db: Database | None = None, buffer: int = 512) -> None:
        self._db = db
        self._subscribers: set[asyncio.Queue[EventOut]] = set()
        self._buffer = buffer
        self._lock = asyncio.Lock()
        # Per-project "an answer has arrived" wake-ups for agents paused
        # inside their clarification loop.
        self._answer_events: dict[str, asyncio.Event] = {}

    def answer_event(self, project_id: str) -> asyncio.Event:
        ev = self._answer_events.get(project_id)
        if ev is None:
            ev = asyncio.Event()
            self._answer_events[project_id] = ev
        return ev

    def signal_answer(self, project_id: str) -> None:
        ev = self._answer_events.get(project_id)
        if ev is not None:
            ev.set()

    async def publish(self, event: dict[str, Any] | EventIn) -> EventOut:
        if isinstance(event, dict):
            event = EventIn(
                project_id=event.get("project_id"),
                agent=event.get("agent", "system"),
                phase=event.get("phase"),
                type=event["type"],
                payload=event.get("payload", {}),
            )
        if self._db is not None:
            out = await self._db.insert_event(event)
        else:
            out = EventOut(
                id=f"evt_{id(event)}", ts=datetime.utcnow(), **event.model_dump()
            )
        async with self._lock:
            dead: list[asyncio.Queue] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(out)
                except asyncio.QueueFull:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)
        return out

    async def subscribe(self) -> AsyncIterator[EventOut]:
        q: asyncio.Queue[EventOut] = asyncio.Queue(maxsize=self._buffer)
        async with self._lock:
            self._subscribers.add(q)
        try:
            while True:
                ev = await q.get()
                yield ev
        finally:
            async with self._lock:
                self._subscribers.discard(q)

    async def replay(self, project_id: str | None = None,
                     limit: int = 200) -> list[EventOut]:
        if self._db is None:
            return []
        return await self._db.recent_events(project_id=project_id, limit=limit)
