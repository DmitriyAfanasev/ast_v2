"""Данные подготовки коммерческого предложения."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto

from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_exclusions import SellerRules
from app.domain.seller_type import SellerType
from app.offers.cards.collection import CardCollection
from app.offers.models import OfferCandidate
from app.offers.ports import OfferAdapters
from app.offers.search.contracts import OfferPreparationError
from app.offers.selection.pricing import final_price
from app.quotes.ports import Cache
from app.services.modification_review import ModificationReview
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_location import ReadAvitoListing
from app.services.offer_progress import OfferStage


@dataclass(frozen=True)
class PreparedOffer:
    """Готовый документ с источником и данными об автомобиле и цене для отчёта."""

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
    """Различает отсутствие обложки и неподтверждённое пожелание по цвету."""

    PDF = auto()
    COVER = auto()
    COLOR = auto()


type ReportStage = Callable[[OfferStage], Awaitable[None]]


@dataclass(frozen=True)
class OfferRequest:
    """Общие условия расчёта и результаты источников в пределах одной заявки."""

    settings: Settings
    vat: Decimal
    markup: Markup
    report_stage: ReportStage
    diagnostics: OfferDiagnostics
    excluded_sellers: SellerRules
    result_cache: Cache | None
    modifications: ModificationReview
    adapters: OfferAdapters
    read_avito: ReadAvitoListing | None = None
    cards: CardCollection = field(default_factory=CardCollection)
    best_price: Decimal | None = None

    def price(self, candidate: OfferCandidate) -> Decimal:
        """Рассчитывает цену для сравнения с бюджетом и печати."""
        return final_price(candidate, self.vat, self.markup)
