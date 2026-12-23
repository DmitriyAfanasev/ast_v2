"""Чтение сайта и безопасная постановка ручных перепроверок."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ready.demand import ZONE, Event, event_from_row, start
from app.ready.market import CheckedPrice, MarketEstimate, estimate
from app.ready.models import Card, Profile, PublicInfo, Strict, Terms
from app.ready.preview import preview_jpeg
from app.ready.selection import Selection, evaluate


class PublicOffer(PublicInfo):
    """Добавляет стоимость, версию и точные границы действия документа."""

    run: int
    position: int
    checked: datetime
    expires: datetime
    total: Decimal


class Offer(PublicOffer):
    """Полная карточка для администратора с адресом исходного объявления."""

    source: str
    coverage: dict[str, str]
    url: str

    def public(self) -> PublicOffer:
        """Передаёт менеджеру только поля публичной карточки."""
        return PublicOffer.model_validate(self.model_dump(include=set(PublicOffer.model_fields)))


class Demand(Strict):
    """Показывает обращения на единый профиль за два периода."""

    count_90: int
    count_15: int
    mail: int
    web: int


class Summary(Strict):
    """Сводит спрос и состояние последнего сбора в одной строке."""

    id: str
    name: str
    variant: str
    area: str
    colors: list[str]
    year_from: int | None
    year_to: int | None
    mileage: int
    days: int
    demand: Demand
    state: str
    offers: int
    last_checked: datetime | None
    sample: int | None
    minimum: Decimal | None
    median: Decimal | None
    delta_7: Decimal | None
    delta_30: Decimal | None
    coverage: dict[str, str]
    pinned: bool


class Overview(Strict):
    """Публикует только агрегированные сведения без идентификаторов клиентов."""

    profiles: list[Summary]
    requests: int
    unknown: int
    first: datetime | None
    last: datetime | None
    worker: bool
    daily: str | None
    sources: list[str]

    def public(self) -> "Overview":
        """Скрывает перечень площадок и разбивку по ним во всех профилях."""
        profiles = [item.model_copy(update={"coverage": {}}) for item in self.profiles]
        return self.model_copy(update={"sources": [], "profiles": profiles})


class CollectionRequest(Strict):
    """Возвращает число профилей, принятых в очередь ручного сбора."""

    queued: int


def demand(events: list[Event], now: datetime) -> dict[str, Demand]:
    """Считает уникальные заявки по марке и модели независимо от комплектации."""
    rows: dict[str, dict[str, Event]] = {}
    for event in events:
        for item in event.items:
            rows.setdefault(item.family, {})[event.id] = event
    since = start(now.astimezone(ZONE).date(), 15)
    return {
        k: Demand(
            count_90=len({e.parent or e.id for e in group.values()}),
            count_15=len({e.parent or e.id for e in group.values() if e.occurred >= since}),
            mail=sum(e.channel == "mail" for e in group.values()),
            web=sum(e.channel == "web" for e in group.values()),
        )
        for k, group in rows.items()
    }


SUMMARY_SQL = """
SELECT p.id,p.spec,p.reason IS NOT NULL pinned,
       CASE WHEN q.profile IS NOT NULL THEN 'requested' ELSE coalesce(j.state,'waiting') END state,
       CASE WHEN q.profile IS NULL THEN coalesce(j.report->'coverage',
           (SELECT jsonb_object_agg(pg.source || '/' || coalesce(nullif(pg.city,''),'РФ'),pg.status)
            FROM ready.pages pg WHERE pg.run=r.id)) END coverage,
       (SELECT count(*) FROM ready.current_offers o WHERE o.profile=p.id) offers,
       (SELECT max(d.checked) FROM ready.documents d JOIN ready.runs r ON d.run=r.id
         WHERE r.profile=p.id AND NOT d.expired) last_checked,
       s.sample,s.minimum,s.median,s.median-a.median delta_7,s.median-b.median delta_30
FROM ready.profiles p
LEFT JOIN ready.rechecks q ON q.profile=p.id
LEFT JOIN LATERAL (SELECT id,day FROM ready.runs WHERE profile=p.id
                   ORDER BY day DESC, revision DESC LIMIT 1) r ON true
