"""Unit tests for DAGPlanner prompt, normalization, validation, and debug logging."""

from __future__ import annotations

import json
import logging
from unittest.mock import patch

import pytest

from model.dag_planner import DAGPlanner
from model.dag_executor import DAGExecutor


def _make_planner() -> DAGPlanner:
    with patch("model.dag_planner.OpenAI"):
        return DAGPlanner()


def test_normalizes_mixed_step_id_formats_and_validates():
    """Reproduces the 'Step 2 depends on non-existent step step1' bug and verifies fix."""
    planner = _make_planner()
    raw_dag = json.dumps({
        "use_dag": True,
        "steps": [
            {
                "id": 1,
                "interface": "find_best_performing_stock",
                "args": {"tickers": ["TCS.NS", "INFY.NS"], "start_date": "2024-01-01", "end_date": "2024-12-31"},
                "depends_on": [],
                "description": "Find best stock",
            },
            {
                "id": 2,
                "interface": "plot_stock_trend",
                "args": {"ticker": "$step_1.best_performer", "start_date": "2024-01-01", "end_date": "2024-12-31"},
                "depends_on": ["step1"],
                "description": "Plot winning stock",
            },
            {
                "id": "Step 3",
                "interface": "get_stock_statistics",
                "args": {"ticker": "$Step 1.best_performer"},
                "depends_on": ["step_1", "Step 2", "step2"],
                "description": "Get stats",
            },
        ],
    })

    with patch.object(planner, "_llm", return_value=(raw_dag, {"total_tokens": 42})):
        dag = planner.generate_dag(
            "Find best performing IT stock in 2024, then plot its trend and show statistics",
            [{"name": "find_best_performing_stock", "description": "Find best stock"}],
        )

    assert dag["use_dag"] is True
    assert [s["id"] for s in dag["steps"]] == [1, 2, 3]
    assert dag["steps"][1]["depends_on"] == [1]
    assert dag["steps"][2]["depends_on"] == [1, 2]
    assert dag["steps"][1]["args"]["ticker"] == "$step1.best_performer"
    assert dag["steps"][2]["args"]["ticker"] == "$step1.best_performer"


def test_normalizes_custom_non_numeric_step_ids():
    planner = _make_planner()
    raw_dag = json.dumps({
        "use_dag": True,
        "steps": [
            {
                "id": "fetch_best",
                "interface": "find_best_performing_stock",
                "args": {"tickers": ["TCS.NS", "INFY.NS"]},
                "depends_on": [],
                "description": "Find best stock",
            },
            {
                "id": "plot_winner",
                "interface": "plot_stock_trend",
                "args": {"ticker": "$fetch_best.best_performer"},
                "depends_on": "fetch_best",
                "description": "Plot best stock",
            },
        ],
    })

    with patch.object(planner, "_llm", return_value=(raw_dag, {"total_tokens": 25})):
        dag = planner.generate_dag("Find best stock and plot it", [])

    assert dag["use_dag"] is True
    assert dag["steps"][0]["id"] == 1
    assert dag["steps"][1]["id"] == 2
    assert dag["steps"][1]["depends_on"] == [1]
    assert dag["steps"][1]["args"]["ticker"] == "$step1.best_performer"


def test_validation_failure_logs_raw_dag_json_at_debug_level(caplog):
    planner = _make_planner()
    raw_dag = json.dumps({
        "use_dag": True,
        "steps": [
            {
                "id": 1,
                "interface": "get_current_price",
                "args": {"ticker": "TCS.NS"},
                "depends_on": [],
                "description": "Get price",
            },
            {
                "id": 2,
                "interface": "plot_stock_trend",
                "args": {"ticker": "$step99.ticker"},
                "depends_on": ["step99"],
                "description": "Invalid dependency",
            },
        ],
    })

    with caplog.at_level(logging.DEBUG, logger="model.dag_planner"):
        with patch.object(planner, "_llm", return_value=(raw_dag, {"total_tokens": 30})):
            result = planner.generate_dag("Complex invalid query", [])

    assert result["use_dag"] is False
    assert "non-existent step 99" in result["reason"]
    debug_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any(raw_dag in msg for msg in debug_messages), f"Expected raw DAG JSON in DEBUG logs, got: {debug_messages}"


