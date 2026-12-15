"""Проверки отмены настоящего дерева процессов внешнего CLI."""

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest
from app.llm.codex_cli import CodexClient


@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancel_stop_descendant(tmp_path: Path, cancel: bool) -> None:
    """Завершает не только оболочку CLI, но и её дочерний процесс."""
    child_pid = tmp_path / "child.pid"
    executable = tmp_path / "fake-codex"
    child_code = f"import os,time; open({str(child_pid)!r},'w').write(str(os.getpid())); time.sleep(20)"
    executable.write_text(
        f"#!{sys.executable}\nimport subprocess,sys\n"
        f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}])\nchild.wait()\n"
    )
    executable.chmod(0o700)
    client = CodexClient(str(executable), timeout=0.5 if not cancel else 10)
    task = asyncio.create_task(client.complete([{"role": "user", "content": "test"}]))
    pid: int | None = None
    try:
        async with asyncio.timeout(3):
            while not child_pid.exists():
                await asyncio.sleep(0.01)
        pid = int(child_pid.read_text())
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        async with asyncio.timeout(2):
            while (stat := Path(f"/proc/{pid}/stat")).exists():
                if stat.read_text().split(") ", 1)[1].startswith("Z"):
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
