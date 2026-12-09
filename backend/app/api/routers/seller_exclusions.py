"""Управление исключениями продавцов для почтового подбора."""

from typing import Annotated
from uuid import UUID, uuid4

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.accounts.models import SessionUser
from app.api.dependencies import current_user, same_origin
from app.domain.errors import EntityNotFound, InvalidInput, StateConflict
from app.domain.seller_exclusions import SELLER_NAME_LIMIT, SellerExclusion, SellerExclusions


async def require_admin(
    user: Annotated[SessionUser, Depends(current_user)],
) -> None:
    """Разрешает доступ только администратору."""
    if "admin" not in user["roles"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав")


router = APIRouter(
    prefix="/api/mail/seller-exclusions",
    tags=["mail"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_admin)],
)


class SellerExclusionInput(BaseModel):
    """Принимает публичное название продавца."""

    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=SELLER_NAME_LIMIT)


class SellerExclusionResponse(BaseModel):
    """Возвращает идентификатор и название исключённого продавца."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str


@router.get("")
async def list_sellers(
    exclusions: FromDishka[SellerExclusions],
    response: Response,
) -> list[SellerExclusionResponse]:
    """Возвращает актуальный список без кеширования."""
    response.headers["Cache-Control"] = "no-store"
    return [SellerExclusionResponse.model_validate(entry) for entry in await exclusions.list()]


async def _save_seller(
    exclusions: SellerExclusions,
    entry_id: UUID,
    body: SellerExclusionInput,
    *,
    create: bool,
) -> SellerExclusionResponse:
    """Сохраняет запись и переводит ожидаемые отказы в HTTP-ответы."""
    try:
        entry = SellerExclusion(entry_id, body.name)
        await exclusions.save(entry, create=create)
    except InvalidInput as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return SellerExclusionResponse.model_validate(entry)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(same_origin)])
async def create_seller(
    body: SellerExclusionInput,
    exclusions: FromDishka[SellerExclusions],
) -> SellerExclusionResponse:
    """Добавляет продавца в список исключений."""
    return await _save_seller(exclusions, uuid4(), body, create=True)


@router.put("/{entry_id}", dependencies=[Depends(same_origin)])
async def update_seller(
    entry_id: UUID,
    body: SellerExclusionInput,
    exclusions: FromDishka[SellerExclusions],
) -> SellerExclusionResponse:
    """Заменяет название существующей записи."""
    return await _save_seller(exclusions, entry_id, body, create=False)


@router.delete(
    "/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(same_origin)],
)
async def delete_seller(
    entry_id: UUID,
    exclusions: FromDishka[SellerExclusions],
) -> None:
    """Удаляет продавца из списка исключений."""
    try:
        await exclusions.delete(entry_id)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
