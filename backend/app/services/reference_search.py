"""Граница получения краткой публичной справки без отправки письма поисковику."""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class ReferenceAnswer:
    """Содержит краткий ответ или выдержки выдачи и фактически найденные ссылки.

    :ivar text: Текст ответа поисковой системы.
    :ivar sources: Источники данных.
    :ivar engine: Поисковая система.
    :ivar kind: Категория сообщения.
    """

    text: str
    sources: tuple[str, ...]
    engine: str
    kind: Literal["ai_summary", "search_snippets"]


class ReferenceSearch(Protocol):
    """Находит предварительную справку по публичным параметрам автомобиля."""

    async def search(self, query: str) -> ReferenceAnswer | None:
        """Возвращает найденный текст с источниками либо None при блокировке или отсутствии.

        :param query: Параметры запроса.
        :returns: Ответ со ссылкой на источник, если есть, иначе None.
        """
        ...
