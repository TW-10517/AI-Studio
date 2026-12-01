"""Task scheduler: walks the DAG frontier and dispatches ready tasks under
the per-role parallel-slot budget. Emits lifecycle events for every task."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from ..llm import ModelRegistry
from ..storage import Database
from ..storage.models import TaskStatus
from ..util import logging as log
from .agent_base import AgentBase, AgentContext
from .dag import DAG, DagNode
from .events import EventBus
from .project import ProjectWorkspace

logger = log.get(__name__)


from dataclasses import field as _field


@dataclass
class ProjectRun:
    project_id: str
    dag: DAG
    workspace: ProjectWorkspace
    outputs: dict[str, dict[str, Any]]      # task_id -> output
    budget_sec: int = 1800
    # Per-run inputs that every node sees as synthetic upstream seed. This
    # replaces the old monkey-patch of Scheduler._collect_inputs so concurrent
    # projects can run without stepping on each other.
    seed: dict[str, Any] = _field(default_factory=dict)
    # Review bounce ledger: role -> count of rework rounds already applied.
    review_rounds: dict[str, int] = _field(default_factory=dict)
    # Reviewer/QA findings addressed to a specific dev role (keyed by role).
    feedback: dict[str, list[dict[str, Any]]] = _field(default_factory=dict)
    is_revision: bool = False


class Scheduler:
    def __init__(self, db: Database, bus: EventBus, registry: ModelRegistry,
                 agents: dict[str, AgentBase], max_global_parallel: int = 8
                 ) -> None:
        self.db = db
        self.bus = bus
        self.registry = registry
        self.agents = agents
        self._global = asyncio.Semaphore(max_global_parallel)
        self._role_sem: dict[str, asyncio.Semaphore] = {
            role: asyncio.Semaphore(max(1, self.registry.for_role(role).parallel))
            for role in agents
        }

    async def run(self, run: ProjectRun) -> None:
        start = asyncio.get_event_loop().time()
        await self._set_status(run.project_id, "running",
                               revision=run.is_revision)
        await self.bus.publish({
            "project_id": run.project_id, "agent": "orchestrator",
            "type": "project.started",
            "payload": {"revision": run.seed.get("revision_index")} if run.is_revision else {},
        })
        try:
            while not run.dag.is_done():
                if asyncio.get_event_loop().time() - start > run.budget_sec:
                    await self.bus.publish({
                        "project_id": run.project_id, "agent": "orchestrator",
                        "type": "project.failed",
                        "payload": {"reason": "budget_exceeded"},
                    })
                    await self._set_status(run.project_id, "failed")
                    return
                ready = run.dag.ready()
                if not ready:
                    await asyncio.sleep(0.25)
                    continue
                await asyncio.gather(*(self._dispatch(run, n) for n in ready))
            failed = run.dag.any_failed()
            await self.bus.publish({
                "project_id": run.project_id, "agent": "orchestrator",
                "type": "project.finished",
                "payload": {"failed": failed,
                            "revision": run.seed.get("revision_index") if run.is_revision else None},
            })
            await self._set_status(run.project_id, "failed" if failed else "done")
        except asyncio.CancelledError:
            await self.bus.publish({"project_id": run.project_id, "agent": "orchestrator",
                                    "type": "project.failed",
                                    "payload": {"reason": "cancelled"}})
            await self._set_status(run.project_id, "stopped")
            raise

    async def _set_status(self, pid: str, status: str, **extra: Any) -> None:
        try: await self.db.set_project_status(pid, status)
        except Exception: pass
        await self.bus.publish({
            "project_id": pid, "agent": "orchestrator",
            "type": "project.status_changed",
            "payload": {"status": status, **extra},
        })

    async def _dispatch(self, run: ProjectRun, node: DagNode) -> None:
        # Guard against re-entry: mark running before awaiting.
        if node.status != TaskStatus.queued:
            return
        node.status = TaskStatus.running

        agent = self.agents.get(node.agent)
        if agent is None:
            node.status = TaskStatus.failed
            await self.bus.publish({
                "project_id": run.project_id, "agent": node.agent, "phase": node.phase,
                "type": "task.failed",
                "payload": {"task_id": node.id, "reason": f"no agent '{node.agent}'"},
            })
            return

        role_sem = self._role_sem.setdefault(
            node.agent,
            asyncio.Semaphore(max(1, self.registry.for_role(node.agent).parallel)),
        )

        async with self._global, role_sem:
            await self.bus.publish({
                "project_id": run.project_id, "agent": node.agent,
                "phase": node.phase, "type": "task.started",
                "payload": {"task_id": node.id},
            })
            try:
                ctx = AgentContext(
                    project_id=run.project_id, phase=node.phase,
                    task_id=node.id,
                    inputs=self._collect_inputs(run, node),
                    workspace=run.workspace,
                    db=self.db,
                )
                output = await agent.run(ctx)
                run.outputs[node.id] = output

                status = output.get("status", "ok")
                if status == "needs_clarification":
                    node.status = TaskStatus.waiting_user
                    await self.bus.publish({
                        "project_id": run.project_id, "agent": node.agent,
                        "phase": node.phase, "type": "question.asked",
                        "payload": {"task_id": node.id,
                                    "questions": output.get("questions", [])},
                    })
                elif status == "failed":
                    node.status = TaskStatus.failed
                    await self.bus.publish({
                        "project_id": run.project_id, "agent": node.agent,
                        "phase": node.phase, "type": "task.failed",
                        "payload": {"task_id": node.id,
                                    "reason": output.get("notes", "agent failed")},
                    })
                else:
                    node.status = TaskStatus.finished
                    # Reviewer / QA bounce-back: if the verdict says
                    # request_changes, route findings back to the dev who
                    # owns each affected file and re-queue the downstream
                    # nodes. Max 2 rounds; after that, ask the user.
                    await self._maybe_bounce_back(run, node, output)
                    # Emit an explicit handoff event for every downstream
                    # node this just unblocked, so the UI can show the 3D
                    # agent walking toward their colleague.
                    next_ready = [
                        n for n in run.dag.ready()
                        if node.id in n.depends_on
                    ]
                    for nxt in next_ready:
                        await self.bus.publish({
                            "project_id": run.project_id,
                            "agent": node.agent,
                            "phase": node.phase,
                            "type": "handoff",
                            "payload": {
                                "from_agent": node.agent,
                                "to_agent":   nxt.agent,
                                "deliverable": (output.get("result", {}) or {})
                                                .get("summary")
                                                or node.phase,
                                "from_task": node.id,
                                "to_task":   nxt.id,
                            },
                        })
            except Exception as e:  # pragma: no cover
                logger.exception("task %s crashed", node.id)
                node.status = TaskStatus.failed
                await self.bus.publish({
                    "project_id": run.project_id, "agent": node.agent,
                    "phase": node.phase, "type": "task.failed",
                    "payload": {"task_id": node.id, "reason": str(e)},
                })

    def _collect_inputs(self, run: ProjectRun, node: DagNode) -> dict[str, Any]:
        out = {
            "project_id": run.project_id,
            "phase": node.phase,
            "upstream": {dep: run.outputs.get(dep, {}) for dep in node.depends_on},
        }
        # Seed the node with per-run values (project name/description and
        # revision context). This replaces the old monkey-patch that leaked
        # across concurrent runs.
        if run.seed:
            out.update(run.seed)
        # Reviewer/QA feedback targeted at this role is surfaced so the dev
        # has concrete fix instructions on the second pass.
        if run.feedback.get(node.agent):
            out["review_feedback"] = run.feedback[node.agent]
        return out

    # ---- bounce-back ------------------------------------------------------

    MAX_REVIEW_ROUNDS = 2

    async def _maybe_bounce_back(self, run: ProjectRun, node: DagNode,
                                  output: dict[str, Any]) -> None:
        if node.agent not in ("reviewer", "qa"):
            return
        verdict = (output.get("result", {}) or {}).get("verdict", "")
        if verdict != "request_changes":
            return
        findings = (output.get("result", {}) or {}).get("findings", []) or []

        rounds = run.review_rounds.get(node.agent, 0)
        if rounds >= self.MAX_REVIEW_ROUNDS:
            # Exhausted — park a question to the user and stop retrying.
            try:
                q = await self.db.create_question(
                    run.project_id, node.agent,
                    f"{node.agent} still has {len(findings)} findings after "
                    f"{self.MAX_REVIEW_ROUNDS} rework rounds. Reply 'fix' to "
                    "try one more round, anything else to ship as-is.",
                )
                await self.bus.publish({
                    "project_id": run.project_id, "agent": node.agent,
                    "phase": node.phase, "type": "questions.asked",
                    "payload": {"round": rounds,
                                "questions": [{"id": q["id"], "text": q["text"]}],
                                "notes": "review budget exhausted"},
                })
            except Exception:
                logger.exception("failed to ask the user about exhausted bounce")
            return

        # Group findings by dev role (frontend_dev / backend_dev / db_dev) by
        # file path. Fallback: if a finding has no file, send it to
        # frontend_dev.
        buckets: dict[str, list[dict[str, Any]]] = {}
        for f in findings:
            path = (f.get("file") or "").lower()
            if path.endswith(".json") or path.startswith("data/"):
                role = "db_dev"
            elif path.endswith(".js") or path.startswith("js/"):
                role = "backend_dev"
            else:
                role = "frontend_dev"
            buckets.setdefault(role, []).append(f)

        requeued_any = False
        for role, items in buckets.items():
            # Accumulate feedback first — a later bounce may have already
            # re-queued this dev's node, which would hide it from the
            # status==finished filter.
            run.feedback.setdefault(role, []).extend(items)
            dev_id = next((n.id for n in run.dag.nodes()
                           if n.agent == role), None)
            if not dev_id:
                continue
            if run.dag.bounce_back(node.id, dev_id):
                requeued_any = True
                await self.bus.publish({
                    "project_id": run.project_id, "agent": node.agent,
                    "phase": node.phase, "type": "handoff",
                    "payload": {"from_agent": node.agent, "to_agent": role,
                                "deliverable": "review findings",
                                "count": len(items)},
                })

        if requeued_any:
            run.review_rounds[node.agent] = rounds + 1
