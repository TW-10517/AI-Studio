"""Model-tag check: qwen2.5:3b must not satisfy a qwen2.5:7b dependency."""
from types import SimpleNamespace

from ai_studio.ollama_setup import _installed_model_names, _wanted_norm


def _report(names):
    installed = [{"name": n} for n in names]
    return SimpleNamespace(ollama=SimpleNamespace(installed_models=installed,
                                                    reachable=True))


def test_bare_name_is_treated_as_latest():
    s = _installed_model_names(_report(["nomic-embed-text"]))
    assert s == {"nomic-embed-text:latest"}


def test_different_tags_are_different():
    s = _installed_model_names(_report(["qwen2.5:3b", "qwen2.5-coder:7b"]))
    assert "qwen2.5:3b" in s
    assert "qwen2.5-coder:7b" in s
    assert "qwen2.5:7b" not in s


def test_wanted_norm_adds_latest():
    assert _wanted_norm("nomic-embed-text") == "nomic-embed-text:latest"
    assert _wanted_norm("qwen2.5:7b") == "qwen2.5:7b"


def test_old_behavior_regression_bare_qwen_does_not_cover_7b():
    # Prior bug: _installed_model_names added "qwen2.5" (base) when
    # "qwen2.5:3b" was installed, causing wanted "qwen2.5:7b" to be
    # considered present. Guard that.
    s = _installed_model_names(_report(["qwen2.5:3b"]))
    assert "qwen2.5:7b" not in s
    assert "qwen2.5" not in s     # bare base no longer leaks
