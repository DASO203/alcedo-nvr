"""Access token for the Home Assistant Supervisor API.

The Supervisor hands the token to the app as environment variable. The base
image starts the app through s6-overlay, which may not pass the container
environment on - it keeps a copy in /run/s6/container_environment, so the
token is read from there as well.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_DIRS = (Path("/run/s6/container_environment"), Path("/var/run/s6/container_environment"))
NAMES = ("SUPERVISOR_TOKEN", "HASSIO_TOKEN")


def supervisor_token() -> str:
    """The Supervisor token, or "" outside Home Assistant."""
    for name in NAMES:
        if value := os.environ.get(name, "").strip():
            return value
    for folder in ENV_DIRS:
        for name in NAMES:
            try:
                value = (folder / name).read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                return value
    return ""
