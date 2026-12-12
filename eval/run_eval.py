"""P7 evaluation harness: run 50 hand-written questions through the real pipeline.

Pipeline per question: generate_sql (real LLM) -> validate_sql -> execute_sql
against PostgreSQL, with heal_loop on execution errors.

Scoring (0-3):
  +1 query executed successfully (after optional healing)
  +1 all expected tables referenced in the final SQL
  +1 all expected keywords present in the SQL AND non-empty result set

Gate: >=95% of questions must score 2 or 3.

Usage:
    python eval/run_eval.py                 # full run, resumes from checkpoint
    python eval/run_eval.py --reset         # clear checkpoint, start over
    python eval/run_eval.py --limit 5       # only first N questions (smoke)

Env: DATABASE_URL, LLM_BASE_URL, LLM_API_KEY, LLM_MODEL (see .env).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.execute import DbUnavailable, SqlExecError, SqlTimeout, execute_sql
from app.heal import heal_loop
from app.llm import LLMClient
from app.schema_context import build_schema_text
from app.sqlgen import TAXI_SCHEMA, generate_sql
from app.validate import validate_sql

QUESTIONS_PATH = REPO_ROOT / "eval" / "questions.jsonl"
CHECKPOINT_PATH = REPO_ROOT / "eval" / "eval_checkpoint.jsonl"
REPORT_PATH = REPO_ROOT / "eval" / "report.md"
FAILURES_PATH = REPO_ROOT / "eval" / "failures.md"

MIN_PACING_S = 2.0
PASS_THRESHOLD = 2
PASS_RATE_GATE = 0.95


@dataclass
class QuestionResult:
    id: int
    question: str
    sql: str
    executed: bool
    row_count: int
    tables_ok: bool
    keywords_ok: bool
    score: int
    elapsed_ms: float
    error: str | None = None
    heal_attempts: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "question": self.question,
            "sql": self.sql,
            "executed": self.executed,
            "row_count": self.row_count,
            "tables_ok": self.tables_ok,
            "keywords_ok": self.keywords_ok,
            "score": self.score,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
            "heal_attempts": self.heal_attempts,
        }


def load_questions(path: Path = QUESTIONS_PATH) -> list[dict]:
    questions = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                questions.append(json.loads(line))
    return questions


def load_checkpoint(path: Path = CHECKPOINT_PATH) -> dict[int, dict]:
    results: dict[int, dict] = {}
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rec = json.loads(line)
                    results[rec["id"]] = rec
    return results


def append_checkpoint(record: dict, path: Path = CHECKPOINT_PATH) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def score_result(
    question: dict,
    sql: str,
    executed: bool,
    row_count: int,
) -> tuple[bool, bool, int]:
    """Return (tables_ok, keywords_ok, score 0-3)."""
    sql_lower = sql.lower()
    expected_tables = [t.lower() for t in question.get("expected_tables", [])]
    expected_keywords = [k.lower() for k in question.get("expected_keywords", [])]

    tables_ok = bool(expected_tables) and all(t in sql_lower for t in expected_tables)
    keywords_ok = bool(expected_keywords) and all(k in sql_lower for k in expected_keywords)

    score = 0
    if executed:
        score += 1
    if tables_ok:
        score += 1
    if keywords_ok and row_count > 0:
        score += 1
    return tables_ok, keywords_ok, score


def run_one(
    question: dict,
    llm: LLMClient,
    database_url: str,
    schema_text: str,
) -> QuestionResult:
    qid = question["id"]
    q_text = question["question"]
    t0 = time.monotonic()
    error: str | None = None
    heal_attempts = 0
    executed = False
    row_count = 0
    final_sql = ""

    try:
        raw = generate_sql(q_text, schema_text, llm=llm)
        from app.sqlgen import extract_sql

        sql = extract_sql(raw)
        validation = validate_sql(sql)
        if not validation.ok:
            raise SqlExecError(f"validation failed: {validation.reason}")
        final_sql = validation.sql

        try:
            result = execute_sql(database_url, final_sql)
            executed = True
            row_count = result.row_count
        except (SqlExecError, SqlTimeout, DbUnavailable) as exc:
            if isinstance(exc, (SqlTimeout, DbUnavailable)):
                raise
            healed_sql, attempts, _ = heal_loop(final_sql, exc, llm, schema_text=schema_text)
            heal_attempts = attempts
            retry = validate_sql(healed_sql)
            if retry.ok:
                final_sql = retry.sql
                result = execute_sql(database_url, final_sql)
                executed = True
                row_count = result.row_count
            else:
                raise
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        if not final_sql:
            final_sql = raw if "raw" in dir() else ""

    tables_ok, keywords_ok, score = score_result(question, final_sql, executed, row_count)
    elapsed_ms = (time.monotonic() - t0) * 1000
    return QuestionResult(
        id=qid,
        question=q_text,
        sql=final_sql,
        executed=executed,
        row_count=row_count,
        tables_ok=tables_ok,
        keywords_ok=keywords_ok,
        score=score,
        elapsed_ms=elapsed_ms,
        error=error,
        heal_attempts=heal_attempts,
    )


def write_reports(results: list[QuestionResult]) -> None:
    total = len(results)
    passing = sum(1 for r in results if r.score >= PASS_THRESHOLD)
    pass_rate = passing / total if total else 0.0
    avg_score = sum(r.score for r in results) / total if total else 0.0
    avg_ms = sum(r.elapsed_ms for r in results) / total if total else 0.0
    healed = sum(1 for r in results if r.heal_attempts > 0)
    gate = "PASS" if pass_rate >= PASS_RATE_GATE else "FAIL"

    lines = [
        "# Text-to-SQL Evaluation Report",
        "",
        f"- Questions: **{total}**",
        f"- Passing (score >= {PASS_THRESHOLD}): **{passing}** ({pass_rate:.1%})",
        f"- Gate (>= {PASS_RATE_GATE:.0%} passing): **{gate}**",
        f"- Average score: **{avg_score:.2f} / 3**",
        f"- Average latency: **{avg_ms:.0f} ms**",
        f"- Questions healed by auto-retry: **{healed}**",
        "",
        "| ID | Score | Executed | Rows | Tables | Keywords | Latency (ms) | Question |",
        "|---:|------:|----------|-----:|--------|----------|-------------:|----------|",
    ]
    for r in results:
        lines.append(
            f"| {r.id} | {r.score}/3 | {'yes' if r.executed else 'no'} | {r.row_count} "
            f"| {'ok' if r.tables_ok else 'MISS'} | {'ok' if r.keywords_ok else 'MISS'} "
            f"| {r.elapsed_ms:.0f} | {r.question[:60]} |"
        )
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    failures = [r for r in results if r.score < PASS_THRESHOLD]
    flines = ["# Evaluation Failures (score < 2)", ""]
    if not failures:
        flines.append("No failures. ")
    for r in failures:
        flines += [
            f"## Q{r.id}: {r.question}",
            "",
            f"- Score: {r.score}/3 | executed: {r.executed} | rows: {r.row_count}",
            f"- Tables ok: {r.tables_ok} | keywords ok: {r.keywords_ok}",
            f"- Error: {r.error or 'none'}",
            f"- Heal attempts: {r.heal_attempts}",
            "",
            "```sql",
            r.sql or "(no SQL produced)",
            "```",
            "",
        ]
    FAILURES_PATH.write_text("\n".join(flines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="clear checkpoint first")
    parser.add_argument("--limit", type=int, default=None, help="only run first N questions")
    parser.add_argument(
        "--ids",
        default=None,
        help="comma-separated question ids to (re)run, e.g. --ids 31,34,35; "
        "stale checkpoint entries for those ids are discarded",
    )
    args = parser.parse_args(argv)

    # Load repo .env if present (real env vars still take precedence).
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file)
        except ImportError:
            pass

    if args.reset and CHECKPOINT_PATH.exists():
        CHECKPOINT_PATH.unlink()

    database_url = os.environ.get("DATABASE_URL", "")
    base_url = os.environ.get("LLM_BASE_URL", "")
    api_key = os.environ.get("LLM_API_KEY", "")
    model = os.environ.get("LLM_MODEL", "auto")
    if not (database_url and base_url and api_key):
        print("ERROR: set DATABASE_URL, LLM_BASE_URL, LLM_API_KEY in .env", file=sys.stderr)
        return 2

    questions = load_questions()
    if args.ids:
        wanted = {int(x) for x in args.ids.split(",") if x.strip()}
        questions = [q for q in questions if q["id"] in wanted]
    if args.limit:
        questions = questions[: args.limit]

    checkpoint = load_checkpoint()
    if args.ids:
        for qid in wanted:  # noqa: F821 — defined above when --ids is set
            checkpoint.pop(qid, None)
    # Schema comes from the live database (whatever DATABASE_URL points at),
    # falling back to the static taxi fixture only if introspection fails.
    try:
        from app.schema_context import introspect

        tables = introspect(database_url)
        schema_text = build_schema_text(tables) if tables else build_schema_text(TAXI_SCHEMA)
    except Exception:  # noqa: BLE001
        schema_text = build_schema_text(TAXI_SCHEMA)
    llm = LLMClient(base_url, api_key, model)

    results: list[QuestionResult] = []
    try:
        for i, q in enumerate(questions):
            qid = q["id"]
            if qid in checkpoint:
                rec = checkpoint[qid]
                results.append(
                    QuestionResult(
                        id=rec["id"],
                        question=rec["question"],
                        sql=rec["sql"],
                        executed=rec["executed"],
                        row_count=rec["row_count"],
                        tables_ok=rec["tables_ok"],
                        keywords_ok=rec["keywords_ok"],
                        score=rec["score"],
                        elapsed_ms=rec["elapsed_ms"],
                        error=rec.get("error"),
                        heal_attempts=rec.get("heal_attempts", 0),
                    )
                )
                continue
            if i > 0:
                time.sleep(MIN_PACING_S)
            print(f"[{i + 1}/{len(questions)}] Q{qid}: {q['question'][:60]} ...", flush=True)
            result = run_one(q, llm, database_url, schema_text)
            append_checkpoint(result.to_dict())
            results.append(result)
            print(f"    score {result.score}/3, rows {result.row_count}, {result.elapsed_ms:.0f}ms", flush=True)
    finally:
        llm.close()

    write_reports(results)
    passing = sum(1 for r in results if r.score >= PASS_THRESHOLD)
    print(
        f"\nDone: {passing}/{len(results)} passing (score >= {PASS_THRESHOLD}). "
        f"Report: {REPORT_PATH}"
    )
    return 0 if passing / max(len(results), 1) >= PASS_RATE_GATE else 1


if __name__ == "__main__":
    raise SystemExit(main())