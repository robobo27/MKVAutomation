"""Typed Pydantic data models for MKVAutomation."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class DriveStatus(BaseModel):
    drive_letter: str
    root_path: str
    loaded: bool = False
    volume_name: str = ""
    fs_type: str = ""
    serial: str = ""
    disc_type: str = ""  # "DVD", "Blu-ray", "Unknown", ""


class DiscStream(BaseModel):
    stream_id: int
    stream_type: Literal["video", "audio", "subtitles", "unknown"] = "unknown"
    name: str = ""
    lang_code: str = ""
    lang_name: str = ""
    codec: str = ""
    channels: int | None = None
    bitrate: str = ""
    stream_flags: int = 0  # MakeMKV SINFO attr 22
    ifo_ext: int | None = None
    ifo_ext_label: str = ""
    is_default: bool = False
    is_commentary: bool = False
    is_visual_impaired: bool = False
    is_forced: bool = False
    suggested_label: str = ""


class DvdMenuEntry(BaseModel):
    label: str
    menu_path: str = ""
    kind: str = "extra_clip"
    suggested_folder: str = ""
    vlc_title: int = 0
    vlc_chapter: int = 0
    duration_sec: float = 0.0
    duration_ms: int = 0
    duration_str: str = ""
    source_playlist: str = ""  # e.g. "00203.mpls" on Blu-ray
    source_clips: list[str] = Field(default_factory=list)  # e.g. ["01241.m2ts"]
    audio_count: int | None = None
    sub_count: int | None = None
    matched_makemkv_title_id: int | None = None
    match_diff_sec: float | None = None
    match_confidence: Literal["high", "medium", "low"] = "low"
    menu_thumb: str | None = None
    video_thumb: str | None = None


class DiscTitle(BaseModel):
    title_id: int
    duration_str: str = ""
    duration_sec: int = 0
    chapters: int = 0
    size_str: str = ""
    size_bytes: int = 0
    output_filename: str = ""
    source_filename: str = ""  # e.g. "00801.mpls" or "01241.m2ts" on Blu-ray
    segment_id: str = ""  # e.g. B1, C2
    group_prefix: str = ""  # e.g. B, C
    vts_number: int | None = None
    streams: list[DiscStream] = Field(default_factory=list)
    role_guess: Literal["main_feature", "trailer", "extra", "short"] = "extra"
    menu_label: str = ""
    menu_path: str = ""
    suggested_folder: str = ""
    suggested_filename: str = ""
    menu_match_diff_sec: float | None = None
    menu_match_confidence: str = ""


class DiscScanResult(BaseModel):
    disc_index: int = 0
    disc_type: str = ""
    volume_name: str = ""
    drive_root: str = ""
    titles: list[DiscTitle] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
    scanned_at: str = ""
    detected_media_type: Literal["movie", "tv", "unknown"] = "unknown"
    tmdb_movie_matches: list[dict[str, Any]] = Field(default_factory=list)
    tmdb_tv_matches: list[dict[str, Any]] = Field(default_factory=list)
    menu_entries: list[DvdMenuEntry] = Field(default_factory=list)
    menu_screens: list[dict[str, Any]] = Field(default_factory=list)


class MkvTrack(BaseModel):
    id: int  # 0-based mkvmerge track ID
    number: int  # 1-based Matroska track number (used with track:@N)
    type_index: int  # 1-based index within track type (used with track:a1 / track:s1)
    track_type: Literal["video", "audio", "subtitles", "other"] = "other"
    codec: str = ""
    language: str = "und"
    track_name: str | None = None
    default_track: bool = False
    forced_track: bool = False
    flag_commentary: bool | None = None
    flag_visual_impaired: bool | None = None
    flag_hearing_impaired: bool | None = None
    audio_channels: int | None = None
    frame_count: int | None = None
    uid: int | None = None


class MkvFileInfo(BaseModel):
    path: str
    filename: str
    size_bytes: int = 0
    container_title: str | None = None
    duration_sec: float = 0.0
    writing_application: str | None = None
    tracks: list[MkvTrack] = Field(default_factory=list)


class TrackSuggestion(BaseModel):
    track_id: int
    track_number: int
    type_index: int
    track_type: Literal["audio", "subtitles"]
    language: str = "und"
    codec: str = ""
    channels: int | None = None
    frame_count: int | None = None
    current_name: str | None = None
    current_forced: bool = False
    current_default: bool = False
    current_commentary: bool | None = None
    current_visual_impaired: bool | None = None
    suggested_name: str | None = None
    suggested_forced: bool | None = None
    suggested_default: bool | None = None
    suggested_commentary: bool | None = None
    suggested_visual_impaired: bool | None = None
    confidence: Literal["high", "medium", "low"] = "medium"
    reason: str = ""
    auto_enable: bool = False


class ExtraFile(BaseModel):
    path: str
    filename: str
    rel_path: str
    current_folder: str  # "" if root, else "Behind The Scenes", etc.
    suggested_folder: str
    group_prefix: str = ""
    segment_id: str = ""
    duration_sec: float = 0.0
    size_bytes: int = 0
    container_title: str | None = None
    has_subtitles: bool = False
    thumbnails: list[str] = Field(default_factory=list)
    suggested_filename: str = ""
    suggested_title: str = ""


class ExtraGroup(BaseModel):
    group_prefix: str
    suggested_folder: str
    files: list[ExtraFile] = Field(default_factory=list)


class MovieAnalysis(BaseModel):
    folder_path: str
    folder_name: str
    canonical_title: str
    sanitized_filename: str
    main_file: MkvFileInfo | None = None
    track_suggestions: list[TrackSuggestion] = Field(default_factory=list)
    extra_files: list[ExtraFile] = Field(default_factory=list)
    extra_groups: list[ExtraGroup] = Field(default_factory=list)
    tmdb_matches: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TvEpisodeAnalysis(BaseModel):
    path: str
    filename: str
    rel_path: str
    duration_sec: float = 0.0
    size_bytes: int = 0
    container_title: str | None = None
    status: Literal["clean", "needs_metadata_fix", "unnamed", "extra_or_short", "play_all"] = "unnamed"
    parsed_season: int | None = None
    parsed_episode: int | None = None
    edition: str | None = None
    suggested_season: int | None = None
    suggested_episode: int | None = None
    suggested_episode_title: str | None = None
    suggested_filename: str | None = None
    suggested_container_title: str | None = None
    confidence: Literal["high", "medium", "low"] = "low"
    reason: str = ""
    thumbnails: list[str] = Field(default_factory=list)


class TvShowAudit(BaseModel):
    show_dir: str
    show_name: str
    tmdb_id: int | None = None
    episodes: list[TvEpisodeAnalysis] = Field(default_factory=list)
    summary: dict[str, int] = Field(default_factory=dict)


ChangeCategory = Literal[
    "rename_and_retitle",
    "set_container_title",
    "rename_file",
    "set_track_meta",
    "move_extra",
]


class ProposedChange(BaseModel):
    id: str
    enabled: bool = True
    category: ChangeCategory
    target_path: str
    description: str
    before: str = ""
    after: str = ""
    confidence: Literal["high", "medium", "low"] = "high"
    source: str = "deterministic"
    params: dict[str, Any] = Field(default_factory=dict)
    is_duplicate: bool = False
    duplicate_reason: str = ""
    will_overwrite_existing: bool = False
    auto_numbered: bool = False


class ChangePlan(BaseModel):
    plan_id: str
    scope: Literal["movie", "library_audit", "tv"] = "movie"
    title: str = ""
    changes: list[ProposedChange] = Field(default_factory=list)


class ChangeExecutionItem(BaseModel):
    change_id: str
    category: ChangeCategory
    target_path: str
    status: Literal["applied", "skipped", "error"]
    message: str = ""


class ApplyResult(BaseModel):
    plan_id: str
    applied_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    results: list[ChangeExecutionItem] = Field(default_factory=list)
