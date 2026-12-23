"""Транзакционные переходы каталога в PostgreSQL."""

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg

from app.ready.demand import ZONE, Override, choose, history
from app.ready.documents import OFFER_LIFETIME, Document
from app.ready.models import Card, Info, Profile, Snapshot, Terms
from app.ready.selection import Page, Selection


@dataclass(frozen=True)
class Job:
    """Снимок параметров одной независимой ревизии."""

    run: int
    profile: Profile
    terms: Terms
    day: date
    attempts: int
    staged: bool


def encode(value: object) -> str:
    """Кодирует статистику с точными десятичными ценами и датами."""
    return json.dumps(value, default=str, ensure_ascii=False)


async def refresh(
    db: asyncpg.Connection,
    now: datetime,
    overrides: list[Override],
    limit: int,
) -> list[Profile]:
    """Атомарно фиксирует состав недели вместе с причинами закреплений."""
    day = now.astimezone(ZONE).date()
    selected = choose(await history(db, now), day, overrides, limit)
    reasons = {o.profile.id: o.reason for o in overrides}
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(hashtext('ready-plan'))")
        await db.execute("UPDATE ready.profiles SET active=false")
        for i, p in enumerate(selected + [o.profile for o in overrides if o.exclude]):
            await db.execute(
                """INSERT INTO ready.profiles VALUES($1,$2,$3,$4,$5,$6)
                ON CONFLICT(id) DO UPDATE SET priority=$3,reason=$4,active=$5,selected=$6""",
                p.id,
                p.model_dump_json(),
                i,
                reasons.get(p.id),
                i < len(selected),
                day,
            )
        await db.execute("""UPDATE ready.batches SET active=false FROM ready.runs r
            JOIN ready.profiles p ON p.id=r.profile WHERE r.id=run AND NOT p.active""")
    return selected


async def schedule(
    db: asyncpg.Connection,
    now: datetime,
    terms: Terms,
    target: str | None = None,
) -> list[int]:
    """Ставит задания и outbox одной транзакцией. Явная перепроверка создаёт ревизию."""
    day = now.astimezone(ZONE).date()
    ids = []
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(hashtext('ready-plan'))")
        rows = await db.fetch(
            """SELECT id,spec FROM ready.profiles WHERE active
            AND ($1::text IS NULL OR id=$1) ORDER BY priority""",
            target,
        )
        if target and not rows:
            raise ValueError("Нет такого активного профиля")
        for row in rows:
            run = await db.fetchval(
                """INSERT INTO ready.runs(day,profile,revision,spec,settings,created)
                SELECT $1,$2,coalesce(max(revision),0)+1,$3,$4,$5 FROM ready.runs
                WHERE day=$1 AND profile=$2 HAVING $6::boolean OR count(*)=0
                RETURNING id""",
                day,
                row["id"],
                row["spec"],
                terms.model_dump_json(),
                now,
                bool(target),
            )
            if run:
                if not target and not terms.demo:
                    await db.execute("DELETE FROM ready.rechecks WHERE profile=$1", row["id"])
                await db.execute(
                    "INSERT INTO ready.jobs(run,dispatch_after) VALUES($1,$2)", run, now
                )
                ids.append(run)
    return ids


async def claim(db: asyncpg.Connection, run: int, now: datetime) -> Job | None:
    """Захватывает задание под блокировкой воркера и допускает повтор после падения."""
    row = await db.fetchrow(
        """UPDATE ready.jobs j SET attempts=j.attempts+1,
        state=CASE WHEN state='staged' THEN state ELSE 'running' END, error=NULL
        FROM ready.runs r WHERE r.id=j.run AND j.run=$1 AND state IN ('pending','running','staged')
        RETURNING r.spec,r.settings,r.day,j.attempts,j.state""",
        run,
    )
    if not row:
        return None
    job = Job(
        run,
        Profile.model_validate_json(row["spec"]),
        Terms.model_validate_json(row["settings"]),
        row["day"],
        row["attempts"],
        row["state"] == "staged",
    )
    return job if await current(db, job, now) else None


