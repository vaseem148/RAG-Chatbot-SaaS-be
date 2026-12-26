"""Settings from the environment (and `.env` in development)."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    app_version: str = "1.0.0"

    # Database. Without a URL, development starts a real PostgreSQL in EMBEDDED_PG_DIR (pgserver).
    database_url: str | None = None
    embedded_pg_dir: str = ".pgdata"
    db_pool_size: int = 12

    # Browser origins of the app (comma separated). The first one is used in links and embed codes.
    web_origin: str = "http://localhost:3021"
    cookie_secure: bool = False
    session_days: int = 30

    # Argon2id cost (OWASP baseline: m=19 MiB, t=2, p=1).
    argon2_memory_kib: int = 19_456
    argon2_time_cost: int = 2

    # The local models that search and that decide whether a question can be answered.
    models_dir: str = str(ROOT / ".cache" / "models")
    model_threads: int = 0  # 0: half of the machine's processors, at most 4

    # Claude writes the answers when credentials are there (ANTHROPIC_API_KEY or `ant auth login`).
    # Without them Sanad quotes the sentences that hold the answer, and says that it does.
    ai: Literal["auto", "off"] = "auto"
    anthropic_model: str = "claude-opus-5-6"
    ai_effort: Literal["low", "medium", "high"] = "low"
    ai_timeout_seconds: float = 45.0

    # Reading documents.
    max_upload_mb: int = 20
    max_pages: int = 300
    read_timeout_seconds: float = 120.0
    allow_private_urls: bool | None = Field(
        default=None, description="Read websites on this machine or network. Never in production."
    )

    # The demo: every visitor gets a workspace of their own that disappears again.
    demo_enabled: bool = True
    demo_hours: int = 24
    demo_limit: int = 60

    run_jobs: bool = True
    rate_limit_enabled: bool = True
    log_level: str = "INFO"
    log_json: bool | None = None

    @model_validator(mode="after")
    def _check_production(self) -> "Settings":
        if self.env == "production":
            if not self.database_url:
                raise ValueError("DATABASE_URL is required in production")
            if self.allow_private_urls:
                raise ValueError("ALLOW_PRIVATE_URLS must not be set in production")
        return self

    @property
    def allowed_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.web_origin.split(",") if o.strip()]

    @property
    def web_url(self) -> str:
        return self.allowed_origins[0]

    @property
    def private_urls(self) -> bool:
        return self.env != "production" if self.allow_private_urls is None else self.allow_private_urls

    @property
    def json_logs(self) -> bool:
        return self.log_json if self.log_json is not None else self.env == "production"

    @property
    def threads(self) -> int:
        return self.model_threads or max(1, min(4, (os.cpu_count() or 2) // 2))


@lru_cache
def get_settings() -> Settings:
    return Settings()
