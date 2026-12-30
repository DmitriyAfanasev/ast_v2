from decimal import Decimal

from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing
from app.offers.models import OfferCandidate

FIXED_MARKUP = Markup(Decimal(200_000), Decimal(0))
NO_MARKUP = Markup(Decimal(0), Decimal(0))


def candidate(
    number: int,
    price: int,
    score: int,
    vat: VatStatus,
) -> OfferCandidate:
    """Создаёт кандидата с заданной ценой, оценкой и статусом НДС."""
    listing = CarListing(
        source="test",
        external_id=str(number),
        brand="Audi",
        model="A8",
        price=price,
        currency="RUB",
        country="RU",
    )
    return OfferCandidate(listing, vat, Decimal(score))
