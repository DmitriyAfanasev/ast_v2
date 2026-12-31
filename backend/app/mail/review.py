"""Позиции почтового подбора и подтверждение готовых предложений оператором."""

import re
from decimal import Decimal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from app.domain.errors import InvalidListing, StateConflict
from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.offers.diagnostics.report import legacy_review_urls
from app.quotes.links import resolve_link


class ReviewGroup(BaseModel):
    """Объявления и бюджет в рублях для одной позиции исходного письма.

    :ivar name: Название автомобиля из заявки.
    :ivar urls: Объявления, доступные оператору для выбора.
    :ivar budget_rub: Бюджет клиента в рублях.
    """

    name: str
    urls: list[str]
    budget_rub: Decimal | None = None


class ListingPick(BaseModel):
    """Одна ссылка из позиции с нумерацией от нуля.

    :ivar position: Индекс позиции заявки с нуля.
    :ivar url: Выбранная ссылка на объявление.
    """

    position: int = Field(ge=0)
    url: str = Field(min_length=1, max_length=4096)


class DraftPrice(BaseModel):
    """Фиксирует расчёт и реквизиты именно того PDF, который подготовил воркер.

    :ivar vehicle: Обозначение автомобиля.
    :ivar calculation: Расчёт итоговой стоимости.
    :ivar listing_city: Город из объявления.
    :ivar seller_type: Категория продавца.
    """

    vehicle: str
    calculation: OfferCalculation
    listing_city: str | None
    seller_type: SellerType | None


class OfferBatch(BaseModel):
    """Сохраняет выбор в порядке письма и уникальный идентификатор версии расчёта.

    :ivar id: Уникальный идентификатор записи.
    :ivar picks: Выбранные оператором объявления.
    :ivar prices: Цены предложений.
    """

    id: UUID = Field(default_factory=uuid4)
    picks: list[ListingPick]
    prices: list[DraftPrice] = Field(default_factory=list)


class ReviewGroups(BaseModel):
    """Проверяет принадлежность ссылок позициям и запрещает повторный выбор.

    :ivar groups: Группы результатов.
    """

    groups: list[ReviewGroup]

    def select(self, picks: list[ListingPick]) -> OfferBatch:
        """Принимает по одной проверенной карточке для каждой выбранной позиции.

        :param picks: Выбранные оператором объявления.
        :returns: Набор выбранных предложений.
        :raises StateConflict: Выбор пуст, ссылки повторяются или не относятся к указанным позициям.
        """
        selected: dict[int, str] = {}
        for pick in picks:
            if pick.position in selected or pick.position >= len(self.groups):
                raise StateConflict("Выберите по одному объявлению для каждой нужной машины.")
            if pick.url not in self.groups[pick.position].urls:
                raise StateConflict("Объявление отсутствует в подборе этой машины.")
            try:
                _, canonical = resolve_link(pick.url)
            except InvalidListing as exc:
                raise StateConflict("Ссылка не ведёт на поддерживаемую карточку.") from exc
            if canonical in selected.values():
                raise StateConflict("Одна карточка не может быть выбрана для двух машин.")
            selected[pick.position] = canonical
        if not selected:
            raise StateConflict("Выберите хотя бы одно объявление.")
        return OfferBatch(picks=sorted(picks, key=lambda pick: pick.position))


def _legacy_budget(text: str, count: int) -> Decimal | None:
    """Восстанавливает общий лимит, если во всех позициях старая заявка указывает одну сумму.

    :param text: Обрабатываемый текст.
    :param count: Число элементов.
    :returns: Бюджет из прежнего формата заявки, если есть, иначе None.
    """
    amounts = re.findall(
        r"\bбюджет\w*\s*[:—-]?\s*(?:до\s*)?(\d+(?:[.,]\d+)?)\s*млн\b",
        text,
        re.I,
    )
    if len(amounts) == count and len(set(amounts)) == 1:
        return Decimal(amounts[0].replace(",", ".")) * 1_000_000
    return None


def review_groups(
    saved: str | None,
    summary: str,
    urls: list[str] | None,
    text: str,
) -> ReviewGroups:
    """Читает позиции нового поиска либо отделяет блоки карточек старой сводки.

    :param saved: Сохранённый результат.
    :param summary: Краткое описание результата.
    :param urls: Объявления, доступные оператору для выбора.
    :param text: Обрабатываемый текст.
    :returns: Группы предложений для проверки.
    """
    if saved:
        return ReviewGroups.model_validate_json(saved)
    allowed = set(urls) if urls is not None else None
    blocks = list(re.finditer(r"(?m)^Найдено карточек: \d{1,9}\.$", summary))
    budget = _legacy_budget(text, len(blocks))
    groups = []
    start = 0
    for index, block in enumerate(blocks):
        names = re.findall(r"Поиск по запросу «([^»\n]+)»", summary[start:block.start()])
        section = summary[block.start():].split("\n\n", 1)[0]
        links = legacy_review_urls(section)
        groups.append(ReviewGroup(
            name=names[-1] if names else f"Автомобиль №{index + 1}",
            urls=[url for url in links if allowed is None or url in allowed],
            budget_rub=budget,
        ))
        start = block.end()
    return ReviewGroups(groups=groups)
