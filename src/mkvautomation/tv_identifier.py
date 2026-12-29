"""TV show auditing, deterministic cleanup, and Gemini multimodal episode identification."""

from __future__ import annotations

import base64
import json
import os
import re
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx

from mkvautomation.activity_log import LogCallback
from mkvautomation.ai_client import (
    call_ollama_chat_json,
    compute_frame_timestamps,
    extract_video_keyframes_b64,
)
from mkvautomation.metadata_client import normalize_plex_edition, sanitize_windows_filename
from mkvautomation.mkv_inspector import inspect_mkv
from mkvautomation.models import TvEpisodeAnalysis, TvShowAudit
from mkvautomation.subprocess_utils import no_window_kwargs
from mkvautomation.thumbnails import generate_thumbnails

EXTRAS_DIR_NAMES = {
    "behind the scenes",
    "deleted scenes",
    "featurettes",
    "interviews",
    "scenes",
    "special features",
    "specials",
    "trailers",
    "shorts",
    "other",
    "backup",
    "bonus",
    "bonus features",
}

EP_CODE_RE = re.compile(r"S(\d{1,2})E(\d{1,2})", re.IGNORECASE)
SEASON_DIR_RE = re.compile(r"Season\s*(\d{1,2})", re.IGNORECASE)
MAKEMKV_SUFFIX_RE = re.compile(r"(?:[-_][A-Za-z]?\d*)?_t\d+$", re.IGNORECASE)
EDITION_RE = re.compile(r"\s*\{edition[^}]*\}", re.IGNORECASE)


def is_extras_relpath(rel_path: str) -> bool:
    parts = [p.lower() for p in Path(rel_path).parts[:-1]]
    return any(p in EXTRAS_DIR_NAMES for p in parts)


def parse_episode_filename(
    stem: str,
) -> tuple[int | None, int | None, str | None, str | None, bool]:
    """Parse (season, episode, parsed_title, edition, has_makemkv_suffix) from stem."""
    has_suffix = bool(MAKEMKV_SUFFIX_RE.search(stem))
    cleaned = MAKEMKV_SUFFIX_RE.sub("", stem).strip()

    edition: str | None = None
    ed_m = EDITION_RE.search(cleaned)
    if ed_m:
        edition = normalize_plex_edition(ed_m.group(0))
        cleaned = EDITION_RE.sub("", cleaned).strip()

    m = EP_CODE_RE.search(cleaned)
    if not m:
        return None, None, None, edition, has_suffix

    season = int(m.group(1))
    episode = int(m.group(2))
    after = cleaned[m.end() :].strip()
    after = re.sub(r"^[-\s]+", "", after)
    after = re.sub(r"[-\s]+$", "", after).strip()
    return season, episode, after or None, edition, has_suffix


def build_expected_episode_names(
    show_name: str,
    season: int,
    episode: int,
    episode_title: str | None,
    edition: str | None = None,
) -> tuple[str, str]:
    """Return (sanitized_filename_with_ext, canonical_container_title) in Plex format."""
    code = f"S{season:02d}E{episode:02d}"
    base_title = f"{show_name.strip()} - {code}"
    if episode_title:
        clean_ep = re.sub(r"\s+", " ", episode_title).strip()
        if clean_ep:
            base_title = f"{base_title} - {clean_ep}"
    if edition:
        norm_ed = normalize_plex_edition(edition)
        base_title = f"{base_title} {norm_ed}"
    filename = f"{sanitize_windows_filename(base_title)}.mkv"
    return filename, base_title


def list_tv_season_folders(show_dir: str | Path) -> list[dict[str, Any]]:
    """List non-extras immediate season folders inside a TV show directory."""
    root = Path(show_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"TV show directory not found: {root}")
    folders: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        if entry.name.lower() in EXTRAS_DIR_NAMES:
            continue
        sm = SEASON_DIR_RE.search(entry.name)
        snum = int(sm.group(1)) if sm else None
        mkv_count = 0
        for dirpath, _, filenames in os.walk(entry):
            rel = str(Path(dirpath).relative_to(root))
            if any(part.lower() in EXTRAS_DIR_NAMES for part in Path(rel).parts):
                continue
            mkv_count += sum(1 for f in filenames if f.lower().endswith(".mkv"))
        folders.append(
            {
                "name": entry.name,
                "path": str(entry),
                "season_number": snum,
                "mkv_count": mkv_count,
            }
        )
    folders.sort(key=lambda x: (x["season_number"] is None, x["season_number"] or 999, x["name"].lower()))
    return folders


