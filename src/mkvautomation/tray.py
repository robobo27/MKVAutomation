"""Windows system tray (notification area) icon and server lifecycle control."""

from __future__ import annotations

import ctypes
import os
import threading
import webbrowser
from typing import Any

import pystray
import uvicorn
from PIL import Image, ImageDraw

from mkvautomation.config import load_config, save_config
from mkvautomation.models import DriveStatus

ERROR_ALREADY_EXISTS = 183


def create_tray_icon_image(disc_loaded: bool = False) -> Image.Image:
    """Create a 64x64 RGBA disc icon for the Windows notification area."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark indigo badge background
    draw.rounded_rectangle([2, 2, 61, 61], radius=14, fill=(30, 36, 56, 255), outline=(99, 102, 241, 255), width=2)

    # Outer disc circle
    draw.ellipse([12, 12, 51, 51], fill=(129, 140, 248, 255), outline=(224, 231, 255, 255), width=2)
    # Inner hub ring
    draw.ellipse([24, 24, 39, 39], fill=(30, 36, 56, 255), outline=(199, 210, 254, 255), width=2)
    # Center spindle hole
    draw.ellipse([29, 29, 34, 34], fill=(15, 18, 24, 255))

    # Green status dot in bottom-right when a disc is loaded
    if disc_loaded:
        draw.ellipse([43, 43, 59, 59], fill=(34, 197, 94, 255), outline=(15, 18, 24, 255), width=2)

    return img


def acquire_single_instance_mutex(name: str = "Local\\MKVAutomationTrayMutex") -> int | None:
    """Acquire a named Win32 mutex; return handle if primary instance, or None if already running."""
    if os.name != "nt":
        return 1
    k32 = ctypes.windll.kernel32
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if k32.GetLastError() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return None
    return int(handle)


def _format_drive_summary(drives: list[DriveStatus]) -> tuple[bool, str]:
    loaded = next((d for d in drives if d.loaded), None)
    if loaded:
        label = loaded.volume_name or "(No Label)"
        dtype = loaded.disc_type or "Disc"
        return True, f"Drive {loaded.drive_letter} {dtype} — {label}"
    if drives:
        return False, f"Drive {drives[0].drive_letter} Empty"
    return False, "No optical drive"


def run_with_tray(app: Any, host: str, port: int, public_url: str) -> None:
    """Run Uvicorn on a background thread and pystray icon on the main thread."""
    uv_config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # Main thread runs pystray loop

    server_thread = threading.Thread(target=server.run, name="UvicornServer", daemon=True)
    server_thread.start()

    drives = app.state.get_drives() if hasattr(app.state, "get_drives") else []
    loaded, summary = _format_drive_summary(drives)

    def _open_ui(_icon=None, _item=None) -> None:
        webbrowser.open(public_url)

    def _scan_now(_icon=None, _item=None) -> None:
        webbrowser.open(f"{public_url.rstrip('/')}/#disc")
        if hasattr(app.state, "trigger_disc_scan"):
            app.state.trigger_disc_scan()

    def _toggle_auto_open(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        cfg = load_config()
        cfg.auto_open_browser_on_disc = not cfg.auto_open_browser_on_disc
        save_config(cfg)
        icon.update_menu()

    def _is_auto_open(_item: pystray.MenuItem) -> bool:
        return load_config().auto_open_browser_on_disc

    def _drive_label(_item: pystray.MenuItem) -> str:
        cur_drives = app.state.get_drives() if hasattr(app.state, "get_drives") else []
        _, txt = _format_drive_summary(cur_drives)
        return txt

    def _stop_app(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        server.should_exit = True
        server_thread.join(timeout=3.0)
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open Web UI", _open_ui, default=True),
        pystray.MenuItem(_drive_label, None, enabled=False),
        pystray.MenuItem("Scan Loaded Disc Now", _scan_now),
        pystray.MenuItem(
            "Auto-open on disc insert",
            _toggle_auto_open,
            checked=_is_auto_open,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Stop MKVAutomation", _stop_app),
    )

    icon = pystray.Icon(
        "MKVAutomation",
        icon=create_tray_icon_image(loaded),
        title=f"MKVAutomation ({summary})",
        menu=menu,
    )

    def _on_drive_event(_event_name: str, _drv: DriveStatus) -> None:
        cur_drives = app.state.get_drives() if hasattr(app.state, "get_drives") else []
        is_loaded, txt = _format_drive_summary(cur_drives)
        icon.icon = create_tray_icon_image(is_loaded)
        icon.title = f"MKVAutomation ({txt})"
        icon.update_menu()

    if hasattr(app.state, "drive_event_listeners"):
        app.state.drive_event_listeners.append(_on_drive_event)

    icon.run()
