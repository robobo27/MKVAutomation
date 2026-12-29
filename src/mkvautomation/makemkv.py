"""MakeMKV CLI (-r robot mode) parser, scanner, and extractor."""

from __future__ import annotations

import csv
import io
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from mkvautomation.activity_log import LogCallback
from mkvautomation.config import get_bundle_dir
from mkvautomation.dvd_ifo import VtsIfoInfo, parse_video_ts_ifos
from mkvautomation.models import DiscScanResult, DiscStream, DiscTitle
from mkvautomation.subprocess_utils import no_window_kwargs

DEFAULT_PROFILE_PATH = get_bundle_dir() / "profiles" / "forced_subs.mmcp.xml"
DEFAULT_SCAN_TIMEOUT_SEC = 600
DEFAULT_SCAN_MAX_RUNTIME_SEC = 10800


class OperationCancelledError(RuntimeError):
    """Raised when the user stops an active MakeMKV or DVD crawl operation."""


def _parse_csv_fields(rest: str) -> list[str]:
    reader = csv.reader(io.StringIO(rest))
    return next(reader, [])


def _duration_to_sec(duration_str: str) -> int:
    parts = [p.strip() for p in duration_str.split(":") if p.strip().isdigit()]
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    return 0


def _group_prefix_from_segment(segment_id: str, filename: str) -> str:
    candidate = segment_id or filename
    m = re.match(r"^([A-Za-z]+)\d*", candidate)
    if m:
        return m.group(1).upper()
    return ""


def _label_from_flags(stream: DiscStream) -> str:
    if stream.stream_type == "audio":
        if (stream.stream_flags & 1) or stream.ifo_ext == 3:
            return "Director Commentary"
        if (stream.stream_flags & 2) or stream.ifo_ext == 4:
            return "Alternate Commentary"
        if (stream.stream_flags & 4) or stream.ifo_ext == 2:
            return "Audio Description"
        return stream.name or ""
    if stream.stream_type == "subtitles":
        if stream.ifo_ext == 9 or stream.is_forced:
            return "Forced"
        if (stream.stream_flags & 1) or stream.ifo_ext in (13, 14, 15):
            return "Commentary Subtitles"
        if stream.ifo_ext in (5, 6, 7):
            return "SDH / Closed Captions"
    return stream.name or ""


