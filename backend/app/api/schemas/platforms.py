"""HTTP schemas for platforms."""

from pydantic import BaseModel


class PlatformResponse(BaseModel):
    id: str
    name: str
    link_types: list[str]
