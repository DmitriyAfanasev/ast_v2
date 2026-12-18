"""Импорт истории без внешних моделей и недельный отбор профилей."""

import json
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import asyncpg
from pydantic import Field, TypeAdapter

from app.domain.generation_catalog import model_generations
from app.domain.taxonomy import BRANDS
from app.mail.notifications import is_login_notification
from app.providers.model_identity import catalog_models
from app.ready.models import Profile, Strict, fingerprint, key

ZONE = ZoneInfo("Europe/Samara")
profiles = TypeAdapter(list[Profile])


class Event(Strict):
    """Представляет одно обращение с любым числом запрошенных автомобилей."""

    id: str
    channel: str
    occurred: datetime
    success: bool
    items: list[Profile]
    link: str | None = None
    parent: str | None = None


class Override(Strict):
    """Фиксирует решение менеджера и его основание."""

    profile: Profile
    exclude: bool = False
    reason: str = Field(min_length=1)


class Correction(Strict):
    """Уточняет позиции или явную связь по непрозрачному ID."""

    id: str = Field(pattern="^[a-f0-9]{64}$")
    items: list[Profile]
    parent: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    ignored: bool = False


def start(day: date, days: int) -> datetime:
    """Возвращает начало включительного окна по Самаре."""
    return datetime.combine(day - timedelta(days=days - 1), time.min, ZONE)


def words(value: str) -> str:
    """Приводит имена и части URL к единой записи."""
    return re.sub(r"[\W_]+", " ", key(value)).strip()


@lru_cache(maxsize=1)
def names() -> dict[str, list[tuple[str, str, str]]]:
    """Индексирует разрешённые пары из действующих справочников."""
    table: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    aliases: dict[str, set[str]] = defaultdict(set)
    for alias, canonical in BRANDS.items():
        aliases[canonical].add(words(alias))
    for brand, model in sorted(catalog_models()):
        normalized = words(model)
        forms = {
            normalized,
            normalized.replace(" class", " класс"),
            normalized.replace(" class", " klass"),
        }
        if "-" in model:
            forms.add(words(model.replace("-", "")))
        for prefix in sorted(aliases[brand] | {words(brand)}):
            for form in sorted(forms):
                label = prefix + " " + form
                table[label.split()[0]].append((label, brand, model))
    return {k: sorted(v, key=lambda row: -len(row[0])) for k, v in table.items()}


def variants(brand: str, model: str, suffix: str) -> list[Profile]:
    """Читает только явные коды и комплектации из короткого фрагмента."""
    generations = model_generations(brand, model)
    codes = {
        c
        for g in generations
        for c in g.codes
        if not c.isdigit() and re.search(rf"\b{re.escape(c.casefold())}\b", suffix)
    }
    if brand == "Mercedes-Benz" and not codes:
        digit = re.match(r"(?:(?:long|лонг|кузов)\s+)?(\d{3})(?!\d|\s*(?:л с|км|квт))", suffix)
        if digit and any("W" + digit[1] in g.codes for g in generations):
            codes.add("W" + digit[1])
    trim = re.match(
        r"(?:\w{1,2}\d{2,3} )?(ultra|premium|gls|luxury|flagship|amg line advanced)\b", suffix
    )
    long_base = bool(re.match(r"(?:(?:[wv]?\d{3}|кузов)\s+){0,2}(long|лонг|lwb)\b", suffix))
    power = re.search(r"\b([1-9]\d{1,2}) л с\b", suffix)
    modifications: list[str | None] = []
    if brand == "Mercedes-Benz" and model in {"E-Class", "S-Class"}:
        indexes = re.findall(rf"\b{model[0].lower()} ?([23456]\d0)(?: (d|e))?\b", suffix)
        modifications.extend(
            (model[0] + " " + index + " " + fuel).strip() for index, fuel in indexes
        )
    if not modifications:
        modifications.append("Long" if long_base else None)
    return [
        Profile(
            brand=brand,
            model=model,
            generation=next(iter(codes)) if len(codes) == 1 else None,
            modification=mod,
            trim=trim[1].title() if trim else None,
            power_hp=Decimal(power[1]) if power else None,
        )
        for mod in modifications
    ]


