import os
import sys
import threading
import time
from pathlib import Path

import pytest

from mkvautomation.dvd_ifo import IfoStreamAttr, VtsIfoInfo
from mkvautomation.makemkv import (
    DEFAULT_SCAN_MAX_RUNTIME_SEC,
    DEFAULT_SCAN_TIMEOUT_SEC,
    OperationCancelledError,
    parse_makemkv_robot_output,
    rip_titles,
    scan_disc,
)
from mkvautomation.models import DiscTitle

SAMPLE_OUTPUT = """
CINFO:1,6206,"DVD disc"
CINFO:2,0,"HULK"
TINFO:0,8,0,"20"
TINFO:0,9,0,"1:51:54"
TINFO:0,10,0,"6.5 GB"
TINFO:0,11,0,"7052914688"
TINFO:0,24,0,"01"
TINFO:0,27,0,"B1_t00.mkv"
TINFO:0,49,0,"B1"
SINFO:0,0,1,6201,"Video"
SINFO:0,0,5,0,"V_MPEG2"
SINFO:0,1,1,6202,"Audio"
SINFO:0,1,2,5091,"Stereo"
SINFO:0,1,3,0,"eng"
SINFO:0,1,14,0,"2"
SINFO:0,1,22,0,"0"
SINFO:0,1,38,0,"d"
SINFO:0,2,1,6202,"Audio"
SINFO:0,2,2,5091,"Stereo"
SINFO:0,2,3,0,"eng"
SINFO:0,2,14,0,"2"
SINFO:0,2,22,0,"4"
SINFO:0,3,1,6202,"Audio"
SINFO:0,3,2,5091,"Stereo"
SINFO:0,3,3,0,"eng"
SINFO:0,3,14,0,"2"
SINFO:0,3,22,0,"1"
SINFO:0,4,1,6203,"Subtitles"
SINFO:0,4,3,0,"eng"
SINFO:0,4,22,0,"0"
TINFO:1,8,0,"1"
TINFO:1,9,0,"0:05:05"
TINFO:1,10,0,"300.1 MB"
TINFO:1,11,0,"314701824"
TINFO:1,24,0,"02"
TINFO:1,27,0,"A1_t01.mkv"
TINFO:1,49,0,"A1"
SINFO:1,0,1,6201,"Video"
SINFO:1,1,1,6202,"Audio"
SINFO:1,1,3,0,"eng"
SINFO:1,1,14,0,"2"
"""


def test_parse_makemkv_robot_output_with_flags_and_ifo():
    ifo_map = {
        1: VtsIfoInfo(
            vts_number=1,
            audio_streams=[
                IfoStreamAttr(0, "en", 2, 1, "normal"),
                IfoStreamAttr(1, "en", 2, 2, "visually_impaired"),
                IfoStreamAttr(2, "en", 2, 3, "directors_comments"),
            ],
            subtitle_streams=[
                IfoStreamAttr(0, "en", None, 9, "forced"),
            ],
        )
    }
    res = parse_makemkv_robot_output(SAMPLE_OUTPUT, disc_index=0, drive_root="H:\\", ifo_map=ifo_map)
    assert res.disc_type == "DVD"
    assert res.volume_name == "HULK"
    assert len(res.titles) == 2

    main = res.titles[0]
    assert main.role_guess == "main_feature"
    assert main.group_prefix == "B"
    assert main.streams[1].is_default is True
    assert main.streams[2].is_visual_impaired is True
    assert main.streams[2].suggested_label == "Audio Description"
    assert main.streams[3].is_commentary is True
    assert main.streams[3].suggested_label == "Director Commentary"
    assert main.streams[4].is_forced is True

    trailer = res.titles[1]
    assert trailer.role_guess == "trailer"
    assert trailer.group_prefix == "A"


def _write_fake_cli(tmp_path: Path, name: str, py_body: str) -> Path:
    py_path = tmp_path / f"{name}.py"
    py_path.write_text(py_body, encoding="utf-8")
    if os.name == "nt":
        cmd_path = tmp_path / f"{name}.cmd"
        cmd_path.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_path}"\r\n', encoding="utf-8")
        return cmd_path
    sh_path = tmp_path / f"{name}.sh"
    sh_path.write_text(f'#!/bin/sh\n"{sys.executable}" -u "{py_path}"\n', encoding="utf-8")
    sh_path.chmod(0o755)
    return sh_path


def test_scan_disc_streams_progress_and_resets_idle_timeout(tmp_path: Path):
    assert DEFAULT_SCAN_TIMEOUT_SEC == 600
    assert DEFAULT_SCAN_MAX_RUNTIME_SEC == 10800

    script = (
        "import time\n"
        "lines = [\n"
        "    'PRGC:0,1,\"Opening UHD disc\"',\n"
        "    'PRGV:0,300,1000',\n"
        "    'PRGV:0,700,1000',\n"
        "    'CINFO:1,6209,\"Blu-ray disc\"',\n"
        "    'CINFO:2,0,\"UHD_TEST\"',\n"
        "    'TINFO:0,9,0,\"2:15:00\"',\n"
        "    'TINFO:0,27,0,\"title_t00.mkv\"',\n"
        "]\n"
        "for idx, ln in enumerate(lines):\n"
        "    print(ln, flush=True)\n"
        "    if idx < 3:\n"
        "        time.sleep(0.45)\n"
    )
    fake_cmd = _write_fake_cli(tmp_path, "fake_scan", script)
    progress_events: list[dict] = []
    log_events: list[str] = []

    res = scan_disc(
        str(fake_cmd),
        timeout_sec=1,
        log_cb=lambda h, n, lvl, stg: log_events.append(h),
        progress_cb=lambda p: progress_events.append(dict(p)),
    )
    assert res.disc_type == "Blu-ray"
    assert res.volume_name == "UHD_TEST"
    assert len(res.titles) == 1
    assert len(progress_events) >= 3
    assert any(p.get("pct") == 70.0 for p in progress_events)
    assert any("Opening UHD disc" in h for h in log_events)


