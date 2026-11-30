"""Agent orchestrator — LLM-based interface selection AND generation.

Two modes:
1. REUSE — query matches an existing interface → extract args and call it
2. CREATE — no match → LLM writes a new Python function, auto-tests it,
            adds it to the Interface Library, then executes it

This implements the full Phase 1 + Phase 2 loop from the research paper.
"""

from __future__ import annotations

import json
import re
import time
import traceback
from typing import Any

from openai import OpenAI

from config import settings
from logger import get_logger, sanitize_args, truncate_payload
from model.tools import interface_library, get_dataset_schema, get_ticker_mapping

logger = get_logger(__name__)
GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class BaseLLMAgent:
    """Shared Groq chat client with JSON-mode fallback, thinking-model handling, and JSON parsing."""

    # Models whose thinking tokens land in reasoning_content / <think> tags
    # and therefore need reasoning_format="hidden" for JSON mode to work.
    _THINKING_MODEL_PREFIXES = ("qwen3", "qwen/qwen3", "deepseek-r1", "deepseek/r1")
    _UNSUPPORTED_JSON_MODE_PREFIXES = ("gemma-", "whisper")

    def __init__(self, client: Any = None, model: str | None = None) -> None:
        if client is None:
            api_key = settings.groq_api_key
            if not api_key:
                logger.error("%s initialization failed: GROQ_API_KEY not set", type(self).__name__)
                raise ValueError("GROQ_API_KEY not set in .env")
            client = OpenAI(api_key=api_key, base_url=GROQ_BASE_URL)
        self.client = client
        self.model = model or settings.groq_model
        self._json_mode_rejected = False
        self._last_finish_reason: str | None = None
        logger.info("%s initialized | model=%s | base_url=%s", type(self).__name__, self.model, GROQ_BASE_URL)

    def _is_thinking_model(self) -> bool:
        m = self.model.lower()
        return any(m.startswith(p) for p in self._THINKING_MODEL_PREFIXES)

    def _supports_json_mode(self) -> bool:
        if getattr(self, "_json_mode_rejected", False):
            return False
        m = self.model.lower()
        return not any(m.startswith(p) for p in self._UNSUPPORTED_JSON_MODE_PREFIXES)

    def _llm(self, messages: list[dict], temperature: float = 0.1,
             max_tokens: int = 1000,
             json_mode: bool = False) -> tuple[str, dict[str, int]]:
        """Call the LLM and return the response content + token usage.

        For Groq thinking models (Qwen3, DeepSeek-R1) the chain-of-thought
        occupies reasoning_content and content can be empty when
        response_format=json_object is used without reasoning_format=hidden.
        We always pass reasoning_format=hidden for those models so the
        thinking tokens are suppressed and the final answer lands in content.
        """
        self._last_finish_reason = None
        extra: dict[str, Any] = {"tool_choice": "none"}
        if self._is_thinking_model():
            # Suppress chain-of-thought; Groq will put the answer in content.
            extra["reasoning_format"] = "hidden"

        kwargs: dict[str, Any] = dict(
            model=self.model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra,
        )
        if json_mode and self._supports_json_mode():
            kwargs["response_format"] = {"type": "json_object"}

        logger.debug(
            "_llm call start | model=%s | messages=%d | temp=%.2f | max_tokens=%d | json_mode=%s",
            self.model,
            len(messages),
            temperature,
            max_tokens,
            "response_format" in kwargs,
        )
        llm_start = time.perf_counter()
        try:
            response = self.client.chat.completions.create(**kwargs)
        except Exception as exc:
            err_lower = str(exc).lower()
            if "response_format" in kwargs and any(
                hint in err_lower
                for hint in ("response_format", "json_object", "json_validate_failed")
            ):
                logger.warning(
                    "_llm: model=%s rejected response_format=json_object (%s); retrying without response_format",
                    self.model,
                    str(exc)[:200],
                )
                if "json_validate_failed" not in err_lower:
                    self._json_mode_rejected = True
                kwargs.pop("response_format", None)
                try:
                    response = self.client.chat.completions.create(**kwargs)
                except Exception:
                    llm_ms = (time.perf_counter() - llm_start) * 1000
                    logger.exception("_llm call failed | model=%s | duration=%.1fms", self.model, llm_ms)
                    raise
            else:
                llm_ms = (time.perf_counter() - llm_start) * 1000
                logger.exception("_llm call failed | model=%s | duration=%.1fms", self.model, llm_ms)
                raise

        llm_ms = (time.perf_counter() - llm_start) * 1000
        usage = getattr(response, "usage", None)
        token_usage = {
            "prompt_tokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
            "completion_tokens": getattr(usage, "completion_tokens", 0) if usage else 0,
            "total_tokens": getattr(usage, "total_tokens", 0) if usage else 0,
        }
        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        self._last_finish_reason = finish_reason

        logger.info(
            "_llm call end | model=%s | duration=%.1fms | tokens=%d (prompt=%d, completion=%d) | finish_reason=%s",
            self.model,
            llm_ms,
            token_usage["total_tokens"],
            token_usage["prompt_tokens"],
            token_usage["completion_tokens"],
            finish_reason,
        )

        # Primary content field
        raw_content = choice.message.content or ""

        # Fallback: some provider builds / older SDK versions surface the
        # answer inside reasoning_content/reasoning when hidden mode isn't honoured.
        if not raw_content.strip():
            reasoning = (
                getattr(choice.message, "reasoning_content", None)
                or getattr(choice.message, "reasoning", None)
                or ""
            )
            if reasoning.strip():
                logger.warning(
                    "_llm: content was empty; falling back to reasoning_content "
                    "(model=%s, finish_reason=%s). "
                    "Consider switching to a non-thinking model or setting "
                    "reasoning_format=hidden explicitly.",
                    self.model, finish_reason,
                )
                raw_content = reasoning

        # Log early so we can inspect exactly what Groq returned
        logger.debug(
            "_llm raw response (model=%s, finish_reason=%s, json_mode=%s): %s",
            self.model, finish_reason, json_mode, raw_content[:500],
        )

        if finish_reason == "length":
            logger.warning(
                "_llm: finish_reason=length — response was truncated! "
                "Increase max_tokens (current=%d).", max_tokens
            )

        return raw_content.strip(), token_usage

    # ── JSON parsing ───────────────────────────────────────────────

    @staticmethod
    def _parse_json_response(raw: str) -> dict[str, Any]:
        """
        Robust JSON parser that handles:
        - Empty / None content → raises ValueError with a clear message.
        - Leading <think>...</think> blocks.
        - Markdown code fences (```json ... ``` or ``` ... ```).
        - Leading / trailing prose around the outermost { ... } block.
        - Literal control characters inside strings (fallback with strict=False).
        Logs the raw content and strips it before calling json.loads().
        """
        if not raw or not raw.strip():
            logger.error("_parse_json_response: received empty/None content from LLM")
            raise ValueError("LLM returned empty content — cannot parse JSON.")

        cleaned = re.sub(r"^\s*<think>[\s\S]*?</think>\s*", "", raw.strip())

        # Strip Markdown code fences when response isn't already a bare JSON object
        if not cleaned.startswith("{"):
            first_brace = cleaned.find("{")
            fence_open = re.search(r"```(?:json)?\s*", cleaned)
            if fence_open and (first_brace == -1 or fence_open.start() < first_brace):
                cleaned = cleaned[fence_open.end():].strip()
                # If JSON inside the fence is truncated without a closing brace, strip a trailing fence if present
                if cleaned.endswith("```"):
                    cleaned = cleaned[:-3].strip()
                logger.debug("_parse_json_response: stripped markdown fence")

        # Extract outermost { ... } block using a brace-depth walker so that
        # nested braces inside string values (e.g. Python code) are handled
        # correctly and not mistaken for the closing brace of the outer object.
        start = cleaned.find("{")
        if start != -1:
            depth = 0
            in_string = False
            escape_next = False
            end: int | None = None
            for i, ch in enumerate(cleaned[start:], start):
                if escape_next:
                    escape_next = False
                    continue
                if ch == "\\" and in_string:
                    escape_next = True
                    continue
                if ch == '"':
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
            if end is not None:
                extracted = cleaned[start : end + 1]
                if extracted != cleaned:
                    logger.debug(
                        "_parse_json_response: extracted JSON block from prose. "
                        "Leading chars dropped: %d, trailing chars dropped: %d",
                        start, len(cleaned) - (end + 1),
                    )
                cleaned = extracted
            else:
                cleaned = cleaned[start:]

        # Log the raw LLM response (truncated to 500 chars) right before json.loads()
        logger.debug(
            "_parse_json_response: raw LLM response (first 500 chars): %s",
            raw[:500],
        )
        if cleaned != raw:
            logger.debug(
                "_parse_json_response: attempting json.loads on (first 500 chars): %s",
                cleaned[:500],
            )

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            if "Invalid control character" in exc.msg:
                try:
                    return json.loads(cleaned, strict=False)
                except json.JSONDecodeError:
                    pass
            logger.error(
                "_parse_json_response: JSONDecodeError at char %d — %s\n"
                "--- RAW LLM OUTPUT (first 2000 chars) ---\n%s\n--- END RAW OUTPUT ---",
                exc.pos, exc.msg, raw[:2000],
            )
            raise

    # Keep old name as an alias so callers that weren't updated still work.
    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        return BaseLLMAgent._parse_json_response(content)


