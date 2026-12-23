"""Закрытый каталог актуальных подборок."""

import asyncio
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Path, Response, status

from app.accounts.models import SessionUser
from app.api.dependencies import current_user, require_admin, require_permission, same_origin
from app.ready.market import MarketEstimate
from app.ready.overview import Catalog, CollectionRequest, Offer, Overview, PublicOffer
from app.ready.preview import without_listing_links

router = APIRouter(
    prefix="/api/ready-offers",
    tags=["ready-offers"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_permission("ready.offers.read"))],
)


@router.get("")
async def offers(
    response: Response,
    catalog: FromDishka[Catalog],
    user: Annotated[SessionUser, Depends(current_user)],
) -> list[Offer] | list[PublicOffer]:
    """Возвращает ссылки на объявления только администраторам каталога."""
    response.headers["Cache-Control"] = "private, no-store"
    items = await catalog.current()
    if "admin" in user["roles"]:
        return items
    return [item.public() for item in items]


@router.get("/market")
async def market(response: Response, catalog: FromDishka[Catalog]) -> list[MarketEstimate]:
    """Возвращает сравнение цен актуальных КП с выборкой своего выпуска."""
    response.headers["Cache-Control"] = "private, no-store"
    return await catalog.market()


@router.get("/overview")
async def overview(
    response: Response,
    catalog: FromDishka[Catalog],
    user: Annotated[SessionUser, Depends(current_user)],
) -> Overview:
    """Возвращает срез спроса и состояния фоновых подборок."""
    response.headers["Cache-Control"] = "private, no-store"
    data = await catalog.overview()
    return data if "admin" in user["roles"] else data.public()


@router.post(
    "/run",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin), Depends(require_admin)],
)
async def collect_now(catalog: FromDishka[Catalog]) -> CollectionRequest:
    """Запрашивает внеплановый сбор по активным профилям без изменения расписания."""
    queued = await catalog.enqueue()
    if not queued:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Сбор недоступен. Проверьте очередь и источники или подождите пять минут.",
        )
    return CollectionRequest(queued=queued)


@router.post(
    "/{profile}/recheck",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin), Depends(require_admin)],
)
async def recheck(
    profile: Annotated[str, Path(pattern="^[0-9a-f]{24}$")],
    catalog: FromDishka[Catalog],
) -> Response:
    """Ставит однократное обновление по запросу администратора."""
    if not await catalog.request_check(profile):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Обновление недоступно. Проверьте источники и очередь или подождите пять минут.",
        )
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.get("/{run}/{position}/cover", response_class=Response)
async def cover(
    run: Annotated[int, Path(gt=0, le=9223372036854775807)],
    position: Annotated[int, Path(ge=1, le=3)],
    catalog: FromDishka[Catalog],
) -> Response:
    """Отдаёт фотографию с обложки актуального КП без обращения к площадке."""
    content = await catalog.preview(run, position)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Фотография КП недоступна.")
    return Response(
        content=content,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/{run}/{position}/pdf", response_class=Response)
async def download(
    run: Annotated[int, Path(gt=0, le=9223372036854775807)],
    position: Annotated[int, Path(ge=1, le=3)],
    catalog: FromDishka[Catalog],
    user: Annotated[SessionUser, Depends(current_user)],
) -> Response:
    """Повторно проверяет срок, версию и продавца при каждом скачивании."""
    content = await catalog.file(run, position)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "КП больше недоступно. Обновите каталог.")
    if "admin" not in user["roles"]:
        content = await asyncio.to_thread(without_listing_links, content)
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="AST-{run}-{position}.pdf"',
        },
    )
