"""SQLite-backed chat session store for the text-to-sql application.

Persists chat sessions, ordered conversation messages (including generated SQL
and result metadata), and per-session clarification round counters in a local
SQLite database (default ``data/sessions.db``).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("data/sessions.db")
DEFAULT_HISTORY_LAST_N = 6
MAX_HISTORY_CONTENT_CHARS = 2000

_ALLOWED_ROLES = frozenset({"user", "assistant", "system"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    clarification_rounds INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    sql TEXT,
    rows_meta TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session_id
    ON messages(session_id, id);
"""


@dataclass
class Message:
    """Single message turn stored in a chat session.

    Attributes:
        role: Speaker role (``"user"``, ``"assistant"``, or ``"system"``).
        content: Plain-text message content.
        sql: Optional generated PostgreSQL query associated with an assistant turn.
        rows_meta: Optional JSON-serializable metadata about query results
            (columns, row count, elapsed time, truncated flag, preview rows).
        created_at: ISO-8601 UTC timestamp string.
    """

    role: str
    content: str
    sql: str | None = None
    rows_meta: dict[str, Any] | None = None
    created_at: str = field(default_factory=lambda: _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        """Serialize the message into a JSON-compatible dictionary."""
        return {
            "role": self.role,
            "content": self.content,
            "sql": self.sql,
            "rows_meta": self.rows_meta,
            "created_at": self.created_at,
        }


@dataclass
class Session:
    """Chat session aggregate holding metadata, messages, and clarification state.

    Attributes:
        id: Unique session identifier (UUID4 hex string).
        created_at: ISO-8601 UTC creation timestamp.
        messages: Ordered list of :class:`Message` records in this session.
        clarification_rounds: Number of clarification rounds asked for the
            current unresolved question (reset to 0 once SQL runs).
    """

    id: str
    created_at: str
    messages: list[Message] = field(default_factory=list)
    clarification_rounds: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the session and its messages into a JSON-compatible dict."""
        return {
            "session_id": self.id,
            "created_at": self.created_at,
            "clarification_rounds": self.clarification_rounds,
            "messages": [msg.to_dict() for msg in self.messages],
        }


def _utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


def _resolve_db_path(db_path: Path | str | None) -> Path:
    """Resolve the SQLite database file path, defaulting to ``DEFAULT_DB_PATH``."""
    return Path(db_path) if db_path is not None else DEFAULT_DB_PATH


def _connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection and ensure the session schema exists.

    Automatically creates parent directories for file-backed databases and
    enables foreign key enforcement.

    Args:
        db_path: Optional override path for the SQLite file.

    Returns:
        An open :class:`sqlite3.Connection` with ``row_factory`` set to
        :class:`sqlite3.Row`.
    """
    resolved = _resolve_db_path(db_path)
    if str(resolved) != ":memory:":
        resolved.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(resolved), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA_SQL)
    return conn


def create_session(*, db_path: Path | str | None = None) -> Session:
    """Create and persist a new empty chat session.

    Args:
        db_path: Optional SQLite database path override.

    Returns:
        The newly created :class:`Session`.
    """
    session_id = uuid.uuid4().hex
    created_at = _utc_now_iso()

    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, created_at, clarification_rounds) VALUES (?, ?, ?)",
            (session_id, created_at, 0),
        )

    return Session(
        id=session_id,
        created_at=created_at,
        messages=[],
        clarification_rounds=0,
    )


def get_session(
    session_id: str,
    *,
    db_path: Path | str | None = None,
) -> Session | None:
    """Load a session and all its ordered messages by ID.

    Args:
        session_id: Unique session identifier.
        db_path: Optional SQLite database path override.

    Returns:
        The hydrated :class:`Session`, or ``None`` if no session matches
        *session_id*.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        return None

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, created_at, clarification_rounds FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None

        msg_rows = conn.execute(
            """
            SELECT role, content, sql, rows_meta, created_at
            FROM messages
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()

    messages: list[Message] = []
    for msg_row in msg_rows:
        raw_meta = msg_row["rows_meta"]
        rows_meta = json.loads(raw_meta) if raw_meta else None
        messages.append(
            Message(
                role=msg_row["role"],
                content=msg_row["content"],
                sql=msg_row["sql"],
                rows_meta=rows_meta,
                created_at=msg_row["created_at"],
            )
        )

    return Session(
        id=row["id"],
        created_at=row["created_at"],
        messages=messages,
        clarification_rounds=int(row["clarification_rounds"]),
    )


