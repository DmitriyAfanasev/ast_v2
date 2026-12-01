"""Desktop environment for local Chrome probes."""

import os
from pathlib import Path


def chrome_environment() -> dict[str, str]:
    """System Chrome must not load GTK schemas bundled with a Snap editor."""
    env = dict(os.environ)
    for key in ("GSETTINGS_SCHEMA_DIR", "GTK_PATH"):
        if "snap" in Path(env.get(key, "")).parts:
            env.pop(key, None)
    if "XDG_DATA_DIRS" in env:
        env["XDG_DATA_DIRS"] = ":".join(
            directory
            for directory in env["XDG_DATA_DIRS"].split(":")
            if directory and "snap" not in Path(directory).parts
        )
    return env
