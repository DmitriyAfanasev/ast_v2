"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status

from app.accounts.errors import (
    AccountAlreadyExists,
    InvalidVerificationLink,
    VerificationSendLimit,
    VerificationUnavailable,
)
from app.accounts.models import AccountProfile, SessionUser
from app.accounts.password_recovery import (
    PasswordRecovery,
    PasswordResetDelivery,
    PasswordResetMail,
)
from app.accounts.ports import AccountProfiles, SessionAccounts
from app.accounts.registration import Registration
from app.api.dependencies import current_user, same_origin
from app.api.schemas.auth import (
    ConfirmEmailBody,
    LoginBody,
    LoginResponse,
    LogoutResponse,
    ProfileBody,
    ProfileResponse,
    RegistrationBody,
    ResetPasswordBody,
    SessionUserResponse,
    VerificationAddress,
    VerificationResponse,
)
from app.core.security import COOKIE_NAME, SESSION_SECONDS

router = APIRouter(prefix="/api/auth", tags=["auth"], route_class=DishkaRoute)


def _set_session_cookie(response: Response, session: str) -> None:
    """Устанавливает cookie сессии и запрещает кеширование ответа.

    :param response: Ответ внешнего сервиса.
    :param session: Идентификатор пользовательской сессии.
    """
    response.set_cookie(
        COOKIE_NAME,
        session,
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=os.getenv("AUTH_COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"


@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(same_origin)],
)
async def register(
    body: RegistrationBody,
    response: Response,
    registration: FromDishka[Registration],
) -> LoginResponse:
    """Регистрирует адрес, сохраняет ожидающий аккаунт и отправляет письмо.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param response: Ответ внешнего сервиса.
    :param registration: Сценарий регистрации.
    :returns: Сведения о входе.
    :raises HTTPException: Адрес занят, лимит писем исчерпан или отправка недоступна.
    """
    try:
        user = await registration.send_link(body.email, create=True)
    except AccountAlreadyExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Для этого адреса уже есть аккаунт. Войдите или запросите новую ссылку.",
        ) from exc
    except VerificationSendLimit as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Попробуйте запросить ссылку позже."
        ) from exc
    except VerificationUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Не удалось отправить письмо. Запросите новую ссылку позже.",
        ) from exc
    assert user is not None
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(**user)


@router.post(
    "/resend-verification",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin)],
)
async def resend_verification(
    body: VerificationAddress,
    response: Response,
    registration: FromDishka[Registration],
) -> VerificationResponse:
    """Запрашивает новое письмо для ожидающего аккаунта с учётом лимитов.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param response: Ответ внешнего сервиса.
    :param registration: Сценарий регистрации.
    :returns: Результат операции подтверждения.
    :raises HTTPException: Превышен лимит подтверждений или недоступна отправка писем.
    """
    try:
        await registration.send_link(body.email, create=False)
    except VerificationSendLimit as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Попробуйте запросить ссылку позже."
        ) from exc
    except VerificationUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось отправить письмо. Попробуйте позже."
        ) from exc
    response.headers["Cache-Control"] = "no-store"
    return VerificationResponse(ok=True)


@router.post("/confirm-email", dependencies=[Depends(same_origin)])
async def confirm_email(
    body: ConfirmEmailBody,
    request: Request,
    response: Response,
    registration: FromDishka[Registration],
) -> VerificationResponse:
    """Подтверждает адрес, задаёт пароль и авторизует владельца ссылки.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param request: Входящий HTTP-запрос.
    :param response: Ответ внешнего сервиса.
    :param registration: Сценарий регистрации.
    :returns: Результат операции подтверждения.
    :raises HTTPException: Ссылка недействительна или уже использована. Запросите новую ссылку.
    """
    try:
        session = await registration.confirm(
            body.token, body.password, request.cookies.get(COOKIE_NAME)
        )
    except InvalidVerificationLink as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Ссылка недействительна или уже использована. Запросите новую ссылку.",
        ) from exc
    _set_session_cookie(response, session)
    return VerificationResponse(ok=True)


async def _deliver_reset_mail(mail: PasswordResetMail, delivery: PasswordResetDelivery) -> None:
    """Отправляет письмо после HTTP-ответа; отказ SMTP уже записан отправителем.

    :param mail: Почтовый сервис.
    :param delivery: Состояние доставки.
    """
    try:
        await mail.send_password_reset(delivery.email, delivery.token)
    except VerificationUnavailable:
        return


@router.post(
    "/request-password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(same_origin)],
)
async def request_password_reset(
    body: VerificationAddress,
    response: Response,
    background: BackgroundTasks,
    recovery: FromDishka[PasswordRecovery],
) -> VerificationResponse:
    """Принимает запрос одинаково для известных и неизвестных адресов.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param response: Ответ внешнего сервиса.
    :param background: Фоновые задачи ответа.
    :param recovery: Сценарий восстановления доступа.
    :returns: Результат операции подтверждения.
    :raises HTTPException: Почта временно недоступна. Попробуйте позже.
    """
    try:
        delivery = await recovery.prepare(body.email)
    except VerificationUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Почта временно недоступна. Попробуйте позже.",
        ) from exc
    if delivery is not None:
        background.add_task(_deliver_reset_mail, recovery.mail, delivery)
    response.headers["Cache-Control"] = "no-store"
    return VerificationResponse(ok=True)


