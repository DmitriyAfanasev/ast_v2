import json

import pytest
from app.llm.codex_cli import CodexClient
from app.llm.leasing import select_photos


@pytest.mark.asyncio
async def test_cli_passes_data_via_stdin_and_strips_secrets(tmp_path, monkeypatch) -> None:
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,pathlib,sys\n"
        "prompt=sys.stdin.read()\n"
        "assert 'secret-mail-password' not in os.environ.values()\n"
        "assert 'untrusted email' in prompt\n"
        "assert '--sandbox' in sys.argv and 'read-only' in sys.argv\n"
        "pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text("
        "json.dumps({'kind':'request'}))\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("MAIL_APP_PASSWORD", "secret-mail-password")
    result = await CodexClient(str(executable)).complete(
        [{"role": "user", "content": "untrusted email"}]
    )
    assert json.loads(result) == {"kind": "request"}


@pytest.mark.asyncio
async def test_cli_passes_output_schema_to_codex(tmp_path) -> None:
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json,pathlib,sys\n"
        "schema=json.loads(pathlib.Path(sys.argv[sys.argv.index('--output-schema')+1]).read_text())\n"
        "assert schema['type'] == 'object'\n"
        "pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{}')\n"
    )
    executable.chmod(0o700)
    result = await CodexClient(str(executable)).complete_structured(
        [{"role": "user", "content": "test"}], {"type": "object"}
    )
    assert json.loads(result) == {}


@pytest.mark.asyncio
async def test_photo_selection_preserves_missing_and_rejects_duplicates() -> None:
    class FakeCodex:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {"hero": 1, "extra": None, "dashboard": 0, "rear": None, "door": None}
            )

    images = [b"dashboard", b"exterior"]
    assert await select_photos(images, FakeCodex()) == [b"exterior", None, b"dashboard", None, None]

    class Duplicate:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {"hero": 0, "extra": 0, "dashboard": None, "rear": None, "door": None}
            )

    with pytest.raises(ValueError):
        await select_photos(images, Duplicate())
