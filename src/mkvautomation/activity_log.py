"""Thread-safe live activity log with human-readable and technical ('nerd') details."""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime
from typing import Any, Callable

LogCallback = Callable[[str, str, str, str], None]


class ActivityLog:
    """Ring-buffer activity log that broadcasts entries to SSE subscribers."""

    def __init__(
        self,
        maxlen: int = 2000,
        publish_fn: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._next_id = 1
        self._publish_fn = publish_fn

    def emit(
        self,
        human: str,
        nerd: str = "",
        level: str = "info",
        stage: str = "system",
    ) -> dict[str, Any]:
        entry: dict[str, Any]
        with self._lock:
            entry = {
                "id": self._next_id,
                "ts": datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "stage": stage,
                "human": human,
                "nerd": nerd,
            }
            self._next_id += 1
            self._entries.append(entry)
        if self._publish_fn is not None:
            try:
                self._publish_fn(entry)
            except Exception:
                pass
        return entry

    def recent(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        if limit and len(items) > limit:
            return items[-limit:]
        return items

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
