"""Сценарии не зависят от HTTP, брокера или конкретного хранилища."""

import logging
from decimal import Decimal
from uuid import UUID

from app.quotes.models import Quote, QuoteError
from app.quotes.ports import Files, ListingProcessor, Quotes

log = logging.getLogger(__name__)


class QuoteService:
    def __init__(
        self, quotes: Quotes, processor: ListingProcessor, files: Files, max_attempts: int = 3
    ):
        self.quotes, self.processor, self.files = quotes, processor, files
        self.max_attempts = max_attempts

    async def create(
        self, url: str, platform: str, *, manual_price_rub: Decimal | None = None
    ) -> Quote:
        return await self.quotes.create(url, platform, manual_price_rub=manual_price_rub)

    async def process(self, quote_id: UUID, attempt: int) -> None:
        quote = await self.quotes.begin(quote_id, attempt)
        if quote is None:
            return
        try:
            prepared = await self.processor.prepare(
                quote.url, quote.platform, manual_price_rub=quote.manual_price_rub
            )
            if not prepared.content.startswith(b"%PDF-"):
                raise QuoteError("Не удалось сформировать PDF")
            key = await self.files.save(quote_id, attempt, prepared.content)
        except QuoteError as exc:
            await self.quotes.fail(
                quote_id, attempt, str(exc), exc.temporary and attempt < self.max_attempts
            )
            return
        except Exception:  # noqa: BLE001
            log.error("Ошибка обработки заявки %s", quote_id)
            await self.quotes.fail(quote_id, attempt, "Внутренняя ошибка обработки заявки", False)
            return
        await self.quotes.complete(quote_id, attempt, key, prepared.vehicle)
