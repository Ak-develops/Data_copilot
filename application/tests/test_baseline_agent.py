"""Unit tests for BaselineAgent JSON parsing, json_mode, truncation retry, and code execution."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from baseline_agent import BaselineAgent
from model.agent import Agent


def _make_baseline(model: str = "openai/gpt-oss-20b") -> BaselineAgent:
    with patch("baseline_agent.OpenAI"), patch("baseline_agent.settings.groq_model", model):
        return BaselineAgent()


def _resp(content: str | None, finish_reason: str = "stop", prompt_tokens: int = 100,
          completion_tokens: int = 200, reasoning_content: str | None = None):
    msg = SimpleNamespace(content=content, reasoning_content=reasoning_content)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason=finish_reason)],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def test_baseline_retries_after_length_truncation_and_bumps_max_tokens():
    agent = _make_baseline()
    calls = []

    truncated_json = '{\n  "code": "df = _load_data()\\n# cut off mid-string'
    valid_json = json.dumps({
        "code": (
            "df = _load_data()\n"
            "tcs = df[df['Ticker'] == 'TCS.NS']\n"
            "result = {'rows': int(len(tcs)), 'chart_path': Path('static/charts/test.png')}"
        ),
        "description": "Count TCS rows",
    })

    def fake_create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _resp(truncated_json, finish_reason="length", prompt_tokens=500, completion_tokens=4096)
        return _resp(valid_json, finish_reason="stop", prompt_tokens=520, completion_tokens=180)

    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

    with patch("baseline_agent.time.sleep") as mock_sleep:
        res = agent.process_query("compare 1 year rolling return of tcs and wipro")

    assert res["has_error"] is False, res
    assert res["result"]["rows"] > 0
    assert isinstance(res["chart_path"], str)
    assert calls[0]["max_tokens"] == 4096
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert calls[1]["max_tokens"] == 8192
    assert res["token_usage"]["total_tokens"] == (500 + 4096 + 520 + 180)
    mock_sleep.assert_called_once_with(1)


def test_baseline_handles_prose_fences_inner_backticks_and_think_tags():
    agent = _make_baseline()
    payload = {
        "code": (
            "df = _load_data()\n"
            '"""Helper note with ```fences``` and {braces}."""\n'
            "result = {'tickers': int(df['Ticker'].nunique())}\n"
        ),
        "description": "Count unique tickers",
    }
    raw = (
        "<think>Thinking about {steps}</think>\n"
        "Here is the code:\n```json\n"
        + json.dumps(payload)
        + "\n```\nDone!"
    )

    agent.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: _resp(raw)))
    )

    res = agent.process_query("how many tickers")
    assert res["has_error"] is False, res
    assert res["result"]["tickers"] == 19


def test_baseline_handles_unescaped_newlines_in_json_code_string():
    agent = _make_baseline()
    raw = '{\n  "code": "df = _load_data()\nresult = {\'rows\': int(len(df))}",\n  "description": "rows"\n}'

    agent.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: _resp(raw)))
    )

    res = agent.process_query("row count")
    assert res["has_error"] is False, res
    assert res["result"]["rows"] > 0


def test_baseline_recovers_fenced_python_when_json_mode_unsupported():
    agent = _make_baseline(model="gemma-2-9b-it")
    raw = "Sure, here is the script:\n```python\ndf = _load_data()\nresult = {'ok': True}\n```"
    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        return _resp(raw)

    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

    res = agent.process_query("dummy")
    assert res["has_error"] is False, res
    assert res["result"] == {"ok": True}
    assert "response_format" not in calls[0]


def test_baseline_handles_none_content_and_reports_tokens_when_all_attempts_fail():
    agent = _make_baseline()
    broken_json = '{\n  "code": "df = _load_data()'

    responses = [
        _resp(None, finish_reason="stop", prompt_tokens=10, completion_tokens=20, reasoning_content=broken_json),
        _resp(broken_json, finish_reason="stop", prompt_tokens=15, completion_tokens=25),
        _resp(broken_json, finish_reason="stop", prompt_tokens=20, completion_tokens=30),
    ]

    agent.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: responses.pop(0)))
    )

    with patch("baseline_agent.time.sleep") as mock_sleep:
        res = agent.process_query("broken query")

    assert res["has_error"] is True
    assert res["answer"].startswith("⚠️ Code generation failed: JSONDecodeError: Unterminated string")
    assert res["token_usage"]["total_tokens"] == (10 + 20 + 15 + 25 + 20 + 30)
    assert mock_sleep.call_count == 2


def test_agent_parse_json_still_rejects_unterminated_string():
    with pytest.raises(json.JSONDecodeError, match="Unterminated string"):
        Agent._parse_json_response('{\n  "code": "unterminated')


def test_api_chat_baseline_endpoint_returns_valid_chat_response(monkeypatch):
    import sys
    from fastapi.testclient import TestClient
    import baseline_agent as ba_mod

    raw_json = json.dumps({
        "code": (
            "df = _load_data()\n"
            "result = {'rows': int(len(df)), 'chart_path': Path('static/charts/dummy.png')}"
        ),
        "description": "Count rows",
    })

    had_main = "main" in sys.modules
    if not had_main:
        monkeypatch.setitem(
            sys.modules,
            "services.agent_service",
            SimpleNamespace(agent_service=SimpleNamespace()),
        )
    monkeypatch.setattr(
        ba_mod.baseline_agent,
        "client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: _resp(raw_json)))
        ),
    )
    try:
        from main import app

        client = TestClient(app)
        resp = client.post("/api/chat/baseline", json={"query": "compare 1 year rollin return of tcs and wipro"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["chart_path"] == str(Path("static/charts/dummy.png"))
        assert data["token_usage"] == 300
        assert "Generated and executed fresh code" in data["answer"]
    finally:
        if not had_main:
            sys.modules.pop("main", None)
