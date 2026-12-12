"""Unit tests for app.schema_context."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.schema_context import (
    PG_INTROSPECT_SQL,
    build_schema_text,
    introspect,
    select_relevant_tables,
)
from app.sqlgen import TAXI_SCHEMA


def test_build_schema_text_contains_tables_columns_and_notes():
    text = build_schema_text(TAXI_SCHEMA)

    assert "Table: trips" in text
    assert "Table: taxi_zones" in text
    assert "pickup_datetime (timestamp, NOT NULL)" in text
    assert "total_amount (numeric(10,2), nullable)" in text
    assert "location_id (integer, NOT NULL)" in text
    assert "zone (text, NOT NULL)" in text
    assert "Notes:" in text


def test_build_schema_text_empty_returns_empty_string():
    assert build_schema_text([]) == ""


def test_select_relevant_tables_is_identity():
    selected = select_relevant_tables("What is total revenue by borough?", TAXI_SCHEMA)
    assert selected == TAXI_SCHEMA
    assert selected is not TAXI_SCHEMA


def test_introspect_with_mock_pg_cursor():
    class FakeCursor:
        def __init__(self) -> None:
            self.executed_sql: str | None = None
            self.executed_params: tuple[str, ...] | None = None

        def execute(self, sql: str, params: tuple[str, ...]) -> None:
            self.executed_sql = sql
            self.executed_params = params

        def fetchall(self) -> list[tuple[str, str, str, str]]:
            return [
                ("taxi_zones", "location_id", "integer", "NO"),
                ("taxi_zones", "zone", "text", "NO"),
                ("trips", "pickup_datetime", "timestamp without time zone", "NO"),
                ("trips", "total_amount", "numeric", "YES"),
            ]

    cur = FakeCursor()
    tables = introspect("postgresql://u:p@localhost:5432/taxi", cursor=cur)

    assert cur.executed_sql == PG_INTROSPECT_SQL
    assert cur.executed_params == ("public",)
    assert len(tables) == 2
    assert tables[0]["name"] == "taxi_zones"
    assert tables[0]["columns"] == [
        {"name": "location_id", "type": "integer", "nullable": False},
        {"name": "zone", "type": "text", "nullable": False},
    ]
    assert tables[1]["name"] == "trips"
    assert tables[1]["columns"][0]["nullable"] is False
    assert tables[1]["columns"][1]["nullable"] is True


def test_introspect_sqlite_fallback(tmp_path: Path):
    db_file = tmp_path / "sample.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "CREATE TABLE taxi_zones (location_id INTEGER NOT NULL, zone TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE trips (pickup_datetime TEXT NOT NULL, total_amount REAL)"
        )
        conn.commit()
    finally:
        conn.close()

    tables = introspect(f"sqlite:///{db_file.as_posix()}")
    by_name = {t["name"]: t for t in tables}

    assert set(by_name.keys()) == {"taxi_zones", "trips"}
    assert by_name["taxi_zones"]["columns"] == [
        {"name": "location_id", "type": "INTEGER", "nullable": False},
        {"name": "zone", "type": "TEXT", "nullable": False},
    ]
    assert by_name["trips"]["columns"] == [
        {"name": "pickup_datetime", "type": "TEXT", "nullable": False},
        {"name": "total_amount", "type": "REAL", "nullable": True},
    ]
