"""Чтение разрешённых файлов и согласованных HTTP-выгрузок без браузера."""

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Annotated, Protocol

import httpx
from pydantic import AwareDatetime, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.domain.location import normalize_city
from app.domain.urls import validate_public_url
from app.ready.demand import Override
from app.ready.models import AVTONIKA_DOMAINS, Profile, Snapshot, Source, Strict, Terms
from app.ready.selection import Page


class Grant(Strict):
    """Фиксирует срок, ответственного и основание использования данных и фото."""

    owner: str = Field(min_length=1)
    approval: str = Field(min_length=1)
    until: AwareDatetime
    endpoint: str | None = None


class Policy(Strict):
    """Включает только явно разрешённые каналы."""

    sources: dict[Source, Grant] = Field(default_factory=dict)
    parsers: list[Source] = Field(default_factory=list)
    first_day: date | None = None
    schedule: bool = False
    overrides: list[Override] = Field(default_factory=list)


class Config(BaseSettings):
    """Задаёт независимые ограничения каталога. Любая сеть по умолчанию выключена."""

    model_config = SettingsConfigDict(env_prefix="READY_", env_file=".env", extra="ignore")
    avtonika_sources: Annotated[list[Source], NoDecode] = Field(default_factory=list)
    require_customs: bool = False
    schedule: bool | None = None
    start: time = time(9)
    weekly: time = time(8, 30)
    http: bool = False
    root: Path = Path("artifacts/ready-input")
    output: Path = Path("artifacts/ready-offers")
    limit: int = Field(default=20, ge=1, le=20)
    depth: int = Field(default=100, ge=1, le=100)
    checks: int = Field(default=30, ge=1, le=100)
    photo_limit: int = Field(default=5, ge=0, le=15)
    analysis_limit: int = Field(default=3, ge=0, le=10)
    search_seconds: int = Field(default=150, ge=30, le=600)
    detail_seconds: int = Field(default=60, ge=10, le=180)
    detail_budget: int = Field(default=240, ge=30, le=1200)
    timeout: int = Field(default=20, ge=1, le=120)
    interval: float = Field(default=2, ge=1)
    job_seconds: int = Field(default=2400, ge=30)
    tokens: dict[Source, SecretStr] = Field(default_factory=dict)
    markup: Decimal | None = Field(default=None, validation_alias="LEASING_MARKUP_RUB", ge=0)
    vat: Decimal = Field(default=Decimal("0.22"), validation_alias="LEASING_VAT_RATE", ge=0)

    @field_validator("avtonika_sources", mode="before")
    @classmethod
    def parse_sources(cls, value: object) -> object:
        """Разбирает список доменов каталога независимо от провайдеров почты."""
        if not isinstance(value, str):
            return value
        names = {domain: source for source, domain in AVTONIKA_DOMAINS.items()}
        domains = dict.fromkeys(part.strip().lower() for part in value.split(",") if part.strip())
        if domains.keys() - names.keys():
            raise ValueError("Допустимы только auto.ru, drom.ru и avito.ru")
        return [names[domain] for domain in domains]

    def policy(self) -> Policy:
        """Перечитывает разрешения перед запуском и каждой выдачей."""
        path = self.root / "policy.json"
        return Policy.model_validate_json(path.read_bytes()) if path.exists() else Policy()

    def scheduled(self) -> bool:
        """Разрешает локальное расписание, если окружение не переопределяет политику."""
        return self.schedule if self.schedule is not None else self.policy().schedule

    def enabled(self, now: datetime) -> list[Source]:
        """Перечисляет доступные каналы без передачи секретов на сайт."""
        policy = self.policy()
        return self.native(policy) + [
            k for k, v in policy.sources.items() if v.until > now and (not v.endpoint or self.http)
        ]

    def native(self, policy: Policy) -> list[Source]:
        """Приоритет у явного договора выгрузки, включая истёкший и отключённый."""
        parsers = self.avtonika_sources or policy.parsers
        return list(dict.fromkeys(name for name in parsers if name not in policy.sources))

    def terms(self, now: datetime) -> Terms:
        """Не позволяет запустить платный расчёт без явной наценки."""
        sources = self.enabled(now)
        if not sources or self.markup is None:
            raise ValueError("Нужны действующие разрешения источников и LEASING_MARKUP_RUB")
        parsers = self.native(self.policy())
        return Terms(
            sources=sources,
            parsers=parsers,
            avtonika=parsers if self.avtonika_sources else [],
            require_customs=self.require_customs,
            vat=self.vat,
            markup=self.markup,
            depth=self.depth,
            checks=self.checks,
        )


