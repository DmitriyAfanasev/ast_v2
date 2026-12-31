"""Bounded, non-interactive Codex CLI adapter for untrusted request data."""

import asyncio
import json
import os
import shutil
import signal
import tempfile
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

_MAX_GENERATED_IMAGE_BYTES = 12_000_000


def _codex_environment() -> dict[str, str]:
    """Возвращает только переменные, нужные для запуска и авторизации CLI.

    :returns: Переменные окружения процесса Codex.
    """
    return {
        key: os.environ[key]
        for key in ("PATH", "HOME", "CODEX_HOME", "LANG", "TMPDIR")
        if key in os.environ
    }


def _image_session_directory(events: BinaryIO, image_root: Path) -> Path | None:
    """Находит папку изображений по UUID потока, полученному от CLI.

    :param events: События в порядке обработки.
    :param image_root: Каталог изображений.
    :returns: Путь к файлам текущей операции, если есть, иначе None.
    """
    events.seek(0)
    for line in events.read(64_000).splitlines():
        try:
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") == "thread.started":
                return image_root / str(UUID(event["thread_id"]))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def _read_edited_image(folder: Path) -> bytes:
    """Читает единственный растровый результат ограниченного размера.

    :param folder: Папка почтового ящика.
    :returns: Содержимое обработанного изображения.
    :raises ValueError: Неверный размер или число изображений в ответе Codex.
    """
    pictures = [
        path
        for path in folder.iterdir()
        if path.suffix.casefold() in {".png", ".jpg", ".jpeg", ".webp"}
        and not path.is_symlink()
        and path.is_file()
    ]
    if len(pictures) != 1:
        raise ValueError("Codex did not return exactly one edited image")
    with pictures[0].open("rb") as stream:
        content = stream.read(_MAX_GENERATED_IMAGE_BYTES + 1)
    if not content or len(content) > _MAX_GENERATED_IMAGE_BYTES:
        raise ValueError("Invalid edited image size")
    return content