def test_validate_dag_rejects_cycles_bools_and_duplicates(caplog):
    planner = _make_planner()

    with caplog.at_level(logging.DEBUG, logger="model.dag_planner"):
        with pytest.raises(ValueError, match="circular or forward dependency"):
            planner._validate_dag({
                "use_dag": True,
                "steps": [
                    {"id": 1, "interface": "a", "args": {}, "depends_on": [2], "description": "s1"},
                    {"id": 2, "interface": "b", "args": {}, "depends_on": [], "description": "s2"},
                ],
            })
        assert any(r.levelno == logging.DEBUG for r in caplog.records)

    with pytest.raises(ValueError, match="positive integer"):
        planner._validate_dag({
            "use_dag": True,
            "steps": [
                {"id": True, "interface": "a", "args": {}, "depends_on": [], "description": "s1"},
            ],
        })

    with pytest.raises(ValueError, match="Duplicate step id"):
        planner._validate_dag({
            "use_dag": True,
            "steps": [
                {"id": 1, "interface": "a", "args": {}, "depends_on": [], "description": "s1"},
                {"id": 1, "interface": "b", "args": {}, "depends_on": [], "description": "s2"},
            ],
        })


def test_prompt_includes_strict_step_id_schema_and_two_step_example():
    planner = _make_planner()
    captured_messages = []

    def fake_llm(messages, temperature=0.1, max_tokens=1500):
        captured_messages.extend(messages)
        return json.dumps({"use_dag": False, "reason": "ok"}), {"total_tokens": 10}

    with patch.object(planner, "_llm", side_effect=fake_llm):
        planner.generate_dag("Compare TCS and INFY then plot", [{"name": "get_current_price", "description": "Get price"}])

    system_prompt = captured_messages[0]["content"]
    assert '"id": 1' in system_prompt
    assert '"id": 2' in system_prompt
    assert '"depends_on": [1]' in system_prompt
    assert "sequential integer" in system_prompt.lower()


def test_normalized_dag_executes_through_dag_executor(monkeypatch):
    """Confirm normalized step1/'step_1' DAG passes validation and runs in DAGExecutor."""
    from model.tools import interface_library

    monkeypatch.setattr(interface_library, "_save_registry", lambda: None)
    planner = _make_planner()
    raw_dag = json.dumps({
        "use_dag": True,
        "steps": [
            {
                "id": "step_1",
                "interface": "find_best_performing_stock",
                "args": {"tickers": ["TCS.NS", "INFY.NS", "WIPRO.NS"], "start_date": "2024-01-01", "end_date": "2024-12-31"},
                "depends_on": [],
                "description": "Find best IT stock",
            },
            {
                "id": "Step 2",
                "interface": "get_yearly_high_low",
                "args": {"ticker": "$step_1.best_performer", "year": 2024},
                "depends_on": ["step1"],
                "description": "Get high/low for winning stock",
            },
        ],
    })

    with patch.object(planner, "_llm", return_value=(raw_dag, {"total_tokens": 50})):
        dag = planner.generate_dag("Find best IT stock in 2024 and get its yearly high low", [])

    assert dag["use_dag"] is True
    with patch("model.dag_executor.Agent"):
        executor = DAGExecutor()
        exec_result = executor.execute_dag(dag, "Find best IT stock in 2024 and get its yearly high low")

    assert exec_result["success"] is True, exec_result
    assert exec_result["steps_executed"] == 2
    best_ticker = exec_result["steps_results"][1]["best_performer"]
    assert exec_result["steps_results"][2]["ticker"] == best_ticker