def audit_tv_show(
    show_dir: str | Path,
    canonical_show_name: str | None = None,
    tmdb_episodes_by_season: dict[int, list[dict[str, Any]]] | None = None,
    mkvmerge_path: str = "mkvmerge",
    ffprobe_path: str = "ffprobe",
    ffmpeg_path: str = "ffmpeg",
    generate_thumbs: bool = False,
    season_folder: str | None = None,
    log_cb: LogCallback | None = None,
) -> TvShowAudit:
    """Audit a TV show directory (or one season_folder) for Plex naming & unnamed episodes."""
    root = Path(show_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"TV show directory not found: {root}")

    scan_root = root
    if season_folder:
        sf_path = Path(season_folder)
        scan_root = sf_path if sf_path.is_absolute() else (root / season_folder)
        if not scan_root.is_dir():
            raise FileNotFoundError(f"Season folder not found: {scan_root}")

    show_name = canonical_show_name or root.name
    if log_cb:
        scope_label = f"{show_name} / {scan_root.name}" if season_folder else show_name
        log_cb(
            f"Scanning TV show '{scope_label}'...",
            f"audit_tv_show dir={root} scan_root={scan_root} season_folder={season_folder!r} tmdb_seasons={sorted(tmdb_episodes_by_season.keys()) if tmdb_episodes_by_season else []}",
            "info",
            "tv",
        )
    tmdb_lookup: dict[tuple[int, int], dict[str, Any]] = {}
    if tmdb_episodes_by_season:
        for snum, eps in tmdb_episodes_by_season.items():
            for ep in eps:
                enum = ep.get("episode_number")
                if enum is not None:
                    tmdb_lookup[(int(snum), int(enum))] = ep

    candidate_paths: list[tuple[Path, str]] = []
    for dirpath, _, filenames in os.walk(scan_root):
        for fname in sorted(filenames):
            if not fname.lower().endswith(".mkv"):
                continue
            fpath = Path(dirpath) / fname
            rel = str(fpath.relative_to(root))
            if is_extras_relpath(rel):
                continue
            candidate_paths.append((fpath, rel))

    if log_cb:
        log_cb(
            f"Found {len(candidate_paths)} episode/disc MKV files in '{show_name}'. Inspecting metadata...",
            f"mkvmerge -J count={len(candidate_paths)} (excluding extras folders)",
            "info",
            "tv",
        )

    raw_items: list[tuple[Path, str, Any]] = []
    total_c = len(candidate_paths)
    for idx_f, (fpath, rel) in enumerate(candidate_paths, start=1):
        try:
            info = inspect_mkv(fpath, mkvmerge_path=mkvmerge_path, ffprobe_path=ffprobe_path)
        except Exception as exc:
            if log_cb:
                log_cb(f"Failed to inspect '{rel}'.", f"{fpath}: {exc}", "warn", "tv")
            continue
        raw_items.append((fpath, rel, info))
        if log_cb and (total_c <= 20 or idx_f == 1 or idx_f % 10 == 0 or idx_f == total_c):
            log_cb(
                f"Inspected {idx_f}/{total_c} files in '{show_name}'...",
                f"file={rel!r} dur={info.duration_sec}s title={info.container_title!r}",
                "info",
                "tv",
            )

    named_durations = [
        info.duration_sec
        for fpath, _, info in raw_items
        if EP_CODE_RE.search(fpath.stem) and info.duration_sec > 60
    ]
    median_dur = statistics.median(named_durations) if named_durations else 0.0

    episodes: list[TvEpisodeAnalysis] = []
    counts = {"clean": 0, "needs_metadata_fix": 0, "unnamed": 0, "extra_or_short": 0, "play_all": 0}

    for fpath, rel, info in raw_items:
        season, episode, parsed_ep_title, edition, has_suffix = parse_episode_filename(fpath.stem)
        if season is not None and episode is not None:
            tmdb_ep = tmdb_lookup.get((season, episode))
            ep_title = (tmdb_ep.get("name") if tmdb_ep else None) or parsed_ep_title
            expected_fname, expected_ctitle = build_expected_episode_names(
                show_name, season, episode, ep_title, edition=edition
            )
            reasons: list[str] = []
            if has_suffix:
                reasons.append("MakeMKV suffix in filename")
            if fpath.name != expected_fname:
                reasons.append("filename does not match standard format")
            if (info.container_title or "") != expected_ctitle:
                reasons.append(f"container title mismatch ({info.container_title!r})")

            status = "needs_metadata_fix" if reasons else "clean"
            counts[status] += 1
            episodes.append(
                TvEpisodeAnalysis(
                    path=str(fpath),
                    filename=fpath.name,
                    rel_path=rel,
                    duration_sec=info.duration_sec,
                    size_bytes=info.size_bytes,
                    container_title=info.container_title,
                    status=status,  # type: ignore[arg-type]
                    parsed_season=season,
                    parsed_episode=episode,
                    edition=edition,
                    suggested_season=season,
                    suggested_episode=episode,
                    suggested_episode_title=ep_title,
                    suggested_filename=expected_fname,
                    suggested_container_title=expected_ctitle,
                    confidence="high",
                    reason="; ".join(reasons) if reasons else "Matches standard format",
                )
            )
        else:
            # Unnamed episode: check duration against median if available
            status = "unnamed"
            reason = "No SxxExx code in filename"
            if median_dur > 0 and info.duration_sec > 0:
                if info.duration_sec < median_dur * 0.55:
                    status = "extra_or_short"
                    reason = f"Short clip ({round(info.duration_sec/60, 1)}m vs {round(median_dur/60, 1)}m median)"
                elif info.duration_sec > median_dur * 1.85:
                    status = "play_all"
                    reason = f"Long / Play-All title ({round(info.duration_sec/60, 1)}m vs {round(median_dur/60, 1)}m median)"

            # Hint season from parent folder (e.g., Season 02)
            season_hint: int | None = None
            for part in Path(rel).parts:
                sm = SEASON_DIR_RE.search(part)
                if sm:
                    season_hint = int(sm.group(1))
                    break

            thumbs: list[str] = []
            if generate_thumbs and status == "unnamed":
                thumbs = generate_thumbnails(fpath, info.duration_sec, ffmpeg_path=ffmpeg_path, count=2)

            counts[status] += 1
            episodes.append(
                TvEpisodeAnalysis(
                    path=str(fpath),
                    filename=fpath.name,
                    rel_path=rel,
                    duration_sec=info.duration_sec,
                    size_bytes=info.size_bytes,
                    container_title=info.container_title,
                    status=status,  # type: ignore[arg-type]
                    suggested_season=season_hint,
                    confidence="low",
                    reason=reason,
                    thumbnails=thumbs,
                )
            )

    if log_cb:
        log_cb(
            f"TV audit complete for '{show_name}': {counts['clean']} clean, {counts['needs_metadata_fix']} need title/suffix fix, {counts['unnamed']} unnamed.",
            f"tv_summary={counts}",
            "success",
            "tv",
        )

    return TvShowAudit(
        show_dir=str(root),
        show_name=show_name,
        episodes=episodes,
        summary=counts,
    )


