"""Строгий отбор единой тройки и статистика наблюдаемой выборки."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median

from app.domain.location import normalize_city
from app.domain.publication import RECENT_DAYS
from app.domain.seller_exclusions import seller_key
from app.domain.taxonomy import normalize_taxonomy
from app.quotes.links import resolve_link
from app.ready.models import Card, Profile, Snapshot, Terms, Version, key
from app.services.leasing_selection import LeasingCandidate, VatStatus, final_price


@dataclass(frozen=True)
class Page:
    """Хранит исход отдельной выдачи и доступные проверки."""

    source: str
    city: str
    status: str
    data: Snapshot | None = None
    http: int | None = None
    attempts: int = 1
    pause: datetime | None = None


@dataclass(frozen=True)
class Pick:
    """Связывает проверку с ценой КП и идентичностью машины."""

    source: str
    card: Card
    candidate: LeasingCandidate
    total: Decimal
    gross: Decimal

    @property
    def listing(self) -> str:
        """Возвращает уникальный ключ объявления."""
        return self.source + ":" + self.card.external_id

    @property
    def vehicle(self) -> str:
        """Скрывает подтверждённый идентификатор машины."""
        return self.card.vehicle(self.source)

    @property
    def order(self) -> tuple[Decimal, Decimal, str]:
        """При равной цене учитывает только явные предпочтения и полноту."""
        return self.total, -self.candidate.score, self.listing


@dataclass
class Selection:
    """Сохраняет резерв, проверенные позиции и основания исключения."""

    available: list[Pick] = field(default_factory=list)
    reasons: Counter[str] = field(default_factory=Counter)
    observations: dict[tuple[str, str], Card] = field(default_factory=dict)
    prices: dict[str, Decimal] = field(default_factory=dict)
    coverage: dict[str, str] = field(default_factory=dict)
    reviews: int = 0
    analyses: int = 0

    def summary(self) -> dict[str, object]:
        """Возвращает статистику всех сопоставимых цен с НДС без наценки."""
        values = list(self.prices.values())
        return {
            "coverage": self.coverage,
            "reasons": dict(self.reasons),
            "sample": len(values),
            "minimum": str(min(values)) if values else None,
            "median": str(median(values)) if values else None,
            "observed": sum(s == "result" for _, s in self.observations),
            "checked": sum(s == "check" for _, s in self.observations),
            "photo_reviews": self.reviews,
            "listing_analyses": self.analyses,
            "ai_rub": None if self.reviews or self.analyses else 0,
        }


def mismatch(profile: Profile, card: Card) -> str | None:
    """Сверяет обязательные параметры модификации, города и даты выпуска."""
    if profile.family != card.family:
        return "model"
    for field_name in sorted(Version.model_fields.keys() - {"brand", "model"}):
        wanted = getattr(profile, field_name)
        actual = getattr(card, field_name)
        if wanted is not None and (
            actual is None
            or (key(wanted) != key(actual) if isinstance(wanted, str) else wanted != actual)
        ):
            return field_name
    if profile.nominal_engine_volume_cm3 is not None:
        delta = (card.engine_volume_cm3 or 0) - profile.nominal_engine_volume_cm3
        if not -50 <= delta <= 49:
            return "volume"
    if (
        not card.city
        or normalize_city(card.city) in profile.excluded_cities
        or (profile.cities and normalize_city(card.city) not in profile.cities)
    ):
        return "city"
    if not card.year or not (profile.year_from or 1886) <= card.year <= (profile.year_to or 2100):
        return "year"
    if card.mileage is None or card.mileage > profile.max_mileage_km:
        return "mileage"
    for value, allowed, excluded in (
        (card.color, profile.colors, profile.excluded_body_colors),
        (card.interior, profile.interior_colors, profile.excluded_interior_colors),
    ):
        color = key(normalize_taxonomy("color", value) or "")
        if (allowed and color not in allowed) or (excluded and (not color or color in excluded)):
            return "color"
    return None


def rejection(
    p: Profile,
    c: Card,
    excluded: set[str],
    now: datetime,
    terms: Terms,
) -> str | None:
    """Отсекает неподтверждённое наличие, цену, сроки и состояние."""
    if c.status != "active" or (p.in_stock and c.in_stock is not True):
        return "unavailable"
    if c.damaged is None or (p.no_damage and c.damaged):
        return "condition"
    if c.country != "RU" or c.cleared is False or (terms.require_customs and c.cleared is None):
        return "customs"
    if not c.seller or seller_key(c.seller) in excluded:
        return "seller"
    if c.price is None or c.currency != "RUB" or c.price_type != "full":
        return "price"
    if p.vat_required and c.vat != VatStatus.INCLUDED:
        return "vat"
    if (p.price_min and c.price < p.price_min) or (p.price_max and c.price > p.price_max):
        return "price_range"
    date = c.published
    earliest = now - timedelta(days=min(p.recent_days, RECENT_DAYS))
    if not date or not earliest <= date <= c.observed <= now:
        return "published"
    if now - c.observed >= timedelta(days=1):
        return "expired"
    if not c.url.startswith("https://") or "?" in c.url or "@" in c.url or "#" in c.url:
        return "url"
    return mismatch(p, c)


def evaluate(
    source: str,
    card: Card,
    profile: Profile,
    terms: Terms,
    excluded: set[str],
    now: datetime,
    result: Selection,
) -> Pick | None:
    """Использует единый расчёт НДС и рублёвой наценки почтового сценария."""
    if reason := rejection(profile, card, excluded, now, terms):
        result.reasons[reason] += 1
        return None
    try:
        if not terms.demo and resolve_link(card.url)[0] != source:
            result.reasons["source"] += 1
            return None
        listing = card.listing(source)
        # После сверки семейства используем название профиля вместо URL-метки вроде cx_5.
        listing.model = profile.model
    except ValueError:
        result.reasons["invalid"] += 1
        return None
    score = Decimal(
        sum(bool(v) for v in (card.trim, card.interior, card.power_hp, card.generation))
    )
    if key(card.color or "") in profile.preferred_body_colors:
        score += 10
    candidate = LeasingCandidate(listing, card.vat, score)
    total = final_price(candidate, terms.vat, terms.markup)
    if profile.budget_rub and total > profile.budget_rub:
        result.reasons["budget"] += 1
        return None
    return Pick(source, card, candidate, total, final_price(candidate, terms.vat, Decimal(0)))


def select_offers(
    pages: list[Page],
    profile: Profile,
    terms: Terms,
    excluded: set[str],
    now: datetime,
) -> Selection:
    """Пересчитывает порядок после подтверждений и сохраняет резерв для выпуска."""
    result = Selection()
    checks: dict[str, Card] = {}
    for page in pages:
        result.coverage[page.source + "/" + (page.city or "РФ")] = page.status
        if not page.data:
            continue
        for checked in page.data.checks:
            link = page.source + ":" + checked.external_id
            if link not in checks or checks[link].observed < checked.observed:
                checks[link] = checked
        ordered = sorted(
            page.data.results, key=lambda c: (c.price or Decimal("Infinity"), c.external_id)
        )
        result.reasons["depth_limit"] += max(0, len(ordered) - terms.depth)
        for card in ordered[: terms.depth]:
            k = (page.source + ":" + card.external_id, "result")
            if k not in result.observations or result.observations[k].observed < card.observed:
                result.observations[k] = card
    pool = []
    for (link, _), card in result.observations.items():
        pick = evaluate(link.split(":")[0], card, profile, terms, excluded, now, result)
        if pick:
            pool.append(pick)
    used: Counter[str] = Counter()
    for previous in sorted(pool, key=lambda p: p.order):
        fresh = checks.get(previous.listing)
        best: Pick | None = previous
        if used[previous.source] >= terms.checks:
            result.reasons["check_limit"] += 1
        elif not fresh or fresh.observed <= previous.card.observed:
            result.reasons["unverified"] += 1
        else:
            used[previous.source] += 1
            result.observations[previous.listing, "check"] = fresh
            best = evaluate(previous.source, fresh, profile, terms, excluded, now, result)
            if best and best.vehicle != previous.vehicle:
                result.reasons["identity_changed"] += 1
                best = None
            if best:
                if best.total != previous.total:
                    result.reasons["repriced"] += 1
                if previous.source in terms.parsers or (
                    fresh.photo_sha256 and fresh.cover_verified
                ):
                    result.available.append(best)
                else:
                    result.reasons["photo"] += 1
        if best:
            if best.vehicle in result.prices:
                result.reasons["duplicate"] += 1
            result.prices[best.vehicle] = min(
                best.gross, result.prices.get(best.vehicle, best.gross)
            )
    sold = {
        card.vehicle(link.split(":")[0])
        for (link, _), card in result.observations.items()
        if card.status == "sold" and card.observed <= now
    }
    for vehicle in sold:
        result.prices.pop(vehicle, None)
    result.available = [p for p in result.available if p.vehicle not in sold]
    result.available.sort(key=lambda pick: pick.order)
    return result
