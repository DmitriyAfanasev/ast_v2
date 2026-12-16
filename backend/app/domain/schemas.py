"""Serializable application contracts. Monetary values use Decimal, never floats."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from app.domain.catalog_engine import CatalogEngine
from app.domain.enums import CalculationMode
from app.domain.errors import InvalidInput
from app.domain.generation_catalog import Generation
from app.domain.taxonomy import (
    normalize_brand,
    normalize_model,
    normalize_taxonomy,
    split_brand_model,
    split_model_restyling,
)
from app.domain.urls import validate_public_url


class Schema(BaseModel):
    """Задаёт общую настройку неизменяемых моделей данных."""

    @field_validator(
        "brand", "model", "fuel_type", "transmission", "drive", "color", check_fields=False
    )
    @classmethod
    def normalize_taxonomy_fields(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Нормализует таксономические строки при проверке модели."""
        if info.field_name == "brand":
            return normalize_brand(value)
        if info.field_name == "model":
            return normalize_model(value)
        return normalize_taxonomy(info.field_name or "", value)

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True)


class CarSearchFilters(Schema):
    """Содержит параметры поиска и подбора автомобиля."""

    _catalog_engine: CatalogEngine | None = PrivateAttr(default=None)
    _generation: Generation | None = PrivateAttr(default=None)
    _body_code: str | None = PrivateAttr(default=None)

    @property
    def generation(self) -> Generation | None:
        """Возвращает подтверждённое по заявке поколение без изменения HTTP-контракта."""
        return self._generation

    @property
    def body_code(self) -> str | None:
        """Возвращает только явно выбранный индекс кузова внутри поколения."""
        return self._body_code

    def with_generation(
        self,
        generation: Generation | None,
        *,
        body_code: str | None = None,
    ) -> Self:
        """Копирует запрос вместе с внутренней привязкой к поколению."""
        result = self.model_copy()
        result._generation = generation
        result._body_code = body_code if generation and body_code in generation.codes else None
        return result

    @property
    def catalog_engine(self) -> CatalogEngine | None:
        """Возвращает справочные признаки для поиска по площадкам."""
        return self._catalog_engine

    def with_catalog_engine(self, engine: CatalogEngine | None) -> Self:
        """Копирует условия заявки с отдельными подсказками для поисковой выдачи."""
        result = self.model_copy()
        result._catalog_engine = engine
        return result

    @model_validator(mode="before")
    @classmethod
    def split_combined_identity(cls, values: Any) -> Any:
        """Разделяет слитные марку, модель и модификацию."""
        if not isinstance(values, dict):
            return values
        key = "brand" if "brand" in values else "make"
        if not isinstance(values.get(key), str):
            return values
        brand, embedded_model = split_brand_model(values[key])
        if embedded_model is None:
            return values
        explicit_model = values.get("model")
        if isinstance(explicit_model, str):
            explicit_model = explicit_model.strip() or None
        if (
            isinstance(explicit_model, str)
            and explicit_model.strip()
            and (
                (normalize_model(explicit_model) or "").casefold()
                != (normalize_model(embedded_model) or "").casefold()
            )
        ):
            raise InvalidInput("Укажите марку и модель отдельно: в полях указаны разные модели")
        return {**values, key: brand, "model": explicit_model or embedded_model}

    @model_validator(mode="before")
    @classmethod
    def separate_restyling(cls, values: Any) -> Any:
        """Переносит приписанный модели рестайлинг в отдельное условие поиска."""
        if not isinstance(values, dict) or not isinstance(model := values.get("model"), str):
            return values
        family, restyling = split_model_restyling(model)
        if restyling is None:
            return values
        stated = values.get("restyling")
        # Номер в исходном названии уточняет общее указание модели.
        if stated is None or stated == "any":
            stated = restyling
        return {**values, "model": family, "restyling": stated}

    brand: str | None = Field(default=None, validation_alias=AliasChoices("brand", "make"))
    make = property(lambda self: self.brand)
    model: str | None = None
    generation_code: Literal["XV70", "XV80"] | None = Field(default=None, exclude=True)
    trim_level: Literal["maximum"] | None = Field(default=None, exclude=True)
    restyling: Literal["any"] | Annotated[int, Field(ge=1, le=9)] | None = None
    city: str | None = Field(default=None, max_length=200)
    modification: str | None = Field(default=None, max_length=100)
    trim: str | None = Field(default=None, max_length=100)
    countries: list[str] = Field(default_factory=list)
    year_from: int | None = Field(
        default=None, ge=1886, le=2100, validation_alias=AliasChoices("year_from", "year_min")
    )
    year_min = property(lambda self: self.year_from)
    year_to: int | None = Field(
        default=None, ge=1886, le=2100, validation_alias=AliasChoices("year_to", "year_max")
    )
    year_max = property(lambda self: self.year_to)
    model_year: int | None = Field(default=None, ge=1886, le=2100, exclude=True)
    price_min: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    price_max: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    max_mileage_km: int | None = Field(
        default=None, ge=0, validation_alias=AliasChoices("max_mileage_km", "mileage_max")
    )
    mileage_max = property(lambda self: self.max_mileage_km)
    budget_rub: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    engine_volume_cm3: int | None = Field(default=None, gt=0)
    nominal_engine_volume_cm3: int | None = Field(default=None, gt=0, exclude=True)

    @property
    def nominal_displacement_bounds(self) -> tuple[int, int] | None:
        """Возвращает диапазон в см³, округляющийся до заданных десятых долей литра."""
        volume = self.nominal_engine_volume_cm3
        return (volume - 50, volume + 49) if volume is not None else None

    power_hp: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    color: str | None = None
    search_colors: list[str] = Field(default_factory=list, exclude=True)
    search_max_mileage_km: int | None = Field(default=None, ge=0, exclude=True)
    search_recent_days: int | None = Field(default=None, gt=0, exclude=True)
    search_no_damage: bool = Field(default=False, exclude=True)
    search_in_stock: bool = Field(default=False, exclude=True)
    preferences: str = Field(
        default="", validation_alias=AliasChoices("preferences", "additional_wishes")
    )
    search_request: str = Field(default="", exclude=True)
    vat_required: bool = False
    excluded_interior_colors: list[str] = Field(default_factory=list)
    interior_colors: list[str] = Field(default_factory=list, exclude=True)
    preferred_body_colors: list[str] = Field(default_factory=list, exclude=True)
    excluded_body_colors: list[str] = Field(default_factory=list, exclude=True)
    fuel_type: str | None = Field(default=None, validation_alias=AliasChoices("fuel_type", "fuel"))
    fuel = property(lambda self: self.fuel_type)
    transmission: str | None = None
    drive: str | None = Field(default=None, max_length=100)
    body_type: str | None = Field(default=None, max_length=100)
    steering_wheel: str | None = Field(default=None, max_length=100)
    vehicle_condition: Literal["new", "used"] | None = None
    sort_by_price: bool = False
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("countries")
    @classmethod
    def validate_country_codes(cls, values: list[str]) -> list[str]:
        """Проверяет двухбуквенные коды стран."""
        values = [v.upper() for v in values]
        if any(len(v) != 2 or not v.isascii() or not v.isalpha() for v in values):
            raise InvalidInput("countries must contain two-letter country codes")
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def validate_ordered_ranges(self) -> Self:
        """Проверяет порядок нижних и верхних границ."""
        for name in ("year", "price"):
            lo, hi = getattr(self, name + "_min"), getattr(self, name + "_max")
            if lo is not None and hi is not None and lo > hi:
                raise InvalidInput(f"{name}_min must not exceed {name}_max")
        return self


