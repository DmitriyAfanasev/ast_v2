#!/usr/bin/env python3
"""Открыть Авито через Scrapling с видимым браузером без интерактивного ввода."""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import cv2
import httpx
import numpy as np
from scrapling.fetchers import StealthySession

DEFAULT_PROFILE_DIR = Path.home() / ".cache" / "ast-leasing" / "avito-profile"
SEARCH_URL = "https://www.avito.ru/rossiya/avtomobili/bmw/x5?cd=1&q=BMW+X5"
BLOCK_PHRASES = ("доступ ограничен", "проблема с ip", "проверка безопасности", "страница не загрузилась")

def chrome_user_agent() -> str:
    version = "131"
    try:
        output = subprocess.run(
            ["google-chrome", "--version"], capture_output=True, text=True, timeout=5
        ).stdout
        import re as _re
        match = _re.search(r"(\d+)\.", output)
        if match:
            version = match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36")

def proxy_with_auth(proxy_url: str, username: str, password: str) -> str:
    if not username:
        return proxy_url
    parts = urlsplit(proxy_url)
    safe = ''
    auth = f"{quote(username, safe=safe)}:{quote(password, safe=safe)}"
    return f"{parts.scheme}://{auth}@{parts.hostname}:{parts.port}"

def check_only(proxy_url: str, username: str, password: str) -> int:
    headers = {"User-Agent": chrome_user_agent(), "Accept-Language": "ru-RU,ru;q=0.9"}
    try:
        with httpx.Client(
            proxy=proxy_with_auth(proxy_url, username, password), headers=headers,
            timeout=25.0, follow_redirects=True,
        ) as client:
            ip_response = client.get("https://ifconfig.me/ip")
            ip_response.raise_for_status()
            print(f"Выходной IP: {ip_response.text.strip() or chr(1079) + chr(1086) + chr(1089) + chr(1082) + chr(1077) + chr(1090) + chr(1088) + chr(1080) + chr(1085) + chr(1089) + chr(1090) + chr(1072) + chr(1088) + chr(1080) + chr(1089)}", flush=True)
            response = client.get("https://www.avito.ru/")
    except httpx.HTTPError as exc:
        print(f"Не удалось проверить прокси: {type(exc).__name__}", flush=True)
        return 2
    import re as _re
    m = _re.search(r"<title[^>]*>(.*?)</title>", response.text, _re.I | _re.S)
    title = " ".join(m.group(1).split()) if m else "—"
    print(f"Авито: HTTP {response.status_code}, заголовок: {title}", flush=True)
    if response.status_code >= 400 or any(p in response.text[:10000].lower() for p in BLOCK_PHRASES):
        print("Проверка доступа не пройдена; это не доказывает постоянную блокировку IP.")
        return 1
    print("HTTP-запрос завершился без выявленной страницы ограничения.")
    return 0

