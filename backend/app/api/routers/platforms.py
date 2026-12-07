"""Список поддерживаемых площадок."""

from fastapi import APIRouter

from app.api.schemas.platforms import PlatformResponse

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


@router.get("", response_model=list[PlatformResponse])
async def platforms() -> list[dict[str, object]]:
    """Возвращает доступные площадки и поддерживаемые ими типы ссылок."""
    return [
        {"id": "auto_ru", "name": "Auto.ru", "link_types": ["cars/used/sale", "cars/new/group"]},
        {
            "id": "drom",
            "name": "Drom",
            "link_types": ["легковые автомобили: страница объявления .html"],
        },
    ]
