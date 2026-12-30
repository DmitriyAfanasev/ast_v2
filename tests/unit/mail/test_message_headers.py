import smtplib
from dataclasses import replace
from email.message import EmailMessage
from email.utils import getaddresses
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.mail import worker
from app.mail.notifications import is_tender_digest
from app.mail.store import ClaimedMail, MailStore
from app.services.mailbox import (
    Mailbox,
    MailSettings,
    PartialDeliveryError,
    parse_message,
)
from support.mail import VALIDITY, incoming


def test_references_with_null_cannot_poison_ingest():
    raw = (
        b"From: customer@example.org\r\nMessage-ID: <incoming@example.org>\r\n"
        b"References: <inval\x00id@example.org>\r\n\r\nMail body"
    )
    with pytest.raises(ValueError, match="null character"):
        parse_message(1, raw)


@pytest.mark.parametrize("with_plain_text", [False, True])
def test_reply_includes_headers_html_links_and_attached_forward(with_plain_text: bool) -> None:
    """Учитывает адреса переписки, исключая служебные поля и посторонние вложения."""
    request = EmailMessage()
    request["From"] = "client@example.org"
    request["Reply-To"] = "manager@example.org"
    request["To"] = "inbox@example.org, Сотрудник <team@example.org>"
    request["Cc"] = "Team@example.org, other@example.org"
    request["Message-ID"] = "<id@example.org>"
    if with_plain_text:
        request.set_content("Подберите автомобиль.")
    request.add_alternative(
        '<p>Отдел <a href="mailto:sales%2Bcars@example.org?subject=skip@example.org">продаж</a></p>'
        "<p>contact@example.org</p><style>skip@example.org</style>",
        subtype="html",
    )
    forwarded = EmailMessage()
    forwarded["From"] = "forwarder@example.org"
    forwarded["Subject"] = "Запрос от office@example.org"
    forwarded.set_content(
        "Копия для author@example.org. mailto%3Aagent@example.org "
        "MAILTO%3aTeam@example.org mailto%3Aclient@example.org mailto%3Ainbox@example.org",
    )
    request.add_attachment(forwarded)
    request.add_attachment("skip@example.org", filename="contacts.txt")

    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    reply = mailbox.build_reply(parse_message(1, request.as_bytes()), "КП", b"PDF")

    assert sorted(address for _, address in getaddresses(reply.get_all("Bcc", []))) == [
        "agent@example.org",
        "author@example.org",
        "contact@example.org",
        "forwarder@example.org",
        "manager@example.org",
        "office@example.org",
        "other@example.org",
        "sales+cars@example.org",
        "team@example.org",
    ]


def test_partial_smtp_refusal_is_not_success_or_safe_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Частичный отказ требует ручной проверки, чтобы не повторить уже принятую доставку."""
    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    reply = mailbox.build_reply(replace(incoming(1), text="copy@example.org"), "КП", b"PDF")
    smtp = Mock()
    smtp.send_message.return_value = {"copy@example.org": (550, b"Unavailable")}
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=smtp))
    with pytest.raises(PartialDeliveryError):
        mailbox.send_prepared(reply)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "subject"),
    [
        ("noreply@hh.ru", "Код подтверждения"),
        ("No-Reply@example.org", "Your verification code: 123456"),
        ("mailer@kom-tender.ru", "Комтендер - 331 новый тендер"),
        ("mailer@kom-tender.ru", "Комтендер - 234 новых тендера"),
        ("mailer@kom-tender.ru", "Комтендер - 296 новых тендеров"),
    ],
)
async def test_notification_skips_classifier_and_reply(sender: str, subject: str) -> None:
    """Пропускает коды входа и дайджесты без служебных заголовков и доступной модели."""
    claim = ClaimedMail(replace(incoming(1, sender=sender), subject=subject), VALIDITY, uuid4())
    store = Mock(spec=MailStore)
    classifier = AsyncMock()
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        classifier,
    )

    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)

    classifier.complete.assert_not_awaited()
    store.set_category.assert_awaited_once_with(claim, "other")
    store.finish_message.assert_awaited_once_with(claim, "ignored_other", processing_error=None)
    store.queue_reply.assert_not_awaited()


def test_tender_request_is_not_a_digest() -> None:
    """Сохраняет для классификации обращения по тендеру и пересылки от клиента."""
    assert not is_tender_digest("client@example.org", "Комтендер - 234 новых тендера")
    assert not is_tender_digest("mailer@kom-tender.ru", "Комтендер — прошу найти BMW X5")


async def test_reply_headers_prevent_search_from_old_quote() -> None:
    """Не запускает поиск из истории ответа даже при удалённом префиксе Re в теме."""
    message = replace(incoming(11), subject="Камри", text="> Ищу новую Камри")
    store = Mock(spec=MailStore)
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    processing = worker.MailProcessing(
        Settings.model_construct(), worker.OfferPricing.model_construct(), classifier,
    )
    await worker.process_message(
        store,
        Mock(spec=Mailbox),
        ClaimedMail(message, VALIDITY, uuid4()),
        processing,
    )
    assert store.finish_message.await_args.args[1] == "classification_uncertain"
