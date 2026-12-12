"""Prompt assembly and SQL generation for the NYC Taxi text-to-SQL pipeline.

Combines the schema context, PostgreSQL dialect rules, hand-written few-shot
examples, and optional conversation history into chat messages, invokes
``LLMClient.chat``, and extracts a clean single SQL statement from the model's
response.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.llm import LLMClient
from app.schema_context import build_schema_text

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

# NYC Taxi schema fixture matching PLAN.md section 4 (used by prompts & tests).
TAXI_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "trips",
        "columns": [
            {"name": "vendor", "type": "text", "nullable": False},
            {"name": "pickup_datetime", "type": "timestamp", "nullable": False},
            {"name": "dropoff_datetime", "type": "timestamp", "nullable": False},
            {"name": "pickup_location_id", "type": "integer", "nullable": False},
            {"name": "dropoff_location_id", "type": "integer", "nullable": False},
            {"name": "pickup_lat", "type": "double precision", "nullable": True},
            {"name": "pickup_lon", "type": "double precision", "nullable": True},
            {"name": "dropoff_lat", "type": "double precision", "nullable": True},
            {"name": "dropoff_lon", "type": "double precision", "nullable": True},
            {"name": "rate_code_id", "type": "integer", "nullable": True},
            {"name": "store_and_fwd_flag", "type": "text", "nullable": True},
            {"name": "passenger_count", "type": "integer", "nullable": True},
            {"name": "trip_distance", "type": "double precision", "nullable": True},
            {"name": "payment_type", "type": "integer", "nullable": True},
            {"name": "fare_amount", "type": "numeric(10,2)", "nullable": True},
            {"name": "total_amount", "type": "numeric(10,2)", "nullable": True},
        ],
        "notes": (
            "NYC TLC taxi trips fact table. Indexed on pickup_datetime, "
            "pickup_location_id, and total_amount. Join pickup_location_id / "
            "dropoff_location_id to taxi_zones.location_id. "
            "payment_type: 1=Credit card, 2=Cash, 3=No charge, 4=Dispute, "
            "5=Unknown, 6=Voided."
        ),
    },
    {
        "name": "taxi_zones",
        "columns": [
            {"name": "location_id", "type": "integer", "nullable": False},
            {"name": "borough", "type": "text", "nullable": False},
            {"name": "zone", "type": "text", "nullable": False},
            {"name": "service_zone", "type": "text", "nullable": True},
        ],
        "notes": "TLC lookup table mapping location_id to NYC borough and zone name.",
    },
]

_FENCE_BLOCK_RE = re.compile(
    r"```(?:sql|postgresql|postgres)?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)


def default_schema_text() -> str:
    """Return the prompt-ready schema text for ``TAXI_SCHEMA``."""
    return build_schema_text(TAXI_SCHEMA)


def load_prompt(filename: str) -> str:
    """Load a prompt template file from ``app/prompts/``."""
    path = PROMPTS_DIR / filename
    return path.read_text(encoding="utf-8").strip()


def _format_history(history: list[dict[str, str]] | None) -> str:
    """Format prior conversation turns for inclusion in the generation prompt.

    Accepts either chat-style ``{"role": ..., "content": ...}`` dicts or
    turn-style ``{"question": ..., "sql": ...}`` dicts.
    """
    if not history:
        return ""

    lines = ["Conversation history:"]
    for item in history:
        if "role" in item and "content" in item:
            lines.append(f"{item['role'].capitalize()}: {item['content']}")
        elif "question" in item:
            lines.append(f"User: {item['question']}")
            if item.get("sql"):
                lines.append(f"Assistant SQL: {item['sql']}")
    lines.append("")
    return "\n".join(lines) + "\n"


def _first_sql_statement(sql: str) -> str:
    """Return the first SQL statement, ignoring semicolons inside string literals."""
    in_single = False
    in_double = False
    i = 0
    length = len(sql)

    while i < length:
        ch = sql[i]
        if ch == "'" and not in_double:
            # Handle escaped '' inside single-quoted SQL strings.
            if in_single and i + 1 < length and sql[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            if in_double and i + 1 < length and sql[i + 1] == '"':
                i += 2
                continue
            in_double = not in_double
        elif ch == ";" and not in_single and not in_double:
            candidate = sql[:i].strip()
            if candidate:
                return candidate
            sql = sql[i + 1 :]
            length = len(sql)
            i = 0
            continue
        i += 1

    return sql.strip()


def extract_sql(raw_response: str) -> str:
    """Extract clean SQL from an LLM response.

    Strips markdown code fences (e.g. ```` ```sql ... ``` ````), removes
    leading/trailing whitespace, and returns only the first SQL statement.
    """
    text = raw_response.strip()
    fence_match = _FENCE_BLOCK_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()
    else:
        # Handle unclosed or bare code fences gracefully.
        text = re.sub(
            r"^\s*```(?:sql|postgresql|postgres)?\s*", "", text, flags=re.IGNORECASE
        )
        text = re.sub(r"\s*```\s*$", "", text)

    return _first_sql_statement(text)


def build_messages(
    question: str,
    schema_text: str,
    history: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Assemble ``[system, user]`` chat messages for SQL generation."""
    if not question or not question.strip():
        raise ValueError("question must be a non-empty string")

    system_template = load_prompt("system.md")
    fewshot_text = load_prompt("fewshot.md")
    generate_template = load_prompt("generate.md")

    system_content = system_template.format(
        schema=schema_text.strip(),
        fewshot=fewshot_text,
    )
    user_content = generate_template.format(
        history=_format_history(history),
        question=question.strip(),
    )

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


def generate_sql(
    question: str,
    schema_text: str,
    history: list[dict[str, str]] | None = None,
    llm: Any | None = None,
) -> str:
    """Generate a single PostgreSQL SELECT statement for ``question``.

    Parameters
    ----------
    question:
        Plain-English analytical question from the user.
    schema_text:
        Compact schema description produced by ``build_schema_text``.
    history:
        Optional prior conversation turns for follow-up questions.
    llm:
        Optional LLM client exposing ``chat(messages) -> str``. When omitted,
        a default ``LLMClient.from_settings()`` is created and closed after use.

    Returns
    -------
    str
        Cleaned single SQL statement with markdown fences stripped.
    """
    messages = build_messages(question=question, schema_text=schema_text, history=history)

    if llm is not None:
        raw = llm.chat(messages)
        return extract_sql(raw)

    with LLMClient.from_settings() as client:
        raw = client.chat(messages)
    return extract_sql(raw)
