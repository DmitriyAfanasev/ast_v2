"""Типизированные параметры приложения и инфраструктуры."""

from datetime import date, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.calls import WorkHours
from app.domain.followups import FollowupMode, FollowupPolicy
from app.domain.markup import Markup


class OfferPricing(BaseSettings):
    """Читает параметры автоматического расчёта КП для почты и заявок по ссылке."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    leasing_vat_rate: Decimal = Field(default=Decimal("0.22"), ge=0, allow_inf_nan=False)
    leasing_markup_min_rub: Decimal = Field(default=Markup.minimum, ge=0, allow_inf_nan=False)
    leasing_markup_rate: Decimal = Field(default=Markup.rate, ge=0, allow_inf_nan=False)

    @property
    def markup(self) -> Markup:
        """Возвращает правило наценки для всех этапов одного расчёта."""
        return Markup(self.leasing_markup_min_rub, self.leasing_markup_rate)


class Settings(BaseSettings):
    """Настройки поиска, обработки почты и подготовки предложений."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    enabled_providers: str = "auto_ru,drom,avtonika"
    avtonika_api_url: str = "https://api.avtonika.su"
    avtonika_device_id: str = ""
    browser_headless: bool = True
    browser_disk_cache_mib: int = Field(default=256, ge=1, le=4096)
    browser_session_max_pages: int = Field(default=200, ge=1, le=10000)
    browser_executable_path: str | None = None
    browser_error_screenshot_dir: str = ""

    marketplace_interval_seconds: float = Field(default=0, ge=0, le=60)
    marketplace_spacing_db: Path = Path.home() / ".cache" / "ast-leasing" / "requests.sqlite"
    marketplace_transport: Literal["http", "selenium"] = "http"
    auto_ru_transport: Literal["default", "playwright"] = "playwright"
    auto_ru_proxy_server: str = ""
    auto_ru_proxy_username: str = ""
    auto_ru_proxy_password: SecretStr = SecretStr("")
    auto_ru_browser_profile_path: str = ""
    avito_proxy_server: str = ""
    avito_proxy_username: str = ""
    avito_proxy_password: SecretStr = SecretStr("")
    avito_browser_profile_path: Path = Path.home() / ".cache" / "ast-leasing" / "avito-profile"
    avito_wayland: bool = False
    avito_check_attempts: int = Field(default=3, ge=1, le=5)
    avito_session_idle_seconds: int = Field(default=300, ge=0, le=3600)
    storage_path: str = "/data/documents"

    codex_executable: str = "codex"
    codex_text_model: str = "gpt-5.6-luna"
    codex_text_reasoning_effort: Literal["", "low", "medium", "high", "xhigh", "max", "ultra"] = (
        "medium"
    )
    codex_photo_model: str = "gpt-6.1-terra"
    codex_photo_reasoning_effort: Literal["", "low", "medium", "high", "xhigh", "max", "ultra"] = (
        "medium"
    )
    leasing_search_timeout_seconds: int = Field(default=1800, gt=0)
    leasing_photo_mode: Literal["codex", "hybrid"] = "codex"
    leasing_gallery_timeout_seconds: int = Field(default=120, gt=0)
    leasing_retouch_timeout_seconds: int = Field(default=600, gt=0)
    codex_timeout_seconds: int = Field(default=60, gt=0)
    codex_photo_timeout_seconds: int = Field(default=120, gt=0)
    reference_search_engine: Literal["disabled", "bing", "google", "yandex"] = "bing"

    mail_address: str = ""
    mail_app_password: str = ""
    mail_imap_host: str = "imap.yandex.ru"
    mail_imap_port: int = 993
    mail_smtp_host: str = "smtp.yandex.ru"
    mail_smtp_port: int = 465
    mail_sent_folder: str = ""
    mail_followups_mode: FollowupMode = "off"
    mail_followups_from: date | None = None
    mail_followups_control_recipient: str = ""
    mail_poll_interval_seconds: int = Field(default=60, gt=0)
    mail_processing_concurrency: int = Field(default=10, ge=1, le=10)
    mail_work_start: time = time(9)
    mail_work_end: time = time(18)
    mail_work_timezone: str = "Europe/Samara"
    mail_days_off: frozenset[date] = frozenset()
    mail_working_days: frozenset[date] = frozenset()
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_manual_search_chat_id: str = ""
    telegram_reports_chat_id: str = ""
    telegram_call_reminders_enabled: bool = False
    telegram_report_time: time = time(17)
    telegram_report_timezone: str = "Europe/Samara"
    telegram_cabinet_api: AnyHttpUrl = AnyHttpUrl("http://api:8000")
    telegram_cabinet_user_id: int | None = Field(default=None, gt=0)
    channel_telegram_token: SecretStr = SecretStr("")
    channel_telegram_secret: SecretStr = SecretStr("")
    channel_max_token: SecretStr = SecretStr("")
    channel_max_secret: SecretStr = SecretStr("")
    channel_telegram_url: AnyHttpUrl = AnyHttpUrl("https://api.telegram.org")
    channel_max_url: AnyHttpUrl = AnyHttpUrl("https://platform-api2.max.ru")
    auth_public_url: AnyHttpUrl | None = None
    auth_verification_daily_limit: int = Field(default=80, ge=1, le=200)

    @field_validator("telegram_cabinet_user_id", mode="before")
    @classmethod
    def empty_cabinet_id(cls, value: object) -> object:
        """Пустой идентификатор снимает ограничение пилотного запуска."""
        return None if value == "" else value

    @property
    def shared_telegram(self) -> bool:
        """Включает общий polling только при явной настройке секрета и отсутствии другого бота."""
        return bool(
            self.telegram_bot_token
            and self.channel_telegram_secret
            and not self.channel_telegram_token
        )

    @property
    def followups(self) -> FollowupPolicy:
        """Без даты запуска клиентские напоминания отключены."""
        return FollowupPolicy(
            mailbox=self.mail_address.strip().casefold(),
            mode=self.mail_followups_mode,
            since=self.mail_followups_from,
            control=self.mail_followups_control_recipient.strip().casefold(),
        )

    @field_validator("mail_followups_from", mode="before")
    @classmethod
    def empty_followups_date(cls, value: object) -> object:
        """Считает пустую переменную окружения выключателем."""
        return None if value == "" else value

    @property
    def work_hours(self) -> WorkHours:
        """Строит рабочий календарь для сроков звонков по КП."""
        return WorkHours(
            self.mail_work_start,
            self.mail_work_end,
            ZoneInfo(self.mail_work_timezone),
            self.mail_days_off,
            self.mail_working_days,
        )

    @field_validator("telegram_report_time")
    @classmethod
    def local_report_time(cls, value: time) -> time:
        """Принимает местное время без смещения, зона задаётся отдельно."""
        if value.tzinfo is not None:
            raise ValueError("Укажите местное время отчёта без часового пояса")
        return value

    @field_validator("auth_public_url", mode="before")
    @classmethod
    def empty_public_url(cls, value: object) -> object:
        """Пустой адрес отключает отправку писем регистрации и восстановления."""
        return None if value == "" else value

    @field_validator("auth_public_url")
    @classmethod
    def public_origin_only(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        """Требует публичный origin сайта для сборки ссылок независимо от HTTP-запроса."""
        if value is not None and (
            value.path not in ("", "/")
            or value.query is not None
            or value.fragment is not None
            or value.username is not None
            or value.password is not None
        ):
            raise ValueError("AUTH_PUBLIC_URL должен содержать только схему, домен и порт")
        return value


class RuntimeSettings(BaseSettings):
    """Параметры подключения из окружения процесса."""

    quote_database_url: SecretStr = SecretStr("")
    quote_postgres_password: SecretStr = SecretStr("")
    quote_postgres_user: str = "ast"
    quote_postgres_db: str = "ast"
    quote_postgres_host: str = "postgres"
    quote_postgres_port: int = Field(default=5432, gt=0, le=65535)
    quote_queue_redis_url: SecretStr = SecretStr("redis://redis:6379/0")
    quote_queue_stream: str = "ast:queue:quotes"
    quote_queue_retention_days: int = Field(default=0, ge=0)

    @property
    def database_url(self) -> str:
        """Возвращает DSN из окружения или собирает его из параметров PostgreSQL.

        Явный ``QUOTE_DATABASE_URL`` имеет приоритет. Без него требуется пароль,
        а компоненты адреса кодируются для использования в URL.
        """
        url = self.quote_database_url.get_secret_value()
        if url:
            return url
        password = self.quote_postgres_password.get_secret_value()
        if not password:
            raise RuntimeError("Укажите QUOTE_DATABASE_URL или QUOTE_POSTGRES_PASSWORD")
        user = quote(self.quote_postgres_user, safe="")
        database = quote(self.quote_postgres_db, safe="")
        host = self.quote_postgres_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        encoded_password = quote(password, safe="")
        return (
            f"postgresql://{user}:{encoded_password}@{host}:{self.quote_postgres_port}/{database}"
        )

    @property
    def queue_url(self) -> str:
        """Возвращает URL Redis для очереди заявок."""
        return self.quote_queue_redis_url.get_secret_value()

    @property
    def queue_stream(self) -> str:
        """Возвращает имя потока заявок Redis."""
        return self.quote_queue_stream


@lru_cache
def get_settings() -> Settings:
    """Возвращает настройки приложения с приоритетом окружения над файлом .env."""
    return Settings()
