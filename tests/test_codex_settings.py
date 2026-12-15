import json
from pathlib import Path
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.llm.codex_cli import CodexClient
from app.llm.leasing import leasing_client, photo_client


@pytest.mark.asyncio
async def test_codex_text_and_photo_use_separate_settings(monkeypatch):
    calls = []

    class Process:
        returncode = 0

        async def communicate(self, prompt):
            return b"", b""

    async def create_process(*args, **kwargs):
        assert kwargs["start_new_session"] is True
        calls.append(args)
        Path(args[args.index("--output-last-message") + 1]).write_text("ok")
        return Process()

    monkeypatch.setattr("app.llm.codex_cli.asyncio.create_subprocess_exec", create_process)
    settings = Settings(
        codex_text_model="text-model",
        codex_text_reasoning_effort="low",
        codex_photo_model="photo-model",
        codex_photo_reasoning_effort="high",
    )
    for client in (leasing_client(settings), photo_client(settings)):
        assert await client.run([{"role": "user", "content": "test"}], []) == "ok"
    for args, model, effort in zip(
        calls, ("text-model", "photo-model"), ("low", "high"), strict=True
    ):
        assert "--ignore-user-config" in args
        assert 'web_search="disabled"' in args
        assert args[args.index("--model") + 1] == model
        assert args[args.index("--config") + 1] == f"model_reasoning_effort={json.dumps(effort)}"


def test_codex_models_default_by_task():
    settings = Settings(_env_file=None)
    assert (settings.codex_text_model, settings.codex_text_reasoning_effort) == (
        "gpt-5.6-luna",
        "medium",
    )
    assert (settings.codex_photo_model, settings.codex_photo_reasoning_effort) == (
        "gpt-6.1-terra",
        "medium",
    )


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
