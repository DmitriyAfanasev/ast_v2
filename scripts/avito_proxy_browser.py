#!/usr/bin/env python3
"""Открыть Авито через Scrapling с видимым браузером без интерактивного ввода."""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import cv2
import httpx
import numpy as np
from dotenv import load_dotenv
from scrapling.fetchers import StealthySession

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.errors import InvalidListing
from app.domain.schemas import CarSearchFilters
from app.parsers.avito import build_search_url

DEFAULT_PROFILE_DIR = Path.home() / ".cache" / "ast-leasing" / "avito-profile"
SEARCH_URL = "https://www.avito.ru/rossiya/avtomobili/bmw/x5?cd=1&q=BMW+X5"
BLOCK_PHRASES = (
    "доступ ограничен",
    "проблема с ip",
    "проверка безопасности",
    "страница не загрузилась",
)


@dataclass(frozen=True)
class ProxyConfig:
    """Хранит адрес прокси и необязательные учётные данные."""

    url: str
    username: str
    password: str

    def authorization_url(self) -> str:
        """Возвращает адрес прокси с закодированными учётными данными для HTTP-клиента."""
        if not self.username:
            return self.url
        parts = urlsplit(self.url)
        auth = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}"
        return f"{parts.scheme}://{auth}@{parts.hostname}:{parts.port}"

    def browser_proxy(self) -> dict[str, str]:
        """Возвращает настройки прокси для браузера."""
        proxy = {"server": self.url}
        if self.username:
            proxy.update(username=self.username, password=self.password)
        return proxy


@dataclass(frozen=True)
class BrowserOptions:
    """Задаёт паузы, число карточек и параметры прохождения проверки."""

    delay: float
    cards: int
    slider_distance: float | None
    captcha_attempts: int
    profile_dir: Path
    ephemeral: bool
    search_url: str = SEARCH_URL


@dataclass(frozen=True)
class Configuration:
    """Объединяет проверку прокси и параметры запуска браузера."""

    proxy: ProxyConfig
    options: BrowserOptions
    check_only: bool


@dataclass
class LaunchReport:
    """Собирает итоги поиска и переходов по карточкам."""

    cards_found: int = 0
    cards_opened: int = 0
    failure: str | None = None

    def search_loaded(self, status: int, title: str) -> None:
        """Печатает результат загрузки выдачи."""
        print(f"Выдача: исходный HTTP {status}, заголовок: {title}", flush=True)

    def card_loaded(
        self,
        status: int,
        title: str,
        url: str,
    ) -> None:
        """Печатает результат загрузки карточки и учитывает её."""
        self.cards_opened += 1
        print(f"Карточка: исходный HTTP {status}, {title}\n{url}", flush=True)

    def fail(self, message: str) -> int:
        """Запоминает причину сбоя и возвращает код ошибки."""
        self.failure = message
        print(message, flush=True)
        return 1

    def finish(self) -> int:
        """Печатает сводку и возвращает код завершения."""
        print(
            f"Итог: найдено карточек {self.cards_found}, открыто {self.cards_opened}.",
            flush=True,
        )
        return 0 if self.failure is None else 1


def chrome_user_agent() -> str:
    """Возвращает User-Agent, соответствующий установленной версии Chrome."""
    version = "131"
    try:
        output = subprocess.run(
            ["google-chrome", "--version"], capture_output=True, text=True, timeout=5
        ).stdout
        match = re.search(r"(\d+)\.", output)
        if match:
            version = match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36"
    )


def check_only(proxy: ProxyConfig) -> int:
    """Проверяет выходной IP и доступность Авито без запуска браузера."""
    headers = {"User-Agent": chrome_user_agent(), "Accept-Language": "ru-RU,ru;q=0.9"}
    try:
        with httpx.Client(
            proxy=proxy.authorization_url(),
            headers=headers,
            timeout=25.0,
            follow_redirects=True,
        ) as client:
            ip_response = client.get("https://ifconfig.me/ip")
            ip_response.raise_for_status()
            print(f"Выходной IP: {ip_response.text.strip() or '—'}", flush=True)
            response = client.get("https://www.avito.ru/")
    except httpx.HTTPError as exc:
        print(f"Не удалось проверить прокси: {type(exc).__name__}", flush=True)
        return 2
    title_match = re.search(r"<title[^>]*>(.*?)</title>", response.text, re.I | re.S)
    title = " ".join(title_match.group(1).split()) if title_match else "—"
    print(f"Авито: HTTP {response.status_code}, заголовок: {title}", flush=True)
    if response.status_code >= 400 or any(
        p in response.text[:10000].lower() for p in BLOCK_PHRASES
    ):
        print("Проверка доступа не пройдена; это не доказывает постоянную блокировку IP.")
        return 1
    print("HTTP-запрос завершился без выявленной страницы ограничения.")
    return 0


