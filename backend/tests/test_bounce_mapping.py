"""Bounce-back dev-owner routing: review findings → dev feedback queue."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from ai_studio.orchestrator.scheduler import Scheduler, ProjectRun
from ai_studio.orchestrator.dag import build_default_template
from ai_studio.storage.models import TaskStatus


class _FakeBus:
    def __init__(self): self.events = []
    async def publish(self, ev): self.events.append(ev)


def _make_run(pid="p1"):
    dag = build_default_template(pid)
    for n in ("req","sys","design","db","be","fe"):
        dag.set_status(f"{pid}:{n}", TaskStatus.finished)
    ws = SimpleNamespace(root=None)
    return ProjectRun(project_id=pid, dag=dag, workspace=ws, outputs={}, seed={})


def _make_sched():
    bus = _FakeBus()
    sched = Scheduler.__new__(Scheduler)   # bypass __init__
    sched.bus = bus
    sched._project_status = {}
    return sched, bus


def test_findings_route_to_file_owner():
    run = _make_run()
    sched, _ = _make_sched()
    node = run.dag.node("p1:review")
    output = {"result": {"verdict": "request_changes", "findings": [
        {"file": "data/seed.json", "severity": "major", "summary": "bad"},
        {"file": "js/store.js",    "severity": "minor", "summary": "nit"},
        {"file": "index.html",     "severity": "major", "summary": "oops"},
    ]}}
    asyncio.new_event_loop().run_until_complete(
        sched._maybe_bounce_back(run, node, output)
    )
    assert len(run.feedback["db_dev"]) == 1
    assert run.feedback["db_dev"][0]["file"] == "data/seed.json"
    assert len(run.feedback["backend_dev"]) == 1
    assert run.feedback["backend_dev"][0]["file"] == "js/store.js"
    assert len(run.feedback["frontend_dev"]) == 1


def test_approve_does_not_bounce():
    run = _make_run()
    sched, _ = _make_sched()
    node = run.dag.node("p1:review")
    output = {"result": {"verdict": "approve", "findings": []}}
    asyncio.new_event_loop().run_until_complete(
        sched._maybe_bounce_back(run, node, output)
    )
    assert run.feedback == {}
