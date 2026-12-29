"""Cached JPEG thumbnail extraction using FFmpeg."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from mkvautomation.config import DEFAULT_CACHE_DIR
from mkvautomation.subprocess_utils import no_window_kwargs

THUMBS_DIR = DEFAULT_CACHE_DIR / "thumbs"


def _file_key(path: Path) -> str:
    stat = path.stat()
    raw = f"{path.resolve()}|{stat.st_size}|{int(stat.st_mtime)}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def generate_thumbnails(
    video_path: str | Path,
    duration_sec: float,
    ffmpeg_path: str = "ffmpeg",
    count: int = 3,
) -> list[str]:
    """Generate cached JPEG thumbnails and return their thumb IDs (safe filenames)."""
    p = Path(video_path)
    if not p.is_file():
        return []
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    key = _file_key(p)

    # Pick timestamps early (title cards) + mid clip
    if duration_sec <= 15:
        timestamps = [max(0.5, duration_sec * f) for f in (0.15, 0.5, 0.85)]
    elif duration_sec <= 120:
        timestamps = [3.0, 10.0, round(duration_sec * 0.45, 1)]
    else:
        timestamps = [5.0, 15.0, round(duration_sec * 0.25, 1), round(duration_sec * 0.55, 1)]
    timestamps = timestamps[:count]

    thumb_ids: list[str] = []
    for idx, ts in enumerate(timestamps):
        tid = f"{key}_{idx}.jpg"
        out_path = THUMBS_DIR / tid
        if not out_path.exists():
            cmd = [
                ffmpeg_path,
                "-y",
                "-ss",
                str(ts),
                "-i",
                str(p),
                "-frames:v",
                "1",
                "-vf",
                "scale=360:-1",
                "-q:v",
                "5",
                str(out_path),
            ]
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                    **no_window_kwargs(),
                )
            except Exception:
                continue
        if out_path.exists() and out_path.stat().st_size > 0:
            thumb_ids.append(tid)
    return thumb_ids


def resolve_thumb_path(thumb_id: str) -> Path | None:
    """Safely resolve a thumb_id to an existing JPEG inside THUMBS_DIR."""
    if "/" in thumb_id or "\\" in thumb_id or ".." in thumb_id:
        return None
    if not thumb_id.endswith(".jpg"):
        return None
    candidate = THUMBS_DIR / thumb_id
    return candidate if candidate.is_file() else None
