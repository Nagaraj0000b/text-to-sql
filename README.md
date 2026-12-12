# text-to-sql

Ask data questions in plain English, get SQL back, auto-executed against a real PostgreSQL database (NYC Taxi trip data, millions of rows).

## Status

**P5 complete** — Full chat pipeline wired end-to-end:
- **P0**: FastAPI skeleton, Docker Compose (Postgres 16 + app), `/api/health`
- **P1**: NYC Taxi data loader (`scripts/load_taxi.py`), schema & indexes
- **P2**: OpenAI-compatible `LLMClient`, schema introspection, SQL generation + prompts
- **P3**: `sqlglot` read-only AST validator + `LIMIT 1000` injection, read-only PG executor (`statement_timeout=30s`), auto-heal loop (≤2 retries)
- **P4**: Ambiguity classifier + clarification round tracker (≤2 rounds, then stated assumptions)
- **P5**: SQLite session persistence (`app/sessions.py`), async SSE pipeline (`app/pipeline.py`), REST + SSE endpoints with per-session 409 mutex (`app/main.py`), and light-theme chat UI (`app/static/index.html`)

Hardening & 50-question evaluation arrive in P6–P7 (see `PLAN.md`).

## Run it

**Docker Compose:**
```bash
cp .env.example .env   # set LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, DATABASE_URL
docker compose up -d
```
Then open `http://localhost:8000`.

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
PLAN.md              Authoritative project blueprint
```
