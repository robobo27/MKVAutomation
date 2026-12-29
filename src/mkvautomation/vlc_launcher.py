"""Programmatic VLC launcher for quick audio/subtitle/clip verification."""

from __future__ import annotations

import subprocess
from pathlib import Path


def launch_vlc(
    vlc_path: str,
    file_path: str | Path,
    start_time_sec: int | None = None,
    audio_track_0based: int | None = None,
    sub_track_0based: int | None = None,
) -> int:
    """Launch VLC non-blocking on the specified file and optional track/timestamp."""
    p = Path(file_path)
    if not p.is_file():
        raise FileNotFoundError(f"Media file not found: {p}")
    exe = Path(vlc_path)
    if not exe.exists():
        raise FileNotFoundError(f"VLC executable not found: {vlc_path}")

    cmd: list[str] = [str(exe), str(p)]
    if start_time_sec is not None and start_time_sec > 0:
        cmd.append(f"--start-time={int(start_time_sec)}")
    if audio_track_0based is not None and audio_track_0based >= 0:
        cmd.append(f"--audio-track={int(audio_track_0based)}")
    if sub_track_0based is not None and sub_track_0based >= 0:
        cmd.append(f"--sub-track={int(sub_track_0based)}")

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.pid
