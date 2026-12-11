"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.accounts.errors import (
    AccountAlreadyExists,
    InvalidVerificationLink,
    VerificationSendLimit,
    VerificationUnavailable,
)
from app.accounts.models import AccountProfile, SessionUser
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
    SessionUserResponse,
    VerificationAddress,
    VerificationResponse,
)
from app.core.security import COOKIE_NAME, SESSION_SECONDS

router = APIRouter(prefix="/api/auth", tags=["auth"], route_class=DishkaRoute)


def _set_session_cookie(
    response: Response,
    session: str,
) -> None:
    """Устанавливает cookie сессии и запрещает кеширование ответа."""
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
    """Регистрирует адрес, сохраняет ожидающий аккаунт и отправляет письмо."""
    try:
        user = await registration.send_link(body.email, create=True)
    except AccountAlreadyExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Для этого адреса уже есть аккаунт. Войдите или запросите новую ссылку.",
        ) from exc
    except VerificationSendLimit as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Попробуйте запросить ссылку позже.") from exc
    except VerificationUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось отправить письмо. Запросите новую ссылку позже.",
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
    """Запрашивает новое письмо для ожидающего аккаунта с учётом лимитов."""
    try:
        await registration.send_link(body.email, create=False)
    except VerificationSendLimit as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Попробуйте запросить ссылку позже.") from exc
    except VerificationUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось отправить письмо. Попробуйте позже.") from exc
    response.headers["Cache-Control"] = "no-store"
    return VerificationResponse(ok=True)


@router.post("/confirm-email", dependencies=[Depends(same_origin)])
async def confirm_email(
    body: ConfirmEmailBody,
    request: Request,
    response: Response,
    registration: FromDishka[Registration],
) -> VerificationResponse:
    """Подтверждает адрес, задаёт пароль и авторизует владельца ссылки."""
    try:
        session = await registration.confirm(body.token, body.password, request.cookies.get(COOKIE_NAME))
    except InvalidVerificationLink as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Ссылка недействительна или уже использована. Запросите новую ссылку.",
        ) from exc
    _set_session_cookie(response, session)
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
    """Проверяет учётные данные и устанавливает cookie новой сессии."""
    user = await auth.authenticate(body.email, body.password)
    if not user:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль, либо вход временно ограничен"
        )
    session = await auth.create_session(user["id"], request.cookies.get(COOKIE_NAME))
    _set_session_cookie(response, session)
    return LoginResponse(**user)


@router.get("/me", response_model=SessionUserResponse)
async def me(
    response: Response,
    user: Annotated[SessionUser, Depends(current_user)],
) -> SessionUserResponse:
    """Возвращает профиль и разрешения пользователя сессии."""
    response.headers["Cache-Control"] = "no-store"
    return SessionUserResponse(**user)


@router.get("/profile", response_model=ProfileResponse)
async def get_profile(
    response: Response,
    profiles: FromDishka[AccountProfiles],
    user: Annotated[SessionUser, Depends(current_user)],
) -> ProfileResponse:
    """Возвращает личные данные только владельцу сессии."""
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
    """Сохраняет имя и контакты владельца сессии."""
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
    """Аннулирует сессию при наличии cookie и удаляет cookie из браузера."""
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
