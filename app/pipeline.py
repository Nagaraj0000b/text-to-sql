"""End-to-end async SSE pipeline for the text-to-sql chat API.

Orchestrates the full Phase P5 message flow defined in ``PLAN.md`` §5:
1. Snapshot recent session history and persist the incoming user message.
2. Ambiguity gate (when an LLM client is available): classify clear vs.
   ambiguous, emit up to 2 clarification rounds via
   :class:`app.ambiguity.ClarificationRoundTracker`, or proceed with stated
   assumptions once the cap is reached.
3. Generate PostgreSQL SQL via :func:`app.sqlgen.generate_sql`.
4. Validate read-only SELECT + inject ``LIMIT 1000`` via
   :func:`app.validate.validate_sql`.
5. Execute against PostgreSQL via :func:`app.execute.execute_sql`.
6. On :class:`app.execute.SqlExecError`, auto-heal up to 2 retries via
   :func:`app.heal.heal_loop`. Timeouts (:class:`app.execute.SqlTimeout`) and
   connection failures (:class:`app.execute.DbUnavailable`) are never healed and
   surface friendly error events immediately.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from app.ambiguity import ClarificationRoundTracker, assumptions_note, classify
from app.config import get_settings
from app.execute import (
    DbUnavailable,
    ExecutionResult,
    SqlExecError,
    SqlTimeout,
    execute_sql,
)
from app.heal import DEFAULT_MAX_RETRIES, heal_loop, is_non_healable_error
from app.llm import LLMClient, LLMError
from app.sessions import (
    Session,
    append_message,
    history_for_llm,
    update_clarification_rounds,
)
from app.sqlgen import default_schema_text, generate_sql
from app.validate import validate_sql

logger = logging.getLogger(__name__)

MAX_CLARIFICATION_ROUNDS = 2


def _live_schema_text(db_url: str | None) -> str:
    """Build prompt schema text by introspecting the live database.

    Falls back to the static NYC-taxi fixture when no DATABASE_URL is set or
    introspection fails, so the pipeline never hard-fails on schema discovery.
    """
    if db_url and db_url.strip():
        try:
            from app.schema_context import build_schema_text, introspect

            tables = introspect(db_url)
            if tables:
                return build_schema_text(tables)
        except Exception:
            logger.warning("Live schema introspection failed; using static fixture", exc_info=True)
    return default_schema_text()


def get_llm_client() -> LLMClient | None:
    """Create an :class:`LLMClient` from settings if ``LLM_BASE_URL`` is configured.

    Returns ``None`` when the LLM provider is not yet configured so callers
    can skip ambiguity classification and surface a friendly error at SQL
    generation time rather than crashing.
    """
    settings = get_settings()
    if not settings.LLM_BASE_URL or not settings.LLM_BASE_URL.strip():
        return None
    if not settings.LLM_MODEL or not settings.LLM_MODEL.strip():
        return None
    return LLMClient.from_settings()


def _serialize_cell(value: Any) -> Any:
    """Convert a PostgreSQL cell value into a JSON-serializable primitive.

    Args:
        value: Raw Python value returned by ``psycopg2``.

    Returns:
        A JSON-safe primitive (``None``, ``bool``, ``int``, ``float``, or ``str``).
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _serialize_rows(rows: list[tuple[Any, ...]]) -> list[list[Any]]:
    """Serialize a list of DB row tuples into JSON-safe lists."""
    return [[_serialize_cell(cell) for cell in row] for row in rows]