def parse_makemkv_robot_output(
    text: str,
    disc_index: int = 0,
    drive_root: str = "",
    ifo_map: dict[int, VtsIfoInfo] | None = None,
) -> DiscScanResult:
    """Parse MakeMKV `-r` robot output into a structured DiscScanResult."""
    cinfo: dict[int, str] = {}
    tinfo: dict[int, dict[int, str]] = {}
    sinfo: dict[int, dict[int, dict[int, str]]] = {}
    messages: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if ":" not in line:
            continue
        prefix, rest = line.split(":", 1)
        fields = _parse_csv_fields(rest)
        if prefix == "CINFO" and len(fields) >= 3:
            try:
                cinfo[int(fields[0])] = fields[2]
            except ValueError:
                pass
        elif prefix == "TINFO" and len(fields) >= 4:
            try:
                tid = int(fields[0])
                attr = int(fields[1])
                tinfo.setdefault(tid, {})[attr] = fields[3]
            except ValueError:
                pass
        elif prefix == "SINFO" and len(fields) >= 5:
            try:
                tid = int(fields[0])
                sid = int(fields[1])
                attr = int(fields[2])
                sinfo.setdefault(tid, {}).setdefault(sid, {})[attr] = fields[4]
            except ValueError:
                pass
        elif prefix == "MSG" and len(fields) >= 4:
            messages.append(fields[3])

    titles: list[DiscTitle] = []
    for tid in sorted(tinfo.keys()):
        ta = tinfo[tid]
        duration_str = ta.get(9, "")
        duration_sec = _duration_to_sec(duration_str)
        chapters = int(ta[8]) if ta.get(8, "").isdigit() else 0
        size_bytes = int(ta[11]) if ta.get(11, "").isdigit() else 0
        seg_id = ta.get(49, "")
        source_name = ta.get(16, "").strip()
        out_name = ta.get(27, f"title_t{tid:02d}.mkv")
        vts_num = int(ta[24]) if ta.get(24, "").isdigit() else None

        streams_dict = sinfo.get(tid, {})
        streams: list[DiscStream] = []
        audio_ordinal = 0
        sub_ordinal = 0
        ifo = ifo_map.get(vts_num) if (ifo_map and vts_num is not None) else None

        for sid in sorted(streams_dict.keys()):
            sa = streams_dict[sid]
            stype_raw = sa.get(1, "").lower()
            if "video" in stype_raw:
                stype = "video"
            elif "audio" in stype_raw:
                stype = "audio"
            elif "subtitle" in stype_raw:
                stype = "subtitles"
            else:
                stype = "unknown"

            flags = int(sa[22]) if sa.get(22, "").isdigit() else 0
            channels = int(sa[14]) if sa.get(14, "").isdigit() else None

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
            is_forced = bool(ifo_ext == 9 or "forced" in sa.get(2, "").lower())

            ds = DiscStream(
                stream_id=sid,
                stream_type=stype,  # type: ignore[arg-type]
                name=sa.get(2, ""),
                lang_code=sa.get(3, ""),
                lang_name=sa.get(4, ""),
                codec=sa.get(5, ""),
                channels=channels,
                bitrate=sa.get(13, ""),
                stream_flags=flags,
                ifo_ext=ifo_ext,
                ifo_ext_label=ifo_ext_label,
                is_default=(sa.get(38, "") == "d"),
                is_commentary=is_commentary,
                is_visual_impaired=is_vi,
                is_forced=is_forced,
            )
            ds.suggested_label = _label_from_flags(ds)
            streams.append(ds)

        titles.append(
            DiscTitle(
                title_id=tid,
                duration_str=duration_str,
                duration_sec=duration_sec,
                chapters=chapters,
                size_str=ta.get(10, ""),
                size_bytes=size_bytes,
                output_filename=out_name,
                source_filename=source_name,
                segment_id=seg_id,
                group_prefix=_group_prefix_from_segment(seg_id, out_name),
                vts_number=vts_num,
                streams=streams,
            )
        )

    # Classify title roles (longest -> main_feature)
    if titles:
        max_dur = max(t.duration_sec for t in titles)
        main_assigned = False
        for t in titles:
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

    disc_type_raw = cinfo.get(1, "")
    if "dvd" in disc_type_raw.lower():
        disc_type = "DVD"
    elif "blu" in disc_type_raw.lower() or "bd" in disc_type_raw.lower():
        disc_type = "Blu-ray"
    else:
        disc_type = disc_type_raw or "Unknown"

    volume_name = cinfo.get(2, "") or cinfo.get(30, "") or cinfo.get(32, "")
    return DiscScanResult(
        disc_index=disc_index,
        disc_type=disc_type,
        volume_name=volume_name,
        drive_root=drive_root,
        titles=titles,
        messages=messages,
        scanned_at=datetime.now(timezone.utc).isoformat(),
    )


def _pump_stdout_lines(stream: io.TextIOBase, out_q: queue.Queue[str | None]) -> None:
    try:
        for line in stream:
            out_q.put(line)
    finally:
        out_q.put(None)


def _kill_process(proc: subprocess.Popen[str]) -> None:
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
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass


