"""Поиск объявлений Авито через Автонику и проверка актуальности карточек."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from app.catalog.model_identity import avito_escalade_v
from app.core.config import get_settings
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.generations import split_generation
from app.domain.location import includes_central_district
from app.domain.publication import is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.domain.seller_type import SELLER_TYPE_FIELD, SellerType, has_legal_form
from app.parsers.base import avito_description_equipment, mask_contacts
from app.providers.base import ProviderUnavailable, matches
from app.quotes.links import resolve_link

log = logging.getLogger(__name__)

_AVTONIKA_MODELS = {
    ("Mercedes-Benz", "GLE Coupe"): "GLE-класс Coupe",
    ("Mercedes-Benz", "GLC Coupe"): "GLC-класс Coupe",
}


class AvtonikaAd(BaseModel):
    """Описывает данные одного объявления из выдачи агрегатора.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar id: Идентификатор записи.
    :ivar marka: Марка по данным источника.
    :ivar model: Модель автомобиля.
    :ivar price: Цена автомобиля.
    :ivar url: Адрес ресурса.
    :ivar dt: Дата публикации по данным Автоники.
    :ivar year: Год выпуска автомобиля.
    :ivar run: Пробег в единицах runUnit.
    :ivar runUnit: Единица пробега.
    :ivar horse: Мощность в л. с.
    :ivar enginevolLiters: Объём двигателя в литрах.
    :ivar fuel: Вид топлива.
    :ivar transmission: Тип коробки передач.
    :ivar drive: Тип привода.
    :ivar body: Тип кузова.
    :ivar wheel: Расположение руля.
    :ivar color: Цвет кузова.
    :ivar region: Регион объявления.
    :ivar info: Описание объявления от продавца.
    :ivar photos: Ссылки на фотографии автомобиля.
    :ivar complect: Комплектация по данным источника.
    :ivar modification: Модификация автомобиля.
    :ivar damaged: Есть ли повреждения.
    :ivar onorder: Поставка под заказ.
    :ivar company: Название компании.
    :ivar fio: Имя контактного лица.
    """

    model_config = ConfigDict(extra="ignore")
    id: str
    marka: str
    model: str
    price: Decimal = Field(gt=0)
    url: str
    dt: str | None = None
    year: int | None = None
    run: int | None = None
    runUnit: str | None = None
    horse: Decimal | None = None
    enginevolLiters: Decimal | None = None
    fuel: str | None = None
    transmission: str | None = None
    drive: str | None = None
    body: str | None = None
    wheel: str | None = None
    color: str | None = None
    region: str | None = None
    info: str | None = None
    photos: list[str] = Field(default_factory=list)
    complect: str | None = None
    modification: str | None = None
    damaged: int | None = None
    onorder: int | None = None
    company: bool | None = None
    fio: str | None = None


class AvtonikaSearchResponse(BaseModel):
    """Описывает страницу выдачи и число найденных объявлений.

    :ivar ads: Объявления в ответе сервиса.
    :ivar count: Число элементов.
    :ivar subscriptionActive: Активна ли подписка.
    """

    ads: list[AvtonikaAd]
    count: int = Field(ge=0)
    subscriptionActive: bool | None = None


class AvtonikaActual(BaseModel):
    """Описывает результат проверки доступности и обновлённые данные объявления.

    :ivar status: Состояние обработки.
    :ivar price: Цена автомобиля.
    :ivar info: Описание объявления от продавца.
    :ivar photos: Фотографии автомобиля.
    :ivar checkedAt: Время последней проверки.
    """

    status: str
    price: Decimal | None = None
    info: str | None = None
    photos: list[str] | None = None
    checkedAt: datetime | None = None


def _publication(value: str | None) -> datetime | None:
    """Разбирает дату Автоники, которая указывается по московскому времени.

    :param value: Исходное значение для проверки.
    :returns: Дата и время с часовым поясом, если есть, иначе None.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=3)))
    return parsed.astimezone(UTC)


