"""Строгие условия поиска и формат разрешённой выгрузки."""

from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.location import normalize_city, requested_cities
from app.domain.publication import RECENT_DAYS
from app.domain.schemas import CarListing, CarSearchFilters, Schema
from app.domain.taxonomy import color_alternatives, model_comparison_key, normalize_taxonomy
from app.services.leasing_selection import VatStatus

Source = Literal["avito", "auto_ru", "drom"]
AVTONIKA_DOMAINS: dict[Source, str] = {"avito": "avito.ru", "auto_ru": "auto.ru", "drom": "drom.ru"}
Label = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^@\r\n]+$")]
MAX_CARD_OPTIONS = 200


def fingerprint(value: str) -> str:
    """Возвращает непрозрачный ключ события или автомобиля."""
    return sha256(value.encode()).hexdigest()


def key(value: str) -> str:
    """Сравнивает названия без учёта регистра и варианта буквы ё."""
    return " ".join(value.casefold().replace("ё", "е").split())


class Version(Schema):
    """Идентифицирует модификацию без подстановки отсутствующих параметров."""

    brand: Label
    model: Label
    generation: Label | None = None
    generation_number: int | None = None
    restyling: int | None = None
    modification: Label | None = None
    trim: Label | None = None
    trim_level: Literal["maximum"] | None = None
    body_type: Label | None = None
    drive: Label | None = None
    fuel_type: Label | None = None
    transmission: Label | None = None
    engine_volume_cm3: int | None = None
    power_hp: Decimal | None = None
    steering_wheel: Label | None = None
    model_year: int | None = None
    vehicle_condition: Literal["new", "used"] | None = None

    @property
    def family(self) -> str:
        """Объединяет варианты записи модели в один ключ."""
        return key(self.brand) + " " + model_comparison_key(self.brand, self.model)

    @property
    def variant(self) -> str:
        """Формирует подпись версии только из известных признаков."""
        parts = [
            self.generation
            or (f"поколение {self.generation_number}" if self.generation_number else None),
            f"рест. {self.restyling}" if self.restyling is not None else None,
            self.modification,
            self.trim,
            self.trim_level,
            self.body_type,
            self.fuel_type,
            self.drive,
            self.transmission,
            f"{self.engine_volume_cm3} см³" if self.engine_volume_cm3 else None,
            f"{self.power_hp.normalize():f} л.с." if self.power_hp else None,
        ]
        return " ".join(s for s in parts if s)


class Profile(Version):
    """Ограничивает географию и характеристики всей тройки."""

    cities: tuple[Label, ...] = ()
    excluded_cities: tuple[Label, ...] = ()
    colors: tuple[Label, ...] = ()
    preferred_body_colors: tuple[Label, ...] = ()
    excluded_body_colors: tuple[Label, ...] = ()
    interior_colors: tuple[Label, ...] = ()
    excluded_interior_colors: tuple[Label, ...] = ()
    year_from: int | None = None
    year_to: int | None = None
    nominal_engine_volume_cm3: int | None = None
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    budget_rub: Decimal | None = None
    vat_required: bool = False
    max_mileage_km: int = Field(default=1000, ge=0)
    recent_days: int = Field(default=RECENT_DAYS, gt=0)
    no_damage: bool = True
    in_stock: bool = True

    @model_validator(mode="after")
    def normalize_lists(self) -> "Profile":
        """Стабилизирует состав профиля при перестановке фильтров."""
        for field in (
            "cities",
            "excluded_cities",
            "colors",
            "preferred_body_colors",
            "excluded_body_colors",
            "interior_colors",
            "excluded_interior_colors",
        ):
            values = getattr(self, field)
            normalized = {
                normalize_city(x) if "cities" in field else key(normalize_taxonomy("color", x) or x)
                for x in values
            }
            object.__setattr__(self, field, tuple(sorted(normalized)))
        return self

    @property
    def id(self) -> str:
        """Меняет версию профиля при изменении условий."""
        return fingerprint(key(self.model_copy(update={"model": self.family}).model_dump_json()))[
            :24
        ]


