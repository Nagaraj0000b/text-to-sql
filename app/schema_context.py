"""Database schema introspection and compact prompt formatting.

Converts table metadata into a token-efficient text representation suitable
for LLM system prompts, provides PostgreSQL ``information_schema``
introspection (with a SQLite fallback and injectable cursor for unit tests),
and exposes the schema-retrieval hook mandated by PLAN.md decision #7.
"""

from __future__ import annotations

import sqlite3
from collections import OrderedDict
from typing import Any

PG_INTROSPECT_SQL = """
SELECT
    table_name,
    column_name,
    data_type,
    is_nullable
FROM information_schema.columns
WHERE table_schema = %s
ORDER BY table_name, ordinal_position
""".strip()


def _norm_col(name: str) -> str:
    """Normalize a column name for join-key comparison: lowercase, no underscores."""
    return name.lower().replace("_", "")


def detect_join_hints(tables: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Detect likely join keys across tables by column-name similarity.

    A hint is produced when a column of one table ends with (or equals) a
    column name of another table after lowercasing and stripping underscores
    — e.g. ``trips.pulocationid`` ↔ ``taxi_zones.locationid``. The shared
    suffix must be at least 4 characters to avoid noise from short names.

    Returns a mapping of table name to up to 6 human-readable hint strings.
    This is pure string logic over whatever schema was introspected, so it
    works for any database, not just the taxi fixture.
    """
    hints: dict[str, list[str]] = {}
    for table in tables:
        seen: set[str] = set()
        collected: list[str] = []
        for col in table.get("columns", []):
            norm_col = _norm_col(col["name"])
            if len(norm_col) < 4:
                continue
            for other in tables:
                if other["name"] == table["name"]:
                    continue
                for ocol in other.get("columns", []):
                    norm_other = _norm_col(ocol["name"])
                    if len(norm_other) < 4:
                        continue
                    if norm_col == norm_other or norm_col.endswith(norm_other) or norm_other.endswith(norm_col):
                        hint = f"{table['name']}.{col['name']} joins {other['name']}.{ocol['name']}"
                        if hint not in seen:
                            seen.add(hint)
                            collected.append(hint)
        if collected:
            hints[table["name"]] = collected[:6]
    return hints


def build_schema_text(tables: list[dict[str, Any]]) -> str:
    """Render structured table metadata into a compact prompt-ready schema block.

    Parameters
    ----------
    tables:
        Sequence of table dicts, each with:
        - ``name`` (str): table name
        - ``columns`` (list[dict]): items with ``name``, ``type``, and optional
          ``nullable`` (bool, defaults to ``True``)
        - ``notes`` (str, optional): free-form hints such as join keys, indexes,
          or enum value meanings

    Returns
    -------
    str
        Compact multi-line schema description ready for inclusion in a prompt.
    """
    if not tables:
        return ""

    blocks: list[str] = []
    join_hints = detect_join_hints(tables)
    for table in tables:
        table_name = table["name"]
        columns = table.get("columns", [])
        notes = (table.get("notes") or "").strip()

        lines = [f"Table: {table_name}"]
        for col in columns:
            col_name = col["name"]
            col_type = col["type"]
            nullable = col.get("nullable", True)
            null_flag = "nullable" if nullable else "NOT NULL"
            lines.append(f"  - {col_name} ({col_type}, {null_flag})")

        if notes:
            lines.append(f"  Notes: {notes}")
        for hint in join_hints.get(table_name, []):
            lines.append(f"  Join key: {hint}")

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def select_relevant_tables(
    question: str,
    tables: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Retrieval hook for schema pruning at scale (PLAN.md decision #7).

    Currently an identity function returning all tables unchanged, since the
    v1 NYC Taxi schema has only two tables and fits easily in the prompt.
    Future versions can replace the body with embedding/keyword retrieval
    without changing callers.
    """
    _ = question
    return list(tables)


def _rows_to_tables(
    rows: list[tuple[str, str, str, Any]],
) -> list[dict[str, Any]]:
    """Group ``(table_name, column_name, data_type, is_nullable)`` rows into table dicts."""
    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for table_name, column_name, data_type, is_nullable in rows:
        if isinstance(is_nullable, str):
            nullable = is_nullable.strip().upper() == "YES"
        else:
            nullable = bool(is_nullable)
        grouped.setdefault(table_name, []).append(
            {
                "name": column_name,
                "type": data_type,
                "nullable": nullable,
            }
        )
    return [
        {"name": name, "columns": cols, "notes": ""}
        for name, cols in grouped.items()
    ]


def _introspect_sqlite(connection_url: str) -> list[dict[str, Any]]:
    """Introspect a SQLite database URL (``sqlite:///path`` or ``sqlite:///:memory:``)."""
    path = connection_url.removeprefix("sqlite:///")
    if not path:
        path = ":memory:"

    conn = sqlite3.connect(path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
        table_names = [row[0] for row in cur.fetchall()]
        tables: list[dict[str, Any]] = []
        for table_name in table_names:
            # table_name comes directly from sqlite_master; quote identifier safely.
            quoted = table_name.replace('"', '""')
            cur.execute(f'PRAGMA table_info("{quoted}")')
            cols = [
                {
                    "name": row[1],
                    "type": row[2] or "TEXT",
                    "nullable": not bool(row[3]),
                }
                for row in cur.fetchall()
            ]
            tables.append({"name": table_name, "columns": cols, "notes": ""})
        return tables
    finally:
        conn.close()


def _open_pg_connection(connection_url: str) -> Any:
    """Open a PostgreSQL connection using ``psycopg`` (v3) or ``psycopg2``."""
    try:
        import psycopg  # type: ignore[import-not-found]

        return psycopg.connect(connection_url)
    except ImportError:
        pass

    try:
        import psycopg2  # type: ignore[import-not-found]

        return psycopg2.connect(connection_url)
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL introspection requires 'psycopg' or 'psycopg2' to be installed"
        ) from exc


def introspect(
    connection_url: str,
    *,
    schema: str = "public",
    cursor: Any | None = None,
) -> list[dict[str, Any]]:
    """Introspect database tables and columns into ``build_schema_text`` format.

    Parameters
    ----------
    connection_url:
        Database URL. PostgreSQL URLs query ``information_schema.columns``;
        ``sqlite:///...`` URLs fall back to ``sqlite3`` introspection for
        local/offline testing.
    schema:
        PostgreSQL schema name to inspect (default ``"public"``).
    cursor:
        Optional DB-API 2.0 cursor (e.g. a mock cursor in unit tests). When
        provided, ``PG_INTROSPECT_SQL`` is executed directly against it without
        opening a network connection.

    Returns
    -------
    list[dict[str, Any]]
        List of ``{"name": str, "columns": [...], "notes": ""}`` dicts.
    """
    if cursor is not None:
        cursor.execute(PG_INTROSPECT_SQL, (schema,))
        return _rows_to_tables(list(cursor.fetchall()))

    if connection_url.startswith("sqlite"):
        return _introspect_sqlite(connection_url)

    conn = _open_pg_connection(connection_url)
    try:
        with conn.cursor() as cur:
            cur.execute(PG_INTROSPECT_SQL, (schema,))
            return _rows_to_tables(list(cur.fetchall()))
    finally:
        conn.close()
