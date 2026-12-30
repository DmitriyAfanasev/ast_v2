"""Проверки срока запроса обратной связи."""

from datetime import UTC, date, datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from app.core.config import Settings
from app.domain.calls import WorkHours
from app.domain.followups import SAMARA, FollowupPolicy, reminder_due
from app.domain.mail_thread import EmailSearchRequest
from app.mail.call_list import CallItem, call_page
from app.mail.store import feedback_notification
from app.services.mailbox import IncomingMail, parse_message


@pytest.mark.parametrize(
    ("sent", "first", "pause", "expected"),
    [
        ("25 17:00", None, False, 25),
        ("25 17:01", None, False, 26),
        ("25 14:30", "25 17:01", False, 29),
        ("29 14:30", "29 17:10", True, 31),
        ("24 14:30", "25 17:10", True, 29),
    ],
)
def test_samara_schedule(
    sent: str,
    first: str | None,
    pause: bool,
    expected: int,
) -> None:
    """Письмо возможно в выходной, список учитывает дату фактической отправки и праздники."""

    def instant(value: str) -> datetime:
        """Передаёт воркеру UTC независимо от зоны ОС."""
        return datetime.fromisoformat("2026-12-" + value).replace(tzinfo=SAMARA).astimezone(UTC)

    hours = WorkHours(days_off=frozenset({date(2026, 12, 28)}))
    due = reminder_due(instant(sent), instant(first) if first else None, pause, hours)
    assert due == instant(f"{expected} 09:00" if first else f"{expected} 17:00")


def test_followup_recipient_scope() -> None:
    """Запуск по умолчанию закрыт, контрольный адрес не подменяет исходного получателя."""
    start = date(2026, 12, 25)
    target = "buyer@example.org"
    address = "leasing@example.org"
    assert not FollowupPolicy().enabled(address)
    live = Settings.model_construct(
        mail_address=address.upper(),
        mail_followups_from=start,
        mail_followups_mode="live",
    ).followups
    assert live.accepts(address, target, "Camry", "")
    assert not live.accepts("other@example.org", target, "Camry", "")
    assert not live.accepts(address, target, "Тестовое письмо", "")
    assert not live.accepts(address, "no-reply@example.org", "КП", "")
    assert not FollowupPolicy(address, "control", start).enabled(address)
    control = FollowupPolicy(address, "control", start, target)
    assert not control.accepts(address, "client@example.org", "КП", "")


def test_delivery_failure_links_original_message() -> None:
    """Отчёт без References связывается по вложенным заголовкам исходящего письма."""
    original = EmailMessage()
    original["Message-ID"] = "<offer@example.org>"
    original.set_content("КП")
    failure = EmailMessage()
    failure["From"] = "mailer-daemon@example.org"
    failure["Message-ID"] = "<bounce@example.org>"
    failure.set_content("Delivery failed")
    failure.add_attachment(original)
    parsed = parse_message(2, failure.as_bytes())
    assert parsed.delivery_failure and "<offer@example.org>" in parsed.references


@pytest.mark.parametrize(
    ("sent", "due"),
    [
        ("25 08:00", "25 11:00"),
        ("25 10:30", "25 12:30"),
        ("25 16:00", "25 18:00"),
        ("25 17:30", "29 10:30"),
        ("26 12:00", "29 11:00"),
    ],
)
def test_feedback_due_after_offer(sent: str, due: str) -> None:
    """Считает только рабочие часы, пропускает выходные и дополнительный праздник."""
    hours = WorkHours(days_off=frozenset({date(2026, 12, 28)}))

    def local(value: str) -> datetime:
        """Интерпретирует день и время в часовом поясе сотрудника."""
        return datetime.fromisoformat("2026-12-" + value).replace(tzinfo=ZoneInfo("Europe/Samara"))

    assert hours.due(local(sent).astimezone(UTC)) == local(due)


def test_feedback_due_rejects_naive_time() -> None:
    """Не интерпретирует дату без часового пояса как местное время сервера."""
    with pytest.raises(ValueError):
        WorkHours().due(datetime(2026, 12, 25, 10))


def test_feedback_reads_in_reply_to_without_references() -> None:
    """Связывает ответ почтового клиента, который не отправляет References."""
    message = EmailMessage()
    message["From"] = "client@example.org"
    message["Message-ID"] = "<answer@example.org>"
    message["In-Reply-To"] = "<followup@example.org>"
    message.set_content("Спасибо")
    assert "<followup@example.org>" in parse_message(1, message.as_bytes()).references.split()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "Отправлено из мобильной Почты Mail\n--- Пересылаемое сообщение ---\n"
            "От: Иван <manager@example.org>\nКому: staff@example.org\nТема: КП\n"
            "Контакты клиента buyer@example.org",
            "manager@example.org",
        ),
        (
            "> From: Ivan\n> <\n> manager@example.org\n> >\n> Sent: Monday\n> To: copy@example.org",
            "manager@example.org",
        ),
        ("От: Иван\nКому: staff@example.org\nТема: КП\nbuyer@example.org", None),
        (
            "Почта Mail --- Пересылаемое сообщение --- От: Иван < manager@example.org > "
            "Кому: staff@example.org Дата: сегодня Тема: КП",
            "manager@example.org",
        ),
        ("--- Пересылаемое сообщение --- От: Иван Кому: staff@example.org", None),
        ("От: a@example.org, b@example.org\nКому: staff@example.org", None),
        ("Напишите на buyer@example.org\nПодпись: staff@example.org", None),
    ],
)
def test_forwarded_manager(body: str, expected: str | None) -> None:
    """Выделяет только однозначный адрес отправителя пересылки, включая разрывы HTML."""
    assert EmailSearchRequest("Fwd: КП", body).manager_email() == expected