async def current(db: asyncpg.Connection, job: Job, now: datetime) -> bool:
    """Проверяет актуальность ревизии, включая повторную проверку перед публикацией."""
    ok = await db.fetchval(
        """SELECT active AND $2=(SELECT id FROM ready.runs
        WHERE profile=$1 ORDER BY day DESC, revision DESC LIMIT 1)
        FROM ready.profiles WHERE id=$1""",
        job.profile.id,
        job.run,
    )
    if not ok or job.day != now.astimezone(ZONE).date():
        await db.execute(
            "UPDATE ready.jobs SET state='obsolete',finished=$2 WHERE run=$1", job.run, now
        )
        return False
    return True


async def earlier_equipment(
    db: asyncpg.Connection,
    job: Job,
    source: str,
    city: str,
) -> dict[str, Card]:
    """Читает опции последней успешной выдачи того же профиля за семь дней."""
    rows = await db.fetch(
        """WITH previous AS (
            SELECT p.payload FROM ready.pages p JOIN ready.runs r ON r.id=p.run
            WHERE r.profile=$1 AND p.run<$2 AND p.source=$3 AND p.city=$4
              AND p.status IN ('ok','partial') AND p.payload IS NOT NULL
              AND p.fetched>now()-interval '7 days'
            ORDER BY p.run DESC LIMIT 1
        )
        SELECT card FROM previous,
            LATERAL jsonb_array_elements((payload->'results') || (payload->'checks')) card
        WHERE jsonb_array_length(card->'equipment')>0
        ORDER BY (card->>'observed')::timestamptz""",
        job.profile.id,
        job.run,
        source,
        city,
    )
    cards: dict[str, Card] = {}
    for row in rows:
        card = Card.model_validate_json(row["card"])
        cards[card.external_id] = card
    return cards


async def saved_page(
    db: asyncpg.Connection,
    run: int,
    source: str,
    city: str,
) -> Page | None:
    """Возвращает сохранённый результат уже выполненного этапа."""
    row = await db.fetchrow(
        "SELECT * FROM ready.pages WHERE run=$1 AND source=$2 AND city=$3", run, source, city
    )
    if not row:
        return None
    return Page(
        source,
        city,
        row["status"],
        Snapshot.model_validate_json(row["payload"]) if row["payload"] else None,
        row["http_status"],
        row["attempts"],
    )


async def save_page(
    db: asyncpg.Connection,
    run: int,
    page: Page,
    now: datetime,
) -> None:
    """Фиксирует контрольную точку и остановку площадки вместе."""
    async with db.transaction():
        if page.pause:
            await db.execute(
                """INSERT INTO ready.sources VALUES($1,$2,$3)
                ON CONFLICT(source) DO UPDATE SET paused_until=greatest(ready.sources.paused_until,$2),
                reason=$3""",
                page.source,
                page.pause,
                page.status,
            )
        await db.execute(
            """INSERT INTO ready.pages VALUES($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT DO NOTHING""",
            run,
            page.source,
            page.city,
            page.status,
            page.http,
            page.attempts,
            now,
            page.data.model_dump_json() if page.data else None,
        )


