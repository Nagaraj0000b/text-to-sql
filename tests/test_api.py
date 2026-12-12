"""P5 test gate: sessions store, SSE pipeline, FastAPI endpoints, and 409 mutex.

All tests run completely offline without a real LLM provider or PostgreSQL
database by injecting stub LLM clients and monkeypatching ``execute_sql`` and
``DEFAULT_DB_PATH``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app import pipeline as pipeline_mod
from app import sessions as sessions_mod
from app.config import get_settings
from app.execute import DbUnavailable, ExecutionResult, SqlExecError, SqlTimeout


class StubLLM:
    """Deterministic stub LLM supporting ``chat`` and ``chat_json`` for tests."""

    def __init__(
        self,
        *,
        ambiguity_responses: list[dict[str, Any]] | None = None,
        sql_responses: list[str] | None = None,
    ) -> None:
        self._ambiguity_responses = list(
            ambiguity_responses
            or [{"ambiguous": False, "reason": "Clear question.", "question": None}]
        )
        self._sql_responses = list(
            sql_responses
            or ["SELECT COUNT(*) AS trip_count FROM trips LIMIT 1000"]
        )
        self.chat_calls: list[list[dict[str, str]]] = []
        self.chat_json_calls: list[list[dict[str, str]]] = []

    def chat_json(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """Return the next canned ambiguity classification dict."""
        self.chat_json_calls.append(messages)
        if len(self._ambiguity_responses) > 1:
            return self._ambiguity_responses.pop(0)
        return self._ambiguity_responses[0]

    def chat(self, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        """Return the next canned SQL response string."""
        _ = json_mode
        self.chat_calls.append(messages)
        if len(self._sql_responses) > 1:
            return self._sql_responses.pop(0)
        return self._sql_responses[0]


def _parse_sse(raw_text: str) -> list[dict[str, Any]]:
    """Parse an ``text/event-stream`` response body into event dicts."""
    events: list[dict[str, Any]] = []
    for block in raw_text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        for line in block.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload:
                    events.append(json.loads(payload))
    return events


@pytest.fixture(autouse=True)
def isolated_env_and_db(tmp_path, monkeypatch):
    """Isolate SQLite session DB, env vars, and session locks per test."""
    db_file = tmp_path / "sessions.db"
    monkeypatch.setattr(sessions_mod, "DEFAULT_DB_PATH", db_file)
    main_mod._session_locks.clear()

    for var in ("DATABASE_URL", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        # setenv "" rather than delenv: pydantic-settings also reads the repo
        # .env file, and empty env vars take precedence over it.
        monkeypatch.setenv(var, "")
    get_settings.cache_clear()
    yield
    main_mod._session_locks.clear()
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI TestClient bound to ``app.main.app``."""
    return TestClient(main_mod.app)


# --- Health & static UI ---


def test_health_endpoint_ok(client: TestClient) -> None:
    """GET /api/health returns 200 with status, db, and llm_configured."""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db"] == "not_configured"
    assert body["llm_configured"] is False


def test_root_serves_chat_ui(client: TestClient) -> None:
    """GET / serves the professional light-theme chat UI."""
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text-to-sql" in resp.text
    assert "/api/sessions" in resp.text


# --- Session lifecycle & history ---


def test_create_session_and_empty_history(client: TestClient) -> None:
    """POST /api/sessions creates a session and GET /history returns it."""
    create_resp = client.post("/api/sessions")
    assert create_resp.status_code == 200
    session_id = create_resp.json()["session_id"]
    assert isinstance(session_id, str) and len(session_id) > 0

    hist_resp = client.get(f"/api/sessions/{session_id}/history")
    assert hist_resp.status_code == 200
    body = hist_resp.json()
    assert body["session_id"] == session_id
    assert body["messages"] == []
    assert body["clarification_rounds"] == 0


def test_history_unknown_session_returns_404(client: TestClient) -> None:
    """GET /api/sessions/{unknown}/history returns 404."""
    resp = client.get("/api/sessions/does-not-exist/history")
    assert resp.status_code == 404


def test_history_for_llm_respects_last_n_and_includes_sql() -> None:
    """history_for_llm trims to last_n messages and attaches SQL context."""
    session = sessions_mod.create_session()
    for i in range(4):
        sessions_mod.append_message(session.id, "user", f"question {i}")
        sessions_mod.append_message(
            session.id,
            "assistant",
            f"answer {i}",
            sql=f"SELECT {i} LIMIT 1000",
        )
    hydrated = sessions_mod.get_session(session.id)
    assert hydrated is not None

    history = sessions_mod.history_for_llm(hydrated, last_n=4)
    assert len(history) == 4
    assert history[0] == {"role": "user", "content": "question 2"}
    assert "SQL: SELECT 2 LIMIT 1000" in history[1]["content"]
    assert history[-1]["role"] == "assistant"


