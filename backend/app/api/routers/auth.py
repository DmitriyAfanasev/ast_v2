"""Вход, сведения о сессии и выход."""

import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.api.dependencies import current_user, is_mail_admin, same_origin
from app.auth.service import COOKIE_NAME, SESSION_SECONDS

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginBody(BaseModel):
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


@router.post("/login", dependencies=[Depends(same_origin)])
async def login(body: LoginBody, request: Request, response: Response):
    auth = request.app.state.auth
    user = await auth.authenticate(body.email, body.password)
    if not user:
        raise HTTPException(401, "Неверный логин или пароль, либо вход временно ограничен")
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
    return {**user, "is_admin": is_mail_admin(user)}


@router.post("/logout", dependencies=[Depends(same_origin)])
async def logout(request: Request, response: Response):
    session = request.cookies.get(COOKIE_NAME)
    if session:
        await request.app.state.auth.delete_session(session)
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=os.getenv("AUTH_COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
    )
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
