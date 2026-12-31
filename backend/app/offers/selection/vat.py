"""Определение НДС по цене и условиям продавца."""

import re
from decimal import Decimal

from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing

# Сохраняем позиции букв для дословной цитаты из описания продавца.
_VAT_LETTERS = str.maketrans("ёЁacekopxyABCEHKMOPTX", "еЕасекорхуАВСЕНКМОРТХ")
_PRICE = r"(?:цена|цены|стоимость)"
_INCLUDED_PRICE = re.compile(
    rf"\b{_PRICE}\s+(?:указан[аыо]?\s+)?с\s+(?:полным\s+)?ндс\b"
    rf"|\b{_PRICE}\s+(?:включает|включен|с\s+учетом)\s+(?:полного\s+)?ндс\b"
    r"|\bндс(?:\s+\d+(?:[,.]\d+)?\s*%)?\s+(?:уже\s+)?включен\s+в\s+"
    r"(?:указанную\s+)?(?:цену|стоимость|сумму)\b",
    re.IGNORECASE,
)
_EXCLUDED_PRICE = re.compile(
    rf"\b{_PRICE}\s+(?:указан[аыо]?\s+)?без\s+(?:учета\s+)?ндс\b"
    r"|\bндс\s+не\s+входит\s+в\s+(?:цену|стоимость)\b",
    re.IGNORECASE,
)
_QUALIFIED_VAT = re.compile(
    r"возмож|может|можно|при\s+услов|по\s+запрос|по\s+договоренност|"
    r"физ(?:ическ\w*|\.?)\s*лиц|юр(?:идическ\w*|\.?)\s*лиц|доплат|сверху|\+\s*\d|"
    r"ндс\s+и\s+без\b|(?:^|\s)не\s+(?:цена|цены|стоимость)",
    re.IGNORECASE,
)
_BUYER = r"(?:юр(?:идическ\w*|\.?)|физ(?:ическ\w*|\.?))\s*лиц"
_SERVICE_BUYER = re.compile(rf"\bтрейд[ -]ин\s+для\s+{_BUYER}\w*\b", re.IGNORECASE)
_VAT_PURCHASE_OPTION = re.compile(
    r"\b(?:можно|возможно)\s+(?:приобрести|купить|оформить)"
    r"(?:[^\w]{1,24}за\s+наличные)?[^\w]{1,24}с\s+(?:полным\s+)?ндс\b",
    re.IGNORECASE,
)
_CONDITIONAL_LISTED_PRICE = re.compile(
    rf"\b{_PRICE}[^.!?\n]{{0,100}}\b(?:сформирован[аы]?|действу\w*|актуальн\w*)"
    r"\s+(?:только\s+)?(?:при\s+(?!любом\b)|для\s+)",
    re.IGNORECASE,
)
_SALE_WITH_VAT = re.compile(
    r"(?:^[^\w\n]*|\|[ \t]*)в[ \t]+том[ \t]+числе[ \t]+ндс"
    r"(?:[ \t]+по[ \t]+ставке)?(?:[ \t]+\d+(?:[,.]\d+)?[ \t]*%)?[^\w\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_VAT_AMOUNT = re.compile(
    rf"\b{_PRICE}\s*[:–—-]?\s*(\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}})+|\d{{6,}})"
    r"\s*(?:₽|руб(?:\.|лей|ля)?)?\s*[—–-]?\s*с\s+(?:полным\s+)?ндс\b"
    rf"|\b{_PRICE}\s+с\s+(?:полным\s+)?ндс\s*[:–—-]?\s*"
    r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{6,})"
    r"|\bндс(?:\s+\d+(?:[,.]\d+)?\s*%)?\s+(?:уже\s+)?включен\s+в\s+"
    r"(?:указанную\s+)?(?:цену|стоимость|сумму)\s*[:–—-]?\s*"
    r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{6,})",
    re.IGNORECASE,
)


