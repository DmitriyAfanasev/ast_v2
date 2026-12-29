"""Проверки срока запроса обратной связи."""

from datetime import UTC, date, datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from app.core.config import Settings
from app.domain.calls import WorkHours
from app.domain.followups import SAMARA, FollowupPolicy, reminder_due
from app.domain.mail_thread import EmailSearchRequest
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
    """Первое письмо возможно в выходной, второе учитывает дату реального первого и праздники."""

    def instant(value: str) -> datetime:
        """Передаёт воркеру UTC независимо от зоны ОС."""
        return datetime.fromisoformat("2026-12-" + value).replace(tzinfo=SAMARA).astimezone(UTC)

    hours = WorkHours(days_off=frozenset({date(2026, 12, 28)}))
    due = reminder_due(instant(sent), instant(first) if first else None, pause, hours)
    assert due == instant(f"{expected} 17:00")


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
    assert part.endswith(f"</blockquote>\n\nВ ответ на письмо от office@example.org · {stamp}")
    assert "Подошёл ли автомобиль?" not in part


def test_feedback_text_is_safe_for_telegram() -> None:
    """Передаёт полный ответ, экранируя HTML и ограничивая размер частей."""
    body = "<&" * 1200
    message = IncomingMail(1, "client@example.org", "<КП>", "<id>", body)
    parts = feedback_notification(message)
    assert all(len(part) < 4096 for part in parts)
    assert all(part.count("<blockquote>") == 1 and part.endswith("</blockquote>") for part in parts)
    assert "<КП>" not in parts[0]
    assert "".join(parts).count("&lt;&amp;") == 1200
