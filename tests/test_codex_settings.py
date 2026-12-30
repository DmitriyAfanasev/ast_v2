import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.llm.codex_cli import CodexClient
from app.llm.vehicle_request import offer_client, photo_client


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, [("gpt-5.6-luna", "medium"), ("gpt-6.1-terra", "medium")]),
        (
            {
                "CODEX_TEXT_MODEL": "text-model",
                "CODEX_TEXT_REASONING_EFFORT": "low",
                "CODEX_PHOTO_MODEL": "photo-model",
                "CODEX_PHOTO_REASONING_EFFORT": "high",
            },
            [("text-model", "low"), ("photo-model", "high")],
        ),
    ],
)
async def test_codex_text_and_photo_use_separate_settings(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str],
    expected: list[tuple[str, str]],
) -> None:
    """Проверяет выбор модели и уровня рассуждений в аргументах CLI для каждой задачи."""
    for task in ("TEXT", "PHOTO"):
        for field in ("MODEL", "REASONING_EFFORT"):
            key = f"CODEX_{task}_{field}"
            if key in overrides:
                monkeypatch.setenv(key, overrides[key])
            else:
                monkeypatch.delenv(key, raising=False)

    async def create_process(*args: str, **kwargs: object) -> AsyncMock:
        """Имитирует успешный ответ CLI без внешнего процесса."""
        Path(args[args.index("--output-last-message") + 1]).write_text("ok")
        process = AsyncMock(returncode=0)
        process.communicate.return_value = (b"", b"")
        return process

    launch = AsyncMock(side_effect=create_process)
    monkeypatch.setattr("app.llm.codex_cli.asyncio.create_subprocess_exec", launch)
    settings = Settings(_env_file=None)
    for client in (offer_client(settings), photo_client(settings)):
        assert await client.run([{"role": "user", "content": "test"}], []) == "ok"
    for invocation, (model, effort) in zip(launch.await_args_list, expected, strict=True):
        assert invocation.kwargs["start_new_session"] is True
        args = invocation.args
        assert "--ignore-user-config" in args
        assert 'web_search="disabled"' in args
        assert args[args.index("--model") + 1] == model
        assert args[args.index("--config") + 1] == f"model_reasoning_effort={json.dumps(effort)}"


@pytest.mark.asyncio
async def test_codex_editor_only_reads_and_cleans_its_own_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Использует UUID события запуска для чтения и очистки результата одного сеанса."""
    image_root = tmp_path / "generated_images"
    thread_id = str(uuid4())
    own_folder = image_root / thread_id
    another_job = image_root / str(uuid4())
    another_job.mkdir(parents=True)
    (another_job / "result.png").write_bytes(b"other image")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    class Process:
        """Имитирует завершение процесса CLI."""

        returncode = 0

        async def communicate(self, prompt: bytes) -> tuple[bytes, bytes]:
            """Подтверждает передачу инструкции через stdin."""
            assert prompt == b"remove sign"
            return b"", b""

    async def create_process(*args: str, **kwargs) -> Process:
        """Создаёт результат в папке потока и пишет идентификатор в событие."""
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert kwargs["start_new_session"] is True
        assert args[args.index("--disable") + 1] == "shell_tool"
        assert Path(args[args.index("--image") + 1]).read_bytes() == b"original image"
        own_folder.mkdir()
        (own_folder / "result.png").write_bytes(b"edited image")
        kwargs["stdout"].write(
            json.dumps({"type": "thread.started", "thread_id": thread_id}).encode()
        )
        return Process()

    monkeypatch.setattr("app.llm.codex_cli.asyncio.create_subprocess_exec", create_process)
    assert await CodexClient().edit_image("remove sign", b"original image") == b"edited image"
    assert not own_folder.exists()
    assert (another_job / "result.png").read_bytes() == b"other image"
