import json
from pathlib import Path

import pytest
from app.core.config import Settings
from app.llm.leasing import leasing_client, photo_client


@pytest.mark.asyncio
async def test_codex_text_and_photo_use_separate_settings(monkeypatch):
    calls = []

    class Process:
        returncode = 0

        async def communicate(self, prompt):
            return b"", b""

    async def create_process(*args, **kwargs):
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
