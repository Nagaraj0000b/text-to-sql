"""Auto-heal loop for failed SQL queries.

This module implements the Phase P3 auto-heal loop defined in ``PLAN.md`` (§5 step 7):
- Sends the failing SQL and the exact PostgreSQL error message back to an injected
  LLM to regenerate a corrected query, then re-validates via :func:`validate_sql`
  (and optionally a DB-level check such as :func:`explain_check`).
- Retries at most ``max_retries`` times (default 2).
- **Never** attempts to heal infrastructure errors: PostgreSQL timeouts (SQLSTATE
  ``57014`` / :class:`SqlTimeout`) and database connection failures
  (:class:`DbUnavailable`) return immediately without invoking the LLM.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from app.execute import PG_QUERY_CANCELED_CODE, DbUnavailable, SqlTimeout
from app.validate import validate_sql

DEFAULT_MAX_RETRIES = 2

_NON_HEALABLE_PATTERNS: tuple[str, ...] = (
    "statement timeout",
    "canceling statement due to statement timeout",
    "query_canceled",
    "query canceled",
    PG_QUERY_CANCELED_CODE,
    "could not connect to server",
    "connection to server",
    "connection refused",
    "connection timed out",
    "connection reset",
    "server closed the connection",
    "database_url is not configured",
    "dbunavailable",
)

_CODE_FENCE_RE = re.compile(r"```(?:sql|postgresql|postgres)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def is_non_healable_error(error: str | BaseException) -> bool:
    """Return ``True`` if *error* is a timeout or connection failure that must not be healed.

    Per ``PLAN.md`` §5 step 7, timeouts (SQLSTATE ``57014``) and DB connection errors
    are infrastructure failures rather than SQL bugs and must be surfaced directly.

    Args:
        error: Either an exception instance (e.g. :class:`SqlTimeout`, :class:`DbUnavailable`)
            or an error message string.

    Returns:
        ``True`` if auto-heal should abort immediately, ``False`` if the error is
        eligible for LLM-based SQL repair.
    """
    if isinstance(error, (SqlTimeout, DbUnavailable)):
        return True

    if getattr(error, "pgcode", None) == PG_QUERY_CANCELED_CODE:
        return True

    lowered = str(error).lower()
    return any(pattern in lowered for pattern in _NON_HEALABLE_PATTERNS)


def build_heal_prompt(bad_sql: str, pg_error: str, schema_text: str | None = None) -> str:
    """Build a concise repair prompt containing the failing SQL and exact PG error.

    Args:
        bad_sql: The SQL query that failed validation or PostgreSQL execution.
        pg_error: The exact error message returned by PostgreSQL or the validator.
        schema_text: Optional live schema text so the repair uses exact column names.

    Returns:
        A prompt string instructing the LLM to return a single corrected PostgreSQL
        ``SELECT`` query.
    """
    schema_section = ""
    if schema_text:
        schema_section = f"Database schema (use these exact column names):\n{schema_text}\n\n"
    return (
        "The following PostgreSQL query failed. Fix the SQL so it is a valid, "
        "read-only SELECT query. Use exact column names from the schema; PostgreSQL "
        "error hints often name the correct column.\n"
        "Return ONLY the corrected SQL statement with no explanation.\n\n"
        f"{schema_section}"
        f"Failed SQL:\n{bad_sql}\n\n"
        f"PostgreSQL error:\n{pg_error}\n"
    )


def _extract_sql(response: Any) -> str:
    """Extract raw SQL text from an LLM response string, dict, or object.

    Strips optional Markdown code fences (`` ```sql ... ``` ``) if the model wraps
    its output.

    Args:
        response: Raw return value from the injected LLM client or callable.

    Returns:
        Cleaned SQL string.
    """
    if isinstance(response, str):
        text = response
    elif isinstance(response, dict) and "content" in response:
        text = str(response["content"])
    elif hasattr(response, "content"):
        text = str(response.content)
    else:
        text = str(response)

    text = text.strip()
    match = _CODE_FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return text


def _invoke_llm(llm: Any, prompt: str) -> str:
    """Invoke the injected LLM via its supported interface.

    Supports:
        - ``llm.chat(messages)`` (OpenAI-compatible chat completions wrapper)
        - ``llm.complete(messages)``
        - Direct callable ``llm(prompt)`` (convenient for unit tests and scripts)

    Args:
        llm: Injected LLM client or callable.
        prompt: The formatted heal prompt string.

    Returns:
        Extracted SQL string returned by the LLM.

    Raises:
        TypeError: If *llm* does not expose a supported invocation interface.
    """
    messages = [
        {
            "role": "system",
            "content": (
                "You are a PostgreSQL expert. Fix the broken SQL query based on the exact "
                "error message. Output only a single valid read-only SELECT query."
            ),
        },
        {"role": "user", "content": prompt},
    ]

    if hasattr(llm, "chat") and callable(llm.chat):
        raw = llm.chat(messages)
    elif hasattr(llm, "complete") and callable(llm.complete):
        raw = llm.complete(messages)
    elif callable(llm):
        raw = llm(prompt)
    else:
        raise TypeError("llm must be callable or provide a .chat(messages) / .complete(messages) method.")

    return _extract_sql(raw)


def heal_loop(
    bad_sql: str,
    pg_error: str | BaseException,
    llm: Any,
    max_retries: int = DEFAULT_MAX_RETRIES,
    *,
    check_fn: Callable[[str], tuple[bool, str]] | None = None,
    schema_text: str | None = None,
) -> tuple[str, int, str]:
    """Attempt to auto-heal a failed SQL query using the LLM and validator.

    Strategy:
        1. Immediately short-circuit (0 attempts, LLM never called) if *pg_error* is
           a timeout (``57014`` / :class:`SqlTimeout`) or connection error
           (:class:`DbUnavailable`).
        2. For up to ``max_retries`` attempts:
           a. Build a prompt containing the current failing SQL and exact error.
           b. Ask *llm* for a repaired SQL statement.
           c. Re-validate the candidate with :func:`validate_sql` (enforcing SELECT-only
              and ``LIMIT`` injection).
           d. If ``check_fn`` is supplied (e.g. ``lambda s: explain_check(conn, s)``),
              run it against the candidate; abort immediately if it reports a timeout
              or connection failure.
           e. Return ``(final_sql, attempt, "")`` as soon as a candidate passes.
        3. If all retries are exhausted, return ``(last_sql, attempts, last_error)``.

    Args:
        bad_sql: The initial SQL query that failed.
        pg_error: The PostgreSQL error message or exception instance that triggered healing.
        llm: Injected LLM client (``chat``/``complete`` method or callable ``(prompt) -> str``).
        max_retries: Maximum number of LLM regeneration attempts. Defaults to 2.
        check_fn: Optional callback ``(sql) -> (ok, error_msg)`` for additional
            post-validation verification (such as ``explain_check``).

    Returns:
        A 3-tuple ``(final_sql, attempts, last_error)`` where ``last_error == ""``
        indicates healing succeeded.

    Raises:
        ValueError: If *max_retries* is negative.
    """
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer.")

    error_text = str(pg_error).strip() or type(pg_error).__name__

    # Timeouts and connection errors are infrastructure errors — never auto-heal.
    if is_non_healable_error(pg_error):
        return bad_sql, 0, error_text

    current_sql = bad_sql
    current_error = error_text
    attempts = 0

    for attempt in range(1, max_retries + 1):
        attempts = attempt
        prompt = build_heal_prompt(current_sql, current_error, schema_text)

        try:
            candidate_sql = _invoke_llm(llm, prompt)
        except Exception as exc:  # noqa: BLE001 — graceful degradation for any LLM client failure
            return current_sql, attempts, f"LLM error during heal: {exc}"

        validation = validate_sql(candidate_sql)
        if not validation.ok:
            current_sql = candidate_sql
            current_error = validation.reason
            continue

        if check_fn is not None:
            ok, check_error = check_fn(validation.sql)
            if not ok:
                current_sql = validation.sql
                current_error = check_error
                if is_non_healable_error(check_error):
                    return current_sql, attempts, current_error
                continue

        return validation.sql, attempts, ""

    return current_sql, attempts, current_error