class Feed(Protocol):
    """Задаёт единый интерфейс независимого источника и подтверждённых снимков."""

    async def read(
        self,
        source: Source,
        profile: Profile,
        city: str,
    ) -> Page:
        """Запрашивает одну выдачу по профилю и городу."""
        ...

    def photo(self, digest: str) -> bytes:
        """Читает проверенную обложку по хешу содержимого."""
        ...


def retry_time(value: str, now: datetime) -> datetime:
    """Учитывает обе формы Retry-After с безопасным сроком по умолчанию."""
    try:
        until = (
            now + timedelta(seconds=int(value))
            if value.isdecimal()
            else parsedate_to_datetime(value)
        )
        return max(until, now + timedelta(minutes=1))
    except (ValueError, TypeError, OverflowError):
        return now + timedelta(hours=1)


class ApprovedFeed:
    """Ограничивает число обращений и останавливается на блокировке."""

    def __init__(
        self,
        config: Config,
        client: httpx.AsyncClient,
        clock: Callable[[], datetime],
    ) -> None:
        """Принимает транспорт без автоматического следования перенаправлениям."""
        self.config = config
        self.client = client
        self.clock = clock

    def photo(self, digest: str) -> bytes:
        """Берёт файлы только из закрытого входного каталога."""
        return (self.config.root / "photos" / digest).read_bytes()

    async def read(
        self,
        source: Source,
        profile: Profile,
        city: str,
    ) -> Page:
        """Читает отдельный срез или весь фид площадки, различая классы отказов."""
        grant = self.config.policy().sources.get(source)
        if not grant or grant.until <= self.clock():
            return Page(source, city, "disabled")
        status = None
        for attempt in (1, 2):
            try:
                if grant.endpoint:
                    if not self.config.http:
                        return Page(source, city, "disabled")
                    await asyncio.sleep(self.config.interval)
                    token = self.config.tokens.get(source)
                    headers = (
                        {"Authorization": "Bearer " + token.get_secret_value()} if token else {}
                    )
                    response = await self.client.post(
                        validate_public_url(grant.endpoint),
                        json={
                            "profile": profile.model_dump(mode="json"),
                            "city": city,
                            "order": "price_asc",
                            "limit": self.config.depth,
                        },
                        headers=headers,
                        timeout=self.config.timeout,
                        follow_redirects=False,
                    )
                    status = response.status_code
                    raw = response.content
                    if status in {401, 403, 429} or b"captcha" in raw[:4096].lower():
                        pause = (
                            retry_time(response.headers.get("Retry-After", ""), self.clock())
                            if status == 429
                            else datetime.max.replace(tzinfo=UTC)
                        )
                        return Page(source, city, "blocked", None, status, attempt, pause)
                    if status >= 500:
                        continue
                    if status != 200:
                        return Page(source, city, "rejected", None, status, attempt)
                else:
                    path = self.config.root / (source + ".json")
                    raw = await asyncio.to_thread(path.read_bytes)
                data = Snapshot.model_validate_json(raw)
                if not grant.endpoint:
                    data.results = [
                        c
                        for c in data.results
                        if c.family == profile.family
                        and (not city or normalize_city(c.city or "") == city)
                    ]
                    ids = {c.external_id for c in data.results}
                    data.checks = [c for c in data.checks if c.external_id in ids]
                return Page(source, city, "ok" if data.results else "empty", data, status, attempt)
            except ValueError:
                return Page(source, city, "parse_error", None, status, attempt)
            except (OSError, httpx.TransportError):
                continue
        return Page(source, city, "temporary", None, status, 2)
