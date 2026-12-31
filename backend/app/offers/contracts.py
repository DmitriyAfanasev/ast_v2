"""Данные подготовки коммерческого предложения."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto

from app.domain.markup import Markup
from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_exclusions import SellerRules
from app.domain.seller_type import SellerType
from app.offers.cards.collection import CardCollection
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.location import ReadAvitoListing
from app.offers.models import OfferCandidate
from app.offers.modification_review import ModificationReview
from app.offers.progress import OfferStage
from app.offers.search.contracts import OfferPreparationError
from app.offers.selection.pricing import final_price


@dataclass(frozen=True)
class PreparedOffer:
    """Готовый документ с источником и данными об автомобиле и цене для отчёта.

    :ivar pdf: Содержимое PDF в байтах.
    :ivar listing_url: Ссылка на объявление.
    :ivar vehicle: Обозначение автомобиля.
    :ivar price_rub: Цена предложения в рублях.
    :ivar listing_price_rub: Цена объявления в рублях.
    :ivar listing_city: Город из объявления.
    :ivar seller_type: Категория продавца.
    :ivar calculation: Расчёт итоговой стоимости.
    """

    pdf: bytes
    listing_url: str | None
    vehicle: str | None = field(default=None, compare=False)
    price_rub: Decimal | None = field(default=None, compare=False)
    listing_price_rub: Decimal | None = field(default=None, compare=False)
    listing_city: str | None = field(default=None, compare=False)
    seller_type: SellerType | None = field(default=None, compare=False)
    calculation: OfferCalculation | None = field(default=None, compare=False)


class NoPreparedOffer(OfferPreparationError):
    """Обозначает завершённую проверку без карточки, пригодной для КП."""


class CandidatePhotoRejection(Enum):
    """Различает отсутствие обложки и неподтверждённое пожелание по цвету.

    :cvar PDF: Документ предложения.
    :cvar COVER: Обложка предложения.
    :cvar COLOR: Цвет автомобиля.
    """

    PDF = auto()
    COVER = auto()
    COLOR = auto()


type ReportStage = Callable[[OfferStage], Awaitable[None]]


@dataclass(frozen=True)
class OfferRequest:
    """Общие условия расчёта и результаты источников в пределах одной заявки.

    :ivar vat: Ставка НДС в долях единицы.
    :ivar markup: Правило расчёта наценки.
    :ivar report_stage: Сохранение текущего этапа обработки.
    :ivar diagnostics: Накопленные результаты и причины отсева.
    :ivar excluded_sellers: Правила исключения продавцов.
    :ivar modifications: Варианты модификаций.
    :ivar cards: Карточки результатов поиска.
    :ivar read_avito: Загрузка оригинальной карточки Авито.
    :ivar best_price: Лучшая найденная цена.
    """

    vat: Decimal
    markup: Markup
    report_stage: ReportStage
    diagnostics: OfferDiagnostics
    excluded_sellers: SellerRules
    modifications: ModificationReview
    cards: CardCollection
    read_avito: ReadAvitoListing | None = None
    best_price: Decimal | None = None

    def price(self, candidate: OfferCandidate) -> Decimal:
        """Рассчитывает цену для сравнения с бюджетом и печати.

        :param candidate: Кандидат для подготовки КП.
        :returns: Цена предложения.
        """
        return final_price(candidate, self.vat, self.markup)