def test_scan_disc_idle_timeout_kills_stalled_process(tmp_path: Path):
    fake_cmd = _write_fake_cli(tmp_path, "stalled_scan", "import time\ntime.sleep(15)\n")
    started = time.monotonic()
    with pytest.raises(TimeoutError) as exc_info:
        scan_disc(str(fake_cmd), timeout_sec=1)
    elapsed = time.monotonic() - started
    assert "timed out after 1 seconds" in str(exc_info.value)
    assert elapsed < 5.0


def test_rip_titles_single_pass_all_and_filters_unselected(tmp_path: Path):
    invocations_log = tmp_path / "invocations.txt"
    dest_dir = tmp_path / "dest"
    # Fake makemkvcon that writes args via sys.argv; need a wrapper that forwards %*
    py_script = tmp_path / "fake_rip.py"
    py_script.write_text(
        f"""
import sys
from pathlib import Path
with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
out_dir = Path(sys.argv[-1])
out_dir.mkdir(parents=True, exist_ok=True)
for name in ("MOVIE-A1_t00.mkv", "MOVIE-B1_t01.mkv", "MOVIE-C1_t02.mkv", "MOVIE-D1_t03.mkv"):
    (out_dir / name).write_bytes(b"stub-" + name.encode("utf-8"))
print('PRGC:0,1,"Saving 4 titles"', flush=True)
print('PRGV:500,1000,1000', flush=True)
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        fake_cmd = tmp_path / "fake_rip.cmd"
        fake_cmd.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_script}" %*\r\n', encoding="utf-8")
    else:
        fake_cmd = tmp_path / "fake_rip.sh"
        fake_cmd.write_text(f'#!/bin/sh\n"{sys.executable}" -u "{py_script}" "$@"\n', encoding="utf-8")
        fake_cmd.chmod(0o755)

    all_titles = [
        DiscTitle(title_id=0, output_filename="MOVIE-A1_t00.mkv", size_bytes=4_000_000_000),
        DiscTitle(title_id=1, output_filename="MOVIE-B1_t01.mkv", size_bytes=200_000_000),
        DiscTitle(title_id=2, output_filename="MOVIE-C1_t02.mkv", size_bytes=150_000_000),
        DiscTitle(title_id=3, output_filename="MOVIE-D1_t03.mkv", size_bytes=50_000_000),
    ]
    progress_events: list[dict] = []

    out_files = rip_titles(
        str(fake_cmd),
        disc_index=0,
        title_ids=[0, 2],
        dest_dir=dest_dir,
        use_forced_profile=False,
        progress_cb=lambda p: progress_events.append(dict(p)),
        all_titles=all_titles,
    )

    calls = invocations_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1
    assert " mkv disc:0 all " in calls[0]
    assert sorted(p.name for p in out_files) == ["MOVIE-A1_t00.mkv", "MOVIE-C1_t02.mkv"]
    assert sorted(p.name for p in dest_dir.glob("*.mkv")) == ["MOVIE-A1_t00.mkv", "MOVIE-C1_t02.mkv"]
    assert not list(dest_dir.glob("_mkvauto_rip_*"))
    assert any(p.get("mode") == "single_pass" and p.get("substep") == 1 for p in progress_events)


def test_rip_titles_and_scan_disc_cancel_event_stops_process(tmp_path: Path):
    slow_cmd = _write_fake_cli(
        tmp_path,
        "slow_makemkv",
        "import time\nprint('PRGC:0,1,\"Working\"', flush=True)\ntime.sleep(20)\n",
    )

    scan_cancel = threading.Event()
    threading.Timer(0.25, scan_cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(OperationCancelledError):
        scan_disc(str(slow_cmd), timeout_sec=10, cancel_event=scan_cancel)
    assert (time.monotonic() - t0) < 5.0

    dest_dir = tmp_path / "rip_cancel_dest"
    rip_cancel = threading.Event()
    threading.Timer(0.25, rip_cancel.set).start()
    t1 = time.monotonic()
    with pytest.raises(OperationCancelledError):
        rip_titles(
            str(slow_cmd),
            disc_index=0,
            title_ids=[0, 1],
            dest_dir=dest_dir,
            use_forced_profile=False,
            cancel_event=rip_cancel,
        )
    assert (time.monotonic() - t1) < 5.0
    assert not list(dest_dir.glob("*.mkv"))
    assert not list(dest_dir.glob("_mkvauto_rip_*"))
