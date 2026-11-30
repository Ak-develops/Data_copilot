"""Baseline Direct Code Generation Agent (for comparison).

This implements a simple LLM-based system WITHOUT interface library:
- Generates fresh Python code for every query
- No interface reuse
- No semantic retrieval
- No parameter inheritance

Used as baseline to measure the advantage of the interface-based approach.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from openai import OpenAI

from config import settings
from logger import get_logger, truncate_payload
from model.agent import BaseLLMAgent, GROQ_BASE_URL
from model.tools import _load_data, get_dataset_schema, get_ticker_mapping, sandbox_dataset_read_csv

logger = get_logger(__name__)


class BaselineAgent(BaseLLMAgent):
    """Direct code generation without interface library (baseline for comparison)."""

    def __init__(self) -> None:
        api_key = settings.groq_api_key
        if not api_key:
            raise ValueError("GROQ_API_KEY not set in .env")
        client = OpenAI(api_key=api_key, base_url=GROQ_BASE_URL)
        super().__init__(client=client, model=settings.groq_model)

    def _extract_code_from_response(self, content: str) -> str:
        """Parse generated code from JSON, with complete fenced-Python fallback."""
        try:
            spec = self._parse_json_response(content)
        except (json.JSONDecodeError, ValueError):
            if self._last_finish_reason != "length":
                code_match = re.search(r"```python\s*\n([\s\S]*?)```", content)
                if code_match:
                    candidate = code_match.group(1).strip()
                    if candidate:
                        try:
                            compile(candidate, "<generated>", "exec")
                            logger.warning(
                                "BaselineAgent: JSON parse failed; recovered Python code from fenced block"
                            )
                            return candidate
                        except SyntaxError:
                            pass
            raise

        if not isinstance(spec, dict):
            raise ValueError("LLM JSON response must be an object")
        code = spec.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("LLM JSON response missing non-empty 'code' field")
        return code

    def process_query(self, query: str) -> dict[str, Any]:
        """Generate and execute fresh code for every query."""
        start = time.perf_counter()

        schema = get_dataset_schema()
        ticker_mapping = get_ticker_mapping()

        # Generate code from scratch every time
        system = f"""You are a Python data analyst. Generate complete Python code to answer the user's query.

{schema}

TICKER MAPPING:
{ticker_mapping}

CRITICAL RULES:
- You MUST use df = _load_data() to get the dataset (it's already available in the environment)
- DO NOT hardcode any file paths - use _load_data() only
- Keep code concise and self-contained
- For charts: save to str(settings.charts_dir / "filename.png"), call plt.close(fig), include "chart_path" (string) in result
- Return a dict as 'result' variable
- Handle errors gracefully

OUTPUT — respond with ONLY a raw JSON object (absolutely no markdown fences, no ```json, no prose):
{{
  "code": "df = _load_data()\\n# analysis here\\nresult = {{'value': 123}}",
  "description": "what this code does"
}}

CRITICAL: Your ENTIRE response must be valid JSON — no markdown fences, no explanations."""

        total_token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        gen_start = time.perf_counter()
        max_tokens = 4096
        retry_hint: str | None = None
        code: str | None = None
        last_error: Exception | None = None

        for attempt in range(3):
            if attempt > 0:
                backoff_seconds = 2 ** (attempt - 1)
                logger.info(
                    "BaselineAgent: waiting %.1fs before retry (attempt %d/3)",
                    backoff_seconds, attempt + 1,
                )
                time.sleep(backoff_seconds)

            user_msg = f"Query: {query}" if not retry_hint else f"Query: {query}\n\n{retry_hint}"
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": user_msg},
            ]
            logger.info(
                "BaselineAgent generation attempt %d/3 | max_tokens=%d | query=%s",
                attempt + 1, max_tokens, truncate_payload(query, 200),
            )
            try:
                content, token_usage = self._llm(
                    messages,
                    temperature=0.1 + attempt * 0.05,
                    max_tokens=max_tokens,
                    json_mode=True,
                )
                for key in total_token_usage:
                    total_token_usage[key] += token_usage.get(key, 0)

                code = self._extract_code_from_response(content)
                break
            except Exception as e:
                last_error = e
                error_msg = f"{type(e).__name__}: {str(e)[-200:]}"
                logger.warning("BaselineAgent attempt %d/3 failed: %s", attempt + 1, error_msg)
                if self._last_finish_reason == "length":
                    max_tokens = min(max_tokens * 2, 8192)
                    retry_hint = (
                        "Previous response was truncated before completing the JSON object. "
                        "Write concise Python code and respond with ONLY a complete, valid JSON object."
                    )
                else:
                    retry_hint = (
                        f"Previous attempt failed ({error_msg}). "
                        'Respond with ONLY a valid raw JSON object: {"code": "...", "description": "..."} '
                        "with properly escaped newlines (\\n) and quotes."
                    )

        gen_time = (time.perf_counter() - gen_start) * 1000

        if code is None:
            latency_ms = (time.perf_counter() - start) * 1000
            error_msg = (
                f"{type(last_error).__name__}: {str(last_error)[-200:]}"
                if last_error is not None
                else "Unknown error"
            )
            logger.error("Baseline agent failed: %s", error_msg)
            return {
                "answer": f"⚠️ Code generation failed: {error_msg}",
                "result": None,
                "error": error_msg,
                "has_error": True,
                "latency_ms": latency_ms,
                "generation_time_ms": gen_time,
                "execution_time_ms": 0,
                "token_usage": total_token_usage,
                "chart_path": None,
            }

        # Execute code
        exec_start = time.perf_counter()
        result = self._execute_code(code)
        exec_time = (time.perf_counter() - exec_start) * 1000

        error = result.get("error")
        output = result.get("result") or {}
        raw_chart_path = output.get("chart_path") if isinstance(output, dict) else None
        chart_path = str(raw_chart_path) if raw_chart_path is not None else None

        latency_ms = (time.perf_counter() - start) * 1000

        # Synthesize answer
        if error:
            answer = f"⚠️ Execution error: {error}"
        else:
            answer = f"Generated and executed fresh code. Result: {json.dumps(output, default=str)}"

        return {
            "answer": answer,
            "result": output,
            "error": error,
            "has_error": bool(error),
            "latency_ms": latency_ms,
            "generation_time_ms": gen_time,
            "execution_time_ms": exec_time,
            "token_usage": total_token_usage,
            "chart_path": chart_path,
        }

    def _execute_code(self, code: str) -> dict[str, Any]:
        """Execute generated code in a sandboxed environment."""
        try:
            namespace: dict[str, Any] = {
                "pd": pd,
                "np": np,
                "plt": plt,
                "matplotlib": matplotlib,
                "Path": Path,
                "settings": settings,
                "_load_data": _load_data,
                "logger": logger,
                "__builtins__": __builtins__,
            }
            
            with sandbox_dataset_read_csv():
                exec(compile(code, "<generated>", "exec"), namespace)
            
            # Look for 'result' variable in namespace
            if "result" in namespace:
                result = namespace["result"]
                if isinstance(result, dict):
                    return {"result": result, "error": None}
                else:
                    return {"result": {"value": result}, "error": None}
            else:
                return {"result": {}, "error": None}
                
        except Exception as e:
            return {"result": None, "error": f"{type(e).__name__}: {str(e)[-200:]}"}


# Singleton
baseline_agent = BaselineAgent()
