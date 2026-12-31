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
    """Задаёт общую настройку неизменяемых моделей данных.

    :cvar model_config: Параметры проверки и сериализации модели.
    """

    @field_validator(
        "brand", "model", "fuel_type", "transmission", "drive", "color", check_fields=False
    )
    @classmethod
    def normalize_taxonomy_fields(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Нормализует таксономические строки при проверке модели.

        :param value: Исходное значение для проверки.
        :param info: Контекст проверки модели.
        :returns: Уточнённое название, если есть, иначе None.
        """
        if info.field_name == "brand":
            return normalize_brand(value)
        if info.field_name == "model":
            return normalize_model(value)
        return normalize_taxonomy(info.field_name or "", value)

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True)


class CarSearchFilters(Schema):
    """Содержит параметры поиска и подбора автомобиля.

    :ivar _catalog_engine: Двигатель по каталогу.
    :ivar _generation: Поколение модели.
    :ivar _body_code: Код кузова по каталогу.
    :ivar brand: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar generation_code: Обозначение поколения.
    :ivar trim_level: Комплектация автомобиля.
    :ivar restyling: Признак рестайлинга.
    :ivar city: Населённый пункт поиска.
    :ivar modification: Модификация автомобиля.
    :ivar trim: Название комплектации.
    :ivar countries: Страны поиска.
    :ivar year_from: Минимальный год выпуска.
    :ivar year_to: Максимальный год выпуска.
    :ivar model_year: Модельный год автомобиля.
    :ivar price_min: Минимальная цена.
    :ivar price_max: Максимальная цена.
    :ivar currency: Валюта цены.
    :ivar max_mileage_km: Предельный пробег в км.
    :ivar budget_rub: Бюджет клиента в рублях.
    :ivar engine_volume_cm3: Рабочий объём двигателя в кубических сантиметрах.
    :ivar nominal_engine_volume_cm3: Номинальный объём двигателя в см³.
    :ivar power_hp: Мощность двигателя в лошадиных силах.
    :ivar color: Цвет кузова.
    :ivar search_colors: Цвета для запроса на площадку.
    :ivar search_max_mileage_km: Ограничение пробега для поиска в км.
    :ivar search_recent_days: Глубина поиска в днях.
    :ivar search_no_damage: Искать ли только машины без повреждений.
    :ivar search_in_stock: Ограничивать ли поиск машинами в наличии.
    :ivar preferences: Предпочтения клиента.
    :ivar search_request: Запрос на подбор.
    :ivar vat_required: Обязателен ли НДС.
    :ivar excluded_interior_colors: Неприемлемые цвета салона.
    :ivar interior_colors: Подходящие цвета салона.
    :ivar preferred_body_colors: Желательные цвета кузова.
    :ivar excluded_body_colors: Неприемлемые цвета кузова.
    :ivar fuel_type: Тип топлива.
    :ivar transmission: Тип коробки передач.
    :ivar drive: Тип привода.
    :ivar body_type: Тип кузова.
    :ivar steering_wheel: Расположение руля.
    :ivar vehicle_condition: Состояние автомобиля.
    :ivar sort_by_price: Порядок сортировки по цене.
    :ivar limit: Максимальное число элементов.
    """

    _catalog_engine: CatalogEngine | None = PrivateAttr(default=None)
    _generation: Generation | None = PrivateAttr(default=None)
    _body_code: str | None = PrivateAttr(default=None)

    @property
    def generation(self) -> Generation | None:
        """Возвращает подтверждённое по заявке поколение без изменения HTTP-контракта.

        :returns: Поколение модели, если есть, иначе None.
        """
        return self._generation

    @property
    def body_code(self) -> str | None:
        """Возвращает только явно выбранный индекс кузова внутри поколения.

        :returns: Код кузова, если есть, иначе None.
        """
        return self._body_code

    def with_generation(
        self,
        generation: Generation | None,
        *,
        body_code: str | None = None,
    ) -> Self:
        """Копирует запрос вместе с внутренней привязкой к поколению.

        :param generation: Поколение автомобиля.
        :param body_code: Код кузова.
        :returns: Модель с проверенными полями.
        """
        result = self.model_copy()
        result._generation = generation
        result._body_code = body_code if generation and body_code in generation.codes else None
        return result

    @property
    def catalog_engine(self) -> CatalogEngine | None:
        """Возвращает справочные признаки для поиска по площадкам.

        :returns: Характеристики двигателя, если есть, иначе None.
        """
        return self._catalog_engine

    def with_catalog_engine(self, engine: CatalogEngine | None) -> Self:
        """Копирует условия заявки с отдельными подсказками для поисковой выдачи.

        :param engine: Данные двигателя.
        :returns: Модель с проверенными полями.
        """
        result = self.model_copy()
        result._catalog_engine = engine
        return result

    @model_validator(mode="before")
    @classmethod
    def split_combined_identity(cls, values: Any) -> Any:
        """Разделяет слитные марку, модель и модификацию.

        :param values: Значения для обработки.
        :returns: Данные для дальнейшего разбора.
        :raises InvalidInput: Укажите марку и модель отдельно: в полях указаны разные модели.
        """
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
        """Переносит приписанный модели рестайлинг в отдельное условие поиска.

        :param values: Значения для обработки.
        :returns: Данные для дальнейшего разбора.
        """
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
    year_to: int | None = Field(
        default=None, ge=1886, le=2100, validation_alias=AliasChoices("year_to", "year_max")
    )
    model_year: int | None = Field(default=None, ge=1886, le=2100, exclude=True)
    price_min: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    price_max: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    max_mileage_km: int | None = Field(
        default=None, ge=0, validation_alias=AliasChoices("max_mileage_km", "mileage_max")
    )
    budget_rub: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    engine_volume_cm3: int | None = Field(default=None, gt=0)
    nominal_engine_volume_cm3: int | None = Field(default=None, gt=0, exclude=True)

    @property
    def nominal_displacement_bounds(self) -> tuple[int, int] | None:
        """Возвращает диапазон в см³, округляющийся до заданных десятых долей литра.

        :returns: Границы рабочего объёма в см³, если есть, иначе None.
        """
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
        """Проверяет двухбуквенные коды стран.

        :param values: Значения для обработки.
        :returns: Проверенные коды стран.
        :raises InvalidInput: Входные данные не прошли проверку.
        """
        values = [v.upper() for v in values]
        if any(len(v) != 2 or not v.isascii() or not v.isalpha() for v in values):
            raise InvalidInput("countries must contain two-letter country codes")
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def validate_ordered_ranges(self) -> Self:
        """Проверяет порядок нижних и верхних границ.

        :returns: Модель с проверенными полями.
        :raises InvalidInput: Входные данные не прошли проверку.
        """
        for name, lo, hi in (
            ("year", self.year_from, self.year_to),
            ("price", self.price_min, self.price_max),
        ):
            if lo is not None and hi is not None and lo > hi:
                raise InvalidInput(f"{name}_min must not exceed {name}_max")
        return self


class CarListing(Schema):
    """Содержит нормализованные данные одного объявления.

    :ivar source: Источник данных.
    :ivar external_id: Идентификатор во внешнем источнике.
    :ivar source_url: Ссылка на исходное объявление.
    :ivar title: Заголовок для отображения.
    :ivar brand: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar year: Год выпуска автомобиля.
    :ivar mileage_km: Пробег в км.
    :ivar price: Цена автомобиля.
    :ivar currency: Валюта цены.
    :ivar country: Страна размещения объявления.
    :ivar city: Населённый пункт поиска.
    :ivar fuel_type: Тип топлива.
    :ivar transmission: Тип коробки передач.
    :ivar engine_volume_cm3: Рабочий объём двигателя в кубических сантиметрах.
    :ivar power_hp: Мощность двигателя в лошадиных силах.
    :ivar color: Цвет кузова.
    :ivar vin: VIN автомобиля.
    :ivar power_kw: Мощность в кВт.
    :ivar description_original: Описание на языке источника.
    :ivar description_ru: Описание на русском языке.
    :ivar photos: Ссылки на фотографии автомобиля.
    :ivar equipment: Опции оснащения автомобиля.
    :ivar demonstration: Является ли автомобиль демонстрационным.
    :ivar fetched_at: Время получения карточки.
    :ivar published_at: Момент публикации.
    :ivar source_updated_at: Время обновления на площадке.
    :ivar freshness: Актуальность данных.
    :ivar provenance: История происхождения данных.
    :ivar originals: Исходные значения до нормализации.
    :ivar extra: Дополнительные данные площадки.
    """

    source: str = Field(min_length=1, max_length=50)
    external_id: str = Field(min_length=1, max_length=200)
    source_url: str | None = Field(
        default=None, validation_alias=AliasChoices("source_url", "url", "original_url")
    )
    title: str = Field(default="", max_length=1000)
    brand: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("brand", "make"))
    model: str = Field(min_length=1, max_length=100)
    year: int | None = Field(default=None, ge=1886, le=2100)
    mileage_km: int | None = Field(default=None, ge=0)
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    country: str = Field(pattern=r"^[A-Z]{2}$")
    city: str | None = Field(default=None, max_length=200)
    fuel_type: str | None = Field(default=None, validation_alias=AliasChoices("fuel_type", "fuel"))
    transmission: str | None = None
    engine_volume_cm3: int | None = Field(
        default=None, gt=0, validation_alias=AliasChoices("engine_volume_cm3", "engine_cc")
    )
    power_hp: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    color: str | None = None
    vin: str | None = Field(default=None, max_length=32)
    power_kw: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    description_original: str = Field(
        default="", validation_alias=AliasChoices("description_original", "description")
    )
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
        """Приводит время публикации к часовому поясу UTC.

        :param value: Исходное значение для проверки.
        :returns: Дата и время с часовым поясом, если есть, иначе None.
        :raises InvalidInput: Входные данные не прошли проверку.
        """
        if value is not None and value.tzinfo is None:
            raise InvalidInput("timestamps must include a timezone")
        return value

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str | None) -> str | None:
        """Проверяет и нормализует ссылку на объявление.

        :param value: Исходное значение для проверки.
        :returns: Проверенная ссылка, если есть, иначе None.
        """
        if value is not None:
            return validate_public_url(value)
        return value

    @field_validator("photos")
    @classmethod
    def validate_photo_urls(cls, values: list[str]) -> list[str]:
        """Оставляет уникальные допустимые ссылки на фото.

        :param values: Значения для обработки.
        :returns: Проверенные адреса фотографий.
        """
        return [validate_public_url(v) for v in values]


class PriceLine(Schema):
    """Содержит строку расчёта стоимости.

    :ivar code: Код для сопоставления.
    :ivar label: Подпись для отображения.
    :ivar amount: Сумма в валюте расчёта.
    :ivar currency: Валюта цены.
    """

    code: str
    label: str
    amount: Decimal = Field(ge=0, allow_inf_nan=False)
    currency: str


class PriceCalculation(Schema):
    """Содержит итоговый расчёт предложения.

    :ivar mode: Режим расчёта стоимости.
    :ivar listing_source: Площадка объявления.
    :ivar listing_external_id: Идентификатор объявления на площадке.
    :ivar currency: Валюта цены.
    :ivar total: Итоговая стоимость в рублях.
    :ivar total_rub: Итоговая стоимость в рублях.
    :ivar lines: Строки текста в порядке вывода.
    :ivar assumptions: Допущения расчёта.
    :ivar warnings: Предупреждения о результате.
    :ivar demonstration: Является ли автомобиль демонстрационным.
    :ivar calculated_at: Момент расчёта.
    :ivar version: Версия данных для проверки актуальности.
    """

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
