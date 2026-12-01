"""Unit tests for the JSON-tolerant parser inside OllamaAdapter."""
from ai_studio.llm.ollama_adapter import _try_parse_json


def test_plain_json():
    assert _try_parse_json('{"a": 1}') == {"a": 1}


def test_fenced_json():
    txt = "```json\n{\"a\": 1}\n```"
    assert _try_parse_json(txt) == {"a": 1}


def test_prose_wrapped_json():
    txt = "Sure! Here you go:\n{\"a\": 1, \"b\": [2,3]}\nhope that helps."
    assert _try_parse_json(txt) == {"a": 1, "b": [2, 3]}


def test_garbage_returns_none():
    assert _try_parse_json("just a sentence") is None


def test_non_object_json_returns_none():
    assert _try_parse_json("[1, 2, 3]") is None
