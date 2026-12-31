"""Параметры основной и дополнительной выдачи по заявке."""

from app.catalog.model_identity import resolve_catalog_model
from app.domain.fuel import allows_petrol_hybrids
from app.domain.mercedes import e_class_search_indexes, g_class_amg_model
from app.domain.photo_colors import base_body_colors
from app.domain.publication import RECENT_DAYS
from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import lexus_search_variant


def marketplace_filters(filters: CarSearchFilters) -> CarSearchFilters:
    """Строит запрос площадки с учётом частично заполненных карточек.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    filters = resolve_catalog_model(filters)
    if filters.sort_by_price:
        # Исходное письмо вернуло бы снятые ограничения в запрос веб-поиска.
        petrol_only = filters.fuel_type == "petrol" and not allows_petrol_hybrids(filters)
        filters = filters.model_copy(
            update={"search_request": "", "preferences": "без гибридов" if petrol_only else ""},
        )
    lexus_variant = (
        lexus_search_variant(filters.model, filters.modification)
        if filters.brand == "Lexus" and filters.model
        else None
    )
    g_class_amg = (
        g_class_amg_model(filters.model, filters.modification)
        if filters.brand == "Mercedes-Benz" and filters.model
        else None
    )
    search_filters = CarSearchFilters(
        brand=filters.brand,
        model=filters.model,
        modification=filters.modification
        if (
            filters.catalog_engine
            or e_class_search_indexes(filters)
            or lexus_variant
            or g_class_amg
            or (filters.brand == "Cadillac" and filters.model == "Escalade")
        )
        else None,
        city=filters.city,
        restyling=filters.restyling,
        generation_code=filters.generation_code,
        trim_level=filters.trim_level,
        countries=["RU"],
        limit=100,
        sort_by_price=True,
        year_from=filters.year_from,
        year_to=filters.year_to,
        model_year=filters.model_year,
        search_colors=base_body_colors(filters.color),
        search_max_mileage_km=filters.max_mileage_km,
        engine_volume_cm3=filters.engine_volume_cm3,
        nominal_engine_volume_cm3=filters.nominal_engine_volume_cm3,
        power_hp=filters.power_hp,
        fuel_type=filters.fuel_type,
        transmission=filters.transmission,
        drive=filters.drive,
        body_type=filters.body_type,
        steering_wheel=filters.steering_wheel,
        trim=filters.trim,
        preferences=filters.preferences,
        search_request=filters.search_request,
        vat_required=filters.vat_required,
        excluded_interior_colors=filters.excluded_interior_colors,
        interior_colors=filters.interior_colors,
        preferred_body_colors=filters.preferred_body_colors,
        excluded_body_colors=filters.excluded_body_colors,
        search_recent_days=filters.search_recent_days or RECENT_DAYS,
        search_no_damage=True,
        search_in_stock=True,
    )
    return search_filters.with_catalog_engine(filters.catalog_engine).with_generation(
        filters.generation,
        body_code=filters.body_code,
    )