@router.post("/reset-password", dependencies=[Depends(same_origin)])
async def reset_password(
    body: ResetPasswordBody,
    response: Response,
    recovery: FromDishka[PasswordRecovery],
) -> VerificationResponse:
    """Меняет пароль по одноразовой ссылке и завершает прежние сессии аккаунта.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param response: Ответ внешнего сервиса.
    :param recovery: Сценарий восстановления доступа.
    :returns: Результат операции подтверждения.
    :raises HTTPException: Ссылка недействительна или уже использована. Запросите новую.
    """
    try:
        await recovery.complete(body.token, body.password)
    except InvalidVerificationLink as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Ссылка недействительна или уже использована. Запросите новую.",
        ) from exc
    response.headers["Cache-Control"] = "no-store"
    return VerificationResponse(ok=True)


@router.post(
    "/login",
    response_model=LoginResponse,
    dependencies=[Depends(same_origin)],
)
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    auth: FromDishka[SessionAccounts],
) -> LoginResponse:
    """Проверяет учётные данные и устанавливает cookie новой сессии.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param request: Входящий HTTP-запрос.
    :param response: Ответ внешнего сервиса.
    :param auth: Сервис авторизации.
    :returns: Сведения о входе.
    :raises HTTPException: Неверный логин или пароль, либо вход временно ограничен.
    """
    signed_in = await auth.sign_in(body.email, body.password, request.cookies.get(COOKIE_NAME))
    if signed_in is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль, либо вход временно ограничен"
        )
    _set_session_cookie(response, signed_in.token)
    return LoginResponse(**signed_in.user)


@router.get("/me", response_model=SessionUserResponse)
async def me(
    response: Response,
    user: Annotated[SessionUser, Depends(current_user)],
) -> SessionUserResponse:
    """Возвращает профиль и разрешения пользователя сессии.\f

    :param response: Ответ внешнего сервиса.
    :param user: Пользователь, выполняющий операцию.
    :returns: Сведения о текущем пользователе.
    """
    response.headers["Cache-Control"] = "no-store"
    return SessionUserResponse(**user)


@router.get("/profile", response_model=ProfileResponse)
async def get_profile(
    response: Response,
    profiles: FromDishka[AccountProfiles],
    user: Annotated[SessionUser, Depends(current_user)],
) -> ProfileResponse:
    """Возвращает личные данные только владельцу сессии.\f

    :param response: Ответ внешнего сервиса.
    :param profiles: Хранилище профилей пользователей.
    :param user: Пользователь, выполняющий операцию.
    :returns: Текущие данные профиля.
    :raises HTTPException: Требуется вход.
    """
    profile = await profiles.get_profile(user["id"])
    if profile is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется вход")
    response.headers["Cache-Control"] = "no-store"
    return ProfileResponse.model_validate(profile, from_attributes=True)


@router.put(
    "/profile",
    response_model=ProfileResponse,
    dependencies=[Depends(same_origin)],
)
async def update_profile(
    body: ProfileBody,
    response: Response,
    profiles: FromDishka[AccountProfiles],
    user: Annotated[SessionUser, Depends(current_user)],
) -> ProfileResponse:
    """Сохраняет имя и контакты владельца сессии.\f

    :param body: Проверенные данные тела HTTP-запроса.
    :param response: Ответ внешнего сервиса.
    :param profiles: Хранилище профилей пользователей.
    :param user: Пользователь, выполняющий операцию.
    :returns: Текущие данные профиля.
    :raises HTTPException: Требуется вход.
    """
    profile = AccountProfile(**body.model_dump())
    saved = await profiles.save_profile(user["id"], profile)
    if saved is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется вход")
    response.headers["Cache-Control"] = "no-store"
    return ProfileResponse.model_validate(saved, from_attributes=True)


@router.post(
    "/logout",
    response_model=LogoutResponse,
    dependencies=[Depends(same_origin)],
)
async def logout(
    request: Request,
    response: Response,
    auth: FromDishka[SessionAccounts],
) -> LogoutResponse:
    """Аннулирует сессию при наличии cookie и удаляет cookie из браузера.\f

    :param request: Входящий HTTP-запрос.
    :param response: Ответ внешнего сервиса.
    :param auth: Сервис авторизации.
    :returns: Результат завершения сессии.
    """
    session = request.cookies.get(COOKIE_NAME)
    if session:
        await auth.delete_session(session)
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=os.getenv("AUTH_COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
    )
    response.headers["Cache-Control"] = "no-store"
    return LogoutResponse(ok=True)
