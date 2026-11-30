"""DAG Planner - Generates multi-step execution plans for complex queries.

The DAG planner decomposes complex queries into multiple atomic steps,
identifies dependencies, and enables parallel execution where possible.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, NoReturn

from openai import OpenAI

from config import settings
from logger import get_logger, truncate_payload
from model.tools import interface_library, get_dataset_date_range, get_dataset_schema, get_ticker_mapping

logger = get_logger(__name__)
GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class DAGPlanner:
    """Plans multi-step execution workflows using LLM."""

    def __init__(self) -> None:
        api_key = settings.groq_api_key
        if not api_key:
            raise ValueError("GROQ_API_KEY not set in .env")
        self.client = OpenAI(api_key=api_key, base_url=GROQ_BASE_URL)
        self.model = settings.groq_model

    def _llm(self, messages: list[dict], temperature: float = 0.1,
             max_tokens: int = 1000) -> tuple[str, dict[str, int]]:
        """Call the LLM and return the response content + token usage."""
        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body={"tool_choice": "none"},
        )
        token_usage = {
            "prompt_tokens": getattr(response.usage, "prompt_tokens", 0) if response.usage else 0,
            "completion_tokens": getattr(response.usage, "completion_tokens", 0) if response.usage else 0,
            "total_tokens": getattr(response.usage, "total_tokens", 0) if response.usage else 0,
        }
        content = response.choices[0].message.content or ""
        return content.strip(), token_usage

    def should_use_dag(self, query: str) -> tuple[bool, int]:
        """
        Determine if query is complex enough to benefit from DAG execution.
        
        Returns:
            (should_use_dag: bool, complexity_score: int)
        """
        # Heuristics for complexity
        complexity_indicators = [
            (r"compare.*and.*and", 3),  # Multiple comparisons (3+ items)
            (r"\bthen\b", 2),  # Sequential operations
            (r"after that", 2),
            (r"also", 1),
            (r"calculate.*then.*plot", 3),  # Multi-step analysis
            (r"calculate.*then.*show", 3),
            (r"calculate.*and.*show", 2),
            (r"calculate.*and.*plot", 2),
            (r"find.*best.*and.*show", 3),
            (r"find.*\w+.*and.*plot", 3),
            (r"for each", 2),  # Iteration
            (r"all.*stocks", 2),  # Batch operations
            (r"compare.*calculate", 2),  # Compare + calculation
            (r"get.*calculate.*show", 3),  # 3-step: fetch, calculate, visualize
            (r"get.*then.*calculate", 2),  # Explicit sequence
        ]
        
        score = 0
        query_lower = query.lower()
        
        for pattern, weight in complexity_indicators:
            if re.search(pattern, query_lower):
                score += weight
                logger.debug(f"Pattern matched: {pattern} (weight={weight})")
        
        # Count commas (often indicate multiple requirements)
        comma_count = query_lower.count(",")
        score += min(comma_count, 2)  # Max 2 points from commas
        
        logger.info(f"Query complexity score: {score} (threshold={settings.dag_complexity_threshold})")
        
        # Threshold: score >= 3 suggests DAG would help
        should_use = score >= settings.dag_complexity_threshold
        return (should_use, score)

    @staticmethod
    def _format_interface_line(iface: dict[str, str]) -> str:
        """Format an interface entry with its signature if available in the registry."""
        name = iface["name"]
        desc = iface.get("description", "")
        sig = ""
        try:
            code = interface_library._registry.get(name, {}).get("code", "")
            for line in code.splitlines():
                stripped = line.strip()
                if stripped.startswith("def "):
                    sig = stripped.rstrip(":")
                    break
        except Exception:
            pass
        return f"- {sig or name}: {desc}"

    def generate_dag(
        self,
        query: str,
        available_interfaces: list[dict[str, str]],
    ) -> dict[str, Any]:
        """
        Generate a multi-step execution DAG for a complex query.
        
        Returns:
            {
              "use_dag": bool,
              "steps": [
                {
                  "id": int,
                  "interface": str,
                  "args": dict,
                  "depends_on": list[int],
                  "description": str
                }
              ],
              "token_usage": dict
            }
        """
        
        # Format available interfaces (limit to top 10 to save tokens)
        interfaces_desc = "\n".join(
            self._format_interface_line(iface)
            for iface in available_interfaces[:10]
        ) if available_interfaces else "None"

        date_min, date_max = get_dataset_date_range()
        max_year = int(date_max[:4])

        system = f"""Plan multi-step execution for stock queries.

