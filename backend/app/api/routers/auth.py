"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.api.dependencies import current_user, same_origin
from app.api.schemas.auth import LoginBody
from app.core.security import COOKIE_NAME, SESSION_SECONDS
from app.infra.auth import AuthStore

router = APIRouter(prefix="/api/auth", tags=["auth"], route_class=DishkaRoute)


@router.post("/login", dependencies=[Depends(same_origin)])
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    auth: FromDishka[AuthStore],
):
    user = await auth.authenticate(body.email, body.password)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль, либо вход временно ограничен")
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
    return user


@router.get("/me")
async def me(response: Response, user: Annotated[dict, Depends(current_user)]):
    response.headers["Cache-Control"] = "no-store"
    return user


@router.post("/logout", dependencies=[Depends(same_origin)])
async def logout(
    request: Request, response: Response, auth: FromDishka[AuthStore],
):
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
    return {"ok": True}
