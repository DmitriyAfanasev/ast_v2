"""Закрытая история почтовых запросов и ответов."""

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.api.dependencies import require_admin
from app.core.config import get_settings
from app.mail.history import history

router = APIRouter(prefix="/api/mail", tags=["mail"])


class MailHistoryItem(BaseModel):
    message_id: str
    uid: int
    status: str
    category: str | None
    sender: str | None
    subject: str | None
    request_text: str | None
    response_text: str | None
    response_has_pdf: bool | None
    received_at: datetime | None
    received_at_source: str | None
    sent_at: datetime | None
    outgoing_state: str | None


class MailHistoryResponse(BaseModel):
    items: list[MailHistoryItem]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None


@router.get("/attachment", response_class=Response)
async def response_attachment(
    request: Request,
    _: Annotated[dict, Depends(require_admin)],
    message_id: Annotated[str, Query(min_length=1, max_length=1000)],
):
    mailbox = get_settings().mail_address.strip().casefold()
    async with request.app.state.repo.pool.acquire() as connection:
        content = await connection.fetchval(
            "SELECT response_pdf FROM mail_messages WHERE mailbox=$1 AND message_id=$2 AND category='request'",
            mailbox,
            message_id,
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
    request: Request,
    response: Response,
    _: Annotated[dict, Depends(require_admin)],
    day: date | None = None,
    tz: Annotated[str, Query(min_length=1, max_length=80)] = "UTC",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: Annotated[str | None, Query(max_length=1000)] = None,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await history(
            request.app.state.repo.pool, get_settings().mail_address, day, tz, limit, before
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
