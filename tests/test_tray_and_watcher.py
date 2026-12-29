import sys
import time
from pathlib import Path
from unittest.mock import patch

from mkvautomation.app import create_app
from mkvautomation.config import AppConfig, get_bundle_dir, get_data_dir
from mkvautomation.disc_watcher import DiscWatcher
from mkvautomation.models import DiscScanResult, DriveStatus
from mkvautomation.tray import create_tray_icon_image


def test_app_config_defaults():
    cfg = AppConfig()
    assert cfg.port == 3100
    assert cfg.host == "0.0.0.0"
    assert cfg.public_url == "http://desktop.local:3100"
    assert cfg.disc_scan_timeout_sec == 600
    assert cfg.disc_max_runtime_sec == 10800


def test_tray_icon_images():
    img_empty = create_tray_icon_image(disc_loaded=False)
    img_loaded = create_tray_icon_image(disc_loaded=True)
    assert img_empty.size == (64, 64)
    assert img_empty.mode == "RGBA"
    assert img_loaded.size == (64, 64)
    assert img_loaded.mode == "RGBA"
    assert img_empty.tobytes() != img_loaded.tobytes()


def test_disc_watcher_eject_and_insert_events():
    states = [
        [DriveStatus(drive_letter="H:", root_path="H:\\", loaded=True, volume_name="HULK", serial="0x111", disc_type="DVD")],
        [DriveStatus(drive_letter="H:", root_path="H:\\", loaded=False)],
        [DriveStatus(drive_letter="H:", root_path="H:\\", loaded=True, volume_name="NEW_DISC", serial="0x222", disc_type="DVD")],
    ]
    idx = {"i": 0}
    recorded: list[tuple[str, str]] = []

    def fake_drives():
        cur = states[min(idx["i"], len(states) - 1)]
        idx["i"] += 1
        return cur

    with patch("mkvautomation.disc_watcher.list_optical_drives", side_effect=fake_drives):
        watcher = DiscWatcher(
            poll_interval=0.05,
            on_event=lambda ev, drv: recorded.append((ev, drv.volume_name)),
        )
        watcher.start()
        deadline = time.time() + 2.0
        while len(recorded) < 2 and time.time() < deadline:
            time.sleep(0.05)
        watcher.stop()

    assert recorded == [("disc_ejected", ""), ("disc_inserted", "NEW_DISC")]


def test_auto_open_browser_and_scan_on_disc_insert(tmp_path: Path):
    app = create_app(enable_watcher=False)
    drv = DriveStatus(
        drive_letter="H:",
        root_path="H:\\",
        loaded=True,
        volume_name="TEST_MOVIE",
        serial="0x999",
        disc_type="DVD",
    )
    fake_cfg = AppConfig(auto_open_browser_on_disc=True, auto_scan_on_disc=True)
    fake_scan = DiscScanResult(disc_index=0, disc_type="DVD", volume_name="TEST_MOVIE", drive_root="H:\\")

    with (
        patch("mkvautomation.disc_cache.DEFAULT_CACHE_DIR", tmp_path),
        patch("mkvautomation.app.load_config", return_value=fake_cfg),
        patch("mkvautomation.app.webbrowser.open") as mock_open,
        patch("mkvautomation.app.scan_disc", return_value=fake_scan) as mock_scan,
    ):
        app.state.simulate_disc_event("disc_inserted", drv)
        # Allow background scan thread a moment to run
        time.sleep(0.15)

    mock_open.assert_called_once_with("http://desktop.local:3100/#disc")
    mock_scan.assert_called_once()


def test_frozen_bundle_and_data_dir_resolution(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MKVAUTOMATION_DATA_DIR", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert get_bundle_dir().name == "MKVAutomation"
    assert get_data_dir().name == "MKVAutomation"

    meipass_dir = tmp_path / "_internal"
    exe_dir = tmp_path / "dist_app"
    local_app_data = tmp_path / "LocalAppData"
    exe_dir.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "MKVAutomation.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    assert get_bundle_dir() == meipass_dir
    assert get_data_dir() == local_app_data / "MKVAutomation"

    override_dir = tmp_path / "custom_data"
    monkeypatch.setenv("MKVAUTOMATION_DATA_DIR", str(override_dir))
    assert get_data_dir() == override_dir
