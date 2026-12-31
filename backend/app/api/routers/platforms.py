"""Список поддерживаемых площадок."""

from fastapi import APIRouter

from app.api.schemas.platforms import PlatformResponse

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


@router.get("", response_model=list[PlatformResponse])
async def platforms() -> list[PlatformResponse]:
    """Возвращает доступные площадки и поддерживаемые ими типы ссылок.\f

    :returns: Доступные площадки.
    """
    return [
        PlatformResponse(
            id="auto_ru",
            name="Auto.ru",
            link_types=["cars/used/sale", "cars/new/group"],
        ),
        PlatformResponse(
            id="drom",
            name="Drom",
            link_types=["легковые автомобили: страница объявления .html"],
        ),
        PlatformResponse(
            id="avito",
            name="Авито",
            link_types=["<город>/avtomobili/<название>_<id>"],
        ),
    ]
