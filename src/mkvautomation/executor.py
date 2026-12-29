"""Safe execution of user-approved ChangePlans with JSONL audit history."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from mkvautomation.activity_log import LogCallback
from mkvautomation.config import DEFAULT_HISTORY_PATH
from mkvautomation.metadata_client import format_plex_movie_names, sanitize_windows_filename
from mkvautomation.mkv_inspector import inspect_mkv
from mkvautomation.models import ApplyResult, ChangeExecutionItem, ChangePlan, MkvFileInfo, MkvTrack, ProposedChange
from mkvautomation.subprocess_utils import no_window_kwargs

_PLAY_MAIN_RE = re.compile(
    r"^(?:play(?:\s+(?:movie|film|feature))?|main\s+feature|start\s+movie|watch\s+movie)$",
    re.IGNORECASE,
)


def is_play_main_label(label: str) -> bool:
    """Return True if a DVD menu label is a generic Play Movie action."""
    return bool(_PLAY_MAIN_RE.match((label or "").strip()))


def _append_history(entry: dict, history_path: Path) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_history(limit: int = 100, history_path: Path = DEFAULT_HISTORY_PATH) -> list[dict]:
    if not history_path.is_file():
        return []
    lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict] = []
    for line in reversed(lines[-limit:]):
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _run_mkvpropedit_title(mkvpropedit_path: str, file_path: Path, title: str) -> None:
    cmd = [mkvpropedit_path, str(file_path), "--edit", "info", "--set", f"title={title}"]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"mkvpropedit exited {proc.returncode}").strip())


def _run_mkvpropedit_track(mkvpropedit_path: str, file_path: Path, params: dict) -> None:
    tnum = int(params["track_number"])
    cmd = [mkvpropedit_path, str(file_path), "--edit", f"track:@{tnum}"]
    has_edits = False
    if params.get("name") is not None:
        cmd.extend(["--set", f"name={params['name']}"])
        has_edits = True
    for param_key, prop_name in (
        ("flag_forced", "flag-forced"),
        ("flag_default", "flag-default"),
        ("flag_commentary", "flag-commentary"),
        ("flag_visual_impaired", "flag-visual-impaired"),
    ):
        if params.get(param_key) is not None:
            val = "1" if params[param_key] else "0"
            cmd.extend(["--set", f"{prop_name}={val}"])
            has_edits = True
    if not has_edits:
        return
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"mkvpropedit exited {proc.returncode}").strip())


def _safe_move(src: Path, dest: Path) -> None:
    if not src.exists():
        raise FileNotFoundError(f"Source file not found: {src}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_resolved = str(src.resolve())
    dest_resolved = str(dest.resolve())
    if src_resolved == dest_resolved:
        return
    is_case_only_rename = src_resolved.lower() == dest_resolved.lower()
    if dest.exists() and not is_case_only_rename:
        raise FileExistsError(f"Destination already exists: {dest}")
    if is_case_only_rename:
        tmp = src.with_name(f".__rename_tmp_{src.name}")
        src.rename(tmp)
        tmp.rename(dest)
    else:
        shutil.move(str(src), str(dest))


def apply_plan(
    plan: ChangePlan,
    mkvpropedit_path: str = "mkvpropedit",
    history_path: Path = DEFAULT_HISTORY_PATH,
    log_cb: LogCallback | None = None,
) -> ApplyResult:
    """Execute ONLY enabled changes in plan: metadata edits first, then file renames/moves."""
    results: list[ChangeExecutionItem] = []
    applied = 0
    skipped = 0
    errors = 0

    meta_changes: list[ProposedChange] = []
    combined_changes: list[ProposedChange] = []
    file_changes: list[ProposedChange] = []

    for ch in plan.changes:
        if not ch.enabled:
            skipped += 1
            results.append(
                ChangeExecutionItem(
                    change_id=ch.id,
                    category=ch.category,
                    target_path=ch.target_path,
                    status="skipped",
                    message="Disabled by user",
                )
            )
            continue
        if ch.category in ("set_container_title", "set_track_meta"):
            meta_changes.append(ch)
        elif ch.category == "rename_and_retitle":
            combined_changes.append(ch)
        else:
            file_changes.append(ch)

    if log_cb:
        log_cb(
            f"Applying {len(meta_changes) + len(combined_changes) + len(file_changes)} approved change(s) ({skipped} skipped)...",
            f"plan_id={plan.plan_id} meta={len(meta_changes)} combined={len(combined_changes)} file_ops={len(file_changes)} mkvpropedit={mkvpropedit_path}",
            "info",
            "apply",
        )

    for ch in meta_changes + combined_changes + file_changes:
        try:
            target = Path(ch.target_path)
            if ch.category == "set_container_title":
                _run_mkvpropedit_title(mkvpropedit_path, target, ch.params["title"])
                msg = f"Updated title to '{ch.params['title']}'"
            elif ch.category == "set_track_meta":
                _run_mkvpropedit_track(mkvpropedit_path, target, ch.params)
                msg = f"Updated track @{ch.params['track_number']}"
            elif ch.category == "rename_and_retitle":
                parts: list[str] = []
                title = str(ch.params.get("title") or "")
                if ch.params.get("update_title") and title:
                    _run_mkvpropedit_title(mkvpropedit_path, target, title)
                    parts.append(f"title -> '{title}'")
                dest_raw = str(ch.params.get("dest_path") or "")
                if dest_raw:
                    dest = Path(dest_raw)
                    if str(dest) != str(target):
                        _safe_move(target, dest)
                        parts.append(f"moved -> '{dest}'")
                msg = "; ".join(parts) if parts else "No changes required"
            elif ch.category == "rename_file":
                dest = Path(ch.params["dest_path"])
                _safe_move(target, dest)
                msg = f"Moved to '{dest}'"
            elif ch.category == "move_extra":
                parts = []
                title = str(ch.params.get("title") or "")
                if ch.params.get("update_title") and title:
                    _run_mkvpropedit_title(mkvpropedit_path, target, title)
                    parts.append(f"title -> '{title}'")
                dest = Path(ch.params["dest_path"])
                if str(dest) != str(target):
                    _safe_move(target, dest)
                    parts.append(f"moved -> '{dest}'")
                msg = "; ".join(parts) if parts else f"Moved to '{dest}'"
            else:
                raise ValueError(f"Unknown change category: {ch.category}")

            applied += 1
            if log_cb:
                log_cb(
                    f"Applied: {ch.description}",
                    f"id={ch.id} category={ch.category} target={ch.target_path} msg={msg}",
                    "info",
                    "apply",
                )
            results.append(
                ChangeExecutionItem(
                    change_id=ch.id,
                    category=ch.category,
                    target_path=ch.target_path,
                    status="applied",
                    message=msg,
                )
            )
            _append_history(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "plan_id": plan.plan_id,
                    "scope": plan.scope,
                    "category": ch.category,
                    "target_path": ch.target_path,
                    "before": ch.before,
                    "after": ch.after,
                    "status": "applied",
                },
                history_path,
            )
        except Exception as exc:
            errors += 1
            if log_cb:
                log_cb(
                    f"Error applying '{ch.description}': {exc}",
                    f"id={ch.id} target={ch.target_path} error={exc}",
                    "error",
                    "apply",
                )
            results.append(
                ChangeExecutionItem(
                    change_id=ch.id,
                    category=ch.category,
                    target_path=ch.target_path,
                    status="error",
                    message=str(exc),
                )
            )
            _append_history(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "plan_id": plan.plan_id,
                    "scope": plan.scope,
                    "category": ch.category,
                    "target_path": ch.target_path,
                    "before": ch.before,
                    "after": ch.after,
                    "status": "error",
                    "error": str(exc),
                },
                history_path,
            )

    if log_cb:
        log_cb(
            f"Finished applying changes: {applied} applied, {skipped} skipped, {errors} errors.",
            f"plan_id={plan.plan_id} applied={applied} skipped={skipped} errors={errors}",
            "success" if errors == 0 else "warn",
            "apply",
        )

    return ApplyResult(
        plan_id=plan.plan_id,
        applied_count=applied,
        skipped_count=skipped,
        error_count=errors,
        results=results,
    )


def compute_target_spec_for_mapping(
    mapping: dict[str, Any],
    dest_dir: str | Path,
    media_type: str = "",
    selected_title: str = "",
    selected_year: str = "",
    force_main: bool = False,
) -> dict[str, Any]:
    """Compute target filename, container title, and Plex subfolder for a disc title mapping."""
    dest = Path(dest_dir)
    folder_name = dest.name
    raw_label = str(mapping.get("menu_label") or "").strip()
    is_main = media_type != "tv" and (
        force_main
        or bool(mapping.get("is_main_feature"))
        or mapping.get("role_guess") == "main_feature"
        or is_play_main_label(raw_label)
    )
    orig_fname = str(mapping.get("output_filename") or "").strip()
    orig_stem = Path(orig_fname).stem if orig_fname else f"title_t{int(mapping.get('title_id') or 0):02d}"

    container_title: str | None = None
    sub_folder = ""
    if is_main:
        if raw_label and not is_play_main_label(raw_label):
            clean_lbl = re.sub(r"\.mkv$", "", raw_label, flags=re.IGNORECASE).strip()
            stem = sanitize_windows_filename(clean_lbl)
        elif media_type == "movie" and folder_name:
            stem = sanitize_windows_filename(folder_name)
        elif selected_title:
            stem = Path(format_plex_movie_names(selected_title, year=selected_year or None)[0]).stem
        else:
            stem = sanitize_windows_filename(folder_name) or orig_stem
        if not stem:
            stem = orig_stem
        target_filename = f"{stem}.mkv"

        base_no_yr = re.sub(r"\s*\(\d{4}\)\s*$", "", stem).strip()
        if selected_title and sanitize_windows_filename(selected_title).lower() == base_no_yr.lower():
            container_title = selected_title.strip()
        elif raw_label and not is_play_main_label(raw_label):
            container_title = re.sub(r"\.mkv$", "", raw_label, flags=re.IGNORECASE).strip()
        else:
            container_title = stem
    else:
        sub_folder = (
            sanitize_windows_filename(str(mapping.get("suggested_folder") or "").strip())
            if media_type != "tv"
            else ""
        )
        if raw_label:
            clean_lbl = re.sub(r"\.mkv$", "", raw_label, flags=re.IGNORECASE).strip()
            safe_name = sanitize_windows_filename(clean_lbl) or orig_stem
            target_filename = f"{safe_name}.mkv"
            container_title = clean_lbl
        else:
            target_filename = orig_fname or f"{orig_stem}.mkv"

    return {
        "is_main": is_main,
        "target_filename": target_filename,
        "container_title": container_title or "",
        "sub_folder": sub_folder,
    }


def _match_mapping_for_ripped_file(
    mkv_path: Path,
    mappings: list[dict[str, Any]],
    info_dur_sec: float = 0.0,
) -> dict[str, Any] | None:
    """Match a freshly ripped MKV to its MakeMKV disc title mapping."""
    if not mappings:
        return None
    fname_low = mkv_path.name.lower()

    matched = next(
        (
            m
            for m in mappings
            if str(m.get("target_filename") or "").strip().lower() == fname_low
            or str(m.get("output_filename") or "").strip().lower() == fname_low
        ),
        None,
    )
    if matched is not None:
        return matched

    for m in mappings:
        raw_lbl = str(m.get("menu_label") or "").strip()
        if raw_lbl:
            clean_lbl = re.sub(r"\.mkv$", "", raw_lbl, flags=re.IGNORECASE).strip()
            if f"{sanitize_windows_filename(clean_lbl)}.mkv".lower() == fname_low:
                return m

    for m in mappings:
        tid = m.get("title_id")
        if tid is None:
            continue
        if re.search(rf"_t0*{int(tid)}(?:_rip\d+)?\.mkv$", fname_low):
            return m

    if info_dur_sec > 0:
        best_diff = 5.01
        for m in mappings:
            mdur = float(m.get("duration_sec") or 0)
            if mdur <= 0:
                continue
            diff = abs(info_dur_sec - mdur)
            if diff < best_diff:
                best_diff = diff
                matched = m
    return matched


def _non_colliding_path(target: Path, src: Path) -> Path:
    """Return target if free or equal to src, otherwise append (2), (3), ... before .mkv."""
    if str(target.resolve()).lower() == str(src.resolve()).lower() or not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    n = 2
    while True:
        cand = target.with_name(f"{stem} ({n}){suffix}")
        if str(cand.resolve()).lower() == str(src.resolve()).lower() or not cand.exists():
            return cand
        n += 1


def _apply_track_edits_for_file(
    mkv_path: Path,
    info: MkvFileInfo,
    track_edits: list[dict[str, Any]],
    mkvpropedit_path: str,
    log_cb: LogCallback | None = None,
) -> list[dict[str, Any]]:
    applied_items: list[dict[str, Any]] = []
    for edit in track_edits:
        ttype = str(edit.get("track_type") or "").strip().lower()
        tindex = edit.get("type_index")
        lang_code = str(edit.get("lang_code") or "").strip().lower()

        target_track: MkvTrack | None = None
        if tindex is not None:
            target_track = next(
                (tr for tr in info.tracks if tr.track_type == ttype and tr.type_index == int(tindex)),
                None,
            )
        if target_track is None and lang_code:
            target_track = next(
                (tr for tr in info.tracks if tr.track_type == ttype and tr.language.lower() == lang_code),
                None,
            )
        if target_track is None:
            continue

        params: dict[str, Any] = {"track_number": target_track.number}
        for k in ("name", "flag_commentary", "flag_visual_impaired", "flag_forced", "flag_default"):
            if edit.get(k) is not None:
                params[k] = edit[k]

        try:
            _run_mkvpropedit_track(mkvpropedit_path, mkv_path, params)
            msg = f"Updated {ttype} track @{target_track.number} in {mkv_path.name}"
            if log_cb:
                log_cb(
                    msg,
                    f"file={mkv_path.name} track=@{target_track.number} params={params}",
                    "success",
                    "rip",
                )
            applied_items.append(
                {
                    "file": str(mkv_path),
                    "track_number": target_track.number,
                    "status": "applied",
                    "message": msg,
                }
            )
        except Exception as exc:
            msg = f"Failed to update track @{target_track.number} in {mkv_path.name}: {exc}"
            if log_cb:
                log_cb(msg, str(exc), "error", "rip")
            applied_items.append(
                {
                    "file": str(mkv_path),
                    "track_number": target_track.number,
                    "status": "error",
                    "message": msg,
                }
            )
    return applied_items


def apply_post_rip_track_edits(
    ripped_files: list[Path],
    title_mappings: list[dict[str, Any]],
    mkvmerge_path: str = "mkvmerge",
    mkvpropedit_path: str = "mkvpropedit",
    log_cb: LogCallback | None = None,
) -> list[dict[str, Any]]:
    """Apply user-configured audio/subtitle track names and flags to freshly ripped MKVs."""
    applied_items: list[dict[str, Any]] = []
    if not ripped_files or not title_mappings:
        return applied_items

    mappings_with_edits = [m for m in title_mappings if m.get("track_edits")]
    if not mappings_with_edits:
        return applied_items

    for raw_path in ripped_files:
        mkv_path = Path(raw_path)
        if not mkv_path.is_file() or mkv_path.suffix.lower() != ".mkv":
            continue

        info = inspect_mkv(mkv_path, mkvmerge_path=mkvmerge_path)
        matched_map = _match_mapping_for_ripped_file(mkv_path, mappings_with_edits, info.duration_sec)
        if not matched_map or not matched_map.get("track_edits"):
            continue
        applied_items.extend(
            _apply_track_edits_for_file(mkv_path, info, matched_map["track_edits"], mkvpropedit_path, log_cb=log_cb)
        )

    return applied_items


def finalize_ripped_files(
    ripped_files: list[Path],
    dest_dir: str | Path,
    title_mappings: list[dict[str, Any]],
    media_type: str = "",
    selected_title: str = "",
    selected_year: str = "",
    mkvmerge_path: str = "mkvmerge",
    mkvpropedit_path: str = "mkvpropedit",
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Apply track edits, set container titles, rename main/menu items, and sort into Plex folders."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    inspected: list[tuple[Path, MkvFileInfo, dict[str, Any] | None]] = []
    for raw_path in ripped_files:
        mkv_path = Path(raw_path)
        if not mkv_path.is_file() or mkv_path.suffix.lower() != ".mkv":
            continue
        info = inspect_mkv(mkv_path, mkvmerge_path=mkvmerge_path)
        matched = _match_mapping_for_ripped_file(mkv_path, title_mappings, info.duration_sec)
        inspected.append((mkv_path, info, matched))

    if not inspected:
        return {"files": [], "renamed_files": [], "track_edits_applied": []}

    # Substep 2/3: Apply track tags & names
    track_edits_applied: list[dict[str, Any]] = []
    total_files = len(inspected)
    for idx, (mkv_path, info, matched) in enumerate(inspected, start=1):
        if progress_cb:
            progress_cb(
                {
                    "stage": "tagging",
                    "substep": 2,
                    "substeps": 3,
                    "step": idx,
                    "steps": total_files,
                    "total_pct": round(idx * 100 / max(total_files, 1), 1),
                    "message": f"Applying track names & flags ({mkv_path.name})...",
                }
            )
        if matched and matched.get("track_edits"):
            track_edits_applied.extend(
                _apply_track_edits_for_file(mkv_path, info, matched["track_edits"], mkvpropedit_path, log_cb=log_cb)
            )

    # Substep 3/3: Rename main feature & menu items + set MKV container titles + move to Plex folders
    has_explicit_main = any(
        matched
        and (
            bool(matched.get("is_main_feature"))
            or matched.get("role_guess") == "main_feature"
            or is_play_main_label(str(matched.get("menu_label") or ""))
        )
        for _, _, matched in inspected
    )
    longest_idx = -1
    if not has_explicit_main and media_type != "tv":
        best_dur = 0.0
        for i, (_, info, _) in enumerate(inspected):
            if info.duration_sec >= 2400 and info.duration_sec > best_dur:
                best_dur = info.duration_sec
                longest_idx = i

    folder_name = dest.name
    final_paths: list[Path] = []
    renamed_files: list[dict[str, Any]] = []

    for i, (mkv_path, info, matched) in enumerate(inspected):
        m = matched or {}
        force_main = (not has_explicit_main) and (i == longest_idx)
        if m:
            spec = compute_target_spec_for_mapping(
                m,
                dest_dir=dest,
                media_type=media_type,
                selected_title=selected_title,
                selected_year=selected_year,
                force_main=force_main,
            )
        else:
            spec = compute_target_spec_for_mapping(
                {"output_filename": mkv_path.name, "title_id": 0},
                dest_dir=dest,
                media_type=media_type,
                selected_title=selected_title,
                selected_year=selected_year,
                force_main=force_main,
            )

        is_main = bool(spec["is_main"])
        sub_folder = str(spec["sub_folder"] or "")
        target_dir = (dest / sub_folder) if sub_folder else dest
        target_fname = str(spec["target_filename"] or mkv_path.name)
        target_path = target_dir / target_fname
        container_title = str(spec["container_title"] or "").strip() or None

        if progress_cb:
            progress_cb(
                {
                    "stage": "renaming",
                    "substep": 3,
                    "substeps": 3,
                    "step": i + 1,
                    "steps": total_files,
                    "total_pct": round((i + 1) * 100 / max(total_files, 1), 1),
                    "message": f"Renaming & organizing ({mkv_path.name})...",
                }
            )

        final_target = _non_colliding_path(target_path, mkv_path)
        if container_title and (info.container_title or "").strip() != container_title:
            try:
                _run_mkvpropedit_title(mkvpropedit_path, mkv_path, container_title)
            except Exception as exc:
                if log_cb:
                    log_cb(
                        f"Could not set container title on '{mkv_path.name}': {exc}",
                        str(exc),
                        "warn",
                        "rip",
                    )

        moved_to = mkv_path
        if str(final_target.resolve()).lower() != str(mkv_path.resolve()).lower():
            _safe_move(mkv_path, final_target)
            moved_to = final_target
            if log_cb:
                rel_dest = moved_to.relative_to(dest) if moved_to.is_relative_to(dest) else moved_to.name
                log_cb(
                    f"Organized '{mkv_path.name}' -> '{rel_dest}'"
                    + (f" (title: '{container_title}')" if container_title else ""),
                    f"src={mkv_path} dest={moved_to} title={container_title!r} is_main={is_main}",
                    "info",
                    "rip",
                )
        elif container_title and log_cb:
            log_cb(
                f"Verified '{moved_to.name}' (title: '{container_title}').",
                f"file={moved_to} title={container_title!r}",
                "info",
                "rip",
            )

        final_paths.append(moved_to)
        renamed_files.append(
            {
                "from": str(mkv_path),
                "to": str(moved_to),
                "title": container_title or "",
                "is_main": is_main,
            }
        )

    return {
        "files": final_paths,
        "renamed_files": renamed_files,
        "track_edits_applied": track_edits_applied,
    }
