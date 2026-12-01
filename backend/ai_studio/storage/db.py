"""SQLite storage. Async via aiosqlite. Schema is created on first open."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import ulid

from ..util import logging as log
from .models import EventIn, EventOut, ProjectCreate, ProjectOut, TaskIn, TaskOut, TaskStatus

logger = log.get(__name__)


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL,
    workspace_path TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    project_id TEXT,
    agent TEXT NOT NULL,
    phase TEXT,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_project_ts ON events(project_id, ts);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    agent TEXT NOT NULL,
    status TEXT NOT NULL,
    inputs_json TEXT NOT NULL,
    outputs_json TEXT,
    depends_on_json TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_tasks_project_status ON tasks(project_id, status);

CREATE TABLE IF NOT EXISTS assumptions (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, agent TEXT NOT NULL,
    text TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, agent TEXT NOT NULL,
    text TEXT NOT NULL, answer TEXT, created_at TEXT NOT NULL, answered_at TEXT
);

CREATE TABLE IF NOT EXISTS revisions (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    role TEXT NOT NULL,                 -- 'user' | 'maintenance' | ...
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_revisions_project_ts ON revisions(project_id, created_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    out = []
    for ch in name.lower():
        if ch.isalnum():
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    return ("".join(out).strip("-") or "project")[:60]


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()
        logger.info("SQLite ready at %s", self.path)

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Database.connect() not called"
        return self._db

    # ---- projects --------------------------------------------------------

    async def create_project(self, inp: ProjectCreate, workspaces_dir: Path) -> ProjectOut:
        pid = f"proj_{ulid.new().str.lower()}"
        slug = _slugify(inp.name)
        # ensure unique slug
        base = slug
        n = 1
        while await self._slug_exists(slug):
            n += 1
            slug = f"{base}-{n}"
        wpath = (workspaces_dir / slug).resolve()
        wpath.mkdir(parents=True, exist_ok=True)
        now = _now()
        await self.db.execute(
            "INSERT INTO projects(id,slug,name,description,status,created_at,workspace_path)"
            " VALUES(?,?,?,?,?,?,?)",
            (pid, slug, inp.name, inp.description, "new", now, str(wpath)),
        )
        await self.db.commit()
        return ProjectOut(
            id=pid, slug=slug, name=inp.name, description=inp.description,
            status="new", created_at=datetime.fromisoformat(now),
            workspace_path=str(wpath),
        )

    async def _slug_exists(self, slug: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM projects WHERE slug=?", (slug,)
        ) as cur:
            return (await cur.fetchone()) is not None

    async def list_projects(self) -> list[ProjectOut]:
        async with self.db.execute(
            "SELECT * FROM projects ORDER BY created_at DESC"
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_project(r) for r in rows]

    async def get_project(self, pid: str) -> ProjectOut | None:
        async with self.db.execute("SELECT * FROM projects WHERE id=?", (pid,)) as cur:
            r = await cur.fetchone()
        return self._row_to_project(r) if r else None

    # Project lifecycle: new -> running -> waiting_user -> done | failed | stopped
    PROJECT_STATUSES = ("new", "running", "waiting_user", "done", "failed", "stopped")

    async def set_project_status(self, pid: str, status: str) -> None:
        if status not in self.PROJECT_STATUSES:
            raise ValueError(f"bad project status: {status}")
        await self.db.execute("UPDATE projects SET status=? WHERE id=?", (status, pid))
        await self.db.commit()

    async def update_project(self, pid: str, *, name: str | None = None,
                             description: str | None = None) -> ProjectOut | None:
        sets: list[str] = []
        args: list[Any] = []
        if name is not None:
            sets.append("name=?"); args.append(name)
        if description is not None:
            sets.append("description=?"); args.append(description)
        if sets:
            args.append(pid)
            await self.db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id=?", args)
            await self.db.commit()
        return await self.get_project(pid)

    async def delete_project(self, pid: str) -> None:
        """Remove every row that belongs to a project. The workspace folder is
        handled by the caller (moved to the trash folder)."""
        for table in ("events", "tasks", "questions", "revisions", "assumptions"):
            await self.db.execute(f"DELETE FROM {table} WHERE project_id=?", (pid,))
        await self.db.execute("DELETE FROM projects WHERE id=?", (pid,))
        await self.db.commit()

    async def mark_interrupted_runs(self) -> int:
        cur = await self.db.execute(
            "UPDATE projects SET status='stopped' WHERE status IN ('running','waiting_user')")
        await self.db.commit()
        return cur.rowcount or 0

    async def latest_results(self, pid: str) -> dict[str, dict[str, Any]]:
        """Latest `task.result` payload per role for a project (used to re-run
        a project from a later phase without redoing earlier ones)."""
        async with self.db.execute(
            "SELECT agent, payload_json FROM events WHERE project_id=? AND type='task.result'"
            " ORDER BY ts", (pid,),
        ) as cur:
            rows = await cur.fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[r["agent"]] = json.loads(r["payload_json"])
        return out

    @staticmethod
    def _row_to_project(r: aiosqlite.Row) -> ProjectOut:
        return ProjectOut(
            id=r["id"], slug=r["slug"], name=r["name"],
            description=r["description"], status=r["status"],
            created_at=datetime.fromisoformat(r["created_at"]),
            workspace_path=r["workspace_path"],
        )

    # ---- events ----------------------------------------------------------

    async def insert_event(self, ev: EventIn) -> EventOut:
        eid = f"evt_{ulid.new().str.lower()}"
        ts = _now()
        await self.db.execute(
            "INSERT INTO events(id,ts,project_id,agent,phase,type,payload_json)"
            " VALUES(?,?,?,?,?,?,?)",
            (eid, ts, ev.project_id, ev.agent, ev.phase, ev.type,
             json.dumps(ev.payload)),
        )
        await self.db.commit()
        return EventOut(id=eid, ts=datetime.fromisoformat(ts), **ev.model_dump())

    async def recent_events(self, project_id: str | None = None,
                            limit: int = 200) -> list[EventOut]:
        if project_id:
            q = ("SELECT * FROM events WHERE project_id=? "
                 "ORDER BY ts DESC LIMIT ?")
            args: tuple = (project_id, limit)
        else:
            q = "SELECT * FROM events ORDER BY ts DESC LIMIT ?"
            args = (limit,)
        async with self.db.execute(q, args) as cur:
            rows = await cur.fetchall()
        out: list[EventOut] = []
        for r in rows:
            out.append(EventOut(
                id=r["id"], ts=datetime.fromisoformat(r["ts"]),
                project_id=r["project_id"], agent=r["agent"],
                phase=r["phase"], type=r["type"],
                payload=json.loads(r["payload_json"]),
            ))
        return list(reversed(out))

    # ---- tasks -----------------------------------------------------------

    async def create_task(self, inp: TaskIn) -> TaskOut:
        tid = f"tsk_{ulid.new().str.lower()}"
        now = _now()
        await self.db.execute(
            "INSERT INTO tasks(id,project_id,phase,agent,status,inputs_json,"
            "depends_on_json,priority,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, inp.project_id, inp.phase, inp.agent, TaskStatus.queued.value,
             json.dumps(inp.inputs), json.dumps(inp.depends_on), inp.priority, now),
        )
        await self.db.commit()
        return TaskOut(
            id=tid, project_id=inp.project_id, phase=inp.phase, agent=inp.agent,
            status=TaskStatus.queued, inputs=inp.inputs, outputs=None,
            depends_on=inp.depends_on, priority=inp.priority,
            created_at=datetime.fromisoformat(now),
        )

    async def update_task(self, tid: str, *, status: TaskStatus | None = None,
                          outputs: dict[str, Any] | None = None,
                          error: str | None = None) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if status is not None:
            sets.append("status=?"); args.append(status.value)
            if status == TaskStatus.running:
                sets.append("started_at=?"); args.append(_now())
            if status in (TaskStatus.finished, TaskStatus.failed):
                sets.append("finished_at=?"); args.append(_now())
        if outputs is not None:
            sets.append("outputs_json=?"); args.append(json.dumps(outputs))
        if error is not None:
            sets.append("error=?"); args.append(error)
        if not sets:
            return
        args.append(tid)
        await self.db.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", args)
        await self.db.commit()

    async def tasks_for_project(self, pid: str) -> list[TaskOut]:
        async with self.db.execute(
            "SELECT * FROM tasks WHERE project_id=? ORDER BY created_at", (pid,)
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_task(r) for r in rows]

    # ---- questions -------------------------------------------------------

    async def create_question(self, project_id: str, agent: str,
                              text: str) -> dict[str, Any]:
        qid = f"q_{ulid.new().str.lower()}"
        now = _now()
        await self.db.execute(
            "INSERT INTO questions(id,project_id,agent,text,created_at)"
            " VALUES(?,?,?,?,?)",
            (qid, project_id, agent, text, now),
        )
        await self.db.commit()
        return {"id": qid, "project_id": project_id, "agent": agent,
                "text": text, "answer": None, "created_at": now,
                "answered_at": None}

    async def list_questions(self, project_id: str,
                             pending_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM questions WHERE project_id=?"
        if pending_only:
            q += " AND answer IS NULL"
        q += " ORDER BY created_at"
        async with self.db.execute(q, (project_id,)) as cur:
            rows = await cur.fetchall()
        return [{"id": r["id"], "project_id": r["project_id"],
                 "agent": r["agent"], "text": r["text"],
                 "answer": r["answer"], "created_at": r["created_at"],
                 "answered_at": r["answered_at"]} for r in rows]

    # ---- revisions (post-ship chat) --------------------------------------

    async def add_revision(self, project_id: str, role: str,
                           message: str) -> dict[str, Any]:
        rid = f"rev_{ulid.new().str.lower()}"
        now = _now()
        await self.db.execute(
            "INSERT INTO revisions(id,project_id,role,message,created_at)"
            " VALUES(?,?,?,?,?)",
            (rid, project_id, role, message, now),
        )
        await self.db.commit()
        return {"id": rid, "project_id": project_id, "role": role,
                "message": message, "created_at": now}

    async def list_revisions(self, project_id: str) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT * FROM revisions WHERE project_id=? ORDER BY created_at",
            (project_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [{"id": r["id"], "project_id": r["project_id"],
                 "role": r["role"], "message": r["message"],
                 "created_at": r["created_at"]} for r in rows]

    async def count_revisions(self, project_id: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) AS n FROM revisions WHERE project_id=? AND role='user'",
            (project_id,),
        ) as cur:
            r = await cur.fetchone()
        return int(r["n"]) if r else 0

    async def answer_question(self, qid: str, answer: str) -> dict[str, Any] | None:
        await self.db.execute(
            "UPDATE questions SET answer=?, answered_at=? WHERE id=?",
            (answer, _now(), qid),
        )
        await self.db.commit()
        async with self.db.execute(
            "SELECT * FROM questions WHERE id=?", (qid,)
        ) as cur:
            r = await cur.fetchone()
        if not r:
            return None
        return {"id": r["id"], "project_id": r["project_id"],
                "agent": r["agent"], "text": r["text"], "answer": r["answer"],
                "created_at": r["created_at"], "answered_at": r["answered_at"]}

    @staticmethod
    def _row_to_task(r: aiosqlite.Row) -> TaskOut:
        return TaskOut(
            id=r["id"], project_id=r["project_id"], phase=r["phase"],
            agent=r["agent"], status=TaskStatus(r["status"]),
            inputs=json.loads(r["inputs_json"]),
            outputs=json.loads(r["outputs_json"]) if r["outputs_json"] else None,
            depends_on=json.loads(r["depends_on_json"]),
            priority=r["priority"],
            created_at=datetime.fromisoformat(r["created_at"]),
            started_at=datetime.fromisoformat(r["started_at"]) if r["started_at"] else None,
            finished_at=datetime.fromisoformat(r["finished_at"]) if r["finished_at"] else None,
            error=r["error"],
        )


_singleton: Database | None = None


async def get_db(path: Path) -> Database:
    global _singleton
    if _singleton is None:
        _singleton = Database(path)
        await _singleton.connect()
    return _singleton
