from pathlib import Path
from fastapi.testclient import TestClient

from mkvautomation.app import create_app
from mkvautomation.disc_cache import clear_disc_cache, disc_fingerprint, load_disc_cache, save_disc_cache


def test_api_health_and_disc_status(tmp_path: Path):
    from unittest.mock import patch

    app = create_app(enable_watcher=False)
    with patch("mkvautomation.disc_cache.DEFAULT_CACHE_DIR", tmp_path), TestClient(app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "MKVAutomation" in r_idx.text
        assert "activityDock" in r_idx.text
        assert "Nerd Log" in r_idx.text
        assert "data-tooltip=" in r_idx.text
        assert "btnCollapseAllCards" in r_idx.text
        assert "card-collapse-btn" in r_idx.text
        assert "approvalSummaryBanner" in r_idx.text
        assert "STEP 3" in r_idx.text
        assert "scanProgressBox" in r_idx.text

        r_js = client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "highlightTvDuplicates" in r_js.text
        assert "rename_and_retitle" in r_js.text
        assert "tv-edit-stack" in r_js.text
        assert "panel-focus-flash" in r_js.text
        assert "AUTO-NUMBERED" in r_js.text

        r_css = client.get("/static/styles.css")
        assert r_css.status_code == 200
        assert "panel-focus-flash" in r_css.text

        r_disc = client.get("/api/disc/status")
        assert r_disc.status_code == 200
        disc_json = r_disc.json()
        for key in ("drives", "last_menu_crawl", "active_operation", "scan_from_cache", "menu_from_cache"):
            assert key in disc_json

        r_stop = client.post("/api/disc/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["stopping"] is False

        assert "discPipeline" in r_idx.text
        assert "btnStopDiscOp" in r_idx.text
        assert "FLAG_TOOLTIPS" in r_js.text
        assert "stopDiscOperation" in r_js.text


def test_disc_cache_roundtrip(tmp_path: Path):
    fp = disc_fingerprint("KANGAROO_JACK", "0x1234", "DVD", "H:\\")
    assert len(fp) == 16
    assert load_disc_cache(fp, cache_dir=tmp_path) is None

    saved = save_disc_cache(fp, {"last_disc_scan": {"volume_name": "KANGAROO_JACK"}}, cache_dir=tmp_path)
    assert saved.is_file()
    loaded = load_disc_cache(fp, cache_dir=tmp_path)
    assert loaded is not None
    assert loaded["last_disc_scan"]["volume_name"] == "KANGAROO_JACK"
    assert loaded["fingerprint"] == fp

    assert clear_disc_cache(fp, cache_dir=tmp_path) is True
    assert clear_disc_cache(fp, cache_dir=tmp_path) is False


def test_api_disc_cache_skips_rescan_unless_forced(tmp_path: Path):
    import time
    from unittest.mock import patch
    from mkvautomation.models import DiscScanResult, DiscTitle, DriveStatus

    fake_drv = DriveStatus(
        drive_letter="H:",
        root_path="H:\\",
        loaded=True,
        volume_name="CACHED_DVD",
        serial="0xabc",
        disc_type="DVD",
    )
    fake_scan = DiscScanResult(
        disc_index=0,
        disc_type="DVD",
        volume_name="CACHED_DVD",
        drive_root="H:\\",
        titles=[DiscTitle(title_id=0, duration_sec=5000, duration_str="1:23:20", output_filename="t00.mkv", role_guess="main_feature")],
    )

    with (
        patch("mkvautomation.disc_cache.DEFAULT_CACHE_DIR", tmp_path),
        patch("mkvautomation.app.list_optical_drives", return_value=[fake_drv]),
        patch("mkvautomation.app.scan_disc", return_value=fake_scan) as mock_scan,
    ):
        app = create_app(enable_watcher=False)
        with TestClient(app) as client:
            r1 = client.post("/api/disc/scan", json={})
            assert r1.status_code == 200
            assert r1.json()["started"] is True
            for _ in range(40):
                if not client.get("/api/disc/status").json()["scan_in_progress"]:
                    break
                time.sleep(0.05)
            assert mock_scan.call_count == 1

            # Second scan without force=True uses cache instead of running MakeMKV again
            r2 = client.post("/api/disc/scan", json={})
            assert r2.status_code == 200
            assert r2.json()["cached"] is True
            assert mock_scan.call_count == 1

            # New app instance restores cached scan from disk on GET /api/disc/status
            app2 = create_app(enable_watcher=False)
            with TestClient(app2) as client2:
                st2 = client2.get("/api/disc/status").json()
                assert st2["scan_from_cache"] is True
                assert st2["last_scan"]["volume_name"] == "CACHED_DVD"

                r3 = client2.post("/api/disc/scan", json={"force": True})
                assert r3.status_code == 200
                assert r3.json()["started"] is True
                for _ in range(40):
                    if not client2.get("/api/disc/status").json()["scan_in_progress"]:
                        break
                    time.sleep(0.05)
                assert mock_scan.call_count == 2


def test_api_activity_logs_during_analyze(tmp_path: Path):
    empty_movie = tmp_path / "Sample Movie"
    empty_movie.mkdir()
    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/movies/analyze",
            json={"folder_path": str(empty_movie), "generate_thumbs": False},
        )
        assert r.status_code == 200

        r_logs = client.get("/api/logs")
        assert r_logs.status_code == 200
        items = r_logs.json()["items"]
        assert len(items) >= 2
        assert all(it.get("human") and it.get("nerd") for it in items)

        r_del = client.delete("/api/logs")
        assert r_del.status_code == 200
        assert client.get("/api/logs").json()["items"] == []


def test_api_readonly_hulk_reference_analysis():
    hulk_dir = Path(r"F:\Movies\The Incredible Hulk")
    if not hulk_dir.is_dir():
        return
    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/movies/analyze",
            json={"folder_path": str(hulk_dir), "generate_thumbs": False},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["canonical_title"] == "The Incredible Hulk"
        assert data["main_file"]["container_title"] == "F:/Movies/The Incredible Hulk"
        assert any(g["group_prefix"] == "C" for g in data["extra_groups"])

        # Preview plan (read-only) should propose fixing container title without modifying disk
        r_plan = client.post(
            "/api/movies/plan",
            json={"folder_path": str(hulk_dir)},
        )
        assert r_plan.status_code == 200
        plan = r_plan.json()
        assert any(
            c["category"] == "rename_and_retitle"
            and "The Incredible Hulk" in c["after"]
            and c["params"]["title"] == "The Incredible Hulk"
            for c in plan["changes"]
        )


def test_nerd_log_expanded_buffer_and_ui_markers():
    from mkvautomation.activity_log import ActivityLog

    log = ActivityLog()
    for i in range(450):
        log.emit(f"step {i}", f"detail={i}", "debug", "disc_menu")
    assert len(log.recent(limit=1000)) == 450

    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "btnCopyLogs" in r_idx.text

        r_js = client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "mkvauto_nerd_log" in r_js.text
        assert "getVisibleLogs" in r_js.text
        assert "/api/logs?limit=1000" in r_js.text

        r_css = client.get("/static/styles.css")
        assert r_css.status_code == 200
        assert ".log-row.debug" in r_css.text
