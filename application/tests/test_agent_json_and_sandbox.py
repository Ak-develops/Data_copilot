"""Unit tests for Agent JSON parsing/mode fallback, retry backoff, and pd.read_csv path safeguard."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from model.agent import Agent
from model.executor import Executor
from model.tools import DATA_FILE_PATH, interface_library


def _make_agent(model: str = "openai/gpt-oss-20b") -> Agent:
    with patch("model.agent.OpenAI"), patch("model.agent.settings.groq_model", model):
        return Agent()


def test_parse_json_response_logs_raw_truncated_500_at_debug_and_handles_code_backticks(caplog):
    payload = {
        "name": "compare_avg_close",
        "description": "Compare average closing prices",
        "code": 'def compare_avg_close():\n    """Doc with ```fences``` inside."""\n    return {"ok": True}',
        "args": {},
    }
    raw = "Here is the JSON:\n```json\n" + json.dumps(payload) + "\n```\nThanks!" + ("x" * 600)

    with caplog.at_level(logging.DEBUG, logger="model.agent"):
        parsed = Agent._parse_json_response(raw)

    assert parsed["name"] == "compare_avg_close"
    debug_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any(raw[:500] in msg and raw[:505] not in msg for msg in debug_msgs)


def test_parse_json_response_rejects_empty_and_keeps_truncated_for_logging(caplog):
    with pytest.raises(ValueError, match="empty"):
        Agent._parse_json_response("   \n  ")

    truncated = '{"name": "fn", "code": "def f():'
    with caplog.at_level(logging.DEBUG, logger="model.agent"):
        with pytest.raises(json.JSONDecodeError):
            Agent._parse_json_response(truncated)

    assert any(truncated in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)


def test_generate_interface_enforces_json_mode_with_fallback_and_backoff():
    agent = _make_agent()
    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        if "response_format" in kwargs and len(calls) == 1:
            raise Exception("400 BadRequestError: response_format is not supported for this model")
        if len(calls) == 2:
            # Simulate malformed/invalid attempt to trigger retry backoff
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="not json"), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )
        valid_spec = {
            "name": "test_dummy_fn",
            "description": "Dummy function",
            "code": "def test_dummy_fn():\n    return {'ok': True}",
            "args": {},
            "test_args": {},
        }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(valid_spec)), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=30, total_tokens=50),
        )

    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

    with patch("model.agent.time.sleep") as mock_sleep:
        res = agent.generate_interface("dummy query")

    assert res["success"] is True
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert calls[0]["max_tokens"] == 4096
    assert "response_format" not in calls[1]
    mock_sleep.assert_called_once_with(1)


def test_test_function_and_executor_resolve_bare_indian_stocks_csv(tmp_path, monkeypatch):
    agent = _make_agent()
    monkeypatch.chdir(tmp_path)  # Ensure 'indian_stocks.csv' does not exist in cwd

    code = (
        "def avg_close_via_read_csv(ticker: str):\n"
        "    import pandas as pd\n"
        "    df = pd.read_csv('indian_stocks.csv')\n"
        "    sub = df[df['Ticker'] == ticker]\n"
        "    return {'ticker': ticker, 'avg_close': float(sub['Close'].mean())}\n"
    )
    test_res = agent._test_function("avg_close_via_read_csv", code, {"ticker": "RELIANCE.NS"})
    assert test_res["success"] is True, test_res
    assert test_res["result"]["avg_close"] > 0

    # Also verify runtime execution via Executor and verify pd.read_csv is restored outside sandbox
    monkeypatch.setattr(interface_library, "_save_registry", lambda: None)
    interface_library._compile_and_register(
        "avg_close_via_read_csv",
        code,
        {"description": "test", "test_query": "test", "call_count": 0},
    )
    try:
        exec_res = Executor().execute("avg_close_via_read_csv", {"ticker": "INFY.NS"})
        assert exec_res["error"] is None
        assert exec_res["result"]["avg_close"] > 0
    finally:
        interface_library._registry.pop("avg_close_via_read_csv", None)
        interface_library._functions.pop("avg_close_via_read_csv", None)

    # Confirm non-dataset missing CSV still raises FileNotFoundError and DATA_FILE_PATH exists
    assert DATA_FILE_PATH.exists()
    with pytest.raises(FileNotFoundError):
        pd.read_csv("indian_stocks.csv")
