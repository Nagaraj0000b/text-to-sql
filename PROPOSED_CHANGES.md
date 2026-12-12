# PLAN.md Audit — 18 Proposed Changes (AWAITING APPROVAL)

Auditor: subagent review, 2026-12-12. PLAN.md untouched until you approve.

---

## A. Data Layer Fixes (facts the plan got wrong)

### A1. Header count fix
"approved via Q&A grill (11 decisions)" → **12 decisions** (table has 12 rows).

### A2. Correct download URLs + row counts (§4)
Plan's URL (data.cityofnewyork.us/Taxi/Yellow-Taxi-Trip-Records/...) doesn't exist. Real source:
- Direct parquet: `https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_YYYY-MM.parquet` (+ green_)
- NYC Open Data 2024 Yellow = dataset `rwwi-khbc`: **41.2M rows/year** (~2.5–3.5M/month, ~50–65 MB/month parquet). Green = `52n8-nrhw`, only ~660K rows/year.
- Plan said "12 × 50–150 MB" and "12–24M rows" — wrong. 12 months yellow = 41M rows.
- Proposal: start with **6 months yellow (~18–20M rows, ~350 MB)** or 12 months (~41M, ~700 MB). Green included either way (cheap).

### A3. Scale reality on your laptop (§4)
12 months ≈ 6–9 GB in PG with indexes. Docker Desktop WSL2 VM defaults to ~50% of your 16 GB RAM → set `.wslconfig` memory ≥ 8 GB, tune PG (`shared_buffers=2GB`, `effective_cache_size=4GB`, `work_mem=32MB`). Keep parquet in a named Docker volume, NOT a Windows bind mount (9p I/O is slow).

### A4. Real TLC column names + unified table (§4)
Yellow uses `tpep_pickup_datetime`, green uses `lpep_pickup_datetime` — loader must normalize both to `pickup_datetime`/`dropoff_datetime` for a single `trips` table. Columns: VendorID, pickup/dropoff datetime, RatecodeID, PULocationID, DOLocationID, passenger_count, trip_distance, payment_type, fare_amount, total_amount, congestion_surcharge, airport_fee, improvement_surcharge, store_and_fwd_flag. Loader must be schema-tolerant (TLC changes schema across years — select by name, fail loudly).

### A5. BRIN indexes need sorted load (§4)
Load each monthly file sorted by `pickup_datetime` before COPY, then BRIN index (useless on unsorted data). Btree on PULocationID/DOLocationID. Run `ANALYZE` after load (EXPLAIN dry-runs depend on it).

### A6. Zone lookup = simple CSV (§4)
TLC `taxi_zone_lookup.csv` (265 rows: LocationID, Borough, Zone) → `taxi_zones`. No shapefile needed for v1.

### A7. Loader = one-shot compose service, not initdb.d (§4)
A 40M-row load would block/timeout first boot in `docker-entrypoint-initdb.d`. Use `docker compose run loader` (idempotent, skips existing months); app waits on `data_ready` check (row count > 0).

### A8. NEW: monthly data-refresh pipeline (§4)
`scripts/refresh_data.py --month YYYY-MM`: download, idempotent load, re-index, ANALYZE, append to `data_coverage` table (month, vendor, row_count). SQL prompt states data range so the LLM never invents months. (TLC publishes in semi-annual batches — without this the dataset silently goes stale.)

---

## B. Backend / Pipeline Sharpens

### B9. Validator specifics (§5 step 5)
`sqlglot.parse(sql, dialect='postgres')` — require exactly 1 statement (parse_one silently ignores trailing junk); root must be Select/Union (WITH allowed); LIMIT injection via AST, or wrap `SELECT * FROM (...) t LIMIT 1000` for UNION queries. Dry-run with `EXPLAIN (FORMAT JSON)` — **NOT** EXPLAIN ANALYZE (that executes the query).

### B10. Concurrency guard + timeout taxonomy (§5 steps 6–7)
Second message on same session while one is in flight → 409 (prevents SSE/session races). Timeouts (PG 57014) and connection errors are infra errors — reported directly, NOT auto-healed (healing a slow query wastes 2 LLM calls).

### B11. NEW: Error taxonomy table (§5)
9 machine-readable codes: LLM_UNREACHABLE, LLM_RATE_LIMITED (auto-retry 3× w/ backoff), LLM_BAD_OUTPUT (re-prompt 1×), SQL_PARSE_ERROR / SQL_NOT_SELECT / SQL_EXEC_ERROR (heal ≤2), SQL_TIMEOUT (suggest narrower range, no heal), NO_DATA_RANGE (state actual data range), DB_UNAVAILABLE. Each with UI behavior + retry policy.

### B12. NEW: Prompt versioning (§5)
Every `prompts/` file carries `# vN` header; LLMClient logs prompt_version + model + token usage per call; P7 eval reports keyed by prompt version so score changes are attributable. Bump version on every prompt edit.

---

## C. Safety / Production

### C13. LAN exposure without auth (§6)
Anyone on your network can burn tokens/run queries. Mitigations: optional `APP_TOKEN` shared secret (off by default, one env var), per-IP rate limit (30 msg/min), log source IP. Document trust-on-LAN.

### C14. Token/cost budget (§6)
`LLM_DAILY_TOKEN_BUDGET` (default ~2M tokens); warn at 80%, hard-stop at 100%. ~4 LLM calls/question ≈ 15k tokens/question → a 50-question P7 round ≈ 1M tokens.

### C15. Backups (§6)
Taxi data is reproducible from TLC downloads (loader = source of truth), but **sessions DB is not** → weekly pg_dump / SQLite file copy.

### C16. Windows firewall + DHCP (§6)
First compose up prompts firewall — allow Private networks only. Laptop DHCP IP changes break LAN bookmarks → document `ipconfig` or static lease.

---

## D. Frontend / Testing / Phases

### D17. SSE via fetch+ReadableStream (§7)
Standard EventSource is GET-only; the message endpoint is POST. Use `fetch()` + ReadableStream, `data: {json}\n\n` frames, 15s keepalive, reconnect on disconnect.

### D18. Eval realism + phase fixes (§9, §10, §11, §12)
- CI smoke (10 questions) runs with mocked LLM; full 50-question P7 eval needs REAL provider, ~1M tokens/round, serialize calls ≥2s spacing (free-tier TPM limits), resume from checkpoint.
- **P1**: ≥18M rows (6 months), BRIN+btree, ANALYZE, load < 30 min, idempotent.
- **P2 split**: P2a = all code + mocked tests green (no provider needed); P2b = 10/10 against REAL provider.
- **P3**: define ≥10 known-bad SQL seed set (wrong column, missing table, syntax error, timeout) — otherwise "≥80% self-correct" is unmeasurable.
- **New risks**: WSL2 memory cap; free-tier TPM choking 3–5k-token prompts (trim few-shot, small model for classification, larger for generation); TLC semi-annual batches/schema drift.
- **§12 contradiction fix**: locked decision #7 says design for schema-retrieval from day one, but §12 lists RAG out of scope. Clarify: retrieval *hook* from day one, actual RAG only if tables grow.

---

## Decisions needed from owner

1. **Data range**: 6 months yellow (~20M rows, recommended) or 12 months (~41M rows, needs .wslconfig bump + ~7GB disk)?
2. **APP_TOKEN** for LAN: enable or leave off by default?
3. **Session store**: SQLite (auditor's recommendation — read-only PG role can't write sessions) — OK?
4. **P2a/P2b split** (build all code with mocked LLM first, test against real provider later) — OK?
5. **Provider**: still TBD — needed before P2b.