"""Контракты поиска объявлений и отказа подготовки КП."""

from collections.abc import Callable
from enum import StrEnum
from typing import Protocol

from app.domain.schemas import CarListing, CarSearchFilters


class Provider(Protocol):
    """Описывает поиск и импорт объявлений площадки.

    :ivar name: Имя для поиска или отображения.
    """

    name: str

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Возвращает объявления по параметрам запроса.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        """
        ...

    async def get_listing(self, listing_id: str) -> CarListing:
        """Возвращает подробности объявления по идентификатору.

        :param listing_id: Идентификатор объявления на площадке.
        :returns: Карточка автомобиля с данными источника.
        """
        ...


class OfferPreparationError(RuntimeError):
    """Причина сбоя подготовки КП, пригодная для отображения в истории писем."""


type SearchResult = tuple[Provider, list[CarListing]]
type ProviderFactory = Callable[[str], Provider]


class ProviderFailure(StrEnum):
    """Категория отказа, безопасная для логов без содержимого ответа площадки.

    :cvar UNAVAILABLE: Ресурс недоступен.
    :cvar LOAD: Загрузка ресурса.
    :cvar BROWSER: Ошибка браузера.
    :cvar SIZE: Недопустимый размер.
    :cvar STATUS: Ошибка статуса ответа.
    :cvar HTTP: Ошибка HTTP.
    :cvar CHALLENGE: Проверка доступа площадкой.
    :cvar MISSING: Ресурс отсутствует.
    :cvar FORMAT: Неподдерживаемый формат.
    """

    UNAVAILABLE = "provider_unavailable"
    LOAD = "load_or_parse_failed"
    BROWSER = "browser_failed"
    SIZE = "html_too_large"
    STATUS = "http_status_unknown"
    HTTP = "http_unavailable"
    CHALLENGE = "access_challenge"
    MISSING = "listing_missing"
    FORMAT = "not_html"


class ProviderUnavailable(RuntimeError):
    """Сообщает о недоступности площадки, сохраняя категорию отдельно от текста.

    :ivar status_code: Код ответа HTTP.
    :ivar reason: Причина принятого решения.
    """

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        reason: ProviderFailure = ProviderFailure.UNAVAILABLE,
    ) -> None:
        """Сохраняет сообщение адаптера, код HTTP и категорию для диагностики.

        :param message: Сообщение для обработки.
        :param status_code: Код ответа HTTP.
        :param reason: Причина принятого решения.
        """
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


class ProviderRequestRejected(ProviderUnavailable):
    """Сообщает, что тот же запрос не сможет успешно повториться без изменений."""


class ProviderAccessRestricted(ProviderUnavailable):
    """Останавливает автоматические повторы до восстановления доступа."""
