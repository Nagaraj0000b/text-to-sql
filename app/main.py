"""FastAPI app — P0 skeleton: health endpoint + static placeholder UI."""

import socket
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import get_settings

app = FastAPI(title="text-to-sql", version="0.1.0")

STATIC_DIR = Path(__file__).parent / "static"

DB_CONNECT_TIMEOUT_S = 2


def _db_status(database_url: str) -> str:
    """Lightweight DB check: TCP connect to host:port from DATABASE_URL.

    No driver dependency in P0 — this only proves the DB is reachable.
    Never raises; always returns a status string.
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


@app.get("/api/health")
def health() -> dict:
    settings = get_settings()
    return {
        "status": "ok",
        "db": _db_status(settings.DATABASE_URL),
        "llm_configured": bool(
            settings.LLM_BASE_URL and settings.LLM_API_KEY and settings.LLM_MODEL
        ),
    }


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
