"""Tests for the sidebar-support endpoints: GET /api/sessions and GET /api/schema.

Runs fully offline: the sessions store is redirected to a temp SQLite file and
``introspect`` is monkeypatched, so no PostgreSQL is required.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app import sessions as sessions_mod

FAKE_TABLES: list[dict[str, Any]] = [
    {
        "name": "orders",
        "columns": [
            {"name": "id", "type": "integer", "nullable": False},
            {"name": "total", "type": "numeric", "nullable": True},
        ],
    },
    {
        "name": "customers",
        "columns": [{"name": "name", "type": "text", "nullable": True}],
    },
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with an isolated SQLite session store and stub introspection."""
    monkeypatch.setattr(sessions_mod, "DEFAULT_DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(main_mod, "_schema_cache", None)
    monkeypatch.setattr(main_mod, "introspect", lambda url: FAKE_TABLES)
    with TestClient(main_mod.app) as test_client:
        yield test_client


def test_create_then_list_sessions(client):
    first = client.post("/api/sessions").json()["session_id"]
    second = client.post("/api/sessions").json()["session_id"]

    response = client.get("/api/sessions")
    assert response.status_code == 200
    sessions = response.json()["sessions"]
    assert {s["id"] for s in sessions} == {first, second}
    # Newest first; empty sessions get the placeholder title.
    assert sessions[0]["id"] == second
    assert all(s["title"] == "New chat" for s in sessions)
    assert all(s["message_count"] == 0 for s in sessions)


def test_list_sessions_title_is_first_user_message(client):
    session_id = client.post("/api/sessions").json()["session_id"]
    sessions_mod.append_message(
        session_id, "user", "Revenue by vendor last month, please", db_path=None
    )

    sessions = client.get("/api/sessions").json()["sessions"]
    entry = next(s for s in sessions if s["id"] == session_id)
    assert entry["title"] == "Revenue by vendor last month, please"
    assert entry["message_count"] == 1


def test_schema_endpoint_returns_introspected_tables(client):
    response = client.get("/api/schema")
    assert response.status_code == 200
    tables = response.json()["tables"]
    assert [t["name"] for t in tables] == ["orders", "customers"]
    assert tables[0]["columns"][0] == {"name": "id", "type": "integer", "nullable": False}


def test_schema_endpoint_degrades_on_introspection_error(client, monkeypatch):
    def boom(url):
        raise RuntimeError("db down")

    monkeypatch.setattr(main_mod, "introspect", boom)
    monkeypatch.setattr(main_mod, "_schema_cache", None)

    response = client.get("/api/schema?refresh=true")
    assert response.status_code == 200
    assert response.json()["tables"] == []


def test_schema_endpoint_caches_then_refreshes(client, monkeypatch):
    calls = {"n": 0}

    def counting_introspect(url):
        calls["n"] += 1
        return FAKE_TABLES

    monkeypatch.setattr(main_mod, "introspect", counting_introspect)
    monkeypatch.setattr(main_mod, "_schema_cache", None)

    client.get("/api/schema")
    client.get("/api/schema")
    assert calls["n"] == 1  # second call served from cache

    client.get("/api/schema?refresh=true")
    assert calls["n"] == 2  # refresh bypasses the cache