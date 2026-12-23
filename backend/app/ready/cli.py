"""Локальные команды и точки входа сервиса готовых предложений."""

import argparse
import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import httpx
from dishka import Provider, Scope, make_async_container, provide
from pydantic import TypeAdapter
from redis.asyncio import Redis

from app.core.config import RuntimeSettings, get_settings
from app.core.logging import configure_logging
from app.infra.redis_adapters import RedisCache
from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoProvider
from app.providers.avtonika import AvtonikaProvider
from app.providers.base import Provider as MarketplaceProvider
from app.providers.drom import DromProvider
from app.providers.registry import get_provider
from app.ready import demo, store
from app.ready.avtonika import CatalogSearch
from app.ready.demand import (
    ZONE,
    Correction,
    MailSample,
    Override,
    backfill,
    history,
    import_mail,
    profiles,
    report,
)
from app.ready.documents import export
from app.ready.marketplaces import Parsers
from app.ready.models import Source
from app.ready.sources import ApprovedFeed, Config
from app.ready.worker import Worker
from app.services.result_cache import AnalysisCache

log = logging.getLogger(__name__)


def clock() -> datetime:
    """Возвращает текущее время UTC."""
    return datetime.now(UTC)


class Services(Provider):
    """Владеет отдельными соединениями каталога без почтовых клиентов."""

    @provide(scope=Scope.APP)
    async def worker(self) -> AsyncIterator[Worker]:
        """Закрывает соединения при завершении команды и освобождает аренды."""
        config = Config()
        runtime = RuntimeSettings()
        settings = get_settings()
        db = await asyncpg.connect(runtime.database_url)
        try:
            async with (
                Redis.from_url(runtime.queue_url, decode_responses=True) as redis,
                Redis.from_url(runtime.queue_url) as cache,
                httpx.AsyncClient(trust_env=False) as client,
                aclosing(AvitoProvider(settings, stop_on_restriction=True)) as avito,
            ):

                def factory(source: Source) -> MarketplaceProvider:
                    """Создаёт независимый набор ссылок для каждой выдачи."""
                    if source in config.avtonika_sources:
                        reader = (
                            avito
                            if source == "avito"
                            else AutoRuProvider()
                            if source == "auto_ru"
                            else DromProvider(require_active=True, preload_details=False)
                        )
                        return CatalogSearch(
                            source,
                            AvtonikaProvider(),
                            reader.get_listing_by_url,
                            config.interval,
                        )
                    return get_provider(source, avito=avito, ready=True)

                yield Worker(
                    db,
                    redis,
                    config,
                    ApprovedFeed(config, client, clock),
                    clock,
                    parsers=Parsers(
                        config,
                        settings,
                        factory,
                        clock,
                        gallery_cache=AnalysisCache(
                            RedisCache(cache, prefix="ast:ready:photos:"),
                            settings.codex_photo_model,
                            settings.codex_photo_reasoning_effort,
                        ),
                    ),
                )
        finally:
            await db.close()


async def seed(worker: Worker) -> list[int]:
    """Демонстрирует весь путь в выделенной локальной БД с суффиксом _demo."""
    db = worker.db
    if not (await db.fetchval("SELECT current_database()")).endswith("_demo"):
        raise ValueError("Для демо нужна отдельная БД с суффиксом _demo")
    if await db.fetchval("""SELECT EXISTS(SELECT 1 FROM quotes) OR
        EXISTS(SELECT 1 FROM mail_messages) OR EXISTS(SELECT 1 FROM ready.runs
        WHERE settings->>'demo'!='true')"""):
        raise ValueError("В демонстрационной БД обнаружены рабочие заявки")
    now = worker.clock()
    worker.demo = True
    worker.feed = demo.DemoFeed(now)
    for event in demo.requests(now):
        await db.execute(
            """INSERT INTO ready.demand(id,channel,occurred,outcome,success,items,quality)
            VALUES($1,$2,$3,'demo',$4,$5,4) ON CONFLICT(id) DO UPDATE SET occurred=$3""",
            event.id,
            event.channel,
            now,
            event.success,
            profiles.dump_json(event.items).decode(),
        )
    pinned = [Override(profile=p, reason="Демо") for p in (demo.MERCEDES, demo.CITIES, demo.BMW)]
    await store.refresh(db, now, pinned, 3)
    return await store.schedule(db, now, demo.DEMO_TERMS)