async def observe(
    db: asyncpg.Connection,
    job: Job,
    result: Selection,
    now: datetime,
) -> None:
    """Записывает цены и сразу отзывает старые КП при явном изменении."""
    async with db.transaction():
        for (link, stage), c in result.observations.items():
            vehicle = c.vehicle(link.split(":")[0])
            checked = c.observed if stage == "check" else None
            await db.execute(
                "INSERT INTO ready.vehicles VALUES($1,$2) ON CONFLICT DO NOTHING",
                vehicle,
                c.observed,
            )
            await db.execute(
                """INSERT INTO ready.listings VALUES($1,$2,$3,$3,$4,$5,$6)
                ON CONFLICT(id) DO UPDATE SET vehicle=$2,last_seen=$3,
                checked=coalesce($4,ready.listings.checked),status=$5,details=$6
                WHERE ready.listings.last_seen<=$3""",
                link,
                vehicle,
                c.observed,
                checked,
                c.status,
                c.model_dump_json(exclude={"vin", "vehicle_key"}),
            )
            await db.execute(
                """INSERT INTO ready.observations VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                ON CONFLICT DO NOTHING""",
                job.run,
                link,
                stage,
                vehicle,
                c.observed,
                c.price,
                c.vat.value,
                c.in_stock,
                c.published or c.admitted,
                "published" if c.published else "admitted" if c.admitted else None,
            )
            if c.observed > now:
                continue
            await db.execute(
                """UPDATE ready.documents SET revoked=$1 WHERE revoked IS NULL
                AND checked<=$2 AND ((vehicle=$3 AND $4::boolean) OR
                (listing=$5 AND ($6::boolean OR price<>$7 OR metadata->>'vat'<>$8)))""",
                now,
                c.observed,
                vehicle,
                c.status == "sold",
                link,
                c.status == "removed" or c.in_stock is False or c.damaged is True,
                c.price if c.currency == "RUB" and c.price_type == "full" else None,
                c.vat.value if c.vat.value != "unknown" else None,
            )


async def stage(
    db: asyncpg.Connection,
    job: Job,
    result: Selection,
    docs: list[Document],
    now: datetime,
) -> None:
    """Сохраняет весь проверенный комплект до переключения сайта."""
    async with db.transaction():
        await db.execute("INSERT INTO ready.batches(run,created) VALUES($1,$2)", job.run, now)
        for pos, doc in enumerate(docs, 1):
            await db.execute(
                """INSERT INTO ready.documents(run,position,vehicle,listing,checked,
                price,total,metadata,checksum,path,content,seller,valid_until)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)""",
                job.run,
                pos,
                doc.vehicle,
                doc.listing,
                doc.checked,
                doc.price,
                doc.total,
                doc.info.model_dump_json(),
                doc.checksum,
                doc.path,
                doc.content,
                doc.seller,
                doc.expires,
            )
        details = result.summary()
        details["offers"] = len(docs)
        await db.execute(
            "UPDATE ready.jobs SET state='staged',report=$2 WHERE run=$1", job.run, encode(details)
        )


async def publish(db: asyncpg.Connection, job: Job, now: datetime) -> bool:
    """Атомарно публикует только целую свежую ревизию, сохраняя прошлую при отказе."""
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(hashtext('ready-plan'))")
        if not await current(db, job, now):
            return False
        raw = await db.fetchval(
            "SELECT report FROM ready.jobs WHERE run=$1 AND state='staged'", job.run
        )
        if not raw:
            return False
        report = json.loads(raw)
        rows = await db.fetch(
            """SELECT content,checksum,checked,valid_until FROM ready.documents WHERE run=$1""",
            job.run,
        )
        if len(rows) != report["offers"] or any(
            not r["content"]
            or hashlib.sha256(r["content"]).hexdigest() != r["checksum"]
            or r["checked"] <= now - timedelta(hours=24)
            or (r["valid_until"] is not None and r["valid_until"] <= now)
            for r in rows
        ):
            raise ValueError("Повреждён или просрочен выпуск")
        if rows:
            await db.execute(
                """UPDATE ready.batches SET active=false FROM ready.runs r
                WHERE r.id=run AND r.profile=$1 AND active""",
                job.profile.id,
            )
            await db.execute(
                "UPDATE ready.batches SET active=true,published=$2 WHERE run=$1", job.run, now
            )
        await db.execute(
            """INSERT INTO ready.stats VALUES($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT(day,profile) DO UPDATE SET run=$3,sample=$4,minimum=$5,median=$6,details=$7""",
            job.day,
            job.profile.id,
            job.run,
            report["sample"],
            Decimal(report["minimum"]) if report["minimum"] else None,
            Decimal(report["median"]) if report["median"] else None,
            raw,
        )
        await db.execute(
            "UPDATE ready.jobs SET state='done',finished=$2,error=NULL WHERE run=$1", job.run, now
        )
    return True


