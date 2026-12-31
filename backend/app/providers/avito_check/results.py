"""Учитывает результаты проверки доступа к карточкам Авито в пределах провайдера."""

import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Page
from patchright.sync_api import TimeoutError as BrowserTimeout

from app.domain.errors import InvalidListing
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
)

log = logging.getLogger(__name__)
type CheckMode = Literal["automatic", "manual"]


class CheckResult(StrEnum):
    """Различает подтверждение доступа и причины неудачи.

    :cvar SUCCESS: Успешное завершение.
    :cvar REJECTED: Вариант отклонён.
    :cvar TIMEOUT: Превышено время ожидания.
    :cvar LOAD_ERROR: Ошибка загрузки.
    :cvar INVALID_LISTING: Недопустимое объявление.
    """

    SUCCESS = "success"
    REJECTED = "rejected"
    TIMEOUT = "timeout"
    LOAD_ERROR = "load_error"
    INVALID_LISTING = "invalid_listing"


class ManualCheckTimeout(InvalidListing):
    """Пользователь не открыл карточку за отведённое время."""


def wait_for_manual_check(page: Page, *, timeout_seconds: int) -> None:
    """Ждёт появления карточки в текущей вкладке после действий пользователя.

    :param page: Страница площадки.
    :param timeout_seconds: Предельное время ожидания в секундах.
    :raises ManualCheckTimeout: Истекло время ручной проверки Авито.
    """
    log.info(
        "Пройдите проверку Авито в открытом окне в течение %s с",
        timeout_seconds,
        extra={"event_fields": {"platform": "avito", "timeout_seconds": timeout_seconds}},
    )
    try:
        page.locator('[data-marker="item-view/title-info"]').first.wait_for(
            state="visible",
            timeout=timeout_seconds * 1000,
        )
    except BrowserTimeout as exc:
        raise ManualCheckTimeout("Истекло время ручной проверки Авито") from exc


@dataclass
class CheckProgress:
    """Переносит результат действия во вкладке за границу вызова Scrapling.

    :ivar mode: Режим выполнения операции.
    :ivar failure: Причина отказа.
    :ivar action_error: Ошибка действия на странице.
    :ivar browser_page: Открытая страница браузера.
    """

    mode: CheckMode
    failure: CheckResult = CheckResult.REJECTED
    action_error: BrowserError | OSError | RuntimeError | InvalidListing | None = None
    browser_page: Page | None = field(default=None, repr=False)


@dataclass
class CheckStatistics:
    """Считает этапы проверок в одном потоке браузера, включая ручные проверки.

    :ivar counts: Количество по каждому идентификатору.
    """

    counts: Counter[CheckResult] = field(default_factory=Counter)

    def record(self, mode: CheckMode, result: CheckResult) -> None:
        """Пишет одно итоговое событие на этап без адреса, cookies и содержимого страницы.

        :param mode: Режим выполнения операции.
        :param result: Результат выполнения операции.
        """
        self.counts[result] += 1
        passed = self.counts[CheckResult.SUCCESS]
        log.log(
            logging.INFO if result == CheckResult.SUCCESS else logging.WARNING,
            "Завершена проверка доступа Авито",
            extra={
                "event_fields": {
                    "platform": "avito",
                    "event": "avito_check_finished",
                    "check_mode": mode,
                    "check_result": result.value,
                    "checks_succeeded": passed,
                    "checks_failed": self.counts.total() - passed,
                },
            },
        )

    @contextmanager
    def track(self, mode: CheckMode) -> Iterator[CheckProgress]:
        """Учитывает успех после разбора карточки и сохраняет исходные исключения.

        :param mode: Режим выполнения операции.
        :yields: Промежуточные состояния проверки.
        """
        progress = CheckProgress(mode)
        try:
            yield progress
        except (ManualCheckTimeout, BrowserTimeout, TimeoutError):
            self.record(progress.mode, CheckResult.TIMEOUT)
            raise
        except ProviderAccessRestricted:
            self.record(progress.mode, progress.failure)
            raise
        except (InvalidListing, ProviderRequestRejected):
            self.record(progress.mode, CheckResult.INVALID_LISTING)
            raise
        except (BrowserError, OSError, RuntimeError):
            self.record(progress.mode, CheckResult.LOAD_ERROR)
            raise
        else:
            self.record(progress.mode, CheckResult.SUCCESS)
