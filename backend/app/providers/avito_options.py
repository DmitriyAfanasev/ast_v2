"""Чтение дополнительных опций с открытой карточки Авито."""

import logging

from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Page
from patchright.sync_api import TimeoutError as BrowserTimeout

log = logging.getLogger(__name__)

_READ_OPTIONS = r"""(preview = null) => {
    const normalize = value => value.replace(/\s+/g, " ").trim();
    const prefix = "item-view/item-advanced-params-group";
    const groups = document.querySelectorAll(`[data-marker="${prefix}"]`);
    const contextualTitles = new Set([
        "Подушки безопасности", "Обогрев", "Электропривод", "Электростеклоподъемники",
        "Электростеклоподъёмники",
    ]);
    const options = new Set();
    for (const group of groups) {
        const heading = group.querySelector(`[data-marker="${prefix}-title"]`);
        const title = normalize(heading?.textContent ?? "");
        const items = group.querySelectorAll(`[data-marker="${prefix}-list"] > li`);
        for (const item of items) {
            if (!item.getClientRects().length || getComputedStyle(item).visibility !== "visible") {
                continue;
            }
            const value = normalize(item.innerText);
            if (!value) continue;
            const option = contextualTitles.has(title)
                ? `${title} ${value[0].toLocaleLowerCase("ru")}${value.slice(1)}`
                : value;
            if (option.length <= 160) options.add(option);
        }
    }
    const result = [...options].slice(0, 200);
    return !preview || result.some(value => !preview.includes(value)) ? result : null;
}"""


def collect_equipment_options(page: Page, url: str) -> list[str]:
    """Читает видимые опции и раскрывает список, ожидая новые пункты до пяти секунд.

    :param page: Страница площадки.
    :param url: Адрес ресурса.
    :returns: Собранные опции.
    """
    if page.url != url:
        return []
    preview: list[str] = []
    try:
        preview = page.evaluate(_READ_OPTIONS)
        button = page.get_by_text("Все опции", exact=True).first
        if not button.is_visible():
            return preview
        button.click(timeout=3000)
        expanded = page.wait_for_function(_READ_OPTIONS, arg=preview, timeout=5000).json_value()
        if page.url == url and isinstance(expanded, list):
            return list(dict.fromkeys([*preview, *expanded]))
    except BrowserTimeout:
        log.debug("Авито: полный список опций не открылся, видимых опций: %s", len(preview))
    except BrowserError as exc:
        log.debug("Авито: не удалось прочитать список опций (%s)", type(exc).__name__)
    return preview
