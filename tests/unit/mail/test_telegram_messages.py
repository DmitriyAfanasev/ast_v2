import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from xml.etree import ElementTree

import httpx
import pytest
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.mail.followup_report import OfferEvents, ReportEvent, _pages
from app.mail.models import RESEND_UNCONFIRMED
from app.mail.reports import ReportRow, daily_report, notification
from pydantic import SecretStr
from support.telegram import NOW, PDF, URL


@pytest.mark.parametrize(
    ("link", "chat", "topic"),
    [
        ("https://t.me/test_team/1", "@test_team", None),
        ("https://t.me/test_team/1/95", "@test_team", None),
        ("https://t.me/test_team/7/13", "@test_team", 7),
        ("https://t.me/c/1234567890/7", "-1001234567890", 7),
    ],
)
async def test_bot_routes_topic_links(link: str, chat: str, topic: int | None) -> None:
    """Направляет отчёт в общую тему, а ручной поиск в тему из ссылки на сообщение."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Проверяет параметры адресата в запросе Bot API."""
        payload = json.loads(request.content)
        if request.url.path.endswith("/getChat"):
            assert payload == {"chat_id": chat}
            return httpx.Response(
                200,
                json={"ok": True, "result": {"type": "supergroup", "id": -1001234567890}},
            )
        assert payload["chat_id"] == "-1001234567890"
        if topic is None:
            assert "message_thread_id" not in payload
        else:
            assert payload["message_thread_id"] == topic
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await TelegramBot(client, SecretStr("fake")).send(link, "Тест")
    group = "test_team" if chat.startswith("@") else "c/1234567890"
    assert telegram_target(link).message_link(42) == f"https://t.me/{group}/{topic or 1}/42"


@pytest.mark.parametrize("kind", ["private", "channel", None])
async def test_bot_blocks_non_group_destinations(kind: str | None) -> None:
    """Блокирует текст и PDF, если Telegram не подтвердил группу сотрудников."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Разрешает только проверку адресата без отправки данных заявки."""
        assert request.url.path.endswith("/getChat")
        assert json.loads(request.content) == {"chat_id": "@test_team"}
        result = {"type": kind, "id": 123 if kind == "private" else -123}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bot = TelegramBot(client, SecretStr("fake"))
        for attachment in (None, PDF):
            with pytest.raises(TelegramUnavailable):
                await bot.send("@test_team", "Заявка", pdf=attachment)


def test_followup_sections_keep_each_offer_once() -> None:
    """Замена входит в ответы, а заявка видна только в одном разделе с полной историей."""
    earlier = NOW - timedelta(hours=1)
    sent = ReportEvent(earlier, "КП отправлено")
    open_offer = ReportEvent(earlier, "Открыта без решения")
    reminder = ReportEvent(NOW, "Напоминание отправлено")
    answer = ReportEvent(NOW, "Получен ответ")
    replacement = ReportEvent(NOW, "Запрошена замена")
    error = ReportEvent(NOW, "Ошибка", "Проверить адрес")
    groups = [
        OfferEvents("7/1", "BMW X3", None, [sent, answer]),
        OfferEvents("7/2", "Camry", URL, [sent, answer, replacement]),
        OfferEvents("7/3", "RAV4", None, [open_offer, reminder]),
        OfferEvents("7/4", "X5", None, [open_offer, error]),
    ]
    (page,) = _pages(groups, NOW)
    assert "Ответы — <b>2</b>" in page and "Запросы замены — <b>1</b>" in page
    assert page.count("Заявка #") == 4 and page.count("КП отправлено</p>") == 2
    assert page.index("🔴") < page.index("#7/4") < page.index("🟠") < page.index("#7/2")
    assert page.index("#7/2") < page.index("🟡") < page.index("#7/3") < page.index("🟢")
    assert page.index("🟢") < page.index("#7/1") and "🔵" not in page
    assert "Проверить адрес" in page and "Напоминание отправлено" in page
    assert "a=1&amp;b=2" in page


def test_followup_sections_continue_without_split_offers() -> None:
    """Перенос сохраняет заголовок раздела, ссылку и время на странице самой заявки."""
    groups = [
        OfferEvents(
            f"7/{uid}",
            "BMW X3",
            f"https://t.me/team/1/{uid}",
            [ReportEvent(NOW, "Напоминание отправлено")],
        )
        for uid in range(60)
    ]
    pages = _pages(groups, NOW)
    assert len(pages) > 1
    assert "".join(pages).count("Напоминания — <b>60</b>") == 1
    for page in pages:
        assert len(page.encode("utf-16-le")) <= 8000 and "🔵" in page
        assert page.count("Заявка #") == page.count("17:00 · Напоминание отправлено") > 0
    for group in groups:
        assert sum(f'href="{group.link}"' in page for page in pages) == 1


