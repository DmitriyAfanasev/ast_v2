"""Проверки срока запроса обратной связи."""

from datetime import UTC, datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from app.mail.feedback import feedback_due_at
from app.mail.store import feedback_notification
from app.services.mailbox import IncomingMail, parse_message


@pytest.mark.parametrize(
    ("hour", "minute", "expected_hour", "expected_minute"),
    [(10, 0, 16, 30), (15, 30, 16, 30), (16, 25, 17, 25)],
)
def test_feedback_due_after_offer(
    hour: int,
    minute: int,
    expected_hour: int,
    expected_minute: int,
) -> None:
    """Учитывает самарское время и час ожидания после отправки КП."""
    sent = datetime(2026, 12, 25, hour, minute, tzinfo=ZoneInfo("Europe/Samara"))
    assert feedback_due_at(sent.astimezone(UTC)) == sent.replace(
        hour=expected_hour,
        minute=expected_minute,
    )


def test_feedback_due_rejects_naive_time() -> None:
    """Не интерпретирует дату без часового пояса как местное время сервера."""
    with pytest.raises(ValueError):
        feedback_due_at(datetime(2026, 12, 25, 10))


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
