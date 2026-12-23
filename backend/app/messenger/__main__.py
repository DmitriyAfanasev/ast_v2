"""Запуск локального рабочего места переписки через python -m app.messenger."""

import asyncio
import logging
from collections.abc import AsyncIterator
from getpass import getpass
from hashlib import sha256
from urllib.parse import urlsplit

import httpx
from dishka import Provider, Scope, make_async_container, provide
from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

from app.domain.errors import InvalidInput
from app.messenger.browser import DesktopInbox
from app.messenger.protocol import Connection, Pairing, Snapshot, Task
from app.messenger.sites import BrowserSettings

log = logging.getLogger(__name__)


def server_origin(value: str) -> str:
    """Разрешает передачу переписки по HTTPS или через локальный интерфейс."""
    origin = urlsplit(value)
    if (
        not origin.hostname
        or origin.username is not None
        or origin.password is not None
        or origin.query
        or origin.fragment
        or origin.path not in ("", "/")
        or "\\" in value
        or not (
            origin.scheme == "https"
            or origin.scheme == "http"
            and origin.hostname in {"localhost", "127.0.0.1", "::1"}
        )
    ):
        raise InvalidInput("Укажите в MESSENGER_SERVER адрес HTTPS или локальный адрес AST")
    return f"{origin.scheme}://{origin.netloc.lower()}"


class DesktopProvider(Provider):
    """Собирает клиент API, авторизацию рабочего места и профили Playwright."""

    @provide(scope=Scope.APP)
    def settings(self) -> BrowserSettings:
        """Читает параметры локального процесса один раз."""
        return BrowserSettings()

    @provide(scope=Scope.APP)
    async def client(self, config: BrowserSettings) -> AsyncIterator[httpx.AsyncClient]:
        """Создаёт клиент кабинета и закрывает HTTP-подключение при выходе."""
        origin = server_origin(config.server)
        transport = (
            httpx.AsyncHTTPTransport(uds=str(config.server_socket))
            if config.server_socket
            else None
        )
        async with httpx.AsyncClient(
            base_url=origin + "/api/messenger/agent/",
            transport=transport,
            timeout=22,
            trust_env=False,
        ) as client:
            yield client

    @provide(scope=Scope.APP)
    async def inbox(
        self,
        config: BrowserSettings,
        client: httpx.AsyncClient,
    ) -> AsyncIterator[DesktopInbox]:
        """Закрывает профили до завершения Playwright, в том числе по Ctrl+C."""
        origin = server_origin(config.server)
        print(f"Откройте {origin}/messenger и получите одноразовый код подключения.")
        code = Pairing(code=getpass("Код AST (ввод скрыт): ").strip())
        response = await client.post("claim", json=code.model_dump())
        response.raise_for_status()
        link = Connection.model_validate_json(response.content)
        client.headers["X-Messenger-Key"] = link.token
        namespace = sha256(origin.encode()).hexdigest()[:20]
        directory = config.profiles.expanduser().resolve() / namespace / str(link.owner)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        async with async_playwright() as playwright:
            inbox = DesktopInbox(config, playwright.chromium, directory)
            try:
                yield inbox
            finally:
                await inbox.close()


async def serve(client: httpx.AsyncClient, inbox: DesktopInbox) -> None:
    """Получает по одной команде, никогда не повторяет её при потере HTTP-ответа."""
    print("Браузер подключён. Выберите площадку в AST. Для выхода нажмите Ctrl+C.")
    while True:
        response = await client.post("next")
        if response.status_code == httpx.codes.FORBIDDEN:
            print("Рабочее место отключено в AST.")
            return
        response.raise_for_status()
        if response.json() is None:
            continue
        job = Task.model_validate_json(response.content)
        try:
            async with asyncio.timeout(28):
                snapshot = await inbox.execute(job.command)
        except (TimeoutError, BrowserError, OSError):
            log.warning("Операция браузера прервана job_id=%s", job.id)
            snapshot = Snapshot(
                accounts=[],
                notice="Проверьте диалог на площадке. Результат операции неизвестен.",
            )
        answer = await client.post(f"result/{job.id}", json=snapshot.model_dump(mode="json"))
        if answer.status_code == httpx.codes.FORBIDDEN:
            print("Рабочее место отключено в AST. Проверьте результат последнего действия.")
            return
        answer.raise_for_status()


async def run() -> None:
    """Собирает рабочее место и освобождает его при отключении."""
    async with make_async_container(DesktopProvider()) as container:
        await serve(await container.get(httpx.AsyncClient), await container.get(DesktopInbox))


def main() -> None:
    """Не выводит ключи, поля авторизации и содержимое переписки при ошибках."""
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Рабочее место отключено.")
    except (ValueError, EOFError):
        raise SystemExit("Проверьте код подключения и настройки MESSENGER_*.") from None
    except (httpx.HTTPError, BrowserError, OSError):
        raise SystemExit(
            "Связь с AST завершена. Проверьте адрес сервера и подключитесь с новым кодом.",
        ) from None


if __name__ == "__main__":
    main()
