"""FastAPI application for text-to-sql: REST + SSE chat API and static UI.

Endpoints:
- ``GET  /api/health`` — DB connectivity and LLM configuration check.
- ``POST /api/sessions`` — Create a new chat session.
- ``GET  /api/sessions/{session_id}/history`` — Load persisted session history.
- ``POST /api/sessions/{session_id}/messages`` — Run the text-to-sql pipeline
  and stream SSE events (with a per-session mutex returning HTTP 409 on
  concurrent requests).
- ``GET  /`` — Static chat web UI (``app/static/index.html``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.pipeline import process_message
from app.schema_context import introspect
from app.sessions import create_session, get_session, list_sessions

logger = logging.getLogger(__name__)

app = FastAPI(title="text-to-sql", version="0.5.0")

STATIC_DIR = Path(__file__).parent / "static"

DB_CONNECT_TIMEOUT_S = 2

# Per-session asyncio locks enforcing single in-flight message per session (PLAN.md §5).
_session_locks: dict[str, asyncio.Lock] = {}


def get_session_lock(session_id: str) -> asyncio.Lock:
    """Return (creating if needed) the ``asyncio.Lock`` guarding *session_id*.

    Args:
        session_id: Unique session identifier.

    Returns:
        The :class:`asyncio.Lock` bound to *session_id*.
    """
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[session_id] = lock
    return lock


class MessageRequest(BaseModel):
    """Validated request body for ``POST /api/sessions/{session_id}/messages``."""

    question: str = Field(..., min_length=1, max_length=4000)

    @field_validator("question")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        """Trim surrounding whitespace and reject blank-only questions."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("question must not be blank")
        return cleaned


def _db_status(database_url: str) -> str:
    """Lightweight DB check: TCP connect to host:port from ``DATABASE_URL``.

    Never raises; always returns one of ``"not_configured"``,
    ``"invalid_url"``, ``"ok"``, or ``"unreachable"``.
    """
    if not database_url:
        return "not_configured"
    try:
        parsed = urlparse(database_url)
        host = parsed.hostname or "localhost"
        port = parsed.port or 5432
    except ValueError:
        return "invalid_url"
    try:
        with socket.create_connection((host, port), timeout=DB_CONNECT_TIMEOUT_S):
            return "ok"
    except OSError:
        return "unreachable"


def _format_sse(event: dict[str, Any]) -> str:
    """Serialize an event dictionary into a single SSE ``data:`` frame."""
    return f"data: {json.dumps(event)}\n\n"


@app.get("/api/health")
def health() -> dict[str, Any]:
    """Return service health, DB reachability, and LLM configuration status."""
    settings = get_settings()
    return {
        "status": "ok",
        "db": _db_status(settings.DATABASE_URL),
        "llm_configured": bool(
            settings.LLM_BASE_URL and settings.LLM_API_KEY and settings.LLM_MODEL
        ),
    }


@app.post("/api/sessions")
def create_session_endpoint() -> dict[str, str]:
    """Create a new chat session and return its ``session_id``."""
    session = create_session()
    return {"session_id": session.id}


@app.get("/api/sessions")
def list_sessions_endpoint() -> dict[str, Any]:
    """Return all chat sessions (newest first) for the sidebar history list."""
    return {"sessions": list_sessions()}


# Short-lived cache for live schema introspection (the sidebar browser hits
# this on every open; introspecting information_schema takes ~1s on a large DB).
_SCHEMA_CACHE_TTL_S = 60
_schema_cache: tuple[float, list[dict[str, Any]]] | None = None


@app.get("/api/schema")
def schema_endpoint(refresh: bool = False) -> dict[str, Any]:
    """Return the live database schema: tables with their columns and types.

    Introspects whatever database ``DATABASE_URL`` points at (DB-agnostic by
    design). Results are cached for 60 seconds; pass ``?refresh=true`` to
    bypass the cache.
    """
    global _schema_cache
    settings = get_settings()
    now = time.monotonic()
    if (
        not refresh
        and _schema_cache is not None
        and now - _schema_cache[0] < _SCHEMA_CACHE_TTL_S
    ):
        tables = _schema_cache[1]
    else:
        try:
            tables = introspect(settings.DATABASE_URL)
        except Exception:
            logger.exception("Schema introspection failed for /api/schema")
            tables = []
        _schema_cache = (now, tables)
    return {"tables": tables}


@app.get("/api/sessions/{session_id}/history")
def get_session_history_endpoint(session_id: str) -> dict[str, Any]:
    """Return persisted messages and metadata for an existing chat session.

    Raises:
        HTTPException: 404 if *session_id* does not exist.
    """
    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session.to_dict()


@app.post("/api/sessions/{session_id}/messages", response_model=None)
async def post_message_endpoint(
    session_id: str,
    payload: MessageRequest,
) -> Response:
    """Run the text-to-sql pipeline for *question* and stream SSE events.

    Enforces a per-session ``asyncio.Lock`` mutex so concurrent messages on the
    same session receive HTTP 409 ``{"error": "busy"}`` instead of interleaving
    SSE streams or corrupting session state.

    Args:
        session_id: Target chat session identifier.
        payload: Validated :class:`MessageRequest` containing ``question``.

    Returns:
        A ``text/event-stream`` :class:`StreamingResponse` on success, or a
        ``409 Conflict`` :class:`JSONResponse` if another message is in flight.

    Raises:
        HTTPException: 404 if *session_id* does not exist.
    """
    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    lock = get_session_lock(session_id)
    if lock.locked():
        return JSONResponse(status_code=409, content={"error": "busy"})

    await lock.acquire()

    async def _event_stream() -> AsyncIterator[str]:
        """Consume ``process_message`` events as SSE frames and release lock."""
        try:
            async for event in process_message(session, payload.question):
                yield _format_sse(event)
        except Exception as exc:
            logger.exception("Unhandled error in SSE pipeline for session %s", session_id)
            yield _format_sse({"type": "error", "message": f"Internal error: {exc}"})
            yield _format_sse({"type": "done"})
        finally:
            if lock.locked():
                lock.release()

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
