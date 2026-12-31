"""Управление исключениями продавцов для почтового подбора."""

from uuid import UUID, uuid4

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import require_admin, same_origin
from app.domain.errors import EntityNotFound, InvalidInput, StateConflict
from app.domain.seller_exclusions import (
    SELLER_NAME_LIMIT,
    SellerExclusion,
    SellerExclusions,
    SellerMatchType,
)

router = APIRouter(
    prefix="/api/mail/seller-exclusions",
    tags=["mail"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_admin)],
)


class SellerExclusionInput(BaseModel):
    """Принимает название и по умолчанию сохраняет точное совпадение.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar name: Имя для поиска или отображения.
    :ivar match_type: Способ сопоставления имени продавца.
    """

    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=SELLER_NAME_LIMIT)
    match_type: SellerMatchType = SellerMatchType.EXACT


class SellerExclusionResponse(BaseModel):
    """Возвращает название продавца и способ его сравнения.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar id: Уникальный идентификатор записи.
    :ivar name: Имя для поиска или отображения.
    :ivar match_type: Способ сопоставления имени продавца.
    """

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    match_type: SellerMatchType


@router.get("")
async def list_sellers(
    exclusions: FromDishka[SellerExclusions],
    response: Response,
) -> list[SellerExclusionResponse]:
    """Возвращает актуальный список без кеширования.\f

    :param exclusions: Список исключений.
    :param response: Ответ внешнего сервиса.
    :returns: Исключения продавцов.
    """
    response.headers["Cache-Control"] = "no-store"
    return [SellerExclusionResponse.model_validate(entry) for entry in await exclusions.list()]


async def _save_seller(
    exclusions: SellerExclusions,
    entry_id: UUID,
    body: SellerExclusionInput,
    *,
    create: bool,
) -> SellerExclusionResponse:
    """Сохраняет запись и переводит ожидаемые отказы в HTTP-ответы.

    :param exclusions: Хранилище исключений продавцов.
    :param entry_id: Идентификатор элемента списка.
    :param body: Проверенные данные тела HTTP-запроса.
    :param create: Создавать ли отсутствующую запись.
    :returns: Сохранённое правило исключения.
    :raises HTTPException: Данные недопустимы, запись отсутствует или правило уже существует.
    """
    try:
        entry = SellerExclusion(entry_id, body.name, body.match_type)
        await exclusions.save(entry, create=create)
    except InvalidInput as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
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
    """Добавляет продавца в список исключений.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param exclusions: Список исключений.
    :returns: Сохранённое правило исключения.
    """
    return await _save_seller(exclusions, uuid4(), body, create=True)


@router.put("/{entry_id}", dependencies=[Depends(same_origin)])
async def update_seller(
    entry_id: UUID,
    body: SellerExclusionInput,
    exclusions: FromDishka[SellerExclusions],
) -> SellerExclusionResponse:
    """Заменяет название и способ сравнения существующей записи.\f

    :param entry_id: Идентификатор элемента списка.
    :param body: Проверенные данные тела HTTP-запроса.
    :param exclusions: Список исключений.
    :returns: Сохранённое правило исключения.
    """
    return await _save_seller(exclusions, entry_id, body, create=False)


@router.delete(
    "/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(same_origin)],
)
async def delete_seller(entry_id: UUID, exclusions: FromDishka[SellerExclusions]) -> None:
    """Удаляет продавца из списка исключений.\f

    :param entry_id: Идентификатор элемента списка.
    :param exclusions: Список исключений.
    :raises HTTPException: Правило исключения не найдено.
    """
    try:
        await exclusions.delete(entry_id)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