async def exported(db: asyncpg.Connection) -> list[Document]:
    """Получает единый снимок доступных на сайте файлов."""
    rows = await db.fetch("SELECT * FROM ready.current_offers ORDER BY priority,position")
    return [
        Document(
            info=Info.model_validate_json(r["metadata"]),
            **{k: r[k] for k in Document.model_fields if k != "info"},
        )
        for r in rows
    ]


async def cleanup(db: asyncpg.Connection, now: datetime, apply: bool) -> list[str]:
    """Удаляет только истёкшие рабочие данные. Дневные агрегаты сохраняются."""
    cutoff = now - OFFER_LIFETIME
    async with db.transaction():
        paths = await db.fetch(
            "SELECT path FROM ready.documents WHERE checked<=$1 AND NOT expired", cutoff
        )
        if apply:
            await db.execute(
                """UPDATE ready.documents SET expired=true,content=NULL,metadata='{}',
                seller='' WHERE checked<=$1 AND NOT expired""",
                cutoff,
            )
            await db.execute("UPDATE ready.pages SET payload=NULL WHERE fetched<=$1", cutoff)
            await db.execute("UPDATE ready.listings SET details=NULL WHERE last_seen<=$1", cutoff)
            await db.execute(
                """UPDATE ready.batches SET active=false WHERE active AND NOT EXISTS
                (SELECT 1 FROM ready.documents d WHERE d.run=ready.batches.run AND NOT expired
                 AND revoked IS NULL AND coalesce(valid_until,checked + interval '24 hours')>$1)""",
                now,
            )
            await db.execute(
                """UPDATE ready.documents d SET revoked=$1 WHERE revoked IS NULL
                AND EXISTS (SELECT 1 FROM seller_exclusions WHERE normalized_name=d.seller)""",
                now,
            )
    return [r["path"] for r in paths]


async def statistics(db: asyncpg.Connection, day: date) -> dict[str, Any]:
    """Разделяет сдвиг медианы и изменение цены конкретной машины."""
    rows = await db.fetch(
        """SELECT DISTINCT ON (r.profile) r.profile,r.id,j.state,j.report,j.error,
        j.finished-r.created AS duration,b.published,
        (SELECT count(*) FROM ready.current_offers o WHERE o.profile=r.profile) AS active
        FROM ready.runs r JOIN ready.jobs j ON j.run=r.id LEFT JOIN ready.batches b ON b.run=r.id
        WHERE r.day=$1 ORDER BY r.profile,r.revision DESC""",
        day,
    )
    data = []
    for row in rows:
        stat = dict(row)
        stat["report"] = json.loads(row["report"] or "{}")
        for days in (7, 30):
            stat[f"median_delta_{days}"] = await db.fetchval(
                """SELECT a.median-b.median
                FROM ready.stats a JOIN ready.stats b USING(profile)
                WHERE a.profile=$1 AND a.day=$2 AND b.day=$3""",
                row["profile"],
                day,
                day - timedelta(days=days),
            )
            stat[f"changes_{days}"] = [
                dict(r)
                for r in await db.fetch(
                    """SELECT a.vehicle,
                min(a.price)-min(b.price) AS delta FROM ready.observations a
                JOIN ready.stats s ON s.profile=$1 AND s.day=$2
                JOIN ready.observations b ON b.run=s.run AND a.vehicle=b.vehicle AND a.vat=b.vat
                WHERE a.run=$3 AND a.stage='check' AND b.stage='check'
                AND a.available AND b.available GROUP BY a.vehicle""",
                    row["profile"],
                    day - timedelta(days=days),
                    row["id"],
                )
            ]
        data.append(stat)
    return {
        "day": day,
        "profiles": data,
        "counts": {i: sum(r["active"] == i for r in rows) for i in range(4)},
    }
