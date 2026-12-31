"""Выбор и проверка условий в форме автомобильного каталога Авито."""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Locator, Page, Response
from pydantic import BaseModel, Field, ValidationError
from scrapling import Selector

from app.domain.fuel import allows_petrol_hybrids, fuel_alternatives
from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import color_alternatives
from app.parsers.avito import (
    GENERATION_INPUT,
    SEARCH_EMPTY,
    SEARCH_EMPTY_TEXT,
    is_search_destination,
)
from app.providers.base import ProviderRequestRejected, ProviderUnavailable

log = logging.getLogger(__name__)
_COLORS = {
    "black": ("Чёрный",),
    "white": ("Белый",),
    "grey": ("Серый",),
    "silver": ("Серебряный",),
    "brown": ("Коричневый",),
    "blue": ("Синий", "Голубой"),
    "red": ("Красный",),
    "green": ("Зелёный",),
    "beige": ("Бежевый",),
    "orange": ("Оранжевый",),
    "yellow": ("Жёлтый",),
    "серебряный": ("Серебряный",),
    "золотой": ("Золотой",),
    "бордовый": ("Бордовый",),
    "фиолетовый": ("Фиолетовый",),
    "пурпурный": ("Пурпурный",),
    "розовый": ("Розовый",),
}
_DRIVES = {"full": "Полный", "rear": "Задний", "front": "Передний"}
_FUELS = {
    "petrol": "Бензин",
    "diesel": "Дизель",
    "hybrid": "Гибрид",
    "electric": "Электро",
    "lpg": "Газ",
}
_GEARS = {
    "automatic": "Автоматическая",
    "cvt": "Вариатор",
    "robot": "Робот",
    "manual": "Механика",
}
_STEERING = {"левый": 8854, "left": 8854, "лев": 8854, "правый": 8855, "right": 8855, "прав": 8855}
_BODIES = {"suv": "Внедорожник", "sedan": "Седан", "coupe": "Купе", "hatchback": "Хэтчбек"}
_PAGE_TIMEOUT = 15_000


@dataclass(frozen=True)
class FormField:
    """Описывает поле и требуемое значение независимо от состояния вкладки.

    :ivar kind: Категория сообщения.
    :ivar value: Исходное значение для проверки.
    :ivar marker: Признак для распознавания.
    """

    kind: Literal["number", "radio", "checkbox", "color", "volume", "body", "sort"]
    value: str
    marker: str = ""


def _engine_fields(filters: CarSearchFilters) -> list[FormField]:
    """Переводит границы объёма из см³ в шаг формы 0,1 л и учитывает справочную мощность.

    :param filters: Условия поиска автомобиля.
    :returns: Поля формы поиска.
    """
    engine = filters.catalog_engine
    lower = upper = None
    if filters.engine_volume_cm3:
        lower = filters.engine_volume_cm3
    elif filters.nominal_engine_volume_cm3:
        lower = upper = filters.nominal_engine_volume_cm3
    elif engine and engine.displacement_bounds:
        lower, upper = engine.displacement_bounds
    fields = []
    for side, volume in (("from", lower), ("to", upper)):
        if volume:
            label = f"{(volume + 50) // 100 / 10:.1f} л"
            fields.append(FormField("volume", label, f"params[162396]/slider-{side}"))
    if filters.power_hp is not None:
        fields.append(FormField("number", str(int(filters.power_hp)), "params[110011]-from/input"))
    elif engine and engine.power_hp:
        for side, power in (("from", min(engine.power_hp)), ("to", max(engine.power_hp))):
            fields.append(FormField("number", str(power), f"params[110011]-{side}/input"))
    return fields


def avito_form_fields(filters: CarSearchFilters) -> list[FormField]:
    """Собирает условия текущей попытки без подмены пожеланий обязательными фильтрами.

    :param filters: Условия поиска автомобиля.
    :returns: Поля формы поиска.
    """
    fields: list[FormField] = []
    if filters.vehicle_condition:
        value = "14755" if filters.vehicle_condition == "new" else "14756"
        fields.append(FormField("radio", value, "params[1283]"))
    mileage = filters.search_max_mileage_km
    for marker, number in (
        ("params[164669]-from/input", filters.year_from),
        ("params[164669]-to/input", filters.year_to),
        ("params[2687]-to/input", mileage if mileage is not None else filters.max_mileage_km),
        ("price-from/input", filters.price_min if filters.currency == "RUB" else None),
        ("price-to/input", filters.price_max if filters.currency == "RUB" else None),
    ):
        if number is not None:
            fields.append(FormField("number", str(int(number)), marker))
    if gear := _GEARS.get(filters.transmission or ""):
        fields.append(FormField("checkbox", gear))
    if drive := _DRIVES.get(filters.drive or ""):
        fields.append(FormField("checkbox", drive))
    fuels = list(fuel_alternatives(filters.fuel_type))
    if allows_petrol_hybrids(filters):
        fuels.append("hybrid")
    for fuel in dict.fromkeys(fuels):
        if fuel in _FUELS:
            fields.append(FormField("checkbox", _FUELS[fuel]))
    fields.extend(_engine_fields(filters))
    if filters.search_no_damage:
        fields.append(FormField("radio", "8856", "params[697]"))
    if filters.search_in_stock:
        fields.append(FormField("radio", "3075828", "params[130109]"))
    if steering := _STEERING.get((filters.steering_wheel or "").casefold()):
        fields.append(FormField("radio", str(steering), "params[696]"))
    if filters.body_type:
        body = filters.body_type.casefold()
        fields.append(FormField("body", _BODIES.get(body, body)))
    colors = filters.search_colors or color_alternatives(filters.color)
    if all(color in _COLORS for color in colors):
        for color in dict.fromkeys(colors):
            fields.extend(FormField("color", label) for label in _COLORS[color])
    if filters.sort_by_price:
        fields.append(FormField("sort", "Дешевле", "sort/title"))
    return fields


