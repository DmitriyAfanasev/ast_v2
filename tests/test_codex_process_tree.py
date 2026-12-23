"""Проверки отмены настоящего дерева процессов внешнего CLI."""

import asyncio
import os
import shlex
import signal
from pathlib import Path

import pytest
from app.llm.codex_cli import CodexClient


@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancel_stop_descendant(tmp_path: Path, cancel: bool) -> None:
    """Завершает не только оболочку CLI, но и её дочерний процесс."""
    child_pid = tmp_path / "child.pid"
    executable = tmp_path / "fake-codex"
    # Настоящий дочерний процесс без запуска второго интерпретатора Python.
    # Публикуем PID атомарно, чтобы наблюдатель не прочитал пустой файл.
    pending = shlex.quote(str(child_pid.with_suffix(".tmp")))
    executable.write_text(
        "#!/bin/sh\n"
        "sleep 20 &\n"
        f'printf "%s" "$!" > {pending}\n'
        f"mv {pending} {shlex.quote(str(child_pid))}\n"
        "wait\n",
    )
    executable.chmod(0o700)
    client = CodexClient(str(executable), timeout=2 if not cancel else 10)
    task = asyncio.create_task(client.complete([{"role": "user", "content": "test"}]))
    pid: int | None = None
    try:
        async with asyncio.timeout(5):
            while not child_pid.exists():
                await asyncio.sleep(0.01)
        pid = int(child_pid.read_text())
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        async with asyncio.timeout(2):
            stat = Path(f"/proc/{pid}/stat")
            while True:
                try:
                    state = stat.read_text().split(") ", 1)[1]
                except (FileNotFoundError, ProcessLookupError):
                    # Процесс может исчезнуть как до открытия stat, так и во время чтения.
                    break
                if state.startswith("Z"):
                    break
                await asyncio.sleep(0.01)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
