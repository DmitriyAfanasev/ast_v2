import os

from app.services.mailbox import (
    IncomingMail,
)

DB = os.getenv("TEST_MAIL_DATABASE_URL")


VALIDITY = 7


def incoming(
    uid: int, *, message_id: str | None = None, sender: str = "customer@example.org"
) -> IncomingMail:
    """Создаёт входящее письмо с заданным номером и отправителем."""
    return IncomingMail(
        uid,
        sender,
        "КП на автомобиль",
        message_id or f"<mail-{uid}@example.org>",
        "Письмо",
        references="<earlier@example.org>",
    )
