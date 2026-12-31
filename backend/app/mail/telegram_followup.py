"""Строки сопровождения под исходным КП и краткая история для кнопки Telegram."""

from dataclasses import dataclass
from datetime import datetime

from app.domain.followups import SAMARA
from app.mail.models import FollowupHistory, FollowupStatus

_STOP_LABELS = {
    "closed": "Заявка закрыта",
    "declined": "Получен отказ",
    "agreed": "Согласован срок",
    "bounce": "Письмо не доставлено",
    "foreign": "Ответ с другого адреса",
    "review": "Требуется проверка",
}


def _stamp(value: datetime) -> str:
    """Приводит время события к часовому поясу сопровождения.

    :param value: Исходное значение для проверки.
    :returns: Время для отображения.
    """
    return value.astimezone(SAMARA).strftime("%d.%m %H:%M")


@dataclass(frozen=True)
class OfferProgress:
    """Описывает подтверждённые касания и текущий план без персональных данных.

    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar sent: Время отправки письма.
    :ivar history: История заявок.
    """

    uid: int
    sent: datetime
    history: FollowupHistory

    def labels(self) -> tuple[str, ...]:
        """Оставляет под КП только результат или проблему, без кнопок напоминаний.

        :returns: Варианты для сопоставления.
        """
        data = self.history
        labels = []
        if at := data["replacement_at"]:
            labels.append(f"Запрошена замена · {_stamp(at)}")
        elif at := data["answer_at"]:
            labels.append(f"Ответ получен · {_stamp(at)}")
        elif data["status"] == FollowupStatus.CORRECTION:
            labels.append("Исправить КП · отправка остановлена")
        elif reason := data["stop_reason"]:
            labels.append(_STOP_LABELS.get(reason, "Напоминания остановлены"))
        elif data["status"] == FollowupStatus.ERROR:
            labels.append(data["error"] or "Проверьте сопровождение")
        return tuple(labels)

    def popup(self) -> str:
        """Укладывает детали заявки в 200 символов ответа на нажатие.

        :returns: Текст всплывающего сообщения.
        """
        lines = [f"Заявка №{self.uid} · Самара", f"КП отправлено · {_stamp(self.sent)}"]
        lines.extend(self.labels())
        return "\n".join(lines)[:200]
