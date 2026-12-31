"""Распознавание ограничения доступа Авито и прохождение проверки с пазлом."""

import logging
import re
import time
from enum import Enum, auto

import cv2
import numpy as np
from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Page
from patchright.sync_api import TimeoutError as BrowserTimeout
from pydantic import PositiveInt
from pydantic.dataclasses import dataclass

from app.parsers.avito import SEARCH_EMPTY, SEARCH_EMPTY_TEXT, SEARCH_ITEM_LINK
from app.providers.avito_check.results import CheckResult
from app.providers.browser_diagnostics import screenshot_path

log = logging.getLogger(__name__)
RESTRICTED_STATUSES = frozenset({401, 403, 429, 439})
SEARCH_REDIRECT_TIMEOUT_SECONDS = 20
ACCESS_CHECK = re.compile(
    r"captcha|капч|доступ ограничен|проблем\w* с\s*ip|проверка безопасности"
    r"|подтвердите,? что вы не робот|слишком много запросов|проверяем браузер|проверка браузера",
    re.I,
)
BLOCK_PHRASES = (
    "доступ ограничен",
    "проблема с ip",
    "проверка безопасности",
    "страница не загрузилась",
    "слишком много запросов",
    "нужна небольшая проверка",
)


class CheckOutcome(Enum):
    """Описывает результат одной попытки проверки доступа.

    :cvar PASSED: Проверка пройдена.
    :cvar NEXT_PUZZLE: Переход к следующему заданию.
    :cvar STOP: Прекращение проверки.
    :cvar TIMEOUT: Превышено время ожидания.
    """

    PASSED = auto()
    NEXT_PUZZLE = auto()
    STOP = auto()
    TIMEOUT = auto()


