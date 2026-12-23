"""Штатные парсеры площадок для независимой очереди готовых КП."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256

from app.core.config import Settings
from app.documents.offer import proposal_features
from app.domain.errors import InvalidListing, InvalidProviderFilters, ListingExcluded
from app.domain.photo_colors import ColorRule, PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.leasing import leasing_client, photo_client
from app.llm.listing_analysis import analyze_listing
from app.parsers.auto_ru import AutoRuListingSold
from app.parsers.drom import DromListingClosed
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.ready.avtonika import CatalogSearch
from app.ready.equipment import retain_equipment, supplement_equipment
from app.ready.market_facts import as_card, search_filters
from app.ready.models import Card, Profile, Snapshot, Source, Terms
from app.ready.selection import Page, Pick, Selection, evaluate
from app.ready.sources import Config, retry_time
from app.services.equipment_enrichment import MIN_PROPOSAL_FEATURES
from app.services.offer_cards import _excluded_location
from app.services.photo_review import ReviewedPhotos, prepare_reviewed_photos
from app.services.result_cache import AnalysisCache

log = logging.getLogger(__name__)


def restriction(
    source: Source,
    city: str,
    error: ProviderAccessRestricted,
    now: datetime,
) -> Page:
    """Останавливает всю площадку, в том числе при отказе на отдельной карточке."""
    code = error.status_code
    pause = (
        retry_time(error.retry_after or "", now)
        if code == 429
        else datetime.max.replace(tzinfo=UTC)
    )
    return Page(source, city, "blocked", http=code, pause=pause)


@dataclass
class Batch:
    """Держит список ссылок и исходные ограничения одной выдачи."""

    source: Source
    provider: Provider
    filters: CarSearchFilters
    profile: Profile
    terms: Terms
    excluded: set[str]
    snapshot: Snapshot = field(default_factory=lambda: Snapshot(results=[], checks=[]))
    failures: int = 0
    earlier: dict[str, Card] = field(default_factory=dict)


@dataclass
class Parsers:
    """Открывает карточки только через экземпляр, вернувший соответствующую выдачу."""

    config: Config
    settings: Settings
    factory: Callable[[Source], Provider]
    clock: Callable[[], datetime]
    gallery_cache: AnalysisCache | None = None

    async def detail(self, batch: Batch, previous: Card) -> tuple[Card, CarListing | None]:
        """Сверяет идентичность, берёт актуальную цену и сохраняет доказанный статус продажи."""
        await asyncio.sleep(self.config.interval)
        try:
            async with asyncio.timeout(self.config.detail_seconds):
                listing = await batch.provider.get_listing(previous.external_id)
        except (DromListingClosed, AutoRuListingSold, ListingExcluded) as exc:
            sold = isinstance(exc, AutoRuListingSold) or (
                isinstance(exc, DromListingClosed) and exc.sold
            )
            return previous.model_copy(
                update={
                    "observed": self.clock(),
                    "status": "sold" if sold else "removed",
                    "in_stock": False,
                }
            ), None
        if listing.source != batch.source or listing.external_id != previous.external_id:
            raise InvalidListing("Площадка вернула другую карточку")
        if _excluded_location(listing):
            raise InvalidListing("Регион исключён из подбора")
        card = as_card(listing, batch.filters, self.clock())
        if not card.published and previous.published:
            card.published = previous.published
        return card, listing

    async def collect(self, batch: Batch, rows: list[CarListing]) -> None:
        """Дочитывает неполные карточки последовательно и перепроверяет дешёвые с резервом."""
        snapshot = batch.snapshot
        if not isinstance(batch.provider, CatalogSearch) or not batch.provider.via_api:
            rows = sorted(rows, key=lambda r: (r.price or Decimal("Infinity"), r.external_id))
        for row in rows:
            if row.source != batch.source or _excluded_location(row):
                continue
            try:
                snapshot.results.append(as_card(row, batch.filters, self.clock()))
            except ValueError:
                batch.failures += 1
        ranked = []
        loop = asyncio.get_running_loop()
        # Оставляем время на повторное открытие самых дешёвых карточек.
        until = loop.time() + self.config.detail_budget * 0.6
        for i, summary in enumerate(snapshot.results[: batch.terms.checks]):
            if loop.time() >= until:
                batch.failures += 1
                break
            try:
                card, _ = await self.detail(batch, summary)
            except ProviderAccessRestricted:
                raise
            except (ProviderUnavailable, ValueError, OSError, TimeoutError):
                batch.failures += 1
                continue
            card = retain_equipment(batch.earlier.get(card.external_id), card)
            snapshot.results[i] = card
            pick = evaluate(
                batch.source,
                card,
                batch.profile,
                batch.terms,
                batch.excluded,
                self.clock(),
                Selection(),
            )
            if pick:
                ranked.append(pick)
        for pick in sorted(ranked, key=lambda p: p.order)[: max(3, self.config.photo_limit)]:
            try:
                fresh, listing = await self.detail(batch, pick.card)
            except ProviderAccessRestricted:
                raise
            except (ProviderUnavailable, ValueError, OSError, TimeoutError):
                batch.failures += 1
                continue
            fresh = retain_equipment(pick.card, fresh)
            snapshot.checks.append(fresh)
            if listing and listing.photos:
                snapshot.galleries[fresh.external_id] = listing.photos[:30]
                if (
                    listing.description_original
                    and len(snapshot.descriptions) < self.config.analysis_limit
                    and fresh.price
                    and len(proposal_features(fresh.listing(batch.source))) < MIN_PROPOSAL_FEATURES
                ):
                    snapshot.descriptions[fresh.external_id] = listing.description_original[:5000]

    async def read(
        self,
        source: Source,
        profile: Profile,
        city: str,
        terms: Terms,
        excluded: set[str],
        *,
        avito_paused: bool = False,
        earlier: dict[str, Card] | None = None,
    ) -> Page:
        """Изолирует сбой выдачи, сохраняя различие блокировки и пустого результата."""
        if source not in self.config.native(self.config.policy()):
            return Page(source, city, "disabled")
        if (source in terms.avtonika) != (source in self.config.avtonika_sources):
            return Page(source, city, "disabled")
        try:
            batch = Batch(
                source,
                self.factory(source),
                search_filters(profile, city, terms.depth),
                profile,
                terms,
                excluded,
                earlier=earlier or {},
            )
            if avito_paused:
                if source != "avito" or not isinstance(batch.provider, CatalogSearch):
                    return Page(source, city, "paused", attempts=0)
                batch.provider.via_api = True
            await asyncio.sleep(self.config.interval)
            async with asyncio.timeout(self.config.search_seconds):
                rows = await batch.provider.search(batch.filters)
            if isinstance(batch.provider, CatalogSearch) and batch.provider.partial:
                if not rows:
                    return Page(source, city, "parse_error")
                batch.failures += 1
            if not rows:
                return Page(source, city, "empty", batch.snapshot)
            try:
                async with asyncio.timeout(self.config.detail_budget):
                    await self.collect(batch, rows)
            except TimeoutError:
                batch.failures += 1
        except ProviderAccessRestricted as exc:
            return restriction(source, city, exc, self.clock())
        except ProviderRequestRejected as exc:
            return Page(source, city, "rejected", http=exc.status_code)
        except (InvalidProviderFilters, ValueError):
            return Page(source, city, "parse_error")
        except ProviderUnavailable as exc:
            reason = "parse_error" if isinstance(exc.__cause__, ValueError) else "temporary"
            return Page(source, city, reason)
        except (OSError, TimeoutError):
            return Page(source, city, "temporary")
        if not batch.snapshot.results:
            return Page(source, city, "parse_error")
        limited = batch.failures or len(rows) >= terms.depth or len(rows) > terms.checks
        if isinstance(batch.provider, CatalogSearch) and batch.provider.restricted:
            blocked = restriction(source, city, batch.provider.restricted, self.clock())
            return Page(source, city, "partial", batch.snapshot, blocked.http, pause=blocked.pause)
        return Page(source, city, "partial" if limited else "ok", batch.snapshot)

    async def prepare_equipment(
        self,
        pick: Pick,
        selection: Selection,
        description: str | None,
    ) -> bool:
        """Предпочитает собственные опции и описание, затем ищет проверенный аналог."""
        listing = pick.candidate.listing
        if len(proposal_features(listing)) >= MIN_PROPOSAL_FEATURES:
            return True
        if description and selection.analyses < self.config.analysis_limit:
            selection.analyses += 1
            try:
                enriched, _ = await analyze_listing(
                    listing.model_copy(update={"description_original": description}),
                    leasing_client(self.settings),
                )
                listing.equipment = enriched.equipment
            except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
                log.warning("Сбой разбора опций source=%s type=%s", pick.source, type(exc).__name__)
                selection.reasons["analysis_failure"] += 1
        return supplement_equipment(pick, selection.available)

    async def review(
        self,
        selection: Selection,
        profile: Profile,
        pages: list[Page],
        terms: Terms,
    ) -> dict[str, ReviewedPhotos]:
        """Расходует лимит анализа на единый рейтинг, проверяя цвета и комплектацию."""
        photos: dict[str, ReviewedPhotos] = {}
        data = {
            page.source + ":" + card.external_id: page.data
            for page in pages
            if page.source in terms.parsers and page.data
            for card in page.data.checks
        }
        colors = PhotoColorRequirements(
            ColorRule(profile.colors, profile.excluded_body_colors),
            ColorRule(profile.interior_colors, profile.excluded_interior_colors),
        )
        seen: set[str] = set()
        for pick in selection.available:
            if len(seen) >= 3:
                break
            if pick.vehicle in seen:
                continue
            if pick.source not in terms.parsers:
                continue
            snapshot = data.get(pick.listing)
            identifier = pick.card.external_id
            if not snapshot or not (urls := snapshot.galleries.get(identifier)):
                selection.reasons["photo"] += 1
                continue
            try:
                description = snapshot.descriptions.get(identifier)
                if not await self.prepare_equipment(pick, selection, description):
                    selection.reasons["equipment"] += 1
                    continue
                if selection.reviews >= self.config.photo_limit:
                    selection.reasons["review_limit"] += 1
                    break
                selection.reviews += 1
                reviewed = await prepare_reviewed_photos(
                    urls,
                    photo_client(self.settings),
                    cache=self.gallery_cache,
                    prioritize_cover=True,
                    colors=colors,
                )
            except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
                log.warning("Сбой анализа source=%s type=%s", pick.source, type(exc).__name__)
                selection.reasons["analysis_failure"] += 1
                continue
            if (
                not reviewed
                or not reviewed[0]
                or not colors.body.accepts(reviewed.verified_body_color)
                or not colors.interior.accepts(reviewed.verified_interior_color)
            ):
                selection.reasons["photo"] += 1
                continue
            pick.card.photo_sha256 = sha256(reviewed[0]).hexdigest()
            pick.card.cover_verified = True
            photos[pick.listing] = reviewed
            seen.add(pick.vehicle)
        return photos
