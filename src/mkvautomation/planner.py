"""Analysis and ChangePlan builders for Movies, Library Audits, and TV Shows."""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from mkvautomation.activity_log import LogCallback
from mkvautomation.config import AppConfig
from mkvautomation.dvd_menu_crawler import load_dest_menu_map
from mkvautomation.metadata_client import (
    extract_year,
    format_plex_movie_names,
    sanitize_windows_filename,
    strip_edition,
)
from mkvautomation.mkv_inspector import analyze_tracks, inspect_mkv
from mkvautomation.models import (
    ChangePlan,
    DiscScanResult,
    ExtraFile,
    ExtraGroup,
    MkvFileInfo,
    MovieAnalysis,
    ProposedChange,
    TvShowAudit,
)
from mkvautomation.thumbnails import generate_thumbnails

_SEGMENT_RE = re.compile(r"[-_]([A-Za-z]+\d*)_t\d+$")
_ANY_T_RE = re.compile(r"_t\d+$", re.IGNORECASE)
_PATH_LIKE_RE = re.compile(r"(?:^[A-Za-z]:[/\\]|[/\\]Movies[/\\]|[/\\]TV[/\\])", re.IGNORECASE)


def _infer_canonical_title(folder_name: str, main_info: MkvFileInfo | None) -> str:
    base_folder, _ = strip_edition(folder_name)
    yr = extract_year(base_folder)
    base_no_yr = re.sub(r"\s*\(\d{4}\)\s*$", "", base_folder).strip()
    if main_info and main_info.container_title:
        ct = main_info.container_title.strip()
        if (
            ct
            and not _PATH_LIKE_RE.search(ct)
            and not _ANY_T_RE.search(ct)
            and ":/" not in ct
            and ":\\" not in ct
        ):
            # Keep clean titles that preserve colons (e.g., "2001: A Space Odyssey")
            if sanitize_windows_filename(ct).lower() in (base_folder.lower(), base_no_yr.lower()):
                return ct
    return base_no_yr if yr else base_folder


def _extract_segment(stem: str) -> tuple[str, str]:
    m = _SEGMENT_RE.search(stem)
    if m:
        seg = m.group(1).upper()
        prefix = re.match(r"^([A-Za-z]+)", seg)
        return seg, (prefix.group(1) if prefix else "")
    return "", ""


def _guess_extra_folder(
    current_folder: str,
    info: MkvFileInfo,
    group_prefix: str,
) -> str:
    if current_folder:
        return current_folder
    has_subs = any(t.track_type == "subtitles" for t in info.tracks)
    if not has_subs and 30 <= info.duration_sec <= 360 and group_prefix in ("A", ""):
        return "Trailers"
    if info.duration_sec < 90 and not has_subs:
        return "Shorts"
    return "Behind The Scenes"


