"""
Standalone test for Agent._parse_json_response robustness.

Run from the project root:
    python test_parse_json.py

Does NOT require a live Groq API key — tests only the parsing helper.
"""

import sys
import os
import json
import types

# ---------------------------------------------------------------------------
# Minimal stub so agent.py imports don't explode without a full environment
# ---------------------------------------------------------------------------
# Stub 'config' and 'logger' and 'model.tools'
def _make_stub(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod

config_mod = _make_stub("config")
config_mod.settings = types.SimpleNamespace(groq_api_key="stub", groq_model="stub", charts_dir=".")

logger_mod = _make_stub("logger")

import logging
_log = logging.getLogger("test_parse_json")
logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(name)s: %(message)s")

logger_mod.get_logger = lambda name: _log
logger_mod.sanitize_args = lambda x: x
logger_mod.truncate_payload = lambda s, n: s[:n]

tools_mod = _make_stub("model.tools")
tools_mod.interface_library = None
tools_mod.get_dataset_schema = None
tools_mod.get_ticker_mapping = None

# openai stub — Agent.__init__ needs it
openai_mod = _make_stub("openai")
openai_mod.OpenAI = lambda **kw: None

# Now we can import the agent module
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "application"))
from model.agent import Agent  # noqa: E402

parse = Agent._parse_json_response

# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------
PASS = "\033[32mPASS\033[0m"
FAIL = "\033[31mFAIL\033[0m"
results = []


def check(label: str, raw: str, expected_key: str, should_raise=False):
    try:
        result = parse(raw)
        if should_raise:
            results.append((label, False, "Expected exception but got: " + str(result)))
        elif expected_key in result:
            results.append((label, True, ""))
        else:
            results.append((label, False, f"Key '{expected_key}' missing from: {result}"))
    except Exception as exc:
        if should_raise:
            results.append((label, True, f"raised {type(exc).__name__} as expected"))
        else:
            results.append((label, False, str(exc)))


# 1. Clean JSON object
check("clean JSON",
      '{"name": "get_price", "code": "def get_price(): pass", "description": "d", "args": {}}',
      "name")

# 2. JSON wrapped in ```json fence
check("markdown ```json fence",
      '```json\n{"name": "fn", "code": "x", "description": "d", "args": {}}\n```',
      "name")

# 3. JSON wrapped in plain ``` fence
check("plain ``` fence",
      '```\n{"name": "fn", "code": "x", "description": "d", "args": {}}\n```',
      "name")

# 4. Leading prose before the JSON object
check("leading prose",
      'Sure, here is the JSON:\n{"name": "fn", "code": "x", "description": "d", "args": {}}',
      "name")

# 5. Trailing prose after the closing brace
check("trailing prose",
      '{"name": "fn", "code": "x", "description": "d", "args": {}} Hope that helps!',
      "name")

# 6. Python code inside the JSON value contains curly braces (the critical case)
nested_code = (
    'def calc(ticker):\n'
    '    data = {"close": 100}\n'
    '    return {"price": data["close"]}'
)
raw_with_nested = json.dumps({
    "name": "calc",
    "code": nested_code,
    "description": "Calculate price",
    "args": {"ticker": "TCS.NS"},
})
check("nested braces inside code string", raw_with_nested, "code")

# 7. Empty response — must raise ValueError
check("empty response", "", "name", should_raise=True)

# 8. Whitespace-only response — must raise ValueError
check("whitespace only", "   \n  ", "name", should_raise=True)

# 9. Markdown fence with nested braces in code
raw_fenced_nested = (
    "```json\n"
    + json.dumps({
        "name": "plot_ma",
        "code": 'def plot_ma(ticker):\n    cfg = {"window": 50}\n    return cfg',
        "description": "Moving average",
        "args": {"ticker": "TCS.NS", "window": 50},
    })
    + "\n```"
)
check("fence + nested braces in code", raw_fenced_nested, "name")

# 10. Unterminated / corrupt JSON — must raise JSONDecodeError (not crash silently)
import json as _json
try:
    parse('{"name": "fn", "code": "def f():')
    results.append(("corrupt JSON raises", False, "Expected JSONDecodeError, got success"))
except _json.JSONDecodeError:
    results.append(("corrupt JSON raises", True, "raised JSONDecodeError as expected"))
except Exception as e:
    results.append(("corrupt JSON raises", False, f"Wrong exception: {e}"))

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
print("\n" + "=" * 60)
print("  _parse_json_response test results")
print("=" * 60)
for label, ok, note in results:
    status = PASS if ok else FAIL
    suffix = f"  ← {note}" if note else ""
    print(f"  {status}  {label}{suffix}")

failed = sum(1 for _, ok, _ in results if not ok)
print("=" * 60)
if failed:
    print(f"\n  {failed} test(s) FAILED")
    sys.exit(1)
else:
    print(f"\n  All {len(results)} tests passed ✓")
