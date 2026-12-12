"""Unit tests for app.validate (SQL AST allowlist, LIMIT injection, EXPLAIN dry-run)."""

from __future__ import annotations

from typing import Self

import psycopg2
import pytest

from app.validate import DEFAULT_LIMIT, ValidationResult, explain_check, validate_sql

# --- Valid read-only queries & LIMIT injection ---


def test_valid_select_passes_and_gets_limit():
    res = validate_sql("SELECT vendor_id, total_amount FROM trips")
    assert isinstance(res, ValidationResult)
    assert res.ok is True
    assert res.reason == ""
    assert f"LIMIT {DEFAULT_LIMIT}" in res.sql


def test_valid_select_with_trailing_semicolon_passes():
    res = validate_sql("SELECT COUNT(*) FROM trips;")
    assert res.ok is True
    assert f"LIMIT {DEFAULT_LIMIT}" in res.sql


def test_select_with_existing_limit_is_preserved():
    res = validate_sql("SELECT * FROM trips LIMIT 25")
    assert res.ok is True
    assert "LIMIT 25" in res.sql
    assert f"LIMIT {DEFAULT_LIMIT}" not in res.sql


def test_select_with_fetch_first_is_preserved():
    res = validate_sql("SELECT * FROM trips FETCH FIRST 10 ROWS ONLY")
    assert res.ok is True
    assert f"LIMIT {DEFAULT_LIMIT}" not in res.sql


def test_union_without_limit_is_wrapped():
    res = validate_sql("SELECT 1 AS a UNION SELECT 2 AS a")
    assert res.ok is True
    upper = res.sql.upper()
    assert upper.startswith("SELECT * FROM (")
    assert "UNION" in upper
    assert f"LIMIT {DEFAULT_LIMIT}" in upper


def test_union_all_without_limit_is_wrapped():
    res = validate_sql("SELECT id FROM t1 UNION ALL SELECT id FROM t2")
    assert res.ok is True
    upper = res.sql.upper()
    assert upper.startswith("SELECT * FROM (")
    assert "UNION ALL" in upper
    assert f"LIMIT {DEFAULT_LIMIT}" in upper


def test_union_with_existing_limit_is_not_rewrapped():
    res = validate_sql("SELECT 1 AS a UNION SELECT 2 AS a LIMIT 5")
    assert res.ok is True
    assert not res.sql.upper().startswith("SELECT * FROM (")
    assert "LIMIT 5" in res.sql


def test_with_cte_select_allowed_and_gets_limit():
    sql = (
        "WITH daily AS (SELECT date_trunc('day', pickup_datetime) AS d, COUNT(*) AS n "
        "FROM trips GROUP BY 1) "
        "SELECT d, n FROM daily ORDER BY d DESC"
    )
    res = validate_sql(sql)
    assert res.ok is True
    assert res.sql.upper().startswith("WITH ")
    assert f"LIMIT {DEFAULT_LIMIT}" in res.sql


# --- Non-SELECT and dangerous statements rejected ---


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DELETE FROM trips WHERE fare_amount < 0",
        "UPDATE trips SET total_amount = 0",
        "DROP TABLE trips",
        "INSERT INTO trips (vendor_id) VALUES (1)",
        "ALTER TABLE trips ADD COLUMN x INT",
        "CREATE TABLE evil (id INT)",
        "TRUNCATE TABLE trips",
        "COPY trips TO STDOUT",
        "GRANT ALL ON trips TO public",
    ],
)
def test_non_select_statements_rejected(bad_sql: str):
    res = validate_sql(bad_sql)
    assert res.ok is False
    assert res.reason != ""


def test_data_modifying_cte_rejected():
    sql = "WITH wiped AS (DELETE FROM trips RETURNING *) SELECT * FROM wiped"
    res = validate_sql(sql)
    assert res.ok is False
    assert "Delete" in res.reason or "Forbidden" in res.reason


def test_select_into_rejected():
    res = validate_sql("SELECT * INTO new_trips FROM trips")
    assert res.ok is False
    assert "Into" in res.reason or "Forbidden" in res.reason


def test_select_for_update_rejected():
    res = validate_sql("SELECT * FROM trips LIMIT 10 FOR UPDATE")
    assert res.ok is False
    assert "Lock" in res.reason or "Forbidden" in res.reason


# --- Multi-statement, trailing junk, empty, syntax errors ---


def test_two_statements_rejected():
    res = validate_sql("SELECT 1; SELECT 2")
    assert res.ok is False
    assert "Multiple" in res.reason


def test_select_then_drop_rejected():
    res = validate_sql("SELECT * FROM trips; DROP TABLE trips")
    assert res.ok is False
    assert "Multiple" in res.reason


def test_trailing_junk_after_semicolon_rejected():
    res = validate_sql("SELECT 1; garbage_tokens")
    assert res.ok is False
    assert "Multiple" in res.reason or "syntax" in res.reason.lower()


@pytest.mark.parametrize("empty_sql", ["", "   ", "\n\t  ", ";"])
def test_empty_and_whitespace_rejected(empty_sql: str):
    res = validate_sql(empty_sql)
    assert res.ok is False
    assert "Empty" in res.reason


def test_syntax_error_rejected():
    res = validate_sql("SELECT FROM WHERE")
    assert res.ok is False
    assert "syntax" in res.reason.lower()


def test_invalid_default_limit_raises():
    with pytest.raises(ValueError):
        validate_sql("SELECT 1", default_limit=0)


# --- explain_check ---


class _FakeCursor:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.executed: list[str] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self.executed.append(sql)
        if self.error is not None:
            raise self.error

    def fetchall(self) -> list[tuple[str]]:
        return [('[{"Plan": {"Node Type": "Seq Scan"}}]',)]


class _FakeConnection:
    def __init__(self, error: Exception | None = None) -> None:
        self.cursor_obj = _FakeCursor(error=error)
        self.rolled_back = False

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def rollback(self) -> None:
        self.rolled_back = True


def test_explain_check_uses_explain_format_json_not_analyze():
    conn = _FakeConnection()
    ok, err = explain_check(conn, "SELECT 1 LIMIT 1000")
    assert ok is True
    assert err == ""
    assert len(conn.cursor_obj.executed) == 1
    issued = conn.cursor_obj.executed[0]
    assert issued.startswith("EXPLAIN (FORMAT JSON) ")
    assert "ANALYZE" not in issued.upper()


def test_explain_check_returns_pg_error_and_rolls_back():
    conn = _FakeConnection(error=psycopg2.ProgrammingError('column "bad_col" does not exist'))
    ok, err = explain_check(conn, "SELECT bad_col FROM trips LIMIT 1000")
    assert ok is False
    assert 'column "bad_col" does not exist' in err
    assert conn.rolled_back is True
