"""Сценарии не зависят от HTTP, брокера или конкретного хранилища."""

import logging
from decimal import Decimal
from uuid import UUID

from app.quotes.models import Quote, QuoteError, QuoteStage
from app.quotes.ports import Files, ListingProcessor, Quotes

log = logging.getLogger(__name__)


class QuoteService:
    """Ведёт заявку от начала попытки до готового PDF или ошибки."""

    def __init__(
        self,
        quotes: Quotes,
        processor: ListingProcessor,
        files: Files,
        max_attempts: int = 3,
    ) -> None:
        """Принимает хранилище, обработчик объявления и файловое хранилище."""
        self.quotes, self.processor, self.files = quotes, processor, files
        self.max_attempts = max_attempts

    async def create(
        self,
        url: str,
        platform: str,
        *,
        manual_price_rub: Decimal | None = None,
    ) -> Quote:
        """Создаёт заявку без запуска обработки."""
        return await self.quotes.create(url, platform, manual_price_rub=manual_price_rub)

    async def process(self, quote_id: UUID, attempt: int) -> None:
        """Выполняет одну попытку и фиксирует её результат."""
        quote = await self.quotes.begin(quote_id, attempt)
        if quote is None:
            return
        log.info("Начата обработка заявки")

        async def report_stage(stage: QuoteStage) -> None:
            """Сохраняет текущий этап обработки заявки."""
            await self.quotes.set_stage(quote_id, attempt, stage)

        try:
            prepared = await self.processor.prepare(
                quote.url,
                quote.platform,
                manual_price_rub=quote.manual_price_rub,
                equipment=quote.equipment,
                branding=quote.branding,
                include_company_details=quote.include_company_details,
                contacts=quote.contacts,
                report_stage=report_stage,
            )
            if not prepared.content.startswith(b"%PDF-"):
                raise QuoteError("Не удалось сформировать PDF")
            await report_stage(QuoteStage.SAVING_PDF)
            key = await self.files.save(quote_id, attempt, prepared.content)
        except QuoteError as exc:
            log.warning("Не удалось обработать заявку", exc_info=True)
            await self.quotes.fail(
                quote_id, attempt, str(exc), exc.temporary and attempt < self.max_attempts
            )
            return
        except Exception:  # noqa: BLE001
            log.exception("Ошибка обработки заявки")
            await self.quotes.fail(quote_id, attempt, "Внутренняя ошибка обработки заявки", False)
            return
        await self.quotes.complete(quote_id, attempt, key, prepared.vehicle)
        log.info("Обработка заявки завершена")
