"""Операции с коммерческими предложениями для личного кабинета."""

from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts
from app.quotes.models import Quote, QuoteBranding


class UserQuotes(Protocol):
    """Хранит заявки пользователей и их принадлежность аккаунтам."""

    async def get_daily_usage(
        self,
        user_id: UUID,
    ) -> int:
        """Возвращает число списанных запросов за текущий день по самарскому времени."""
        ...

    async def create(
        self,
        url: str,
        platform: str,
        user_id: UUID,
        *,
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        enforce_daily_limit: bool = False,
        contacts: QuoteContacts | None = None,
    ) -> Quote:
        """Создаёт заявку и outbox, списывая квоту при включённом лимите."""
        ...

    async def owned_by(
        self,
        quote_id: UUID,
        user_id: UUID,
    ) -> bool:
        """Проверяет, принадлежит ли заявка указанному аккаунту."""
        ...

    async def list_for_user(
        self,
        user_id: UUID,
        limit: int,
        before: UUID | None = None,
    ) -> list[Quote]:
        """Возвращает заявки пользователя после курсора в порядке истории."""
        ...

    async def get_many_for_user(
        self,
        user_id: UUID,
        quote_ids: list[UUID],
    ) -> list[Quote]:
        """Возвращает только запрошенные заявки указанного пользователя."""
        ...

    async def get(
        self,
        quote_id: UUID,
    ) -> Quote | None:
        """Читает заявку по идентификатору после проверки её владельца."""
        ...

    async def retry(
        self,
        quote_id: UUID,
        *,
        quota_user_id: UUID | None = None,
    ) -> Quote | None:
        """Повторно ставит неуспешную заявку в очередь и при необходимости списывает квоту."""
        ...
