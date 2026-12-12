"""Application settings loaded from environment / .env (pydantic-settings v2)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All config comes from env vars / .env file. Everything is optional in P0
    so the app boots (and /api/health stays green) before DB/LLM exist."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    DATABASE_URL: str = ""
    LLM_BASE_URL: str = ""
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
