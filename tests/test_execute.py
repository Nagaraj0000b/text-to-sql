"""Tests for app.execute (read-only executor) and app.heal (auto-heal loop)."""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

from app.execute import (
    DbUnavailable,
    ExecutionResult,
    SqlExecError,
    SqlTimeout,
    execute_sql,
)
from app.heal import heal_loop

DATABASE_URL = os.getenv("DATABASE_URL", "")
requires_pg = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


# ---------------------------------------------------------------------------
# Unit tests for execute_sql (no real PostgreSQL required)
# ---------------------------------------------------------------------------


def test_execute_empty_database_url_raises_db_unavailable():
    with pytest.raises(DbUnavailable):
        execute_sql("", "SELECT 1")


def test_execute_blocks_non_select_at_app_level():
    with pytest.raises(SqlExecError, match="read-only validator"):
        execute_sql("postgresql://user:pass@localhost:5432/db", "DELETE FROM trips")


def test_execute_unreachable_db_raises_db_unavailable():
    with pytest.raises(DbUnavailable):
        execute_sql("postgresql://user:pass@127.0.0.1:1/nonexistent", "SELECT 1", timeout_s=1)


def test_execute_mocked_success_and_truncation():
    mock_cursor = MagicMock()
    mock_cursor.description = [("id",), ("name",)]
    # Return row_cap + 1 rows (4 rows when row_cap=3) to verify truncation detection.
    mock_cursor.fetchmany.return_value = [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
    mock_cursor.__enter__.return_value = mock_cursor

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    with patch("app.execute.psycopg2.connect", return_value=mock_conn) as mock_connect:
        result = execute_sql(
            "postgresql://ro:pw@localhost:5432/taxi",
            "SELECT id, name FROM zones",
            timeout_s=15,
            row_cap=3,
        )

    assert isinstance(result, ExecutionResult)
    assert result.columns == ["id", "name"]
    assert result.rows == [(1, "a"), (2, "b"), (3, "c")]
    assert result.row_count == 3
    assert result.truncated is True
    assert result.elapsed_ms >= 0.0

    # Verify statement_timeout and read-only options were passed to psycopg2.connect
    _, kwargs = mock_connect.call_args
    assert "statement_timeout=15000" in kwargs["options"]
    assert "default_transaction_read_only=on" in kwargs["options"]
    mock_cursor.fetchmany.assert_called_once_with(4)
    mock_conn.set_session.assert_called_once_with(readonly=True, autocommit=False)
    mock_conn.close.assert_called_once()


def test_execute_mocked_timeout_raises_sql_timeout():
    class _FakeTimeoutError(psycopg2.Error):
        pgcode = "57014"

    mock_cursor = MagicMock()
    mock_cursor.execute.side_effect = _FakeTimeoutError(
        "canceling statement due to statement timeout"
    )
    mock_cursor.__enter__.return_value = mock_cursor

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    with (
        patch("app.execute.psycopg2.connect", return_value=mock_conn),
        pytest.raises(SqlTimeout) as exc_info,
    ):
        execute_sql("postgresql://ro:pw@localhost:5432/taxi", "SELECT pg_sleep(60)")

    assert exc_info.value.pgcode == "57014"
    mock_conn.close.assert_called_once()


def test_execute_mocked_pg_error_raises_sql_exec_error():
    class _FakeUndefinedColumn(psycopg2.Error):
        pgcode = "42703"

    mock_cursor = MagicMock()
    mock_cursor.execute.side_effect = _FakeUndefinedColumn('column "nope" does not exist')
    mock_cursor.__enter__.return_value = mock_cursor

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    with (
        patch("app.execute.psycopg2.connect", return_value=mock_conn),
        pytest.raises(SqlExecError) as exc_info,
    ):
        execute_sql("postgresql://ro:pw@localhost:5432/taxi", "SELECT nope FROM trips")

    assert 'column "nope" does not exist' in exc_info.value.pg_error
    assert exc_info.value.pgcode == "42703"


# ---------------------------------------------------------------------------
# Real PostgreSQL integration tests (skipped cleanly when DATABASE_URL unset)
# ---------------------------------------------------------------------------


@requires_pg
def test_execute_real_pg_select_and_truncation():
    table_name = f"_p3_test_{uuid.uuid4().hex[:8]}"
    setup_conn = psycopg2.connect(DATABASE_URL)
    setup_conn.autocommit = True
    try:
        with setup_conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {table_name} (id INT, label TEXT)")
            cur.executemany(
                f"INSERT INTO {table_name} (id, label) VALUES (%s, %s)",
                [(i, f"row-{i}") for i in range(1, 6)],
            )

        res = execute_sql(
            DATABASE_URL,
            f"SELECT id, label FROM {table_name} ORDER BY id",
            timeout_s=10,
            row_cap=3,
        )
        assert res.columns == ["id", "label"]
        assert res.rows == [(1, "row-1"), (2, "row-2"), (3, "row-3")]
        assert res.row_count == 3
        assert res.truncated is True
        assert res.elapsed_ms >= 0.0
    finally:
        with setup_conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {table_name}")
        setup_conn.close()


@requires_pg
def test_execute_real_pg_timeout():
    with pytest.raises(SqlTimeout) as exc_info:
        execute_sql(DATABASE_URL, "SELECT pg_sleep(2)", timeout_s=0.1)
    assert exc_info.value.pgcode == "57014"


# ---------------------------------------------------------------------------
# Unit tests for heal_loop with fake LLM
# ---------------------------------------------------------------------------


class _FakeLLM:
    """Deterministic fake LLM returning scripted responses in sequence."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[Any] = []

    def __call__(self, prompt: str) -> str:
        self.calls.append(prompt)
        return self._responses.pop(0)


def test_heal_loop_heals_after_one_error():
    fake_llm = _FakeLLM(["```sql\nSELECT fare_amount FROM trips\n```"])
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT wrong_col FROM trips",
        pg_error='column "wrong_col" does not exist',
        llm=fake_llm,
        max_retries=2,
    )
    assert last_error == ""
    assert attempts == 1
    assert "fare_amount" in final_sql
    assert "LIMIT 1000" in final_sql
    assert len(fake_llm.calls) == 1
    assert "wrong_col" in fake_llm.calls[0]


def test_heal_loop_heals_on_second_attempt():
    fake_llm = _FakeLLM(
        [
            "DELETE FROM trips",  # rejected by validator on attempt 1
            "SELECT total_amount FROM trips",  # valid on attempt 2
        ]
    )
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT bad_col FROM trips",
        pg_error='column "bad_col" does not exist',
        llm=fake_llm,
        max_retries=2,
    )
    assert last_error == ""
    assert attempts == 2
    assert "total_amount" in final_sql
    assert "LIMIT 1000" in final_sql
    assert len(fake_llm.calls) == 2


def test_heal_loop_gives_up_after_max_retries():
    fake_llm = _FakeLLM(
        [
            "SELECT FROM WHERE",  # syntax error (attempt 1)
            "DROP TABLE trips",  # non-SELECT (attempt 2)
            "SELECT 1",  # must never be reached
        ]
    )
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT bad_col FROM trips",
        pg_error='column "bad_col" does not exist',
        llm=fake_llm,
        max_retries=2,
    )
    assert attempts == 2
    assert last_error != ""
    assert len(fake_llm.calls) == 2
    assert final_sql == "DROP TABLE trips"


def test_heal_loop_does_not_heal_timeout_exception():
    fake_llm = _FakeLLM(["SELECT 1"])
    err = SqlTimeout("canceling statement due to statement timeout")
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT COUNT(*) FROM trips",
        pg_error=err,
        llm=fake_llm,
        max_retries=2,
    )
    assert attempts == 0
    assert "timeout" in last_error.lower()
    assert final_sql == "SELECT COUNT(*) FROM trips"
    assert len(fake_llm.calls) == 0


def test_heal_loop_does_not_heal_timeout_string():
    fake_llm = _FakeLLM(["SELECT 1"])
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT pg_sleep(60)",
        pg_error="ERROR: canceling statement due to statement timeout (57014)",
        llm=fake_llm,
        max_retries=2,
    )
    assert attempts == 0
    assert "57014" in last_error
    assert final_sql == "SELECT pg_sleep(60)"
    assert len(fake_llm.calls) == 0


def test_heal_loop_does_not_heal_connection_error():
    fake_llm = _FakeLLM(["SELECT 1"])
    err = DbUnavailable("could not connect to server: Connection refused")
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT 1 FROM trips",
        pg_error=err,
        llm=fake_llm,
        max_retries=2,
    )
    assert attempts == 0
    assert "connect" in last_error.lower()
    assert final_sql == "SELECT 1 FROM trips"
    assert len(fake_llm.calls) == 0


def test_heal_loop_supports_chat_method_interface():
    class _ChatClient:
        def __init__(self) -> None:
            self.messages_seen: list[list[dict[str, str]]] = []

        def chat(self, messages: list[dict[str, str]]) -> dict[str, str]:
            self.messages_seen.append(messages)
            return {"content": "SELECT trip_distance FROM trips"}

    client = _ChatClient()
    final_sql, attempts, last_error = heal_loop(
        bad_sql="SELECT dist FROM trips",
        pg_error='column "dist" does not exist',
        llm=client,
    )
    assert last_error == ""
    assert attempts == 1
    assert "trip_distance" in final_sql
    assert len(client.messages_seen) == 1