class CarListing(Schema):
    """Содержит нормализованные данные одного объявления."""

    source: str = Field(min_length=1, max_length=50)
    external_id: str = Field(min_length=1, max_length=200)
    source_url: str | None = Field(
        default=None, validation_alias=AliasChoices("source_url", "url", "original_url")
    )
    url = property(lambda self: self.source_url)
    title: str = Field(default="", max_length=1000)
    brand: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("brand", "make"))
    make = property(lambda self: self.brand)
    model: str = Field(min_length=1, max_length=100)
    year: int | None = Field(default=None, ge=1886, le=2100)
    mileage_km: int | None = Field(default=None, ge=0)
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    country: str = Field(pattern=r"^[A-Z]{2}$")
    city: str | None = Field(default=None, max_length=200)
    fuel_type: str | None = Field(default=None, validation_alias=AliasChoices("fuel_type", "fuel"))
    fuel = property(lambda self: self.fuel_type)
    transmission: str | None = None
    engine_volume_cm3: int | None = Field(
        default=None, gt=0, validation_alias=AliasChoices("engine_volume_cm3", "engine_cc")
    )
    engine_cc = property(lambda self: self.engine_volume_cm3)
    power_hp: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    color: str | None = None
    vin: str | None = Field(default=None, max_length=32)
    power_kw: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    description_original: str = Field(
        default="", validation_alias=AliasChoices("description_original", "description")
    )
    description = property(lambda self: self.description_original)
    description_ru: str | None = None
    photos: list[str] = Field(default_factory=list)
    equipment: list[str] = Field(default_factory=list)
    demonstration: bool = False
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    published_at: datetime | None = None
    source_updated_at: datetime | None = None
    freshness: Literal["unknown", "fresh", "stale", "demonstration"] = "unknown"
    provenance: dict[str, JsonValue] = Field(default_factory=dict)
    originals: dict[str, JsonValue] = Field(default_factory=dict)
    extra: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("fetched_at", "published_at", "source_updated_at")
    @classmethod
    def validate_aware_time(cls, value: datetime | None) -> datetime | None:
        """Приводит время публикации к часовому поясу UTC."""
        if value is not None and value.tzinfo is None:
            raise InvalidInput("timestamps must include a timezone")
        return value

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str | None) -> str | None:
        """Проверяет и нормализует ссылку на объявление."""
        if value is not None:
            return validate_public_url(value)
        return value

    @field_validator("photos")
    @classmethod
    def validate_photo_urls(cls, values: list[str]) -> list[str]:
        """Оставляет уникальные допустимые ссылки на фото."""
        return [validate_public_url(v) for v in values]

    @property
    def is_demo(self) -> bool:
        """Сообщает, является ли карточка демонстрационной."""
        return self.demonstration


class PriceLine(Schema):
    """Содержит строку расчёта стоимости."""

    code: str
    label: str
    amount: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str


class PriceCalculation(Schema):
    """Содержит итоговый расчёт предложения."""

    mode: CalculationMode
    listing_source: str
    listing_external_id: str
    currency: str
    total: Decimal
    total_rub: Decimal
    lines: list[PriceLine]
    assumptions: dict[str, Any]
    warnings: list[str]
    demonstration: bool
    calculated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: str = "estimate-v1"
