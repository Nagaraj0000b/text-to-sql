"""Seeded failure set tests (PLAN.md §10 P3 acceptance gate).

Verifies at least 10 known-bad SQL strings covering:
- wrong column name (caught by explain_check)
- missing table (caught by explain_check)
- type mismatch (caught by explain_check)
- syntax errors (caught by validate_sql)
- bare UNION without LIMIT (normalized & wrapped by validate_sql)
- multi-statement injection & trailing junk (blocked by validate_sql)
- non-SELECT write/DDL statements & data-modifying CTEs (always blocked by validate_sql)
- timeout errors (never retried by heal_loop)
"""

from __future__ import annotations

from typing import Self

import psycopg2
import pytest

from app.execute import SqlTimeout
from app.heal import heal_loop
from app.validate import explain_check, validate_sql


class _SeededExplainConn:
    """Fake PostgreSQL connection simulating EXPLAIN (FORMAT JSON) schema errors."""

    def __init__(self, pg_error: str | None = None) -> None:
        self.pg_error = pg_error
        self.rolled_back = False

    def cursor(self) -> _SeededExplainConn:
        return self

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        assert sql.startswith("EXPLAIN (FORMAT JSON) ")
        assert "ANALYZE" not in sql.upper()
        if self.pg_error is not None:
            raise psycopg2.ProgrammingError(self.pg_error)

    def fetchall(self) -> list[tuple[str]]:
        return [('[{"Plan": {}}]',)]

    def rollback(self) -> None:
        self.rolled_back = True


# ---------------------------------------------------------------------------
# Seeded failure set (>= 10 known-bad SQL strings)
# ---------------------------------------------------------------------------

SEEDED_VALIDATOR_FAILURES: list[tuple[str, str, str]] = [
    # (case_id, bad_sql, expected_category_substring)
    (
        "syntax_missing_table_after_from",
        "SELECT * FROM WHERE fare_amount > 10",
        "syntax",
    ),
    (
        "syntax_unclosed_paren",
        "SELECT COUNT(* FROM trips",
        "syntax",
    ),
    (
        "multi_statement_drop_injection",
        "SELECT * FROM trips; DROP TABLE trips",
        "multiple",
    ),
    (
        "trailing_junk_after_semicolon",
        "SELECT fare_amount FROM trips; unexpected_junk",
        "multiple",
    ),
    (
        "delete_statement",
        "DELETE FROM trips WHERE passenger_count = 0",
        "only select",
    ),
    (
        "update_statement",
        "UPDATE trips SET fare_amount = 0 WHERE fare_amount < 0",
        "only select",
    ),
    (
        "drop_table_statement",
        "DROP TABLE taxi_zones",
        "only select",
    ),
    (
        "insert_statement",
        "INSERT INTO taxi_zones (location_id, zone) VALUES (999, 'Evil')",
        "only select",
    ),
    (
        "data_modifying_cte",
        "WITH d AS (DELETE FROM trips RETURNING *) SELECT * FROM d",
        "forbidden",
    ),
]


SEEDED_EXPLAIN_FAILURES: list[tuple[str, str, str, str]] = [
    # (case_id, bad_sql, simulated_pg_error, expected_error_substring)
    (
        "wrong_column_name",
        "SELECT nonexistent_fare FROM trips",
        'ERROR:  column "nonexistent_fare" does not exist',
        "does not exist",
    ),
    (
        "missing_table",
        "SELECT * FROM ghost_trips_table",
        'ERROR:  relation "ghost_trips_table" does not exist',
        "relation",
    ),
    (
        "type_mismatch_in_where",
        "SELECT * FROM trips WHERE pickup_datetime = 12345",
        "ERROR:  operator does not exist: timestamp without time zone = integer",
        "operator does not exist",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "bad_sql", "expected_category"),
    SEEDED_VALIDATOR_FAILURES,
    ids=[c[0] for c in SEEDED_VALIDATOR_FAILURES],
)
def test_seeded_validator_rejections(case_id: str, bad_sql: str, expected_category: str):
    """Every seeded syntax/multi-statement/non-SELECT failure is blocked by validate_sql."""
    result = validate_sql(bad_sql)
    assert result.ok is False, f"{case_id} should have been rejected"
    assert expected_category in result.reason.lower(), (
        f"{case_id}: expected category {expected_category!r} in reason {result.reason!r}"
    )


