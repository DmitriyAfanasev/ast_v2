"""Читает явно показанный населённый пункт без геокодирования и угадывания URL."""

import re

from pydantic import JsonValue


def parse_city(value: JsonValue) -> str | None:
    """Возвращает название населённого пункта или ``None``, если строка на него не похожа.

    :param value: Исходное значение для проверки.
    :returns: Название города, если есть, иначе None.
    """
    if not isinstance(value, str):
        return None
    for part in value.split(","):
        city = " ".join(part.split())
        city = re.sub(r"^(?:г\.?\s+|город\s+)", "", city, flags=re.I)
        if not city or len(city) > 200 or city.casefold() == "показать карту":
            continue
        if re.search(
            r"\b(?:обл(?:асть)?|край|республика|респ|район|р-н|округ|городское поселение)\b",
            city,
            re.I,
        ):
            continue
        if re.match(r"^(?:ул\.?|улица|проспект|пр-кт|переулок|пер\.?|шоссе|наб\.?)\b", city, re.I):
            continue
        if city[0].isalpha() and all(c.isalpha() or c in " .'-" for c in city):
            return city
    return None
