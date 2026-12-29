"""Subprocess helpers to suppress Windows console popup windows."""

from __future__ import annotations

import os
import subprocess
from typing import Any

NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def no_window_kwargs() -> dict[str, Any]:
    """Return creationflags=CREATE_NO_WINDOW on Windows so GUI EXEs never flash console windows."""
    if os.name == "nt" and NO_WINDOW_FLAGS:
        return {"creationflags": NO_WINDOW_FLAGS}
    return {}
