"""Pydantic domain models shared by storage + API."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class AgentState(str, Enum):
    idle = "idle"
    thinking = "thinking"
    working = "working"
    waiting_user = "waiting_user"
    blocked = "blocked"
    done = "done"


class TaskStatus(str, Enum):
    queued = "queued"
    running = "running"
    finished = "finished"
    failed = "failed"
    blocked = "blocked"
    waiting_user = "waiting_user"


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field("", max_length=4000)


class ProjectOut(BaseModel):
    id: str
    slug: str
    name: str
    description: str
    status: str
    created_at: datetime
    workspace_path: str


class TaskIn(BaseModel):
    project_id: str
    phase: str
    agent: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    priority: int = 0


class TaskOut(BaseModel):
    id: str
    project_id: str
    phase: str
    agent: str
    status: TaskStatus
    inputs: dict[str, Any]
    outputs: dict[str, Any] | None = None
    depends_on: list[str]
    priority: int
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None


class EventIn(BaseModel):
    project_id: str | None = None
    agent: str
    phase: str | None = None
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class EventOut(EventIn):
    id: str
    ts: datetime
