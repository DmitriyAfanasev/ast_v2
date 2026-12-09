"""Извлечение публичного названия организации продавца."""

from bs4 import Tag

from app.domain.seller_exclusions import SELLER_NAME_LIMIT


def _name(
    value: object,
) -> str | None:
    """Возвращает ограниченное по длине название без лишних пробелов."""
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 0 < len(name) <= SELLER_NAME_LIMIT else None


def organization_from_offer(
    seller: object,
) -> str | None:
    """Извлекает название организации из поля seller структурированной карточки."""
    if not isinstance(seller, dict):
        return None
    kind = seller.get("@type")
    if kind not in ("Organization", "AutoDealer", "LocalBusiness"):
        return None
    return _name(seller.get("name"))


def visible_seller_name(
    node: Tag | None,
) -> str | None:
    """Читает название из отдельного публичного элемента продавца."""
    return _name(node.get_text(" ", strip=True)) if node is not None else None
