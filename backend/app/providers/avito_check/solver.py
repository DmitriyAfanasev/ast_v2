"""Распознавание ограничения доступа Авито и прохождение проверки с пазлом."""

import logging
import re
import time

import cv2
import numpy as np
from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Page

log = logging.getLogger(__name__)
ACCESS_CHECK = re.compile(
    r"captcha|капч|доступ ограничен|проблем\w* с\s*ip|проверка безопасности"
    r"|подтвердите,? что вы не робот|слишком много запросов|проверяем браузер|проверка браузера",
    re.I,
)
_BLOCK_PHRASES = (
    "доступ ограничен",
    "проблема с ip",
    "проверка безопасности",
    "страница не загрузилась",
    "слишком много запросов",
    "нужна небольшая проверка",
)
_DEFAULT_ATTEMPTS = 3
_DEFAULT_PUZZLE_TIMEOUT_MS = 15_000


class AvitoCheck:
    """Проходит проверку доступа Авито в открытой вкладке.

    Вызывающий код передаёт объект как действие над страницей и получает только
    итоговый результат. Клики, ожидание пазла и повторные попытки скрыты внутри.
    """

    def __init__(
        self,
        *,
        attempts: int = _DEFAULT_ATTEMPTS,
        puzzle_timeout_ms: int = _DEFAULT_PUZZLE_TIMEOUT_MS,
    ) -> None:
        """Запоминает число попыток пазла и время ожидания его загрузки."""
        if attempts < 1:
            raise ValueError("Число попыток проверки Авито должно быть положительным")
        if puzzle_timeout_ms <= 0:
            raise ValueError("Время ожидания пазла Авито должно быть положительным")
        self._attempts = attempts
        self._puzzle_timeout_ms = puzzle_timeout_ms

    def __call__(
        self,
        page: Page,
    ) -> bool:
        """Проверяет страницу, при необходимости проходит пазл и возвращает успех.

        Возвращает ``True``, если ограничение доступа больше не отображается.
        Побочный эффект — прохождение пазла и обновление cookies профиля.
        """
        page.wait_for_timeout(2000)
        if not self._blocked(page):
            return True
        if not self._click_verification_button(page):
            log.warning("Авито запросило проверку, но кнопка прохождения не найдена")
            return False
        if not self._wait_for_puzzle(page):
            return False
        for attempt in range(1, self._attempts + 1):
            background = self._puzzle_background(page)
            if not background:
                log.warning("Изображение пазла проверки Авито не найдено")
                return False
            distance = self._estimate_slider_distance(page)
            if distance is None:
                log.warning("Не удалось вычислить сдвиг пазла проверки Авито")
                return False
            if not self._drag_slider(page, dx=distance):
                return False
            next_puzzle_ready = False
            for _ in range(30):
                page.wait_for_timeout(500)
                if not self._blocked(page) and not self._puzzle_visible(page):
                    log.info("Проверка доступа Авито пройдена с попытки %s", attempt)
                    return True
                try:
                    current = self._puzzle_background(page)
                    if current and current != background:
                        next_puzzle_ready = self._wait_for_puzzle(page)
                        break
                except BrowserError:
                    # После неудачной попытки проверка может заменить свой DOM.
                    continue
            if attempt < self._attempts and next_puzzle_ready:
                continue
            break
        log.warning("Автоматическая проверка доступа Авито не пройдена")
        return False

    def _blocked(
        self,
        page: Page,
    ) -> bool:
        """Проверяет, показывает ли открытая страница ограничение доступа."""
        title = page.title().lower()
        if ACCESS_CHECK.search(title):
            return True
        body = page.locator("body").inner_text(timeout=5000).lower()[:3000]
        if any(phrase in body for phrase in _BLOCK_PHRASES):
            return True
        return self._puzzle_visible(page)

    def _click_verification_button(
        self,
        page: Page,
    ) -> bool:
        """Нажимает кнопку прохождения проверки, если она есть."""
        for selector in (
            "text=Пройти проверку",
            "text=Продолжить",
            "text=Я не робот",
            "text=Continue",
        ):
            try:
                button = page.locator(selector)
                if button.count() > 0:
                    button.first.click()
                    log.info("Нажата кнопка проверки Авито: %s", selector)
                    return True
            except BrowserError:
                continue
        return False

    def _puzzle_visible(
        self,
        page: Page,
    ) -> bool:
        """Проверяет, открыт ли пазл проверки."""
        for frame in page.frames:
            puzzle = frame.locator(".geetest_box").first
            if puzzle.count() and puzzle.is_visible():
                return True
        return False

    def _puzzle_background(
        self,
        page: Page,
    ) -> str | None:
        """Возвращает CSS-фон текущего пазла, если он отображается."""
        for frame in page.frames:
            background = frame.locator(".geetest_bg").first
            if background.count() and background.is_visible():
                return background.evaluate("el => getComputedStyle(el).backgroundImage")
        return None

    def _wait_for_puzzle(
        self,
        page: Page,
    ) -> bool:
        """Ждёт открытый пазл, его деталь и загруженный фон."""
        deadline = time.monotonic() + self._puzzle_timeout_ms / 1000
        while time.monotonic() < deadline:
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
                        return True
                except BrowserError:
                    # Пазл может ещё отрисовываться или его frame мог смениться.
                    continue
            page.wait_for_timeout(250)
        log.warning("Пазл проверки Авито не появился или изображение не загрузилось")
        return False

    def _estimate_slider_distance(
        self,
        page: Page,
    ) -> float | None:
        """Сопоставляет контур детали с вырезом на снимке видимой области пазла."""
        for frame in page.frames:
            window = frame.locator(".geetest_window").first
            piece = frame.locator(".geetest_slice").first
            if not window.count() or not piece.count() or not window.is_visible():
                continue
            area, part = window.bounding_box(), piece.bounding_box()
            if not area or not part:
                continue
            raw = window.screenshot()
            image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                return None
            scale_x = image.shape[1] / area["width"]
            scale_y = image.shape[0] / area["height"]
            x = round((part["x"] - area["x"]) * scale_x)
            y = round((part["y"] - area["y"]) * scale_y)
            width = round(part["width"] * scale_x)
            height = round(part["height"] * scale_y)
            if (
                min(x, y) < 0
                or width < 10
                or height < 10
                or x + width > image.shape[1]
                or y + height > image.shape[0]
            ):
                return None
            edges = cv2.Canny(image, 70, 160)
            template = edges[y : y + height, x : x + width]
            if cv2.countNonZero(template) < 15:
                return None
            scores = cv2.matchTemplate(edges, template, cv2.TM_CCOEFF_NORMED)
            # Деталь движется горизонтально. Не рассматриваем её исходное положение.
            row_min, row_max = max(0, y - 3), min(scores.shape[0], y + 4)
            left = min(scores.shape[1], x + max(15, width // 2))
            if row_min >= row_max or left >= scores.shape[1]:
                return None
            search = scores[row_min:row_max, left:].copy()
            unfiltered = search.copy()
            # Вырез для детали должен совпадать без поворота. Исключаем позиции,
            # где повёрнутый шаблон совпадает заметно лучше исходного.
            rotations = [cv2.ROTATE_180]
            if template.shape[0] == template.shape[1]:
                rotations.extend((cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE))
            for rotation in rotations:
                rotated = cv2.rotate(template, rotation)
                rotated_scores = cv2.matchTemplate(edges, rotated, cv2.TM_CCOEFF_NORMED)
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
            log.debug("Оценка совпадения пазла Авито: %s; следующий вариант: %s", best, second)
            if not np.isfinite(best):
                return None
            if best < 0.45 or best - second < 0.08:
                log.warning("Совпадение пазла Авито неуверенное, пробую лучший вариант")
            return (best_x - x) / scale_x
        return None

    def _drag_slider(
        self,
        page: Page,
        dx: float,
        steps: int = 20,
    ) -> bool:
        """Перетаскивает найденную ручку на заданное смещение в координатах страницы."""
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
                    page.wait_for_timeout(2000)
                    log.info("Ползунок проверки Авито перемещён на %s пикселей", round(dx))
                    return True
                except BrowserError:
                    log.warning("Не удалось переместить ползунок проверки Авито")
                    return False
        log.warning("Ручка ползунка проверки Авито не найдена")
        return False