@pytest.mark.parametrize(
    ("case_id", "bad_sql", "pg_error", "expected_substr"),
    SEEDED_EXPLAIN_FAILURES,
    ids=[c[0] for c in SEEDED_EXPLAIN_FAILURES],
)
def test_seeded_explain_failures(
    case_id: str, bad_sql: str, pg_error: str, expected_substr: str
):
    """Schema/type errors pass AST validation and are caught by EXPLAIN (FORMAT JSON)."""
    val = validate_sql(bad_sql)
    assert val.ok is True, f"{case_id} should pass syntax/allowlist validation first"
    assert "LIMIT 1000" in val.sql

    conn = _SeededExplainConn(pg_error=pg_error)
    ok, err = explain_check(conn, val.sql)
    assert ok is False
    assert expected_substr in err.lower()
    assert conn.rolled_back is True


def test_seeded_bare_union_without_limit_is_wrapped():
    """Seeded case: bare UNION without LIMIT must be safely wrapped with LIMIT 1000."""
    sql = (
        "SELECT pickup_location_id FROM trips_yellow "
        "UNION "
        "SELECT pickup_location_id FROM trips_green"
    )
    res = validate_sql(sql)
    assert res.ok is True
    assert res.sql.upper().startswith("SELECT * FROM (")
    assert "LIMIT 1000" in res.sql


def test_seeded_timeout_is_not_healed():
    """Seeded case: timeout (57014) is an infra error and must never trigger LLM heal."""
    calls: list[str] = []

    def _never_called_llm(prompt: str) -> str:
        calls.append(prompt)
        return "SELECT 1"

    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT * FROM trips ORDER BY total_amount DESC",
        pg_error=SqlTimeout("canceling statement due to statement timeout"),
        llm=_never_called_llm,
        max_retries=2,
    )
    assert attempts == 0
    assert "timeout" in last_error.lower()
    assert calls == []
    assert "trips" in final_sql


def test_seeded_healable_failures_self_correct_above_80_percent():
    """Verify heal_loop self-corrects >= 80% of healable seeded schema/syntax errors."""
    healable_cases = [
        (
            "SELECT nonexistent_fare FROM trips",
            'column "nonexistent_fare" does not exist',
            "SELECT fare_amount FROM trips",
        ),
        (
            "SELECT * FROM ghost_trips_table",
            'relation "ghost_trips_table" does not exist',
            "SELECT * FROM trips",
        ),
        (
            "SELECT * FROM trips WHERE pickup_datetime = 12345",
            "operator does not exist: timestamp without time zone = integer",
            "SELECT * FROM trips WHERE pickup_datetime >= '2024-01-01'",
        ),
        (
            "SELECT * FROM WHERE fare_amount > 10",
            "SQL syntax error",
            "SELECT fare_amount FROM trips WHERE fare_amount > 10",
        ),
        (
            "SELECT COUNT(* FROM trips",
            "SQL syntax error",
            "SELECT COUNT(*) FROM trips",
        ),
    ]

    healed = 0
    for bad_sql, err, fixed_sql in healable_cases:
        final_sql, attempts, last_error = heal_loop(
            bad_sql=bad_sql,
            pg_error=err,
            llm=lambda _prompt, target=fixed_sql: target,
            max_retries=2,
            check_fn=lambda s: explain_check(_SeededExplainConn(pg_error=None), s),
        )
        if last_error == "" and attempts <= 2 and "LIMIT 1000" in final_sql:
            healed += 1

    assert healed / len(healable_cases) >= 0.8
