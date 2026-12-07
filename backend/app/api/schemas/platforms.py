"""HTTP-схемы площадок."""

from pydantic import BaseModel


class PlatformResponse(BaseModel):
    """Описывает площадку и поддерживаемые типы ссылок."""

    id: str
    name: str
    link_types: list[str]