DATA: indian_stocks.csv (Date, Ticker, Open, High, Low, Close, Volume)
DATA RANGE: {date_min} to {date_max} (default to {max_year} if year is not specified)
TICKERS (always use .NS suffix): TCS.NS, INFY.NS, WIPRO.NS, RELIANCE.NS, HDFCBANK.NS, ICICIBANK.NS, HCLTECH.NS, SBIN.NS, ITC.NS, BAJFINANCE.NS

Available Interfaces (top 10):
{interfaces_desc}

RULES:
1. Break query into ATOMIC steps (each does ONE thing), max 4 steps.
2. Reuse an available interface when its signature matches (using its exact parameter names); otherwise use "CREATE_NEW".
3. STEP ID SCHEMA (STRICT):
   - Every step "id" MUST be a sequential integer starting at 1: 1, 2, 3, 4 (JSON numbers, NOT strings like "step1", "step_1", or "Step 1").
   - Every "depends_on" MUST be a JSON array of integer step IDs referencing earlier steps (e.g., [], [1], [1, 2]), NEVER strings like ["step1"] or ["step_1"].
   - When passing outputs between steps in "args", use "$step<id>.<field>" (for example "$step1.best_performer" or "$step1.ticker") where <id> matches the integer step id.

2-STEP JSON EXAMPLE (notice matching integer "id" and "depends_on" values):
{{
  "use_dag": true,
  "steps": [
    {{
      "id": 1,
      "interface": "find_best_performing_stock",
      "args": {{"tickers": ["TCS.NS", "INFY.NS", "WIPRO.NS"], "start_date": "{max_year}-01-01", "end_date": "{date_max}"}},
      "depends_on": [],
      "description": "Find the best performing IT stock in {max_year}"
    }},
    {{
      "id": 2,
      "interface": "plot_stock_trend",
      "args": {{"ticker": "$step1.best_performer", "start_date": "{max_year}-01-01", "end_date": "{date_max}"}},
      "depends_on": [1],
      "description": "Plot the {max_year} price trend of the winning stock from step 1"
    }}
  ]
}}

If single operation is sufficient:
{{"use_dag": false, "reason": "Single step sufficient"}}

