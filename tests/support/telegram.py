import json
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import httpx

NOW = datetime(2032, 1, 3, 17, tzinfo=timezone(timedelta(hours=4)))


URL = "https://auto.ru/cars/used/sale/123/?a=1&b=2"


PDF = b"%PDF-1.7\n\xff\x00\n%%EOF"


def _document_caption(request: httpx.Request) -> str:
    """Проверяет адресата, разметку и побайтовое совпадение PDF с письмом."""
    assert request.url.path.endswith("/sendDocument")
    header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + request.content)
    fields = {
        part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
    }
    assert fields["chat_id"].get_payload(decode=True) == b"-123"
    assert fields["parse_mode"].get_payload(decode=True) == b"HTML"
    document = fields["document"]
    assert document.get_content_type() == "application/pdf"
    assert document.get_filename() == "offer.pdf"
    assert document.get_payload(decode=True) == PDF
    caption = fields["caption"].get_payload(decode=True)
    assert isinstance(caption, bytes)
    return caption.decode()


def _document_buttons(request: httpx.Request) -> list[list[dict[str, str]]]:
    """Достаёт клавиатуру из формы с PDF для проверки кнопок сопровождения."""
    header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + request.content)
    part = next(
        item
        for item in message.iter_parts()
        if item.get_param("name", header="content-disposition") == "reply_markup"
    )
    payload = part.get_payload(decode=True)
    assert isinstance(payload, bytes)
    buttons: list[list[dict[str, str]]] = json.loads(payload)["inline_keyboard"]
    return buttons
