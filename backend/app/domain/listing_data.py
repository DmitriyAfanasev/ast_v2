"""Слияние JSON-представлений карточки объявления без потери деталей."""

from pydantic import JsonValue

from app.domain.schemas import CarListing

type ListingData = dict[str, JsonValue]

LISTING_IN_STOCK_FIELD = "listing_in_stock"


def is_out_of_stock(listing: CarListing) -> bool:
    """Проверяет, отметила ли площадка объявление как недоступное для покупки из наличия.

    :param listing: Карточка объявления.
    :returns: True, если автомобиля нет в наличии.
    """
    return listing.extra.get(LISTING_IN_STOCK_FIELD) is False


def _mapping(value: JsonValue) -> dict[str, JsonValue]:
    """Возвращает значение как словарь или пустой словарь для остальных типов.

    :param value: Исходное значение для проверки.
    :returns: Поля записи в формате JSON.
    """
    return dict(value) if isinstance(value, dict) else {}


def merge_listing_data(existing: ListingData, incoming: ListingData) -> ListingData:
    """Сливает данные объявления, не теряя ранее загруженные характеристики детальной карточки.

    :param existing: Ранее сохранённые данные.
    :param incoming: Входящие данные.
    :returns: Объединённые характеристики объявления.
    """
    result: ListingData = dict(existing)
    for key, value in incoming.items():
        if key in {"extra", "provenance", "originals"}:
            previous = _mapping(existing.get(key))
            previous.update(_mapping(value))
            if key == "extra":
                attrs = _mapping(_mapping(existing.get("extra")).get("attributes"))
                attrs.update(_mapping(_mapping(value).get("attributes")))
                if attrs:
                    previous["attributes"] = attrs
            result[key] = previous
        elif (
            key == "photos"
            and _mapping(existing.get("extra")).get("details_fetched_at")
            and not _mapping(incoming.get("extra")).get("details_fetched_at")
        ):
            result[key] = existing.get("photos") or value
        elif value is not None and value != "" and value != []:
            result[key] = value
        elif key not in result:
            result[key] = value
    return result
