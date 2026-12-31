"""Выбор паузы перед повтором поиска и чтения карточек."""

import httpx

from app.offers.search.contracts import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)


def retry_delay(source: str, error: Exception, attempt: int) -> int | None:
    """Возвращает паузу в секундах после попытки с номером от нуля или запрещает повтор.

    :param source: Источник данных.
    :param error: Сведения о сбое.
    :param attempt: Номер попытки обработки.
    :returns: Задержка до повтора в секундах, если есть, иначе None.
    """
    if isinstance(error, (ProviderAccessRestricted, ProviderRequestRejected)):
        return None
    if isinstance(error, ProviderUnavailable) and error.status_code in {401, 403, 429, 439}:
        return None
    network = (TimeoutError, httpx.TimeoutException, httpx.NetworkError)
    transient = isinstance(error, network) or isinstance(error.__cause__, network)
    retries = 2 if transient and source in {"auto_ru", "avito", "drom"} else 1
    return 2**attempt if attempt < retries else None
