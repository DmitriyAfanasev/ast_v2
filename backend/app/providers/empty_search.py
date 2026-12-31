"""Распознавание подтверждённой пустой выдачи площадок."""

import re

from bs4 import BeautifulSoup


def is_empty_search(html: str, *, provider: str) -> bool:
    """Проверяет видимое сообщение площадки об отсутствии результатов поиска.

    :param html: Исходная разметка страницы.
    :param provider: Имя источника объявлений.
    :returns: True, если выдача пуста.
    """
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select('script, style, template, [hidden], [aria-hidden="true"]'):
        node.decompose()
    text = " ".join(soup.stripped_strings).casefold()
    text = re.sub(r"\s+", " ", text)
    if provider == "drom":
        return "по заданным условиям не найдено ни одного объявления" in text
    if provider == "auto_ru":
        if "ничего не найдено" in text:
            return True
        if "сбросьте фильтры" in text and "предложения с такими параметрами очень редки" in text:
            return True
        return any(
            " ".join(button.stripped_strings).casefold() == "нет предложений"
            for button in soup.select('button[disabled], [role="button"][aria-disabled="true"]')
        )
    return False
