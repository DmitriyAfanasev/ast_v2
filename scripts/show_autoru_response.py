#!/usr/bin/env python3
"""Show Auto.ru's response to the container's HTTP request in a visible browser."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

URL = "https://auto.ru/cars/bmw/x3/all/"

# The HTTP request runs in a disposable copy of the application's container.
# Its response and cookies are returned only to this local process, not printed.
CONTAINER_PROBE = r'''
import json, sys
import httpx
url = sys.argv[1]
with httpx.Client(timeout=20, follow_redirects=False, trust_env=False,
                  headers={"Accept": "text/html"}) as client:
    response = client.get(url)
    cookies = [{"name": c.name, "value": c.value, "domain": c.domain,
                "path": c.path or "/", "secure": c.secure}
               for c in client.cookies.jar
               if c.domain.lstrip(".") == "auto.ru"]
    print(json.dumps({"status": response.status_code,
                      "location": response.headers.get("location"),
                      "content_type": response.headers.get("content-type"),
                      "cookies": cookies}))
'''


def safe_address(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname == "auto.ru" and parts.port in (None, 443)


def browser_environment() -> dict[str, str]:
    env = dict(os.environ)
    for key in ("GSETTINGS_SCHEMA_DIR", "GTK_PATH"):
        if "snap" in Path(env.get(key, "")).parts:
            env.pop(key, None)
    if "XDG_DATA_DIRS" in env:
        env["XDG_DATA_DIRS"] = ":".join(
            value for value in env["XDG_DATA_DIRS"].split(":")
            if value and "snap" not in Path(value).parts
        )
    return env


def container_response(url: str) -> dict:
    command = [
        "docker", "compose", "run", "--rm", "-T", "--no-deps", "--quiet-pull",
        "leasing", "uv", "run", "--no-sync", "python", "-c", CONTAINER_PROBE, url,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise RuntimeError("HTTP-запрос в контейнере не удался: " + result.stderr[-1500:])
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description="Открыть ответ Auto.ru из контейнера")
    parser.add_argument("--url", default=URL, help="HTTPS-адрес auto.ru для проверки")
    parser.add_argument("--browser", help="Путь к установленному Chrome/Chromium")
    parser.add_argument(
        "--direct", action="store_true", help="Открыть страницу напрямую в видимом браузере"
    )
    args = parser.parse_args()
    if not safe_address(args.url):
        parser.error("Разрешён только HTTPS-адрес auto.ru")
    executable = args.browser or shutil.which("google-chrome") or shutil.which("chromium")
    if not executable:
        parser.error("Chrome/Chromium не найден; укажите путь через --browser")
    try:
        if args.direct:
            print("Открываю страницу напрямую в отдельном сеансе браузера.", flush=True)
            response = {}
            target = args.url
        else:
            print("Проверяю HTTP-ответ из одноразового контейнера…", flush=True)
            response = container_response(args.url)
            print(f"HTTP-статус: {response['status']}; тип: {response['content_type'] or 'не указан'}")
            target = response.get("location") or args.url
        if not safe_address(target):
            raise RuntimeError("Перенаправление ведёт за пределы auto.ru; открыть его нельзя")
        print(f"Открываю: https://auto.ru{urlsplit(target).path}", flush=True)
        print("Запускаю браузер. Закройте окно, чтобы завершить скрипт.", flush=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=False, executable_path=executable, env=browser_environment()
            )
            context = browser.new_context(locale="ru-RU")
            if response.get("cookies"):
                context.add_cookies(response["cookies"])
            page = context.new_page()
            try:
                result = page.goto(target, wait_until="domcontentloaded", timeout=45000)
                if result:
                    print(f"HTTP-статус в браузере: {result.status}", flush=True)
                print(f"Заголовок страницы: {page.title()}", flush=True)
            except PlaywrightError as error:
                print(f"Страницу не удалось полностью загрузить: {error}", file=sys.stderr)
            while not page.is_closed():
                try:
                    page.wait_for_timeout(500)
                except PlaywrightError:
                    if not page.is_closed():
                        raise
            browser.close()
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, PlaywrightError) as error:
        print(f"Не удалось выполнить диагностику: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