def scan_disc(
    makemkvcon_path: str,
    disc_index: int = 0,
    drive_root: str = "",
    timeout_sec: int = DEFAULT_SCAN_TIMEOUT_SEC,
    log_cb: LogCallback | None = None,
    progress_cb: Callable[[dict], None] | None = None,
    max_total_sec: int = DEFAULT_SCAN_MAX_RUNTIME_SEC,
    cancel_event: threading.Event | None = None,
) -> DiscScanResult:
    """Run makemkvcon64 -r info disc:<idx> with activity-based idle timeout, live progress, and cancel support."""
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("Disc scan stopped by user.")

    cmd = [makemkvcon_path, "-r", "--progress=-same", "--cache=1", "info", f"disc:{disc_index}"]
    if log_cb:
        log_cb(
            f"Scanning optical disc in {drive_root or f'disc:{disc_index}'} with MakeMKV (idle timeout {timeout_sec}s, max {max_total_sec // 60}m)...",
            f"cmd={cmd}",
            "info",
            "disc",
        )

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **no_window_kwargs(),
    )
    assert proc.stdout is not None
    out_q: queue.Queue[str | None] = queue.Queue()
    reader = threading.Thread(target=_pump_stdout_lines, args=(proc.stdout, out_q), daemon=True)
    reader.start()

    lines: list[str] = []
    started = time.monotonic()
    last_activity = started
    last_pct = 0.0
    last_msg = "Reading disc table of contents..."
    last_logged_msg = ""
    last_emit_ts = 0.0

    if progress_cb:
        progress_cb({"pct": 0.0, "message": last_msg, "elapsed_sec": 0})

    while True:
        if cancel_event is not None and cancel_event.is_set():
            _kill_process(proc)
            reader.join(timeout=1.0)
            if log_cb:
                log_cb("Disc scan stopped by user.", "cancel_event set", "warn", "disc")
            raise OperationCancelledError("Disc scan stopped by user.")

        now = time.monotonic()
        idle_elapsed = now - last_activity
        total_elapsed = now - started
        if timeout_sec > 0 and idle_elapsed >= timeout_sec:
            _kill_process(proc)
            reader.join(timeout=1.0)
            msg = f"Command '{cmd}' timed out after {timeout_sec} seconds with no MakeMKV output"
            if log_cb:
                log_cb(msg, f"idle_sec={round(idle_elapsed, 1)} total_sec={round(total_elapsed, 1)}", "error", "disc")
            raise TimeoutError(msg)
        if max_total_sec > 0 and total_elapsed >= max_total_sec:
            _kill_process(proc)
            reader.join(timeout=1.0)
            msg = f"Command '{cmd}' exceeded maximum scan runtime of {max_total_sec} seconds"
            if log_cb:
                log_cb(msg, f"total_sec={round(total_elapsed, 1)}", "error", "disc")
            raise TimeoutError(msg)

        wait_slice = 0.1
        if timeout_sec > 0:
            wait_slice = min(wait_slice, max(0.05, timeout_sec - idle_elapsed))
        if max_total_sec > 0:
            wait_slice = min(wait_slice, max(0.05, max_total_sec - total_elapsed))

        try:
            item = out_q.get(timeout=wait_slice)
        except queue.Empty:
            continue

        if cancel_event is not None and cancel_event.is_set():
            _kill_process(proc)
            reader.join(timeout=1.0)
            if log_cb:
                log_cb("Disc scan stopped by user.", "cancel_event set", "warn", "disc")
            raise OperationCancelledError("Disc scan stopped by user.")

        if item is None:
            break

        last_activity = time.monotonic()
        lines.append(item)
        line = item.strip()
        if not line:
            continue

        elapsed_int = int(last_activity - started)
        if line.startswith("PRGC:") or line.startswith("MSG:"):
            fields = _parse_csv_fields(line.split(":", 1)[1])
            parsed_msg = ""
            if line.startswith("PRGC:") and len(fields) >= 3:
                parsed_msg = fields[2]
            elif line.startswith("MSG:") and len(fields) >= 4:
                parsed_msg = fields[3]
            if parsed_msg:
                last_msg = parsed_msg
                if progress_cb:
                    progress_cb({"pct": last_pct, "message": last_msg, "elapsed_sec": elapsed_int})
                    last_emit_ts = last_activity
                if log_cb and parsed_msg != last_logged_msg:
                    last_logged_msg = parsed_msg
                    log_cb(f"MakeMKV: {parsed_msg}", line, "info", "disc")
        elif line.startswith("PRGV:"):
            parts = line[5:].split(",")
            if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                cur, total, mx = int(parts[0]), int(parts[1]), max(int(parts[2]), 1)
                raw_val = total if total > 0 else cur
                pct = round(min(100.0, raw_val * 100.0 / mx), 1)
                if progress_cb and (abs(pct - last_pct) >= 1.0 or (last_activity - last_emit_ts) >= 0.5):
                    last_pct = pct
                    last_emit_ts = last_activity
                    progress_cb({"pct": last_pct, "message": last_msg, "elapsed_sec": elapsed_int})
                else:
                    last_pct = pct

    rc = proc.wait()
    reader.join(timeout=2.0)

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
    result = parse_makemkv_robot_output(
        "\n".join(lines),
        disc_index=disc_index,
        drive_root=drive_root,
        ifo_map=ifo_map,
    )
    if rc != 0 and not result.titles:
        err = "\n".join(lines[-20:]).strip()
        if log_cb:
            log_cb("MakeMKV disc scan failed.", f"rc={rc} err={err[-300:]}", "error", "disc")
        raise RuntimeError(f"makemkvcon info failed (code {rc}): {err[-500:]}")
    if log_cb:
        log_cb(
            f"Disc scan complete: found {len(result.titles)} titles on '{result.volume_name}' ({result.disc_type}).",
            f"disc_type={result.disc_type} volume={result.volume_name!r} titles={len(result.titles)}",
            "success",
            "disc",
        )
    return result


