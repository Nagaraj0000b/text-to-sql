# text-to-sql — Project Plan (v1.0, FINAL)

> Status: approved via Q&A grill (11 decisions). No code yet — this is the build blueprint.

---

## 1. Product Summary

A web app where users ask data questions in plain English. The system:

1. Detects whether the question is **ambiguous** → if yes, asks a clarifying question (max 2 rounds), then proceeds with a stated best guess.
2. Generates SQL against a **real-world PostgreSQL database (NYC Taxi trip data, millions of rows)**.
3. **Auto-executes SELECT queries only**, returns the results table.
4. **Auto-heals** failed SQL by feeding the DB error back to the LLM (max 2 retries).
5. Remembers the **chat session** so follow-ups ("now group by month") work.

Target user: single user (the owner), no login. Runs Dockerized on a laptop, reachable on the local network.

---

## 2. Locked Decisions (from grilling)

| # | Decision | Choice |
|---|----------|--------|
| 1 | Interface | Web app, chat-style UI in browser |
| 2 | LLM | Custom OpenAI-compatible provider (base URL + model to be filled in `.env` later) |
| 3 | Database | PostgreSQL + **real NYC Taxi data** (not synthetic) |
| 4 | Execution | Auto-execute SELECTs only, show results table |
| 5 | Deployment | Docker Compose, laptop / local network |
| 6 | Ambiguity | Max **2** clarification rounds, then best-guess answer with assumptions stated |
| 7 | Schema scale | Big real data → design for schema-retrieval from day one |
| 8 | Users | Just me — no auth |
| 9 | Backend | Python + FastAPI |
| 10 | SQL failure | Auto-heal: error → LLM, retry max 2×, then show error |
| 11 | Results | Table only (v1); charts/CSV later |
| 12 | Memory | Yes — session context for follow-up questions |

---

## 3. Architecture

```
Browser (chat UI)
   │  HTTP + SSE (streaming responses)
   ▼
FastAPI app  ──────────────────────────────┐
   │                                        │
   ├─ Session store (SQLite/Postgres)      │
   ├─ Ambiguity gate (LLM call #1)         │
   ├─ Clarification loop (≤2 rounds)       │
   ├─ SQL generator (LLM call #2)          │
   ├─ SQL validator (sqlglot + EXPLAIN)    │
   ├─ Executor (read-only PG conn)         │
   ├─ Auto-heal loop (≤2 retries)          │
   └─ Result formatter                    ▼
                                    PostgreSQL (NYC Taxi)
                                    + LLM provider (OpenAI-compatible API)
```

Two LLM calls per unambiguous question (classify → generate); one extra call per clarification round; up to 2 extra calls per auto-heal retry. All calls go through one `LLMClient` wrapper with retry/timeout/token logging.

---

## 4. Data Layer — NYC Taxi (real data)

**Source:** NYC TLC Trip Records (official, public).
- Yellow Taxi trip records: https://data.cityofnewyork.us/Taxi/Yellow-Taxi-Trip-Records/... (monthly parquet, ~1–2M rows/month)
- Green Taxi trip records: same portal.

**Plan:**
1. Pick 12 months (e.g. 2024) → download monthly parquet files (~12 × ~50–150 MB).
2. Loader script (`scripts/load_taxi.py`): pandas/pyarrow → PostgreSQL, batched COPY inserts.
3. Tables: `trips_yellow_2024`, `trips_green_2024` (or one `trips` table with a `vendor` column — decide during build; single table simplifies the LLM prompt).
4. Columns to keep: vendor, pickup/dropoff datetime, pickup/dropoff location ID + lat/lon, rate code, store+forward flag, passenger count, trip distance, payment type, fare amount, total amount. (Drop dead columns to keep the prompt lean.)
5. Indexes: `pickup_datetime` (btree, or BRIN on sorted data), `pickup_location_id`, `total_amount`.
6. Taxi zone lookup table (`taxi_zones`, from TLC shapefile/CSV) so "top pickup zones by revenue" works with names, not IDs.
7. Docker init: `docker-entrypoint-initdb.d` script runs loader on first boot; data volume persists after.

**Scale note:** ~12–24M rows total. PostgreSQL handles this easily; every generated query must carry a `LIMIT` guard (see §6).

---

## 5. Backend — Python + FastAPI

### Structure
```
app/
  main.py            # FastAPI app, SSE endpoints, static UI mount
  config.py          # pydantic-settings: .env loading
  llm.py             # LLMClient: OpenAI-compatible chat completions, retries, usage logging
  schema_context.py  # introspect DB → compact schema text; retrieval hook for scale
  ambiguity.py       # ambiguity classifier + clarification-question generator
  sqlgen.py          # prompt assembly + SQL generation
  validate.py        # sqlglot parse, SELECT-only check, EXPLAIN dry-run, LIMIT injection
  execute.py         # read-only PG executor: statement_timeout, row cap
  sessions.py        # chat session persistence (question, clarification, SQL, result meta)
  prompts/           # prompt templates as files (system, ambiguity, generation, heal)
tests/
scripts/
  load_taxi.py
docker-compose.yml
Dockerfile
.env.example
```