def analyze_movie_folder(
    folder_path: str | Path,
    cfg: AppConfig,
    disc_scan: DiscScanResult | None = None,
    canonical_title_override: str | None = None,
    generate_thumbs: bool = True,
    log_cb: LogCallback | None = None,
) -> MovieAnalysis:
    """Inspect a movie folder (main feature + extras) and return structured analysis."""
    t0 = time.monotonic()
    root = Path(folder_path)
    if not root.is_dir():
        raise FileNotFoundError(f"Movie folder not found: {root}")

    if log_cb:
        log_cb(
            f"Scanning movie folder '{root.name}'...",
            f"analyze_movie_folder path={root} generate_thumbs={generate_thumbs} disc_scan={bool(disc_scan)}",
            "info",
            "movie",
        )

    root_mkvs: list[MkvFileInfo] = []
    sub_mkvs: list[tuple[str, MkvFileInfo]] = []
    warnings: list[str] = []

    root_entries = [e for e in sorted(root.iterdir()) if e.is_file() and e.suffix.lower() == ".mkv"]
    sub_entries = [
        (entry.name, sub)
        for entry in sorted(root.iterdir())
        if entry.is_dir()
        for sub in sorted(entry.rglob("*.mkv"))
    ]
    if log_cb:
        log_cb(
            f"Found {len(root_entries)} root MKV(s) and {len(sub_entries)} subfolder extra(s).",
            f"mkvmerge -J scanning {len(root_entries)} root + {len(sub_entries)} sub files via {cfg.mkvmerge_path}",
            "info",
            "movie",
        )

    for entry in root_entries:
        try:
            root_mkvs.append(
                inspect_mkv(entry, cfg.mkvmerge_path, cfg.ffprobe_path)
            )
        except Exception as exc:
            warnings.append(f"Failed to inspect {entry.name}: {exc}")
            if log_cb:
                log_cb(f"Could not inspect '{entry.name}'.", f"{entry}: {exc}", "warn", "movie")

    for sub_folder, sub in sub_entries:
        try:
            sub_mkvs.append(
                (sub_folder, inspect_mkv(sub, cfg.mkvmerge_path, cfg.ffprobe_path))
            )
        except Exception as exc:
            warnings.append(f"Failed to inspect {sub.name}: {exc}")
            if log_cb:
                log_cb(f"Could not inspect extra '{sub.name}'.", f"{sub}: {exc}", "warn", "movie")

    main_file: MkvFileInfo | None = None
    unsorted_root_extras: list[MkvFileInfo] = []
    if root_mkvs:
        root_mkvs_sorted = sorted(root_mkvs, key=lambda m: (m.duration_sec, m.size_bytes), reverse=True)
        main_file = root_mkvs_sorted[0]
        unsorted_root_extras = root_mkvs_sorted[1:]
        if log_cb:
            aud_cnt = sum(1 for t in main_file.tracks if t.track_type == "audio")
            sub_cnt = sum(1 for t in main_file.tracks if t.track_type == "subtitles")
            log_cb(
                f"Identified main feature '{main_file.filename}' ({round(main_file.duration_sec/60, 1)} min, {aud_cnt} audio, {sub_cnt} subtitle tracks).",
                f"main={main_file.path} title={main_file.container_title!r} dur={main_file.duration_sec}s size={main_file.size_bytes}B",
                "info",
                "movie",
            )
    else:
        warnings.append("No MKV file found in the movie root folder.")
        if log_cb:
            log_cb("No MKV file found in the root of this folder.", f"root={root}", "warn", "movie")

    canonical_title = (canonical_title_override or "").strip() or _infer_canonical_title(
        root.name, main_file
    )
    _, folder_edition = strip_edition(root.name)
    _, file_edition = strip_edition(main_file.filename if main_file else "")
    edition = file_edition or folder_edition
    yr = extract_year(root.name) or (extract_year(main_file.filename) if main_file else None)
    sanitized_filename, _ = format_plex_movie_names(canonical_title, year=yr, edition=edition)

    disc_main_title = None
    if disc_scan and disc_scan.titles:
        disc_main_title = next(
            (t for t in disc_scan.titles if t.role_guess == "main_feature"),
            max(disc_scan.titles, key=lambda t: t.duration_sec),
        )

    track_suggestions = (
        analyze_tracks(main_file, disc_title=disc_main_title) if main_file else []
    )
    if log_cb and main_file:
        if track_suggestions:
            log_cb(
                f"Found {len(track_suggestions)} track improvement suggestion(s) (commentary / forced subtitles).",
                "suggestions=" + ", ".join(f"#{s.track_number}:{s.track_type}({s.confidence})" for s in track_suggestions),
                "info",
                "tracks",
            )
        else:
            log_cb("All audio & subtitle tracks look cleanly labeled.", "track_suggestions=[]", "info", "tracks")

    cached_menu = load_dest_menu_map(root)
    menu_entries: list[dict[str, Any]] = (
        list(cached_menu.get("title_mappings") or []) if cached_menu else []
    )

    all_extras = [("", m) for m in unsorted_root_extras] + sub_mkvs
    extras: list[ExtraFile] = []
    for idx_ex, (cur_folder, einfo) in enumerate(all_extras, start=1):
        seg, prefix = _extract_segment(Path(einfo.filename).stem)
        if generate_thumbs and log_cb:
            log_cb(
                f"Extracting preview thumbnails for extra {idx_ex}/{len(all_extras)}: '{einfo.filename}'...",
                f"ffmpeg thumbs path={einfo.path} dur={einfo.duration_sec}s",
                "info",
                "thumbs",
            )
        thumbs = (
            generate_thumbnails(einfo.path, einfo.duration_sec, cfg.ffmpeg_path, count=3)
            if generate_thumbs
            else []
        )
        has_subs = any(t.track_type == "subtitles" for t in einfo.tracks)
        suggested = _guess_extra_folder(cur_folder, einfo, prefix)
        sug_fname = ""
        sug_title = ""

        # Match against cached DVD menu-to-title mapping (when ripped via Disc tab)
        matched_menu = next(
            (
                m
                for m in menu_entries
                if (m.get("output_filename") and m["output_filename"].lower() == einfo.filename.lower())
                or (
                    m.get("duration_sec")
                    and einfo.duration_sec > 0
                    and abs(float(einfo.duration_sec) - float(m["duration_sec"])) <= 3.0
                )
            ),
            None,
        )
        if matched_menu:
            if cur_folder == "" and matched_menu.get("suggested_folder"):
                suggested = str(matched_menu["suggested_folder"])
            if matched_menu.get("menu_label"):
                sug_title = str(matched_menu["menu_label"]).strip()
                sug_fname = f"{sanitize_windows_filename(sug_title)}.mkv"

        extras.append(
            ExtraFile(
                path=einfo.path,
                filename=einfo.filename,
                rel_path=str(Path(einfo.path).relative_to(root)),
                current_folder=cur_folder,
                suggested_folder=suggested,
                group_prefix=prefix,
                segment_id=seg,
                duration_sec=einfo.duration_sec,
                size_bytes=einfo.size_bytes,
                container_title=einfo.container_title,
                has_subtitles=has_subs,
                thumbnails=thumbs,
                suggested_filename=sug_fname,
                suggested_title=sug_title,
            )
        )

    grouped: dict[str, list[ExtraFile]] = {}
    for ex in extras:
        key = ex.group_prefix or "UNGROUPED"
        grouped.setdefault(key, []).append(ex)

    extra_groups = [
        ExtraGroup(
            group_prefix=gk,
            suggested_folder=files[0].suggested_folder if files else "Behind the Scenes",
            files=files,
        )
        for gk, files in sorted(grouped.items())
    ]

    if log_cb:
        elapsed = round(time.monotonic() - t0, 2)
        log_cb(
            f"Finished analyzing '{canonical_title}' in {elapsed}s ({len(extras)} extras in {len(extra_groups)} group(s)).",
            f"canonical={canonical_title!r} filename={sanitized_filename!r} elapsed={elapsed}s",
            "success",
            "movie",
        )

    return MovieAnalysis(
        folder_path=str(root),
        folder_name=root.name,
        canonical_title=canonical_title,
        sanitized_filename=sanitized_filename,
        main_file=main_file,
        track_suggestions=track_suggestions,
        extra_files=extras,
        extra_groups=extra_groups,
        warnings=warnings,
    )


