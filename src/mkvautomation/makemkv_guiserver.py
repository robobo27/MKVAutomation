"""MakeMKV guiserver binary RPC client (A0001+std) for single-scan, direct selective ripping."""

from __future__ import annotations

import logging
import struct
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from mkvautomation.activity_log import LogCallback
from mkvautomation.dvd_ifo import VtsIfoInfo, parse_video_ts_ifos
from mkvautomation.makemkv import (
    OperationCancelledError,
    _duration_to_sec,
    _group_prefix_from_segment,
    _label_from_flags,
)
from mkvautomation.models import DiscScanResult, DiscStream, DiscTitle
from mkvautomation.subprocess_utils import no_window_kwargs

logger = logging.getLogger(__name__)

# Client -> Server commands (AP_CMD)
AP_NOP = 0
AP_RETURN = 1
AP_CLIENT_DONE = 2
AP_CALL_SIGNAL_EXIT = 3
AP_CALL_ON_IDLE = 4
AP_CALL_CANCEL_ALL_JOBS = 5
AP_CALL_SET_OUTPUT_FOLDER = 16
AP_CALL_UPDATE_DRIVES = 17
AP_CALL_OPEN_CD = 19
AP_CALL_CLOSE_DISK = 21
AP_CALL_SAVE_ALL_SELECTED = 23
AP_CALL_GET_ITEM_STATE = 24
AP_CALL_SET_ITEM_STATE = 25
AP_CALL_GET_ITEM_INFO = 26
AP_CALL_SET_ITEM_INFO = 35

# Server -> Client callbacks (AP_CMD)
AP_BACK_ENTER_JOB = 192
AP_BACK_LEAVE_JOB = 193
AP_BACK_UPDATE_DRIVE = 194
AP_BACK_CUR_BAR = 195
AP_BACK_TOT_BAR = 196
AP_BACK_UPDATE_LAYOUT = 197
AP_BACK_SET_TOTAL_NAME = 198
AP_BACK_CUR_INFO = 199
AP_BACK_MSG = 200
AP_BACK_EXIT = 201
AP_BACK_SET_COLL = 202
AP_BACK_SET_TITLE = 203
AP_BACK_SET_TRACK = 204
AP_BACK_SET_CHAPTER = 205
AP_BACK_DIALOG = 206
AP_BACK_FATAL_ERR = 224
AP_BACK_OOM = 225

# Attribute IDs (AP_ItemAttributeId)
AP_IA_TYPE = 1
AP_IA_NAME = 2
AP_IA_LANG_CODE = 3
AP_IA_LANG_NAME = 4
AP_IA_CODEC_ID = 5
AP_IA_CHAPTER_COUNT = 8
AP_IA_DURATION = 9
AP_IA_DISK_SIZE = 10
AP_IA_DISK_SIZE_BYTES = 11
AP_IA_BITRATE = 13
AP_IA_AUDIO_CHANNELS = 14
AP_IA_SOURCE_FILENAME = 16
AP_IA_STREAM_FLAGS = 22
AP_IA_ORIG_TITLE_ID = 24
AP_IA_OUTPUT_FILENAME = 27
AP_IA_VOLUME_NAME = 32
AP_IA_MKV_FLAGS = 38
AP_IA_COMMENT = 49

AP_DRIVE_STATE_INSERTED = 2
AP_MAX_CDROM_DEVICES = 16
AP_UIMSG_DEBUG = 64

_RESOURCE_STRINGS: dict[int, str] = {
    5091: "Stereo",
    5092: "Surround 5.1",
    6201: "Video",
    6202: "Audio",
    6203: "Subtitles",
    6206: "DVD disc",
    6209: "Blu-ray disc",
    6212: "HD-DVD disc",
    6213: "MKV file",
}


