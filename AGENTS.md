# Project Context — Stock Analysis Agent

Auto-loaded workspace reference to save discovery tokens across chats.

## Overview

Dual-mode AI stock-analysis application comparing an **Interface Agent** (semantic tool retrieval + dynamic code generation/auto-testing + reuse + multi-step DAG execution) against a **General LLM Baseline** (fresh single-shot code generation per query without reuse).

- **Backend**: FastAPI (`application/main.py`, port `8000`, `uvicorn` runs with `reload=False`)
- **Frontend**: Streamlit (`application/app.py`, port `8501`)
- **LLM Backend**: Groq OpenAI-compatible API (`https://api.groq.com/openai/v1`) via `openai` SDK; model configured by `GROQ_MODEL` in `application/.env` (`.env.example` uses `openai/gpt-oss-20b`; `config.py` fallback is `qwen/qwen3.8-27b`)
- **Retrieval**: `sentence-transformers` (`all-MiniLM-L6-v2`) + `faiss-cpu` (`IndexFlatIP`)

## Key Files

```text
stock_analysis_project/
├── start.bat                              # Launches FastAPI (:8000) & Streamlit (:8501) from application/
├── test_parse_json.py                     # Standalone parser checks (run from repo root)
└── application/
    ├── .env / .env.example                # GROQ_API_KEY, GROQ_MODEL, ROUTING_MODE, LOG_LEVEL
    ├── config.py                          # Pydantic Settings (reads .env from CWD!)
    ├── logger.py                          # Rotating logger -> logs/app.log + req/session contextvars
    ├── schemas.py                         # ChatRequest, ChatResponse, ToolInfo, BenchmarkRequest/Result
    ├── main.py                            # FastAPI routes & lifespan (auto-seeds empty library)
    ├── app.py                             # Streamlit UI (Chat, Interface Library, Query Metrics tabs)
    ├── baseline_agent.py                  # General LLM mode: BaselineAgent(BaseLLMAgent)
    ├── seed_library.py                    # Pre-built interfaces for cold-start seeding
    ├── update_stock_data.py               # Refreshes indian_stocks.csv via yfinance (19 NSE tickers)
    ├── run_benchmark.py / benchmark.py    # Interface Agent vs Baseline comparison & evaluation scripts
    ├── data/indian_stocks.csv             # 22,990 rows, 19 .NS tickers, dates 2022-01-03..2026-11-26
    ├── static/charts/                     # Matplotlib PNG chart outputs (Agg backend)
    ├── services/agent_service.py          # Orchestrates DAG vs single-step reuse/create/execute/synthesize
    ├── model/
    │   ├── agent.py                       # BaseLLMAgent (_llm, _parse_json_response) & Agent (decide, generate_interface, synthesize_answer)
    │   ├── tools.py                       # InterfaceLibrary, _load_data(), sandbox_dataset_read_csv(), schema/ticker helpers
    │   ├── retriever.py                   # ToolRetriever (SentenceTransformer + FAISS)
    │   ├── executor.py                    # Executor wrapping InterfaceLibrary.execute inside sandbox_dataset_read_csv()
    │   ├── dag_planner.py                 # DAGPlanner (complexity scoring, JSON DAG generation, normalization, validation)
    │   ├── dag_executor.py                # DAGExecutor (topological sort, $stepX.field ref resolution, step execution)
    │   └── registry.json                  # Persisted generated interfaces (54 interfaces currently)
    └── tests/
        ├── test_baseline_agent.py         # BaselineAgent JSON/truncation/retry/fallback & /api/chat/baseline tests
        ├── test_agent_json_and_sandbox.py # Agent JSON parser, json_mode fallback, pd.read_csv sandbox tests
        ├── test_dag_planner.py            # DAG normalization, validation, and DAGExecutor tests
        └── test_api.py                    # Live FastAPI TestClient smoke tests (imports faiss & calls /api/chat)
```

## API & Request Flow