def identify_episode_with_gemini(
    video_path: str | Path,
    show_name: str,
    candidate_episodes: list[dict[str, Any]],
    gemini_api_key: str,
    gemini_model: str = "gemini-2.5-flash",
    ffmpeg_path: str = "ffmpeg",
    duration_sec: float = 0.0,
    frame_count: int = 6,
    obfuscate_filename: bool = False,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Extract keyframes + a short 360p audio/video clip and ask Gemini to identify the episode."""
    if not gemini_api_key.strip():
        raise ValueError("Gemini API key is not configured.")
    vp = Path(video_path)
    if not vp.is_file():
        raise FileNotFoundError(f"Video file not found: {vp}")

    n_frames = max(1, min(20, int(frame_count)))
    clip_start = 180 if duration_sec >= 600 else max(15, int(duration_sec * 0.15))
    frame_times = compute_frame_timestamps(duration_sec, n_frames)

    if log_cb:
        log_cb(
            f"Extracting {len(frame_times)} frame(s) & 25s clip from '{vp.name}' for Gemini...",
            f"ffmpeg clip_start={clip_start}s frame_count={n_frames} obfuscate={obfuscate_filename} path={vp}",
            "info",
            "gemini",
        )

    parts: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mkvauto_gem_") as tmp:
        tmp_dir = Path(tmp)
        # Extract 3 opening keyframes (for title cards / cold opens)
        for i, ts in enumerate(frame_times):
            if duration_sec > 0 and ts >= duration_sec:
                continue
            img_path = tmp_dir / f"frame_{i}.jpg"
            subprocess.run(
                [
                    ffmpeg_path,
                    "-y",
                    "-ss",
                    str(ts),
                    "-i",
                    str(vp),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=480:-1",
                    "-q:v",
                    "5",
                    str(img_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
                **no_window_kwargs(),
            )
            if img_path.exists() and img_path.stat().st_size > 0:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(img_path.read_bytes()).decode("ascii"),
                        }
                    }
                )

        # Extract a compact 25-second 360p MP4 clip with audio
        clip_path = tmp_dir / "sample.mp4"
        subprocess.run(
            [
                ffmpeg_path,
                "-y",
                "-ss",
                str(clip_start),
                "-t",
                "25",
                "-i",
                str(vp),
                "-vf",
                "scale=640:-2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "30",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-ac",
                "1",
                str(clip_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
            **no_window_kwargs(),
        )
        if clip_path.exists() and clip_path.stat().st_size > 0:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "video/mp4",
                        "data": base64.b64encode(clip_path.read_bytes()).decode("ascii"),
                    }
                }
            )

    if not parts:
        raise RuntimeError("Failed to extract video frames/clip for Gemini analysis.")

    ep_lines = []
    for ep in candidate_episodes:
        snum = ep.get("season_number", "?")
        enum = ep.get("episode_number", "?")
        ename = ep.get("name", "")
        ov = (ep.get("overview") or "")[:200]
        ep_lines.append(f"- S{int(snum):02d}E{int(enum):02d}: {ename} — {ov}")

    file_hint = (
        "video_file.mkv (filename intentionally hidden — identify solely from visual frames/clip and duration)"
        if obfuscate_filename
        else vp.name
    )
    prompt = (
        f"You are identifying an episode of the TV show '{show_name}'.\n"
        f"File name hint: '{file_hint}' (duration ~{round(duration_sec / 60, 1)} min).\n"
        "Use the attached frames (looking for title cards, credits, or recognizable scenes) "
        "and the 25-second audio+video clip to determine which episode this is from the candidate list below.\n\n"
        "Candidate episodes:\n"
        + ("\n".join(ep_lines) if ep_lines else "(No candidate list provided — identify season/episode/title directly if recognizable.)")
        + "\n\nRespond ONLY with JSON matching: "
        '{"season": int, "episode": int, "episode_title": str, "confidence": "high"|"medium"|"low", "reasoning": str}'
    )
    parts.append({"text": prompt})

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    if log_cb:
        total_b64 = sum(len(p["inline_data"]["data"]) for p in parts if "inline_data" in p)
        log_cb(
            f"Sending clip to Gemini ({gemini_model}) to match against {len(candidate_episodes)} candidate episode(s)...",
            f"POST {url} parts={len(parts)} b64_chars={total_b64}",
            "info",
            "gemini",
        )
    with httpx.Client(timeout=90.0) as client:
        resp = client.post(
            url,
            headers={"x-goog-api-key": gemini_api_key.strip()},
            json=payload,
        )
        resp.raise_for_status()
        body = resp.json()

    text = (
        body.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "{}")
    )
    parsed = json.loads(text)
    result = {
        "season": parsed.get("season"),
        "episode": parsed.get("episode"),
        "episode_title": parsed.get("episode_title"),
        "confidence": parsed.get("confidence", "medium"),
        "reasoning": parsed.get("reasoning", ""),
    }
    if log_cb:
        log_cb(
            f"Gemini matched '{vp.name}' -> S{int(result['season'] or 0):02d}E{int(result['episode'] or 0):02d} '{result.get('episode_title') or ''}' ({result['confidence']}).",
            f"gemini_json={json.dumps(result)}",
            "success",
            "gemini",
        )
    return result


def identify_episode_with_ollama(
    video_path: str | Path,
    show_name: str,
    candidate_episodes: list[dict[str, Any]],
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    ffmpeg_path: str = "ffmpeg",
    duration_sec: float = 0.0,
    frame_count: int = 6,
    obfuscate_filename: bool = False,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Extract keyframes across the episode and ask local Ollama (gemma4:12b) to identify it."""
    vp = Path(video_path)
    if not vp.is_file():
        raise FileNotFoundError(f"Video file not found: {vp}")

    n_frames = max(1, min(20, int(frame_count)))
    if log_cb:
        log_cb(
            f"Extracting {n_frames} keyframe(s) from '{vp.name}' for local LLM ({ollama_model})...",
            f"ffmpeg extract_video_keyframes_b64 path={vp} dur={duration_sec}s frame_count={n_frames} obfuscate={obfuscate_filename}",
            "info",
            "ollama",
        )

    images_b64 = extract_video_keyframes_b64(
        vp, duration_sec=duration_sec, ffmpeg_path=ffmpeg_path, frame_count=n_frames
    )
    if not images_b64:
        raise RuntimeError("Failed to extract video frames for local LLM analysis.")

    ep_lines = []
    for ep in candidate_episodes:
        snum = ep.get("season_number", "?")
        enum = ep.get("episode_number", "?")
        ename = ep.get("name", "")
        ov = (ep.get("overview") or "")[:200]
        ep_lines.append(f"- S{int(snum):02d}E{int(enum):02d}: {ename} — {ov}")

    file_hint = (
        "video_file.mkv (filename intentionally hidden — identify solely from visual frames and duration)"
        if obfuscate_filename
        else vp.name
    )
    system_prompt = (
        "You are a television episode classifier. Always reply with a single valid JSON object."
    )
    user_prompt = (
        f"You are identifying an episode of the TV show '{show_name}'.\n"
        f"File name hint: '{file_hint}' (duration ~{round(duration_sec / 60, 1)} min).\n"
        "Examine the attached frames (opening title cards, cold open, and scenes across the episode) "
        "and match them to one of the candidate episodes below.\n\n"
        "Candidate episodes:\n"
        + ("\n".join(ep_lines) if ep_lines else "(No candidate list provided — identify season/episode/title directly if recognizable.)")
        + "\n\nRespond ONLY with JSON matching: "
        '{"season": int, "episode": int, "episode_title": str, "confidence": "high"|"medium"|"low", "reasoning": str}'
    )

    parsed = call_ollama_chat_json(
        base_url=ollama_base_url,
        model=ollama_model,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        images_b64=images_b64,
        api_key=ollama_api_key,
        log_cb=log_cb,
        stage="ollama",
    )
    result = {
        "season": parsed.get("season"),
        "episode": parsed.get("episode"),
        "episode_title": parsed.get("episode_title"),
        "confidence": parsed.get("confidence", "medium"),
        "reasoning": parsed.get("reasoning", ""),
        "provider": "ollama",
        "model": ollama_model,
    }
    if log_cb:
        log_cb(
            f"Local LLM ({ollama_model}) matched '{vp.name}' -> S{int(result['season'] or 0):02d}E{int(result['episode'] or 0):02d} '{result.get('episode_title') or ''}' ({result['confidence']}).",
            f"ollama_json={json.dumps(result)}",
            "success",
            "ollama",
        )
    return result


def identify_episode_with_ai(
    video_path: str | Path,
    show_name: str,
    candidate_episodes: list[dict[str, Any]],
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    ffmpeg_path: str = "ffmpeg",
    duration_sec: float = 0.0,
    frame_count: int = 6,
    obfuscate_filename: bool = False,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Dispatch TV episode identification to local Ollama or cloud Gemini."""
    chosen = (provider or "ollama").strip().lower()
    if chosen == "gemini":
        res = identify_episode_with_gemini(
            video_path=video_path,
            show_name=show_name,
            candidate_episodes=candidate_episodes,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            ffmpeg_path=ffmpeg_path,
            duration_sec=duration_sec,
            frame_count=frame_count,
            obfuscate_filename=obfuscate_filename,
            log_cb=log_cb,
        )
        res["provider"] = "gemini"
        res["model"] = gemini_model
        return res
    return identify_episode_with_ollama(
        video_path=video_path,
        show_name=show_name,
        candidate_episodes=candidate_episodes,
        ollama_base_url=ollama_base_url,
        ollama_model=ollama_model,
        ollama_api_key=ollama_api_key,
        ffmpeg_path=ffmpeg_path,
        duration_sec=duration_sec,
        frame_count=frame_count,
        obfuscate_filename=obfuscate_filename,
        log_cb=log_cb,
    )
