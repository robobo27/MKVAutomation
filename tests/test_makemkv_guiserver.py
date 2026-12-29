import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from mkvautomation.makemkv import OperationCancelledError
from mkvautomation.makemkv_guiserver import (
    AP_IA_OUTPUT_FILENAME,
    MakeMkvGuiServerSession,
)


def _write_fake_guiserver(tmp_path: Path, slow_save: bool = False) -> Path:
    log_path = tmp_path / "guiserver_ops.json"
    py_path = tmp_path / "fake_guiserver.py"
    py_path.write_text(
        f"""
import json, struct, sys, time
from pathlib import Path

log_file = Path({str(log_path)!r})
state = {{
    "open_cd_calls": 0,
    "save_calls": 0,
    "close_disk_args": [],
    "output_folder": "",
    "enabled": {{0: True, 1: True, 2: True}},
    "info": {{
        0: {{9: "1:28:40", 10: "4.5 GB", 11: "4830258659", 24: "01", 27: "KANGAROO JACK-A1_t00.mkv", 2: "KANGAROO JACK", 49: "A1"}},
        1: {{9: "0:00:32", 10: "12.0 MB", 11: "12000000", 24: "03", 27: "KANGAROO JACK-A1_t01.mkv", 2: "KANGAROO JACK", 49: "A1"}},
        2: {{9: "0:03:27", 10: "120.3 MB", 11: "120330090", 24: "09", 27: "KANGAROO JACK-C2_t02.mkv", 2: "KANGAROO JACK", 49: "C2"}},
    }},
    "track_info": {{
        (0, 0): {{1: "6201", 5: "V_MPEG2"}},
        (0, 1): {{1: "6202", 5: "A_AC3", 3: "eng", 4: "English", 14: "6", 38: "d"}},
        (0, 2): {{1: "6202", 5: "A_AC3", 3: "eng", 4: "English", 14: "2", 22: "1"}},
        (1, 0): {{1: "6201", 5: "V_MPEG2"}},
        (2, 0): {{1: "6201", 5: "V_MPEG2"}},
    }},
    "cancelled": False,
}}
# Title handles: 1000 + tid; track handles: 2000 + tid*10 + trkid
handle_to_title = {{1000 + tid: tid for tid in (0, 1, 2)}}
handle_to_track = {{2000 + tid * 10 + trk: (tid, trk) for (tid, trk) in state["track_info"]}}

out = sys.stdout.buffer
inp = sys.stdin.buffer

out.write(b"A0001:-$\\xaa")
out.flush()
if inp.read(1) != b"\\xbb":
    sys.exit(2)

def send_pkt(cmd_id, args=(), data=b""):
    cmd = ((cmd_id & 0xff) << 24) | ((len(args) & 0xff) << 16) | (len(data) & 0xffff)
    if not data and not args and cmd < 0x10000000:
        out.write(bytes([(cmd_id & 0x0f) | 0xf0]))
    else:
        out.write(struct.pack("<I" + "I"*len(args), cmd, *args) + data)
    out.flush()

def recv_pkt():
    b0 = inp.read(1)
    if not b0:
        return None
    v = b0[0]
    if v >= 0xf0:
        return (v - 0xf0), [], b""
    rest = inp.read(3)
    cmd = struct.unpack("<I", b0 + rest)[0]
    cmd_id = (cmd >> 24) & 0xff
    argc = (cmd >> 16) & 0xff
    dlen = cmd & 0xffff
    args = list(struct.unpack("<" + "I"*argc, inp.read(4*argc))) if argc else []
    data = inp.read(dlen) if dlen else b""
    return cmd_id, args, data

def call_client(cb_id, args=(), data=b""):
    send_pkt(cb_id, args, data)
    while True:
        r = recv_pkt()
        if r is None:
            sys.exit(0)
        if r[0] == 2:  # AP_CLIENT_DONE
            return r[1], r[2]

job_steps = 0
save_mode = False

while True:
    pkt = recv_pkt()
    if pkt is None:
        break
    cid, args, data = pkt
    if cid == 3:  # SignalExit
        send_pkt(1, (1,))
        break
    elif cid == 5:  # CancelAllJobs
        state["cancelled"] = True
        send_pkt(1, (1,))
    elif cid == 17:  # UpdateAvailableDrives
        call_client(194, (0, 7, 2), b"PIONEER BD\\x00KANGAROO_JACK\\x00H:\\x00")
        send_pkt(1, (1,))
    elif cid == 19:  # OpenCdDisk
        state["open_cd_calls"] += 1
        call_client(192, (0,))  # ENTER_JOB
        call_client(202, (500, 0, 3))  # SET_COLL
        for tid in (0, 1, 2):
            trks = [k for k in state["track_info"] if k[0] == tid]
            call_client(203, (tid, 1000 + tid, 0, len(trks), 1, 9000 + tid, 0))
            for (_, trk) in trks:
                call_client(204, (tid, trk, 2000 + tid * 10 + trk, 0))
        call_client(195, (65536,))
        call_client(196, (65536,))
        call_client(193)  # LEAVE_JOB
        send_pkt(1, (1,))
    elif cid == 4:  # OnIdle
        if save_mode:
            if {str(slow_save)}:
                time.sleep(0.15)
                job_steps += 1
                if job_steps < 50:
                    send_pkt(1, (0,))
                    continue
            dest = Path(state["output_folder"])
            dest.mkdir(parents=True, exist_ok=True)
            for tid, en in sorted(state["enabled"].items()):
                if en:
                    fn = state["info"][tid][27]
                    (dest / fn).write_bytes(b"fake-mkv-" + fn.encode("utf-8"))
            save_mode = False
            call_client(196, (65536,))
            call_client(193)  # LEAVE_JOB
        send_pkt(1, (0,))
    elif cid == 24:  # GetUiItemState
        h = args[0] | (args[1] << 32)
        if h in handle_to_title:
            en = 1 if state["enabled"][handle_to_title[h]] else 0
        else:
            en = 1
        send_pkt(1, (en,))
    elif cid == 25:  # SetUiItemState
        h = args[0] | (args[1] << 32)
        if h in handle_to_title:
            state["enabled"][handle_to_title[h]] = bool(args[2] & 1)
        send_pkt(1, (1,))
    elif cid == 26:  # GetUiItemInfo
        h = args[0] | (args[1] << 32)
        attr = args[2]
        writable = 1 if attr in (2, 27, 38) else 0
        if h == 500:
            val = {{1: "DVD disc", 32: "KANGAROO_JACK", 2: "KANGAROO JACK"}}.get(attr, "")
        elif h in handle_to_title:
            val = state["info"][handle_to_title[h]].get(attr, "")
        elif h in handle_to_track:
            val = state["track_info"][handle_to_track[h]].get(attr, "")
        else:
            val = ""
        if attr == 1 and val.isdigit():
            send_pkt(1, (int(val), 0, writable))
        elif val:
            send_pkt(1, (0, 1, writable), val.encode("utf-8") + b"\\x00")
        else:
            send_pkt(1, (0, 0, writable))
    elif cid == 35:  # SetUiItemInfo
        h = args[0] | (args[1] << 32)
        attr = args[2]
        has_val = args[3]
        val = data.split(b"\\x00", 1)[0].decode("utf-8") if has_val else ""
        if h in handle_to_title:
            state["info"][handle_to_title[h]][attr] = val
        elif h in handle_to_track:
            state["track_info"][handle_to_track[h]][attr] = val
        send_pkt(1, (1,))
    elif cid == 16:  # SetOutputFolder
        state["output_folder"] = data.split(b"\\x00", 1)[0].decode("utf-8")
        send_pkt(1, (1,))
    elif cid == 23:  # SaveAllSelectedTitlesToMkv
        state["save_calls"] += 1
        call_client(192, (0,))  # ENTER_JOB
        save_mode = True
        send_pkt(1, (1,))
    elif cid == 21:  # CloseDisk
        state["close_disk_args"].append(list(args))
        send_pkt(1, (1,))
    else:
        send_pkt(1, (0,))

log_file.write_text(json.dumps({{
    "open_cd_calls": state["open_cd_calls"],
    "save_calls": state["save_calls"],
    "close_disk_args": state["close_disk_args"],
    "output_folder": state["output_folder"],
    "enabled": state["enabled"],
    "title0_fname": state["info"][0][27],
    "title0_name": state["info"][0][2],
    "title2_fname": state["info"][2][27],
    "title2_name": state["info"][2][2],
    "track02_name": state["track_info"][(0, 2)].get(2, ""),
}}), encoding="utf-8")
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        cmd = tmp_path / "fake_guiserver.cmd"
        cmd.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_path}" %*\r\n', encoding="utf-8")
        return cmd
    cmd = tmp_path / "fake_guiserver.sh"
    cmd.write_text(f'#!/bin/sh\n"{sys.executable}" -u "{py_path}" "$@"\n', encoding="utf-8")
    cmd.chmod(0o755)
    return cmd


def test_guiserver_single_scan_and_direct_selective_rip(tmp_path: Path):
    fake_exe = _write_fake_guiserver(tmp_path, slow_save=False)
    dest_dir = tmp_path / "Movies" / "Kangaroo Jack (2003)"
    progress_events: list[dict] = []

    sess = MakeMkvGuiServerSession(str(fake_exe))
    try:
        scan = sess.open_disc_and_scan(
            disc_index=0,
            drive_root="H:\\",
            fingerprint="fp123",
            progress_cb=lambda p: progress_events.append(dict(p)),
        )
        assert scan.volume_name == "KANGAROO JACK"
        assert scan.disc_type == "DVD"
        assert len(scan.titles) == 3
        assert scan.titles[0].role_guess == "main_feature"
        assert scan.titles[0].streams[2].is_commentary is True
        assert sess.is_alive()

        # Now rip ONLY titles [0, 2] directly into dest_dir without rescanning
        files = sess.rip_selected_direct(
            selected_title_ids=[0, 2],
            dest_dir=dest_dir,
            title_configs={
                0: {
                    "target_filename": "Kangaroo Jack (2003).mkv",
                    "container_title": "Kangaroo Jack",
                    "track_edits": [
                        {"track_type": "audio", "type_index": 2, "lang_code": "eng", "name": "Commentary"}
                    ],
                },
                2: {
                    "target_filename": "Behind the Gas.mkv",
                    "container_title": "Behind the Gas",
                    "track_edits": [],
                },
            },
            progress_cb=lambda p: progress_events.append(dict(p)),
        )
    finally:
        sess.close()

    assert sorted(p.name for p in files) == ["Behind the Gas.mkv", "Kangaroo Jack (2003).mkv"]
    assert sorted(p.name for p in dest_dir.glob("*.mkv")) == ["Behind the Gas.mkv", "Kangaroo Jack (2003).mkv"]
    assert not list(dest_dir.glob("_mkvauto_rip_*"))

    ops = json.loads((tmp_path / "guiserver_ops.json").read_text(encoding="utf-8"))
    assert ops["open_cd_calls"] == 1
    assert ops["save_calls"] == 1
    assert ops["close_disk_args"] == [[16]]
    assert ops["output_folder"] == str(dest_dir)
    assert ops["enabled"] == {"0": True, "1": False, "2": True}
    assert ops["title0_fname"] == "Kangaroo Jack (2003).mkv"
    assert ops["title0_name"] == "Kangaroo Jack"
    assert ops["title2_fname"] == "Behind the Gas.mkv"
    assert ops["title2_name"] == "Behind the Gas"
    assert ops["track02_name"] == "Commentary"
    assert any(p.get("mode") == "single_scan_direct" for p in progress_events)


def test_guiserver_cancel_event_aborts_rip(tmp_path: Path):
    fake_exe = _write_fake_guiserver(tmp_path, slow_save=True)
    dest_dir = tmp_path / "CancelDest"
    cancel_ev = threading.Event()
    sess = MakeMkvGuiServerSession(str(fake_exe))
    try:
        sess.open_disc_and_scan(disc_index=0, drive_root="H:\\")
        threading.Timer(0.25, cancel_ev.set).start()
        t0 = time.monotonic()
        with pytest.raises(OperationCancelledError):
            sess.rip_selected_direct(
                selected_title_ids=[0],
                dest_dir=dest_dir,
                cancel_event=cancel_ev,
            )
        assert (time.monotonic() - t0) < 5.0
    finally:
        sess.close()