def test_report_preserves_rows_and_escapes_untrusted_text() -> None:
    """Длинная сводка сохраняет каждую заявку, не пропускает разметку и чужие ссылки."""
    rows = [
        ReportRow(
            i,
            "<b>Тема</b>",
            "sent" if i <= 80 else "no_offer",
            listing_url="https://external.example.org",
            received_at=NOW - timedelta(minutes=i),
        )
        for i in range(1, 150)
    ]
    pages = daily_report(rows, NOW)
    assert len(pages) > 1
    assert all(len(page.encode("utf-16-le")) <= 8192 for page in pages)
    assert all(page.count("<table") == page.count("</table>") for page in pages)
    header = "<th>Авто</th><th>Город</th><th>Цена</th><th>Цена в КП</th><th>Статус</th>"
    assert all(header in page for page in pages)
    text = "\n".join(pages)
    assert text.count("&lt;b&gt;Тема&lt;/b&gt;") == len(rows)
    assert "№" not in text
    assert "external.example.org" not in text
    assert text.count("<td>Нет вариантов</td>") == 69
    assert text.count("<td>Отправлено</td>") == 80
    assert text.count("<tr><td>") == len(rows)
    legacy = ReportRow(150, "Старое КП", "sent", received_at=NOW)
    current = ReportRow(151, "Новое КП", "sent", price_rub=Decimal(5000000), received_at=NOW)
    assert "Сумма отправленных КП" not in daily_report([legacy, current], NOW)[0]


def test_report_keeps_search_conditions_out_of_vehicle_names() -> None:
    """Различает отсутствие вариантов, ошибку поиска и неподтверждённую отправку."""
    rows = [
        ReportRow(
            1,
            "Toyota Land Cruiser 300",
            "no_offer",
            received_at=NOW,
            search_summary="Год выпуска — от 2024 • Пробег — до 10 000 км",
        ),
        ReportRow(
            2,
            "Запрос КП",
            "failed_or_delivery_unknown",
            received_at=NOW,
            search_summary="Поиск по запросу «Audi Q7»\n• Год выпуска — от 2023",
        ),
        ReportRow(
            3,
            "Запрос КП",
            "failed_or_delivery_unknown",
            vehicle="Mercedes-Benz GLE",
            listing_city="Самара",
            listing_price_rub=Decimal(8500000),
            price_rub=Decimal(8700000),
            received_at=NOW,
        ),
    ]
    rows.extend(
        [
            ReportRow(4, "Отмена сегодня", "cancelled", received_at=NOW),
            ReportRow(5, "Отмена вчера", "cancelled", received_at=NOW - timedelta(days=1)),
        ],
    )
    (report,) = daily_report(rows, NOW)
    assert "Заявок <b>3</b>" in report
    assert "Отмена" not in report
    assert "Год выпуска" not in report
    toyota, audi, mercedes = report.split("<tr><td>")[1:]
    assert "Toyota Land Cruiser 300" in toyota and "<td>Нет вариантов</td>" in toyota
    assert "Audi Q7" in audi and "<td>Ошибка</td>" in audi
    assert "Mercedes-Benz GLE" in mercedes and "<td>Нет подтверждения</td>" in mercedes
    assert "Самара" in report and "8 500 000 ₽" in report and "8 700 000 ₽" in report


def test_unconfirmed_resend_shows_created_offer_without_delivery_claim() -> None:
    """Скрывает предупреждение о повторе, сохраняя данные КП и другие ошибки доставки."""
    row = ReportRow(
        4,
        "Подбор Mercedes-Benz GLE",
        "delivery_unknown",
        vehicle="Mercedes-Benz GLE, 2024",
        listing_city="Самара",
        listing_price_rub=Decimal(8500000),
        price_rub=Decimal(8700000),
    )
    (text,) = notification(row, reason=RESEND_UNCONFIRMED)
    assert text.splitlines()[0] == "<b>КП создано</b>"
    assert RESEND_UNCONFIRMED not in text and "Отправлено на" not in text
    assert "8 500 000 ₽" in text and "8 700 000 ₽" in text and "Самара" in text
    partial = "SMTP принял письмо для части адресатов. Проверьте вручную."
    assert partial in notification(row, reason=partial)[0]


def test_sent_notice_keeps_partial_search_failure_private_recipients() -> None:
    """Сбой площадки виден при готовом КП, адреса получателей в группу не попадают."""
    row = ReportRow(
        12,
        "Подбор BMW",
        "sent",
        "BMW X5, 2025",
        Decimal("4923000.80"),
        URL,
        search_providers={"avito": "failed", "drom": "done"},
    )
    recipients = tuple(f"office{i}@example.org" for i in range(200))
    pages = notification(row, recipients=recipients, with_pdf=True)
    caption = "".join(ElementTree.fromstring(f"<root>{pages[0]}</root>").itertext())
    assert len(caption.encode("utf-16-le")) <= 2048
    text = "\n".join(pages)
    assert "4 923 001 ₽" in text and "BMW X5, 2025" in text
    assert "Подбор BMW" in text and "№" not in text
    assert "avito" in text and "drom" not in text
    assert "Отправлено на" not in text and "example.org" not in text
    assert len(pages) == 1


def test_search_parameters_only_for_unsent_offers() -> None:
    """Убирает фильтры из отправленного КП и сохраняет их для ручного поиска."""
    row = ReportRow(
        1,
        "Подбор автомобиля",
        "sent",
        vehicle="BMW X5",
        search_summary="Поиск по запросу «BMW X5» • Год выпуска — от 2023 • Цвет — чёрный",
    )
    (text,) = notification(row, recipients=("client@example.org",))
    assert "<b>Обращение</b>\nПодбор автомобиля" in text
    assert "Параметры поиска" not in text and "Год выпуска" not in text
    (failed,) = notification(replace(row, status="failed"))
    assert "<b>Параметры поиска</b>\nПоиск по запросу «BMW X5»\n• Год" in failed
    assert "\n\n<b>Предложение</b>\n" in text
    assert "Отправлено на" not in text and "client@example.org" not in text
