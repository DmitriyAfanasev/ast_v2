"""Создание и получение коммерческих предложений."""

import logging
from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.dependencies import current_user, require_quote_owner, same_origin
from app.api.schemas.quotes import CreateQuote, QuoteHistoryResponse, QuoteResponse
from app.infra.files import LocalFiles
from app.infra.listings import resolve_link
from app.infra.postgres import PostgresQuotes
from app.quotes.models import Status

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/quotes", tags=["quotes"], route_class=DishkaRoute)


@router.get("", response_model=QuoteHistoryResponse)
async def list_quotes(
    response: Response,
    repo: FromDishka[PostgresQuotes],
    user: Annotated[dict, Depends(current_user)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: UUID | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    quotes = await repo.list_for_user(user["id"], limit + 1, before)
    has_more = len(quotes) > limit
    page = quotes[:limit]
    return {
        "items": [asdict(quote) for quote in page],
        "next_cursor": page[-1].id if has_more else None,
    }


@router.get("/updates", response_model=list[QuoteResponse])
async def quote_updates(
    response: Response,
    repo: FromDishka[PostgresQuotes],
    user: Annotated[dict, Depends(current_user)],
    ids: Annotated[list[UUID], Query(min_length=1, max_length=50)],
):
    response.headers["Cache-Control"] = "no-store"
    quotes = await repo.get_many_for_user(user["id"], ids)
    return [asdict(quote) for quote in quotes]


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
    dependencies=[Depends(same_origin)],
)
async def create_quote(
    body: CreateQuote,
    repo: FromDishka[PostgresQuotes],
    user: Annotated[dict, Depends(current_user)],
):
    try:
        platform, url = resolve_link(body.url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    quote = await repo.create(url, platform, user["id"], manual_price_rub=body.manual_price_rub)
    log.info("Quote queued", extra={"event_fields": {"quote_id": str(quote.id)}})
    return asdict(quote)


@router.get("/{quote_id}", response_model=QuoteResponse)
async def get_quote(
    quote_id: UUID,
    repo: FromDishka[PostgresQuotes],
    _: Annotated[None, Depends(require_quote_owner)],
):
    quote = await repo.get(quote_id)
    if not quote:
        raise HTTPException(404, "Заявка не найдена")
    return asdict(quote)


@router.post(
    "/{quote_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
    dependencies=[Depends(same_origin)],
)
async def retry_quote(
    quote_id: UUID,
    repo: FromDishka[PostgresQuotes],
    _: Annotated[None, Depends(require_quote_owner)],
):
    quote = await repo.retry(quote_id)
    if not quote:
        if not await repo.get(quote_id):
            raise HTTPException(404, "Заявка не найдена")
        raise HTTPException(409, "Повтор доступен только для заявки с ошибкой")
    return asdict(quote)


@router.get(
    "/{quote_id}/pdf",
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
async def download_pdf(
    quote_id: UUID,
    _: Annotated[None, Depends(require_quote_owner)],
    repo: FromDishka[PostgresQuotes],
    files: FromDishka[LocalFiles],
):
    quote = await repo.get(quote_id)
    if not quote:
        raise HTTPException(404, "Заявка не найдена")
    if quote.status != Status.READY or not quote.result_key:
        raise HTTPException(409, "PDF ещё не готов")
    try:
        content = await files.read(quote.result_key)
    except OSError as exc:
        raise HTTPException(503, "Файл временно недоступен") from exc
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{quote_id}.pdf"'},
    )