JSON only, no markdown fences, no explanation."""

        plan_start = time.perf_counter()
        raw_content = ""
        token_usage: dict[str, int] = {"total_tokens": 0}
        try:
            raw_content, token_usage = self._llm(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": f"Query: {query}"}
                ],
                temperature=0.1,
                max_tokens=1500,
            )

            dag = self._parse_json(raw_content)
            dag["token_usage"] = token_usage

            # Normalize and validate DAG structure
            if dag.get("use_dag"):
                try:
                    dag = self._normalize_dag(dag)
                    self._validate_dag(dag)
                except Exception:
                    logger.debug(
                        "Raw generated DAG JSON (validation failed): %s",
                        raw_content,
                    )
                    raise
                step_summary = [
                    {
                        "id": s["id"],
                        "interface": s["interface"],
                        "depends_on": s["depends_on"],
                    }
                    for s in dag.get("steps", [])
                ]
                logger.debug("Generated DAG plan: %s", truncate_payload(step_summary, 500))

            planning_ms = (time.perf_counter() - plan_start) * 1000
            logger.info(
                "DAG planning complete | use_dag=%s | steps=%d | latency=%.1fms | tokens=%d",
                dag.get("use_dag", False),
                len(dag.get("steps", [])),
                planning_ms,
                token_usage.get("total_tokens", 0),
            )
            return dag

        except Exception as e:
            planning_ms = (time.perf_counter() - plan_start) * 1000
            if raw_content:
                logger.debug("Raw generated DAG output on failure: %s", raw_content)
            logger.error(
                "DAG planning/validation failed (latency=%.1fms): %s | raw_output=%s",
                planning_ms,
                e,
                truncate_payload(raw_content, 500),
            )
            return {
                "use_dag": False,
                "reason": f"DAG generation error: {e}",
                "token_usage": token_usage,
            }

    @staticmethod
    def _parse_step_id(value: Any) -> int | None:
        """Parse integer or step-formatted IDs ('step1', 'Step 1', 'step_1', 1) to int."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if value.is_integer() else None
        if isinstance(value, str):
            match = re.fullmatch(r"(?i)(?:\$?step[\s_:-]*)?#?(\d+)", value.strip())
            if match:
                return int(match.group(1))
        return None

    @classmethod
    def _normalize_step_ref_str(
        cls, value: str, alias_map: dict[str, int] | None = None
    ) -> str:
        """Normalize '$step_1.field' / '$Step 1.field' references to '$step1.field'."""
        stripped = value.strip()
        if not stripped.startswith("$"):
            return value
        match = re.fullmatch(r"(?i)\$step[\s_-]*(\d+)(\..*)?", stripped)
        if match:
            return f"$step{int(match.group(1))}{match.group(2) or ''}"
        if alias_map:
            body = stripped[1:]
            ref_name, *rest = body.split(".", 1)
            mapped_id = alias_map.get(ref_name.strip().lower())
            if mapped_id is not None:
                suffix = f".{rest[0]}" if rest else ""
                return f"$step{mapped_id}{suffix}"
        return value

    @classmethod
    def _normalize_args_refs(
        cls, obj: Any, alias_map: dict[str, int] | None = None
    ) -> Any:
        """Recursively normalize $step references inside step args."""
        if isinstance(obj, str):
            return cls._normalize_step_ref_str(obj, alias_map)
        if isinstance(obj, list):
            return [cls._normalize_args_refs(item, alias_map) for item in obj]
        if isinstance(obj, dict):
            return {k: cls._normalize_args_refs(v, alias_map) for k, v in obj.items()}
        return obj

    @classmethod
    def _build_step_id_mapping(
        cls, steps: list[Any]
    ) -> tuple[list[Any], dict[str, int]]:
        """Map raw step IDs (numeric, 'step_1', 'Step 1', or custom strings) to canonical ints."""
        parsed_ids: list[int | None] = []
        used_ids: set[int] = set()
        for step in steps:
            if isinstance(step, dict) and "id" in step:
                pid = cls._parse_step_id(step["id"])
                parsed_ids.append(pid)
                if pid is not None and pid >= 1:
                    used_ids.add(pid)
            else:
                parsed_ids.append(None)

        alias_map: dict[str, int] = {}
        canonical_ids: list[Any] = []
        next_id = 1
        for step, pid in zip(steps, parsed_ids):
            if not isinstance(step, dict) or "id" not in step:
                canonical_ids.append(None)
                continue
            raw_id = step["id"]
            if pid is not None:
                cid: Any = pid
            elif isinstance(raw_id, str) and raw_id.strip():
                while next_id in used_ids:
                    next_id += 1
                cid = next_id
                used_ids.add(cid)
                next_id += 1
            else:
                cid = raw_id
            canonical_ids.append(cid)
            if isinstance(raw_id, str) and raw_id.strip() and isinstance(cid, int):
                alias_map[raw_id.strip().lower()] = cid

        return canonical_ids, alias_map

    @classmethod
    def _normalize_depends_on(
        cls, raw_deps: Any, alias_map: dict[str, int]
    ) -> Any:
        """Standardize depends_on entries to canonical integer step IDs without duplicates."""
        if raw_deps is None:
            return []
        if isinstance(raw_deps, (int, str)) and not isinstance(raw_deps, bool):
            raw_deps = [raw_deps]
        if not isinstance(raw_deps, list):
            return raw_deps

        deduped: list[Any] = []
        seen: set[Any] = set()
        for dep in raw_deps:
            parsed_dep = cls._parse_step_id(dep)
            if parsed_dep is not None:
                norm_dep: Any = parsed_dep
            elif isinstance(dep, str) and dep.strip().lower() in alias_map:
                norm_dep = alias_map[dep.strip().lower()]
            else:
                norm_dep = dep
            try:
                is_dup = norm_dep in seen
            except TypeError:
                is_dup = False
            if not is_dup:
                deduped.append(norm_dep)
                try:
                    seen.add(norm_dep)
                except TypeError:
                    pass
        return deduped

    def _normalize_dag(self, dag: dict[str, Any]) -> dict[str, Any]:
        """Standardize step IDs, depends_on references, and $step arg refs to canonical ints."""
        if not isinstance(dag, dict):
            return dag
        steps = dag.get("steps")
        if not isinstance(steps, list):
            return dag

        canonical_ids, alias_map = self._build_step_id_mapping(steps)
        normalized_steps: list[Any] = []
        for step, cid in zip(steps, canonical_ids):
            if not isinstance(step, dict):
                normalized_steps.append(step)
                continue
            new_step = dict(step)
            if "id" in new_step:
                new_step["id"] = cid
            if "depends_on" in new_step:
                new_step["depends_on"] = self._normalize_depends_on(
                    new_step["depends_on"], alias_map
                )
            if "args" in new_step:
                if new_step["args"] is None:
                    new_step["args"] = {}
                elif isinstance(new_step["args"], dict):
                    new_step["args"] = self._normalize_args_refs(
                        new_step["args"], alias_map
                    )
            normalized_steps.append(new_step)

        normalized_dag = dict(dag)
        normalized_dag["steps"] = normalized_steps
        return normalized_dag

    @staticmethod
    def _fail_validation(dag: Any, message: str) -> NoReturn:
        """Log the failing DAG JSON at DEBUG level and raise ValueError."""
        try:
            raw_json = json.dumps(dag, default=str)
        except Exception:
            raw_json = repr(dag)
        logger.debug("DAG validation failed (%s) | dag_json=%s", message, raw_json)
        raise ValueError(message)

    def _validate_dag(self, dag: dict) -> None:
        """Validate DAG structure for common errors."""
        if not isinstance(dag, dict):
            self._fail_validation(dag, "DAG must be a JSON object")

        steps = dag.get("steps")
        if not isinstance(steps, list) or not steps:
            self._fail_validation(dag, "DAG has no steps")

        required = ["id", "interface", "args", "depends_on", "description"]
        step_ids: set[int] = set()

        for idx, step in enumerate(steps, start=1):
            if not isinstance(step, dict):
                self._fail_validation(dag, f"Step at index {idx} must be an object")

            for field in required:
                if field not in step:
                    self._fail_validation(dag, f"Step {step.get('id', idx)} missing field: {field}")

            step_id = step["id"]
            if isinstance(step_id, bool) or not isinstance(step_id, int) or step_id < 1:
                self._fail_validation(dag, f"Invalid step id {step_id!r}: must be a positive integer")
            if step_id in step_ids:
                self._fail_validation(dag, f"Duplicate step id: {step_id}")
            step_ids.add(step_id)

            if not isinstance(step["interface"], str) or not step["interface"].strip():
                self._fail_validation(dag, f"Step {step_id} has invalid interface: {step['interface']!r}")
            if not isinstance(step["args"], dict):
                self._fail_validation(dag, f"Step {step_id} args must be an object")
            if not isinstance(step["depends_on"], list):
                self._fail_validation(dag, f"Step {step_id} depends_on must be a list")

        for step in steps:
            step_id = step["id"]
            for dep_id in step["depends_on"]:
                if isinstance(dep_id, bool) or not isinstance(dep_id, int) or dep_id not in step_ids:
                    self._fail_validation(dag, f"Step {step_id} depends on non-existent step {dep_id}")
                if dep_id >= step_id:
                    self._fail_validation(dag, f"Step {step_id} has circular or forward dependency on {dep_id}")

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        """Parse JSON from LLM response."""
        if not content or not content.strip():
            raise ValueError("LLM returned empty content")
        cleaned = content.strip()
        if "```" in cleaned:
            match = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
            if match:
                cleaned = match.group(1).strip()
        start = cleaned.find("{")
        if start != -1:
            depth = 0
            in_string = False
            escape_next = False
            end = start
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
            cleaned = cleaned[start : end + 1]
        return json.loads(cleaned)


# Singleton
dag_planner = DAGPlanner()