class Agent(BaseLLMAgent):
    # ── Helpers ────────────────────────────────────────────────────

    @staticmethod
    def _dataset_date_bounds() -> tuple[str, str, int, int]:
        """Return (date_min, date_max, min_year, max_year) from the dataset."""
        try:
            from model.tools import get_dataset_date_range

            date_min, date_max = get_dataset_date_range()
            return date_min, date_max, int(date_min[:4]), int(date_max[:4])
        except Exception:
            return "2022-01-03", "2026-11-26", 2022, 2026

    # ── Step 1: Decide — reuse or create ──────────────────────────

    def decide(
        self,
        query: str,
        candidate: dict[str, str] | None,
        similarity_score: float | None = None,
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """
        Given a query and the best matching existing interface (or None),
        ask the LLM: should we reuse it or create a new one?

        Returns:
            {
              "action": "reuse" | "create",
              "interface_name": str | None,
              "args": dict | None,
            }
        """
        # Extract function signature from the interface code if available
        interface_sig = ""
        if candidate:
            try:
                from model.tools import interface_library
                interface_code = interface_library._registry.get(candidate["name"], {}).get("code", "")
                # Extract first line of function definition
                for line in interface_code.split("\n"):
                    if line.strip().startswith("def "):
                        interface_sig = line.strip()
                        break
            except:
                pass
        
        existing_desc = (
            f"Existing interface: `{candidate['name']}` — {candidate['description']}\n"
            f"Function signature: {interface_sig if interface_sig else 'Unknown - only use ticker parameter'}\n"
            f"Similarity score: {similarity_score:.2f} (1.0 = perfect match, 0.0 = no match)\n\n"
            f"⚠️ CRITICAL: Only pass parameters that exist in the function signature above!"
            if candidate else "No existing interface found."
        )

        date_min, date_max, min_year, max_year = self._dataset_date_bounds()

        system = f"""You decide how to answer stock queries.

DATASET: indian_stocks.csv (Date, Ticker, Open, High, Low, Close, Volume)
DATA AVAILABLE: {date_min} to {date_max} (historical data only; use dates within this range)

CRITICAL TICKER FORMAT:
- All tickers MUST use .NS suffix (NSE stocks)
- "TCS" → "TCS.NS"
- "Infosys" or "INFY" → "INFY.NS"
- "Wipro" → "WIPRO.NS"
- "Reliance" → "RELIANCE.NS"
- "HDFC Bank" or "HDFCBANK" → "HDFCBANK.NS"
- "ICICI Bank" or "ICICIBANK" → "ICICIBANK.NS"
- "ITC" → "ITC.NS"
- "SBI" or "State Bank" → "SBIN.NS"
- "HCL Tech" or "HCL" → "HCLTECH.NS"
- "Asian Paints" → "ASIANPAINT.NS"

{existing_desc}

CRITICAL PARAMETER MATCHING:
- You MUST use ONLY the parameters that the interface accepts
- DO NOT add extra parameters (like 'year' if interface doesn't have it)
- DO NOT rename parameters
- If interface signature doesn't match query needs, choose action=create instead

Example:
- Interface: get_current_price(ticker: str)
- Query: "current price of TCS in 2024"
- CORRECT: action=reuse, args={{"ticker": "TCS.NS"}}  (ignore year, interface doesn't need it)
- WRONG: action=reuse, args={{"ticker": "TCS.NS", "year": 2024}}  (adds non-existent parameter!)

CRITICAL REUSE RULES:
- Score >= 0.35: YOU MUST REUSE (almost identical functionality)
- Score >= 0.25: STRONGLY PREFER reuse unless fundamentally impossible  
- Score >= 0.20: Try to reuse by adapting parameters
- Score < 0.20: Create new only if truly necessary

WHEN TO REUSE:
✓ Different tickers but same operation → REUSE
✓ Different dates but same calculation → REUSE
✓ Different window (50-day vs 200-day MA) but same concept → REUSE
✓ Different number of stocks but same comparison → REUSE
✓ Similar intent (e.g., "current price", "latest price", "price today") → REUSE
✓ Query asks for data the interface can provide → REUSE
✓ "Show chart", "plot", "visualize" + stock → REUSE plot_stock_trend
✓ "Get data", "show data", "stock data" + chart → REUSE plot_stock_trend
✓ ANY query about showing/plotting single stock price → REUSE plot_stock_trend

WHEN TO CREATE:
✗ User wants bar chart but interface only makes line charts
✗ User wants volatility but interface only does returns
✗ Completely different analysis type

CRITICAL YEAR EXTRACTION:
- If query mentions a year between {min_year} and {max_year}, extract that year
- If no year mentioned, use latest available ({max_year})
- NEVER use years outside {min_year}-{max_year} (no data!)

OUTPUT (JSON only):
Reuse: {{"action": "reuse", "interface_name": "<name>", "args": {{"ticker": "TCS.NS", "year": {max_year}}}}}
Create: {{"action": "create", "interface_name": null, "args": null}}

ALWAYS use .NS suffix for tickers and correct year ({min_year}-{max_year})! RESPOND ONLY WITH JSON. NO EXPLANATIONS."""

        messages = [{"role": "system", "content": system}]
        if history:
            for turn in history[-4:]:
                messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": query})

        try:
            logger.debug(
                "decide() routing | candidate=%s | score=%s | query=%s",
                candidate["name"] if candidate else None,
                f"{similarity_score:.3f}" if similarity_score is not None else "N/A",
                truncate_payload(query, 200),
            )
            content, token_usage = self._llm(messages, temperature=0.1)
            result = self._parse_json(content)
            result["token_usage"] = token_usage
            logger.info(
                "decide() result | action=%s | interface=%s | args=%s",
                result.get("action"),
                result.get("interface_name"),
                sanitize_args(result.get("args")),
            )
            return result
        except Exception as e:
            logger.error("decide() failed: %s — falling back to action='create'", e)
            return {"action": "create", "interface_name": None, "args": None, "token_usage": {"total_tokens": 0}}

    # ── Step 2: Generate a new interface ──────────────────────────

    def generate_interface(self, query: str) -> dict[str, Any]:
        """
        Ask the LLM to write a new Python function that answers the query.
        Auto-tests it up to 3 times. Returns the generated interface metadata.

        Returns:
            {
              "success": bool,
              "name": str,
              "code": str,
              "description": str,
              "args": dict,
              "error": str | None,
              "token_usage": dict,
            }
        """
        total_token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        date_min, date_max, min_year, max_year = self._dataset_date_bounds()

        system = f"""You are a Python data analyst. Write a function for the user's stock query.

DATASET: indian_stocks.csv with columns: Date, Ticker, Open, High, Low, Close, Volume
DATA RANGE: {date_min} to {date_max} (historical data only; use dates within this range)

CRITICAL TICKER FORMAT (MUST USE .NS SUFFIX):
"TCS" → "TCS.NS"
"Infosys"/"INFY" → "INFY.NS"
"Wipro" → "WIPRO.NS"
"Reliance" → "RELIANCE.NS"
"HDFC Bank"/"HDFCBANK" → "HDFCBANK.NS"
"ICICI Bank"/"ICICIBANK" → "ICICIBANK.NS"
"ITC" → "ITC.NS"
"SBI"/"State Bank" → "SBIN.NS"
"HCL Tech"/"HCL" → "HCLTECH.NS"
"Asian Paints" → "ASIANPAINT.NS"

RULES:
1. Function name: GENERIC lowercase verb (get_, plot_, compare_, calculate_)
   ❌ BAD: plot_tcs_50day_ma, get_bajaj_finance_range
   ✅ GOOD: plot_moving_average, get_price_range
2. Use PARAMETERS for specificity, NOT function names
   ❌ BAD: def get_tcs_price() - hardcoded company
   ✅ GOOD: def get_current_price(ticker: str) - parameterized
3. Import ALL modules INSIDE the function:
   from config import settings
   import pandas as pd
   import matplotlib.pyplot as plt
4. Load data: df = _load_data()
5. ALWAYS use .NS suffix for ticker parameters
6. ALWAYS use years {min_year}-{max_year} only (default to {max_year})
7. Charts: save to settings.charts_dir/"file.png", call plt.close(fig), return {{"chart_path": ...}}
8. Always return a dict
9. Handle missing tickers with try/except

NAMING EXAMPLES:
Query: "Plot 50-day MA for TCS" → name="plot_moving_average", args={{"ticker":"TCS.NS", "window":50}}
Query: "Bajaj Finance {max_year} range" → name="get_price_range", args={{"ticker":"BAJFINANCE.NS", "weeks":52}}
Query: "Compare TCS vs Infosys" → name="compare_two_stocks", args={{"ticker1":"TCS.NS", "ticker2":"INFY.NS"}}

OUTPUT — respond with ONLY a raw JSON object (absolutely no markdown fences, no ```json, no prose):
{{
  "name": "function_name",
  "description": "brief description",
  "code": "def function_name(...):\\n    import pandas as pd\\n    ...",
  "args": {{"ticker": "TCS.NS", "year": {max_year}}},
  "test_args": {{"ticker": "TCS.NS", "year": {max_year}}}
}}

CRITICAL: Use .NS suffix and year {min_year}-{max_year} in ALL args/test_args.
CRITICAL: Your ENTIRE response must be valid JSON — no markdown fences, no explanations."""

        for attempt in range(3):
            if attempt > 0:
                # Exponential backoff: 1 s, 2 s — reduces Groq 429 rate-limit pressure
                backoff_seconds = 2 ** (attempt - 1)  # attempt 1 → 1 s, attempt 2 → 2 s
                logger.info(
                    "generate_interface: waiting %.1fs before retry (attempt %d/3)",
                    backoff_seconds, attempt + 1,
                )
                time.sleep(backoff_seconds)

            logger.info("generate_interface attempt %d/3 | query=%s", attempt + 1, truncate_payload(query, 200))
            try:
                content, token_usage = self._llm(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": f"Query: {query}"},
                    ],
                    temperature=0.1 + attempt * 0.05,  # Lower temperature for more deterministic code
                    max_tokens=4096,
                    json_mode=True,
                )

                # Accumulate token usage
                total_token_usage["prompt_tokens"] += token_usage.get("prompt_tokens", 0)
                total_token_usage["completion_tokens"] += token_usage.get("completion_tokens", 0)
                total_token_usage["total_tokens"] += token_usage.get("total_tokens", 0)

                spec = self._parse_json_response(content)
                name = spec["name"]
                code = spec["code"]
                description = spec["description"]
                args = spec["args"]
                test_args = spec.get("test_args", args)

                # ── Compiler Feedback Loop: auto-test ─────────────
                test_result = self._test_function(name, code, test_args)
                if test_result["success"]:
                    logger.info("Generated interface '%s' passed tests (attempt %d)",
                                name, attempt + 1)
                    return {
                        "success": True,
                        "name": name,
                        "code": code,
                        "description": description,
                        "args": args,
                        "error": None,
                        "token_usage": total_token_usage,
                    }
                else:
                    error_msg = test_result["error"]
                    logger.warning(
                        "Interface '%s' failed test (attempt %d): %s",
                        name, attempt + 1, error_msg
                    )
                    # Feed error back to LLM for self-correction (limit to 200 chars to avoid token explosion)
                    short_error = error_msg[:200] if len(error_msg) > 200 else error_msg
                    system += f"\n\nPrevious attempt FAILED with: {short_error}\nFix this bug. Check imports and JSON syntax."

            except Exception as e:
                error_msg = f"{type(e).__name__}: {str(e)[-200:]}"
                logger.error("generate_interface attempt %d failed: %s", attempt + 1, error_msg)

        return {
            "success": False,
            "name": None,
            "code": None,
            "description": None,
            "args": None,
            "error": "Failed to generate a working interface after 3 attempts",
            "token_usage": total_token_usage,
        }

    def _test_function(self, name: str, code: str, test_args: dict) -> dict[str, Any]:
        """Compile and run the function with test args to verify it works."""
        try:
            import matplotlib
            import matplotlib.pyplot as plt
            import pandas as pd
            import numpy as np
            from pathlib import Path
            from config import settings
            from model.tools import _load_data, sandbox_dataset_read_csv

            namespace: dict[str, Any] = {
                "pd": pd, "np": np, "plt": plt, "matplotlib": matplotlib,
                "Path": Path, "settings": settings,
                "_load_data": _load_data,
                "logger": logger,
                "__builtins__": __builtins__,
            }
            with sandbox_dataset_read_csv():
                exec(compile(code, f"<test:{name}>", "exec"), namespace)
                if name not in namespace:
                    return {"success": False, "error": f"Function '{name}' not defined"}
                result = namespace[name](**test_args)
            if not isinstance(result, dict):
                return {"success": False, "error": "Function must return a dict"}
            if "error" in result and result["error"]:
                return {"success": False, "error": result["error"]}
            return {"success": True, "result": result}
        except Exception as e:
            error_msg = f"{type(e).__name__}: {e}"
            # Only return last 500 chars of traceback to avoid overwhelming the LLM
            return {"success": False, "error": error_msg[-500:]}

    # ── Step 3: Synthesize natural language answer ─────────────────

    def synthesize_answer(
        self,
        query: str,
        interface_name: str | None,
        args: dict | None,
        result: dict,
        is_new: bool = False,
    ) -> tuple[str, dict[str, int]]:
        """Generate a concise natural-language summary of the tool result. Returns (answer, token_usage)."""
        if "error" in result and result.get("error"):
            return f"⚠️ {result['error']}", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        new_note = " (newly created interface)" if is_new else ""
        
        # Truncate large results to avoid 413 errors
        result_str = json.dumps(result, indent=2, default=str)
        if len(result_str) > 1000:
            # Keep only keys and first 500 chars of result
            truncated_result = {k: str(v)[:100] + "..." if len(str(v)) > 100 else v 
                               for k, v in list(result.items())[:5]}
            result_str = json.dumps(truncated_result, indent=2, default=str)
        
        system = """You are a stock analysis assistant. Summarize the tool result clearly and concisely.
- Use bullet points for structured data
- Include specific numbers (prices, percentages)
- Keep it under 6 lines
- Be direct and factual"""

        user_content = (
            f"Query: {query}\n"
            f"Interface used: {interface_name}{new_note}\n"
            f"Args: {json.dumps(args, default=str)[:200]}\n"
            f"Result: {result_str}"
        )
        try:
            content, token_usage = self._llm(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.3,
                max_tokens=500,
            )
            return content, token_usage
        except Exception as e:
            logger.error("synthesize_answer failed: %s", e)
            # Fallback: return simple summary without LLM
            if "chart_path" in result:
                return f"✅ Generated chart: {result['chart_path']}", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            return json.dumps(result, indent=2, default=str)[:500], {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
