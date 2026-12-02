"""Создание и получение коммерческих предложений."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.api.dependencies import current_user, require_quote_owner, same_origin
from app.infra.listings import resolve_link
from app.quotes.models import Status

router = APIRouter(prefix="/api/quotes", tags=["quotes"])


class CreateQuote(BaseModel):
    url: str = Field(min_length=1, max_length=4096, description="Прямая HTTPS-ссылка на объявление")


class QuoteResponse(BaseModel):
    id: UUID
    url: str
    platform: str
    status: Status
    attempt: int
    created_at: datetime
    updated_at: datetime
    error: str | None
    result_key: str | None
    vehicle_make: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None


class QuoteHistoryResponse(BaseModel):
    items: list[QuoteResponse]
    next_cursor: UUID | None


@router.get("", response_model=QuoteHistoryResponse)
async def list_quotes(
    request: Request,
    response: Response,
    user: Annotated[dict, Depends(current_user)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: UUID | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    quotes = await request.app.state.repo.list_for_user(user["id"], limit + 1, before)
    has_more = len(quotes) > limit
    page = quotes[:limit]
    return {
        "items": [asdict(quote) for quote in page],
        "next_cursor": page[-1].id if has_more else None,
    }


@router.get("/updates", response_model=list[QuoteResponse])
async def quote_updates(
    request: Request,
    response: Response,
    user: Annotated[dict, Depends(current_user)],
    ids: Annotated[list[UUID], Query(min_length=1, max_length=50)],
):
    response.headers["Cache-Control"] = "no-store"
    quotes = await request.app.state.repo.get_many_for_user(user["id"], ids)
    return [asdict(quote) for quote in quotes]


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
    dependencies=[Depends(same_origin)],
)
async def create_quote(
    body: CreateQuote, request: Request, user: Annotated[dict, Depends(current_user)]
):
    try:
        platform, url = resolve_link(body.url)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, "Площадка или тип ссылки не поддерживаются") from exc
    return asdict(await request.app.state.repo.create(url, platform, user["id"]))


@router.get("/{quote_id}", response_model=QuoteResponse)
async def get_quote(
    quote_id: UUID, request: Request, _: Annotated[None, Depends(require_quote_owner)]
):
    quote = await request.app.state.repo.get(quote_id)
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
    quote_id: UUID, request: Request, _: Annotated[None, Depends(require_quote_owner)]
):
    repo = request.app.state.repo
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
    quote_id: UUID, request: Request, _: Annotated[None, Depends(require_quote_owner)]
):
    quote = await request.app.state.repo.get(quote_id)
    if not quote:
        raise HTTPException(404, "Заявка не найдена")
    if quote.status != Status.READY or not quote.result_key:
        raise HTTPException(409, "PDF ещё не готов")
    try:
        content = await request.app.state.files.read(quote.result_key)
    except OSError as exc:
        raise HTTPException(503, "Файл временно недоступен") from exc
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{quote_id}.pdf"'},
    )