def _non_clobbering_dest_file(dest: Path, fname: str) -> Path:
    candidate = dest / fname
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    idx = 2
    while True:
        alt = dest / f"{stem}_rip{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def rip_titles(
    makemkvcon_path: str,
    disc_index: int,
    title_ids: list[int] | None,
    dest_dir: str | Path,
    use_forced_profile: bool = True,
    progress_cb: Callable[[dict], None] | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    all_titles: list[DiscTitle] | None = None,
) -> list[Path]:
    """Rip specified title_ids in a single MakeMKV pass when optimal, with cancel support."""
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("Disc rip stopped by user.")

    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    selected_ids = sorted({int(t) for t in title_ids}) if title_ids else []
    filter_after_all = False

    if not selected_ids:
        targets: list[str] = ["all"]
    elif len(selected_ids) == 1:
        targets = [str(selected_ids[0])]
    else:
        use_single_pass_all = True
        if all_titles:
            all_ids = {t.title_id for t in all_titles}
            unselected_bytes = sum(t.size_bytes for t in all_titles if t.title_id not in selected_ids)
            selected_bytes = sum(t.size_bytes for t in all_titles if t.title_id in selected_ids)
            use_single_pass_all = (set(selected_ids) >= all_ids) or (
                len(all_titles) <= 40
                and (unselected_bytes <= 2_500_000_000 or unselected_bytes <= selected_bytes * 0.5)
            )
            if not use_single_pass_all and log_cb:
                log_cb(
                    f"Using per-title MakeMKV rip for {len(selected_ids)} selected title(s) (unselected disc size is {round(unselected_bytes / 1_073_741_824, 2)} GB across {len(all_titles)} titles).",
                    f"selected_ids={selected_ids} all_count={len(all_titles)} unselected_bytes={unselected_bytes}",
                    "info",
                    "rip",
                )
        if use_single_pass_all:
            targets = ["all"]
            filter_after_all = True
            if log_cb:
                log_cb(
                    f"Using single-pass MakeMKV disc read ('all') for {len(selected_ids)} selected title(s) to avoid rescanning the disc per title.",
                    f"selected_ids={selected_ids} filter_after_all=True",
                    "info",
                    "rip",
                )
        else:
            targets = [str(t) for t in selected_ids]

    profile_arg: list[str] = []
    if use_forced_profile and DEFAULT_PROFILE_PATH.exists():
        profile_arg = [f"--profile={DEFAULT_PROFILE_PATH}"]

    rip_mode = "single_pass" if len(targets) == 1 else "per_title"
    work_dir = dest / f"_mkvauto_rip_{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    try:
        for idx, target in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Disc rip stopped by user.")

            cmd = [
                makemkvcon_path,
                "-r",
                "--progress=-same",
                *profile_arg,
                "mkv",
                f"disc:{disc_index}",
                target,
                str(work_dir),
            ]
            if log_cb:
                log_cb(
                    f"Ripping target '{target}' ({idx + 1}/{len(targets)}, {rip_mode}) into '{dest}'...",
                    f"cmd={cmd}",
                    "info",
                    "rip",
                )
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                **no_window_kwargs(),
            )
            assert proc.stdout is not None
            out_q: queue.Queue[str | None] = queue.Queue()
            reader = threading.Thread(target=_pump_stdout_lines, args=(proc.stdout, out_q), daemon=True)
            reader.start()

            last_msg = "Initializing MakeMKV..."
            last_logged_msg = ""
            last_cur_pct = 0.0
            last_total_pct = 0.0
            if progress_cb:
                progress_cb(
                    {
                        "stage": "ripping",
                        "substep": 1,
                        "substeps": 3,
                        "mode": rip_mode,
                        "target": target,
                        "step": idx + 1,
                        "steps": len(targets),
                        "current_pct": 0.0,
                        "total_pct": 0.0,
                        "message": last_msg,
                        "elapsed_sec": int(time.monotonic() - started),
                    }
                )

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _kill_process(proc)
                    reader.join(timeout=1.5)
                    time.sleep(0.2)
                    if log_cb:
                        log_cb("Disc rip stopped by user.", "cancel_event set", "warn", "rip")
                    raise OperationCancelledError("Disc rip stopped by user.")

                try:
                    raw_line = out_q.get(timeout=0.1)
                except queue.Empty:
                    continue

                if cancel_event is not None and cancel_event.is_set():
                    _kill_process(proc)
                    reader.join(timeout=1.5)
                    time.sleep(0.2)
                    if log_cb:
                        log_cb("Disc rip stopped by user.", "cancel_event set", "warn", "rip")
                    raise OperationCancelledError("Disc rip stopped by user.")

                if raw_line is None:
                    break

                line = raw_line.strip()
                if not line:
                    continue
                elapsed_int = int(time.monotonic() - started)
                if line.startswith("PRGV:"):
                    parts = line[5:].split(",")
                    if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                        cur, total, mx = int(parts[0]), int(parts[1]), max(int(parts[2]), 1)
                        last_cur_pct = round(cur * 100 / mx, 1)
                        last_total_pct = round(total * 100 / mx, 1)
                        if progress_cb:
                            progress_cb(
                                {
                                    "stage": "ripping",
                                    "substep": 1,
                                    "substeps": 3,
                                    "mode": rip_mode,
                                    "target": target,
                                    "step": idx + 1,
                                    "steps": len(targets),
                                    "current_pct": last_cur_pct,
                                    "total_pct": last_total_pct,
                                    "message": last_msg,
                                    "elapsed_sec": elapsed_int,
                                }
                            )
                elif line.startswith("PRGC:") or line.startswith("MSG:"):
                    fields = _parse_csv_fields(line.split(":", 1)[1])
                    if line.startswith("PRGC:") and len(fields) >= 3:
                        last_msg = fields[2]
                    elif line.startswith("MSG:") and len(fields) >= 4:
                        last_msg = fields[3]
                    if progress_cb:
                        progress_cb(
                            {
                                "stage": "ripping",
                                "substep": 1,
                                "substeps": 3,
                                "mode": rip_mode,
                                "target": target,
                                "step": idx + 1,
                                "steps": len(targets),
                                "current_pct": last_cur_pct,
                                "total_pct": last_total_pct,
                                "message": last_msg,
                                "elapsed_sec": elapsed_int,
                            }
                        )
                    if log_cb and last_msg and last_msg != last_logged_msg:
                        last_logged_msg = last_msg
                        log_cb(f"MakeMKV rip: {last_msg}", line, "info", "rip")

            rc = proc.wait()
            reader.join(timeout=2.0)
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Disc rip stopped by user.")
            if rc != 0:
                raise RuntimeError(f"MakeMKV rip failed for title {target} (exit {rc}): {last_msg}")

        work_mkvs = sorted(work_dir.glob("*.mkv"))
        kept_files = list(work_mkvs)
        if filter_after_all and selected_ids and work_mkvs:
            selected_set = set(selected_ids)
            selected_fnames = {
                t.output_filename.strip().lower()
                for t in (all_titles or [])
                if t.title_id in selected_set and t.output_filename
            }
            matched: list[Path] = []
            discarded: list[Path] = []
            for p in work_mkvs:
                tid_m = re.search(r"_t(\d+)\.mkv$", p.name, re.IGNORECASE)
                tid_hit = int(tid_m.group(1)) in selected_set if tid_m else False
                fname_hit = p.name.lower() in selected_fnames
                if tid_hit or fname_hit:
                    matched.append(p)
                else:
                    discarded.append(p)

            if matched:
                for p in discarded:
                    try:
                        p.unlink()
                    except Exception:
                        pass
                kept_files = matched
                if log_cb:
                    log_cb(
                        f"Single-pass rip: kept {len(kept_files)} selected title(s), discarded {len(discarded)} unselected file(s).",
                        f"kept={[p.name for p in kept_files]} discarded={[p.name for p in discarded]}",
                        "info",
                        "rip",
                    )
            elif log_cb:
                log_cb(
                    f"Single-pass filter could not match MakeMKV filenames to {sorted(selected_set)}; keeping all {len(work_mkvs)} ripped file(s) safely.",
                    f"work_mkvs={[p.name for p in work_mkvs]}",
                    "warn",
                    "rip",
                )

        out_files: list[Path] = []
        for src_file in kept_files:
            target_file = _non_clobbering_dest_file(dest, src_file.name)
            shutil.move(str(src_file), str(target_file))
            out_files.append(target_file)

        if log_cb:
            log_cb(
                f"Disc rip finished: created {len(out_files)} MKV file(s) in '{dest}'.",
                f"files={[p.name for p in out_files]} mode={rip_mode}",
                "success",
                "rip",
            )
        return out_files
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
