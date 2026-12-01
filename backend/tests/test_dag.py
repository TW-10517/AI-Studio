"""DAG unit tests — pure data-structure, no event loop."""
from ai_studio.orchestrator.dag import DAG, DagNode, build_default_template
from ai_studio.storage.models import TaskStatus


def test_default_template_is_valid():
    dag = build_default_template("proj_x")
    assert len(dag.nodes()) == 9
    # starting frontier is only the requirements step
    ready = dag.ready()
    assert [n.agent for n in ready] == ["requirements_analyst"]


def test_finish_unlocks_next():
    dag = build_default_template("proj_x")
    dag.set_status("proj_x:req", TaskStatus.finished)
    ready = dag.ready()
    assert [n.agent for n in ready] == ["systems_analyst"]


def test_devs_run_sequentially_db_be_fe():
    """Devs are chained db → be → fe so each sees the previous dev's
    actual file contents. After design finishes, only db_dev is ready."""
    dag = build_default_template("proj_x")
    for n in ("req", "sys", "design"):
        dag.set_status(f"proj_x:{n}", TaskStatus.finished)
    assert [n.agent for n in dag.ready()] == ["db_dev"]
    dag.set_status("proj_x:db", TaskStatus.finished)
    assert [n.agent for n in dag.ready()] == ["backend_dev"]
    dag.set_status("proj_x:be", TaskStatus.finished)
    assert [n.agent for n in dag.ready()] == ["frontend_dev"]


def test_cycle_rejected():
    dag = DAG()
    dag.add(DagNode("a", "p", "r", []))
    dag.add(DagNode("b", "p", "r", ["a"]))
    try:
        dag.add(DagNode("a2", "p", "r", ["b"]))
        dag._nodes["a"].depends_on.append("a2")
        dag._detect_cycle()
    except ValueError:
        return
    raise AssertionError("cycle not detected")


def test_bounce_budget():
    dag = DAG()
    dag.add(DagNode("a", "p", "r", [], max_bounces=2))
    dag.add(DagNode("b", "p", "r", ["a"]))
    dag.set_status("a", TaskStatus.finished)
    dag.set_status("b", TaskStatus.finished)
    assert dag.bounce_back("b", "a") is True   # 1
    assert dag.bounce_back("b", "a") is True   # 2
    assert dag.bounce_back("b", "a") is False  # exhausted
