"""Даты публикации и приоритет 30 дней, не зависящие от времени загрузки и обновления."""

import re
from datetime import UTC, datetime, timedelta

RECENT_DAYS = 30
MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}


def parse_publication_date(
    value: str | datetime | None,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """Разбирает указанную источником дату публикации, сохраняя известную точность.

    Дата без времени получает полночь UTC; нераспознанное или противоречивое
    значение даёт ``None``, а не подставленное текущее время.

    :param value: Исходное значение для проверки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Дата и время с часовым поясом, если есть, иначе None.
    """
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else None
    if not isinstance(value, str) or not value.strip():
        return None
    now = (now or datetime.now(UTC)).astimezone(UTC)
    text = " ".join(value.strip().casefold().split())
    try:
        iso = datetime.fromisoformat(text.replace("z", "+00:00"))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return iso.replace(tzinfo=UTC)
        if iso.tzinfo is not None:
            return iso.astimezone(UTC)
    except ValueError:
        pass
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if re.fullmatch(r"сегодня(?: в \d{1,2}:\d{2})?", text):
        return day
    if re.fullmatch(r"вчера(?: в \d{1,2}:\d{2})?", text):
        return day - timedelta(days=1)
    relative = re.fullmatch(r"(\d+)\s+(минут\w*|час\w*|дн\w*|день|дня) назад", text)
    if relative:
        count = int(relative[1])
        unit = relative[2]
        if count > 36500:
            return None
        seconds = 60 if unit.startswith("минут") else 3600 if unit.startswith("час") else 86400
        return now - timedelta(seconds=count * seconds)
    numeric = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    named = re.fullmatch(r"(\d{1,2}) (" + "|".join(MONTHS) + r")(?: (\d{4}))?", text)
    try:
        if numeric:
            return datetime(int(numeric[3]), int(numeric[2]), int(numeric[1]), tzinfo=UTC)
        if named:
            year = int(named[3]) if named[3] else now.year
            result = datetime(year, MONTHS[named[2]], int(named[1]), tzinfo=UTC)
            if not named[3] and result > now:
                result = result.replace(year=year - 1)
            return result
    except ValueError:
        pass
    return None


def publication_date_iso(
    value: str | datetime | None,
    *,
    now: datetime | None = None,
) -> str | None:
    """Возвращает дату публикации в ISO 8601 или ``None``, если её не удалось разобрать.

    :param value: Исходное значение для проверки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Дата публикации в формате ISO, если есть, иначе None.
    """
    published = parse_publication_date(value, now=now)
    return published.isoformat() if published is not None else None


def is_recent_publication(
    value: str | datetime | None,
    days: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Проверяет подтверждённую дату публикации за указанное число дней.

    :param value: Исходное значение для проверки.
    :param days: Количество дней.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: True, если дата попадает в допустимый период.
    """
    now = now or datetime.now(UTC)
    published = parse_publication_date(value, now=now)
    return published is not None and now - timedelta(days=days) <= published <= now


def publication_bucket(value: str | datetime | None, *, now: datetime | None = None) -> str:
    """Относит публикацию к ``recent`` (не старше 30 дней), ``older`` или ``unknown``.

    :param value: Исходное значение для проверки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Группа по давности публикации.
    """
    now = now or datetime.now(UTC)
    published = parse_publication_date(value, now=now)
    if published is None or published > now:
        return "unknown"
    return "recent" if published >= now - timedelta(days=RECENT_DAYS) else "older"


def publication_sort_key(
    value: str | datetime | None,
    *,
    now: datetime | None = None,
) -> tuple[int, float]:
    """Строит ключ сортировки: свежие раньше старых, неизвестные в конце.

    :param value: Исходное значение для проверки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Ключ сортировки по времени публикации.
    """
    now = now or datetime.now(UTC)
    published = parse_publication_date(value, now=now)
    bucket = publication_bucket(published, now=now)
    if bucket == "unknown":
        return 2, 0
    assert published is not None
    return (0 if bucket == "recent" else 1), -published.timestamp()