def _marker(tab: Page, marker: str) -> Locator:
    """Находит элемент по метке Авито, включая метки с квадратными скобками.

    :param tab: Вкладка браузера.
    :param marker: Признак для распознавания.
    :returns: Элемент интерфейса для проверки.
    """
    return tab.locator(f'[data-marker="{marker}"]').first


def _control(tab: Page, field: FormField) -> Locator:
    """Находит переключатель по точной подписи, исключая текст объявлений.

    :param tab: Вкладка браузера.
    :param field: Имя проверяемого поля.
    :returns: Элемент интерфейса для проверки.
    """
    if field.kind == "radio":
        return _marker(tab, f"{field.marker}/option({field.value})")
    label = re.compile(r"^\s*" + re.escape(field.value) + r"\s*$", re.I)
    if field.kind == "body":
        return tab.locator('[data-marker^="car-body-type("]').filter(has_text=label).first
    if field.kind in {"checkbox", "color"}:
        control = tab.locator('[role="checkbox"]').filter(has_text=label).first
        if field.kind == "color" and not control.is_visible():
            expand = _marker(tab, "params[633]/show-button")
            if expand.is_visible():
                expand.click(timeout=3000)
        return control
    return _marker(tab, field.marker)


def _selected(control: Locator, field: FormField) -> bool:
    """Читает фактическое состояние элемента после перерисовки формы.

    :param control: Контрольный адрес.
    :param field: Имя проверяемого поля.
    :returns: True, если вариант выбран.
    """
    if field.kind == "number":
        return re.sub(r"\s", "", control.input_value(timeout=3000)) == field.value
    if field.kind == "radio":
        return control.locator("input").is_checked(timeout=3000)
    if field.kind == "body":
        return "item_selected" in (control.get_attribute("class", timeout=3000) or "")
    if field.kind == "sort":
        return control.inner_text(timeout=3000).strip() == field.value
    if field.kind == "volume":
        return control.locator("select option:checked").inner_text(timeout=3000) == field.value
    return control.get_attribute("aria-checked", timeout=3000) == "true"


def _choose(tab: Page, control: Locator, field: FormField) -> None:
    """Применяет одно изменение и ждёт перехода к обновлённой выдаче.

    :param tab: Вкладка браузера.
    :param control: Контрольный адрес.
    :param field: Имя проверяемого поля.
    """
    previous = tab.url
    if field.kind == "number":
        control.fill(field.value, timeout=4000)
        control.press("Tab", timeout=3000)
    elif field.kind == "volume":
        _marker(tab, field.marker + "/search-input").click(timeout=4000)
        dropdown = _marker(tab, field.marker + "/dropdown")
        dropdown.get_by_text(field.value, exact=True).click(timeout=4000)
    elif field.kind == "sort":
        control.click(timeout=4000)
        _marker(tab, "sort/custom-option(1)").click(timeout=4000)
    else:
        control.click(timeout=4000)
    _wait_for_update(tab, previous)


def _wait_for_update(tab: Page, previous: str) -> None:
    """Игнорирует изменения служебного context, пока не обновился фильтр или страница.

    :param tab: Вкладка браузера.
    :param previous: Предыдущая версия данных.
    """
    tab.wait_for_function(
        """old => {
            const before = new URL(old), after = new URL(location.href);
            return before.pathname !== after.pathname ||
                ['f', 's', 'p'].some(key =>
                    before.searchParams.get(key) !== after.searchParams.get(key));
        }""",
        arg=previous,
        timeout=_PAGE_TIMEOUT,
    )


