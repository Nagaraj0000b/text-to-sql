"""P0 test gate: health endpoint + docker-compose config validation."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app

ROOT = Path(__file__).resolve().parent.parent

client = TestClient(app)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Ensure no ambient env/.env leaks into settings during tests.

    Set to empty strings rather than deleting: pydantic-settings also reads
    the repo .env file, and real env vars take precedence over it.
    """
    for var in ("DATABASE_URL", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.setenv(var, "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- health endpoint ---


def test_health_returns_200_ok_without_db():
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db"] == "not_configured"
    assert body["llm_configured"] is False


def test_health_reports_llm_configured(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.com/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    get_settings.cache_clear()
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["llm_configured"] is True


def test_health_db_unreachable_does_not_crash(monkeypatch):
    # Port 1 on localhost: nothing listening, connect fails fast.
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:***@localhost:1/db")
    get_settings.cache_clear()
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["db"] == "unreachable"


def test_static_index_served():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text-to-sql" in resp.text


# --- config ---


def test_config_defaults_empty():
    settings = Settings()
    assert settings.DATABASE_URL == ""
    assert settings.LLM_BASE_URL == ""
    assert settings.LLM_API_KEY == ""
    assert settings.LLM_MODEL == ""


def test_config_loads_from_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x:***@db:5432/taxi")
    monkeypatch.setenv("LLM_MODEL", "llama-test")
    settings = Settings()
    assert settings.DATABASE_URL == "postgresql://x:***@db:5432/taxi"
    assert settings.LLM_MODEL == "llama-test"


# --- docker-compose validation ---


def test_docker_compose_p0_gate():
    yaml = pytest.importorskip("yaml", reason="pyyaml not installed")
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    assert "db" in services and "app" in services

    db = services["db"]
    assert db["image"].startswith("postgres:16")
    assert "pg_isready" in db["healthcheck"]["test"][-1]
    assert any("pgdata" in str(v) for v in db["volumes"])

    app_svc = services["app"]
    depends = app_svc["depends_on"]
    # depends_on may be a list or a mapping {db: {condition: service_healthy}}
    if isinstance(depends, dict):
        assert "db" in depends
        assert depends["db"]["condition"] == "service_healthy"
    else:
        assert "db" in depends

    ports = [str(p) for p in app_svc["ports"]]
    assert any("8000" in p for p in ports)