def test_feedback_quotes_only_customer_reply() -> None:
    """Отделяет подпись Gmail от ответа и не публикует переписку под ней."""
    reply = "Не подходит, подберите другой вариант с полным приводом"
    stamp = "вт, 29 дек. 2026 г. в 13:36"
    body = f"{reply}\r\n\r\n{stamp}, <office@example.org>:\r\n\r\n> Подошёл ли автомобиль?"
    message = IncomingMail(1, "client@example.org", "Re: Fwd: КП", "<id>", body)

    [part] = feedback_notification(message, "manager@example.org")

    assert part.startswith("Получили обратную связь по обращению.\n\n<b>Тема: Re: Fwd: КП</b>\n")
    assert f"<blockquote>{reply}</blockquote>" in part
    assert "Лизинг-менеджер · <b>manager@example.org</b>" in part
    assert part.endswith("</blockquote>") and "office@example.org" not in part
    assert "Подошёл ли автомобиль?" not in part


@pytest.mark.parametrize(
    ("signature", "expected"),
    [
        ("Менеджер · моб: +7 927\n108 51\n90 · тел: +7 842 422 17 58", "+7 927 108-51-90"),
        ("Телефон клиента: 8 927 108 51 90", None),
        ("Моб. 8 927 108 51 90\nТел. 8 927 108 51 91", None),
        ("From: other@example.org\nTel: 89271085190", None),
        ("Тел. 8 927 108 51 90\n--- Пересылаемое сообщение ---\nТел. 89271085191", "+7 927 108-51-90"),
    ],
)
def test_call_contact_scope(signature: str, expected: str | None) -> None:
    """Не выдаёт телефон переславшего, клиента или другого участника за контакт менеджера."""
    request = EmailSearchRequest(
        "Fwd: КП",
        "Моб. 89995551111\n--- Пересылаемое сообщение ---\nОт: Иван <manager@example.org>\n"
        f"Кому: staff@example.org\nТема: КП\nИщу Camry\n{signature}",
    )
    assert request.manager_phone("manager@example.org") == expected
    assert request.manager_phone("staff@example.org") is None


def test_feedback_text_is_safe_for_telegram() -> None:
    """Передаёт полный ответ, экранируя HTML и ограничивая размер частей."""
    body = "<&" * 1200
    message = IncomingMail(1, "client@example.org", "<КП>", "<id>", body)
    parts = feedback_notification(message)
    assert all(len(part) < 4096 for part in parts)
    assert all(part.count("<blockquote>") == 1 and part.endswith("</blockquote>") for part in parts)
    assert "<КП>" not in parts[0]
    assert "".join(parts).count("&lt;&amp;") == 1200


def test_call_list_without_ambiguous_numbers() -> None:
    """Группирует заявки по почте, при конфликте телефонов сохраняет только адрес и ссылки."""
    now = datetime(2026, 12, 28, 9, tzinfo=SAMARA)
    items = [
        CallItem("a", 1, "X3", "m@example.org", "+7 999 123-45-67", now, "https://t.me/team/1"),
        CallItem("b", 2, "A & B", "m@example.org", "+7 999 987-65-43", now, None),
        CallItem("c", 3, "Camry", "other@example.org", None, now, None),
    ]
    page = call_page(items, now)
    assert page and page.requests == ("a", "b", "c")
    assert page.text.count("m@example.org") == 1 and "other@example.org" in page.text
    assert "+7" not in page.text and "A &amp; B" in page.text
    assert "https://t.me/team/1" in page.text and "№3 · Camry" in page.text
    assert "КП без ответа — <b>3</b> · Менеджеров — <b>2</b>" in page.text
    assert page.text.count("<blockquote>") == 2
    assert "№3 · Camry\n<i>Напомнили 28.12 в 09:00</i>" in page.text


def test_call_list_continuation_keeps_contact_and_complete_offers() -> None:
    """Сохраняет контакт и целые ссылки на каждой странице без потери и повторов заявок."""
    now = datetime(2026, 12, 28, 9, tzinfo=SAMARA)
    pending = [
        CallItem(
            str(uid), uid, "🚗 BMW X3 & X5", "m@example.org", "+7 000 000-14-25",
            now, f"https://t.me/team/{uid}",
        )
        for uid in range(1, 61)
    ]
    while pending:
        page = call_page(pending, now)
        assert page and page.requests and len(page.requests) < 60
        assert len(page.text.encode("utf-16-le")) <= 8192
        assert page.requests == tuple(item.request_id for item in pending[:len(page.requests)])
        assert page.text.count("+7 000 000-14-25") == 1
        assert page.text.endswith("</blockquote>")
        assert page.text.count("</a>") == len(page.requests)
        assert f"КП без ответа — <b>{len(page.requests)}</b> · Менеджеров — <b>1</b>" in page.text
        pending = pending[len(page.requests):]
