"""Типизированные параметры приложения и инфраструктуры."""

from datetime import date, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import AliasChoices, AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.calls import WorkHours
from app.domain.followups import FollowupMode, FollowupPolicy
from app.domain.markup import Markup


class OfferPricing(BaseSettings):
    """Читает параметры автоматического расчёта КП для почты и заявок по ссылке.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar offer_vat_rate: Ставка НДС в долях единицы.
    :ivar offer_markup_min_rub: Минимальная наценка в рублях.
    :ivar offer_markup_rate: Ставка наценки в долях единицы.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    offer_vat_rate: Decimal = Field(
        default=Decimal("0.22"),
        ge=0,
        allow_inf_nan=False,
        validation_alias=AliasChoices("offer_vat_rate", "leasing_vat_rate"),
    )
    offer_markup_min_rub: Decimal = Field(
        default=Markup.minimum,
        ge=0,
        allow_inf_nan=False,
        validation_alias=AliasChoices("offer_markup_min_rub", "leasing_markup_min_rub"),
    )
    offer_markup_rate: Decimal = Field(
        default=Markup.rate,
        ge=0,
        allow_inf_nan=False,
        validation_alias=AliasChoices("offer_markup_rate", "leasing_markup_rate"),
    )

    @property
    def markup(self) -> Markup:
        """Возвращает правило наценки для всех этапов одного расчёта.

        :returns: Правила расчёта наценки.
        """
        return Markup(self.offer_markup_min_rub, self.offer_markup_rate)


class Settings(BaseSettings):
    """Настройки поиска, обработки почты и подготовки предложений.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar enabled_providers: Включённые источники объявлений.
    :ivar avtonika_api_url: Адрес API Автоники.
    :ivar avtonika_device_id: Идентификатор устройства Автоники.
    :ivar browser_headless: Запускать ли браузер без окна.
    :ivar browser_disk_cache_mib: Размер дискового кэша браузера в МиБ.
    :ivar browser_session_max_pages: Предел числа страниц за сессию.
    :ivar browser_executable_path: Путь к исполняемому файлу браузера.
    :ivar browser_error_screenshot_dir: Каталог снимков экрана при ошибках.
    :ivar marketplace_interval_seconds: Интервал между обращениями к площадке в секундах.
    :ivar marketplace_spacing_db: База для координации обращений к площадкам.
    :ivar marketplace_transport: Способ доступа к площадкам.
    :ivar auto_ru_transport: Способ доступа к Авто.ру.
    :ivar auto_ru_proxy_server: Адрес прокси Авто.ру.
    :ivar auto_ru_proxy_username: Логин прокси Авто.ру.
    :ivar auto_ru_proxy_password: Пароль прокси Авто.ру.
    :ivar auto_ru_browser_profile_path: Путь к профилю браузера Авто.ру.
    :ivar avito_proxy_server: Адрес прокси Авито.
    :ivar avito_proxy_username: Логин прокси Авито.
    :ivar avito_proxy_password: Пароль прокси Авито.
    :ivar avito_browser_profile_path: Путь к профилю браузера Авито.
    :ivar avito_wayland: Использовать ли Wayland для Авито.
    :ivar avito_check_attempts: Число попыток проверки Авито.
    :ivar avito_session_idle_seconds: Допустимый простой сессии Авито в секундах.
    :ivar storage_path: Каталог хранения документов.
    :ivar codex_executable: Путь к исполняемому файлу Codex.
    :ivar codex_text_model: Модель для работы с текстом.
    :ivar codex_text_reasoning_effort: Глубина рассуждений при обработке текста.
    :ivar codex_photo_model: Модель для обработки снимков.
    :ivar codex_photo_reasoning_effort: Глубина рассуждений при обработке снимков.
    :ivar offer_search_timeout_seconds: Лимит поиска в секундах.
    :ivar offer_photo_mode: Режим обработки фотографий КП.
    :ivar offer_gallery_timeout_seconds: Лимит работы с галереей в секундах.
    :ivar offer_retouch_timeout_seconds: Лимит ретуши в секундах.
    :ivar codex_timeout_seconds: Тайм-аут Codex в секундах.
    :ivar codex_photo_timeout_seconds: Тайм-аут обработки снимков Codex в секундах.
    :ivar reference_search_engine: Поисковик для справочных запросов.
    :ivar mail_address: Адрес рабочего ящика.
    :ivar mail_app_password: Пароль приложения для почты.
    :ivar mail_imap_host: Сервер чтения почты.
    :ivar mail_imap_port: Порт IMAP.
    :ivar mail_smtp_host: Сервер отправки почты.
    :ivar mail_smtp_port: Порт SMTP.
    :ivar mail_sent_folder: Папка отправленных сообщений.
    :ivar mail_followups_mode: Режим повторных обращений.
    :ivar mail_followups_from: Начальная дата сопровождения заявок.
    :ivar mail_followups_control_recipient: Контрольный адрес повторных писем.
    :ivar mail_poll_interval_seconds: Интервал проверки почты в секундах.
    :ivar mail_processing_concurrency: Число одновременно обрабатываемых писем.
    :ivar mail_work_start: Начало рабочего дня.
    :ivar mail_work_end: Конец рабочего дня.
    :ivar mail_work_timezone: Часовой пояс почтового расписания.
    :ivar mail_days_off: Дополнительные выходные.
    :ivar mail_working_days: Дополнительные рабочие дни.
    :ivar telegram_bot_token: Токен бота Telegram.
    :ivar telegram_manual_search_chat_id: Чат ручного подбора.
    :ivar telegram_reports_chat_id: Чат отчётов.
    :ivar telegram_call_reminders_enabled: Отправлять ли напоминания о звонках.
    :ivar telegram_report_time: Время ежедневного отчёта.
    :ivar telegram_report_timezone: Часовой пояс отчётов.
    :ivar auth_public_url: Публичный адрес для ссылок авторизации.
    :ivar auth_verification_daily_limit: Суточный лимит подтверждений.
    """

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
    offer_search_timeout_seconds: int = Field(
        default=1800,
        gt=0,
        validation_alias=AliasChoices(
            "offer_search_timeout_seconds", "leasing_search_timeout_seconds"
        ),
    )
    offer_photo_mode: Literal["codex", "hybrid"] = Field(
        default="codex",
        validation_alias=AliasChoices("offer_photo_mode", "leasing_photo_mode"),
    )
    offer_gallery_timeout_seconds: int = Field(
        default=120,
        gt=0,
        validation_alias=AliasChoices(
            "offer_gallery_timeout_seconds", "leasing_gallery_timeout_seconds"
        ),
    )
    offer_retouch_timeout_seconds: int = Field(
        default=600,
        gt=0,
        validation_alias=AliasChoices(
            "offer_retouch_timeout_seconds", "leasing_retouch_timeout_seconds"
        ),
    )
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
    channel_telegram_name: str = Field(default="", pattern=r"^[a-zA-Z0-9_]*$")
    channel_max_name: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]*$")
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
        """Без даты запуска клиентские напоминания отключены.

        :returns: Условия сопровождения заявок.
        """
        return FollowupPolicy(
            mailbox=self.mail_address.strip().casefold(),
            mode=self.mail_followups_mode,
            since=self.mail_followups_from,
            control=self.mail_followups_control_recipient.strip().casefold(),
        )

    @field_validator("mail_followups_from", mode="before")
    @classmethod
    def empty_followups_date(cls, value: str | date | None) -> str | date | None:
        """Считает пустую переменную окружения выключателем.

        :param value: Исходное значение для проверки.
        :returns: Дата начала или None для пустой настройки.
        """
        return None if value == "" else value

    @property
    def work_hours(self) -> WorkHours:
        """Строит рабочий календарь для сроков звонков по КП.

        :returns: Рабочее расписание с исключениями.
        """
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
        """Принимает местное время без смещения, зона задаётся отдельно.

        :param value: Исходное значение для проверки.
        :returns: Локальное время отчёта.
        :raises ValueError: Укажите местное время отчёта без часового пояса.
        """
        if value.tzinfo is not None:
            raise ValueError("Укажите местное время отчёта без часового пояса")
        return value

    @field_validator("auth_public_url", mode="before")
    @classmethod
    def empty_public_url(cls, value: str | AnyHttpUrl | None) -> str | AnyHttpUrl | None:
        """Пустой адрес отключает отправку писем регистрации и восстановления.

        :param value: Исходное значение для проверки.
        :returns: Адрес сайта или None для пустой настройки.
        """
        return None if value == "" else value

    @field_validator("auth_public_url")
    @classmethod
    def public_origin_only(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        """Требует публичный origin сайта для сборки ссылок независимо от HTTP-запроса.

        :param value: Исходное значение для проверки.
        :returns: Публичный адрес сайта или None без настройки.
        :raises ValueError: Адрес содержит недопустимые части помимо источника сайта.
        """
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
    """Параметры подключения из окружения процесса.

    :ivar quote_database_url: Строка подключения к базе КП.
    :ivar quote_postgres_password: Пароль PostgreSQL.
    :ivar quote_postgres_user: Пользователь PostgreSQL.
    :ivar quote_postgres_db: Имя базы PostgreSQL.
    :ivar quote_postgres_host: Адрес сервера PostgreSQL.
    :ivar quote_postgres_port: Порт PostgreSQL.
    :ivar quote_queue_redis_url: Адрес Redis для очереди КП.
    :ivar quote_queue_stream: Имя потока заданий.
    :ivar quote_queue_retention_days: Срок хранения заданий в днях.
    """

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

        :returns: Строка подключения к базе.
        :raises RuntimeError: Укажите QUOTE_DATABASE_URL или QUOTE_POSTGRES_PASSWORD.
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
        """Возвращает URL Redis для очереди заявок.

        :returns: Адрес Redis очереди.
        """
        return self.quote_queue_redis_url.get_secret_value()

    @property
    def queue_stream(self) -> str:
        """Возвращает имя потока заявок Redis.

        :returns: Имя потока Redis.
        """
        return self.quote_queue_stream


@lru_cache
def get_settings() -> Settings:
    """Возвращает настройки приложения с приоритетом окружения над файлом .env.

    :returns: Настройки приложения.
    """
    return Settings()
