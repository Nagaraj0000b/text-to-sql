"""Read-only PostgreSQL SQL executor with statement timeout and row cap.

This module implements the Phase P3 execution layer defined in ``PLAN.md`` (§5–§6):
- Enforces read-only queries at **both** the application level (via :func:`validate_sql`)
  and the PostgreSQL session level (``default_transaction_read_only=on``).
- Enforces a per-statement timeout (default 30s) via PostgreSQL's ``statement_timeout``
  connection option.
- Fetches at most ``row_cap + 1`` rows so callers know whether results were truncated
  without pulling unbounded data into memory.
- Maps database errors onto typed exceptions: :class:`SqlTimeout` (PG ``57014``),
  :class:`SqlExecError` (all other SQL/PG execution errors), and :class:`DbUnavailable`
  (connection failures).
"""

from __future__ import annotations

import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import psycopg2
from psycopg2 import errors as pg_errors

from app.validate import validate_sql

DEFAULT_TIMEOUT_S = 30
DEFAULT_ROW_CAP = 1000
DEFAULT_CONNECT_TIMEOUT_S = 5
PG_QUERY_CANCELED_CODE = "57014"


class SqlTimeout(Exception):
    """Raised when a PostgreSQL query exceeds ``statement_timeout`` (SQLSTATE 57014).

    Attributes:
        pg_error: Raw PostgreSQL error message.
        pgcode: PostgreSQL SQLSTATE code (always ``"57014"``).
    """

    def __init__(self, pg_error: str, pgcode: str = PG_QUERY_CANCELED_CODE) -> None:
        self.pg_error = pg_error
        self.pgcode = pgcode
        super().__init__(pg_error)


class SqlExecError(Exception):
    """Raised when a SQL statement fails validation or PostgreSQL execution.

    Attributes:
        pg_error: Exact PostgreSQL or validator error message (suitable for auto-heal).
        pgcode: Optional PostgreSQL SQLSTATE code if raised by the database.
    """

    def __init__(self, pg_error: str, pgcode: str | None = None) -> None:
        self.pg_error = pg_error
        self.pgcode = pgcode
        super().__init__(pg_error)


class DbUnavailable(Exception):
    """Raised when the PostgreSQL server cannot be reached or the connection drops.

    Attributes:
        reason: Human-readable description of the connectivity failure.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ExecutionResult:
    """Structured result of executing a read-only SQL query.

    Attributes:
        columns: Ordered list of result column names.
        rows: List of result rows (each a tuple of column values), capped at ``row_cap``.
        row_count: Number of rows returned in ``rows`` (``<= row_cap``).
        elapsed_ms: Query execution wall-clock duration in milliseconds.
        truncated: ``True`` if the query produced more than ``row_cap`` rows.
    """

    columns: list[str]
    rows: list[tuple[Any, ...]]
    row_count: int
    elapsed_ms: float
    truncated: bool = False


def execute_sql(
    database_url: str,
    sql: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    row_cap: int = DEFAULT_ROW_CAP,
) -> ExecutionResult:
    """Execute a read-only SQL query against PostgreSQL with timeout and row cap.

    Strategy:
        1. Validate inputs and enforce read-only SELECT allowlist at the app level
           before opening a database connection.
        2. Connect with ``options="-c statement_timeout=<ms> -c default_transaction_read_only=on"``
           so PostgreSQL enforces both the timeout and read-only session guarantee.
        3. Execute the query and fetch ``row_cap + 1`` rows to detect truncation without
           materializing arbitrarily large result sets.
        4. Roll back and close the connection cleanly in ``finally``.

    Args:
        database_url: PostgreSQL connection URI or libpq DSN string.
        sql: Read-only SELECT SQL query to execute.
        timeout_s: Maximum query duration in seconds. Defaults to 30.
        row_cap: Maximum number of rows to return. Defaults to 1000.

    Returns:
        An :class:`ExecutionResult` containing column names, rows, row count,
        elapsed time in milliseconds, and truncation flag.

    Raises:
        ValueError: If *timeout_s* or *row_cap* is not positive.
        DbUnavailable: If *database_url* is empty or PostgreSQL cannot be reached.
        SqlTimeout: If PostgreSQL cancels the query due to ``statement_timeout`` (57014).
        SqlExecError: If *sql* fails read-only validation or PostgreSQL raises another error.
    """
    if isinstance(timeout_s, bool) or timeout_s <= 0:
        raise ValueError("timeout_s must be positive.")
    if not isinstance(row_cap, int) or isinstance(row_cap, bool) or row_cap <= 0:
        raise ValueError("row_cap must be a positive integer.")

    if not isinstance(database_url, str) or not database_url.strip():
        raise DbUnavailable("DATABASE_URL is not configured.")

    # App-level read-only guard: non-SELECT statements are rejected before touching PG.
    validation = validate_sql(sql)
    if not validation.ok:
        raise SqlExecError(f"Blocked by read-only validator: {validation.reason}")

    timeout_ms = max(1, int(timeout_s * 1000))
    pg_options = f"-c statement_timeout={timeout_ms} -c default_transaction_read_only=on"

    try:
        conn = psycopg2.connect(
            database_url,
            connect_timeout=DEFAULT_CONNECT_TIMEOUT_S,
            options=pg_options,
        )
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
        raise DbUnavailable(str(exc).strip() or "Unable to connect to database.") from exc
    except psycopg2.Error as exc:
        raise DbUnavailable(str(exc).strip() or "Database connection error.") from exc

    start = time.perf_counter()
    try:
        # Belt-and-suspenders: also set read-only at the psycopg2 session layer.
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute(sql)
            columns = [desc[0] for desc in cur.description] if cur.description else []
            fetched = cur.fetchmany(row_cap + 1)

        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        truncated = len(fetched) > row_cap
        rows = [tuple(r) for r in fetched[:row_cap]]
        return ExecutionResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            elapsed_ms=elapsed_ms,
            truncated=truncated,
        )
    except pg_errors.QueryCanceled as exc:
        raise SqlTimeout(str(exc).strip() or "Query timed out.") from exc
    except psycopg2.Error as exc:
        pgcode = getattr(exc, "pgcode", None)
        msg = str(exc).strip() or type(exc).__name__
        if pgcode == PG_QUERY_CANCELED_CODE:
            raise SqlTimeout(msg, pgcode=pgcode) from exc
        if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)) and pgcode is None:
            raise DbUnavailable(msg) from exc
        raise SqlExecError(msg, pgcode=pgcode) from exc
    finally:
        with suppress(psycopg2.Error):
            conn.rollback()
        with suppress(psycopg2.Error):
            conn.close()
