"""Persistent per-disc cache for MakeMKV scans and DVD menu crawls."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mkvautomation.config import DEFAULT_CACHE_DIR


def _disc_cache_dir(cache_dir: Path | None = None) -> Path:
    return (cache_dir or DEFAULT_CACHE_DIR) / "disc_cache"


def disc_fingerprint(
    volume_name: str = "",
    serial: str = "",
    disc_type: str = "",
    drive_root: str = "",
) -> str:
    """Return a stable 16-char hex SHA-1 fingerprint for an optical disc."""
    vol = (volume_name or "").strip().upper()
    ser = (serial or "").strip().lower()
    dtype = (disc_type or "").strip().upper()
    if vol or ser or dtype:
        raw = f"{vol}|{ser}|{dtype}"
    else:
        raw = (drive_root or "").strip().upper() or "UNKNOWN_DISC"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_disc_cache(
    fingerprint: str,
    cache_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Load cached disc scan and menu crawl JSON for fingerprint, or None if missing/corrupt."""
    fp = (fingerprint or "").strip()
    if not fp:
        return None
    p = _disc_cache_dir(cache_dir) / f"{fp}.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_disc_cache(
    fingerprint: str,
    data: dict[str, Any],
    cache_dir: Path | None = None,
) -> Path:
    """Atomically persist disc scan and menu crawl data under .cache/disc_cache."""
    fp = (fingerprint or "").strip()
    if not fp:
        raise ValueError("fingerprint cannot be empty")
    cache_root = _disc_cache_dir(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    target = cache_root / f"{fp}.json"
    payload = dict(data)
    payload["fingerprint"] = fp
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = cache_root / f".{fp}.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(target)
    return target


def clear_disc_cache(
    fingerprint: str,
    cache_dir: Path | None = None,
) -> bool:
    """Delete cached disc file for fingerprint if present."""
    fp = (fingerprint or "").strip()
    if not fp:
        return False
    p = _disc_cache_dir(cache_dir) / f"{fp}.json"
    if not p.is_file():
        return False
    p.unlink()
    return True
