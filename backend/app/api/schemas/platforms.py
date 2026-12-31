"""HTTP-схемы площадок."""

from pydantic import BaseModel


class PlatformResponse(BaseModel):
    """Описывает площадку и поддерживаемые типы ссылок.

    :ivar id: Идентификатор записи.
    :ivar name: Имя для поиска или отображения.
    :ivar link_types: Допустимые типы ссылок.
    """

    id: str
    name: str
    link_types: list[str]