def explicit_price_vat(source: str, *, has_sale_badge: bool = False) -> tuple[VatStatus, str]:
    """Распознаёт только прямые и не оговорённые утверждения о цене в объявлении.

    :param source: Источник данных.
    :param has_sale_badge: Есть ли отметка о продаже.
    :returns: Статус НДС и фрагмент цены.
    """
    text = source.translate(_VAT_LETTERS)
    found: list[tuple[VatStatus, re.Match[str]]] = []
    patterns = [
        (VatStatus.INCLUDED, _INCLUDED_PRICE),
        (VatStatus.EXCLUDED, _EXCLUDED_PRICE),
    ]
    if has_sale_badge:
        patterns.append((VatStatus.INCLUDED, _SALE_WITH_VAT))
    for status, pattern in patterns:
        for match in pattern.finditer(text):
            start = max((text.rfind(char, 0, match.start()) for char in ",;\n.!?"), default=-1) + 1
            ends = [text.find(char, match.end()) for char in ",;\n.!?"]
            end = min((pos for pos in ends if pos >= 0), default=len(text))
            clause = text[start:end]
            if pattern is _SALE_WITH_VAT:
                clause = f"{text[start : match.start()]} {text[match.end() : end]}"
            preceding = text[max(0, start - 60) : start]
            if _QUALIFIED_VAT.search(clause) or re.search(
                r"\b(?:возможно|вероятно|предположительно)\s*,\s*$",
                preceding,
                re.IGNORECASE,
            ):
                return VatStatus.UNKNOWN, ""
            found.append((status, match))
    if not found or len({status for status, _ in found}) != 1:
        return VatStatus.UNKNOWN, ""
    status, match = found[0]
    if _conflicting_terms(text, status):
        return VatStatus.UNKNOWN, ""
    return status, source[match.start() : match.end()]


def _conflicting_terms(text: str, status: VatStatus) -> bool:
    """Выявляет доплаты и противоречия за пределами цитаты о цене.

    :param text: Обрабатываемый текст.
    :param status: Состояние обработки.
    :returns: True, если обнаружены противоречивые признаки.
    """
    if re.search(
        r"\+\s*(?:\d|ндс)|\bплюс\s+(?:\d|ндс)|ндс\s+сверху|"
        r"доплат\w*[^.!?\n]{0,20}ндс|ндс[^.!?\n]{0,20}доплат",
        text,
        re.IGNORECASE,
    ):
        return True
    buyer_terms = _SERVICE_BUYER.sub("", text)
    if re.search(rf"\bдля\s+{_BUYER}", buyer_terms, re.IGNORECASE):
        return True
    if _CONDITIONAL_LISTED_PRICE.search(text):
        return True
    if re.search(r"\bндс\s+не\s+(?:включен|учтен)\b", text, re.IGNORECASE):
        return True
    if status == VatStatus.INCLUDED and re.search(r"\bбез\s+ндс\b", text, re.IGNORECASE):
        return True
    return (
        status == VatStatus.EXCLUDED
        and re.search(
            r"\bс\s+(?:полным\s+)?ндс\b",
            _VAT_PURCHASE_OPTION.sub("", text),
            re.IGNORECASE,
        )
        is not None
    )


def listing_vat(listing: CarListing) -> VatStatus:
    """Подтверждает НДС только по явной формулировке о цене этого автомобиля.

    :param listing: Карточка объявления.
    :returns: Статус НДС по найденным свидетельствам.
    """
    text = f"{listing.title}\n{listing.description_original}"
    normalized = text.translate(_VAT_LETTERS)
    for match in _VAT_AMOUNT.finditer(normalized):
        value = next(group for group in match.groups() if group is not None)
        amount = Decimal(re.sub(r"\s", "", value))
        if amount != listing.price:
            return VatStatus.UNKNOWN
    attributes = listing.extra.get("attributes")
    label_excluded = False
    label_included = False
    if isinstance(attributes, dict):
        labels = " ".join(str(key) for key in attributes).casefold()
        label_excluded = bool(re.search(r"\bбез\s+ндс\b", labels))
        label_included = bool(re.search(r"\bпродажа\s+с\s+ндс\b", labels))
    if label_included and label_excluded:
        return VatStatus.UNKNOWN
    price_status, _ = explicit_price_vat(
        _VAT_AMOUNT.sub("Цена с НДС", normalized),
        has_sale_badge=label_included,
    )
    if price_status == VatStatus.INCLUDED:
        return VatStatus.UNKNOWN if label_excluded else price_status
    if price_status == VatStatus.EXCLUDED:
        # Метка «Продажа с НДС» подтверждает возможность покупки, а не состав цены.
        return price_status
    # A qualifying or conflicting statement must not be overridden by a badge.
    if re.search(r"\bндс\b", text.translate(_VAT_LETTERS), re.IGNORECASE):
        return VatStatus.UNKNOWN
    if label_excluded:
        return VatStatus.EXCLUDED
    return VatStatus.UNKNOWN