def list_sessions(*, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """List all sessions, newest first, with a display title and message count.

    Args:
        db_path: Optional SQLite database path override.

    Returns:
        One dict per session: ``id``, ``created_at``, ``title`` (first user
        message truncated to 80 chars, or ``"New chat"`` when the session is
        still empty), and ``message_count``.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                s.id,
                s.created_at,
                (SELECT m.content FROM messages m
                  WHERE m.session_id = s.id AND m.role = 'user'
                  ORDER BY m.id LIMIT 1) AS title,
                (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id)
                  AS message_count
            FROM sessions s
            ORDER BY s.created_at DESC, s.id DESC
            """
        ).fetchall()

    return [
        {
            "id": row["id"],
            "created_at": row["created_at"],
            "title": (row["title"] or "New chat")[:80],
            "message_count": int(row["message_count"]),
        }
        for row in rows
    ]


def append_message(
    session_id: str,
    role: str,
    content: str,
    *,
    sql: str | None = None,
    rows_meta: dict[str, Any] | None = None,
    db_path: Path | str | None = None,
) -> Message:
    """Append a message to an existing session and persist it to SQLite.

    Args:
        session_id: Target session identifier.
        role: Message role (``"user"``, ``"assistant"``, or ``"system"``).
        content: Plain-text message content.
        sql: Optional SQL statement produced during this turn.
        rows_meta: Optional JSON-serializable query result metadata.
        db_path: Optional SQLite database path override.

    Returns:
        The persisted :class:`Message` instance.

    Raises:
        ValueError: If *role* is not an allowed role.
        KeyError: If *session_id* does not exist in the store.
    """
    if role not in _ALLOWED_ROLES:
        raise ValueError(f"Unsupported message role: {role!r}")

    created_at = _utc_now_iso()
    meta_json = json.dumps(rows_meta) if rows_meta is not None else None

    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if exists is None:
            raise KeyError(f"Session not found: {session_id}")

        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, sql, rows_meta, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, role, content, sql, meta_json, created_at),
        )

    return Message(
        role=role,
        content=content,
        sql=sql,
        rows_meta=rows_meta,
        created_at=created_at,
    )


def update_clarification_rounds(
    session_id: str,
    rounds: int,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Persist an updated clarification round count for a session.

    Args:
        session_id: Target session identifier.
        rounds: Non-negative integer count of clarification rounds.
        db_path: Optional SQLite database path override.

    Raises:
        ValueError: If *rounds* is negative.
    """
    if rounds < 0:
        raise ValueError("rounds must be >= 0")

    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE sessions SET clarification_rounds = ? WHERE id = ?",
            (rounds, session_id),
        )


def _truncate_text(text: str, max_chars: int = MAX_HISTORY_CONTENT_CHARS) -> str:
    """Truncate text cleanly to fit within prompt context budgets."""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def history_for_llm(
    session: Session,
    last_n: int = DEFAULT_HISTORY_LAST_N,
) -> list[dict[str, str]]:
    """Format the most recent session turns for LLM prompt context.

    Includes prior assistant SQL alongside plain text so follow-up questions
    (e.g. "now group by month") can reference earlier queries without blowing
    up the context window.

    Args:
        session: Session whose messages should be formatted.
        last_n: Maximum number of trailing messages to include (default 6).

    Returns:
        List of ``{"role": str, "content": str}`` dicts ready for
        ``ambiguity.classify`` and ``sqlgen.generate_sql``.
    """
    if last_n <= 0 or not session.messages:
        return []

    recent = session.messages[-last_n:]
    formatted: list[dict[str, str]] = []
    for msg in recent:
        if msg.role not in _ALLOWED_ROLES:
            continue
        parts: list[str] = []
        if msg.content and msg.content.strip():
            parts.append(msg.content.strip())
        if msg.sql and msg.sql.strip():
            parts.append(f"SQL: {msg.sql.strip()}")
        combined = "\n".join(parts)
        if combined:
            formatted.append(
                {
                    "role": msg.role,
                    "content": _truncate_text(combined),
                }
            )
    return formatted
