from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+asyncpg://ast:ast@postgres:5432/ast"
    redis_url: str = "redis://redis:6379/0"
    api_key: str = ""

    enabled_providers: str = (
        "auto_ru,drom"
    )
    browser_headless: bool = True
    browser_executable_path: str | None = None

    marketplace_transport: Literal["http", "selenium"] = "http"
    auto_ru_transport: Literal["default", "playwright"] = "playwright"
    mobile_api_username: str = ""
    mobile_api_password: str = ""
    mobile_enabled: bool = Field(
        default=False, validation_alias=AliasChoices("MOBILE_API_ENABLED", "MOBILE_ENABLED")
    )
    storage_path: str = "/data/documents"
    templates_path: str = "templates"

    codex_executable: str = "codex"
    codex_text_model: str = "gpt-5.6-luna"
    codex_text_reasoning_effort: Literal["", "low", "medium", "high", "xhigh", "max", "ultra"] = "medium"
    codex_photo_model: str = "gpt-6.1-terra"
    codex_photo_reasoning_effort: Literal["", "low", "medium", "high", "xhigh", "max", "ultra"] = "medium"
    codex_timeout_seconds: int = Field(default=180, gt=0)
    codex_photo_timeout_seconds: int = Field(default=120, gt=0)

    mail_address: str = ""
    mail_app_password: str = ""
    mail_imap_host: str = "imap.yandex.ru"
    mail_imap_port: int = 993
    mail_smtp_host: str = "smtp.yandex.ru"
    mail_smtp_port: int = 465
    mail_sent_folder: str = ""
    mail_poll_interval_seconds: int = Field(default=60, gt=0)
    mail_processing_concurrency: int = Field(default=1, ge=1, le=8)
    
    company_contact: str = "AST Auto · demo@example.test"
    search_cache_ttl: int = 300


@lru_cache
def get_settings() -> Settings:
    return Settings()
