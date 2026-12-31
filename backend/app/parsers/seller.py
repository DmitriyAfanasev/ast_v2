"""Извлечение публичного названия организации продавца."""

from bs4 import Tag
from pydantic import JsonValue

from app.domain.seller_exclusions import SELLER_NAME_LIMIT
from app.domain.seller_type import SELLER_TYPE_FIELD, SellerType, combine_seller_types


def _name(value: JsonValue) -> str | None:
    """Возвращает ограниченное по длине название без лишних пробелов.

    :param value: Исходное значение для проверки.
    :returns: Название, если есть, иначе None.
    """
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 0 < len(name) <= SELLER_NAME_LIMIT else None


def organization_from_offer(seller: JsonValue) -> str | None:
    """Извлекает название организации из поля seller структурированной карточки.

    :param seller: Сведения о продавце.
    :returns: Название организации, если есть, иначе None.
    """
    if not isinstance(seller, dict):
        return None
    kind = seller.get("@type")
    if kind not in ("Organization", "AutoDealer", "LocalBusiness"):
        return None
    return _name(seller.get("name"))


def visible_seller_name(node: Tag | None) -> str | None:
    """Читает название из отдельного публичного элемента продавца.

    :param node: Узел разметки.
    :returns: Видимое имя продавца, если есть, иначе None.
    """
    return _name(node.get_text(" ", strip=True)) if node is not None else None


def record_seller_type(
    extra: dict[str, JsonValue],
    seller: JsonValue = None,
    label: str = "",
) -> None:
    """Объединяет тип из JSON-LD и метку площадки, сохраняя конфликты как неизвестные.

    :param extra: Дополнительные данные площадки.
    :param seller: Сведения о продавце.
    :param label: Подпись для отображения.
    """
    kind = seller.get("@type") if isinstance(seller, dict) else None
    signals = set()
    if kind == "Person":
        signals.add(SellerType.INDIVIDUAL)
    elif kind in ("Organization", "AutoDealer", "LocalBusiness", "Corporation"):
        signals.add(SellerType.BUSINESS)
    badge = " ".join(label.casefold().split())
    if badge == "официальный дилер":
        signals.add(SellerType.OFFICIAL_DEALER)
    elif badge in ("компания", "автосалон", "дилер", "юридическое лицо", "ип"):
        signals.add(SellerType.BUSINESS)
    elif badge in ("частное лицо", "частный продавец", "физическое лицо"):
        signals.add(SellerType.INDIVIDUAL)
    previous = extra.get(SELLER_TYPE_FIELD)
    if isinstance(previous, str) and previous in SellerType:
        signals.add(SellerType(previous))
    result = combine_seller_types(*signals)
    if result is not None:
        extra[SELLER_TYPE_FIELD] = result.value
