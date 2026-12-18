"""Запись только структурированной части запроса на границе воркеров."""

import logging
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.schemas import CarListing, CarSearchFilters
from app.ready.models import Profile, fingerprint, requested

log = logging.getLogger(__name__)


@dataclass
class DemandCapture:
    """Обогащает событие до выбора машины, изолируя недоступность аналитики."""

    session: AsyncSession
    identity: str

    async def mail(self, filters: CarSearchFilters) -> None:
        """Сохраняет первоначальный набор фильтров без исходного текста."""
        try:
            if profile := requested(filters):
                await self.save(profile)
        except ValueError:
            log.warning("Не распознаны условия для статистики спроса")

    async def web(self, listing: CarListing) -> None:
        """Уточняет параметры прямой ссылки ещё до проверки цены и фото."""
        try:
            profile = Profile(
                brand=listing.brand,
                model=listing.model,
                year_from=listing.year,
                year_to=listing.year,
                power_hp=listing.power_hp,
                engine_volume_cm3=listing.engine_volume_cm3,
                fuel_type=listing.fuel_type,
                transmission=listing.transmission,
                trim=str(listing.extra.get("equipment_display") or "") or None,
            )
            await self.save(profile)
        except ValueError:
            log.warning("Не распознаны характеристики ссылки для статистики")

    async def save(self, profile: Profile) -> None:
        """Обновляет только уже созданную позицию, сохраняя ручные уточнения."""
        try:
            async with self.session.begin():
                await self.session.execute(
                    text(
                        "UPDATE ready.demand SET items=jsonb_build_array(CAST(:spec AS jsonb)),"
                        "quality=3 WHERE id=:id AND quality<=3"
                    ),
                    {"spec": profile.model_dump_json(), "id": fingerprint(self.identity)},
                )
        except SQLAlchemyError:
            log.warning("Пропущено обогащение спроса id=%s", fingerprint(self.identity))