def clear_snap_gtk_environment() -> None:
    for key in ("GSETTINGS_SCHEMA_DIR", "GTK_EXE_PREFIX", "GTK_PATH", "GTK_IM_MODULE_FILE"):
        os.environ.pop(key, None)
    if "XDG_DATA_DIRS_VSCODE_SNAP_ORIG" in os.environ:
        os.environ["XDG_DATA_DIRS"] = os.environ["XDG_DATA_DIRS_VSCODE_SNAP_ORIG"]

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", default="http://45.134.183.35:3000", help="Адрес прокси")
    parser.add_argument("--username", help="Логин прокси")
    parser.add_argument("--delay", type=float, default=5, help="Пауза между страницами, секунд")
    parser.add_argument("--cards", type=int, default=3, help="Число карточек после выдачи")
    parser.add_argument("--slider-distance", type=float, help="Смещение ползунка вправо в пикселях")
    parser.add_argument("--captcha-attempts", type=int, default=3, help="Число попыток пазла (1–5)")
    parser.add_argument("--check-only", action="store_true", help="Проверить прокси без браузера")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR), help="Постоянный профиль")
    parser.add_argument("--ephemeral", action="store_true", help="Временный профиль на один запуск")
    args = parser.parse_args()
    parts = urlsplit(args.proxy)
    if parts.scheme not in {"http", "socks5"} or not parts.hostname or not parts.port or parts.username:
        parser.error("Укажите --proxy в виде http://IP:порт или socks5://IP:порт без учётных данных")
    if args.slider_distance is not None and not 0 < args.slider_distance <= 1000:
        parser.error("Смещение ползунка должно быть от 0 до 1000 пикселей")
    if not 1 <= args.captcha_attempts <= 5:
        parser.error("Число попыток пазла должно быть от 1 до 5")
    if args.delay < 0 or not 0 <= args.cards <= 10:
        parser.error("Пауза должна быть неотрицательная, число карточек — от 0 до 10")
    username = args.username if args.username is not None else "Kubigo3Z"
    password = os.environ.get("AVITO_PROXY_PASSWORD", "dMW6TVhHTJyu")
    if parts.scheme == "socks5" and username:
        parser.error("Браузер не поддерживает авторизацию SOCKS5; используйте HTTP-прокси.")
    if args.check_only:
        return check_only(args.proxy, username, password)

    profile = Path(tempfile.mkdtemp(prefix="avito-profile-")) if args.ephemeral else Path(args.profile_dir).expanduser()
    profile.mkdir(parents=True, exist_ok=True)
    proxy = {"server": args.proxy}
    if username:
        proxy.update(username=username, password=password)
    clear_snap_gtk_environment()

    action_state = {"ok": False, "manual": False}

    def _estimate_slider_distance(page):
        """Сопоставить контур детали с вырезом на снимке видимой области пазла."""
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
            if min(x, y) < 0 or width < 10 or height < 10 or x + width > image.shape[1] or y + height > image.shape[0]:
                return None
            edges = cv2.Canny(image, 70, 160)
            template = edges[y:y + height, x:x + width]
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
            search[:, max(0, where[0] - radius):where[0] + radius + 1] = -1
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

    def _drag_slider(page, dx, steps=20):
        """Перетащить найденную ручку на заданное смещение в координатах страницы."""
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
                    print(f"Ползунок перемещён на {dx:g} пикселей; проверяем результат.", flush=True)
                    return True
                except Exception as exc:
                    print(f"Не удалось переместить ползунок: {type(exc).__name__}", flush=True)
                    return False
        print("Ручка ползунка не найдена; автоматическая проверка остановлена.", flush=True)
        return False

    def _blocked(page):
        title = page.title().lower()
        body = page.locator("body").inner_text(timeout=5000).lower()[:3000]
        return any(phrase in title or phrase in body for phrase in BLOCK_PHRASES)

    def _puzzle_visible(page):
        for frame in page.frames:
            puzzle = frame.locator(".geetest_box").first
            if puzzle.count() and puzzle.is_visible():
                return True
        return False

    def _puzzle_background(page):
        for frame in page.frames:
            background = frame.locator(".geetest_bg").first
            if background.count() and background.is_visible():
                return background.evaluate("el => getComputedStyle(el).backgroundImage")
        return None

    def _wait_for_puzzle(page, timeout_ms=15000):
        """Дождаться открытого пазла, его детали и загруженного фона."""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for frame in page.frames:
                try:
                    window = frame.locator(".geetest_window").first
                    piece = frame.locator(".geetest_slice").first
                    background = frame.locator(".geetest_bg").first
                    if not all(item.count() and item.is_visible() for item in (window, piece, background)):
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
                    # The captcha may still be rendering or its frame may have changed.
                    continue
            page.wait_for_timeout(250)
        print("Пазл не появился или изображение не загрузилось за 15 секунд.", flush=True)
        return False

    def page_action(page):
        action_state["ok"] = False
        action_state["manual"] = False
        page.wait_for_timeout(2000)
        if _blocked(page):
            # Try to click the "Pass verification" button automatically
            clicked = False
            for selector in [
                "text=Пройти проверку",
                "text=Продолжить",
                "text=Я не робот",
                "text=Continue",
            ]:
                try:
                    btn = page.locator(selector)
                    if btn.count() > 0:
                        btn.first.click()
                        print(f"Клик по кнопке '{selector}'", flush=True)
                        clicked = True
                        break
                except Exception:
                    continue
            # After clicking (or if button not found), try to drag the slider CAPTCHA
            if clicked:
                ready = _wait_for_puzzle(page)
                for attempt in range(1, args.captcha_attempts + 1) if ready else ():
                    print(f"Пазл: попытка {attempt} из {args.captcha_attempts}", flush=True)
                    background = _puzzle_background(page)
                    if not background:
                        print("Изображение пазла не найдено.", flush=True)
                        break
                    distance = args.slider_distance
                    if distance is None:
                        distance = _estimate_slider_distance(page)
                    if distance is None:
                        print("Не удалось вычислить сдвиг; автоматическая проверка остановлена.", flush=True)
                        break
                    if not _drag_slider(page, dx=distance, steps=20):
                        break
                    next_puzzle_ready = False
                    if distance is not None:
                        print("Ожидаю результат и возможный новый пазл (до 15 секунд).", flush=True)
                        for _ in range(30):
                            page.wait_for_timeout(500)
                            if not _blocked(page) and not _puzzle_visible(page):
                                action_state["manual"] = True
                                action_state["ok"] = True
                                print("Проверка пройдена:", page.title(), flush=True)
                                return
                            try:
                                current = _puzzle_background(page)
                                if current and current != background:
                                    print("Появилась новая картинка; ожидаю загрузку.", flush=True)
                                    next_puzzle_ready = _wait_for_puzzle(page)
                                    break
                            except Exception:
                                # The challenge can replace its DOM after a failed attempt.
                                continue
                    if attempt < args.captcha_attempts:
                        if next_puzzle_ready:
                            continue
                        print("Новый пазл автоматически не появился; проверка остановлена.", flush=True)
                        break
            if _blocked(page):
                print("Проверка доступа не пройдена; переходы остановлены.", flush=True)
                return
            else:
                print("Страница после прохождения проверки:", page.title(), flush=True)
        action_state["ok"] = True

    def search_action(page):
        page_action(page)
        if not action_state["ok"]:
            return
        print("Ожидаю загрузку карточек выдачи (до 30 секунд)...", flush=True)
        try:
            page.locator('[data-marker="item"]').first.wait_for(state="attached", timeout=30000)
        except Exception:
            print("Карточки не появились за 30 секунд; пустая выдача не подтверждена.", flush=True)

    try:
        with StealthySession(
            real_chrome=True, headless=False, proxy=proxy, user_data_dir=str(profile),
            locale="ru-RU", timezone_id="Europe/Moscow", timeout=30000, retries=1,
            google_search=False,
        ) as session:
            print(f"Профиль: {profile}", flush=True)
            result = session.fetch(SEARCH_URL, page_action=search_action)
            if not action_state["ok"]:
                print("Не удалось подтвердить доступ к выдаче.", flush=True)
                return 1
            if result.status >= 400 and not action_state["manual"]:
                print(f"Ошибка загрузки выдачи: HTTP {result.status}.", flush=True)
                return 1
            title = result.css("title::text").get() or "—"
            print(f"Выдача: исходный HTTP {result.status}, заголовок: {title}", flush=True)
            links = []
            for card in result.css('[data-marker="item"]'):
                href = card.css("a[href]::attr(href)").get()
                if href:
                    url = urljoin("https://www.avito.ru", href.split("?")[0])
                    if url not in links:
                        links.append(url)
                if len(links) >= args.cards:
                    break
            print(f"Найдено карточек: {len(links)}", flush=True)
            if not links and args.cards:
                print("Карточки не найдены: проверьте страницу; пустая выдача не подтверждена.")
            for url in links[:args.cards]:
                time.sleep(args.delay)
                action_state["ok"] = False
                page = session.fetch(url, page_action=page_action)
                if not action_state["ok"]:
                    print("Не удалось подтвердить доступ к карточке; переходы остановлены.", flush=True)
                    return 1
                if page.status >= 400 and not action_state["manual"]:
                    print(f"Ошибка загрузки карточки: HTTP {page.status}.", flush=True)
                    return 1
                print(f"Карточка: исходный HTTP {page.status}, {page.css("title::text").get()}\\n{url}", flush=True)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Работа остановлена: {type(exc).__name__}. Проверьте браузер и соединение.", flush=True)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
