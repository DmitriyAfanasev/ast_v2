"""Отдельная очередь, возобновление после падения и планировщик по Самаре."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.ready import store
from app.ready.demand import ZONE
from app.ready.documents import issue
from app.ready.marketplaces import Parsers
from app.ready.models import Terms
from app.ready.selection import Page, select_offers
from app.ready.sources import Config, Feed

STREAM = "ast:ready:offers:v1"
GROUP = "ready"
LOCK = "hashtext('ast-ready-worker')"
log = logging.getLogger(__name__)


@dataclass
class Worker:
    """Обрабатывает по одному профилю, отдавая приоритет клиентским очередям."""

    db: asyncpg.Connection
    redis: Redis
    config: Config
    feed: Feed
    clock: Callable[[], datetime]
    demo: bool = False
    parsers: Parsers | None = None
    heartbeat: datetime | None = field(default=None, init=False)

    async def announce(self, service: str, db: asyncpg.Connection | None = None) -> None:
        """Передаёт состояние процесса и доступные каналы без токенов."""
        now = self.clock()
        if self.heartbeat and now - self.heartbeat < timedelta(seconds=30):
            return
        enabled = self.config.enabled(now) if self.config.markup is not None else []
        await (db or self.db).execute(
            """INSERT INTO ready.runtime VALUES($1,$2,$3,$4,$5)
            ON CONFLICT(service) DO UPDATE SET updated=$2,sources=$3,scheduled=$4,daily=$5""",
            service,
            now,
            enabled,
            self.config.scheduled(),
            self.config.start,
        )
        self.heartbeat = now

    async def keep_alive(self, db: asyncpg.Connection) -> None:
        """Обновляет состояние отдельным соединением во время длительной работы браузера."""
        while True:
            await self.announce("worker", db)
            await asyncio.sleep(30)

    async def manual(self) -> None:
        """Забирает запрос сайта в той же транзакции, что и новая ревизия."""
        now = self.clock()
        if not self.config.enabled(now) or self.config.markup is None:
            return
        async with self.db.transaction():
            await self.db.execute("SELECT pg_advisory_xact_lock(hashtext('ready-plan'))")
            await self.db.execute("""DELETE FROM ready.rechecks q USING ready.profiles p
              WHERE p.id=q.profile AND (NOT p.active OR q.requested<now()-interval '1 hour')""")
            rows = await self.db.fetch("""WITH requested AS (
                DELETE FROM ready.rechecks RETURNING profile,requested)
                SELECT q.profile FROM requested q JOIN ready.profiles p ON p.id=q.profile
                ORDER BY q.requested,p.priority""")
            if rows:
                terms = self.config.terms(now)
                for row in rows:
                    await store.schedule(self.db, now, terms, row["profile"])

    @property
    def stream(self) -> str:
        """Разделяет синтетические и рабочие доставки даже в одном Redis."""
        return STREAM + ":demo" if self.demo else STREAM

    async def busy(self) -> bool:
        """Проверяет реальные клиентские очереди, исключая зависшие старые задания."""
        return bool(
            await self.db.fetchval("""SELECT EXISTS(SELECT 1 FROM quotes WHERE
            status IN ('queued','processing') AND updated_at>now()-interval '1 hour')
            OR EXISTS(SELECT 1 FROM mail_messages WHERE status IN ('pending_processing','processing')
            AND updated_at>now()-interval '1 hour')""")
        )

    async def pages(self, job: store.Job, excluded: set[str]) -> list[Page]:
        """Продолжает с первой незавершённой пары площадки и города."""
        pages = []
        for source in job.terms.sources:
            cities = job.profile.cities or ("",)
            if source in job.terms.avtonika:
                # Автоника отдаёт страну целиком. Город сверяем по открытой карточке.
                cities = (", ".join(cities),)
            for city in cities:
                cached = await store.saved_page(self.db, job.run, source, city)
                if cached:
                    pages.append(cached)
                    continue
                stopped = await self.db.fetchval(
                    "SELECT paused_until>$2 FROM ready.sources WHERE source=$1",
                    source,
                    self.clock(),
                )
                avito_paused = False
                if stopped and source == "avito" and source in job.terms.avtonika:
                    avito_paused = await self.db.fetchval(
                        """SELECT http_status=429 FROM ready.pages
                        WHERE source='avito' AND http_status IS NOT NULL
                        ORDER BY fetched DESC LIMIT 1""",
                    )
                if stopped and not avito_paused:
                    page = Page(source, city, "paused", attempts=0)
                elif source in job.terms.parsers:
                    if not self.parsers:
                        raise RuntimeError("Не настроены парсеры каталога")
                    page = await self.parsers.read(
                        source,
                        job.profile,
                        city,
                        job.terms,
                        excluded,
                        avito_paused=avito_paused,
                        earlier=await store.earlier_equipment(self.db, job, source, city),
                    )
                else:
                    page = await self.feed.read(source, job.profile, city)
                await store.save_page(self.db, job.run, page, self.clock())
                pages.append(page)
                log.info(
                    "run=%s source=%s city=%s status=%s http=%s attempts=%s",
                    job.run,
                    source,
                    city,
                    page.status,
                    page.http,
                    page.attempts,
                )
        return pages

    async def execute(self, job: store.Job) -> None:
        """Не держит транзакцию во время чтения выгрузок или рендера."""
        if job.terms.demo != self.demo:
            raise ValueError("Разные контуры данных")
        if not job.staged:
            excluded = {
                r["normalized_name"]
                for r in await self.db.fetch("SELECT normalized_name FROM seller_exclusions")
            }
            pages = await self.pages(job, excluded)
            result = select_offers(pages, job.profile, job.terms, excluded, self.clock())
            if not any(p.status in ("ok", "partial", "empty") for p in pages):
                await self.db.execute(
                    """UPDATE ready.jobs SET state='failed',finished=$2,
                    report=$3,error='sources' WHERE run=$1""",
                    job.run,
                    self.clock(),
                    store.encode(result.summary()),
                )
                return
            await store.observe(self.db, job, result, self.clock())
            galleries = (
                await self.parsers.review(result, job.profile, pages, job.terms)
                if self.parsers and job.terms.parsers
                else None
            )
            docs = await asyncio.to_thread(
                issue,
                result,
                job.profile,
                job.terms,
                job.run,
                self.feed,
                galleries,
            )
            await store.stage(self.db, job, result, docs, self.clock())
        if await store.publish(self.db, job, self.clock()):
            log.info("Выпуск завершён run=%s", job.run)

    async def process(self, run: int) -> None:
        """Ограничивает число повторов и оставляет контрольные точки на сбое."""
        job = await store.claim(self.db, run, self.clock())
        if not job:
            return
        try:
            async with asyncio.timeout(self.config.job_seconds):
                await self.execute(job)
        except Exception as exc:
            log.exception("Сбой выпуска run=%s type=%s", run, type(exc).__name__)
            await self.db.execute(
                """UPDATE ready.jobs SET state=CASE WHEN attempts>=3
                THEN 'failed' WHEN state='staged' THEN 'staged' ELSE 'pending' END,
                dispatch_after=$2,error=$3 WHERE run=$1""",
                run,
                self.clock() + timedelta(minutes=1),
                type(exc).__name__,
            )

    async def dispatch(self) -> None:
        """Отправляет устойчивые ID из outbox. Потеря Redis исправляется после аренды."""
        try:
            await self.redis.xgroup_create(self.stream, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        for row in await self.db.fetch(
            """SELECT run FROM ready.jobs WHERE
                state IN ('pending','running','staged') AND dispatch_after<=$1 ORDER BY run LIMIT 20""",
            self.clock(),
        ):
            await self.redis.xadd(self.stream, {"run": str(row["run"])})
            await self.db.execute(
                "UPDATE ready.jobs SET dispatch_after=$2 WHERE run=$1",
                row["run"],
                self.clock() + timedelta(minutes=5),
            )

    async def step(self) -> bool:
        """Удерживает сеансовую блокировку до ACK, в том числе при повторной доставке."""
        if not await self.db.fetchval(f"SELECT pg_try_advisory_lock({LOCK})"):
            return False
        try:
            if not self.demo and self.heartbeat:
                await self.manual()
            if await self.busy():
                return False
            await self.dispatch()
            for cursor in ("0", ">"):
                messages: Any = await self.redis.xreadgroup(
                    GROUP,
                    "single",
                    {self.stream: cursor},
                    count=1,
                )
                if messages and messages[0][1]:
                    message_id, body = messages[0][1][0]
                    if body:
                        await self.process(int(body["run"]))
                    async with self.redis.pipeline(transaction=True) as batch:
                        batch.xack(self.stream, GROUP, message_id)
                        batch.xdel(self.stream, message_id)
                        await batch.execute()
                    return True
            return False
        finally:
            await self.db.execute(f"SELECT pg_advisory_unlock({LOCK})")

    async def plan(self, terms: Terms, target: str | None = None) -> list[int]:
        """Создаёт первый список без ожидания воскресенья."""
        if not await self.db.fetchval("SELECT exists(SELECT 1 FROM ready.profiles WHERE active)"):
            await store.refresh(
                self.db,
                self.clock(),
                self.config.policy().overrides,
                self.config.limit,
            )
        return await store.schedule(self.db, self.clock(), terms, target)

    async def tick(self) -> None:
        """Ставит сбор один раз в воскресенье по Самаре и независимо очищает старые данные."""
        await self.announce("scheduler")
        now = self.clock()
        local = now.astimezone(ZONE)
        ticks = {
            r["name"]: r["completed"].astimezone(ZONE)
            for r in await self.db.fetch("SELECT * FROM ready.ticks")
        }
        if "cleanup" not in ticks or now - ticks["cleanup"] >= timedelta(hours=1):
            await store.cleanup(self.db, now, True)
            await self.mark("cleanup", now)
        if local.isoweekday() != 7:
            return
        policy = self.config.policy()
        if policy.first_day is not None and local.date() < policy.first_day:
            return
        if local.time() >= min(self.config.weekly, self.config.start) and (
            "weekly" not in ticks or ticks["weekly"].date() < local.date()
        ):
            await store.refresh(self.db, now, policy.overrides, self.config.limit)
            await self.mark("weekly", now)
        # Сохраняем отметку предыдущих версий для защиты от повтора при обновлении.
        if local.time() < self.config.start or (
            "daily" in ticks and ticks["daily"].date() >= local.date()
        ):
            return
        if not self.config.enabled(now) or self.config.markup is None:
            return
        await self.plan(self.config.terms(now))
        await self.mark("daily", now)

    async def mark(self, name: str, now: datetime) -> None:
        """Фиксирует только успешно завершённый этап планирования."""
        await self.db.execute(
            """INSERT INTO ready.ticks VALUES($1,$2)
            ON CONFLICT(name) DO UPDATE SET completed=$2""",
            name,
            now,
        )
