# text-to-sql

Ask data questions in plain English, get SQL back, auto-executed against a real PostgreSQL database (NYC Taxi trip data, millions of rows).

## Status

**P6 complete** — Evaluation harness + hardening checks:
- **P0**: FastAPI skeleton, Docker Compose (Postgres 16 + app), `/api/health`
- **P1**: NYC Taxi data loader (`scripts/load_taxi.py`), schema & indexes — **20.6M rows loaded** (yellow + green, Jan–Jun 2024)
- **P2**: OpenAI-compatible `LLMClient`, schema introspection, SQL generation + prompts
- **P3**: `sqlglot` read-only AST validator + `LIMIT 1000` injection, read-only PG executor (`statement_timeout=30s`), auto-heal loop (≤2 retries)
- **P4**: Ambiguity classifier + clarification round tracker (≤2 rounds, then stated assumptions)
- **P5**: SQLite session persistence (`app/sessions.py`), async SSE pipeline (`app/pipeline.py`), REST + SSE endpoints with per-session 409 mutex (`app/main.py`), and light-theme chat UI (`app/static/index.html`)
- **P6**: 50-question eval harness (`eval/run_eval.py`) with checkpoint/resume, scoring rubric, and report generation; graceful-failure paths covered by tests (LLM unconfigured → friendly SSE error, DB unreachable → friendly error, no 500s)

P7: run the 50-question eval against the real LLM + data (results land in `eval/report.md`).

## Evaluation

```bash
# requires .env with DATABASE_URL, LLM_BASE_URL, LLM_API_KEY
.venv/Scripts/python eval/run_eval.py           # full 50-question run (resumes from checkpoint)
.venv/Scripts/python eval/run_eval.py --reset   # start over
.venv/Scripts/python eval/run_eval.py --limit 5 # smoke test
```

Scoring per question (0–3): +1 executed, +1 expected tables used, +1 expected keywords present with non-empty results. Gate: ≥95% of questions must score 2+. Outputs: `eval/report.md`, `eval/failures.md`.

## Run it

**Docker Compose:**
```bash
cp .env.example .env   # set LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, DATABASE_URL
docker compose up -d
```
Then open `http://localhost:8000`.

> Note: Compose publishes Postgres on `5432`. If another PostgreSQL is already bound to that port on your machine, change the `5432:5432` mapping in `docker-compose.yml` (e.g. `5433:5432`) and point `DATABASE_URL` at the new port.

**Local development (Windows / existing `.venv`):**
```bash
.venv/Scripts/uvicorn app.main:app --reload
```
Or on macOS/Linux:
```bash
.venv/bin/uvicorn app.main:app --reload
```
Then open `http://localhost:8000` in your browser.

## API Endpoints

| Method | Route | Description |
|--------|-------|-------------|
| `GET` | `/` | Chat web UI (`app/static/index.html`) |
| `GET` | `/api/health` | Service status, PostgreSQL reachability, and `llm_configured` flag |
| `POST` | `/api/sessions` | Create a new chat session → `{"session_id": "..."}` |
| `GET` | `/api/sessions/{session_id}/history` | Retrieve persisted messages and metadata for a session |
| `POST` | `/api/sessions/{session_id}/messages` | Submit `{"question": "..."}` → `text/event-stream` (SSE) yielding `status`, `clarification`, `sql`, `result`, `error`, and `done` events. Returns HTTP `409` `{"error": "busy"}` if a message is already in flight for the same session. |

## Tests & Linting

```bash
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check .
```

## Layout

```
app/
  main.py            FastAPI app, REST/SSE endpoints, per-session lock, static mount
  config.py          pydantic-settings (.env loading)
  sessions.py        SQLite session & message persistence (data/sessions.db)
  pipeline.py        Async SSE orchestrator (ambiguity -> SQL -> validate -> execute -> heal)
  llm.py             OpenAI-compatible httpx LLM client
  schema_context.py  Schema introspection & compact prompt formatting
  ambiguity.py       Ambiguity classifier & ClarificationRoundTracker
  sqlgen.py          Prompt assembly & SQL generation
  validate.py        sqlglot read-only AST validator, LIMIT injection, EXPLAIN check
  execute.py         Read-only PostgreSQL executor (30s timeout, 1000-row cap)
  heal.py            Auto-heal retry loop (≤2 retries, skips infra errors)
  prompts/           System, few-shot, generation, and ambiguity prompt templates
  static/index.html  Chat web UI (vanilla JS, no build step)
tests/               pytest suite
scripts/             NYC Taxi data loader
eval/                Ambiguity eval set + 50-question harness (run_eval.py, questions.jsonl)
PLAN.md              Authoritative project blueprint
```
