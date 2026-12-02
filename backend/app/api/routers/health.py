"""Проверка готовности сервиса."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.injection import get_repo
from app.infra.postgres import PostgresQuotes

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(repo: Annotated[PostgresQuotes, Depends(get_repo)]):
    async with AsyncSession(repo.engine) as db:
        await db.execute(select(literal(1)))
    return {"status": "ok"}
