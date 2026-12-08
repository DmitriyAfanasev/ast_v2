"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.accounts.errors import AccountAlreadyExists
from app.accounts.models import SessionUser
from app.accounts.ports import AccountAdministration, SessionAccounts
from app.api.dependencies import current_user, same_origin
from app.api.schemas.auth import (
    LoginBody,
    LoginResponse,
    LogoutResponse,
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
