import asyncio
import json
import smtplib
from dataclasses import replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.vehicle_request import MailKind
from app.mail import worker
from app.mail.store import ClaimedMail, MailStore
from app.providers.base import ProviderRequestRejected
from app.providers.codex_search import CodexSearchProvider
from app.services.mailbox import (
    Mailbox,
    MailSettings,
    parse_message,
)
from app.services.offer_progress import OfferStage
from app.services.offer_workflow import PreparedOffer
from support.mail import VALIDITY, incoming


@pytest.mark.asyncio
@pytest.mark.usefixtures("single_mail_request")
async def test_offer_reaches_forwarders_and_signature_without_quoting_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет текст в истории и реальных адресатов SMTP после сериализации ответа."""
    request = EmailMessage()
    request["From"] = "Заказы <orders@example.org>"
    request["To"] = "INBOX@example.org"
    request["Subject"] = "Fwd: Поиск автомобиля"
    request["Message-ID"] = "<request@example.org>"
    request["References"] = "<earlier@example.org>"
    request.set_content(
        "-------- Пересылаемое сообщение --------\n"
        "16.12.2026, 08:59, Менеджер (12345@example.org):\n"
        "Кому: Заказы (orders@example.org);\n"
        "-------- Пересылаемое сообщение --------\n"
        "От: Коллега <sales@example.org>\n"
        "Кому: Менеджер <12345@EXAMPLE.ORG>\n"
        "Прошу помочь с поиском автомобиля.\n\nОтдел продаж\nclient@example.org\n",
    )
    claim = ClaimedMail(parse_message(1, request.as_bytes()), VALIDITY, uuid4())
    store = Mock(spec=MailStore)
    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        AsyncMock(),
    )
    monkeypatch.setattr("app.mail.scenarios.classify.classify_mail", AsyncMock(return_value=MailKind.REQUEST))
    monkeypatch.setattr(
        "app.mail.scenarios.search.prepare_offer",
        AsyncMock(return_value=PreparedOffer(b"PDF", None)),
    )
    await worker.process_message(store, mailbox, claim, processing)

    _, raw, history_text, _ = store.queue_reply.await_args.args
    expected = "Направляем предварительное предложение во вложении."
    assert history_text.strip() == expected
    queued = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(raw)
    smtp = smtplib.SMTP()
    transport = Mock(return_value={})
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=smtp))
    monkeypatch.setattr(smtp, "login", Mock())
    monkeypatch.setattr(smtp, "ehlo_or_helo_if_needed", Mock())
    monkeypatch.setattr(smtp, "sendmail", transport)
    mailbox.send_prepared(queued)

    _, recipients, wire = transport.call_args.args[:3]
    assert sorted(recipients) == [
        "12345@example.org",
        "client@example.org",
        "orders@example.org",
        "sales@example.org",
    ]
    delivered = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(wire)
    assert delivered["To"] == "orders@example.org"
    assert "Bcc" not in delivered and "Cc" not in delivered
    assert delivered["In-Reply-To"] == request["Message-ID"]
    assert delivered["References"] == "<earlier@example.org> <request@example.org>"
    body = delivered.get_body(preferencelist=("plain",))
    assert body is not None and body.get_content().strip() == expected
    assert [part.get_content() for part in delivered.iter_attachments()] == [b"PDF"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize(
    ("timeout_first", "quoted"),
    [(False, False), (True, False), (False, True)],
)
async def test_mail_search_uses_subject_and_body(
    monkeypatch: pytest.MonkeyPatch,
    timeout_first: bool,
    quoted: bool,
) -> None:
    """Проверяет запуск поиска, когда марка и модель указаны в теме письма."""
    message = replace(
        incoming(11),
        subject="поиск Aston Martin DBX",
        text=(
            "> Добрый день! > Ищу новый или с небольшим пробегом. > Чёрный,\r\nс НДС.\r\n"
            if quoted else "Добрый день!\n\nНовый или небольшой пробег. НДС."
        ),
        references="",
    )
    claim = ClaimedMail(message, VALIDITY, uuid4())
    classifier = AsyncMock()
    answer = '{"kind": "request"}'
    classifier.complete.side_effect = [TimeoutError(), answer] if timeout_first else [answer]
    extractor = AsyncMock()
    extractor.complete.return_value = (
        '{"brand": "Aston Martin", "model": "DBX", "vat_required": true, '
        '"preferences": "Новый или небольшой пробег"}'
    )
    provider = Mock(search=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.offer_workflow.offer_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda _: provider)
    store = Mock(spec=MailStore)
    mailbox = Mock(spec=Mailbox)
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="auto_ru"),
        worker.OfferPricing(),
        classifier,
    )

    await worker.process_message(store, mailbox, claim, processing)

    extractor.complete.assert_awaited_once()
    prompt = extractor.complete.await_args.args[0][-1]["content"]
    assert message.subject in prompt
    expected = message.text.lstrip("> ").strip().replace("\r\n", "\n")
    assert json.loads(classifier.complete.await_args.args[0][-1]["content"])["body"] == expected
    assert expected in prompt
    filters: CarSearchFilters = provider.search.await_args_list[0].args[0]
    assert (filters.brand, filters.model) == ("Aston Martin", "DBX")
    assert filters.vat_required
    assert filters.preferences == "Новый или небольшой пробег"
    assert filters.search_request == prompt


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_latest_vehicle_replaces_quoted_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Длинная история не блокирует классификацию и не добавляет прежние условия в поиск."""
    question = "Есть ли Zeekr 8X Shadow в Москве, новый или БУ с небольшим пробегом?"
    message = replace(
        incoming(12),
        subject="RE: RE: RE: Fwd: RE: Zeekr 9x, 8x",
        text=(
            f"{question}\r\n\r\nFrom: Manager <manager@example.org>\r\nSent: Monday\r\n"
            "Subject: Re: Zeekr 9x, 8x\r\nНаправляем предварительное предложение во вложении.\r\n"
            "Только Хайпер, только 70 кВтч, с НДС, чёрный, от 500 л.с.\r\n" + "цитата " * 5000
        ),
    )
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    extractor = AsyncMock()
    extractor.complete.return_value = (
        '{"brand":"Zeekr","model":"8X","trim":"Shadow","city":"Москва"}'
    )
    provider = Mock(search=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.offer_workflow.offer_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda _: provider)
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="auto_ru"),
        worker.OfferPricing(),
        classifier,
    )
    await worker.process_message(
        Mock(spec=MailStore),
        Mock(spec=Mailbox),
        ClaimedMail(message, VALIDITY, uuid4()),
        processing,
    )

    assert json.loads(classifier.complete.await_args.args[0][-1]["content"])["body"] == question
    filters: CarSearchFilters = provider.search.await_args_list[0].args[0]
    assert (filters.model, filters.trim, filters.city) == ("8X", "Shadow", "Москва")
    assert not filters.vat_required and filters.color is None and filters.power_hp is None
    assert filters.search_request == extractor.complete.await_args.args[0][-1]["content"]
    assert filters.search_request.endswith(question)


