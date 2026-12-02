"""Список поддерживаемых площадок."""

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


class PlatformResponse(BaseModel):
    id: str
    name: str
    link_types: list[str]


@router.get("", response_model=list[PlatformResponse])
async def platforms():
    return [
        {"id": "auto_ru", "name": "Auto.ru", "link_types": ["cars/used/sale", "cars/new/group"]},
        {
            "id": "drom",
            "name": "Drom",
            "link_types": ["легковые автомобили: страница объявления .html"],
        },
    ]