def recognize(value: str) -> list[Profile]:
    """Извлекает подтверждённые названия и индексы без копирования текста."""
    tokens = words(value[:8000]).split()
    found: dict[str, Profile] = {}
    for i, word in enumerate(tokens):
        if word not in names():
            continue
        end = next(
            (j for j in range(i + 1, min(i + 16, len(tokens))) if tokens[j] in names()), i + 16
        )
        fragment = " ".join(tokens[i:end]) + " "
        for label, brand, model in names()[word]:
            if not fragment.startswith(label + " "):
                continue
            for item in variants(brand, model, fragment[len(label) :].strip()):
                found[item.id] = item
            break
    return [
        p
        for p in found.values()
        if p.variant or not any(q.family == p.family and q.variant for q in found.values())
    ]


HISTORY = """
SELECT mailbox,message_id,coalesce(received_at,created_at) occurred,status,
       coalesce(response_has_pdf,response_pdf IS NOT NULL) success,sender,subject,
       left(request_text,8000) body
FROM mail_messages WHERE category='request' AND NOT coalesce(incoming_automated,false)
AND coalesce(received_at,created_at) BETWEEN $1 AND $2
"""
WEB = """
SELECT q.id,q.created_at,q.url,q.status,v.make,v.model,v.year
FROM quotes q LEFT JOIN quote_vehicles v ON v.quote_id=q.id
WHERE q.created_at BETWEEN $1 AND $2
"""
UPSERT = """
INSERT INTO ready.demand(id,channel,occurred,outcome,success,link,items,quality)
VALUES($1,$2,$3,$4,$5,$6,$7,$8)
ON CONFLICT(id) DO UPDATE SET items=excluded.items,quality=excluded.quality
WHERE ready.demand.quality<excluded.quality OR (ready.demand.quality=excluded.quality
AND ready.demand.quality IN (1,2) AND ready.demand.items IS DISTINCT FROM excluded.items)
"""


async def backfill(
    db: asyncpg.Connection,
    now: datetime,
    days: int,
    apply: bool,
    corrections: list[Correction],
) -> dict[str, int]:
    """Повторяет импорт, сохраняя приоритет подтверждённых условий и ручных решений."""
    since = start(now.astimezone(ZONE).date(), days)
    counts = {"mail": 0, "web": 0, "unknown": 0, "changes": 0}
    async with db.transaction():
        for channel, sql in (("mail", HISTORY), ("web", WEB)):
            for row in await db.fetch(sql, since, now):
                link = None
                priority = 1
                if channel == "mail":
                    if is_login_notification(row["sender"] or "", row["subject"] or ""):
                        continue
                    identity = row["mailbox"] + "\x1f" + row["message_id"]
                    items = recognize((row["subject"] or "") + "\n" + (row["body"] or ""))
                    occurred, success = row["occurred"], row["success"]
                else:
                    identity = str(row["id"])
                    path = row["url"].split("?", 1)[0].split("#", 1)[0]
                    link = fingerprint(path)
                    occurred, success = row["created_at"], row["status"] == "ready"
                    items = recognize(unquote(path))
                    if row["make"] and row["model"]:
                        try:
                            items = [
                                Profile(
                                    brand=row["make"],
                                    model=row["model"],
                                    year_from=row["year"],
                                    year_to=row["year"],
                                )
                            ]
                            priority = 2
                        except ValueError:
                            pass
                identifier = fingerprint(identity)
                old = await db.fetchrow(
                    "SELECT quality,items FROM ready.demand WHERE id=$1", identifier
                )
                quality = priority if items else 0
                counts[channel] += 1
                counts["unknown"] += int(not items and (not old or not old["quality"]))
                counts["changes"] += int(
                    old is None
                    or old["quality"] < quality
                    or (
                        old["quality"] == quality
                        and quality in (1, 2)
                        and json.loads(old["items"]) != profiles.dump_python(items, mode="json")
                    )
                )
                if apply:
                    await db.execute(
                        UPSERT,
                        identifier,
                        channel,
                        occurred,
                        row["status"],
                        success,
                        link,
                        profiles.dump_json(items).decode(),
                        quality,
                    )
        for change in corrections:
            if apply:
                result = await db.execute(
                    """UPDATE ready.demand SET items=$2,parent=$3,
                    ignored=$4,quality=4 WHERE id=$1 AND ($3::text IS NULL OR
                    (channel='web' AND EXISTS(SELECT 1 FROM ready.demand WHERE id=$3 AND channel='mail')))""",
                    change.id,
                    profiles.dump_json(change.items).decode(),
                    change.parent,
                    change.ignored,
                )
                if result != "UPDATE 1":
                    raise ValueError("Неизвестный ключ обращения или неверная связь")
    return counts