- `POST /api/chat` → `agent_service.process_query(query, routing_mode, history)`:
  1. `dag_planner.should_use_dag(query)` scores complexity (`threshold=3` by default). If `enable_dag_execution` is true and planner returns `use_dag=True`, `dag_executor.execute_dag()` runs steps (creating `CREATE_NEW` interfaces as needed) and synthesizes a summary; falls back to single-step on failure.
  2. Otherwise `ToolRetriever.best_match(query, threshold=0.20)` finds top interface → `Agent.decide()` chooses `reuse` or `create` → if `create`, `Agent.generate_interface()` drafts & auto-tests (up to 3 attempts) and persists to `registry.json` + rebuilds FAISS index → `Executor.execute()` runs it (falling back to `generate_interface` once if reused tool errors) → `Agent.synthesize_answer()`.
- `POST /api/chat/baseline` → `baseline_agent.process_query(query)`:
  - Generates fresh Python code per query (`max_tokens=4096`, `json_mode=True`, generation-only retry up to 3 attempts bumping up to `8192` on `finish_reason=="length"`), executes once via `_execute_code()` inside `sandbox_dataset_read_csv()`.
- `GET /api/tools` → lists registered interfaces.
- `POST /api/reset` → clears `interface_library` (`registry.json`) and rebuilds retriever index.
- `GET /api/health` → health status & routing mode (`POST /api/benchmark` is a `501` stub).

## Common Commands

- **Start app (Windows)**: run `start.bat` from repo root, or from `application/`:
  - Backend: `python -m uvicorn main:app --port 8000` (`reload=False` in `main.py`, so restart backend after Python edits)
  - Frontend: `python -m streamlit run app.py --server.port 8501 --server.headless true`
- **Unit tests (offline / no live Groq or FAISS needed)**:
  ```powershell
  Set-Location application
  python -m pytest tests/test_baseline_agent.py tests/test_agent_json_and_sandbox.py tests/test_dag_planner.py -v
  ```
- **Standalone parser test** (from repo root): `python test_parse_json.py`

## Critical Gotchas & Conventions

1. **Working directory matters**: `config.py` loads `env_file=".env"` relative to CWD, and `model/agent.py`, `model/dag_planner.py`, `baseline_agent.py`, `services/agent_service.py` instantiate singletons on import that require `GROQ_API_KEY`. Always `cd application` before running `pytest`, `uvicorn`, or scripts. Never read or log `application/.env` secrets.
2. **Shared LLM & JSON helper**: Both `Agent` and `BaselineAgent` inherit from `BaseLLMAgent` (`application/model/agent.py`). Keep `max_tokens >= 4096` for code-gen calls (reasoning models like `openai/gpt-oss-20b` consume 1,500–2,300+ completion tokens), pass `json_mode=True` (automatic fallback if model rejects `response_format`), and parse via `_parse_json_response()` (handles `<think>`, fences, nested `{}` inside code strings, and `Invalid control character` `strict=False` fallback).
3. **Chart paths must be `str`**: `ChatResponse.chart_path` in `schemas.py` is `Optional[str]`; convert `Path` objects with `str(...)` before returning API responses.
4. **Dataset path & date range safety**: Always wrap generated code execution in `sandbox_dataset_read_csv()` (`application/model/tools.py`) so `pd.read_csv("indian_stocks.csv")` resolves to `DATA_FILE_PATH` regardless of CWD. Use `get_dataset_date_range()` / `get_dataset_schema()` so prompts always reflect the live CSV bounds (`2022-01-03` to `2026-11-26`) rather than hardcoded dates.
5. **Windows / sandbox environment notes**:
   - `rg` (ripgrep) is not installed; use PowerShell `Select-String`.
   - `faiss` DLL initialization can fail in restricted Windows sandboxes, and `SentenceTransformer("all-MiniLM-L6-v2")` retries HuggingFace Hub for ~20s when offline. In unit tests targeting FastAPI baseline routes, stub `services.agent_service` before importing `main` (and clean up `sys.modules`) to avoid loading `faiss`.
   - Logs are written to `application/logs/app.log` via `logger.get_logger(__name__)`.