def _norm_path(p: str | Path) -> str:
    return str(Path(p).resolve()).lower()


def _append_duplicate_number(dest: Path, title: str, num: int) -> tuple[Path, str]:
    """Append '(N)' after stem/title while preserving Plex '{edition-...}' suffix."""
    base_stem, ed = strip_edition(dest.stem)
    new_stem = f"{base_stem} ({num}) {ed}" if ed else f"{base_stem} ({num})"
    new_dest = dest.with_name(f"{new_stem}{dest.suffix}")

    new_title = ""
    if title:
        t_base, t_ed = strip_edition(title)
        new_title = f"{t_base} ({num}) {t_ed}" if t_ed else f"{t_base} ({num})"
    return new_dest, new_title


def _resolve_and_mark_duplicates(
    changes: list[ProposedChange],
    base_dir: Path | None = None,
) -> list[ProposedChange]:
    """Resolve destination collisions automatically by appending (2), (3), ... to filename & title."""
    file_ops = [
        ch
        for ch in changes
        if ch.category in ("rename_and_retitle", "rename_file", "move_extra")
        and ch.params.get("dest_path")
    ]
    moving_sources = {
        _norm_path(ch.target_path)
        for ch in file_ops
        if _norm_path(ch.params["dest_path"]) != _norm_path(ch.target_path)
    }

    reserved_dests: set[str] = set()

    # Pass 1: reserve paths for in-place title-only edits
    for ch in file_ops:
        dest_norm = _norm_path(ch.params["dest_path"])
        src_norm = _norm_path(ch.target_path)
        if dest_norm == src_norm:
            reserved_dests.add(dest_norm)

    # Pass 2: validate or auto-number moving/renaming operations
    for ch in file_ops:
        src_norm = _norm_path(ch.target_path)
        orig_dest = Path(str(ch.params["dest_path"]))
        orig_norm = _norm_path(orig_dest)
        if orig_norm == src_norm:
            continue

        in_plan_hit = orig_norm in reserved_dests
        on_disk_hit = orig_dest.exists() and orig_norm not in moving_sources
        if not in_plan_hit and not on_disk_hit:
            reserved_dests.add(orig_norm)
            continue

        orig_title = str(ch.params.get("title") or "")
        chosen_n = 2
        chosen_dest = orig_dest
        chosen_title = orig_title
        n = 2
        while True:
            cand_dest, cand_title = _append_duplicate_number(orig_dest, orig_title, n)
            cand_norm = _norm_path(cand_dest)
            disk_conflict = cand_dest.exists() and cand_norm not in moving_sources and cand_norm != src_norm
            if cand_norm not in reserved_dests and not disk_conflict:
                chosen_n = n
                chosen_dest = cand_dest
                chosen_title = cand_title
                reserved_dests.add(cand_norm)
                break
            n += 1

        ch.params["dest_path"] = str(chosen_dest)
        if chosen_title:
            ch.params["title"] = chosen_title
            ch.params["update_title"] = True
        if ch.category == "rename_and_retitle":
            ch.params["rename_file"] = _norm_path(chosen_dest) != src_norm

        if base_dir is not None and chosen_dest.is_relative_to(base_dir):
            rel_after = str(chosen_dest.relative_to(base_dir))
        else:
            rel_after = chosen_dest.name

        if ch.category in ("rename_and_retitle", "move_extra"):
            after_parts = [f"File: {rel_after}"]
            if ch.params.get("update_title") and chosen_title:
                after_parts.append(f"Title: {chosen_title}")
            ch.after = " | ".join(after_parts)
            ch.description = (
                f"{Path(ch.target_path).name}: rename -> '{rel_after}'"
                + (
                    f" & title -> '{chosen_title}'"
                    if (ch.params.get("update_title") and chosen_title)
                    else ""
                )
            )
        else:
            ch.after = rel_after
            ch.description = f"Rename '{Path(ch.target_path).name}' -> '{rel_after}'"

        ch.is_duplicate = True
        ch.auto_numbered = True
        ch.will_overwrite_existing = False
        reason_src = (
            f"existing file '{orig_dest.name}' on disk"
            if (on_disk_hit and not in_plan_hit)
            else f"another item targeting '{orig_dest.name}'"
        )
        ch.duplicate_reason = f"Auto-numbered '({chosen_n})' to avoid collision with {reason_src}"

    return changes


