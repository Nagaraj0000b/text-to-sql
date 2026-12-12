"""Unit tests for app.sqlgen with a fake LLM."""

from __future__ import annotations

import pytest

from app.schema_context import build_schema_text
from app.sqlgen import (
    TAXI_SCHEMA,
    build_messages,
    default_schema_text,
    extract_sql,
    generate_sql,
    load_prompt,
)


class FakeLLM:
    """Deterministic test double recording messages and returning canned text."""

    def __init__(self, response: str) -> None:
        self.response = response
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        _ = json_mode
        self.calls.append(messages)
        return self.response


def test_generate_sql_strips_fences_and_takes_first_statement():
    raw = (
        "Here is your query:\n"
        "```sql\n"
        "SELECT SUM(total_amount) AS total_revenue FROM trips LIMIT 1;\n"
        "DROP TABLE trips;\n"
        "```\n"
    )
    fake = FakeLLM(raw)
    sql = generate_sql(
        question="What is the total revenue?",
        schema_text=default_schema_text(),
        llm=fake,
    )

    assert sql == "SELECT SUM(total_amount) AS total_revenue FROM trips LIMIT 1"
    assert len(fake.calls) == 1


def test_extract_sql_preserves_semicolon_inside_string_literal():
    raw = "```sql\nSELECT 'a;b' AS label FROM trips LIMIT 5;\nSELECT 2;\n```"
    assert extract_sql(raw) == "SELECT 'a;b' AS label FROM trips LIMIT 5"


def test_system_prompt_contains_schema_dialect_rules_and_fewshot():
    schema_text = build_schema_text(TAXI_SCHEMA)
    messages = build_messages(
        question="Top 5 pickup zones by revenue?",
        schema_text=schema_text,
    )

    assert len(messages) == 2
    system_msg = messages[0]
    user_msg = messages[1]

    assert system_msg["role"] == "system"
    assert "Table: trips" in system_msg["content"]
    assert "Table: taxi_zones" in system_msg["content"]
    assert "SELECT" in system_msg["content"]
    assert "LIMIT" in system_msg["content"]
    assert "taxi_zones" in system_msg["content"]
    assert "pickup_datetime" in system_msg["content"]

    fewshot = load_prompt("fewshot.md")
    assert fewshot in system_msg["content"]
    # Verify all 8 hand-written few-shot examples exist.
    assert fewshot.count("### Example ") == 8

    assert user_msg["role"] == "user"
    assert "Top 5 pickup zones by revenue?" in user_msg["content"]


def test_history_included_when_passed():
    fake = FakeLLM("SELECT date_trunc('month', pickup_datetime), COUNT(*) FROM trips GROUP BY 1 LIMIT 100;")
    history = [
        {"role": "user", "content": "How many trips in 2024?"},
        {"role": "assistant", "content": "SELECT COUNT(*) FROM trips LIMIT 1"},
    ]

    sql = generate_sql(
        question="Now group by month",
        schema_text=default_schema_text(),
        history=history,
        llm=fake,
    )

    assert "date_trunc('month', pickup_datetime)" in sql
    user_content = fake.calls[0][1]["content"]
    assert "How many trips in 2024?" in user_content
    assert "SELECT COUNT(*) FROM trips LIMIT 1" in user_content
    assert "Now group by month" in user_content


def test_history_supports_question_sql_dicts():
    messages = build_messages(
        question="Filter to cash only",
        schema_text=default_schema_text(),
        history=[{"question": "Total revenue?", "sql": "SELECT SUM(total_amount) FROM trips LIMIT 1"}],
    )
    user_content = messages[1]["content"]
    assert "Total revenue?" in user_content
    assert "SELECT SUM(total_amount) FROM trips LIMIT 1" in user_content


def test_taxi_schema_fixture_matches_plan_section_4():
    by_name = {t["name"]: t for t in TAXI_SCHEMA}
    assert set(by_name.keys()) == {"trips", "taxi_zones"}

    trip_cols = {c["name"] for c in by_name["trips"]["columns"]}
    expected_trip_cols = {
        "vendor",
        "pickup_datetime",
        "dropoff_datetime",
        "pickup_location_id",
        "dropoff_location_id",
        "pickup_lat",
        "pickup_lon",
        "dropoff_lat",
        "dropoff_lon",
        "rate_code_id",
        "store_and_fwd_flag",
        "passenger_count",
        "trip_distance",
        "payment_type",
        "fare_amount",
        "total_amount",
    }
    assert expected_trip_cols.issubset(trip_cols)

    zone_cols = {c["name"] for c in by_name["taxi_zones"]["columns"]}
    assert {"location_id", "borough", "zone"}.issubset(zone_cols)


@pytest.mark.parametrize(
    ("question", "canned_sql", "expected_token"),
    [
        ("Total revenue in Jan 2024?", "SELECT SUM(total_amount) FROM trips LIMIT 1;", "SUM(total_amount)"),
        ("Monthly trip counts?", "SELECT date_trunc('month', pickup_datetime), COUNT(*) FROM trips GROUP BY 1 LIMIT 100;", "date_trunc"),
        ("Revenue by borough?", "SELECT z.borough, SUM(t.total_amount) FROM trips t JOIN taxi_zones z ON t.pickup_location_id = z.location_id GROUP BY 1 LIMIT 10;", "taxi_zones"),
        ("Top 10 pickup zones?", "SELECT z.zone, COUNT(*) FROM trips t JOIN taxi_zones z ON t.pickup_location_id = z.location_id GROUP BY 1 ORDER BY 2 DESC LIMIT 10;", "LIMIT 10"),
        ("Credit card vs cash trips?", "SELECT payment_type, COUNT(*) FROM trips WHERE payment_type IN (1, 2) GROUP BY 1 LIMIT 10;", "payment_type"),
        ("Average trip distance?", "SELECT AVG(trip_distance) FROM trips LIMIT 1;", "trip_distance"),
        ("Trips by hour of day?", "SELECT EXTRACT(HOUR FROM pickup_datetime), COUNT(*) FROM trips GROUP BY 1 LIMIT 24;", "EXTRACT(HOUR"),
        ("Compare vendors by revenue?", "SELECT vendor, SUM(total_amount) FROM trips GROUP BY 1 LIMIT 20;", "vendor"),
        ("Average fare from JFK?", "SELECT AVG(t.fare_amount) FROM trips t JOIN taxi_zones z ON t.pickup_location_id = z.location_id WHERE z.zone = 'JFK Airport' LIMIT 1;", "JFK Airport"),
        ("Average passenger count?", "SELECT AVG(passenger_count) FROM trips LIMIT 1;", "passenger_count"),
    ],
)
def test_ten_canned_questions_smoke(question: str, canned_sql: str, expected_token: str):
    fake = FakeLLM(f"```sql\n{canned_sql}\n```")
    sql = generate_sql(question=question, schema_text=default_schema_text(), llm=fake)
    assert sql.upper().startswith("SELECT")
    assert "LIMIT" in sql.upper()
    assert expected_token in sql
