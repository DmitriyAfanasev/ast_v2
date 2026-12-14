"""Справочные характеристики силовой установки для поиска объявлений."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, WithJsonSchema

type Fuel = Literal["diesel", "petrol", "hybrid", "electric", "lpg"]


class CatalogModelYear(BaseModel):
    """Связывает модельный год с заводским поколением и подтверждёнными годами выпуска."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    year: int = Field(ge=1886, le=2100)
    generation_labels: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        min_length=1, max_length=8
    )
    production_years: list[Annotated[int, Field(ge=1886, le=2100)]] = Field(
        min_length=1, max_length=5
    )
    source: Annotated[HttpUrl, WithJsonSchema({"type": "string"})]


class CatalogEngine(BaseModel):
    """Хранит возможные обозначения одной версии с учётом года и рынка."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    sources: list[Annotated[HttpUrl, WithJsonSchema({"type": "string"})]] = Field(max_length=5)
    power_hp: list[Annotated[int, Field(gt=0, le=5000)]] = Field(max_length=12)
    displacement_cm3: int | None = Field(gt=0, le=20000)
    marketplace_fuels: list[Fuel] = Field(max_length=5)
    drive: Literal["full", "rear", "front"] | None
    model_year_generation: CatalogModelYear | None = None

    @property
    def displacement_bounds(self) -> tuple[int, int] | None:
        """Возвращает границы в см³, охватывающие точный и округлённый до 0,1 л объём."""
        if self.displacement_cm3 is None:
            return None
        rounded = ((self.displacement_cm3 + 50) // 100) * 100
        return min(rounded, self.displacement_cm3), max(rounded, self.displacement_cm3)