def build_movie_plan(
    analysis: MovieAnalysis,
    canonical_title: str | None = None,
    target_filename: str | None = None,
    track_overrides: list[dict[str, Any]] | None = None,
    extra_assignments: list[dict[str, Any]] | None = None,
) -> ChangePlan:
    """Build a list of ProposedChanges requiring user approval before execution."""
    title = (canonical_title or analysis.canonical_title).strip()
    expected_fname = (
        (target_filename or "").strip()
        or f"{sanitize_windows_filename(title)}.mkv"
    )
    if not expected_fname.lower().endswith(".mkv"):
        expected_fname += ".mkv"

    changes: list[ProposedChange] = []
    idx = 0

    def next_id(prefix: str) -> str:
        nonlocal idx
        idx += 1
        return f"{prefix}-{idx:03d}"

    if analysis.main_file:
        mf = analysis.main_file
        needs_title = (mf.container_title or "") != title
        needs_rename = mf.filename != expected_fname
        if needs_title or needs_rename:
            dest_path = str(Path(mf.path).with_name(expected_fname)) if needs_rename else mf.path
            before_parts: list[str] = []
            after_parts: list[str] = []
            desc_bits: list[str] = []
            if needs_rename:
                before_parts.append(f"File: {mf.filename}")
                after_parts.append(f"File: {expected_fname}")
                desc_bits.append(f"rename -> '{expected_fname}'")
            if needs_title:
                before_parts.append(f"Title: {mf.container_title or '(empty)'}")
                after_parts.append(f"Title: {title}")
                desc_bits.append(f"title -> '{title}'")
            changes.append(
                ProposedChange(
                    id=next_id("main"),
                    enabled=True,
                    category="rename_and_retitle",
                    target_path=mf.path,
                    description=f"Main movie: {' & '.join(desc_bits)}",
                    before=" | ".join(before_parts),
                    after=" | ".join(after_parts),
                    confidence="high",
                    source="movie_analysis",
                    params={
                        "dest_path": dest_path,
                        "title": title,
                        "update_title": needs_title,
                        "rename_file": needs_rename,
                    },
                )
            )

        # Track overrides from UI or default TrackSuggestions
        if track_overrides is not None:
            for ov in track_overrides:
                tnum = int(ov["track_number"])
                new_name = ov.get("name")
                forced = ov.get("flag_forced")
                default_f = ov.get("flag_default")
                comm = ov.get("flag_commentary")
                vi = ov.get("flag_visual_impaired")
                enabled = bool(ov.get("enabled", True))
                after_parts = []
                if new_name is not None:
                    after_parts.append(f"name='{new_name}'")
                if comm is not None:
                    after_parts.append(f"commentary={int(bool(comm))}")
                if vi is not None:
                    after_parts.append(f"visual_impaired={int(bool(vi))}")
                if forced is not None:
                    after_parts.append(f"forced={int(bool(forced))}")
                if default_f is not None:
                    after_parts.append(f"default={int(bool(default_f))}")
                if after_parts:
                    changes.append(
                        ProposedChange(
                            id=next_id("track"),
                            enabled=enabled,
                            category="set_track_meta",
                            target_path=mf.path,
                            description=f"Update track #{tnum} ({ov.get('track_type', 'track')})",
                            before=ov.get("before", ""),
                            after=", ".join(after_parts),
                            confidence=ov.get("confidence", "high"),
                            source=ov.get("source", "user"),
                            params={
                                "track_number": tnum,
                                "name": new_name,
                                "flag_forced": forced,
                                "flag_default": default_f,
                                "flag_commentary": comm,
                                "flag_visual_impaired": vi,
                            },
                        )
                    )
        else:
            for ts in analysis.track_suggestions:
                after_parts = []
                if ts.suggested_name is not None and ts.suggested_name != ts.current_name:
                    after_parts.append(f"name='{ts.suggested_name}'")
                if ts.suggested_commentary is not None:
                    after_parts.append(f"commentary={int(ts.suggested_commentary)}")
                if ts.suggested_visual_impaired is not None:
                    after_parts.append(f"visual_impaired={int(ts.suggested_visual_impaired)}")
                if ts.suggested_forced is not None:
                    after_parts.append(f"forced={int(ts.suggested_forced)}")
                if ts.suggested_default is not None:
                    after_parts.append(f"default={int(ts.suggested_default)}")
                changes.append(
                    ProposedChange(
                        id=next_id("track"),
                        enabled=ts.auto_enable,
                        category="set_track_meta",
                        target_path=mf.path,
                        description=f"Track #{ts.track_number} ({ts.track_type}, {ts.language}): {ts.reason}",
                        before=f"name={ts.current_name!r}, forced={ts.current_forced}, comm={ts.current_commentary}",
                        after=", ".join(after_parts),
                        confidence=ts.confidence,
                        source="track_heuristic",
                        params={
                            "track_number": ts.track_number,
                            "name": ts.suggested_name,
                            "flag_forced": ts.suggested_forced,
                            "flag_default": ts.suggested_default,
                            "flag_commentary": ts.suggested_commentary,
                            "flag_visual_impaired": ts.suggested_visual_impaired,
                        },
                    )
                )

    # Extras sorting & container title cleanup
    root = Path(analysis.folder_path)
    assign_map: dict[str, dict[str, Any]] = {}
    if extra_assignments:
        for ea in extra_assignments:
            assign_map[str(ea["path"])] = ea

    for ex in analysis.extra_files:
        ea = assign_map.get(ex.path)
        target_folder = (ea.get("folder") if ea else None) or ex.suggested_folder
        new_fname = (ea.get("new_filename") if ea else None) or ex.filename
        if new_fname and not new_fname.lower().endswith(".mkv"):
            new_fname += ".mkv"
        extra_title = (ea.get("container_title") if ea else None) or (
            Path(new_fname).stem
            if not _ANY_T_RE.search(Path(new_fname).stem)
            else title
        )

        needs_title = bool(
            (ex.container_title or "") != extra_title
            and (
                _PATH_LIKE_RE.search(ex.container_title or "")
                or not ex.container_title
                or (ea and ea.get("container_title"))
            )
        )
        dest_path = root / target_folder / new_fname
        needs_move = Path(ex.path).resolve() != dest_path.resolve()
        if needs_title or needs_move:
            before_parts = []
            after_parts = []
            desc_bits = []
            if needs_move:
                before_parts.append(f"File: {ex.rel_path}")
                after_parts.append(f"File: {target_folder}/{new_fname}")
                desc_bits.append(f"move/rename -> '{target_folder}/{new_fname}'")
            if needs_title:
                before_parts.append(f"Title: {ex.container_title or '(empty)'}")
                after_parts.append(f"Title: {extra_title}")
                desc_bits.append(f"title -> '{extra_title}'")
            default_enabled = (ex.current_folder == "") if needs_move else True
            changes.append(
                ProposedChange(
                    id=next_id("extra"),
                    enabled=bool(ea.get("enabled", True)) if ea is not None else default_enabled,
                    category="move_extra",
                    target_path=ex.path,
                    description=f"Extra '{ex.filename}': {' & '.join(desc_bits)}",
                    before=" | ".join(before_parts),
                    after=" | ".join(after_parts),
                    confidence="high" if ea else "medium",
                    source="user" if ea else ("extra_heuristic" if needs_move else "extra_cleanup"),
                    params={
                        "dest_path": str(dest_path) if needs_move else ex.path,
                        "title": extra_title,
                        "update_title": needs_title,
                    },
                )
            )

    return ChangePlan(
        plan_id=f"movie-{uuid.uuid4().hex[:8]}",
        scope="movie",
        title=title,
        changes=_resolve_and_mark_duplicates(changes, base_dir=root),
    )


