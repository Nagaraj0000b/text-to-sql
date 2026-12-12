# text-to-sql

Ask data questions in plain English, get SQL back, auto-executed against a real PostgreSQL database (NYC Taxi trip data, millions of rows).

## Status

**P0 complete** — repo skeleton: FastAPI app, Docker Compose (Postgres 16 + app), health endpoint, test gate (7 pytest tests green). Chat UI, SQL generation, ambiguity handling and the data loader land in later phases (see `PLAN.md`).

## Run it

**Docker (recommended):**
```bash
cp .env.example .env   # fill in LLM_* values (optional for P0)
docker compose up -d
```
Then open `http://localhost:8000` — `/api/health` reports DB + LLM status; the chat UI arrives in P5.

**Local dev:**
```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload
```

## Tests

```bash
.venv/Scripts/python -m pytest
```
Covers the health endpoint and docker-compose config (P0 gate per PLAN.md §9).

## Layout

```
app/            FastAPI app (main.py, config.py, static/ placeholder UI)
tests/          pytest suite
docker-compose.yml, Dockerfile, .env.example
PLAN.md         authoritative project blueprint
```