class MakeMkvGuiServerSession:
    """Manages a persistent `makemkvcon64 guiserver A0001+std` process."""

    def __init__(self, makemkvcon_path: str) -> None:
        self.makemkvcon_path = makemkvcon_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._aborted: bool = False
        self.drives: dict[int, tuple[int, int, list[str]]] = {}
        self.collection_handle: int = 0
        self.titles: dict[int, dict[str, Any]] = {}
        self.opened_drive_id: int | None = None
        self.opened_volume: str = ""
        self.opened_fingerprint: str = ""
        self.in_job: bool = False
        self._cur_pct: float = 0.0
        self._tot_pct: float = 0.0
        self._last_msg: str = ""
        self._last_logged_msg: str = ""
        self._messages: list[str] = []

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _read_exact(self, n: int) -> bytes:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise EOFError("MakeMKV guiserver stdout is not open.")
        out = bytearray()
        while len(out) < n:
            chunk = proc.stdout.read(n - len(out))
            if not chunk:
                raise EOFError("MakeMKV guiserver pipe closed unexpectedly.")
            out.extend(chunk)
        return bytes(out)

    def _write_all(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise EOFError("MakeMKV guiserver stdin is not open.")
        proc.stdin.write(data)
        proc.stdin.flush()

    def start(self) -> None:
        if self.is_alive():
            return
        self._aborted = False
        self.drives.clear()
        self.titles.clear()
        self.collection_handle = 0
        self.opened_drive_id = None
        self.opened_volume = ""
        self.opened_fingerprint = ""
        self.in_job = False
        self._cur_pct = 0.0
        self._tot_pct = 0.0
        self._last_msg = ""
        self._last_logged_msg = ""
        self._messages = []

        self._proc = subprocess.Popen(
            [self.makemkvcon_path, "guiserver", "A0001+std"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **no_window_kwargs(),
        )
        # Handshake: read until '$', then wait for sync byte 0xaa and reply 0xbb
        hdr = bytearray()
        while True:
            b = self._read_exact(1)
            hdr.extend(b)
            if b == b"$":
                break
            if len(hdr) > 512:
                raise RuntimeError(f"Unexpected guiserver handshake header: {bytes(hdr)!r}")
        while self._read_exact(1) != b"\xaa":
            pass
        self._write_all(b"\xbb")

    def _send_cmd(self, cmd_id: int, args: tuple[int, ...] | list[int] = (), data: bytes = b"") -> None:
        argc = len(args)
        dlen = len(data)
        cmd = ((cmd_id & 0xFF) << 24) | ((argc & 0xFF) << 16) | (dlen & 0xFFFF)
        if dlen == 0 and argc == 0 and cmd < 0x10000000:
            self._write_all(bytes([(cmd_id & 0x0F) | 0xF0]))
            return
        pkt = struct.pack("<I" + "I" * argc, cmd, *(int(a) & 0xFFFFFFFF for a in args)) + data
        self._write_all(pkt)

    def _recv_cmd(self) -> tuple[int, list[int], bytes]:
        b0 = self._read_exact(1)[0]
        if b0 >= 0xF0:
            return (b0 - 0xF0), [], b""
        rest = self._read_exact(3)
        cmd = struct.unpack("<I", bytes([b0]) + rest)[0]
        cmd_id = (cmd >> 24) & 0xFF
        argc = (cmd >> 16) & 0xFF
        dlen = cmd & 0xFFFF
        args = list(struct.unpack("<" + "I" * argc, self._read_exact(4 * argc))) if argc else []
        data = self._read_exact(dlen) if dlen else b""
        return cmd_id, args, data

    def _exec_cmd(
        self,
        cmd_id: int,
        args: tuple[int, ...] | list[int] = (),
        data: bytes = b"",
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        log_cb: LogCallback | None = None,
        log_stage: str = "disc",
        started: float = 0.0,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[int], bytes]:
        if self._aborted or (cancel_event is not None and cancel_event.is_set()):
            self.abort()
            raise OperationCancelledError(
                "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
            )
        try:
            self._send_cmd(cmd_id, args, data)
        except (EOFError, OSError):
            if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                raise OperationCancelledError(
                    "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
                ) from None
            raise
        while True:
            if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                self.abort()
                raise OperationCancelledError(
                    "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
                )
            try:
                r_id, r_args, r_data = self._recv_cmd()
            except (EOFError, OSError, ValueError):
                if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                    raise OperationCancelledError(
                        "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
                    ) from None
                raise
            if r_id == AP_RETURN:
                return r_args, r_data
            if r_id in (AP_BACK_EXIT, AP_BACK_FATAL_ERR, AP_BACK_OOM):
                raise RuntimeError(f"MakeMKV guiserver exited unexpectedly (cmd={r_id}).")

            resp_args: tuple[int, ...] = ()
            resp_data = b""

            if r_id == AP_BACK_ENTER_JOB:
                self.in_job = True
            elif r_id == AP_BACK_LEAVE_JOB:
                self.in_job = False
            elif r_id == AP_BACK_UPDATE_DRIVE and len(r_args) >= 3:
                idx, flags, st = r_args[0], r_args[1], r_args[2]
                parts = [p.decode("utf-8", errors="replace") for p in r_data.split(b"\x00")]
                self.drives[idx] = (st, flags, parts[:3])
            elif r_id == AP_BACK_CUR_BAR and r_args:
                self._cur_pct = round(min(100.0, r_args[0] * 100.0 / 65536.0), 1)
                if progress_cb:
                    progress_cb(
                        {
                            "current_pct": self._cur_pct,
                            "total_pct": self._tot_pct,
                            "pct": self._tot_pct or self._cur_pct,
                            "message": self._last_msg,
                            "elapsed_sec": int(time.monotonic() - started) if started else 0,
                        }
                    )
            elif r_id == AP_BACK_TOT_BAR and r_args:
                self._tot_pct = round(min(100.0, r_args[0] * 100.0 / 65536.0), 1)
                if progress_cb:
                    progress_cb(
                        {
                            "current_pct": self._cur_pct,
                            "total_pct": self._tot_pct,
                            "pct": self._tot_pct,
                            "message": self._last_msg,
                            "elapsed_sec": int(time.monotonic() - started) if started else 0,
                        }
                    )
            elif r_id == AP_BACK_CUR_INFO:
                msg = r_data.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                if msg and r_args and r_args[0] in (0, 1):
                    # Keep informative stage text (drive / file) without noisy numeric counters
                    if not msg.isdigit() and msg != self._last_msg:
                        self._last_msg = msg
                        if progress_cb:
                            progress_cb(
                                {
                                    "current_pct": self._cur_pct,
                                    "total_pct": self._tot_pct,
                                    "pct": self._tot_pct or self._cur_pct,
                                    "message": self._last_msg,
                                    "elapsed_sec": int(time.monotonic() - started) if started else 0,
                                }
                            )
            elif r_id == AP_BACK_MSG:
                flags = r_args[1] if len(r_args) > 1 else 0
                msg = r_data.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                if msg and not (flags & AP_UIMSG_DEBUG):
                    self._messages.append(msg)
                    self._last_msg = msg
                    if progress_cb:
                        progress_cb(
                            {
                                "current_pct": self._cur_pct,
                                "total_pct": self._tot_pct,
                                "pct": self._tot_pct or self._cur_pct,
                                "message": msg,
                                "elapsed_sec": int(time.monotonic() - started) if started else 0,
                            }
                        )
                    if log_cb and msg != self._last_logged_msg:
                        self._last_logged_msg = msg
                        log_cb(f"MakeMKV: {msg}", f"code={r_args[0] if r_args else 0}", "info", log_stage)
                resp_args = (0,)
            elif r_id == AP_BACK_DIALOG:
                resp_args = (0,)
                resp_data = b"\x00"
            elif r_id == AP_BACK_SET_COLL and len(r_args) >= 2:
                self.collection_handle = r_args[0] | (r_args[1] << 32)
                self.titles.clear()
            elif r_id == AP_BACK_SET_TITLE and len(r_args) >= 5:
                tid = r_args[0]
                handle = r_args[1] | (r_args[2] << 32)
                self.titles[tid] = {
                    "handle": handle,
                    "track_count": r_args[3],
                    "chapter_count": r_args[4],
                    "tracks": {},
                }
            elif r_id == AP_BACK_SET_TRACK and len(r_args) >= 4:
                tid = r_args[0]
                trkid = r_args[1]
                handle = r_args[2] | (r_args[3] << 32)
                if tid in self.titles:
                    self.titles[tid]["tracks"][trkid] = handle

            self._send_cmd(AP_CLIENT_DONE, resp_args, resp_data)

    def _wait_job(
        self,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        log_cb: LogCallback | None = None,
        log_stage: str = "disc",
        started: float = 0.0,
    ) -> None:
        while self.in_job:
            if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                self.abort()
                raise OperationCancelledError(
                    "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
                )
            if cancel_event is not None:
                if cancel_event.wait(timeout=0.05):
                    self.abort()
                    raise OperationCancelledError(
                        "Disc rip stopped by user." if log_stage == "rip" else "Disc scan stopped by user."
                    )
            else:
                time.sleep(0.05)
            self._exec_cmd(
                AP_CALL_ON_IDLE,
                progress_cb=progress_cb,
                log_cb=log_cb,
                log_stage=log_stage,
                started=started,
                cancel_event=cancel_event,
            )

    def get_item_state(self, handle: int) -> int:
        lo, hi = handle & 0xFFFFFFFF, (handle >> 32) & 0xFFFFFFFF
        args, _ = self._exec_cmd(AP_CALL_GET_ITEM_STATE, (lo, hi))
        return int(args[0]) if args else 0

    def set_item_enabled(self, handle: int, enabled: bool) -> None:
        cur = self.get_item_state(handle)
        if bool(cur & 0x01) == bool(enabled):
            return
        new_flags = ((cur | 0x80) | 0x01) if enabled else ((cur | 0x80) & ~0x01)
        lo, hi = handle & 0xFFFFFFFF, (handle >> 32) & 0xFFFFFFFF
        self._exec_cmd(AP_CALL_SET_ITEM_STATE, (lo, hi, new_flags))

    def get_item_info(self, handle: int, attr_id: int) -> tuple[str, bool]:
        lo, hi = handle & 0xFFFFFFFF, (handle >> 32) & 0xFFFFFFFF
        args, data = self._exec_cmd(AP_CALL_GET_ITEM_INFO, (lo, hi, attr_id))
        if not args:
            return "", False
        writable = bool(args[2]) if len(args) > 2 else False
        code = int(args[0])
        if code != 0:
            return _RESOURCE_STRINGS.get(code, f"#{code}"), writable
        if len(args) > 1 and args[1] != 0:
            val = data.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            return val, writable
        return "", writable

    def set_item_info(self, handle: int, attr_id: int, value: str) -> int:
        lo, hi = handle & 0xFFFFFFFF, (handle >> 32) & 0xFFFFFFFF
        if not value:
            args, _ = self._exec_cmd(AP_CALL_SET_ITEM_INFO, (lo, hi, attr_id, 0), b"")
        else:
            raw = value.encode("utf-8") + b"\x00"
            args, _ = self._exec_cmd(AP_CALL_SET_ITEM_INFO, (lo, hi, attr_id, 1), raw)
        return int(args[0]) if args else 0

    def open_disc_and_scan(
        self,
        disc_index: int = 0,
        drive_root: str = "",
        fingerprint: str = "",
        log_cb: LogCallback | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DiscScanResult:
        """Start guiserver, scan the optical disc once, and keep the session open for direct ripping."""
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Disc scan stopped by user.")

            self.close_unlocked()
            try:
                self.start()
            except (EOFError, OSError):
                if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                    raise OperationCancelledError("Disc scan stopped by user.") from None
                raise
            started = time.monotonic()

            if log_cb:
                log_cb(
                    f"Scanning optical disc in {drive_root or f'disc:{disc_index}'} with MakeMKV (single-session mode)...",
                    f"guiserver A0001+std drive_root={drive_root!r}",
                    "info",
                    "disc",
                )

            self._exec_cmd(
                AP_CALL_UPDATE_DRIVES,
                (0,),
                log_cb=log_cb,
                log_stage="disc",
                started=started,
                cancel_event=cancel_event,
            )
            for _ in range(60):
                if cancel_event is not None and cancel_event.is_set():
                    self.abort()
                    raise OperationCancelledError("Disc scan stopped by user.")
                if any(v[0] == AP_DRIVE_STATE_INSERTED for v in self.drives.values()):
                    break
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.1):
                        self.abort()
                        raise OperationCancelledError("Disc scan stopped by user.")
                else:
                    time.sleep(0.1)
                self._exec_cmd(
                    AP_CALL_ON_IDLE,
                    log_cb=log_cb,
                    log_stage="disc",
                    started=started,
                    cancel_event=cancel_event,
                )

            target_letter = drive_root.strip().rstrip("\\/").upper()
            dvd_id: int | None = None
            for idx, (st, _fl, parts) in sorted(self.drives.items()):
                if st != AP_DRIVE_STATE_INSERTED:
                    continue
                drv_dev = (parts[2] if len(parts) > 2 else "").strip().rstrip("\\/").upper()
                if target_letter and drv_dev == target_letter:
                    dvd_id = idx
                    break
            if dvd_id is None:
                inserted = [idx for idx, (st, _, _) in sorted(self.drives.items()) if st == AP_DRIVE_STATE_INSERTED]
                if inserted:
                    dvd_id = inserted[disc_index] if disc_index < len(inserted) else inserted[0]
            if dvd_id is None:
                self._kill_proc()
                raise RuntimeError(f"No loaded optical drive detected by MakeMKV ({drive_root or f'disc:{disc_index}'}).")

            self.opened_drive_id = dvd_id
            drv_parts = self.drives[dvd_id][2]
            self.opened_volume = drv_parts[1] if len(drv_parts) > 1 else ""
            if not drive_root and len(drv_parts) > 2 and drv_parts[2]:
                dl = drv_parts[2].rstrip("\\/")
                drive_root = f"{dl}\\" if len(dl) == 2 and dl[1] == ":" else drv_parts[2]

            ok_args, _ = self._exec_cmd(
                AP_CALL_OPEN_CD,
                (dvd_id, 0),
                progress_cb=progress_cb,
                log_cb=log_cb,
                log_stage="disc",
                started=started,
                cancel_event=cancel_event,
            )
            if not ok_args or ok_args[0] == 0:
                self._kill_proc()
                raise RuntimeError("MakeMKV failed to open optical disc.")

            self._wait_job(
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                log_cb=log_cb,
                log_stage="disc",
                started=started,
            )

            ifo_map: dict[int, VtsIfoInfo] | None = None
            if drive_root:
                vts_dir = Path(drive_root) / "VIDEO_TS"
                if vts_dir.is_dir():
                    ifo_map = parse_video_ts_ifos(vts_dir)
                    if log_cb:
                        log_cb(
                            f"Read DVD IFO metadata across {len(ifo_map)} titleset(s) for commentary & forced-subtitle flags.",
                            f"ifo_vts={sorted(ifo_map.keys())}",
                            "info",
                            "disc",
                        )

            coll_type, _ = self.get_item_info(self.collection_handle, AP_IA_TYPE) if self.collection_handle else ("", False)
            coll_vol, _ = self.get_item_info(self.collection_handle, AP_IA_VOLUME_NAME) if self.collection_handle else ("", False)
            coll_name, _ = self.get_item_info(self.collection_handle, AP_IA_NAME) if self.collection_handle else ("", False)

            titles_out: list[DiscTitle] = []
            for tid in sorted(self.titles.keys()):
                if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                    self.abort()
                    raise OperationCancelledError("Disc scan stopped by user.")
                tdata = self.titles[tid]
                th = tdata["handle"]
                dur_str, _ = self.get_item_info(th, AP_IA_DURATION)
                dur_sec = _duration_to_sec(dur_str)
                ch_str, _ = self.get_item_info(th, AP_IA_CHAPTER_COUNT)
                chapters = int(ch_str) if ch_str.isdigit() else int(tdata.get("chapter_count") or 0)
                size_str, _ = self.get_item_info(th, AP_IA_DISK_SIZE)
                size_b_str, _ = self.get_item_info(th, AP_IA_DISK_SIZE_BYTES)
                size_bytes = int(size_b_str) if size_b_str.isdigit() else 0
                out_name, _ = self.get_item_info(th, AP_IA_OUTPUT_FILENAME)
                if not out_name:
                    out_name = f"title_t{tid:02d}.mkv"
                source_name, _ = self.get_item_info(th, AP_IA_SOURCE_FILENAME)
                seg_id, _ = self.get_item_info(th, AP_IA_COMMENT)
                vts_str, _ = self.get_item_info(th, AP_IA_ORIG_TITLE_ID)
                vts_num = int(vts_str) if vts_str.isdigit() else None

                ifo = ifo_map.get(vts_num) if (ifo_map and vts_num is not None) else None
                audio_ordinal = 0
                sub_ordinal = 0
                streams: list[DiscStream] = []

                for trkid in sorted(tdata["tracks"].keys()):
                    trh = tdata["tracks"][trkid]
                    stype_raw, _ = self.get_item_info(trh, AP_IA_TYPE)
                    codec, _ = self.get_item_info(trh, AP_IA_CODEC_ID)
                    stype_low = stype_raw.lower()
                    if "video" in stype_low or codec.startswith("V_"):
                        stype = "video"
                    elif "audio" in stype_low or codec.startswith("A_"):
                        stype = "audio"
                    elif "subtitle" in stype_low or codec.startswith("S_"):
                        stype = "subtitles"
                    else:
                        stype = "unknown"

                    tname, _ = self.get_item_info(trh, AP_IA_NAME)
                    lang_code, _ = self.get_item_info(trh, AP_IA_LANG_CODE)
                    lang_name, _ = self.get_item_info(trh, AP_IA_LANG_NAME)
                    ch_cnt_s, _ = self.get_item_info(trh, AP_IA_AUDIO_CHANNELS)
                    channels = int(ch_cnt_s) if ch_cnt_s.isdigit() else None
                    bitrate, _ = self.get_item_info(trh, AP_IA_BITRATE)
                    flags_s, _ = self.get_item_info(trh, AP_IA_STREAM_FLAGS)
                    flags = int(flags_s) if flags_s.isdigit() else 0
                    mkv_flags, _ = self.get_item_info(trh, AP_IA_MKV_FLAGS)

                    ifo_ext: int | None = None
                    ifo_ext_label = ""
                    if ifo is not None:
                        if stype == "audio":
                            if audio_ordinal < len(ifo.audio_streams):
                                ifo_ext = ifo.audio_streams[audio_ordinal].ext
                                ifo_ext_label = ifo.audio_streams[audio_ordinal].ext_label
                            audio_ordinal += 1
                        elif stype == "subtitles":
                            if sub_ordinal < len(ifo.subtitle_streams):
                                ifo_ext = ifo.subtitle_streams[sub_ordinal].ext
                                ifo_ext_label = ifo.subtitle_streams[sub_ordinal].ext_label
                            sub_ordinal += 1

                    is_commentary = bool((flags & 1) or (flags & 2) or ifo_ext in (3, 4))
                    is_vi = bool((flags & 4) or ifo_ext == 2)
                    is_forced = bool((flags & 4096) or ifo_ext == 9 or "forced" in tname.lower())

                    ds = DiscStream(
                        stream_id=trkid,
                        stream_type=stype,  # type: ignore[arg-type]
                        name=tname,
                        lang_code=lang_code,
                        lang_name=lang_name,
                        codec=codec,
                        channels=channels,
                        bitrate=bitrate,
                        stream_flags=flags,
                        ifo_ext=ifo_ext,
                        ifo_ext_label=ifo_ext_label,
                        is_default=("d" in mkv_flags.lower()),
                        is_commentary=is_commentary,
                        is_visual_impaired=is_vi,
                        is_forced=is_forced,
                    )
                    ds.suggested_label = _label_from_flags(ds)
                    streams.append(ds)

                titles_out.append(
                    DiscTitle(
                        title_id=tid,
                        duration_str=dur_str,
                        duration_sec=dur_sec,
                        chapters=chapters,
                        size_str=size_str,
                        size_bytes=size_bytes,
                        output_filename=out_name,
                        source_filename=source_name.strip(),
                        segment_id=seg_id,
                        group_prefix=_group_prefix_from_segment(seg_id, out_name),
                        vts_number=vts_num,
                        streams=streams,
                    )
                )

            if titles_out:
                max_dur = max(t.duration_sec for t in titles_out)
                main_assigned = False
                for t in titles_out:
                    if not main_assigned and t.duration_sec == max_dur and max_dur > 0:
                        t.role_guess = "main_feature"
                        main_assigned = True
                    elif t.duration_sec < 120:
                        t.role_guess = "short"
                    else:
                        has_subs = any(s.stream_type == "subtitles" for s in t.streams)
                        if not has_subs and 60 <= t.duration_sec <= 360:
                            t.role_guess = "trailer"
                        else:
                            t.role_guess = "extra"

            disc_type = "Unknown"
            low_type = coll_type.lower()
            if "dvd" in low_type:
                disc_type = "DVD"
            elif "blu" in low_type or "bd" in low_type:
                disc_type = "Blu-ray"
            elif (Path(drive_root) / "BDMV").is_dir() if drive_root else False:
                disc_type = "Blu-ray"
            elif (Path(drive_root) / "VIDEO_TS").is_dir() if drive_root else False:
                disc_type = "DVD"

            volume_name = coll_name or coll_vol or self.opened_volume or ""
            self.opened_volume = volume_name
            self.opened_fingerprint = fingerprint

            if log_cb:
                log_cb(
                    f"Disc scan complete: found {len(titles_out)} titles on '{volume_name}' ({disc_type}). Keeping session open for direct rip.",
                    f"disc_type={disc_type} volume={volume_name!r} titles={len(titles_out)}",
                    "success",
                    "disc",
                )

            return DiscScanResult(
                disc_index=disc_index,
                disc_type=disc_type,
                volume_name=volume_name,
                drive_root=drive_root,
                titles=titles_out,
                messages=list(self._messages),
                scanned_at=datetime.now(timezone.utc).isoformat(),
            )

    def rip_selected_direct(
        self,
        selected_title_ids: list[int],
        dest_dir: str | Path,
        title_configs: dict[int, dict[str, Any]] | None = None,
        use_forced_profile: bool = True,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        log_cb: LogCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[Path]:
        """Enable ONLY selected titles, set their output names & titles, and rip straight to dest_dir."""
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Disc rip stopped by user.")
            if not self.is_alive() or not self.titles:
                raise RuntimeError("MakeMKV guiserver session has no opened disc.")

            dest = Path(dest_dir)
            dest.mkdir(parents=True, exist_ok=True)
            before_files = {p.name.lower(): p for p in dest.glob("*.mkv")}

            selected_set = {int(t) for t in selected_title_ids} if selected_title_ids else set(self.titles.keys())
            cfgs = title_configs or {}
            expected_names: list[str] = []

            for tid in sorted(self.titles.keys()):
                if self._aborted or (cancel_event is not None and cancel_event.is_set()):
                    self.abort()
                    raise OperationCancelledError("Disc rip stopped by user.")
                tdata = self.titles[tid]
                th = tdata["handle"]
                is_sel = tid in selected_set
                self.set_item_enabled(th, is_sel)
                if not is_sel:
                    continue

                cfg = cfgs.get(tid, {})
                target_fname = str(cfg.get("target_filename") or "").strip()
                if target_fname:
                    self.set_item_info(th, AP_IA_OUTPUT_FILENAME, target_fname)
                    expected_names.append(target_fname)
                else:
                    cur_fn, _ = self.get_item_info(th, AP_IA_OUTPUT_FILENAME)
                    if cur_fn:
                        expected_names.append(cur_fn)

                container_title = str(cfg.get("container_title") or "").strip()
                if container_title:
                    self.set_item_info(th, AP_IA_NAME, container_title)

                track_edits = list(cfg.get("track_edits") or [])
                if track_edits:
                    self._apply_pre_rip_track_edits(tdata, track_edits)

            if log_cb:
                log_cb(
                    f"Ripping {len(selected_set)} selected title(s) directly into '{dest}' without rescanning...",
                    f"selected_ids={sorted(selected_set)} expected={expected_names}",
                    "info",
                    "rip",
                )

            started = time.monotonic()
            self._cur_pct = 0.0
            self._tot_pct = 0.0

            def _wrapped_progress(p: dict[str, Any]) -> None:
                if progress_cb:
                    progress_cb(
                        {
                            "stage": "ripping",
                            "substep": 1,
                            "substeps": 3,
                            "mode": "single_scan_direct",
                            "step": 1,
                            "steps": 1,
                            "current_pct": p.get("current_pct", 0.0),
                            "total_pct": p.get("total_pct", p.get("pct", 0.0)),
                            "message": p.get("message") or "Ripping selected titles directly...",
                            "elapsed_sec": int(time.monotonic() - started),
                        }
                    )

            _wrapped_progress({"current_pct": 0.0, "total_pct": 0.0, "message": "Starting direct rip..."})

            out_raw = str(dest).encode("utf-8") + b"\x00"
            self._exec_cmd(
                AP_CALL_SET_OUTPUT_FOLDER,
                (),
                out_raw,
                progress_cb=_wrapped_progress,
                log_cb=log_cb,
                log_stage="rip",
                started=started,
                cancel_event=cancel_event,
            )
            save_args, _ = self._exec_cmd(
                AP_CALL_SAVE_ALL_SELECTED,
                (),
                b"",
                progress_cb=_wrapped_progress,
                log_cb=log_cb,
                log_stage="rip",
                started=started,
                cancel_event=cancel_event,
            )
            if not save_args or save_args[0] == 0:
                raise RuntimeError("MakeMKV rejected SaveAllSelectedTitlesToMkv.")

            self._wait_job(
                cancel_event=cancel_event,
                progress_cb=_wrapped_progress,
                log_cb=log_cb,
                log_stage="rip",
                started=started,
            )

            created_or_expected: list[Path] = []
            seen_paths: set[str] = set()
            for fname in expected_names:
                p = dest / fname
                if p.is_file() and str(p).lower() not in seen_paths:
                    created_or_expected.append(p)
                    seen_paths.add(str(p).lower())
            for p in sorted(dest.glob("*.mkv")):
                if p.name.lower() not in before_files and str(p).lower() not in seen_paths:
                    created_or_expected.append(p)
                    seen_paths.add(str(p).lower())

            if log_cb:
                log_cb(
                    f"Direct single-scan rip complete: {len(created_or_expected)} MKV file(s) written to '{dest}'.",
                    f"files={[p.name for p in created_or_expected]}",
                    "success",
                    "rip",
                )
            return created_or_expected

    def _apply_pre_rip_track_edits(self, tdata: dict[str, Any], track_edits: list[dict[str, Any]]) -> None:
        """Apply track name / forced / default edits before ripping when matching stream handles exist."""
        typed_handles: list[tuple[str, int, str, int]] = []
        a_idx = 0
        s_idx = 0
        for trkid in sorted(tdata["tracks"].keys()):
            trh = tdata["tracks"][trkid]
            stype_raw, _ = self.get_item_info(trh, AP_IA_TYPE)
            codec, _ = self.get_item_info(trh, AP_IA_CODEC_ID)
            lang_code, _ = self.get_item_info(trh, AP_IA_LANG_CODE)
            low = stype_raw.lower()
            if "audio" in low or codec.startswith("A_"):
                a_idx += 1
                typed_handles.append(("audio", a_idx, lang_code.lower(), trh))
            elif "subtitle" in low or codec.startswith("S_"):
                s_idx += 1
                typed_handles.append(("subtitles", s_idx, lang_code.lower(), trh))

        for edit in track_edits:
            ttype = str(edit.get("track_type") or "").strip().lower()
            tindex = edit.get("type_index")
            lang_code = str(edit.get("lang_code") or "").strip().lower()
            trh_match: int | None = None
            if tindex is not None:
                trh_match = next(
                    (h for ty, ti, _lg, h in typed_handles if ty == ttype and ti == int(tindex)),
                    None,
                )
            if trh_match is None and lang_code:
                trh_match = next(
                    (h for ty, _ti, lg, h in typed_handles if ty == ttype and lg == lang_code),
                    None,
                )
            if trh_match is None:
                continue

            self.set_item_enabled(trh_match, True)
            if edit.get("name") is not None:
                self.set_item_info(trh_match, AP_IA_NAME, str(edit["name"]))
            cur_flags, writable = self.get_item_info(trh_match, AP_IA_MKV_FLAGS)
            if writable:
                parts = {c for c in cur_flags.lower() if c.isalpha()}
                if edit.get("flag_default") is True:
                    parts.add("d")
                elif edit.get("flag_default") is False:
                    parts.discard("d")
                if edit.get("flag_forced") is True:
                    parts.add("f")
                elif edit.get("flag_forced") is False:
                    parts.discard("f")
                self.set_item_info(trh_match, AP_IA_MKV_FLAGS, "".join(sorted(parts)))

    def abort(self) -> None:
        """Lock-free immediate termination so a blocked scan/rip RPC unblocks in milliseconds."""
        self._aborted = True
        self.in_job = False
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.pid and hasattr(subprocess, "CREATE_NO_WINDOW"):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    **no_window_kwargs(),
                )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def _kill_proc(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        self._proc = None

    def close_unlocked(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if not self._aborted and proc.poll() is None:
                guard = threading.Timer(1.5, self.abort)
                guard.daemon = True
                guard.start()
                try:
                    # EjectId = AP_MaxCdromDevices (16) closes disc without ejecting drive 0
                    self._exec_cmd(AP_CALL_CLOSE_DISK, (AP_MAX_CDROM_DEVICES,))
                except Exception:
                    pass
                try:
                    if not self._aborted and proc.poll() is None:
                        self._send_cmd(AP_CALL_SIGNAL_EXIT)
                        proc.wait(timeout=0.8)
                except Exception:
                    pass
                finally:
                    guard.cancel()
        finally:
            self._kill_proc()
            self._aborted = False
            self.drives.clear()
            self.titles.clear()
            self.collection_handle = 0
            self.opened_drive_id = None
            self.opened_volume = ""
            self.opened_fingerprint = ""
            self.in_job = False

    def close(self) -> None:
        with self._lock:
            self.close_unlocked()
