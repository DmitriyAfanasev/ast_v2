"""Закрытая история почтовых запросов и ответов."""

from datetime import date
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.accounts.models import SessionUser
from app.api.dependencies import require_mail_history, same_origin
from app.api.schemas.mail import (
    MailCancelRequest,
    MailCancelResponse,
    MailComparison,
    MailConfirmRequest,
    MailDecisionRequest,
    MailDecisionResponse,
    MailHistoryResponse,
    MailListingChoiceRequest,
    MailListingChoiceResponse,
    MailPreviewRequest,
    MailRetryRequest,
    MailRetryResponse,
)
from app.domain.errors import EntityNotFound, InvalidInput, StateConflict
from app.mail.models import FollowupFilter, MailDecision, MailHistoryStatus, MailRetryResult
from app.mail.ports import (
    MailCancellations,
    MailDecisions,
    MailHistory,
    MailListingChoices,
    MailRetries,
)

router = APIRouter(prefix="/api/mail", tags=["mail"], route_class=DishkaRoute)


@router.post("/requests/classify", dependencies=[Depends(same_origin)])
async def classify_request(
    body: MailDecisionRequest,
    decisions: FromDishka[MailDecisions],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailDecisionResponse:
    """Принимает решение по неопределённому письму или возвращает пропущенное в очередь.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param decisions: Сервис решений оператора по письмам.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Принятое решение по заявке.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    try:
        await decisions.decide(body.message_id, body.category)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return MailDecisionResponse(
        status="pending_processing" if body.category == MailDecision.REQUEST else "ignored_other",
    )


@router.post("/requests/cancel", dependencies=[Depends(same_origin)])
async def cancel_request(
    body: MailCancelRequest,
    cancellations: FromDishka[MailCancellations],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailCancelResponse:
    """Снимает заявку с очереди или останавливает обработку до постановки ответа на отправку.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param cancellations: Обработчик отмены заданий.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Результат отмены обработки.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    try:
        await cancellations.cancel_request(body.message_id)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return MailCancelResponse()


@router.post(
    "/requests/preview-listings",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin)],
)
async def preview_listings(
    body: MailPreviewRequest,
    choices: FromDishka[MailListingChoices],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailListingChoiceResponse:
    """Запускает подготовку выбранных КП без отправки письма.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param choices: Доступные варианты выбора.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Состояние выбора объявлений.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    try:
        await choices.preview_listings(body.message_id, body.picks)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return MailListingChoiceResponse()


@router.post(
    "/requests/confirm-preview",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin)],
)
async def confirm_preview(
    body: MailConfirmRequest,
    choices: FromDishka[MailListingChoices],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailListingChoiceResponse:
    """Подтверждает версию расчёта для отправки всех вложений одним письмом.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param choices: Доступные варианты выбора.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Состояние выбора объявлений.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    try:
        await choices.confirm_preview(body.message_id, body.preview_id)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return MailListingChoiceResponse()


@router.post(
    "/requests/select-listing",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin)],
)
async def select_listing(
    body: MailListingChoiceRequest,
    choices: FromDishka[MailListingChoices],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailListingChoiceResponse:
    """Заказывает подготовку и отправку КП по одной карточке без нового поиска.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param choices: Доступные варианты выбора.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Состояние выбора объявлений.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    try:
        await choices.select_listing(body.message_id, body.listing_url)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return MailListingChoiceResponse()


@router.post(
    "/requests/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MailRetryResponse,
    dependencies=[Depends(same_origin)],
)
async def retry_request(
    body: MailRetryRequest,
    retries: FromDishka[MailRetries],
    _: Annotated[SessionUser, Depends(require_mail_history)],
) -> MailRetryResponse:
    """Ставит упавшую заявку без подготовленного ответа в очередь повторной обработки.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param retries: Повторные попытки обработки.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :returns: Результат повторного запуска.
    :raises HTTPException: Заявка не найдена или её состояние не допускает операцию.
    """
    result = await retries.retry_failed_request(body.message_id)
    if result == MailRetryResult.QUEUED:
        return MailRetryResponse(status=result)
    if result == MailRetryResult.NOT_FOUND:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
    if result == MailRetryResult.MAILBOX_CHANGED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Повтор недоступен: почтовый ящик изменился")
    if result == MailRetryResult.MAILBOX_UNAVAILABLE:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Почтовый ящик ещё не готов к обработке"
        )
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        "Повтор доступен для заявки без подготовленного КП и исходящего письма",
    )


@router.get("/comparison")
async def request_comparison(
    history: FromDishka[MailHistory],
    response: Response,
    _: Annotated[SessionUser, Depends(require_mail_history)],
    message_id: Annotated[str, Query(min_length=1, max_length=1000)],
) -> MailComparison:
    """Показывает сотруднику сохранённые результаты без повторного поиска.\f

    :param history: Доступ к истории почтовых заявок.
    :param response: Ответ на входящее письмо.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :param message_id: Идентификатор сообщения.
    :returns: Сравнение вариантов по заявке.
    :raises HTTPException: Детали подбора не сохранены.
    """
    snapshot = await history.comparison(message_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Детали подбора не сохранены")
    response.headers["Cache-Control"] = "no-store"
    return MailComparison.model_validate(snapshot)


@router.get("/attachment", response_class=Response)
async def response_attachment(
    history: FromDishka[MailHistory],
    _: Annotated[SessionUser, Depends(require_mail_history)],
    message_id: Annotated[str, Query(min_length=1, max_length=1000)],
) -> Response:
    """Возвращает PDF почтового ответа для просмотра в браузере.\f

    :param history: Доступ к истории почтовых заявок.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :param message_id: Идентификатор сообщения.
    :returns: Ответ с файлом для скачивания.
    :raises HTTPException: Вложение не найдено.
    """
    content = await history.attachment(message_id)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Вложение не найдено")
    return Response(
        content,
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'inline; filename="offer.pdf"',
        },
    )


@router.get("/requests", response_model=MailHistoryResponse)
async def requests_history(
    history: FromDishka[MailHistory],
    response: Response,
    _: Annotated[SessionUser, Depends(require_mail_history)],
    day: date | None = None,
    day_to: date | None = None,
    status_filter: Annotated[MailHistoryStatus | None, Query(alias="status")] = None,
    followup: FollowupFilter | None = None,
    tz: Annotated[str, Query(min_length=1, max_length=80)] = "UTC",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: Annotated[str | None, Query(max_length=1000)] = None,
) -> MailHistoryResponse:
    """Возвращает страницу заявок и статистику за выбранный период.\f

    :param history: Доступ к истории почтовых заявок.
    :param response: Ответ на входящее письмо.
    :param _: Пользователь с правом просмотра почтовых заявок.
    :param day: Календарная дата.
    :param day_to: Последняя дата периода.
    :param status_filter: Фильтр по состоянию обработки.
    :param followup: Данные сопровождения КП.
    :param tz: Часовой пояс расчёта.
    :param limit: Максимальное число элементов.
    :param before: Верхняя граница предыдущей страницы.
    :returns: Страница истории заявок.
    :raises HTTPException: Некорректные параметры выборки истории.
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        page = await history.page(day, tz, limit, before, day_to, status_filter, followup)
    except InvalidInput as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error)) from error
    return MailHistoryResponse.model_validate(page)
