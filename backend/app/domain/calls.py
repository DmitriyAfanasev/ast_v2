"""Рабочее время и действия сотрудников по задачам на звонок."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class WorkHours:
    """Рабочая неделя с понедельника по пятницу с исключениями по датам."""

    start: time = time(9)
    end: time = time(18)
    zone: ZoneInfo = ZoneInfo("Europe/Samara")
    days_off: frozenset[date] = frozenset()
    working_days: frozenset[date] = frozenset()

    def __post_init__(self) -> None:
        """Проверяет границы смены и отсутствие противоречий в календаре."""
        if self.start.tzinfo or self.end.tzinfo or self.start >= self.end:
            raise ValueError("Укажите местное время начала и конца смены в пределах дня")
        if self.days_off & self.working_days:
            raise ValueError("Дата одновременно указана рабочей и выходной")

    def is_workday(self, day: date) -> bool:
        """Учитывает явно перенесённые рабочие и выходные дни."""
        return day in self.working_days or (day.weekday() < 5 and day not in self.days_off)

    def due(self, sent_at: datetime) -> datetime:
        """Отсчитывает два рабочих часа, перенося остаток на следующую смену."""
        if sent_at.utcoffset() is None:
            raise ValueError("Время отправки КП должно содержать часовой пояс")
        current = sent_at.astimezone(self.zone)
        day = current.date()
        left = timedelta(hours=2)
        while True:
            if self.is_workday(day):
                start = max(current, datetime.combine(day, self.start, self.zone))
                end = datetime.combine(day, self.end, self.zone)
                if start + left <= end:
                    return start + left
                if end > start:
                    left -= end - start
            day += timedelta(days=1)


class CallTask(Protocol):
    """Поля задачи, изменяемые при нажатии кнопки сотрудником."""

    state: str
    assignee_telegram_id: int | None
    assignee_name: str | None
    assigned_at: datetime | None
    updated_at: datetime
    due_at: datetime
    call_dirty: bool
    call_message_id: int | None


def apply_action(
    task: CallTask,
    action: str,
    user_id: int,
    name: str,
    now: datetime,
    hours: WorkHours,
) -> str:
    """Закрепляет заявку за первым сотрудником и защищает действия от повторных нажатий."""
    if task.state in ("cancelled", "called"):
        return "Задача уже закрыта."
    if action != "claim" and task.state != "call_open":
        return "Задача уже недоступна."
    if task.assignee_telegram_id not in (None, user_id):
        return f"Заявка уже в работе: {task.assignee_name}."[:190]
    if task.assignee_telegram_id is None:
        task.assignee_telegram_id = user_id
        task.assignee_name = name
        task.assigned_at = now
    elif action == "claim":
        return "Вы уже взяли эту заявку в работу."
    task.call_dirty = task.call_message_id is not None
    task.updated_at = now
    if action == "called":
        task.state = "called"
        return "Звонок отмечен."
    if action == "postpone":
        task.state = "call_pending"
        task.due_at = hours.due(now)
        return f"Звонок перенесён на {task.due_at:%d.%m в %H:%M}."
    return "Заявка закреплена за вами."
