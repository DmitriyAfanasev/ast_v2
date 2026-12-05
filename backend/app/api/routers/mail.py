"""Закрытая история почтовых запросов и ответов."""

from datetime import date
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_mail_history
from app.api.schemas.mail import MailHistoryResponse
from app.core.config import get_settings
from app.infra.models import MailMessage
from app.mail.history import history

router = APIRouter(prefix="/api/mail", tags=["mail"], route_class=DishkaRoute)


@router.get("/attachment", response_class=Response)
async def response_attachment(
    session: FromDishka[AsyncSession],
    _: Annotated[dict, Depends(require_mail_history)],
    message_id: Annotated[str, Query(min_length=1, max_length=1000)],
):
    mailbox = get_settings().mail_address.strip().casefold()
    content = await session.scalar(
        select(MailMessage.response_pdf).where(
            MailMessage.mailbox == mailbox,
            MailMessage.message_id == message_id,
            MailMessage.category == "request",
        )
    )
    if content is None:
        raise HTTPException(404, "Вложение не найдено")
    return Response(
        bytes(content),
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'inline; filename="offer.pdf"',
        },
    )


@router.get("/requests", response_model=MailHistoryResponse)
async def requests_history(
    session: FromDishka[AsyncSession],
    response: Response,
    _: Annotated[dict, Depends(require_mail_history)],
    day: date | None = None,
    tz: Annotated[str, Query(min_length=1, max_length=80)] = "UTC",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: Annotated[str | None, Query(max_length=1000)] = None,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await history(session, get_settings().mail_address, day, tz, limit, before)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
