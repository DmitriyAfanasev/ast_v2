"""Проверка готовности сервиса."""

from fastapi import APIRouter, Request

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(request: Request):
    async with request.app.state.repo.pool.acquire() as connection:
        await connection.execute("SELECT 1")
    return {"status": "ok"}
