"""HTTP schemas for mail."""

from datetime import datetime

from pydantic import BaseModel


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
    listing_url: str | None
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
