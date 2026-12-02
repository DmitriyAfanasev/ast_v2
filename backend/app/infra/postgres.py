"""Заявки и outbox изменяются в одной транзакции PostgreSQL."""

from pathlib import Path
from uuid import UUID, uuid4

import asyncpg

from app.quotes.models import Quote, Status, VehicleInfo


def as_quote(row):
    if row is None:
        return None
    return Quote(**{**dict(row), "status": Status(row["status"])})


class PostgresQuotes:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def migrate(self):
        migrations = Path(__file__).resolve().parents[2] / "migrations"
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('ast-quote-migrations'))"
            )
            for name in ("001_quotes.sql", "002_auth.sql", "003_quote_vehicles.sql", "004_mail.sql"):
                await connection.execute((migrations / name).read_text())

    async def create(self, url: str, platform: str, user_id: UUID | None = None) -> Quote:
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "INSERT INTO quotes(id,url,platform,status,attempt) VALUES($1,$2,$3,'queued',1) RETURNING *",
                uuid4(),
                url,
                platform,
            )
            await c.execute("INSERT INTO quote_outbox(quote_id,attempt) VALUES($1,1)", row["id"])
            if user_id is not None:
                await c.execute(
                    "INSERT INTO quote_owners(quote_id,user_id) VALUES($1,$2)", row["id"], user_id
                )
            return as_quote(row)

    async def owned_by(self, quote_id: UUID, user_id: UUID) -> bool:
        async with self.pool.acquire() as c:
            return await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM quote_owners WHERE quote_id=$1 AND user_id=$2)",
                quote_id,
                user_id,
            )

    async def list_for_user(
        self, user_id: UUID, limit: int, before: UUID | None = None
    ) -> list[Quote]:
        """Страница заявок владельца в устойчивом порядке от новых к старым."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                """
                SELECT q.*, v.make AS vehicle_make, v.model AS vehicle_model,
                       v.year AS vehicle_year FROM quotes q
                JOIN quote_owners o ON o.quote_id=q.id
                LEFT JOIN quote_vehicles v ON v.quote_id=q.id
                WHERE o.user_id=$1 AND (
                    $2::uuid IS NULL OR (q.created_at, q.id) < (
                        SELECT cursor_quote.created_at, cursor_quote.id
                        FROM quotes cursor_quote
                        JOIN quote_owners cursor_owner ON cursor_owner.quote_id=cursor_quote.id
                        WHERE cursor_quote.id=$2 AND cursor_owner.user_id=$1
                    )
                )
                ORDER BY q.created_at DESC, q.id DESC
                LIMIT $3
                """,
                user_id,
                before,
                limit,
            )
            return [as_quote(row) for row in rows]

    async def get_many_for_user(self, user_id: UUID, quote_ids: list[UUID]) -> list[Quote]:
        """Обновляет только те заявки из списка, которые принадлежат пользователю."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                """
                SELECT q.*, v.make AS vehicle_make, v.model AS vehicle_model,
                       v.year AS vehicle_year FROM quotes q
                JOIN quote_owners o ON o.quote_id=q.id
                LEFT JOIN quote_vehicles v ON v.quote_id=q.id
                WHERE o.user_id=$1 AND q.id=ANY($2::uuid[])
                """,
                user_id,
                quote_ids,
            )
            return [as_quote(row) for row in rows]

    async def get(self, quote_id: UUID) -> Quote | None:
        async with self.pool.acquire() as c:
            return as_quote(await c.fetchrow(
                """SELECT q.*, v.make AS vehicle_make, v.model AS vehicle_model,
                          v.year AS vehicle_year
                   FROM quotes q LEFT JOIN quote_vehicles v ON v.quote_id=q.id WHERE q.id=$1""",
                quote_id,
            ))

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

    async def complete(
        self, quote_id: UUID, attempt: int, key: str, vehicle: VehicleInfo | None = None
    ) -> None:
        async with self.pool.acquire() as c, c.transaction():
            changed = await c.fetchval(
                "UPDATE quotes SET status='ready',result_key=$3,error=NULL,updated_at=now() WHERE id=$1 AND attempt=$2 AND status='processing' RETURNING id",
                quote_id,
                attempt,
                key,
            )
            if changed and vehicle is not None:
                await c.execute(
                    """INSERT INTO quote_vehicles(quote_id,make,model,year) VALUES($1,$2,$3,$4)
                       ON CONFLICT (quote_id) DO UPDATE
                       SET make=EXCLUDED.make, model=EXCLUDED.model, year=EXCLUDED.year""",
                    quote_id,
                    vehicle.make,
                    vehicle.model,
                    vehicle.year,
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