LEFT JOIN ready.jobs j ON j.run=r.id
LEFT JOIN ready.stats s ON s.run=r.id
LEFT JOIN ready.stats a ON a.profile=p.id AND a.day=r.day-7
LEFT JOIN ready.stats b ON b.profile=p.id AND b.day=r.day-30
WHERE p.active ORDER BY p.priority
"""


class Catalog:
    """Изолирует операции сайта с PostgreSQL от HTTP-обработчиков."""

    def __init__(self, session: AsyncSession) -> None:
        """Получает сессию текущего запроса."""
        self.session = session

    async def current(self) -> list[Offer]:
        """Возвращает только доступные сейчас документы без адресов хранилища."""
        rows = await self.session.execute(
            text("""SELECT o.run,o.position,o.metadata,o.total,o.checked,o.expires,
                           r.spec->>'model' AS model
            FROM ready.current_offers o JOIN ready.runs r ON r.id=o.run
            ORDER BY o.priority,o.position"""),
        )
        return [
            Offer.model_validate(
                {
                    **r.metadata,
                    "model": r.model or r.metadata["model"],
                    "total": r.total,
                    "run": r.run,
                    "position": r.position,
                    "checked": r.checked,
                    "expires": r.expires,
                }
            )
            for r in rows
        ]

    async def market(self) -> list[MarketEstimate]:
        """Сравнивает текущие КП только с повторно проверенными ценами их же выпуска."""
        now = datetime.now(UTC)
        excluded = set(
            await self.session.scalars(text("SELECT normalized_name FROM seller_exclusions")),
        )
        rows = await self.session.execute(
            text("""
                SELECT o.run,o.listing,o.vehicle,l.details,r.spec,r.settings,d.position,d.total,
                       b.published
                FROM ready.observations o
                JOIN ready.runs r ON r.id=o.run
                JOIN ready.batches b ON b.run=o.run
                JOIN ready.listings l ON l.id=o.listing AND l.vehicle=o.vehicle
                    AND l.last_seen=o.observed
                LEFT JOIN ready.current_offers d ON d.run=o.run AND d.listing=o.listing
                WHERE o.stage='check' AND o.run IN (SELECT run FROM ready.current_offers)
                  AND l.status='active' AND l.details IS NOT NULL
                ORDER BY o.run,d.position,o.listing
            """),
        )
        checked: dict[int, list[CheckedPrice]] = {}
        targets: list[tuple[int, int, Decimal, CheckedPrice]] = []
        for row in rows:
            terms = Terms.model_validate(row.settings)
            if terms.demo:
                continue
            pick = evaluate(
                row.listing.split(":", 1)[0],
                Card.model_validate(row.details),
                Profile.model_validate(row.spec),
                terms,
                excluded,
                min(now, row.published),
                Selection(),
            )
            if pick is None:
                continue
            item = CheckedPrice(row.vehicle, pick.card, pick.gross)
            checked.setdefault(row.run, []).append(item)
            if row.position is not None:
                targets.append((row.run, row.position, row.total, item))
        return [
            estimate(run, position, total, target, checked[run])
            for run, position, total, target in targets
        ]

    async def file(self, run: int, position: int) -> bytes | None:
        """Проверяет доступность и checksum каждой запрошенной версии."""
        row = (
            await self.session.execute(
                text("""SELECT content,checksum FROM ready.current_offers
              WHERE run=:run AND position=:position"""),
                {"run": run, "position": position},
            )
        ).one_or_none()
        if not row or sha256(row.content).hexdigest() != row.checksum:
            return None
        return bytes(row.content)

    async def preview(self, run: int, position: int) -> bytes | None:
        """Показывает фото только пока сам документ доступен для скачивания."""
        content = await self.file(run, position)
        if not content:
            return None
        return await asyncio.to_thread(preview_jpeg, content)

    async def overview(self) -> Overview:
        """Показывает менеджеру охват истории и состояние каждого профиля."""
        now = datetime.now(UTC)
        events = [
            event_from_row(dict(r))
            for r in (
                await self.session.execute(
                    text(
                        """SELECT id,channel,occurred,success,items,link,parent FROM ready.demand
            WHERE NOT ignored AND occurred BETWEEN :since AND now() ORDER BY occurred"""
                    ),
                    {"since": start(now.astimezone(ZONE).date(), 90)},
                )
            ).mappings()
        ]
        counts = demand(events, now)
        runtime = {
            r.service: r
            for r in await self.session.execute(
                text("SELECT * FROM ready.runtime WHERE updated>now()-interval '2 minutes'")
            )
        }
        worker = runtime.get("worker")
        scheduler = runtime.get("scheduler")
        summaries = []
        for row in await self.session.execute(text(SUMMARY_SQL)):
            p = Profile.model_validate(row.spec)
            summaries.append(
                Summary(
                    id=row.id,
                    name=p.brand + " " + p.model,
                    variant=p.variant,
                    area=", ".join(p.cities) or "Россия",
                    colors=list(p.colors),
                    year_from=p.year_from,
                    year_to=p.year_to,
                    mileage=p.max_mileage_km,
                    days=p.recent_days,
                    demand=counts.get(p.family, Demand(count_90=0, count_15=0, web=0, mail=0)),
                    state=row.state,
                    offers=row.offers,
                    last_checked=row.last_checked,
                    sample=row.sample,
                    minimum=row.minimum,
                    median=row.median,
                    delta_7=row.delta_7,
                    delta_30=row.delta_30,
                    pinned=row.pinned,
                    coverage=row.coverage or {},
                )
            )
        return Overview(
            profiles=summaries,
            requests=len({e.parent or e.id for e in events}),
            unknown=sum(not e.items for e in events),
            first=events[0].occurred if events else None,
            last=events[-1].occurred if events else None,
            worker=worker is not None,
            daily=scheduler.daily.strftime("%H:%M") if scheduler and scheduler.scheduled else None,
            sources=worker.sources if worker else [],
        )

    async def request_check(self, profile: str) -> bool:
        """Ставит одну перепроверку при активном воркере и наличии разрешений."""
        return bool(await self.enqueue(profile))

    async def enqueue(self, profile: str | None = None) -> int:
        """Атомарно запрашивает один профиль или весь список без повторов текущего сбора."""
        async with self.session.begin():
            await self.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('ready-plan'))"))
            queued = await self.session.execute(
                text("""INSERT INTO ready.rechecks(profile,requested)
                SELECT p.id,now() FROM ready.profiles p
                WHERE p.active AND (p.id=:id OR (CAST(:id AS text) IS NULL
                    AND NOT EXISTS (SELECT 1 FROM ready.rechecks)
                    AND NOT EXISTS (SELECT 1 FROM ready.jobs
                        WHERE state IN ('pending','running','staged'))))
                AND EXISTS (SELECT 1 FROM ready.runtime
                  WHERE service='worker' AND updated>now()-interval '2 minutes' AND cardinality(sources)>0)
                AND NOT EXISTS (SELECT 1 FROM ready.runs r JOIN ready.jobs j ON r.id=j.run
                    WHERE r.profile=p.id AND (r.created>now()-interval '5 minutes'
                        OR j.state IN ('pending','running','staged')))
                ON CONFLICT DO NOTHING RETURNING profile"""),
                {"id": profile},
            )
            return len(queued.all())
