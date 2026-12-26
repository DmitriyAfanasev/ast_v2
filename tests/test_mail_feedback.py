"""Проверки срока запроса обратной связи."""

from datetime import UTC, date, datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from app.domain.calls import WorkHours
from app.mail.store import feedback_notification
from app.services.mailbox import IncomingMail, parse_message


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


def test_feedback_text_is_safe_for_telegram() -> None:
    """Передаёт полный ответ, экранируя HTML и ограничивая размер частей."""
    body = "<&" * 1200
    message = IncomingMail(1, "client@example.org", "<КП>", "<id>", body)
    parts = feedback_notification(message)
    assert all(len(part) < 4096 for part in parts)
    assert "<КП>" not in parts[0]
    assert "".join(parts).count("&lt;&amp;") == 1200