def build_movie_library_audit(
    movies_dir: str | Path,
    cfg: AppConfig,
    limit: int | None = None,
    log_cb: LogCallback | None = None,
) -> ChangePlan:
    """Read-only scan across movies_dir proposing safe deterministic title/filename/forced-sub fixes."""
    root = Path(movies_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Movies directory not found: {root}")

    if log_cb:
        log_cb(
            f"Starting read-only movie library audit in '{root}'...",
            f"build_movie_library_audit dir={root} limit={limit}",
            "info",
            "audit",
        )

    changes: list[ProposedChange] = []
    idx = 0
    scanned = 0

    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        if limit and scanned >= limit:
            break
        mkvs = sorted([p for p in entry.iterdir() if p.is_file() and p.suffix.lower() == ".mkv"])
        if not mkvs:
            continue
        scanned += 1
        try:
            analysis = analyze_movie_folder(entry, cfg, generate_thumbs=False)
        except Exception as exc:
            if log_cb:
                log_cb(f"Skipped '{entry.name}' due to inspection error.", f"{entry}: {exc}", "warn", "audit")
            continue

        if log_cb and (scanned == 1 or scanned % 5 == 0):
            ct_dbg = analysis.main_file.container_title if analysis.main_file else None
            log_cb(
                f"Auditing library ({scanned}{f'/{limit}' if limit else ''}): '{entry.name}'...",
                f"folder={entry.name!r} main_title={ct_dbg!r} expected={analysis.canonical_title!r}",
                "info",
                "audit",
            )

        mf = analysis.main_file
        if mf:
            ct = mf.container_title or ""
            needs_title = ct != analysis.canonical_title
            needs_rename = bool(_ANY_T_RE.search(Path(mf.filename).stem))
            if needs_title or needs_rename:
                idx += 1
                is_broken = bool(_PATH_LIKE_RE.search(ct) or _ANY_T_RE.search(ct) or not ct)
                dest = str(Path(mf.path).with_name(analysis.sanitized_filename)) if needs_rename else mf.path
                before_parts = []
                after_parts = []
                desc_bits = []
                if needs_rename:
                    before_parts.append(f"File: {mf.filename}")
                    after_parts.append(f"File: {analysis.sanitized_filename}")
                    desc_bits.append(f"rename -> '{analysis.sanitized_filename}'")
                if needs_title:
                    before_parts.append(f"Title: {ct or '(empty)'}")
                    after_parts.append(f"Title: {analysis.canonical_title}")
                    desc_bits.append(f"title -> '{analysis.canonical_title}'")
                changes.append(
                    ProposedChange(
                        id=f"audit-{idx:04d}",
                        enabled=(is_broken or needs_rename),
                        category="rename_and_retitle",
                        target_path=mf.path,
                        description=f"[{entry.name}] {' & '.join(desc_bits)}",
                        before=" | ".join(before_parts),
                        after=" | ".join(after_parts),
                        confidence="high" if (is_broken or needs_rename) else "medium",
                        source="library_audit",
                        params={
                            "dest_path": dest,
                            "title": analysis.canonical_title,
                            "update_title": needs_title,
                            "rename_file": needs_rename,
                        },
                    )
                )
            for ts in analysis.track_suggestions:
                if ts.track_type == "subtitles" and ts.suggested_forced:
                    idx += 1
                    changes.append(
                        ProposedChange(
                            id=f"audit-{idx:04d}",
                            enabled=False,
                            category="set_track_meta",
                            target_path=mf.path,
                            description=f"[{entry.name}] Sub track #{ts.track_number}: {ts.reason}",
                            before=f"forced={ts.current_forced}",
                            after="forced=1, default=1, name='Forced'",
                            confidence=ts.confidence,
                            source="library_audit",
                            params={
                                "track_number": ts.track_number,
                                "name": "Forced",
                                "flag_forced": True,
                                "flag_default": True,
                            },
                        )
                    )

        for ex in analysis.extra_files:
            if ex.current_folder == "":
                idx += 1
                dest = str(entry / ex.suggested_folder / ex.filename)
                changes.append(
                    ProposedChange(
                        id=f"audit-{idx:04d}",
                        enabled=False,
                        category="move_extra",
                        target_path=ex.path,
                        description=f"[{entry.name}] Move root extra '{ex.filename}' -> '{ex.suggested_folder}/'",
                        before=ex.rel_path,
                        after=f"{ex.suggested_folder}/{ex.filename}",
                        confidence="medium",
                        source="library_audit",
                        params={"dest_path": dest},
                    )
                )

    if log_cb:
        log_cb(
            f"Library audit complete: scanned {scanned} movies and found {len(changes)} proposed change(s).",
            f"audit_scanned={scanned} proposed_changes={len(changes)}",
            "success",
            "audit",
        )

    return ChangePlan(
        plan_id=f"audit-{uuid.uuid4().hex[:8]}",
        scope="library_audit",
        title=f"Movie Library Audit ({scanned} movies scanned)",
        changes=_resolve_and_mark_duplicates(changes, base_dir=None),
    )


def build_tv_show_plan(
    audit: TvShowAudit,
    episode_overrides: list[dict[str, Any]] | None = None,
) -> ChangePlan:
    """Build unified ProposedChanges for TV show file renames and container titles."""
    ov_map = {str(o["path"]): o for o in (episode_overrides or [])}
    changes: list[ProposedChange] = []
    idx = 0

    def next_id(prefix: str) -> str:
        nonlocal idx
        idx += 1
        return f"{prefix}-{idx:03d}"

    show_root = Path(audit.show_dir)
    for ep in audit.episodes:
        ov = ov_map.get(ep.path)
        target_fname = (ov.get("suggested_filename") if ov else None) or ep.suggested_filename
        target_ctitle = (ov.get("suggested_container_title") if ov else None) or ep.suggested_container_title
        target_season = ov.get("season") if (ov and ov.get("season") is not None) else ep.suggested_season
        enabled_default = (
            bool(ov["enabled"])
            if (ov is not None and "enabled" in ov)
            else (ep.status == "needs_metadata_fix" or bool(ov))
        )

        if not target_fname or not target_ctitle:
            continue

        cur_path = Path(ep.path)
        if target_season is not None:
            season_folder_name = "Season 00" if int(target_season) == 0 else f"Season {int(target_season):02d}"
            dest_dir = show_root / season_folder_name
        else:
            dest_dir = cur_path.parent
        dest_path = dest_dir / target_fname

        needs_title = (ep.container_title or "") != target_ctitle
        needs_rename = cur_path.resolve() != dest_path.resolve()
        if not needs_title and not needs_rename:
            continue

        rel_dest = str(dest_path.relative_to(show_root)) if dest_path.is_relative_to(show_root) else str(dest_path)
        before_parts: list[str] = []
        after_parts: list[str] = []
        desc_bits: list[str] = []
        if needs_rename:
            before_parts.append(f"File: {ep.rel_path}")
            after_parts.append(f"File: {rel_dest}")
            desc_bits.append(f"rename -> '{rel_dest}'")
        if needs_title:
            before_parts.append(f"Title: {ep.container_title or '(empty)'}")
            after_parts.append(f"Title: {target_ctitle}")
            desc_bits.append(f"title -> '{target_ctitle}'")

        src_label = (
            str(ov.get("source"))
            if (ov and ov.get("source"))
            else ("gemini" if ep.status == "ai_identified" else "tv_audit")
        )
        changes.append(
            ProposedChange(
                id=next_id("tv"),
                enabled=enabled_default,
                category="rename_and_retitle",
                target_path=ep.path,
                description=f"{ep.rel_path}: {' & '.join(desc_bits)}",
                before=" | ".join(before_parts),
                after=" | ".join(after_parts),
                confidence=ep.confidence if not ov else "high",
                source=src_label,
                params={
                    "dest_path": str(dest_path),
                    "title": target_ctitle,
                    "update_title": needs_title,
                    "rename_file": needs_rename,
                },
            )
        )

    return ChangePlan(
        plan_id=f"tv-{uuid.uuid4().hex[:8]}",
        scope="tv",
        title=f"TV Show Plan: {audit.show_name}",
        changes=_resolve_and_mark_duplicates(changes, base_dir=show_root),
    )