async def test_classifier_deadlines_allow_manual_decision() -> None:
    """После двух тайм-аутов оператор может подтвердить заявку без автоматического ответа."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4())
    classifier = AsyncMock()
    classifier.complete.side_effect = [TimeoutError(), TimeoutError()]
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        classifier,
    )
    store = Mock(spec=MailStore)
    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)
    store.set_category.assert_awaited_once_with(claim, "uncertain")
    assert store.finish_message.await_args.args[1] == "classification_uncertain"
    store.queue_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_mail_stores_card_check_failures_from_both_search_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет число найденных ссылок и конкретный сбой каждой попытки."""
    auto_url = "https://auto.ru/cars/used/sale/bmw/x5/1234567890-abcdef12/"
    drom_url = "https://auto.drom.ru/bmw/x5/12345678.html"
    auto_urls = [auto_url, auto_url.replace("abcdef12", "abcdef13")]
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": urls}) for urls in (auto_urls, [drom_url])
    ]
    auto_ru = AsyncMock()
    drom = AsyncMock()

    async def stalled_card(_url: str) -> CarListing:
        """Имитирует загрузку, которая прерывается по общему времени проверки."""
        return await asyncio.Future[CarListing]()

    auto_ru.get_listing_by_url.side_effect = stalled_card
    drom.get_listing_by_url.side_effect = ProviderRequestRejected(
        "Закрытые детали запроса",
        status_code=404,
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto_ru, drom=drom)
    extractor = AsyncMock()
    extractor.complete.return_value = '{"brand": "BMW", "model": "X5"}'
    monkeypatch.setattr("app.providers.codex_search._DETAIL_TIMEOUT", 0.01)
    monkeypatch.setattr(
        "app.services.offer_workflow.offer_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda _: provider)
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind": "request"}'
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="codex"),
        worker.OfferPricing(),
        classifier,
    )
    store = Mock(spec=MailStore)
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4())

    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)

    store.finish_message.assert_awaited_once()
    assert store.finish_message.await_args.args == (claim, "failed_or_delivery_unknown")
    reason: str = store.finish_message.await_args.kwargs["processing_error"]
    assert reason.splitlines() == [
        "Первая попытка. Codex нашёл ссылки для сравнения (2). "
        "Попыток открыть карточки — 2, подтверждено — 0.",
        "• Авто.ру — превышено время проверки карточки (0.01 с). Карточек — 2.",
        "Повторная попытка. Codex нашёл ссылки для сравнения (1). "
        "Попыток открыть карточки — 1, подтверждено — 0.",
        "• Дром — площадка отклонила запрос карточки (HTTP 404). Карточек — 1.",
        "Сравнить цены и подготовить КП не получилось.",
    ]
    assert "Закрытые детали запроса" not in reason
    store.queue_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.usefixtures("single_mail_request")
async def test_search_deadline_keeps_only_prepared_offer(
    ready: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При истечении срока ставит в очередь только уже готовое КП."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4(), confirmed_request=True)
    processing = worker.MailProcessing(
        Settings(_env_file=None, offer_search_timeout_seconds=1),
        worker.OfferPricing(),
        AsyncMock(),
    )
    store = Mock(spec=MailStore)

    async def stalled(*args: object, **kwargs: object) -> None:
        """Моделирует зависший поиск."""
        if ready:
            remember = kwargs["on_prepared"]
            assert callable(remember)
            remember(PreparedOffer(b"expensive", None))
            report = kwargs["report_progress"]
            assert callable(report)
            await report(OfferStage.PREPARING_PHOTOS, None)
            await asyncio.sleep(1.05)
            await report(OfferStage.CREATING_PDF, None)
            remember(PreparedOffer(b"PDF", None))
            await report(OfferStage.LOADING_LISTINGS, None)
        await asyncio.Event().wait()

    monkeypatch.setattr("app.mail.scenarios.search.prepare_offer", stalled)
    mailbox = Mailbox(MailSettings("office@example.org", "test"))
    async with asyncio.timeout(3):
        await worker.process_message(store, mailbox, claim, processing)
    if ready:
        store.queue_reply.assert_awaited_once()
        assert store.queue_reply.await_args.args[3] == b"PDF"
        return
    assert "Превышено время" in store.finish_message.await_args.kwargs["processing_error"]
    store.queue_reply.assert_not_awaited()