# --- SSE message flow ---


def test_post_message_sse_happy_path(client: TestClient, monkeypatch) -> None:
    """POST /messages streams status, sql, result, and done events and persists history."""
    stub_llm = StubLLM(
        sql_responses=["SELECT borough, COUNT(*) AS trips FROM taxi_zones GROUP BY borough"]
    )
    monkeypatch.setattr(pipeline_mod, "get_llm_client", lambda: stub_llm)

    def fake_execute(db_url: str, sql: str, **_kwargs: Any) -> ExecutionResult:
        assert "LIMIT 1000" in sql
        return ExecutionResult(
            columns=["borough", "trips"],
            rows=[("Manhattan", 120), ("Queens", 45)],
            row_count=2,
            elapsed_ms=14.5,
            truncated=False,
        )

    monkeypatch.setattr(pipeline_mod, "execute_sql", fake_execute)

    session_id = client.post("/api/sessions").json()["session_id"]
    resp = client.post(
        f"/api/sessions/{session_id}/messages",
        json={"question": "How many trips per borough?"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(resp.text)
    event_types = [e["type"] for e in events]
    assert "status" in event_types
    assert "sql" in event_types
    assert "result" in event_types
    assert event_types[-1] == "done"

    phases = [e["phase"] for e in events if e["type"] == "status"]
    assert phases == ["classifying", "generating", "executing"]

    sql_event = next(e for e in events if e["type"] == "sql")
    assert "LIMIT 1000" in sql_event["sql"]

    result_event = next(e for e in events if e["type"] == "result")
    assert result_event["columns"] == ["borough", "trips"]
    assert result_event["rows"] == [["Manhattan", 120], ["Queens", 45]]
    assert result_event["row_count"] == 2
    assert result_event["truncated"] is False
    assert result_event["elapsed_ms"] == 14.5

    # History should now contain both the user question and assistant answer.
    history = client.get(f"/api/sessions/{session_id}/history").json()
    assert len(history["messages"]) == 2
    assert history["messages"][0]["role"] == "user"
    assert history["messages"][0]["content"] == "How many trips per borough?"
    assert history["messages"][1]["role"] == "assistant"
    assert "LIMIT 1000" in history["messages"][1]["sql"]
    assert history["messages"][1]["rows_meta"]["row_count"] == 2


def test_post_message_llm_unconfigured_returns_friendly_error(
    client: TestClient,
) -> None:
    """When LLM_BASE_URL is unset, skips classification and yields a friendly error event."""
    session_id = client.post("/api/sessions").json()["session_id"]
    resp = client.post(
        f"/api/sessions/{session_id}/messages",
        json={"question": "Total revenue in January 2024"},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    phases = [e["phase"] for e in events if e["type"] == "status"]
    assert "classifying" not in phases
    assert "generating" in phases
    error_events = [e for e in events if e["type"] == "error"]
    assert len(error_events) == 1
    assert "not configured" in error_events[0]["message"].lower()
    assert events[-1] == {"type": "done"}


def test_post_message_clarification_loop_max_two_rounds(
    client: TestClient,
    monkeypatch,
) -> None:
    """Ambiguous questions ask at most 2 clarification rounds, then proceed with assumptions."""
    stub_llm = StubLLM(
        ambiguity_responses=[
            {
                "ambiguous": True,
                "reason": "Missing time range.",
                "question": "Which month or year are you interested in?",
            },
            {
                "ambiguous": True,
                "reason": "Missing metric definition.",
                "question": "Do you mean total fare or trip count?",
            },
            {
                "ambiguous": True,
                "reason": "Still unspecified borough.",
                "question": "Which borough?",
            },
        ],
        sql_responses=["SELECT COUNT(*) AS n FROM trips LIMIT 1000"],
    )
    monkeypatch.setattr(pipeline_mod, "get_llm_client", lambda: stub_llm)
    monkeypatch.setattr(
        pipeline_mod,
        "execute_sql",
        lambda _url, _sql: ExecutionResult(
            columns=["n"],
            rows=[(42,)],
            row_count=1,
            elapsed_ms=5.0,
            truncated=False,
        ),
    )

    session_id = client.post("/api/sessions").json()["session_id"]

    # Round 1 -> asks clarification
    ev1 = _parse_sse(
        client.post(
            f"/api/sessions/{session_id}/messages",
            json={"question": "Show me the top zones"},
        ).text
    )
    clar1 = next(e for e in ev1 if e["type"] == "clarification")
    assert clar1["round"] == 1
    assert "month or year" in clar1["question"]

    # Round 2 -> asks second clarification
    ev2 = _parse_sse(
        client.post(
            f"/api/sessions/{session_id}/messages",
            json={"question": "Recent"},
        ).text
    )
    clar2 = next(e for e in ev2 if e["type"] == "clarification")
    assert clar2["round"] == 2
    assert "total fare" in clar2["question"]

    # Round 3 -> cap reached, proceeds with SQL + assumptions note
    ev3 = _parse_sse(
        client.post(
            f"/api/sessions/{session_id}/messages",
            json={"question": "Whatever works"},
        ).text
    )
    assert not any(e["type"] == "clarification" for e in ev3)
    result_ev = next(e for e in ev3 if e["type"] == "result")
    assert "assumptions" in result_ev
    assert "best-guess assumptions" in result_ev["assumptions"].lower()


def test_post_message_auto_heal_on_sql_exec_error(
    client: TestClient,
    monkeypatch,
) -> None:
    """SqlExecError triggers heal_loop and returns the healed SQL and result."""
    stub_llm = StubLLM(
        sql_responses=[
            "SELECT bad_col FROM trips LIMIT 10",
            "SELECT vendor FROM trips LIMIT 10",
        ]
    )
    monkeypatch.setattr(pipeline_mod, "get_llm_client", lambda: stub_llm)

    calls = {"n": 0}

    def flaky_execute(_url: str, sql: str) -> ExecutionResult:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SqlExecError('column "bad_col" does not exist', pgcode="42703")
        return ExecutionResult(
            columns=["vendor"],
            rows=[("yellow",)],
            row_count=1,
            elapsed_ms=8.2,
            truncated=False,
        )

    monkeypatch.setattr(pipeline_mod, "execute_sql", flaky_execute)

    session_id = client.post("/api/sessions").json()["session_id"]
    events = _parse_sse(
        client.post(
            f"/api/sessions/{session_id}/messages",
            json={"question": "List vendors"},
        ).text
    )
    phases = [e["phase"] for e in events if e["type"] == "status"]
    assert "healing" in phases
    result_ev = next(e for e in events if e["type"] == "result")
    assert result_ev["rows"] == [["yellow"]]
    assert calls["n"] == 2


@pytest.mark.parametrize(
    ("exc", "expected_substr"),
    [
        (DbUnavailable("connection refused"), "unavailable"),
        (SqlTimeout("canceling statement due to statement timeout"), "timed out"),
    ],
)
def test_infra_errors_not_healed_and_return_friendly_error(
    client: TestClient,
    monkeypatch,
    exc: Exception,
    expected_substr: str,
) -> None:
    """DbUnavailable and SqlTimeout skip auto-heal and yield friendly error events."""
    stub_llm = StubLLM(sql_responses=["SELECT 1 AS ok LIMIT 10"])
    monkeypatch.setattr(pipeline_mod, "get_llm_client", lambda: stub_llm)

    def failing_execute(_url: str, _sql: str) -> ExecutionResult:
        raise exc

    monkeypatch.setattr(pipeline_mod, "execute_sql", failing_execute)

    session_id = client.post("/api/sessions").json()["session_id"]
    resp = client.post(
        f"/api/sessions/{session_id}/messages",
        json={"question": "Test query"},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    phases = [e["phase"] for e in events if e["type"] == "status"]
    assert "healing" not in phases
    error_ev = next(e for e in events if e["type"] == "error")
    assert expected_substr in error_ev["message"].lower()
    assert events[-1] == {"type": "done"}
    # Only one SQL generation call — never called again for healing.
    assert len(stub_llm.chat_calls) == 1


# --- Per-session 409 mutex ---


def test_concurrent_message_same_session_returns_409(client: TestClient) -> None:
    """Holding the per-session lock causes a concurrent POST /messages to get HTTP 409."""
    session_id = client.post("/api/sessions").json()["session_id"]
    lock = main_mod.get_session_lock(session_id)

    # Acquire the asyncio lock to simulate an in-flight SSE stream on this session.
    asyncio.run(lock.acquire())
    try:
        resp = client.post(
            f"/api/sessions/{session_id}/messages",
            json={"question": "Concurrent question"},
        )
        assert resp.status_code == 409
        assert resp.json() == {"error": "busy"}
    finally:
        if lock.locked():
            lock.release()
