"""Границы сценариев: хранилище само гарантирует транзакционную публикацию."""

from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts
from app.quotes.models import PreparedQuote, Quote, QuoteBranding, QuoteStage, VehicleInfo


class ReportStage(Protocol):
    """Передаёт этап и доступные к этому моменту сведения о заявке."""

    async def __call__(
        self,
        stage: QuoteStage,
        vehicle: VehicleInfo | None = None,
        photo_seconds: int | None = None,
    ) -> None:
        """Сохраняет прогресс активной попытки.

        :param stage: Этап обработки заявки.
        :param vehicle: Обозначение автомобиля.
        :param photo_seconds: Длительность подготовки снимков в секундах.
        """
        ...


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
        """Создаёт заявку и запись outbox в одной транзакции.

        :param url: Адрес ресурса.
        :param platform: Площадка объявления.
        :param manual_price_rub: Цена менеджера в рублях или None для расчёта.
        :param equipment: Опции оснащения автомобиля.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :returns: Заявка на подготовку КП.
        """
        ...

    async def get(self, quote_id: UUID) -> Quote | None:
        """Возвращает заявку по идентификатору или None.

        :param quote_id: Идентификатор заявки на КП.
        :returns: Заявка на КП, если есть, иначе None.
        """
        ...

    async def retry(self, quote_id: UUID) -> Quote | None:
        """Возвращает упавшую заявку в очередь с новой попыткой.

        :param quote_id: Идентификатор заявки на КП.
        :returns: Заявка на КП, если есть, иначе None.
        """
        ...

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        """Начинает обработку совпадающей попытки и сообщает её исходное состояние.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :returns: Заявка на КП, если есть, иначе None.
        """
        ...

    async def set_stage(
        self,
        quote_id: UUID,
        attempt: int,
        stage: QuoteStage,
        vehicle: VehicleInfo | None = None,
        photo_seconds: int | None = None,
    ) -> None:
        """Сохраняет этап текущей попытки, не меняя чужие попытки.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param stage: Этап обработки заявки.
        :param vehicle: Обозначение автомобиля.
        :param photo_seconds: Длительность подготовки снимков в секундах.
        """
        ...

    async def complete(
        self,
        quote_id: UUID,
        attempt: int,
        key: str,
        vehicle: VehicleInfo | None = None,
    ) -> None:
        """Фиксирует готовый результат и сведения об автомобиле.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param key: Ключ записи.
        :param vehicle: Обозначение автомобиля.
        """
        ...

    async def fail(
        self,
        quote_id: UUID,
        attempt: int,
        message: str,
        retry: bool,
    ) -> None:
        """Завершает попытку ошибкой и при повторе ставит новое задание.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param message: Сообщение для обработки.
        :param retry: Разрешён ли повтор.
        """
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
        """Возвращает содержимое КП и данные автомобиля для заявки.

        :param url: Адрес ресурса.
        :param platform: Площадка объявления.
        :param manual_price_rub: Цена менеджера в рублях или None для расчёта.
        :param equipment: Опции оснащения автомобиля.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :param contacts: Контакты менеджера или None без персональных данных.
        :param report_stage: Сохранение текущего этапа обработки.
        :returns: Подготовленные данные и документ КП.
        """
        ...


class Files(Protocol):
    """Хранит и читает готовые PDF по ключу."""

    async def save(
        self,
        quote_id: UUID,
        attempt: int,
        content: bytes,
    ) -> str:
        """Атомарно сохраняет PDF попытки и возвращает ключ.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param content: Содержимое документа.
        :returns: Ключ сохранённого файла.
        """
        ...

    async def replace_equipment(
        self,
        key: str,
        equipment: list[str],
        version: str,
    ) -> tuple[list[str], str]:
        """Атомарно заменяет оснащение при совпадении версии PDF.

        :param key: Ключ записи.
        :param equipment: Опции оснащения автомобиля.
        :param version: Версия данных для проверки актуальности.
        :returns: Опции оснащения и версия для контроля изменений.
        """
        ...

    async def equipment_count(self, key: str) -> int:
        """Возвращает число напечатанных опций текущей версии PDF.

        :param key: Ключ записи.
        :returns: Число опций оснащения.
        """
        ...

    async def read(self, key: str) -> bytes:
        """Читает PDF по проверенному ключу.

        :param key: Ключ записи.
        :returns: Содержимое сохранённого файла.
        """
        ...


class Cache(Protocol):
    """Необязательный кеш с устойчивостью к недоступности Redis."""

    async def get(self, key: str) -> bytes | None:
        """Читает значение и возвращает None при сбое Redis.

        :param key: Ключ записи.
        :returns: Содержимое файла, если есть, иначе None.
        """
        ...

    async def set(
        self,
        key: str,
        value: bytes,
        ttl: int,
    ) -> None:
        """Сохраняет значение с TTL, игнорируя сбой Redis.

        :param key: Ключ записи.
        :param value: Исходное значение для проверки.
        :param ttl: Срок хранения в секундах.
        """
        ...