async def run(worker: Worker, args: argparse.Namespace) -> object:
    """Выполняет административную команду и возвращает безопасную сводку."""
    db, config, now = worker.db, worker.config, worker.clock()
    day = now.astimezone(ZONE).date()
    command = args.command
    if command == "import-mail":
        samples = TypeAdapter(list[MailSample]).validate_json(args.file.read_bytes())
        return {"new": await import_mail(db, samples, now, args.apply)}
    if command == "import":
        changes = (
            TypeAdapter(list[Correction]).validate_json(args.file.read_bytes()) if args.file else []
        )
        return await backfill(db, now, args.days, args.apply, changes)
    if command == "report":
        events = await history(db, now)
        return [report(events, day, n) for n in (15, 90)]
    if command == "stats":
        return await store.statistics(db, day)
    if command == "profiles":
        if args.apply:
            await store.refresh(db, now, config.policy().overrides, config.limit)
        return [
            dict(row) for row in await db.fetch("SELECT * FROM ready.profiles ORDER BY priority")
        ]
    if command == "cleanup":
        return await store.cleanup(db, now, args.apply)
    if command == "resume":
        if args.apply:
            await db.execute("DELETE FROM ready.sources WHERE source=$1", args.source)
        return [dict(r) for r in await db.fetch("SELECT * FROM ready.sources")]
    if command == "scheduler":
        if not config.scheduled():
            return "Расписание отключено"
        while config.scheduled():
            await worker.tick()
            await asyncio.sleep(30)
        return "Расписание остановлено"
    if command == "worker":
        async with (
            aclosing(await asyncpg.connect(RuntimeSettings().database_url)) as monitor,
            asyncio.TaskGroup() as tasks,
        ):
            await worker.announce("worker", monitor)
            tasks.create_task(worker.keep_alive(monitor))
            while True:
                if not await worker.step():
                    await asyncio.sleep(3)
    if command == "republish":
        async with db.transaction():
            await db.execute(
                """UPDATE ready.jobs SET state='staged',dispatch_after=$2,attempts=0
                WHERE run=$1 AND state='failed' AND EXISTS(
                SELECT 1 FROM ready.batches WHERE run=$1 AND published IS NULL)""",
                args.run,
                now,
            )
    if command == "demo":
        await seed(worker)
    if command in ("run", "recheck"):
        await worker.plan(config.terms(now), args.profile if command == "recheck" else None)
    if command != "export":
        while await worker.step():
            pass
    if command in ("export", "demo", "republish"):
        docs = await store.exported(db)
        await asyncio.to_thread(export, config.output, docs)
        return {"index": str(config.output / "index.csv"), "documents": len(docs)}
    return await store.statistics(db, day)


def arguments() -> argparse.Namespace:
    """Разделяет безопасный просмотр и явное применение изменений."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "worker", "scheduler", "stats", "report", "export", "demo"):
        sub.add_parser(name)
    for name in ("cleanup", "import", "import-mail", "profiles", "resume"):
        cmd = sub.add_parser(name)
        mode = cmd.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--dry-run", action="store_true")
        if name == "import-mail":
            cmd.add_argument("--file", type=Path, required=True)
        if name == "import":
            cmd.add_argument("--days", type=int, default=90)
            cmd.add_argument("--file", type=Path)
        if name == "resume":
            cmd.add_argument("source", choices=["avito", "auto_ru", "drom"])
    sub.add_parser("recheck").add_argument("profile")
    sub.add_parser("republish").add_argument("run", type=int)
    return parser.parse_args()


async def main() -> None:
    """Запускает выбранную команду в собственном контейнере Dishka."""
    args = arguments()
    configure_logging("ready")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    container = make_async_container(Services())
    try:
        worker = await container.get(Worker)
        print(store.encode(await run(worker, args)))
    finally:
        await container.close()


if __name__ == "__main__":
    asyncio.run(main())
