"""Tests for automatic join-key hints in schema_context.

The hints are what stop the LLM from inventing ``pu_location_id``-style
columns: the prompt now states the real join keys explicitly.
"""

from __future__ import annotations

from app.schema_context import build_schema_text, detect_join_hints

TAXI_LIKE = [
    {
        "name": "trips",
        "columns": [
            {"name": "vendor", "type": "text", "nullable": True},
            {"name": "pulocationid", "type": "integer", "nullable": True},
            {"name": "dolocationid", "type": "integer", "nullable": True},
            {"name": "total_amount", "type": "numeric", "nullable": True},
        ],
        "notes": "",
    },
    {
        "name": "taxi_zones",
        "columns": [
            {"name": "locationid", "type": "integer", "nullable": False},
            {"name": "borough", "type": "text", "nullable": True},
        ],
        "notes": "",
    },
]


def test_detect_join_hints_finds_suffix_matches():
    hints = detect_join_hints(TAXI_LIKE)
    assert "trips.pulocationid joins taxi_zones.locationid" in hints["trips"]
    assert "trips.dolocationid joins taxi_zones.locationid" in hints["trips"]
    # Reverse direction also detected.
    assert any("taxi_zones.locationid joins trips.pulocationid" in h for h in hints["taxi_zones"])


def test_join_hints_ignore_short_names():
    tables = [
        {"name": "a", "columns": [{"name": "id", "type": "int"}], "notes": ""},
        {"name": "b", "columns": [{"name": "user_id", "type": "int"}], "notes": ""},
    ]
    # "id" normalizes to 2 chars — below the 4-char threshold, no noise.
    assert detect_join_hints(tables) == {}


def test_join_hints_exact_match_across_tables():
    tables = [
        {"name": "orders", "columns": [{"name": "customer_id", "type": "int"}], "notes": ""},
        {"name": "customers", "columns": [{"name": "customer_id", "type": "int"}], "notes": ""},
    ]
    hints = detect_join_hints(tables)
    assert "orders.customer_id joins customers.customer_id" in hints["orders"]


def test_build_schema_text_includes_join_keys():
    text = build_schema_text(TAXI_LIKE)
    assert "Join key: trips.pulocationid joins taxi_zones.locationid" in text
    assert "Join key: taxi_zones.locationid joins trips.pulocationid" in text


def test_build_schema_text_unchanged_when_no_hints():
    tables = [{"name": "lonely", "columns": [{"name": "aaaa", "type": "text"}], "notes": ""}]
    assert "Join key:" not in build_schema_text(tables)