"""Заявки и outbox изменяются в одной транзакции PostgreSQL."""

from pathlib import Path
from uuid import UUID, uuid4

import asyncpg

from app.quotes.models import Quote, Status


def as_quote(row):
    if row is None:
        return None
    return Quote(**{**dict(row), "status": Status(row["status"])})


class PostgresQuotes:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def migrate(self):
        sql = (Path(__file__).resolve().parents[2] / "migrations" / "001_quotes.sql").read_text()
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('ast-quote-migrations'))"
            )
            await connection.execute(sql)

    async def create(self, url: str, platform: str) -> Quote:
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "INSERT INTO quotes(id,url,platform,status,attempt) VALUES($1,$2,$3,'queued',1) RETURNING *",
                uuid4(),
                url,
                platform,
            )
            await c.execute("INSERT INTO quote_outbox(quote_id,attempt) VALUES($1,1)", row["id"])
            return as_quote(row)

    async def get(self, quote_id: UUID) -> Quote | None:
        async with self.pool.acquire() as c:
            return as_quote(await c.fetchrow("SELECT * FROM quotes WHERE id=$1", quote_id))

    async def retry(self, quote_id: UUID) -> Quote | None:
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "UPDATE quotes SET status='queued', attempt=attempt+1, error=NULL, updated_at=now() WHERE id=$1 AND status='failed' RETURNING *",
                quote_id,
            )
            if row:
                await c.execute(
                    "INSERT INTO quote_outbox(quote_id,attempt) VALUES($1,$2)",
                    quote_id,
                    row["attempt"],
                )
            return as_quote(row)

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        async with self.pool.acquire() as c:
            row = await c.fetchrow(
                "UPDATE quotes SET status='processing', updated_at=now() WHERE id=$1 AND attempt=$2 AND status IN ('queued','processing') RETURNING *",
                quote_id,
                attempt,
            )
            return as_quote(row)

    async def complete(self, quote_id: UUID, attempt: int, key: str) -> None:
        async with self.pool.acquire() as c:
            await c.execute(
                "UPDATE quotes SET status='ready',result_key=$3,error=NULL,updated_at=now() WHERE id=$1 AND attempt=$2 AND status='processing'",
                quote_id,
                attempt,
                key,
            )

    async def fail(self, quote_id: UUID, attempt: int, message: str, retry: bool) -> None:
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "UPDATE quotes SET status=$3,attempt=attempt+$4,error=$5,updated_at=now() WHERE id=$1 AND attempt=$2 AND status='processing' RETURNING *",
                quote_id,
                attempt,
                "queued" if retry else "failed",
                int(retry),
                message,
            )
            if row and retry:
                await c.execute(
                    "INSERT INTO quote_outbox(quote_id,attempt) VALUES($1,$2)",
                    quote_id,
                    row["attempt"],
                )