@dataclass(frozen=True, kw_only=True)
class AvitoCheck:
    """Проверяет доступ в открытой вкладке с ограничением числа попыток.

    :ivar attempts: Число выполненных попыток.
    :ivar puzzle_timeout_ms: Время ожидания задания в мс.
    :ivar verification_result_timeout_ms: Время ожидания результата в мс.
    """

    attempts: PositiveInt = 3
    puzzle_timeout_ms: PositiveInt = 60_000
    verification_result_timeout_ms: PositiveInt = 60_000

    def __call__(self, page: Page) -> bool:
        """Возвращает признак доступа для вызова проверки как действия над страницей.

        :param page: Страница площадки.
        :returns: True, если проверка пройдена.
        """
        return self.check_page(page) == CheckResult.SUCCESS

    def check_page(self, page: Page, *, search: bool = False) -> CheckResult:
        """Проверяет доступ к карточке или загрузку выдачи и сохраняет снимок при отказе.

        :param page: Страница площадки.
        :param search: Разрешён ли поиск.
        :returns: Состояние доступа к странице.
        """
        try:
            result = self._wait_for_search_access(page) if search else self._check_page(page)
        except Exception:
            self._save_error_screenshot(page)
            raise
        if result is CheckResult.SUCCESS:
            self.save_checkpoint(page, "success")
        else:
            self._save_error_screenshot(page)
        return result

    def is_search_restricted(self, page: Page) -> bool:
        """Проверяет статус основного документа и признаки ограничения до закрытия вкладки.

        :param page: Страница площадки.
        :returns: True, если поиск ограничен.
        """
        status = page.evaluate("performance.getEntriesByType('navigation')[0]?.responseStatus")
        if status in RESTRICTED_STATUSES:
            return True
        heading = " ".join(page.locator("h1").all_text_contents())
        return bool(ACCESS_CHECK.search(heading)) or self.is_access_restricted(page)

    def is_check_required(self, page: Page) -> bool:
        """Сообщает, есть ли на вкладке пазл или кнопка автоматического прохождения.

        :param page: Страница площадки.
        :returns: True, если нужна проверка доступа.
        """
        for frame in page.frames:
            try:
                puzzle = frame.locator(".geetest_box").first
                if puzzle.count() and puzzle.is_visible():
                    return True
                button = frame.get_by_text("Пройти проверку", exact=True).first
                if button.count() and button.is_visible():
                    return True
            except BrowserError:
                continue
        return False

    def _wait_for_search_access(self, page: Page) -> CheckResult:
        """Ждёт загрузки документа с выдачей, включая переходы без изменения адреса.

        :param page: Страница площадки.
        :returns: Состояние доступа к странице.
        """
        # Локаторы заново разрешаются после смены документа. Промежуточный HTTP 200
        # с сообщением о перенаправлении ещё не подтверждает доступ к объявлениям.
        links = page.locator('[data-marker="item"]').locator(SEARCH_ITEM_LINK)
        empty = page.locator(SEARCH_EMPTY).filter(has_text=re.compile(r"\S"))
        heading = page.locator("h1, h2, h3").filter(has_text=SEARCH_EMPTY_TEXT)
        confirmation = page.get_by_text("Пройти проверку", exact=True).filter(visible=True)
        ready = links.or_(empty).or_(heading).or_(confirmation).first
        deadline = time.monotonic() + SEARCH_REDIRECT_TIMEOUT_SECONDS
        try:
            ready.wait_for(state="attached", timeout=SEARCH_REDIRECT_TIMEOUT_SECONDS * 1000)
            if confirmation.first.is_visible():
                return CheckResult.REJECTED
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            # Рекламные ресурсы и картинки могут задержать load при уже полной выдаче.
            page.wait_for_load_state("domcontentloaded", timeout=remaining_ms)
        except BrowserTimeout:
            if not self.is_search_restricted(page):
                raise
            return CheckResult.REJECTED
        if self.is_search_restricted(page):
            return CheckResult.REJECTED
        return CheckResult.SUCCESS

    def _check_page(self, page: Page) -> CheckResult:
        """Выполняет проверку доступа без обработки диагностического снимка.

        :param page: Страница площадки.
        :returns: Состояние доступа к странице.
        """
        page.wait_for_timeout(2000)
        if not self.is_access_restricted(page):
            return CheckResult.SUCCESS
        self.save_checkpoint(page, "detected")
        if not self.click_verification_button(page):
            log.warning("Авито запросило проверку, но кнопка прохождения не найдена")
            return CheckResult.REJECTED
        if not self.wait_for_puzzle(page):
            if self.is_verification_passed(page) and self.wait_for_access_restored(page):
                return CheckResult.SUCCESS
            return CheckResult.TIMEOUT
        for attempt in range(1, self.attempts + 1):
            log.info(
                "Попытка проверки Авито %s из %s",
                attempt,
                self.attempts,
                extra={
                    "event_fields": {
                        "platform": "avito",
                        "check_attempt": attempt,
                        "check_attempt_limit": self.attempts,
                    }
                },
            )
            outcome = self.try_puzzle_once(page)
            if outcome is CheckOutcome.PASSED:
                log.info("Проверка доступа Авито пройдена с попытки %s", attempt)
                return CheckResult.SUCCESS
            if outcome is CheckOutcome.TIMEOUT:
                return CheckResult.TIMEOUT
            if outcome is CheckOutcome.STOP or attempt == self.attempts:
                break
            if not self.wait_for_puzzle(page):
                if self.is_verification_passed(page) and self.wait_for_access_restored(page):
                    return CheckResult.SUCCESS
                return CheckResult.TIMEOUT
        log.warning("Автоматическая проверка доступа Авито не пройдена")
        return CheckResult.REJECTED

    def save_checkpoint(self, page: Page, stage: str) -> None:
        """Сохраняет этап проверки при заданном каталоге, не прерывая поиск при сбое.

        :param page: Страница площадки.
        :param stage: Этап обработки заявки.
        """
        try:
            path = screenshot_path(f"avito-check-{stage}")
            if path is None:
                return
            page.screenshot(path=str(path), timeout=5000, full_page=True)
            log.info("Скриншот проверки Авито: этап=%s файл=%s", stage, path.name)
        except Exception as exc:
            log.warning(
                "Не удалось сохранить скриншот ошибки проверки Авито: %s",
                type(exc).__name__,
            )

    def _save_error_screenshot(self, page: Page) -> None:
        """Сохраняет текущую вкладку при сбое, не меняя результат проверки.

        :param page: Страница площадки.
        """
        self.save_checkpoint(page, "error")

    def try_puzzle_once(self, page: Page) -> CheckOutcome:
        """Выполняет одну попытку и отличает смену пазла от завершения проверки.

        :param page: Страница площадки.
        :returns: Исход одной попытки проверки.
        """
        background = self.read_puzzle_background(page)
        self.save_checkpoint(page, "before-slider")
        if not background:
            log.warning("Изображение пазла проверки Авито не найдено")
            return CheckOutcome.STOP
        distance = self.estimate_slider_distance(page)
        if distance is None:
            log.warning("Не удалось вычислить сдвиг пазла проверки Авито")
            return CheckOutcome.STOP
        if not self.drag_slider(page, dx=distance):
            return CheckOutcome.STOP
        deadline = time.monotonic() + self.verification_result_timeout_ms / 1000
        while time.monotonic() < deadline:
            page.wait_for_timeout(500)
            if self.is_verification_passed(page):
                return (
                    CheckOutcome.PASSED
                    if self.wait_for_access_restored(page)
                    else CheckOutcome.TIMEOUT
                )
            if not self.is_access_restricted(page):
                return CheckOutcome.PASSED
            try:
                current = self.read_puzzle_background(page)
            except BrowserError:
                # После неудачной попытки проверка может заменить свой DOM.
                continue
            if current and current != background:
                self.save_checkpoint(page, "next-puzzle")
                return CheckOutcome.NEXT_PUZZLE
        self.save_checkpoint(page, "result-timeout")
        return CheckOutcome.TIMEOUT

    def is_verification_passed(self, page: Page) -> bool:
        """Распознаёт промежуточное сообщение о проверке до перенаправления.

        :param page: Страница площадки.
        :returns: True, если проверка завершена успешно.
        """
        try:
            message = page.get_by_text("Проверка пройдена", exact=False).first
            return message.count() > 0 and message.is_visible()
        except BrowserError:
            return False

    def wait_for_access_restored(self, page: Page) -> bool:
        """Ждёт снятия страницы ограничения после сообщения об успешной проверке.

        :param page: Страница площадки.
        :returns: True, если доступ восстановлен в срок.
        """
        deadline = time.monotonic() + self.verification_result_timeout_ms / 1000
        while time.monotonic() < deadline:
            page.wait_for_timeout(500)
            if not self.is_access_restricted(page):
                return True
        return False

    def is_access_restricted(self, page: Page) -> bool:
        """Проверяет, показывает ли открытая страница ограничение доступа.

        :param page: Страница площадки.
        :returns: True, если доступ ограничен.
        """
        title = page.title().lower()
        if ACCESS_CHECK.search(title):
            return True
        body = page.locator("body").inner_text(timeout=5000).lower()[:3000]
        if any(phrase in body for phrase in BLOCK_PHRASES):
            return True
        return self.is_check_required(page)

    def click_verification_button(self, page: Page) -> bool:
        """Нажимает кнопку прохождения проверки, если она есть.

        :param page: Страница площадки.
        :returns: True, если кнопка нажата.
        """

        for frame in page.frames:
            try:
                button = frame.get_by_text("Пройти проверку", exact=True).first
                if button.count() and button.is_visible():
                    button.click(timeout=5000, force=True)
                    self.save_checkpoint(page, "button-clicked")
                    log.info("Нажата кнопка проверки Авито: %s", "Пройти проверку")
                    return True
            except BrowserError as exc:
                log.warning(
                    "Не удалось нажать кнопку проверки Авито %s: %s",
                    "Пройти проверку",
                    type(exc).__name__,
                )
                continue
        return False

    def read_puzzle_background(self, page: Page) -> str | None:
        """Возвращает CSS-фон текущего пазла, если он отображается.

        :param page: Страница площадки.
        :returns: Фон задания, если есть, иначе None.
        """
        for frame in page.frames:
            background = frame.locator(".geetest_bg").first
            if background.count() and background.is_visible():
                return background.evaluate("el => getComputedStyle(el).backgroundImage")
        return None

    def wait_for_puzzle(self, page: Page) -> bool:
        """Ждёт открытый пазл, его деталь и загруженный фон.

        :param page: Страница площадки.
        :returns: True, если задание появилось в срок.
        """
        deadline = time.monotonic() + self.puzzle_timeout_ms / 1000
        while time.monotonic() < deadline:
            if self.is_verification_passed(page):
                return False
            for frame in page.frames:
                try:
                    window = frame.locator(".geetest_window").first
                    piece = frame.locator(".geetest_slice").first
                    background = frame.locator(".geetest_bg").first
                    if not all(
                        item.count() and item.is_visible() for item in (window, piece, background)
                    ):
                        continue
                    ready = background.evaluate(r"""async el => {
                        const value = getComputedStyle(el).backgroundImage;
                        const match = value.match(/^url\(["']?(.*?)["']?\)$/);
                        if (!match) return false;
                        const image = new Image();
                        image.src = match[1];
                        try {
                            await Promise.race([
                                image.decode(),
                                new Promise((_, reject) => setTimeout(reject, 1000)),
                            ]);
                            return image.naturalWidth > 0;
                        }
                        catch { return false; }
                    }""")
                    if ready:
                        self.save_checkpoint(page, "puzzle-ready")
                        return True
                except BrowserError:
                    # Пазл может ещё отрисовываться или его frame мог смениться.
                    continue
            page.wait_for_timeout(250)
        log.warning(
            "После клика пазл Авито не появился или изображение не загрузилось за %s мс",
            self.puzzle_timeout_ms,
        )
        return False

    def estimate_slider_distance(self, page: Page) -> float | None:
        """Сопоставляет контур детали с вырезом на снимке видимой области пазла.

        :param page: Страница площадки.
        :returns: Горизонтальное смещение в пикселях, если есть, иначе None.
        """
        for frame in page.frames:
            window = frame.locator(".geetest_window").first
            piece = frame.locator(".geetest_slice").first
            if not window.count() or not piece.count() or not window.is_visible():
                continue
            area, part = window.bounding_box(), piece.bounding_box()
            if not area or not part:
                log.warning("Не удалось измерить область пазла Авито")
                continue
            raw = window.screenshot()
            image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                log.warning("Не удалось декодировать снимок пазла Авито")
                return None
            scale_x = image.shape[1] / area["width"]
            scale_y = image.shape[0] / area["height"]
            raw_x = round((part["x"] - area["x"]) * scale_x)
            raw_y = round((part["y"] - area["y"]) * scale_y)
            width = round(part["width"] * scale_x)
            height = round(part["height"] * scale_y)
            x = max(0, raw_x)
            y = max(0, raw_y)
            width = min(width - (x - raw_x), image.shape[1] - x)
            height = min(height - (y - raw_y), image.shape[0] - y)
            if width < 10 or height < 10:
                log.warning(
                    "Область детали пазла Авито слишком мала: x=%s y=%s w=%s h=%s",
                    x,
                    y,
                    width,
                    height,
                )
                return None
            log.debug(
                "Область пазла Авито: image=%sx%s piece=%s,%s,%s,%s crop=%s,%s,%s,%s",
                image.shape[1],
                image.shape[0],
                raw_x,
                raw_y,
                round(part["width"] * scale_x),
                round(part["height"] * scale_y),
                x,
                y,
                width,
                height,
            )
            distance = self._match_slider_distance(image, x, y, width, height, scale_x)
            if distance is None:
                log.warning(
                    "Не удалось подобрать смещение пазла Авито: image=%sx%s crop=%s,%s,%s,%s",
                    image.shape[1],
                    image.shape[0],
                    x,
                    y,
                    width,
                    height,
                )
            return distance
        return None

    def _match_slider_distance(
        self,
        image: np.ndarray,
        x: int,
        y: int,
        width: int,
        height: int,
        scale_x: float,
    ) -> float | None:
        """Ищет смещение пазла по контурам и по оттенкам серого.

        :param image: Обрабатываемый снимок.
        :param x: Горизонтальная координата.
        :param y: Вертикальная координата.
        :param width: Ширина изображения в пикселях.
        :param height: Высота изображения в пикселях.
        :param scale_x: Масштаб по горизонтали.
        :returns: Горизонтальное смещение в пикселях, если есть, иначе None.
        """
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        candidates: list[tuple[float, float, int]] = []
        for low, high in ((70, 160), (40, 120), (20, 90)):
            edges = cv2.Canny(gray, low, high)
            template = edges[y : y + height, x : x + width]
            edge_count = int(cv2.countNonZero(template))
            log.debug("Контур пазла Авито (%s, %s): %s пикселей", low, high, edge_count)
            if edge_count < 10:
                continue
            match = self._best_template_match(edges, template, x, y, width)
            if match is not None:
                best, second, best_x = match
                candidates.append((best, second, best_x))
                if best >= 0.45 and best - second >= 0.08:
                    return (best_x - x) / scale_x

        gray_template = gray[y : y + height, x : x + width]
        gray_std = float(np.std(gray_template))
        if gray_std >= 5:
            match = self._best_template_match(gray, gray_template, x, y, width)
            if match is not None:
                candidates.append(match)

        if not candidates:
            log.warning(
                "Контур или область поиска пазла Авито не подходят; контраст: %.1f", gray_std
            )
            return None
        best, second, best_x = max(candidates, key=lambda item: (item[0] - item[1], item[0]))
        log.debug("Оценка совпадения пазла Авито: %s; следующий вариант: %s", best, second)
        if not np.isfinite(best):
            return None
        if best < 0.35 or best - second < 0.03:
            log.warning("Совпадение пазла Авито неуверенное, пробую лучший вариант")
        return (best_x - x) / scale_x

    def _best_template_match(
        self,
        image: np.ndarray,
        template: np.ndarray,
        x: int,
        y: int,
        width: int,
    ) -> tuple[float, float, int] | None:
        """Возвращает лучшую позицию шаблона пазла в пределах горизонтальной полосы.

        :param image: Обрабатываемый снимок.
        :param template: Шаблон изображения.
        :param x: Горизонтальная координата.
        :param y: Вертикальная координата.
        :param width: Ширина изображения в пикселях.
        :returns: Параметры лучшего совпадения с шаблоном, если есть, иначе None.
        """
        scores = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
        row_min = max(0, y - 8)
        row_max = min(scores.shape[0], y + 9)
        left = min(scores.shape[1], x + max(15, width // 2))
        if row_min >= row_max or left >= scores.shape[1]:
            return None
        search = scores[row_min:row_max, left:].copy()
        unfiltered = search.copy()
        rotations = [cv2.ROTATE_180]
        if template.shape[0] == template.shape[1]:
            rotations.extend((cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE))
        for rotation in rotations:
            rotated = cv2.rotate(template, rotation)
            rotated_scores = cv2.matchTemplate(image, rotated, cv2.TM_CCOEFF_NORMED)
            rotated_search = rotated_scores[row_min:row_max, left:]
            search[rotated_search > search + 0.03] = -1
        _, best, _, where = cv2.minMaxLoc(search)
        if best <= -1:
            search = unfiltered
            _, best, _, where = cv2.minMaxLoc(search)
        best_x = left + where[0]
        radius = max(10, width // 2)
        search[:, max(0, where[0] - radius) : where[0] + radius + 1] = -1
        _, second, _, _ = cv2.minMaxLoc(search)
        if not np.isfinite(best):
            return None
        return float(best), float(second), best_x

    def drag_slider(
        self,
        page: Page,
        dx: float,
        steps: int = 20,
    ) -> bool:
        """Перетаскивает найденную ручку на заданное смещение в координатах страницы.

        :param page: Страница площадки.
        :param dx: Горизонтальное смещение.
        :param steps: Число шагов перемещения.
        :returns: True, если ползунок удалось переместить.
        """
        selectors = (".geetest_btn", ".geetest_slider_button", "[role=slider]")
        for frame in page.frames:
            for selector in selectors:
                try:
                    thumb = frame.locator(selector).first
                    if not thumb.count() or not thumb.is_visible():
                        continue
                    box = thumb.bounding_box()
                    if not box:
                        continue
                    x0 = box["x"] + box["width"] / 2
                    y0 = box["y"] + box["height"] / 2
                    page.mouse.move(x0, y0)
                    page.mouse.down()
                    try:
                        page.mouse.move(x0 + dx, y0, steps=max(steps, 10))
                    finally:
                        page.mouse.up()
                    self.save_checkpoint(page, "slider-released")
                    page.wait_for_timeout(2000)
                    self.save_checkpoint(page, "after-slider")
                    log.info("Ползунок проверки Авито перемещён на %s пикселей", round(dx))
                    return True
                except BrowserError:
                    log.warning("Не удалось переместить ползунок проверки Авито")
                    return False
        log.warning("Ручка ползунка проверки Авито не найдена")
        return False
