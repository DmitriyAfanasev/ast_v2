"""Операции с коммерческими предложениями для личного кабинета."""

from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts
from app.quotes.models import Quote, QuoteBranding, RequestSource


class UserQuotes(Protocol):
    """Хранит заявки пользователей и их принадлежность аккаунтам."""

    async def get_daily_usage(self, user_id: UUID) -> int:
        """Возвращает число списанных запросов за текущий день по самарскому времени.

        :param user_id: Идентификатор пользователя.
        :returns: Число заявок за сутки.
        """
        ...

    async def create(
        self,
        url: str,
        platform: str,
        user_id: UUID,
        *,
        request_source: RequestSource = "browser",
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
        enforce_daily_limit: bool = False,
        contacts: QuoteContacts | None = None,
    ) -> Quote:
        """Создаёт заявку и outbox, списывая квоту при включённом лимите.

        :param url: Адрес ресурса.
        :param platform: Площадка объявления.
        :param user_id: Идентификатор пользователя.
        :param request_source: Канал создания заявки пользователя.
        :param manual_price_rub: Цена менеджера в рублях или None для расчёта.
        :param equipment: Опции оснащения автомобиля.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :param enforce_daily_limit: Применять ли суточное ограничение.
        :param contacts: Контакты менеджера или None без персональных данных.
        :returns: Заявка на подготовку КП.
        """
        ...

    async def owned_by(self, quote_id: UUID, user_id: UUID) -> bool:
        """Проверяет, принадлежит ли заявка указанному аккаунту.

        :param quote_id: Идентификатор заявки на КП.
        :param user_id: Идентификатор пользователя.
        :returns: True, если владелец совпадает.
        """
        ...

    async def list_for_user(
        self,
        user_id: UUID,
        limit: int,
        before: UUID | None = None,
    ) -> list[Quote]:
        """Возвращает заявки пользователя после курсора в порядке истории.

        :param user_id: Идентификатор пользователя.
        :param limit: Максимальное число элементов.
        :param before: Курсор предыдущей страницы или None для первой.
        :returns: Заявки пользователя.
        """
        ...

    async def get_many_for_user(self, user_id: UUID, quote_ids: list[UUID]) -> list[Quote]:
        """Возвращает только запрошенные заявки указанного пользователя.

        :param user_id: Идентификатор пользователя.
        :param quote_ids: Идентификаторы заявок на КП.
        :returns: Заявки пользователя.
        """
        ...

    async def get(self, quote_id: UUID) -> Quote | None:
        """Читает заявку по идентификатору после проверки её владельца.

        :param quote_id: Идентификатор заявки на КП.
        :returns: Заявка на КП, если есть, иначе None.
        """
        ...

    async def retry(self, quote_id: UUID, *, quota_user_id: UUID | None = None) -> Quote | None:
        """Повторно ставит неуспешную заявку в очередь и при необходимости списывает квоту.

        :param quote_id: Идентификатор заявки на КП.
        :param quota_user_id: Пользователь, для которого учитывается квота.
        :returns: Заявка на КП, если есть, иначе None.
        """
        ...
