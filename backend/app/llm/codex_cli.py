"""Bounded, non-interactive Codex CLI adapter for untrusted request data."""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Protocol


class CompletionClient(Protocol):
    """Описывает текстовый клиент модели."""

    async def complete(
        self,
        messages: list[dict[str, str]],
    ) -> str:
        """Возвращает текст ответа на сообщения."""
        ...


class CodexClient:
    """Вызывает Codex CLI для текста, структуры и изображений."""

    def __init__(
        self,
        executable: str = "codex",
        timeout: int = 180,
        *,
        model: str = "",
        reasoning_effort: str = "",
        web_search: bool = False,
    ) -> None:
        """Запоминает исполняемый файл, таймаут и параметры окружения."""
        self.executable = executable
        self.timeout = timeout
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.web_search = web_search

    async def complete(self, messages: list[dict[str, str]]) -> str:
        """Возвращает текстовый ответ модели."""
        return await self.run(messages, [])

    async def complete_structured(self, messages: list[dict[str, str]], schema: dict) -> str:
        """Возвращает структурированный JSON-ответ модели."""
        return await self.run(messages, [], schema=schema)

    async def run(
        self, messages: list[dict[str, str]], images: list[bytes], *, schema: dict | None = None,
    ) -> str:
        """Передаёт изображения и инструкцию модели и возвращает ответ."""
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
            if schema is not None:
                schema_path = root / "schema.json"
                schema_path.write_text(json.dumps(schema), encoding="utf-8")
                args.extend(["--output-schema", str(schema_path)])
            for index, content in enumerate(images):
                path = root / f"photo-{index}.jpg"
                path.write_bytes(content)
                args.extend(["--image", str(path)])
            args.append("-")
            env = {
                key: os.environ[key]
                for key in ("PATH", "HOME", "CODEX_HOME", "LANG", "TMPDIR")
                if key in os.environ
            }
            prompt = "\n\n".join(f"{m['role'].upper()}:\n{m['content']}" for m in messages)
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                await asyncio.wait_for(process.communicate(prompt.encode()), self.timeout)
            except (TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.wait()
                raise
            if process.returncode != 0 or not output.is_file() or output.stat().st_size > 100_000:
                raise RuntimeError("Codex CLI failed or returned no result")
            result = output.read_text(encoding="utf-8").strip()
            if not result:
                raise ValueError("Codex CLI returned an empty response")
            return result