async def process_message(
    session: Session,
    question: str,
    llm: Any | None = None,
    *,
    database_url: str | None = None,
    schema_text: str | None = None,
    db_path: Path | str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Process a user chat message and yield structured SSE event dicts.

    Yielded event payloads follow the contract:
    - ``{"type": "status", "phase": "classifying"|"clarifying"|"generating"|"executing"|"healing"}``
    - ``{"type": "clarification", "question": str, "round": int}``
    - ``{"type": "sql", "sql": str}``
    - ``{"type": "result", "columns": list[str], "rows": list[list[Any]],
         "row_count": int, "truncated": bool, "elapsed_ms": float, ...}``
    - ``{"type": "error", "message": str}``
    - ``{"type": "done"}``

    Args:
        session: Active :class:`app.sessions.Session` loaded from the store.
        question: Plain-English analytical question or clarification reply.
        llm: Optional injected LLM client (for testing). When ``None``,
            :func:`get_llm_client` is consulted.
        database_url: Optional PostgreSQL connection string override. Defaults
            to ``get_settings().DATABASE_URL``.
        schema_text: Optional compact schema prompt text override. Defaults to
            :func:`app.sqlgen.default_schema_text`.
        db_path: Optional SQLite session store path override.

    Yields:
        Structured event dictionaries ready to be serialized as SSE ``data:``
        frames. Always terminates with ``{"type": "done"}``.
    """
    cleaned_question = question.strip() if isinstance(question, str) else ""
    if not cleaned_question:
        yield {"type": "error", "message": "Question cannot be empty."}
        yield {"type": "done"}
        return

    owns_llm = False
    active_llm = llm
    if active_llm is None:
        active_llm = get_llm_client()
        owns_llm = isinstance(active_llm, LLMClient)

    try:
        # Capture prior context before appending the new user turn.
        history = history_for_llm(session, last_n=6)
        user_msg = append_message(
            session.id,
            "user",
            cleaned_question,
            db_path=db_path,
        )
        session.messages.append(user_msg)

        # --- Step 1: Ambiguity gate ---
        assumptions: str | None = None
        tracker = ClarificationRoundTracker(max_rounds=MAX_CLARIFICATION_ROUNDS)

        if active_llm is not None and hasattr(active_llm, "chat_json"):
            yield {"type": "status", "phase": "classifying"}
            try:
                amb_result = await asyncio.to_thread(
                    classify,
                    cleaned_question,
                    history,
                    active_llm,
                )
            except LLMError as exc:
                logger.warning("Ambiguity classification LLM error: %s", exc)
                yield {
                    "type": "error",
                    "message": f"Unable to reach the LLM provider: {exc}",
                }
                yield {"type": "done"}
                return
            except Exception as exc:  # noqa: BLE001 — degrade gracefully to clear
                logger.warning("Ambiguity classification failed, treating as clear: %s", exc)
                amb_result = None

            if amb_result is not None and amb_result.ambiguous:
                if tracker.should_ask(session.clarification_rounds):
                    next_round = session.clarification_rounds + 1
                    session.clarification_rounds = next_round
                    update_clarification_rounds(
                        session.id,
                        next_round,
                        db_path=db_path,
                    )
                    yield {"type": "status", "phase": "clarifying"}
                    clarification_q = (
                        amb_result.clarification
                        or "Could you clarify the time range or metric you want?"
                    )
                    clar_msg = append_message(
                        session.id,
                        "assistant",
                        clarification_q,
                        db_path=db_path,
                    )
                    session.messages.append(clar_msg)
                    yield {
                        "type": "clarification",
                        "question": clarification_q,
                        "round": next_round,
                    }
                    yield {"type": "done"}
                    return

                # Max clarification rounds reached — proceed with stated assumptions.
                assumptions = assumptions_note(amb_result)
                session.clarification_rounds = 0
                update_clarification_rounds(session.id, 0, db_path=db_path)
            elif session.clarification_rounds != 0:
                session.clarification_rounds = 0
                update_clarification_rounds(session.id, 0, db_path=db_path)

        # --- Step 2: SQL generation ---
        yield {"type": "status", "phase": "generating"}
        if active_llm is None:
            yield {
                "type": "error",
                "message": (
                    "LLM provider is not configured. Set LLM_BASE_URL, "
                    "LLM_API_KEY, and LLM_MODEL in .env to enable SQL generation."
                ),
            }
            yield {"type": "done"}
            return

        effective_schema = (
            schema_text
            if schema_text is not None
            else _live_schema_text(
                database_url if database_url is not None else get_settings().DATABASE_URL
            )
        )
        try:
            raw_sql = await asyncio.to_thread(
                generate_sql,
                cleaned_question,
                effective_schema,
                history,
                active_llm,
            )
        except LLMError as exc:
            logger.warning("SQL generation LLM error: %s", exc)
            yield {
                "type": "error",
                "message": f"SQL generation failed because the LLM request errored: {exc}",
            }
            yield {"type": "done"}
            return
        except Exception as exc:
            logger.exception("Unexpected error during SQL generation")
            yield {
                "type": "error",
                "message": f"SQL generation failed: {exc}",
            }
            yield {"type": "done"}
            return

        # --- Step 3: SQL validation (with auto-heal fallback on syntax/validator failure) ---
        validation = validate_sql(raw_sql)
        if not validation.ok:
            yield {"type": "status", "phase": "healing"}
            healed_sql, _attempts, heal_err = await asyncio.to_thread(
                heal_loop,
                raw_sql,
                validation.reason,
                active_llm,
                DEFAULT_MAX_RETRIES,
                schema_text=effective_schema,
            )
            if heal_err:
                yield {
                    "type": "error",
                    "message": f"Generated SQL could not be validated: {heal_err}",
                }
                yield {"type": "done"}
                return
            final_sql = healed_sql
        else:
            final_sql = validation.sql

        yield {"type": "sql", "sql": final_sql}

        # --- Step 4: Execute SQL (and auto-heal on SqlExecError) ---
        yield {"type": "status", "phase": "executing"}
        db_url = database_url if database_url is not None else get_settings().DATABASE_URL

        exec_result: ExecutionResult | None = None
        try:
            exec_result = await asyncio.to_thread(execute_sql, db_url, final_sql)
        except DbUnavailable as exc:
            yield {
                "type": "error",
                "message": f"Database is currently unavailable: {exc.reason}",
            }
            yield {"type": "done"}
            return
        except SqlTimeout:
            yield {
                "type": "error",
                "message": (
                    "Query timed out after 30s. Try narrowing the date range "
                    "or adding more specific filters."
                ),
            }
            yield {"type": "done"}
            return
        except SqlExecError as exc:
            if is_non_healable_error(exc):
                yield {"type": "error", "message": f"Query failed: {exc.pg_error}"}
                yield {"type": "done"}
                return

            yield {"type": "status", "phase": "healing"}
            healed_result: ExecutionResult | None = None

            def _try_execute(candidate_sql: str) -> tuple[bool, str]:
                """Execute a healed SQL candidate and capture its result on success."""
                nonlocal healed_result
                try:
                    healed_result = execute_sql(db_url, candidate_sql)
                    return True, ""
                except (SqlTimeout, DbUnavailable) as infra_err:
                    return False, str(infra_err)
                except SqlExecError as sql_err:
                    return False, sql_err.pg_error

            healed_sql, _attempts, last_err = await asyncio.to_thread(
                heal_loop,
                final_sql,
                exc,
                active_llm,
                DEFAULT_MAX_RETRIES,
                check_fn=_try_execute,
                schema_text=effective_schema,
            )
            if last_err or healed_result is None:
                yield {
                    "type": "error",
                    "message": f"Query execution failed after auto-heal: {last_err}",
                }
                yield {"type": "done"}
                return

            final_sql = healed_sql
            exec_result = healed_result
            yield {"type": "sql", "sql": final_sql}
        except Exception as exc:
            logger.exception("Unexpected error during SQL execution")
            yield {
                "type": "error",
                "message": f"Unexpected error while executing query: {exc}",
            }
            yield {"type": "done"}
            return

        # --- Step 5: Serialize result and persist assistant turn ---
        serialized_rows = _serialize_rows(exec_result.rows)
        summary_parts: list[str] = []
        if assumptions:
            summary_parts.append(assumptions)
        trunc_suffix = " (truncated to 1,000 rows)" if exec_result.truncated else ""
        summary_parts.append(
            f"Returned {exec_result.row_count} row(s){trunc_suffix} in {exec_result.elapsed_ms:.1f} ms."
        )
        summary_text = "\n".join(summary_parts)

        rows_meta = {
            "columns": exec_result.columns,
            "rows": serialized_rows,
            "row_count": exec_result.row_count,
            "truncated": exec_result.truncated,
            "elapsed_ms": exec_result.elapsed_ms,
        }
        assistant_msg = append_message(
            session.id,
            "assistant",
            summary_text,
            sql=final_sql,
            rows_meta=rows_meta,
            db_path=db_path,
        )
        session.messages.append(assistant_msg)

        result_event: dict[str, Any] = {
            "type": "result",
            "columns": exec_result.columns,
            "rows": serialized_rows,
            "row_count": exec_result.row_count,
            "truncated": exec_result.truncated,
            "elapsed_ms": exec_result.elapsed_ms,
        }
        if assumptions:
            result_event["assumptions"] = assumptions

        yield result_event
        yield {"type": "done"}
    finally:
        if owns_llm and isinstance(active_llm, LLMClient):
            active_llm.close()