def requested(filters: CarSearchFilters) -> Profile | None:
    """Выбирает только структурированные поля до расширения почтового поиска."""
    if not filters.brand or not filters.model or filters.currency not in (None, "RUB"):
        return None
    if filters.countries and "RU" not in filters.countries:
        return None
    values = {
        n: getattr(filters, n)
        for n in Profile.model_fields
        if hasattr(filters, n) and getattr(filters, n) is not None
    }
    values.update(
        generation=filters.body_code or filters.generation_code,
        generation_number=filters.generation.number if filters.generation else None,
        restyling=None if filters.restyling == "any" else filters.restyling,
        cities=requested_cities(filters.city),
        colors=filters.search_colors or color_alternatives(filters.color),
        recent_days=min(filters.search_recent_days or RECENT_DAYS, RECENT_DAYS),
    )
    if filters.search_max_mileage_km is not None:
        values.setdefault("max_mileage_km", filters.search_max_mileage_km)
    return Profile.model_validate(values)


class Strict(BaseModel):
    """Отклоняет незнакомые поля входного формата."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Card(Version):
    """Описывает одну карточку с явными доказательствами для строгого отбора."""

    external_id: str = Field(pattern=r"^[\w.-]{1,100}$")
    url: str
    observed: AwareDatetime
    published: AwareDatetime | None = None
    admitted: AwareDatetime | None = None
    year: int | None = Field(default=None, ge=1886, le=2100)
    city: Label | None = None
    color: Label | None = None
    interior: Label | None = None
    mileage: int | None = Field(default=None, ge=0)
    price: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    currency: str
    country: str
    price_type: str | None = None
    vat: VatStatus = VatStatus.UNKNOWN
    in_stock: bool | None = None
    damaged: bool | None = None
    cleared: bool | None = None
    status: Literal["active", "sold", "removed", "unknown"] = "unknown"
    seller: Label | None = None
    vin: str | None = Field(default=None, pattern="^[A-HJ-NPR-Z0-9]{17}$")
    vehicle_key: Label | None = None
    equipment: list[Label] = Field(default_factory=list)
    photo_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    cover_verified: bool = False

    def vehicle(self, source: str) -> str:
        """Объединяет объявления по подтверждённому идентификатору."""
        return fingerprint(
            self.vin
            or ("feed:" + self.vehicle_key if self.vehicle_key else source + ":" + self.external_id)
        )

    def listing(self, source: str) -> CarListing:
        """Готовит безопасные поля для существующих цены и шаблона КП."""
        assert self.price is not None
        drive = {"front": "Передний", "rear": "Задний", "full": "Полный"}
        return CarListing(
            source=source,
            external_id=self.external_id,
            source_url=self.url,
            brand=self.brand,
            model=self.model,
            price=self.price,
            currency=self.currency,
            country=self.country,
            year=self.year,
            city=self.city,
            mileage_km=self.mileage,
            color=self.color,
            engine_volume_cm3=self.engine_volume_cm3,
            power_hp=self.power_hp,
            fuel_type=self.fuel_type,
            transmission=self.transmission,
            equipment=self.equipment,
            fetched_at=self.observed,
            published_at=self.published,
            extra={
                "equipment_display": " ".join(
                    filter(None, [self.generation, self.modification, self.trim])
                ),
                "attributes": {
                    "Привод": drive.get(self.drive, self.drive) if self.drive else None,
                    "Цвет салона": self.interior,
                },
                "vehicle_condition": self.vehicle_condition,
            },
        )


class Snapshot(Strict):
    """Разделяет выдачу и независимо подтверждённые карточки."""

    results: list[Card]
    checks: list[Card]
    galleries: dict[str, list[str]] = Field(default_factory=dict)
    descriptions: dict[str, str] = Field(default_factory=dict, exclude=True)


class Terms(Strict):
    """Фиксирует правила и стоимость расчёта на момент запуска."""

    sources: list[Source]
    parsers: list[Source] = Field(default_factory=list)
    avtonika: list[Source] = Field(default_factory=list)
    require_customs: bool = True
    vat: Decimal = Field(ge=0)
    markup: Decimal = Field(ge=0)
    depth: int = Field(default=100, ge=1, le=100)
    checks: int = Field(default=30, ge=1, le=100)
    version: str = "ast-1"
    demo: bool = False


class PublicInfo(Strict):
    """Поля каталога без сведений о площадках, продавце, VIN и личных данных."""

    brand: str
    model: str
    variant: str
    requested: str = ""
    geography: str
    year: int
    mileage: int
    color: str
    interior: str
    trim: str
    city: str
    vat: str
    vat_rate: Decimal | None = None
    depth: int
    limited: bool
    admitted: bool
    demo: bool
    version: str


class Info(PublicInfo):
    """Сохранённые данные КП с источником и охватом поиска."""

    source: str
    coverage: dict[str, str]
    url: str
