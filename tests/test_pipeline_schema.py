"""Tests for live schema introspection wiring in app.pipeline."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import pipeline


def test_live_schema_text_uses_introspection(monkeypatch):
    import app.schema_context as sc

    fake_tables = [
        {"name": "orders", "columns": [{"name": "id", "type": "integer"}, {"name": "total", "type": "numeric"}]},
    ]
    monkeypatch.setattr(sc, "introspect", lambda url, **kw: fake_tables)
    text = pipeline._live_schema_text("postgresql://x/y")
    assert "orders" in text
    assert "total" in text


def test_live_schema_text_falls_back_on_error(monkeypatch):
    import app.schema_context as sc

    def boom(url, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(sc, "introspect", boom)
    text = pipeline._live_schema_text("postgresql://x/y")
    # Static taxi fixture fallback
    assert "trips" in text


def test_live_schema_text_falls_back_when_no_url():
    text = pipeline._live_schema_text("")
    assert "trips" in text


def test_live_schema_text_falls_back_on_empty_tables(monkeypatch):
    import app.schema_context as sc

    monkeypatch.setattr(sc, "introspect", lambda url, **kw: [])
    text = pipeline._live_schema_text("postgresql://x/y")
    assert "trips" in text