### API
| Method | Route | Purpose |
|--------|-------|---------|
| POST | `/api/sessions` | Create session → `session_id` |
| POST | `/api/sessions/{id}/messages` | Send question → SSE stream: `status` (classifying/clarifying/generating/executing), `clarification_question`, `sql`, `rows`, `error` |
| GET | `/api/sessions/{id}/history` | Past messages for UI reload |
| GET | `/api/health` | DB + LLM connectivity check |

### Pipeline per message
1. Load session history (last N turns, truncated to fit context).
2. **Ambiguity gate**: LLM classifies `{clear | ambiguous}` + identifies the missing dimension (time range? zone? metric?).
3. If ambiguous and rounds < 2 → emit clarification question, wait for reply. If rounds = 2 → proceed with explicit assumptions listed in the answer.
   **Hard rule — no unnecessary questions:** the classifier only flags ambiguity when it actually blocks a correct answer (missing time range, undefined metric, unclear entity/grouping). Clear, self-contained questions go straight to SQL generation — zero clarification prompts for them. Default bias is "clear"; when in doubt, answer with stated assumptions instead of asking.
4. **Generate SQL**: system prompt = compact schema + dialect rules + few-shot examples; user turn = question (+ resolved clarifications + history).
5. **Validate**: sqlglot parse (postgres dialect) → reject non-SELECT/multi-statement → inject/verify `LIMIT 1000` → `EXPLAIN (FORMAT JSON)` dry-run against live DB.
6. **Execute**: read-only role, `statement_timeout = 30s`, fetch ≤1000 rows.
7. On failure → **auto-heal**: send DB error + bad SQL back to LLM, regenerate; max 2 retries; then surface a human-readable error.
8. Return rows + the final SQL (shown in UI, collapsible) + row count + execution time.

### Prompt design (the heart of the project)
- System prompt includes: full column list with types + one-line descriptions, FK/join map, dialect = PostgreSQL, hard rules (SELECT only, always LIMIT, use `taxi_zones` for names, datetime filters on `pickup_datetime`).
- Few-shot: 6–10 hand-written (question → SQL) pairs covering joins, time bucketing (`date_trunc`), aggregates, top-N.
- Ambiguity classifier prompt: strict JSON output `{ambiguous: bool, reason, question}`.
- Heal prompt: includes original SQL + exact PG error message.

---

## 6. Safety / Production-Proofing (non-negotiables)

- **Read-only DB role** (`text2sql_ro`, no write grants) — enforced at PG level, not just app level.
- **SQL allowlist**: only single SELECT/WITH statements pass the validator.
- **LIMIT injection**: validator appends `LIMIT 1000` if absent.
- **statement_timeout 30s** on the executor connection; row cap 1000.
- **No secrets in repo**: `.env` (gitignored) holds `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `DATABASE_URL`. `.env.example` committed.
- **LLM client hardening**: connect/read timeouts, 3 network retries with backoff, per-request token-usage log (cost visibility on free/paid tiers).
- **Structured logging**: request_id per message; log phase timings (classify/gen/validate/exec/heal).
- **Docker healthchecks** for postgres + app; `restart: unless-stopped`.
- **Graceful degradation**: if LLM unreachable → clear error in chat, not a 500 stack trace.

---

## 7. Frontend — Chat UI

Simple, served by FastAPI as static files (no separate Node build for v1):

- Single page: message list + input box. Vanilla JS or Preact via CDN — zero build step.
- SSE consumption: show live phase status ("Thinking… / Asking… / Running SQL…").
- Each answer bubble: plain-language answer summary, **collapsible SQL block**, results table (paginated client-side at 50 rows/page), row count + timing footer.
- Clarification questions render as a normal assistant message; user replies in the same input.
- Session persists in localStorage; history reloaded via API.

---

## 8. Docker Setup

`docker-compose.yml`:
- `db`: postgres:16-alpine, volume for data, init script mounts `scripts/load_taxi.py` output.
- `app`: built from Dockerfile (python:3.12-slim), depends_on db healthy, port 8000 exposed to LAN.
- `.env` passed to app container.

Run: `docker compose up -d` → open `http://<laptop-ip>:8000` from any device on the network.

---

## 9. Testing & Quality Gates