class _Item(BaseModel):
    """Читает дату допуска объявления к публикации в миллисекундах, без даты продвижения.

    :ivar id: Идентификатор записи.
    :ivar timestamp: Время наблюдения.
    """

    id: int | str | None = None
    timestamp: int | None = Field(default=None, alias="allowTimeStamp")


class _Catalog(BaseModel):
    """Извлекает только поля объявлений, необходимые для отбора по давности.

    :ivar items: Элементы выборки.
    """

    items: list[_Item]


class _SearchUpdate(BaseModel):
    """Описывает ответ Авито на изменение фильтров в открытом каталоге.

    :ivar catalog: Справочник для проверки данных.
    """

    catalog: _Catalog


def _publication_dates(response: Response | None) -> dict[str, datetime]:
    """Дополняет видимые даты по ID из ответа формы, если Авито скрыло дату в выдаче.

    :param response: Ответ внешнего сервиса.
    :returns: Даты публикации по объявлениям.
    """
    if response is None or response.status != 200:
        return {}
    try:
        update = _SearchUpdate.model_validate_json(response.body())
    except (BrowserError, ValidationError):
        log.warning("Не удалось прочитать даты из обновлённой выдачи Авито")
        return {}
    return {
        str(item.id): datetime.fromtimestamp(item.timestamp / 1000, UTC)
        for item in update.catalog.items
        if item.id and item.timestamp and 10**12 <= item.timestamp < 10**13
    }


@dataclass(frozen=True)
class AppliedFilters:
    """Связывает проверенные настройки формы и даты с конкретной выдачей.

    :ivar url: Адрес ресурса.
    :ivar dates: Даты для проверки.
    """

    url: str
    dates: dict[str, datetime]


def _vehicle_selection(tab: Page) -> list[str]:
    """Запоминает выбранные марку, модель и поколение до перерисовки фильтров.

    :param tab: Вкладка браузера.
    :returns: Варианты выбора автомобиля.
    """
    return tab.locator(
        'input[data-marker="params[110000]/multiselect-outline-input/input"],'
        'input[data-marker="params[110001]/multiselect-outline-input/input"],' + GENERATION_INPUT,
    ).evaluate_all("inputs => inputs.map(input => input.value.trim())")


def apply_avito_filters(tab: Page, url: str, filters: CarSearchFilters) -> AppliedFilters | None:
    """Задаёт условия в исходной выдаче и проверяет каждое после последнего изменения.

    :param tab: Вкладка браузера.
    :param url: Адрес ресурса.
    :param filters: Условия поиска автомобиля.
    :returns: Применённые условия поиска, если есть, иначе None.
    :raises ProviderRequestRejected: Площадка отклонила запрос.
    :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
    """
    fields = avito_form_fields(filters)
    if not fields or not is_search_destination(url, tab.url, navigation=True):
        return None
    page = Selector(tab.content())
    if not is_search_destination(url, tab.url, page=page):
        raise ProviderRequestRejected("Авито изменило автомобиль перед выбором фильтров")
    if page.css(SEARCH_EMPTY) or SEARCH_EMPTY_TEXT.search(
        " ".join(page.css("h1::text, h2::text").getall())
    ):
        return None
    tab.locator('[data-marker="params[110000]/multiselect-outline-input/input"]').first.wait_for(
        state="attached",
        timeout=_PAGE_TIMEOUT,
    )
    vehicle = _vehicle_selection(tab)
    latest: Response | None = None

    def remember_update(response: Response) -> None:
        """Сохраняет только последний ответ списка объявлений текущей вкладки.

        :param response: Ответ внешнего сервиса.
        """
        nonlocal latest
        if response.url.partition("?")[0] == "https://www.avito.ru/web/1/js/items":
            latest = response

    tab.on("response", remember_update)
    try:
        applied = []
        for field in fields:
            control = _control(tab, field)
            if not control.is_visible() and field.kind in {"checkbox", "body"}:
                # Состав коробок, кузовов и двигателей зависит от выбранной модели.
                log.info("В форме Авито нет варианта %s, проверяю по карточкам", field.kind)
                continue
            if not _selected(control, field):
                _choose(tab, control, field)
            applied.append(field)
        number = parse_qs(urlsplit(url).query).get("p", ["1"])[0]
        if number != parse_qs(urlsplit(tab.url).query).get("p", ["1"])[0]:
            previous = tab.url
            _marker(tab, f"pagination-button/page({number})").click(timeout=5000)
            _wait_for_update(tab, previous)
        for field in applied:
            if not _selected(_control(tab, field), field):
                raise ProviderUnavailable(f"Авито сбросило фильтр {field.marker or field.kind}")
        if vehicle != _vehicle_selection(tab):
            raise ProviderRequestRejected("Авито изменило автомобиль при выборе фильтров")
        return AppliedFilters(tab.url, _publication_dates(latest))
    finally:
        tab.remove_listener("response", remember_update)
