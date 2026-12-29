"""Windows optical disc insertion/ejection watcher using Win32 APIs."""

from __future__ import annotations

import ctypes
import logging
import os
import string
import threading
import time
from typing import Callable

from mkvautomation.models import DriveStatus

logger = logging.getLogger(__name__)

DRIVE_CDROM = 5
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOOPENFILEERRORBOX = 0x8000


def _detect_disc_type(root_path: str, loaded: bool) -> str:
    if not loaded:
        return ""
    if os.path.isdir(os.path.join(root_path, "BDMV")):
        return "Blu-ray"
    if os.path.isdir(os.path.join(root_path, "VIDEO_TS")):
        return "DVD"
    return "Unknown"


def list_optical_drives() -> list[DriveStatus]:
    """Enumerate Windows optical drives and check if media is loaded."""
    if os.name != "nt":
        return []
    k32 = ctypes.windll.kernel32
    prev_mode = k32.SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX)
    drives: list[DriveStatus] = []
    try:
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            try:
                drive_type = k32.GetDriveTypeW(root)
            except Exception:
                continue
            if drive_type != DRIVE_CDROM:
                continue
            vol_buf = ctypes.create_unicode_buffer(261)
            fs_buf = ctypes.create_unicode_buffer(261)
            serial = ctypes.c_uint32(0)
            ok = bool(
                k32.GetVolumeInformationW(
                    root, vol_buf, 261, ctypes.byref(serial), None, None, fs_buf, 261
                )
            )
            drives.append(
                DriveStatus(
                    drive_letter=f"{letter}:",
                    root_path=root,
                    loaded=ok,
                    volume_name=vol_buf.value if ok else "",
                    fs_type=fs_buf.value if ok else "",
                    serial=f"{serial.value:#x}" if ok else "",
                    disc_type=_detect_disc_type(root, ok),
                )
            )
    finally:
        k32.SetErrorMode(prev_mode)
    return drives


class DiscWatcher:
    """Polls optical drives every few seconds and fires events on insert/eject."""

    def __init__(
        self,
        poll_interval: float = 1.5,
        on_event: Callable[[str, DriveStatus], None] | None = None,
    ) -> None:
        self.poll_interval = poll_interval
        self.on_event = on_event
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, DriveStatus] = {}
        self._lock = threading.Lock()

    def get_drives(self) -> list[DriveStatus]:
        with self._lock:
            if not self._state:
                for d in list_optical_drives():
                    self._state[d.drive_letter] = d
            return list(self._state.values())

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        # Seed initial state without emitting spurious insertion events for already-loaded discs
        with self._lock:
            for d in list_optical_drives():
                self._state[d.drive_letter] = d
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="DiscWatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                current = {d.drive_letter: d for d in list_optical_drives()}
                events: list[tuple[str, DriveStatus]] = []
                with self._lock:
                    for letter, drv in current.items():
                        prev = self._state.get(letter)
                        if prev is None:
                            if drv.loaded:
                                events.append(("disc_inserted", drv))
                        elif (not prev.loaded and drv.loaded) or (
                            drv.loaded and prev.loaded and drv.serial != prev.serial
                        ):
                            events.append(("disc_inserted", drv))
                        elif prev.loaded and not drv.loaded:
                            events.append(("disc_ejected", drv))
                    self._state = current

                for event_name, drv in events:
                    logger.info("Optical drive event %s on %s (%s)", event_name, drv.drive_letter, drv.volume_name)
                    if self.on_event:
                        try:
                            self.on_event(event_name, drv)
                        except Exception:
                            logger.exception("Error in disc watcher callback")
            except Exception:
                logger.exception("Error polling optical drives")
