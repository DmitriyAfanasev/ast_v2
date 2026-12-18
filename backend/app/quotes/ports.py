"""Границы сценариев: хранилище само гарантирует транзакционную публикацию."""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts
from app.quotes.models import PreparedQuote, Quote, QuoteBranding, QuoteStage, VehicleInfo

ReportStage = Callable[[QuoteStage], Awaitable[None]]


class Quotes(Protocol):
    """Описывает транзакционные операции хранилища заявок."""

    async def create(
        self,
        url: str,
        platform: str,
        *,
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
    ) -> Quote:
        """Создаёт заявку и запись outbox в одной транзакции."""
        ...

    async def get(self, quote_id: UUID) -> Quote | None:
        """Возвращает заявку по идентификатору или None."""
        ...

    async def retry(self, quote_id: UUID) -> Quote | None:
        """Возвращает упавшую заявку в очередь с новой попыткой."""
        ...

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        """Начинает обработку совпадающей попытки и сообщает её исходное состояние."""
        ...

    async def set_stage(
        self,
        quote_id: UUID,
        attempt: int,
        stage: QuoteStage,
    ) -> None:
        """Сохраняет этап текущей попытки, не меняя чужие попытки."""
        ...

    async def complete(
        self,
        quote_id: UUID,
        attempt: int,
        key: str,
        vehicle: VehicleInfo | None = None,
    ) -> None:
        """Фиксирует готовый результат и сведения об автомобиле."""
        ...

    async def fail(
        self,
        quote_id: UUID,
        attempt: int,
        message: str,
        retry: bool,
    ) -> None:
        """Завершает попытку ошибкой и при повторе ставит новое задание."""
        ...


class ListingProcessor(Protocol):
    """Получает объявление, проверяет его и готовит PDF."""

    async def prepare(
        self,
        url: str,
        platform: str,
        *,
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
        contacts: QuoteContacts | None = None,
        report_stage: ReportStage | None = None,
    ) -> PreparedQuote:
        """Возвращает содержимое КП и данные автомобиля для заявки."""
        ...


class Files(Protocol):
    """Хранит и читает готовые PDF по ключу."""

    async def save(
        self,
        quote_id: UUID,
        attempt: int,
        content: bytes,
    ) -> str:
        """Атомарно сохраняет PDF попытки и возвращает ключ."""
        ...

    async def replace_equipment(
        self,
        key: str,
        equipment: list[str],
        version: str,
    ) -> tuple[list[str], str]:
        """Атомарно заменяет оснащение при совпадении версии PDF."""
        ...

    async def equipment_count(self, key: str) -> int:
        """Возвращает число напечатанных опций текущей версии PDF."""
        ...

    async def read(self, key: str) -> bytes:
        """Читает PDF по проверенному ключу."""
        ...


class Queue(Protocol):
    """Публикует задания обработки заявок."""

    async def publish(self, quote_id: UUID, attempt: int) -> None:
        """Отправляет идентификатор заявки и номер попытки."""
        ...


class Cache(Protocol):
    """Необязательный кеш с устойчивостью к недоступности Redis."""

    async def get(self, key: str) -> bytes | None:
        """Читает значение и возвращает None при сбое Redis."""
        ...

    async def set(
        self,
        key: str,
        value: bytes,
        ttl: int,
    ) -> None:
        """Сохраняет значение с TTL, игнорируя сбой Redis."""
        ...
