"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.accounts.errors import AccountAlreadyExists
from app.accounts.models import AccountProfile, SessionUser
from app.accounts.ports import AccountAdministration, AccountProfiles, SessionAccounts
from app.api.dependencies import current_user, same_origin
from app.api.schemas.auth import (
    LoginBody,
    LoginResponse,
    LogoutResponse,
    ProfileBody,
    ProfileResponse,
    RegistrationBody,
    SessionUserResponse,
)
from app.core.security import COOKIE_NAME, SESSION_SECONDS

router = APIRouter(prefix="/api/auth", tags=["auth"], route_class=DishkaRoute)


@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(same_origin)],
)
async def register(
    body: RegistrationBody,
    response: Response,
    accounts: FromDishka[AccountAdministration],
) -> LoginResponse:
    """Создаёт обычного пользователя; повторный адрес возвращает конфликт."""
    try:
        user = await accounts.create_user(body.email, body.password)
    except AccountAlreadyExists as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Пользователь с таким email уже существует") from exc
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(**user)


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