def clear_snap_gtk_environment() -> None:
    """Убирает из окружения пути GTK, добавленные Snap-редактором."""
    for key in ("GSETTINGS_SCHEMA_DIR", "GTK_EXE_PREFIX", "GTK_PATH", "GTK_IM_MODULE_FILE"):
        os.environ.pop(key, None)
    if "XDG_DATA_DIRS_VSCODE_SNAP_ORIG" in os.environ:
        os.environ["XDG_DATA_DIRS"] = os.environ["XDG_DATA_DIRS_VSCODE_SNAP_ORIG"]


def parse_configuration(argv: Sequence[str] | None = None) -> Configuration:
    """Разбирает аргументы командной строки и проверяет параметры запуска."""
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--car",
        help="Марка, модель и при необходимости кузов, например BMW X5 G05",
    )
    parser.add_argument(
        "--print-url",
        action="store_true",
        help="Вывести ссылку без запуска браузера",
    )
    parser.add_argument(
        "--proxy", default=os.environ.get("AVITO_PROXY_SERVER", ""), help="Адрес прокси"
    )
    parser.add_argument("--username", help="Логин прокси")
    parser.add_argument("--delay", type=float, default=5, help="Пауза между страницами, секунд")
    parser.add_argument("--cards", type=int, default=3, help="Число карточек после выдачи")
    parser.add_argument("--slider-distance", type=float, help="Смещение ползунка вправо в пикселях")
    parser.add_argument("--captcha-attempts", type=int, default=3, help="Число попыток пазла (1–5)")
    parser.add_argument("--check-only", action="store_true", help="Проверить прокси без браузера")
    parser.add_argument(
        "--profile-dir", default=str(DEFAULT_PROFILE_DIR), help="Постоянный профиль"
    )
    parser.add_argument("--ephemeral", action="store_true", help="Временный профиль на один запуск")
    args = parser.parse_args(argv)
    search_url = SEARCH_URL
    if args.car is not None:
        try:
            search_url = build_search_url(CarSearchFilters(brand=args.car), prefer_catalog=True)
        except InvalidListing as exc:
            parser.error(str(exc))
    if args.print_url:
        print(search_url)
        parser.exit()
    parts = urlsplit(args.proxy)
    if (
        parts.scheme not in {"http", "socks5"}
        or not parts.hostname
        or not parts.port
        or parts.username
    ):
        parser.error(
            "Укажите --proxy в виде http://IP:порт или socks5://IP:порт без учётных данных"
        )
    if args.slider_distance is not None and not 0 < args.slider_distance <= 1000:
        parser.error("Смещение ползунка должно быть от 0 до 1000 пикселей")
    if not 1 <= args.captcha_attempts <= 5:
        parser.error("Число попыток пазла должно быть от 1 до 5")
    if args.delay < 0 or not 0 <= args.cards <= 10:
        parser.error("Пауза должна быть неотрицательная, число карточек — от 0 до 10")
    username = (
        args.username if args.username is not None else os.environ.get("AVITO_PROXY_USERNAME", "")
    )
    password = os.environ.get("AVITO_PROXY_PASSWORD", "")
    if parts.scheme == "socks5" and username:
        parser.error("Браузер не поддерживает авторизацию SOCKS5; используйте HTTP-прокси.")
    profile = Path(args.profile_dir).expanduser()
    return Configuration(
        proxy=ProxyConfig(args.proxy, username, password),
        options=BrowserOptions(
            delay=args.delay,
            cards=args.cards,
            slider_distance=args.slider_distance,
            captcha_attempts=args.captcha_attempts,
            profile_dir=profile,
            ephemeral=args.ephemeral,
            search_url=search_url,
        ),
        check_only=args.check_only,
    )