async def history(db: asyncpg.Connection, now: datetime) -> list[Event]:
    """Читает обе выборки за один проход по индексу."""
    rows = await db.fetch(
        """SELECT id,channel,occurred,success,items,link,parent FROM ready.demand
        WHERE NOT ignored AND occurred BETWEEN $1 AND $2 ORDER BY occurred,id""",
        start(now.astimezone(ZONE).date(), 90),
        now,
    )
    return [event_from_row(dict(row)) for row in rows]


def event_from_row(row: dict[str, object]) -> Event:
    """Читает позиции из JSON обоих драйверов, сохраняя неполные обращения."""
    data = row["items"]
    try:
        items = (
            profiles.validate_json(data)
            if isinstance(data, str)
            else profiles.validate_python(data)
        )
    except ValueError:
        items = []
    return Event.model_validate({**row, "items": items})


def report(events: list[Event], day: date, days: int) -> dict[str, object]:
    """Считает обращения, уникальные объявления и покрытие одного окна."""
    rows = [e for e in events if e.occurred >= start(day, days)]
    result: dict[str, object] = {
        "requested_days": days,
        "dates": sorted({str(e.occurred.astimezone(ZONE).date()) for e in rows}),
        "requests": len({e.parent or e.id for e in rows}),
        "unknown_models": [e.id for e in rows if not e.items],
        "missing_versions": len({e.id for e in rows for p in e.items if not p.variant}),
    }
    for level in ("model", "version"):
        groups: dict[str, dict[str, Event]] = defaultdict(dict)
        for event in rows:
            for profile in event.items:
                if level == "version" and not profile.variant:
                    continue
                label = (
                    profile.family
                    if level == "model"
                    else profile.family + " " + key(profile.variant)
                )
                groups[label][event.id] = event
        ranking: list[dict[str, str | int | float]] = []
        for name, group in groups.items():
            requests = {e.parent or e.id for e in group.values()}
            successes = {e.parent or e.id for e in group.values() if e.success}
            ranking.append(
                {
                    "name": name,
                    "requests": len(requests),
                    "mail": sum(e.channel == "mail" for e in group.values()),
                    "web": sum(e.channel == "web" for e in group.values()),
                    "unique_links": len({e.link for e in group.values() if e.link}),
                    "with_pdf": round(len(successes) / len(requests), 4),
                }
            )
        result[level] = sorted(ranking, key=lambda r: (-int(r["requests"]), str(r["name"])))
    return result


def choose(
    events: list[Event],
    day: date,
    overrides: list[Override],
    limit: int,
) -> list[Profile]:
    """Сначала учитывает закрепления, затем спрос за 90 и 15 суток."""
    pinned = {o.profile.id: o.profile for o in overrides if not o.exclude}
    banned = {o.profile.id for o in overrides if o.exclude}
    if len(pinned) > limit or pinned.keys() & banned:
        raise ValueError("Проверьте лимит и противоречивые закрепления")
    groups: dict[str, Profile] = {}
    counts: dict[str, set[str]] = defaultdict(set)
    recent: dict[str, set[str]] = defaultdict(set)
    for event in events:
        if event.occurred < start(day, 90):
            continue
        for profile in event.items:
            if profile.id not in pinned and profile.id not in banned:
                groups[profile.id] = profile
                counts[profile.id].add(event.parent or event.id)
                if event.occurred >= start(day, 15):
                    recent[profile.id].add(event.parent or event.id)
    order = sorted(groups, key=lambda k: (-len(counts[k]), -len(recent[k]), k))
    return [*pinned.values(), *(groups[k] for k in order)][:limit]
