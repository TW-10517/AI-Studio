"""Scheduler isolation: concurrent runs must NOT share per-run seed values.

Before the ProjectRun.seed refactor, routes monkey-patched
Scheduler._collect_inputs on a shared scheduler, so a second project would
overwrite the first project's seed. This test guards against regression.
"""
from __future__ import annotations

from ai_studio.orchestrator.dag import build_default_template
from ai_studio.orchestrator.scheduler import ProjectRun
from ai_studio.orchestrator.project import ProjectWorkspace


class _FakeScheduler:
    """Minimum-viable scheduler shell to exercise _collect_inputs."""
    def __init__(self):
        from ai_studio.orchestrator.scheduler import Scheduler
        self._collect = Scheduler._collect_inputs

    def inputs(self, run, node):
        return self._collect(self, run, node)


def _make_run(pid: str, seed: dict) -> ProjectRun:
    ws = ProjectWorkspace.__new__(ProjectWorkspace)      # bypass __init__ for the test
    object.__setattr__(ws, "root", None)
    return ProjectRun(
        project_id=pid, dag=build_default_template(pid),
        workspace=ws, outputs={}, seed=dict(seed),
    )


def test_concurrent_runs_dont_share_seed(tmp_path):
    run_a = _make_run("proj_a", {"project_name": "Alpha",
                                  "project_description": "AAA"})
    run_b = _make_run("proj_b", {"project_name": "Bravo",
                                  "project_description": "BBB"})
    sched = _FakeScheduler()
    node_a = run_a.dag.nodes()[0]
    node_b = run_b.dag.nodes()[0]
    ia = sched.inputs(run_a, node_a)
    ib = sched.inputs(run_b, node_b)
    assert ia["project_name"] == "Alpha"
    assert ib["project_name"] == "Bravo"
    # Mutating one run's seed must not affect the other's output.
    run_a.seed["project_name"] = "Mutated"
    ib2 = sched.inputs(run_b, node_b)
    assert ib2["project_name"] == "Bravo"


def test_feedback_surfaced_to_target_role(tmp_path):
    run = _make_run("proj_c", {"project_name": "C"})
    run.feedback["frontend_dev"] = [{"file": "index.html",
                                       "severity": "major",
                                       "summary": "missing storage"}]
    sched = _FakeScheduler()
    fe_node = next(n for n in run.dag.nodes() if n.agent == "frontend_dev")
    db_node = next(n for n in run.dag.nodes() if n.agent == "db_dev")
    assert "review_feedback" in sched.inputs(run, fe_node)
    assert "review_feedback" not in sched.inputs(run, db_node)