class AvitoBrowser:
    """Управляет видимым браузером, проверкой доступа и переходами по карточкам."""

    def __init__(self, options: BrowserOptions) -> None:
        """Запоминает параметры запуска и начальное состояние действий."""
        self.options = options
        self.action_state: dict[str, bool] = {"ok": False, "manual": False}
        self.report = LaunchReport()

    def _estimate_slider_distance(self, page: Any) -> float | None:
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
            print(f"Оценка совпадения: {best:.2f}; следующий вариант: {second:.2f}", flush=True)
            if not np.isfinite(best):
                print("Не удалось вычислить положение выреза.", flush=True)
                return None
            if best < 0.45 or best - second < 0.08:
                print("Совпадение неуверенное, пробую лучший найденный вариант.", flush=True)
            return (best_x - x) / scale_x
        print("Область или деталь пазла не найдена.", flush=True)
        return None

    def _drag_slider(
        self,
        page: Any,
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
                    print(
                        f"Ползунок перемещён на {dx:g} пикселей; проверяем результат.", flush=True
                    )
                    return True
                except Exception as exc:
                    print(f"Не удалось переместить ползунок: {type(exc).__name__}", flush=True)
                    return False
        print("Ручка ползунка не найдена; автоматическая проверка остановлена.", flush=True)
        return False

    def _blocked(self, page: Any) -> bool:
        """Проверяет, показывает ли страница ограничение доступа."""
        title = page.title().lower()
        body = page.locator("body").inner_text(timeout=5000).lower()[:3000]
        return any(phrase in title or phrase in body for phrase in BLOCK_PHRASES)

    def _puzzle_visible(self, page: Any) -> bool:
        """Проверяет, открыт ли пазл проверки."""
        for frame in page.frames:
            puzzle = frame.locator(".geetest_box").first
            if puzzle.count() and puzzle.is_visible():
                return True
        return False

    def _puzzle_background(self, page: Any) -> str | None:
        """Возвращает CSS-фон текущего пазла, если он отображается."""
        for frame in page.frames:
            background = frame.locator(".geetest_bg").first
            if background.count() and background.is_visible():
                return background.evaluate("el => getComputedStyle(el).backgroundImage")
        return None

    def _wait_for_puzzle(self, page: Any, timeout_ms: int = 15000) -> bool:
        """Ждёт открытый пазл, его деталь и загруженный фон."""
        deadline = time.monotonic() + timeout_ms / 1000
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
                except Exception:
                    # Пазл может ещё отрисовываться или его frame мог смениться.
                    continue
            page.wait_for_timeout(250)
        print("Пазл не появился или изображение не загрузилось за 15 секунд.", flush=True)
        return False

    def page_action(self, page: Any) -> None:
        """Проходит проверку доступа, если она появилась, и сохраняет результат."""
        self.action_state["ok"] = False
        self.action_state["manual"] = False
        page.wait_for_timeout(2000)
        if not self._blocked(page):
            self.action_state["ok"] = True
            return
        clicked = self._click_verification_button(page)
        if clicked:
            ready = self._wait_for_puzzle(page)
            for attempt in range(1, self.options.captcha_attempts + 1) if ready else ():
                print(
                    f"Пазл: попытка {attempt} из {self.options.captcha_attempts}",
                    flush=True,
                )
                background = self._puzzle_background(page)
                if not background:
                    print("Изображение пазла не найдено.", flush=True)
                    break
                distance = self.options.slider_distance
                if distance is None:
                    distance = self._estimate_slider_distance(page)
                if distance is None:
                    print(
                        "Не удалось вычислить сдвиг; автоматическая проверка остановлена.",
                        flush=True,
                    )
                    break
                if not self._drag_slider(page, dx=distance, steps=20):
                    break
                next_puzzle_ready = False
                print("Ожидаю результат и возможный новый пазл (до 15 секунд).", flush=True)
                for _ in range(30):
                    page.wait_for_timeout(500)
                    if not self._blocked(page) and not self._puzzle_visible(page):
                        self.action_state["manual"] = True
                        self.action_state["ok"] = True
                        print("Проверка пройдена:", page.title(), flush=True)
                        return
                    try:
                        current = self._puzzle_background(page)
                        if current and current != background:
                            print("Появилась новая картинка; ожидаю загрузку.", flush=True)
                            next_puzzle_ready = self._wait_for_puzzle(page)
                            break
                    except Exception:
                        # После неудачной попытки проверка может заменить свой DOM.
                        continue
                if attempt < self.options.captcha_attempts:
                    if next_puzzle_ready:
                        continue
                    print("Новый пазл автоматически не появился; проверка остановлена.", flush=True)
                    break
        if self._blocked(page):
            print("Проверка доступа не пройдена; переходы остановлены.", flush=True)
            return
        print("Страница после прохождения проверки:", page.title(), flush=True)
        self.action_state["ok"] = True

    def _click_verification_button(self, page: Any) -> bool:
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
                    print(f"Клик по кнопке '{selector}'", flush=True)
                    return True
            except Exception:
                continue
        return False

    def search_action(self, page: Any) -> None:
        """Проверяет доступ и ждёт появления карточек выдачи."""
        self.page_action(page)
        if not self.action_state["ok"]:
            return
        print("Ожидаю загрузку карточек выдачи (до 30 секунд)...", flush=True)
        try:
            page.locator('[data-marker="item"]').first.wait_for(state="attached", timeout=30000)
        except Exception:
            print("Карточки не появились за 30 секунд; пустая выдача не подтверждена.", flush=True)

    def run(self, session: StealthySession) -> int:
        """Загружает выдачу и открывает заданное число карточек."""
        result = session.fetch(self.options.search_url, page_action=self.search_action)
        if not self.action_state["ok"]:
            return self.report.fail("Не удалось подтвердить доступ к выдаче.")
        if result.status >= 400 and not self.action_state["manual"]:
            return self.report.fail(f"Ошибка загрузки выдачи: HTTP {result.status}.")
        title = result.css("title::text").get() or "—"
        self.report.search_loaded(result.status, title)
        links = self._collect_links(result)
        self.report.cards_found = len(links)
        print(f"Найдено карточек: {len(links)}", flush=True)
        if not links and self.options.cards:
            print("Карточки не найдены: проверьте страницу; пустая выдача не подтверждена.")
        for url in links[: self.options.cards]:
            time.sleep(self.options.delay)
            self.action_state["ok"] = False
            page = session.fetch(url, page_action=self.page_action)
            if not self.action_state["ok"]:
                return self.report.fail(
                    "Не удалось подтвердить доступ к карточке; переходы остановлены."
                )
            if page.status >= 400 and not self.action_state["manual"]:
                return self.report.fail(f"Ошибка загрузки карточки: HTTP {page.status}.")
            self.report.card_loaded(page.status, page.css("title::text").get() or "—", url)
        return self.report.finish()

    def _collect_links(self, result: Any) -> list[str]:
        """Собирает уникальные ссылки карточек из выдачи в порядке показа."""
        links: list[str] = []
        for card in result.css('[data-marker="item"]'):
            href = card.css("a[href]::attr(href)").get()
            if href:
                url = urljoin("https://www.avito.ru", href.split("?")[0])
                if url not in links:
                    links.append(url)
            if len(links) >= self.options.cards:
                break
        return links


def main(argv: Sequence[str] | None = None) -> int:
    """Проверяет прокси или открывает выдачу Авито в видимом браузере."""
    configuration = parse_configuration(argv)
    if configuration.check_only:
        return check_only(configuration.proxy)
    profile = (
        Path(tempfile.mkdtemp(prefix="avito-profile-"))
        if configuration.options.ephemeral
        else configuration.options.profile_dir
    )
    profile.mkdir(parents=True, exist_ok=True)
    clear_snap_gtk_environment()
    browser = AvitoBrowser(configuration.options)
    try:
        with StealthySession(
            real_chrome=True,
            headless=False,
            proxy=configuration.proxy.browser_proxy(),
            user_data_dir=str(profile),
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            timeout=30000,
            retries=1,
            google_search=False,
        ) as session:
            print(f"Профиль: {profile}", flush=True)
            return browser.run(session)
    except (Exception, KeyboardInterrupt) as exc:
        print(
            f"Работа остановлена: {type(exc).__name__}. Проверьте браузер и соединение.", flush=True
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
