"""Подготовка выбранного объявления и предпросмотра."""

from app.domain.seller_exclusions import SellerRules
from app.mail.offers import VehicleResult
from app.mail.review import DraftPrice, OfferBatch
from app.mail.scenarios.dependencies import MailProcessing
from app.mail.store import ClaimedMail, MailStore
from app.offers.search.contracts import OfferPreparationError
from app.quotes.models import QuoteError
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_progress import OfferStage
from app.services.offer_workflow import (
    NoPreparedOffer,
    PreparedOffer,
    prepare_selected_offer,
)


async def prepare_choice(
    store: MailStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    excluded_sellers: SellerRules,
    url: str,
) -> PreparedOffer:
    """Загружает один вариант без разбора письма, новой выдачи и автоматической замены."""
    if not processing.read_listing:
        raise NoPreparedOffer("Загрузка выбранной карточки недоступна.")

    async def report_stage(stage: OfferStage) -> None:
        """Передаёт этап подготовки с сохранением результатов исходного поиска."""
        await store.set_progress(claim, stage)

    await report_stage(OfferStage.LOADING_LISTINGS)
    listing = await processing.read_listing(url)
    return await prepare_selected_offer(
        listing,
        processing.settings,
        processing.pricing.offer_vat_rate,
        processing.pricing.markup,
        report_stage=report_stage,
        excluded_sellers=excluded_sellers,
        result_cache=processing.result_cache,
        adapters=processing.adapters,
    )


async def prepare_preview(
    store: MailStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    excluded_sellers: SellerRules,
    batch: OfferBatch,
) -> None:
    """Сохраняет расчёт и PDF для всех выбранных машин либо оставляет письмо без ответа."""
    documents = []
    prices = []
    for pick in batch.picks:
        try:
            offer = await prepare_choice(store, claim, processing, excluded_sellers, pick.url)
        except (OfferPreparationError, QuoteError) as exc:
            raise NoPreparedOffer(f"Автомобиль №{pick.position + 1}. {exc}") from exc
        if not offer.calculation or not offer.vehicle:
            raise NoPreparedOffer("Не удалось подтвердить цену выбранного автомобиля.")
        documents.append(offer.pdf)
        prices.append(
            DraftPrice(
                vehicle=offer.vehicle,
                calculation=offer.calculation,
                listing_city=offer.listing_city,
                seller_type=offer.seller_type,
            )
        )
    await store.save_preview(claim, batch.model_copy(update={"prices": prices}), documents)


def confirmed_results(batch: OfferBatch, documents: tuple[bytes, ...]) -> list[VehicleResult]:
    """Восстанавливает подтверждённые предложения без новых запросов и пересчёта цены."""
    results = []
    for pick, price, pdf in zip(batch.picks, batch.prices, documents, strict=True):
        offer = PreparedOffer(
            pdf=pdf,
            listing_url=pick.url,
            vehicle=price.vehicle,
            price_rub=price.calculation.total_rub,
            listing_price_rub=price.calculation.listing_price_rub,
            listing_city=price.listing_city,
            seller_type=price.seller_type,
            calculation=price.calculation,
        )
        results.append(VehicleResult(price.vehicle, OfferDiagnostics(), offer))
    return results
