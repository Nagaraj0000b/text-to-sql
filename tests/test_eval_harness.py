"""Tests for eval/run_eval.py — mocked LLM, no network, no database required."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from eval.run_eval import (
    QuestionResult,
    load_checkpoint,
    load_questions,
    score_result,
    write_reports,
)


class FakeLLM:
    """Minimal stand-in for LLMClient with canned responses."""

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[list] = []

    def chat(self, messages):
        self.calls.append(messages)
        return self.responses.pop(0) if self.responses else "SELECT 1;"

    def close(self):
        pass


def test_load_questions_parses_all():
    questions = load_questions(REPO_ROOT / "eval" / "questions.jsonl")
    assert len(questions) == 50
    ids = {q["id"] for q in questions}
    assert ids == set(range(1, 51))
    for q in questions:
        assert q["question"].strip()
        assert isinstance(q["expected_tables"], list)
        assert isinstance(q["expected_keywords"], list)


def test_score_perfect():
    q = {"expected_tables": ["trips"], "expected_keywords": ["vendor", "total_amount"]}
    tables_ok, kw_ok, score = score_result(q, "SELECT vendor, SUM(total_amount) FROM trips GROUP BY vendor", True, 2)
    assert tables_ok and kw_ok
    assert score == 3


def test_score_no_execution():
    q = {"expected_tables": ["trips"], "expected_keywords": ["count"]}
    tables_ok, kw_ok, score = score_result(q, "SELECT count(*) FROM trips", False, 0)
    assert tables_ok
    assert kw_ok
    assert score == 1  # executed=0, tables=1, keywords need row_count>0


def test_score_empty_result_loses_keyword_point():
    q = {"expected_tables": ["trips"], "expected_keywords": ["vendor"]}
    _, kw_ok, score = score_result(q, "SELECT vendor FROM trips WHERE 1=0", True, 0)
    assert kw_ok  # keywords present in SQL
    assert score == 2  # executed + tables, but no rows -> no keyword point


def test_score_missing_table():
    q = {"expected_tables": ["trips", "taxi_zones"], "expected_keywords": ["zone"]}
    tables_ok, kw_ok, score = score_result(q, "SELECT zone, count(*) FROM trips GROUP BY zone", True, 5)
    assert not tables_ok  # taxi_zones not referenced
    assert kw_ok
    assert score == 2


def test_score_missing_keyword():
    q = {"expected_tables": ["trips"], "expected_keywords": ["vendor", "date_trunc"]}
    _, kw_ok, score = score_result(q, "SELECT vendor, sum(total_amount) FROM trips", True, 3)
    assert not kw_ok
    assert score == 2


def test_score_zero():
    q = {"expected_tables": ["trips"], "expected_keywords": ["count"]}
    _, _, score = score_result(q, "", False, 0)
    assert score == 0


def test_checkpoint_roundtrip(tmp_path):
    cp = tmp_path / "cp.jsonl"
    rec = QuestionResult(
        id=1, question="q", sql="SELECT 1", executed=True, row_count=1,
        tables_ok=True, keywords_ok=True, score=3, elapsed_ms=10.0,
    ).to_dict()
    with cp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    loaded = load_checkpoint(cp)
    assert loaded[1]["score"] == 3
    assert loaded[1]["question"] == "q"


def test_write_reports(tmp_path, monkeypatch):
    import eval.run_eval as mod
    monkeypatch.setattr(mod, "REPORT_PATH", tmp_path / "report.md")
    monkeypatch.setattr(mod, "FAILURES_PATH", tmp_path / "failures.md")
    results = [
        QuestionResult(id=1, question="good q", sql="SELECT count(*) FROM trips",
                       executed=True, row_count=1, tables_ok=True, keywords_ok=True,
                       score=3, elapsed_ms=100.0),
        QuestionResult(id=2, question="bad q", sql="SELECT * FROM nope",
                       executed=False, row_count=0, tables_ok=False, keywords_ok=False,
                       score=0, elapsed_ms=50.0, error="SqlExecError: relation nope does not exist"),
    ]
    write_reports(results)
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    failures = (tmp_path / "failures.md").read_text(encoding="utf-8")
    assert "50.0%" in report  # 1/2 passing
    assert "FAIL" in report  # below 95% gate
    assert "bad q" in failures
    assert "good q" not in failures


def test_run_one_with_fake_llm(monkeypatch):
    import eval.run_eval as mod

    class FakeExecResult:
        row_count = 3
        elapsed_ms = 12.0

    calls = {}

    def fake_execute(database_url, sql, **kw):
        calls["sql"] = sql
        return FakeExecResult()

    monkeypatch.setattr(mod, "execute_sql", fake_execute)
    llm = FakeLLM(["```sql\nSELECT vendor, count(*) AS n FROM trips GROUP BY vendor;\n```"])
    q = {"id": 99, "question": "trips per vendor", "expected_tables": ["trips"],
         "expected_keywords": ["vendor", "count"]}
    result = mod.run_one(q, llm, "postgresql://fake", "trips schema text")
    assert result.executed
    assert result.row_count == 3
    assert result.score == 3
    assert "vendor" in result.sql.lower()


def test_run_one_validation_failure_scores_low(monkeypatch):
    import eval.run_eval as mod

    def fake_execute(database_url, sql, **kw):
        raise AssertionError("should not execute invalid SQL")

    monkeypatch.setattr(mod, "execute_sql", fake_execute)
    llm = FakeLLM(["INSERT INTO trips VALUES (1);"])
    q = {"id": 98, "question": "insert a row", "expected_tables": ["trips"],
         "expected_keywords": ["insert"]}
    result = mod.run_one(q, llm, "postgresql://fake", "trips schema text")
    assert not result.executed
    assert result.score <= 1
    assert result.error is not None


def test_run_one_exec_error_no_heal_llm_exhausted(monkeypatch):
    import eval.run_eval as mod
    from app.execute import SqlExecError

    def fake_execute(database_url, sql, **kw):
        raise SqlExecError('column "nope" does not exist')

    monkeypatch.setattr(mod, "execute_sql", fake_execute)
    llm = FakeLLM([
        "SELECT vendor FROM trips",          # initial generation
        "SELECT vendor FROM trips GROUP BY vendor",  # heal attempt 1
        "SELECT vendor, count(*) FROM trips GROUP BY vendor",  # heal attempt 2
    ])
    q = {"id": 97, "question": "vendor counts", "expected_tables": ["trips"],
         "expected_keywords": ["vendor"]}
    result = mod.run_one(q, llm, "postgresql://fake", "trips schema text")
    assert not result.executed
    # heal_loop returns the first SQL that passes static validation (attempts=1);
    # the healed SQL still fails at execution since our fake always raises.
    assert result.heal_attempts == 1
    assert result.score <= 2