def _search_params(filters: CarSearchFilters) -> dict[str, str | int]:
    """Переводит поддерживаемые условия заявки в параметры выдачи Авито.

    :param filters: Условия поиска автомобиля.
    :returns: Параметры запроса или диагностики.
    """
    model, _ = split_generation(filters.brand or "", filters.model or "")
    model = _AVTONIKA_MODELS.get((filters.brand or "", model), model)
    if avito_escalade_v(filters):
        model = "Escalade-V"
    params: dict[str, str | int] = {
        "source": "avito.ru",
        "sort": "price_asc" if filters.sort_by_price else "time_desc",
    }
    for key, value in (
        ("marka", filters.brand),
        ("model", model or None),
        ("minYear", filters.year_from),
        ("maxYear", filters.year_to),
        ("maxRun", filters.search_max_mileage_km),
        ("minHorse", filters.power_hp),
        ("minPrice", filters.price_min),
        ("maxPrice", filters.price_max),
    ):
        if value is not None:
            params[key] = str(value)
    return params


def _listing(ad: AvtonikaAd) -> CarListing:
    """Создаёт карточку с исходной ссылкой и временем публикации по данным Автоники.

    :param ad: Объявление площадки.
    :returns: Карточка автомобиля с данными источника.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    platform, url = resolve_link(re.sub(r"^http://", "https://", ad.url, flags=re.I))
    if platform != "avito":
        raise InvalidListing("Автоника вернула ссылку не на Авито")
    if ad.runUnit and ad.runUnit.casefold() not in {"км", "km"}:
        raise InvalidListing("Неизвестная единица пробега Автоники")
    photos = [re.sub(r"^http://", "https://", item, flags=re.I) for item in ad.photos]
    seller = ad.fio or ""
    organization = mask_contacts(seller) if ad.company or has_legal_form(seller) else ""
    listing = CarListing(
        source="avtonika",
        external_id=ad.id,
        source_url=url,
        title=" ".join(part for part in (ad.marka, ad.model, ad.modification) if part),
        brand=ad.marka,
        model=ad.model,
        price=ad.price,
        currency="RUB",
        country="RU",
        year=ad.year,
        mileage_km=ad.run,
        power_hp=ad.horse,
        engine_volume_cm3=int(ad.enginevolLiters * 1000) if ad.enginevolLiters else None,
        fuel_type=ad.fuel,
        transmission=ad.transmission,
        color=ad.color,
        city=ad.region,
        description_original=mask_contacts(ad.info or ""),
        photos=photos,
        published_at=_publication(ad.dt),
        extra={
            SELLER_NAME_FIELD: organization,
            "attributes": {
                "Комплектация": ad.complect or "",
                "Модификация": ad.modification or "",
                "Привод": ad.drive or "",
                "Кузов": ad.body or "",
                "Руль": ad.wheel or "",
            },
        },
    )

    if ad.company is not None:
        kind = SellerType.BUSINESS if ad.company else SellerType.INDIVIDUAL
        listing.extra[SELLER_TYPE_FIELD] = kind.value
    return listing


_UNAVAILABLE = re.compile(
    r"\b(?:(?:нет|не|был[аои]?|будет)\s+в\s+наличии|в\s+наличии\s+(?:нет|не\s+будет)"
    r"|ожидается|в\s+(?:пути|дороге|транзите|резерве|брони)|забронирован[аоы]?"
    r"|(?:автомобиль|авто|машина|в\s+наличии)\s+отсутствует"
    r"|снят[аоы]?\s+с\s+продажи|на\s+брони"
    r"|заказн(?:ой|ая|ые)|привез[её]м"
    r"|(?:не|нет|будет|был[ао]?)\s+(?:готов[аоы]?|на\s+складе|в\s+(?:авто)?салоне)"
    r"|готов[ао]?\s+к\s+(?:выдаче|передаче)\s+(?:через|после|будет)"
    r"|в\s+наличии\s*[-–—:]\s*нет"
    r"|на\s+(?:нашем\s+)?складе\s+нет"
    r"|(?:на\s+(?:нашем\s+)?складе|в\s+наличии|у\s+дилера)\s+"
    r"в\s+(?:китае|корее|оаэ|японии|германии))\b",
    re.I,
)


def _check_stock_description(text: str) -> None:
    """Исключает противоречия отметке наличия, полученной из поля onorder.

    :param text: Обрабатываемый текст.
    :raises ListingExcluded: Объявление исключено из подбора.
    """
    if re.search(r"\bпродан[аоы]?\b", text, re.I):
        raise ListingExcluded("В описании указано, что автомобиль продан.")
    if re.search(r"\b(?:под|на)[\s-]+заказ\b", text, re.I):
        raise ListingExcluded("В описании указана поставка под заказ.")
    if _UNAVAILABLE.search(text):
        raise ListingExcluded("По описанию автомобиль недоступен из наличия.")


def _candidate_matches(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Исключает известные противоречия до отбора самых дешёвых карточек.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если кандидат подходит.
    """
    model = "Escalade-V" if avito_escalade_v(filters) else filters.model
    criteria = CarSearchFilters(
        brand=filters.brand,
        model=model,
        city=filters.city if includes_central_district(filters.city) else None,
        year_from=filters.year_from,
        year_to=filters.year_to,
        max_mileage_km=filters.search_max_mileage_km,
        power_hp=filters.power_hp,
        fuel_type=filters.fuel_type,
        transmission=filters.transmission,
        price_min=filters.price_min,
        price_max=filters.price_max,
        currency=filters.currency,
    )
    if not matches(listing, criteria, allow_missing=True):
        return False
    if filters.search_colors and listing.color and listing.color not in filters.search_colors:
        return False
    return True