- **Unit tests (pytest)**: SQL validator (rejects DELETE/UPDATE/multi-statement, injects LIMIT), ambiguity classifier on ~20 labeled examples, session truncation logic.
- **Integration test**: small seeded taxi sample (10k rows) in a test container → end-to-end question → SQL → rows.
- **Eval set**: **50 real questions, hand-written manually** (not generated) covering all query shapes: simple aggregates, time buckets, joins (trips↔zones), top-N, filters, comparisons, follow-up style questions. Each entry: question → expected SQL characteristics → expected result sanity check. Run as a script, track pass rate. This is the regression harness for prompt changes.
- **Scoring rubric per question (0–3):**
  - 0 = fail: no SQL, wrong table, or execution error after auto-heal
  - 1 = runs but wrong SQL semantics (wrong column/join/filter)
  - 2 = correct SQL, correct result
  - 3 = correct + efficient (uses indexes, sensible LIMIT, no full scans where avoidable)
  - **Target: ≥95% scoring 2–3 before calling v1 "done".**
- **Manual UAT checklist**: ambiguous question flow, follow-up question, huge query (timeout path), LLM-down path.

### Automated CI — nothing breaks silently
- **GitHub Actions workflow** (`.github/workflows/ci.yml`) runs on every push/PR:
  1. Lint + type check (ruff, mypy)
  2. Unit tests (pytest): validator, ambiguity classifier, session logic, LIMIT injection, SQL allowlist
  3. Integration tests: spin up PostgreSQL container with 10k-row taxi sample → end-to-end question → SQL → rows (LLM calls mocked with canned responses so CI is free/fast/deterministic)
  4. Eval smoke: 10-question subset of the 50-question set, mocked LLM — catches prompt/schema regressions
- **Rule: a phase is only "done" when its tests are green in CI.** Red CI blocks the next phase.
- **Per-phase test gates** (added to each phase's acceptance criteria):
  - P0: health endpoint test + docker-compose config test
  - P1: loader test (row counts, indexes exist) against sample data
  - P2: SQL-generation tests with mocked LLM (10 canned questions → expected SQL shape)
  - P3: validator/executor tests (non-SELECT blocked, LIMIT injected, timeout path, auto-heal retry count)
  - P4: ambiguity classifier tests (clear vs ambiguous labeled set, false-positive gate)
  - P5: API/SSE tests (session create, message flow, history reload)
  - P6: full-suite run + eval harness test
  - P7: 50-question eval run becomes a scheduled/CI job once stable

---

## 10. Build Phases (execution order for later)

> Every phase ships with its automated test gate (§9). No phase counts as done until CI is green.

| Phase | Deliverable | Acceptance |
|-------|-------------|------------|
| **P0** | Repo skeleton: FastAPI app, docker-compose, `.env.example`, health endpoint | `docker compose up` → `/api/health` green |
| **P1** | Taxi data loader + PostgreSQL schema + zones table | 12M+ rows loaded, indexes in place, sample joins work |
| **P2** | LLM client + schema context + SQL generation (no UI, script mode) | 10/10 hand-written questions produce valid, executable SQL |
| **P3** | Validator + executor + auto-heal loop | Bad SQL self-corrects ≥80% of time; non-SELECT always blocked |
| **P4** | Ambiguity gate + clarification loop (≤2 rounds) | Labeled ambiguous set classified correctly ≥90%; clear questions trigger ZERO clarification prompts (false-positive rate <10%); flow works E2E |
| **P5** | Chat UI + SSE + sessions + history | Full browser flow: ask → clarify → SQL → table; follow-ups work |
| **P6** | Hardening: timeouts, logging, eval script, README | Eval harness runs; docs complete; LAN access verified |
| **P7** | **50-question verification & improvement loop**: manually write 50 real questions → run all through the app → score each (0–3 rubric) → analyze every failure → fix prompts/few-shots/schema context → re-run | Score report per round; iterate until ≥95% of questions score 2–3; failure log kept in repo (`eval/failures.md`) |

---

## 11. Risks & Mitigations

| Risk | Mitigation |
|------|------------|
| LLM provider not configured yet (base URL/model TBD) | Everything behind `LLM_*` env vars; P2 blocked only on this — everything else proceeds |
| Taxi parquet downloads slow/large | Start with 3 months for dev, expand to 12 for prod; loader is idempotent |
| Generated SQL scans 12M rows → slow | LIMIT injection + statement_timeout + datetime-index requirement in prompt |
| Ambiguity classifier too aggressive (asks when it shouldn't) | Tune threshold on labeled set in P4; default bias toward "clear" |
| Free-tier LLM rate limits | Client-side backoff + request queue; Groq fallback account available |

---

## 12. Out of Scope (v1) — future versions

Charts/CSV export, multi-DB support (user brings own DB), auth/multi-user, schema-retrieval RAG (only needed if >50 tables), query caching, voice input.