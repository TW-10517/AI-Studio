"""Markdown rendering for each role output."""
from ai_studio.orchestrator.agent_base import _render_markdown, _doc_index


def test_doc_index_every_role_has_number():
    for r in ("requirements_analyst","systems_analyst","architect",
              "db_dev","backend_dev","frontend_dev","reviewer","qa","devops",
              "maintenance"):
        assert _doc_index(r) < 99, r


def test_requirements_markdown_includes_stories():
    md = _render_markdown("requirements_analyst",
        {"product_goal":"X","stories":[{"id":"US-1","as_a":"user",
            "i_want":"login","so_that":"access","acceptance":["Given x When y Then z"]}]},
        ["a1"], "n")
    assert "## Product goal" in md
    assert "US-1" in md
    assert "Given x When y Then z" in md
    assert "a1" in md


def test_architect_markdown_shows_file_plan_table():
    md = _render_markdown("architect",
        {"stack":[{"layer":"ui","choice":"html","reason":"simple"}],
         "file_plan":[{"path":"index.html","owner":"frontend_dev","purpose":"ui"}],
         "data_model":[{"entity":"Todo","fields":[{"name":"id","type":"int"}]}],
         "storage_key":"app.v1",
         "api_contract":[{"method":"list","description":"return items"}]},
        [], "")
    assert "index.html" in md
    assert "app.v1" in md
    assert "frontend_dev" in md


def test_qa_markdown_shows_run():
    md = _render_markdown("qa",
        {"verdict":"approve",
         "run":{"passed":7,"failed":0,"failures":[]},
         "tests_added":[{"path":"t.md","runner":"manual","cases":3}]},
        [], "")
    assert "passed: 7" in md
    assert "approve" in md


def test_devops_markdown_shows_health():
    md = _render_markdown("devops",
        {"run_command":"python -m http.server","port":8123,
         "health_path":"/","health":{"passed":True,"status":200,"size":512},
         "verdict":"ready","release_notes":"shipped"},
        [], "")
    assert "8123" in md
    assert "passed" in md
    assert "shipped" in md


def test_empty_values_render_cleanly():
    md = _render_markdown("requirements_analyst", {}, [], "")
    assert "# Requirements Analyst" in md
    assert "_none_" in md   # from _md_list fallback
