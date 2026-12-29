"""MKV inspection and track classification (commentary, audio description, forced subs)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from mkvautomation.models import DiscTitle, MkvFileInfo, MkvTrack, TrackSuggestion
from mkvautomation.subprocess_utils import no_window_kwargs


def _parse_int(val: object) -> int | None:
    if val is None:
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _ffprobe_subtitle_frames(path: str | Path, ffprobe_path: str) -> dict[int, int]:
    """Fallback lookup of subtitle frame counts by 0-based stream index via ffprobe."""
    try:
        out = subprocess.check_output(
            [
                ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index:stream_tags=NUMBER_OF_FRAMES,NUMBER_OF_FRAMES-eng",
                "-of",
                "json",
                str(path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            **no_window_kwargs(),
        )
        data = json.loads(out)
    except Exception:
        return {}
    counts: dict[int, int] = {}
    for s in data.get("streams", []):
        idx = s.get("index")
        tags = s.get("tags", {}) or {}
        n = _parse_int(tags.get("NUMBER_OF_FRAMES") or tags.get("NUMBER_OF_FRAMES-eng"))
        if idx is not None and n is not None:
            counts[int(idx)] = n
    return counts


def inspect_mkv(
    path: str | Path,
    mkvmerge_path: str = "mkvmerge",
    ffprobe_path: str = "ffprobe",
) -> MkvFileInfo:
    """Inspect an MKV file via mkvmerge -J (with ffprobe frame-count fallback if needed)."""
    p = Path(path)
    out = subprocess.check_output(
        [mkvmerge_path, "-J", str(p)],
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        **no_window_kwargs(),
    )
    data = json.loads(out)
    cprops = data.get("container", {}).get("properties", {}) or {}
    dur_ns = cprops.get("duration") or 0
    duration_sec = round(float(dur_ns) / 1e9, 2) if dur_ns else 0.0

    type_counters = {"video": 0, "audio": 0, "subtitles": 0, "other": 0}
    tracks: list[MkvTrack] = []
    need_ffprobe_subs = False

    for raw in data.get("tracks", []):
        ttype = raw.get("type", "other")
        if ttype not in ("video", "audio", "subtitles"):
            ttype = "other"
        type_counters[ttype] += 1
        props = raw.get("properties", {}) or {}
        frames = _parse_int(
            props.get("tag_number_of_frames") or props.get("number_of_frames")
        )
        if ttype == "subtitles" and frames is None:
            need_ffprobe_subs = True
        tracks.append(
            MkvTrack(
                id=int(raw["id"]),
                number=int(props.get("number") or (int(raw["id"]) + 1)),
                type_index=type_counters[ttype],
                track_type=ttype,  # type: ignore[arg-type]
                codec=str(raw.get("codec") or ""),
                language=str(props.get("language") or "und"),
                track_name=props.get("track_name"),
                default_track=bool(props.get("default_track", False)),
                forced_track=bool(props.get("forced_track", False)),
                flag_commentary=props.get("flag_commentary"),
                flag_visual_impaired=props.get("flag_visual_impaired"),
                flag_hearing_impaired=props.get("flag_hearing_impaired"),
                audio_channels=_parse_int(props.get("audio_channels")),
                frame_count=frames,
                uid=_parse_int(props.get("uid")),
            )
        )

    if need_ffprobe_subs and ffprobe_path:
        sub_counts = _ffprobe_subtitle_frames(p, ffprobe_path)
        for tr in tracks:
            if tr.track_type == "subtitles" and tr.frame_count is None and tr.id in sub_counts:
                tr.frame_count = sub_counts[tr.id]

    return MkvFileInfo(
        path=str(p),
        filename=p.name,
        size_bytes=p.stat().st_size if p.exists() else 0,
        container_title=cprops.get("title"),
        duration_sec=duration_sec,
        writing_application=cprops.get("writing_application"),
        tracks=tracks,
    )


def analyze_tracks(
    info: MkvFileInfo,
    disc_title: DiscTitle | None = None,
) -> list[TrackSuggestion]:
    """Generate audio commentary / AD and forced-subtitle suggestions."""
    suggestions: list[TrackSuggestion] = []
    audio_tracks = [t for t in info.tracks if t.track_type == "audio"]
    sub_tracks = [t for t in info.tracks if t.track_type == "subtitles"]

    disc_audio = [s for s in disc_title.streams if s.stream_type == "audio"] if disc_title else []
    disc_subs = [s for s in disc_title.streams if s.stream_type == "subtitles"] if disc_title else []

    has_surround_eng = any(
        t.language in ("eng", "en", "und") and (t.audio_channels or 0) >= 6 for t in audio_tracks
    )

    for idx, tr in enumerate(audio_tracks):
        dstream = disc_audio[idx] if idx < len(disc_audio) else None
        cur_name = (tr.track_name or "").strip()
        cur_lower = cur_name.lower()

        if dstream and dstream.is_commentary:
            needs_name = "comment" not in cur_lower
            needs_flag = tr.flag_commentary is not True
            if needs_name or needs_flag:
                suggestions.append(
                    TrackSuggestion(
                        track_id=tr.id,
                        track_number=tr.number,
                        type_index=tr.type_index,
                        track_type="audio",
                        language=tr.language,
                        codec=tr.codec,
                        channels=tr.audio_channels,
                        current_name=tr.track_name,
                        current_default=tr.default_track,
                        current_commentary=tr.flag_commentary,
                        current_visual_impaired=tr.flag_visual_impaired,
                        suggested_name="Director Commentary" if needs_name else tr.track_name,
                        suggested_commentary=True,
                        confidence="high",
                        reason="Disc metadata (MakeMKV/IFO) flags this track as Director Commentary",
                        auto_enable=True,
                    )
                )
            continue

        if dstream and dstream.is_visual_impaired:
            needs_name = "description" not in cur_lower and "visual" not in cur_lower
            needs_flag = tr.flag_visual_impaired is not True
            if needs_name or needs_flag:
                suggestions.append(
                    TrackSuggestion(
                        track_id=tr.id,
                        track_number=tr.number,
                        type_index=tr.type_index,
                        track_type="audio",
                        language=tr.language,
                        codec=tr.codec,
                        channels=tr.audio_channels,
                        current_name=tr.track_name,
                        current_default=tr.default_track,
                        current_commentary=tr.flag_commentary,
                        current_visual_impaired=tr.flag_visual_impaired,
                        suggested_name="Audio Description" if needs_name else tr.track_name,
                        suggested_visual_impaired=True,
                        confidence="high",
                        reason="Disc metadata (MakeMKV/IFO) flags this track as Visually Impaired / Audio Description",
                        auto_enable=True,
                    )
                )
            continue

        # Already named commentary in MKV, ensure flag-commentary is set
        if "comment" in cur_lower and tr.flag_commentary is not True:
            suggestions.append(
                TrackSuggestion(
                    track_id=tr.id,
                    track_number=tr.number,
                    type_index=tr.type_index,
                    track_type="audio",
                    language=tr.language,
                    codec=tr.codec,
                    channels=tr.audio_channels,
                    current_name=tr.track_name,
                    current_default=tr.default_track,
                    current_commentary=tr.flag_commentary,
                    suggested_name=tr.track_name,
                    suggested_commentary=True,
                    confidence="high",
                    reason="Track name indicates commentary, but Matroska flag-commentary is unset",
                    auto_enable=True,
                )
            )
            continue

        # Heuristic candidate for Blu-ray or unmarked DVD: extra non-default English 1ch/2ch track alongside 5.1/7.1
        if (
            tr.language in ("eng", "en")
            and (tr.audio_channels or 2) <= 2
            and not tr.default_track
            and has_surround_eng
            and not any(k in cur_lower for k in ("comment", "description", "visual", "hearing", "original"))
        ):
            suggestions.append(
                TrackSuggestion(
                    track_id=tr.id,
                    track_number=tr.number,
                    type_index=tr.type_index,
                    track_type="audio",
                    language=tr.language,
                    codec=tr.codec,
                    channels=tr.audio_channels,
                    current_name=tr.track_name,
                    current_default=tr.default_track,
                    current_commentary=tr.flag_commentary,
                    suggested_name="Director Commentary",
                    suggested_commentary=True,
                    confidence="medium",
                    reason="Non-default English stereo/mono track alongside 5.1/7.1 surround — preview in VLC to confirm commentary or Audio Description",
                    auto_enable=False,
                )
            )

    # Subtitle analysis (forced & commentary subtitles)
    eng_subs = [t for t in sub_tracks if t.language in ("eng", "en")]
    normal_counts: list[int] = []
    for idx, t in enumerate(sub_tracks):
        if t.language not in ("eng", "en"):
            continue
        dstream = disc_subs[idx] if idx < len(disc_subs) else None
        tname = (t.track_name or "").lower()
        if (dstream and dstream.is_commentary) or any(
            k in tname for k in ("comment", "factoid", "trivia")
        ):
            continue
        if t.frame_count is not None:
            normal_counts.append(t.frame_count)

    # Filter out super-high counts (>2500) if normal dialogue tracks (500..2500) exist
    dialogue_counts = [c for c in normal_counts if 500 <= c <= 2500]
    ref_max = max(dialogue_counts) if dialogue_counts else (max(normal_counts) if normal_counts else 0)

    for idx, tr in enumerate(sub_tracks):
        dstream = disc_subs[idx] if idx < len(disc_subs) else None
        cur_name = (tr.track_name or "").strip()
        cur_lower = cur_name.lower()

        if dstream and (dstream.stream_flags & 1 or dstream.ifo_ext in (13, 14, 15)):
            if "comment" not in cur_lower or tr.flag_commentary is not True:
                suggestions.append(
                    TrackSuggestion(
                        track_id=tr.id,
                        track_number=tr.number,
                        type_index=tr.type_index,
                        track_type="subtitles",
                        language=tr.language,
                        codec=tr.codec,
                        frame_count=tr.frame_count,
                        current_name=tr.track_name,
                        current_forced=tr.forced_track,
                        current_default=tr.default_track,
                        current_commentary=tr.flag_commentary,
                        suggested_name="Commentary Subtitles",
                        suggested_commentary=True,
                        confidence="high",
                        reason="Disc IFO/MakeMKV flags this subtitle track as commentary subtitles",
                        auto_enable=True,
                    )
                )
            continue

        if dstream and dstream.is_forced:
            if not tr.forced_track or not tr.default_track:
                suggestions.append(
                    TrackSuggestion(
                        track_id=tr.id,
                        track_number=tr.number,
                        type_index=tr.type_index,
                        track_type="subtitles",
                        language=tr.language,
                        codec=tr.codec,
                        frame_count=tr.frame_count,
                        current_name=tr.track_name,
                        current_forced=tr.forced_track,
                        current_default=tr.default_track,
                        suggested_name=tr.track_name or "Forced",
                        suggested_forced=True,
                        suggested_default=True,
                        confidence="high",
                        reason="Disc IFO flags this track as Forced subtitles",
                        auto_enable=True,
                    )
                )
            continue

        # Already marked forced, ensure default/name if needed (do not force-enable if already flagged)
        if tr.forced_track:
            continue

        # Heuristic: low frame count English subtitle track relative to full English subtitle track
        if (
            tr.language in ("eng", "en")
            and len(eng_subs) >= 2
            and tr.frame_count is not None
            and ref_max >= 400
            and 1 <= tr.frame_count <= max(150, int(0.15 * ref_max))
            and not any(k in cur_lower for k in ("comment", "factoid", "trivia"))
        ):
            pct = round((tr.frame_count / ref_max) * 100, 1)
            suggestions.append(
                TrackSuggestion(
                    track_id=tr.id,
                    track_number=tr.number,
                    type_index=tr.type_index,
                    track_type="subtitles",
                    language=tr.language,
                    codec=tr.codec,
                    frame_count=tr.frame_count,
                    current_name=tr.track_name,
                    current_forced=tr.forced_track,
                    current_default=tr.default_track,
                    suggested_name="Forced",
                    suggested_forced=True,
                    suggested_default=True,
                    confidence="medium",
                    reason=f"Low frame count: {tr.frame_count} vs {ref_max} frames ({pct}%) — likely Forced subtitles",
                    auto_enable=False,
                )
            )

    return suggestions
