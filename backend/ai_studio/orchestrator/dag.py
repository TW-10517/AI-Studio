"""Task DAG. Pure data structure + readiness queries. Scheduling lives in
`scheduler.py`; this module stays side-effect free so it is easy to test."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from ..storage.models import TaskStatus


@dataclass
class DagNode:
    id: str
    phase: str
    agent: str
    depends_on: list[str] = field(default_factory=list)
    status: TaskStatus = TaskStatus.queued
    priority: int = 0
    bounces: int = 0        # how many times this edge has been retried
    max_bounces: int = 3


class DAG:
    def __init__(self) -> None:
        self._nodes: dict[str, DagNode] = {}
        self._children: dict[str, set[str]] = defaultdict(set)

    # ---- mutation --------------------------------------------------------

    def add(self, node: DagNode) -> None:
        if node.id in self._nodes:
            raise ValueError(f"duplicate node id: {node.id}")
        self._nodes[node.id] = node
        for dep in node.depends_on:
            self._children[dep].add(node.id)
        self._detect_cycle()

    def set_status(self, node_id: str, status: TaskStatus) -> None:
        self._nodes[node_id].status = status

    def bounce_back(self, from_id: str, to_id: str) -> bool:
        """Mark `to_id` as queued again because `from_id` requires rework.

        Returns False if bounce budget is exhausted.
        """
        node = self._nodes[to_id]
        node.bounces += 1
        if node.bounces > node.max_bounces:
            return False
        node.status = TaskStatus.queued
        # also requeue everything downstream that had already finished
        for child in self._descendants(to_id):
            self._nodes[child].status = TaskStatus.queued
        return True

    # ---- queries ---------------------------------------------------------

    def node(self, node_id: str) -> DagNode:
        return self._nodes[node_id]

    def nodes(self) -> list[DagNode]:
        return list(self._nodes.values())

    def ready(self) -> list[DagNode]:
        """Return queued nodes whose deps are all finished, ordered by priority."""
        out: list[DagNode] = []
        for n in self._nodes.values():
            if n.status != TaskStatus.queued:
                continue
            if all(self._nodes[d].status == TaskStatus.finished
                   for d in n.depends_on):
                out.append(n)
        out.sort(key=lambda x: (-x.priority, x.id))
        return out

    def is_done(self) -> bool:
        return all(n.status in (TaskStatus.finished, TaskStatus.failed)
                   for n in self._nodes.values())

    def any_failed(self) -> bool:
        return any(n.status == TaskStatus.failed for n in self._nodes.values())

    # ---- internals -------------------------------------------------------

    def _descendants(self, root: str) -> Iterable[str]:
        seen: set[str] = set()
        stack = [root]
        while stack:
            cur = stack.pop()
            for c in self._children.get(cur, ()):
                if c in seen:
                    continue
                seen.add(c)
                stack.append(c)
        return seen

    def _detect_cycle(self) -> None:
        # Kahn-ish: all nodes should be reachable in a topological order.
        indeg: dict[str, int] = {n.id: len(n.depends_on) for n in self._nodes.values()}
        ready = [i for i, d in indeg.items() if d == 0]
        seen = 0
        while ready:
            cur = ready.pop()
            seen += 1
            for child in self._children.get(cur, ()):
                indeg[child] -= 1
                if indeg[child] == 0:
                    ready.append(child)
        if seen != len(self._nodes):
            raise ValueError("DAG contains a cycle")


# ---- Default SDLC template -------------------------------------------------

def build_default_template(project_id: str) -> DAG:
    """Build the standard new-app DAG.

    Node id = f"{project_id}:{short}". Phase names match the event schema.
    """
    dag = DAG()
    base = project_id

    def node(short: str, phase: str, agent: str,
             deps: list[str] | None = None, priority: int = 0) -> str:
        nid = f"{base}:{short}"
        dag.add(DagNode(
            id=nid, phase=phase, agent=agent,
            depends_on=[f"{base}:{d}" for d in (deps or [])],
            priority=priority,
        ))
        return nid

    node("req",    "requirements", "requirements_analyst", priority=10)
    node("sys",    "analysis",     "systems_analyst",      ["req"], priority=9)
    node("design", "design",       "architect",            ["sys"], priority=8)
    # Sequential dev flow: DB → Backend store → Frontend. This matters because
    # each dev needs the previous dev's actual file contents as input.
    node("db",     "development",  "db_dev",               ["design"], priority=9)
    node("be",     "development",  "backend_dev",          ["db"],     priority=8)
    node("fe",     "development",  "frontend_dev",         ["be"],     priority=7)
    node("review", "review",       "reviewer",             ["fe"],     priority=6)
    node("qa",     "testing",      "qa",                   ["review"], priority=5)
    node("ops",    "deployment",   "devops",               ["qa"], priority=4)
    return dag


def build_revision_template(project_id: str, revision_idx: int,
                             restart_from: str = "dev") -> DAG:
    """A smaller DAG for post-ship corrections: the maintenance agent
    classifies the user's message, then the pipeline re-runs from the
    requested stage forward (dev → review → qa → devops is the default).

    `restart_from` is a hint; maintenance's own classification wins at
    runtime, but the DAG still has to be drawn up front — we re-run from
    `dev` by default because UI tweaks and bug fixes touch the frontend.
    """
    dag = DAG()
    base = project_id
    # suffix every node id so a revision DAG does not collide with prior runs
    tag = f"r{revision_idx}"

    def node(short: str, phase: str, agent: str,
             deps: list[str] | None = None, priority: int = 0) -> str:
        nid = f"{base}:{tag}:{short}"
        dag.add(DagNode(
            id=nid, phase=phase, agent=agent,
            depends_on=[f"{base}:{tag}:{d}" for d in (deps or [])],
            priority=priority,
        ))
        return nid

    node("maint",  "maintenance",   "maintenance",     priority=10)
    deps_for_dev = ["maint"]
    if restart_from in ("requirements",):
        node("req", "requirements", "requirements_analyst", ["maint"], priority=9)
        node("sys", "analysis",     "systems_analyst",      ["req"],   priority=9)
        node("design", "design",    "architect",            ["sys"],   priority=8)
        deps_for_dev = ["design"]
    elif restart_from in ("design",):
        node("design", "design",    "architect",            ["maint"], priority=8)
        deps_for_dev = ["design"]
    # dev → review → qa → devops always re-run so the new files ship
    node("fe",     "development",  "frontend_dev",         deps_for_dev, priority=7)
    node("review", "review",       "reviewer",             ["fe"],       priority=6)
    node("qa",     "testing",      "qa",                   ["review"],   priority=5)
    node("ops",    "deployment",   "devops",               ["qa"],       priority=4)
    return dag
