"""SQL validator: AST allowlist, LIMIT injection, and PostgreSQL EXPLAIN dry-run.

This module implements the Phase P3 validation layer defined in ``PLAN.md`` (§5–§6):
1. Parse SQL with ``sqlglot`` in the ``postgres`` dialect and require **exactly one**
   statement (rejecting empty inputs, multi-statement payloads, and trailing junk).
2. Enforce a strict read-only AST allowlist: the root node must be a ``SELECT`` or
   set operation (``UNION`` / ``INTERSECT`` / ``EXCEPT``), optionally preceded by
   read-only ``WITH`` CTEs, with no data-modifying or DDL nodes anywhere in the tree.
3. Inject ``LIMIT 1000`` via the AST whenever the outer query lacks a ``LIMIT``/``FETCH``
   clause (wrapping bare set operations as ``SELECT * FROM (...) AS t LIMIT 1000``).
4. Provide :func:`explain_check` to run ``EXPLAIN (FORMAT JSON)`` — never
   ``EXPLAIN ANALYZE`` — against a live PostgreSQL connection to catch unknown tables,
   unknown columns, and type errors without scanning data.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import psycopg2
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

DEFAULT_LIMIT = 1000

# Expressions that must NEVER appear anywhere in an accepted query AST,
# including inside CTEs (e.g. ``WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d``),
# ``SELECT ... INTO`` table creation, or row-locking ``FOR UPDATE`` clauses.
_FORBIDDEN_EXPRESSIONS: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.TruncateTable,
    exp.Copy,
    exp.Grant,
    exp.Revoke,
    exp.Merge,
    exp.Command,
    exp.Into,
    exp.Lock,
    exp.Set,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
)


@dataclass(frozen=True)
class ValidationResult:
    """Result of validating and normalizing a SQL string.

    Attributes:
        ok: ``True`` if the SQL passed all validation checks, ``False`` otherwise.
        sql: The normalized PostgreSQL query (with ``LIMIT`` injected if needed) when
            ``ok`` is ``True``; the original input string (or ``""``) when ``ok`` is ``False``.
        reason: Empty string when ``ok`` is ``True``; a human-readable rejection reason
            when ``ok`` is ``False``.
    """

    ok: bool
    sql: str
    reason: str = ""


def validate_sql(sql: str, default_limit: int = DEFAULT_LIMIT) -> ValidationResult:
    """Validate that *sql* is a single read-only SELECT query and enforce a row LIMIT.

    Strategy:
        - Uses ``sqlglot.parse(..., dialect="postgres")`` rather than ``parse_one`` because
          ``parse_one`` can silently ignore trailing tokens after a semicolon.
        - Requires exactly one parsed statement (rejects empty strings, multiple
          statements, and trailing junk after a semicolon).
        - Requires the root AST node to be ``exp.Select`` or ``exp.SetOperation``
          (``UNION``, ``INTERSECT``, ``EXCEPT``), which also covers ``WITH ... SELECT``
          and ``WITH ... SELECT ... UNION ...`` queries in sqlglot's AST.
        - Walks the entire AST to block nested writes (data-modifying CTEs,
          ``SELECT ... INTO``, ``FOR UPDATE`` locks, and unparsed ``Command`` fallbacks).
        - If the outer query has no ``LIMIT``/``FETCH`` clause, injects ``LIMIT`` via
          the AST; bare set operations are wrapped in ``SELECT * FROM (...) AS t LIMIT N``.

    Args:
        sql: Raw SQL text to validate.
        default_limit: Row cap to inject when the query has no outer ``LIMIT``.
            Defaults to :data:`DEFAULT_LIMIT` (1000). Must be a positive integer.

    Returns:
        A :class:`ValidationResult` indicating whether the SQL is safe to execute,
        the normalized SQL string, and a rejection reason if invalid.

    Raises:
        ValueError: If *default_limit* is not a positive integer.
    """
    if not isinstance(default_limit, int) or isinstance(default_limit, bool) or default_limit <= 0:
        raise ValueError("default_limit must be a positive integer.")

    if not isinstance(sql, str) or not sql.strip():
        return ValidationResult(ok=False, sql="", reason="Empty SQL statement.")

    try:
        parsed = sqlglot.parse(sql, dialect="postgres")
    except SqlglotError as exc:
        return ValidationResult(ok=False, sql=sql, reason=f"SQL syntax error: {exc}")

    # Filter out None placeholders produced for empty inputs or trailing bare semicolons.
    statements = [stmt for stmt in parsed if stmt is not None]
    if not statements:
        return ValidationResult(ok=False, sql=sql, reason="Empty SQL statement.")

    if len(statements) > 1:
        return ValidationResult(
            ok=False,
            sql=sql,
            reason=f"Multiple SQL statements are not allowed (found {len(statements)}).",
        )

    stmt = statements[0]

    # Root must be a SELECT or set operation (UNION / INTERSECT / EXCEPT).
    # In sqlglot, WITH ... SELECT parses as exp.Select (with args["with_"]),
    # and WITH ... SELECT ... UNION ... parses as exp.Union (with args["with_"]).
    if not isinstance(stmt, (exp.Select, exp.SetOperation)):
        return ValidationResult(
            ok=False,
            sql=sql,
            reason=f"Only SELECT statements are allowed (got {type(stmt).__name__}).",
        )

    # Walk the entire AST to block write/DDL operations hidden inside CTEs or clauses.
    for node in stmt.walk():
        if isinstance(node, _FORBIDDEN_EXPRESSIONS):
            return ValidationResult(
                ok=False,
                sql=sql,
                reason=f"Forbidden SQL operation detected: {type(node).__name__}.",
            )

    # Inject LIMIT if the outer query does not already declare one (LIMIT or FETCH FIRST).
    if stmt.args.get("limit") is None:
        if isinstance(stmt, exp.SetOperation):
            stmt = exp.select("*").from_(stmt.subquery("t")).limit(default_limit)
        else:
            stmt = stmt.limit(default_limit)

    normalized_sql = stmt.sql(dialect="postgres")
    return ValidationResult(ok=True, sql=normalized_sql, reason="")


def explain_check(connection: Any, sql: str) -> tuple[bool, str]:
    """Run ``EXPLAIN (FORMAT JSON)`` against PostgreSQL to validate schema & types.

    Intentionally uses ``EXPLAIN (FORMAT JSON)`` — **never** ``EXPLAIN ANALYZE`` —
    so PostgreSQL parses, binds column/table names, and plans the query without
    executing it or scanning table data.

    Args:
        connection: An open DB-API 2.0 / ``psycopg2`` connection object.
        sql: A validated SELECT SQL string to dry-run.

    Returns:
        A ``(ok, pg_error_message)`` tuple. When the query plans cleanly, returns
        ``(True, "")``. When PostgreSQL rejects the query (e.g. unknown column,
        missing table, type mismatch), rolls back the failed transaction state and
        returns ``(False, error_message)``.
    """
    if not isinstance(sql, str) or not sql.strip():
        return False, "Empty SQL statement."

    explain_sql = f"EXPLAIN (FORMAT JSON) {sql}"
    try:
        with connection.cursor() as cur:
            cur.execute(explain_sql)
            cur.fetchall()
        return True, ""
    except psycopg2.Error as exc:
        # Reset aborted transaction state so callers can safely reuse the connection.
        with suppress(psycopg2.Error):
            connection.rollback()
        message = str(exc).strip() or type(exc).__name__
        return False, message
