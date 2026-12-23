"""Сравнение итогового КП с ценами других проверенных автомобилей того же выпуска."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from app.ready.models import Card, Strict
from app.services.leasing_selection import VatStatus

MIN_PEERS = 3


@dataclass(frozen=True)
class CheckedPrice:
    """Связывает проверенную карточку и цену продавца с НДС без нашей наценки."""

    vehicle: str
    card: Card
    gross: Decimal


class MarketEstimate(Strict):
    """Передаёт только агрегаты цен в рублях без идентификаторов чужих объявлений."""

    run: int
    position: int
    sample: int
    assumed_vat: int
    median_rub: Decimal | None = None
    difference_pct: Decimal | None = None


def comparable(target: Card, peer: Card) -> bool:
    """Сравнивает версии в одном профиле, допуская разницу пробега до 1000 км."""
    if target.family != peer.family or not target.year or target.year != peer.year:
        return False
    if target.mileage is None or peer.mileage is None or abs(target.mileage - peer.mileage) > 1000:
        return False
    if not target.power_hp or target.power_hp != peer.power_hp:
        return False
    return all(
        getattr(target, key) == getattr(peer, key)
        for key in (
            "generation",
            "generation_number",
            "restyling",
            "modification",
            "engine_volume_cm3",
            "fuel_type",
            "drive",
            "transmission",
        )
    )


def estimate(
    run: int,
    position: int,
    total: Decimal,
    target: CheckedPrice,
    checked: list[CheckedPrice],
) -> MarketEstimate:
    """Исключает саму машину и берёт одну минимальную цену на каждую из остальных."""
    peers: dict[str, CheckedPrice] = {}
    for candidate in checked:
        if candidate.vehicle == target.vehicle or not comparable(target.card, candidate.card):
            continue
        previous = peers.get(candidate.vehicle)
        if previous is None or candidate.gross < previous.gross:
            peers[candidate.vehicle] = candidate
    center = difference = None
    if len(peers) >= MIN_PEERS:
        center = median(p.gross for p in peers.values()).quantize(Decimal("0.01"), ROUND_HALF_UP)
        difference = ((total - center) * 100 / center).quantize(Decimal("0.1"), ROUND_HALF_UP)
    return MarketEstimate(
        run=run,
        position=position,
        sample=len(peers),
        assumed_vat=sum(p.card.vat == VatStatus.UNKNOWN for p in peers.values()),
        median_rub=center,
        difference_pct=difference,
    )