def avtonika_client(base_url: str) -> httpx.AsyncClient:
    """Создаёт пул соединений с Автоникой с отдельным лимитом подключения.

    :param base_url: Базовый адрес API Автоники.
    :returns: Клиент для асинхронного контекстного менеджера владельца.
    """
    return httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(35, connect=10))


class AvtonikaProvider:
    """Ищет объявления Авито и повторно проверяет выбранные карточки.

    :cvar name: Имя для поиска или отображения.
    :ivar _client: Пул воркера или None для самостоятельной загрузки.
    :ivar _read_avito: Загрузка оригинальной карточки Авито.
    :ivar _ads: Объявления в ответе сервиса.
    :ivar _filters: Условия подбора автомобиля.
    """

    name = "avtonika"

    def __init__(
        self,
        read_avito: Callable[[str], Awaitable[CarListing]] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """Принимает загрузчик оригинала для неполных карточек агрегатора.

        :param read_avito: Загрузка оригинальной карточки Авито.
        :param client: Пул владельца или None для отдельного подключения на запрос.
        """
        self._client = client
        self._read_avito = read_avito
        self._ads: dict[str, AvtonikaAd] = {}
        self._filters: CarSearchFilters | None = None

    async def _get(self, path: str, params: dict[str, str | int]) -> JsonValue:
        """Запрашивает JSON с ограниченным временем ожидания и сохраняет причину ошибки.

        :param path: Путь к ресурсу.
        :param params: Параметры запроса.
        :returns: Данные для дальнейшего разбора.
        :raises ProviderUnavailable: Автоника: ошибка получения данных.
        """
        connection = (
            nullcontext(self._client)
            if self._client is not None
            else avtonika_client(get_settings().avtonika_api_url)
        )
        try:
            async with connection as client:
                response = await client.get(path, params=params)
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUnavailable("Автоника: ошибка получения данных") from exc

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """При поиске по цене читает страницы до набора нужного числа подходящих машин.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        :raises ProviderUnavailable: Автоника: неожиданный формат выдачи.
        """
        if filters.countries and "RU" not in filters.countries:
            return []
        params = _search_params(filters)
        device_id = get_settings().avtonika_device_id
        if device_id:
            params["deviceId"] = device_id
        found: list[CarListing] = []
        self._ads.clear()
        self._filters = filters
        offset = 0
        count = 100
        while offset < count:
            limit = 60 if filters.sort_by_price else min(60, count - offset)
            try:
                response = AvtonikaSearchResponse.model_validate(
                    await self._get("/searchAds", {**params, "offset": offset, "limit": limit}),
                )
            except ValidationError as exc:
                raise ProviderUnavailable("Автоника: неожиданный формат выдачи") from exc
            if offset == 0:
                count = response.count if filters.sort_by_price else min(response.count, 100)
            for ad in response.ads:
                if ad.id in self._ads:
                    continue
                if filters.search_in_stock and ad.onorder != 0:
                    continue
                if filters.search_no_damage and ad.damaged != 0:
                    continue
                try:
                    listing = _listing(ad)
                except (InvalidListing, ValidationError, ValueError):
                    continue
                if filters.search_recent_days and not is_recent_publication(
                    listing.published_at,
                    filters.search_recent_days,
                ):
                    continue
                if (
                    filters.search_max_mileage_km is not None
                    and listing.mileage_km is not None
                    and listing.mileage_km > filters.search_max_mileage_km
                ):
                    continue
                if not _candidate_matches(listing, filters):
                    continue
                self._ads[listing.external_id] = ad
                found.append(listing)
            if not response.ads or (filters.sort_by_price and len(found) >= filters.limit):
                break
            offset += len(response.ads)
        found.sort(key=lambda listing: listing.price)
        selected = found[:filters.limit]
        log.info("Автоника: найдено подходящих карточек=%s, отобрано=%s", len(found), len(selected))
        return selected

    async def _complete_lm_modification(self, ad: AvtonikaAd) -> AvtonikaAd:
        """Дополняет пропущенный индекс Lexus LM только из характеристик того же объявления.

        :param ad: Объявление площадки.
        :returns: Данные объявления с уточнённой модификацией.
        :raises ListingExcluded: Авито вернуло другое объявление.
        """
        if (
            self._read_avito is None
            or not self._filters
            or self._filters.brand != "Lexus"
            or self._filters.modification != "350h"
            or ad.marka.casefold() != "lexus"
            or ad.model.casefold() != "lm"
            or (ad.modification or "").strip()
        ):
            return ad
        url = _listing(ad).source_url
        if not url:
            return ad
        original = await self._read_avito(url)
        if original.source != "avito" or original.external_id != url.rsplit("_", 1)[-1]:
            raise ListingExcluded("Авито вернуло другое объявление.")
        attrs = original.extra.get("attributes")
        modification = attrs.get("Модификация") if isinstance(attrs, dict) else None
        if not isinstance(modification, str) or not modification.strip():
            return ad
        updated = ad.model_copy(update={"modification": modification})
        self._ads[ad.id] = updated
        return updated

    async def get_listing(self, listing_id: str) -> CarListing:
        """Проверяет, что объявление активно и автомобиль явно указан в наличии.

        :param listing_id: Идентификатор объявления на площадке.
        :returns: Карточка автомобиля с данными источника.
        :raises InvalidListing: Автоника: объявление отсутствует в текущей выдаче.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        :raises ListingExcluded: Объявление исключено из подбора.
        """
        ad = self._ads.get(listing_id)
        if ad is None:
            raise InvalidListing("Автоника: объявление отсутствует в текущей выдаче")
        for attempt in range(3):
            try:
                actual = AvtonikaActual.model_validate(await self._get("/adActual", {"id": ad.id}))
            except ValidationError as exc:
                raise ProviderUnavailable("Автоника: неожиданный ответ проверки карточки") from exc
            if actual.status not in {"pending", "queued"}:
                break
            if attempt < 2:
                await asyncio.sleep(3)
        if actual.status == "removed":
            raise ListingExcluded("Объявление закрыто на Авито.")
        if actual.status != "alive":
            raise ProviderUnavailable("Автоника: статус объявления не подтверждён")
        if actual.price is None or actual.price <= 0:
            raise ListingExcluded("Объявление активно, но актуальная цена не подтверждена.")
        now = datetime.now(UTC)
        if (
            actual.checkedAt is None
            or actual.checkedAt.tzinfo is None
            or actual.checkedAt > now + timedelta(minutes=1)
            or actual.checkedAt < now - timedelta(minutes=10)
        ):
            raise ProviderUnavailable("Автоника: проверка актуальности устарела")
        description = actual.info or ad.info or ""
        if self._filters and self._filters.search_in_stock:
            _check_stock_description(description)
        ad = await self._complete_lm_modification(ad)
        updated = ad.model_copy(
            update={
                "price": actual.price,
                "info": description,
                "photos": actual.photos or ad.photos,
            }
        )
        detail = _listing(updated)
        detail.equipment = avito_description_equipment(detail.description_original)
        return detail