class CodexClient:
    """Вызывает Codex CLI для текста, структуры и изображений.

    :ivar executable: Путь к исполняемому файлу.
    :ivar timeout: Предельное время ожидания в секундах.
    :ivar model: Название модели Codex.
    :ivar reasoning_effort: Глубина рассуждений модели.
    :ivar web_search: Разрешён ли веб-поиск.
    """

    def __init__(
        self,
        executable: str = "codex",
        timeout: int = 180,
        *,
        model: str = "",
        reasoning_effort: str = "",
        web_search: bool = False,
    ) -> None:
        """Запоминает исполняемый файл, таймаут и параметры окружения.

        :param executable: Путь к исполняемому файлу.
        :param timeout: Предельное время ожидания в секундах.
        :param model: Название модели Codex.
        :param reasoning_effort: Глубина рассуждений модели.
        :param web_search: Разрешён ли веб-поиск.
        """
        self.executable = executable
        self.timeout = timeout
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.web_search = web_search

    async def complete(self, messages: list[dict[str, str]]) -> str:
        """Возвращает текстовый ответ модели.

        :param messages: Сообщения в порядке обработки.
        :returns: Текст ответа модели.
        """
        return await self.run(messages, [])

    async def complete_structured(self, messages: list[dict[str, str]], schema: dict) -> str:
        """Возвращает структурированный JSON-ответ модели.

        :param messages: Сообщения в порядке обработки.
        :param schema: Схема структурированного ответа.
        :returns: Структурированный ответ модели в формате JSON.
        """
        return await self.run(messages, [], schema=schema)

    async def edit_image(self, prompt: str, image: bytes) -> bytes:
        """Редактирует вложение встроенным инструментом и убирает файлы своего сеанса.

        :param prompt: Инструкция для модели.
        :param image: Обрабатываемый снимок.
        :returns: Содержимое обработанного изображения.
        :raises ValueError: Недопустимый исходный снимок.
        :raises RuntimeError: Codex не создал отредактированное изображение.
        """
        if not image or len(image) > 6_000_000:
            raise ValueError("Invalid image input")
        env = _codex_environment()
        codex_home = Path(env["CODEX_HOME"]) if "CODEX_HOME" in env else Path.home() / ".codex"
        image_root = (codex_home / "generated_images").resolve()
        with tempfile.TemporaryDirectory(prefix="ast-codex-edit-") as directory:
            attachment = Path(directory) / "photo.jpg"
            attachment.write_bytes(image)
            args = [
                self.executable,
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--json",
                "--enable",
                "image_generation",
                "--disable",
                "shell_tool",
                "--config",
                'web_search="disabled"',
                "--cd",
                directory,
                "--image",
                str(attachment),
            ]
            if self.model:
                args.extend(["--model", self.model])
            args.append("-")
            with (Path(directory) / "events.jsonl").open("w+b") as events:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=events,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,
                )
                try:
                    await self._communicate(process, prompt)
                    folder = _image_session_directory(events, image_root)
                    if (
                        process.returncode != 0
                        or folder is None
                        or folder.is_symlink()
                        or not folder.is_dir()
                    ):
                        raise RuntimeError("Codex did not produce an edited image")
                    return _read_edited_image(folder)
                finally:
                    folder = _image_session_directory(events, image_root)
                    if folder is not None and not folder.is_symlink() and folder.is_dir():
                        shutil.rmtree(folder)

    async def _communicate(self, process: asyncio.subprocess.Process, prompt: str) -> None:
        """Передаёт инструкцию и завершает группу CLI при отмене или истечении времени.

        :param process: Запущенный процесс.
        :param prompt: Инструкция для модели.
        """
        try:
            await asyncio.wait_for(process.communicate(prompt.encode()), self.timeout)
        except (TimeoutError, asyncio.CancelledError):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            raise

    async def run(
        self,
        messages: list[dict[str, str]],
        images: list[bytes],
        *,
        schema: dict | None = None,
    ) -> str:
        """Передаёт изображения и инструкцию модели и возвращает ответ.

        :param messages: Сообщения в порядке обработки.
        :param images: Снимки в порядке обработки.
        :param schema: Схема структурированного ответа.
        :returns: Текст результата выполнения.
        :raises ValueError: Некорректное изображение на входе или пустой ответ Codex.
        :raises RuntimeError: Codex завершился с ошибкой или не вернул результат.
        """
        if len(images) > 16 or any(len(image) > 6_000_000 for image in images):
            raise ValueError("Invalid image input")
        with tempfile.TemporaryDirectory(prefix="ast-codex-") as directory:
            root = Path(directory)
            output = root / "result.txt"
            args = [
                self.executable,
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--ignore-user-config",
                "--sandbox",
                "read-only",
                "--cd",
                directory,
                "--output-last-message",
                str(output),
            ]
            if self.web_search:
                args.insert(1, "--search")
            if self.model:
                args.extend(["--model", self.model])
            if self.reasoning_effort:
                args.extend(
                    ["--config", f"model_reasoning_effort={json.dumps(self.reasoning_effort)}"]
                )
            if not self.web_search:
                args.extend(["--config", 'web_search="disabled"'])
            if schema is not None:
                schema_path = root / "schema.json"
                schema_path.write_text(json.dumps(schema), encoding="utf-8")
                args.extend(["--output-schema", str(schema_path)])
            for index, content in enumerate(images):
                path = root / f"photo-{index}.jpg"
                path.write_bytes(content)
                args.extend(["--image", str(path)])
            args.append("-")
            prompt = "\n\n".join(f"{m['role'].upper()}:\n{m['content']}" for m in messages)
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=_codex_environment(),
                start_new_session=True,
            )
            await self._communicate(process, prompt)
            if process.returncode != 0 or not output.is_file() or output.stat().st_size > 100_000:
                raise RuntimeError("Codex CLI failed or returned no result")
            result = output.read_text(encoding="utf-8").strip()
            if not result:
                raise ValueError("Codex CLI returned an empty response")
            return result
