"""HTTP-доставка для фоновых заявок; операции с сайтами выполняет воркер."""

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from fastapi import FastAPI, HTTPException, Response, status
from pydantic import BaseModel, Field

from app.infra.files import LocalFiles
from app.infra.listings import resolve_link
from app.infra.postgres import PostgresQuotes
from app.infra.runtime import pool
from app.quotes.models import Status


class HealthAccessFilter(logging.Filter):
    """Исключает проверки готовности из access-лога Uvicorn, сохраняя остальные записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            return args[2].partition("?")[0] != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(HealthAccessFilter())


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = await pool()
    app.state.repo = PostgresQuotes(db)
    await app.state.repo.migrate()
    app.state.files = LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
    yield
    await db.close()


app = FastAPI(title="AST Leasing API", version="1.0", lifespan=lifespan)


class CreateQuote(BaseModel):
    url: str = Field(min_length=1, max_length=4096, description="Прямая HTTPS-ссылка на объявление")


class QuoteResponse(BaseModel):
    id: UUID
    url: str
    platform: str
    status: Status
    attempt: int
    created_at: datetime
    updated_at: datetime
    error: str | None
    result_key: str | None


class PlatformResponse(BaseModel):
    id: str
    name: str
    link_types: list[str]


@app.get("/api/platforms", response_model=list[PlatformResponse])
async def platforms():
    return [
        {"id": "auto_ru", "name": "Auto.ru", "link_types": ["cars/used/sale", "cars/new/group"]},
        {
            "id": "drom",
            "name": "Drom",
            "link_types": ["легковые автомобили: страница объявления .html"],
        },
    ]


@app.post("/api/quotes", status_code=status.HTTP_202_ACCEPTED, response_model=QuoteResponse)
async def create_quote(body: CreateQuote):
    try:
        platform, url = resolve_link(body.url)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, "Площадка или тип ссылки не поддерживаются") from exc
    return asdict(await app.state.repo.create(url, platform))


@app.get("/api/quotes/{quote_id}", response_model=QuoteResponse)
async def get_quote(quote_id: UUID):
    quote = await app.state.repo.get(quote_id)
    if not quote:
        raise HTTPException(404, "Заявка не найдена")
    return asdict(quote)


@app.post(
    "/api/quotes/{quote_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=QuoteResponse,
)
async def retry_quote(quote_id: UUID):
    quote = await app.state.repo.retry(quote_id)
    if not quote:
        if not await app.state.repo.get(quote_id):
            raise HTTPException(404, "Заявка не найдена")
        raise HTTPException(409, "Повтор доступен только для заявки с ошибкой")
    return asdict(quote)


@app.get(
    "/api/quotes/{quote_id}/pdf",
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
async def download_pdf(quote_id: UUID):
    quote = await app.state.repo.get(quote_id)
    if not quote:
        raise HTTPException(404, "Заявка не найдена")
    if quote.status != Status.READY or not quote.result_key:
        raise HTTPException(409, "PDF ещё не готов")
    try:
        content = await app.state.files.read(quote.result_key)
    except OSError as exc:
        raise HTTPException(503, "Файл временно недоступен") from exc
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{quote_id}.pdf"'},
    )


@app.get("/health")
async def health():
    async with app.state.repo.pool.acquire() as connection:
        await connection.execute("SELECT 1")
    return {"status": "ok"}
