"""Создание и получение коммерческих предложений."""

import logging
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.accounts.models import SessionUser
from app.api.dependencies import current_user, require_quote_owner, same_origin
from app.api.schemas.quotes import (
    CreateQuote,
    QuoteHistoryResponse,
    QuoteQuotaResponse,
    QuoteResponse,
)
from app.domain.errors import InvalidListing
from app.quotes.links import resolve_link
from app.quotes.models import Status
from app.quotes.ports import Files
from app.quotes.quota import DAILY_QUOTE_LIMIT, QuoteQuotaExceeded
from app.quotes.user_ports import UserQuotes

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/quotes", tags=["quotes"], route_class=DishkaRoute)


def quota_error() -> HTTPException:
    """Сообщает пользователю размер дневной квоты и время её обновления."""
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"Дневной лимит на формирование КП исчерпан ({DAILY_QUOTE_LIMIT} запросов). "
        "Попробуйте после полуночи по самарскому времени.",
    )


@router.get("", response_model=QuoteHistoryResponse)
async def list_quotes(
    response: Response,
    repo: FromDishka[UserQuotes],
    user: Annotated[SessionUser, Depends(current_user)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: UUID | None = None,
) -> QuoteHistoryResponse:
    """Возвращает страницу коммерческих предложений текущего пользователя."""
    response.headers["Cache-Control"] = "no-store"
    quotes = await repo.list_for_user(user["id"], limit + 1, before)
    has_more = len(quotes) > limit
    page = quotes[:limit]
    return QuoteHistoryResponse(
        items=[QuoteResponse.model_validate(quote, from_attributes=True) for quote in page],
        next_cursor=page[-1].id if has_more else None,
    )


@router.get("/updates", response_model=list[QuoteResponse])
async def quote_updates(
    response: Response,
    repo: FromDishka[UserQuotes],
    user: Annotated[SessionUser, Depends(current_user)],
    ids: Annotated[list[UUID], Query(min_length=1, max_length=50)],
) -> list[QuoteResponse]:
    """Возвращает текущее состояние запрошенных заявок пользователя."""
    response.headers["Cache-Control"] = "no-store"
    quotes = await repo.get_many_for_user(user["id"], ids)
    return [QuoteResponse.model_validate(quote, from_attributes=True) for quote in quotes]


@router.get("/quota", response_model=QuoteQuotaResponse | None)
async def quote_quota(
    response: Response,
    repo: FromDishka[UserQuotes],
    user: Annotated[SessionUser, Depends(current_user)],
) -> QuoteQuotaResponse | None:
    """Возвращает остаток квоты текущего аккаунта или null для администратора."""
    response.headers["Cache-Control"] = "no-store"
    if "admin" in user["roles"]:
        return None
    used = await repo.get_daily_usage(user["id"])
    return QuoteQuotaResponse(
        limit=DAILY_QUOTE_LIMIT,
        remaining=max(0, DAILY_QUOTE_LIMIT - used),
    )


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
    dependencies=[Depends(same_origin)],
)
async def create_quote(
    body: CreateQuote,
    repo: FromDishka[UserQuotes],
    user: Annotated[SessionUser, Depends(current_user)],
) -> QuoteResponse:
    """Проверяет ссылку и ставит заявку пользователя в очередь."""
    try:
        platform, url = resolve_link(body.url)
    except InvalidListing as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    try:
        quote = await repo.create(
            url,
            platform,
            user["id"],
            manual_price_rub=body.manual_price_rub,
            equipment=body.equipment,
            branding=body.branding,
            enforce_daily_limit="admin" not in user["roles"],
            contacts=body.contacts.to_contacts() if body.contacts else None,
        )
    except QuoteQuotaExceeded as exc:
        raise quota_error() from exc
    log.info("Quote queued", extra={"event_fields": {"quote_id": str(quote.id)}})
    return QuoteResponse.model_validate(quote, from_attributes=True)


@router.get("/{quote_id}", response_model=QuoteResponse)
async def get_quote(
    quote_id: UUID,
    repo: FromDishka[UserQuotes],
    _: Annotated[None, Depends(require_quote_owner)],
) -> QuoteResponse:
    """Возвращает заявку после проверки владельца."""
    quote = await repo.get(quote_id)
    if not quote:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
    return QuoteResponse.model_validate(quote, from_attributes=True)


@router.post(
    "/{quote_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
    dependencies=[Depends(same_origin)],
)
async def retry_quote(
    quote_id: UUID,
    repo: FromDishka[UserQuotes],
    user: Annotated[SessionUser, Depends(current_user)],
    _: Annotated[None, Depends(require_quote_owner)],
) -> QuoteResponse:
    """Ставит в очередь заявку текущего пользователя со статусом ошибки."""
    try:
        quote = await repo.retry(
            quote_id,
            quota_user_id=None if "admin" in user["roles"] else user["id"],
        )
    except QuoteQuotaExceeded as exc:
        raise quota_error() from exc
    if not quote:
        if not await repo.get(quote_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
        raise HTTPException(status.HTTP_409_CONFLICT, "Повтор доступен только для заявки с ошибкой")
    return QuoteResponse.model_validate(quote, from_attributes=True)


@router.get(
    "/{quote_id}/pdf",
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}
        }
    },
)
async def download_pdf(
    quote_id: UUID,
    _: Annotated[None, Depends(require_quote_owner)],
    repo: FromDishka[UserQuotes],
    files: FromDishka[Files],
) -> Response:
    """Возвращает готовый PDF заявки текущего пользователя."""
    quote = await repo.get(quote_id)
    if not quote:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
    if quote.status != Status.READY or not quote.result_key:
        raise HTTPException(status.HTTP_409_CONFLICT, "PDF ещё не готов")
    try:
        content = await files.read(quote.result_key)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Файл временно недоступен"
        ) from exc
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{quote_id}.pdf"'},
    )
