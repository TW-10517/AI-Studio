"""File validation + extraction helpers for the dev agents."""
from ai_studio.agents.all import _extract_code, _validate_file, _STOCK_STORE_JS


def test_extract_from_code_fence():
    txt = "sure thing:\n```html\n<html><body>hi</body></html>\n```\nenjoy"
    assert _extract_code(txt).startswith("<html>")

def test_extract_prefers_language():
    txt = "```json\n{\"a\":1}\n```\n```html\n<html></html>\n```"
    assert _extract_code(txt, prefer_lang="html").startswith("<html")

def test_no_fence_returns_stripped():
    assert _extract_code("  <html></html>  ") == "<html></html>"

def test_validate_json_ok():
    assert _validate_file("data/seed.json", '[{"id":1}]') is None

def test_validate_json_bad():
    assert "JSON" in _validate_file("data/seed.json", "{nope")

def test_validate_html_missing_tags():
    assert "HTML" in _validate_file("index.html", "<body>hi</body>")

def test_validate_html_ok():
    assert _validate_file("index.html",
        "<!doctype html><html><body>hi</body></html>") is None

def test_validate_js_balanced():
    assert _validate_file("js/store.js", _STOCK_STORE_JS) is None

def test_validate_js_unbalanced():
    assert "brace" in _validate_file("js/store.js", "function a(){ var b = {") or ""

def test_validate_empty():
    assert "empty" in _validate_file("index.html", "   ")
