"""FastAPI backend for MKVAutomation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mkvautomation.activity_log import ActivityLog
from mkvautomation.ai_client import (
    classify_movie_extra_with_ai,
    list_ollama_models,
    test_ollama_connection,
)
from mkvautomation.config import (
    AppConfig,
    get_bundle_dir,
    is_frozen,
    load_config,
    save_config,
    to_public_config_dict,
)
from mkvautomation.secrets import SECRET_FIELDS, redact_secrets
from mkvautomation.disc_cache import disc_fingerprint, load_disc_cache, save_disc_cache
from mkvautomation.disc_watcher import DiscWatcher, list_optical_drives
from mkvautomation.bluray import is_bluray_root
from mkvautomation.dvd_menu_crawler import (
    crawl_dvd_menus,
    map_menu_entries_to_disc_titles,
    save_dest_menu_map,
)
from mkvautomation.executor import (
    apply_plan,
    apply_post_rip_track_edits,
    compute_target_spec_for_mapping,
    finalize_ripped_files,
    read_history,
)
from mkvautomation.makemkv import OperationCancelledError, rip_titles, scan_disc
from mkvautomation.makemkv_guiserver import MakeMkvGuiServerSession
from mkvautomation.metadata_client import TmdbClient, sanitize_windows_filename
from mkvautomation.models import ChangePlan, DiscScanResult, DriveStatus, DvdMenuEntry
from mkvautomation.planner import (
    analyze_movie_folder,
    build_movie_library_audit,
    build_movie_plan,
    build_tv_show_plan,
)
from mkvautomation.thumbnails import resolve_thumb_path
from mkvautomation.title_card import scan_episode_title_card
from mkvautomation.tv_identifier import (
    SEASON_DIR_RE,
    audit_tv_show,
    identify_episode_with_ai,
    identify_episode_with_gemini,
    list_tv_season_folders,
)
from mkvautomation.vlc_launcher import launch_vlc

logger = logging.getLogger(__name__)
_ORIG_SCAN_DISC = scan_disc
_ORIG_RIP_TITLES = rip_titles
STATIC_DIR = (
    get_bundle_dir() / "mkvautomation" / "static"
    if is_frozen()
    else Path(__file__).resolve().parent / "static"
)


class EventHub:
    """Thread-safe SSE event broadcaster."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subs.discard(q)

    def publish(self, event: str, data: Any) -> None:
        payload = {"event": event, "data": data}
        if self._loop and self._loop.is_running():
            for q in list(self._subs):
                self._loop.call_soon_threadsafe(self._safe_put, q, payload)

    @staticmethod
    def _safe_put(q: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass


# Request schemas
class DiscScanReq(BaseModel):
    disc_index: int = 0
    drive_root: str = ""
    force: bool = False


class DiscRipReq(BaseModel):
    disc_index: int = 0
    title_ids: list[int] = Field(default_factory=list)
    dest_dir: str = ""
    use_forced_profile: bool = True
    media_type: str = ""
    selected_title: str = ""
    selected_year: str = ""
    season_number: int | None = None
    title_mappings: list[dict[str, Any]] = Field(default_factory=list)


class DiscMenuParseReq(BaseModel):
    drive_root: str = ""
    provider: str | None = None
    model: str | None = None
    max_screens: int = Field(default=35, ge=1, le=60)
    max_depth: int = Field(default=5, ge=1, le=8)
    force: bool = False


class DiscMenuAssociateReq(BaseModel):
    screen_index: int
    title_id: int | None = None
    menu_label: str = ""
    suggested_folder: str = ""


class MovieAnalyzeReq(BaseModel):
    folder_path: str
    canonical_title: str | None = None
    generate_thumbs: bool = True


class MovieAuditReq(BaseModel):
    movies_dir: str | None = None
    limit: int | None = None


class MoviePlanReq(BaseModel):
    folder_path: str
    canonical_title: str | None = None
    target_filename: str | None = None
    track_overrides: list[dict[str, Any]] | None = None
    extra_assignments: list[dict[str, Any]] | None = None


class TvAnalyzeReq(BaseModel):
    show_dir: str
    canonical_show_name: str | None = None
    tmdb_id: int | None = None
    seasons: list[int] = Field(default_factory=list)
    season_folder: str | None = None
    generate_thumbs: bool = True


class TvGeminiReq(BaseModel):
    video_path: str
    show_name: str
    duration_sec: float = 0.0
    candidate_episodes: list[dict[str, Any]] = Field(default_factory=list)
    frame_count: int = Field(default=6, ge=1, le=20)
    obfuscate_filename: bool = False


class TvAiReq(BaseModel):
    video_path: str
    show_name: str
    duration_sec: float = 0.0
    candidate_episodes: list[dict[str, Any]] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    frame_count: int = Field(default=6, ge=1, le=20)
    obfuscate_filename: bool = False


class TvTitleCardReq(BaseModel):
    video_path: str
    show_name: str
    duration_sec: float = 0.0
    candidate_episodes: list[dict[str, Any]] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    window_sec: float = Field(default=120.0, ge=30.0, le=300.0)
    interval_sec: float = Field(default=3.0, ge=1.0, le=10.0)
    obfuscate_filename: bool = False
    fallback_to_general: bool = False
    frame_count: int = Field(default=6, ge=1, le=20)


class MovieClassifyExtraReq(BaseModel):
    video_path: str
    movie_title: str
    duration_sec: float = 0.0
    has_subtitles: bool = False
    thumbnails: list[str] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    frame_count: int = Field(default=4, ge=1, le=20)
    obfuscate_filename: bool = False


class AiTestReq(BaseModel):
    provider: str = "ollama"
    ollama_base_url: str | None = None
    ollama_model: str | None = None


class TvPlanReq(BaseModel):
    show_dir: str
    canonical_show_name: str | None = None
    tmdb_id: int | None = None
    seasons: list[int] = Field(default_factory=list)
    season_folder: str | None = None
    episode_overrides: list[dict[str, Any]] | None = None


class ConfigUpdateReq(AppConfig):
    clear_tmdb_api_key: bool = False
    clear_gemini_api_key: bool = False
    clear_ollama_api_key: bool = False


class VlcPreviewReq(BaseModel):
    file_path: str
    start_time_sec: int | None = None
    audio_track_0based: int | None = None
    sub_track_0based: int | None = None


_TV_DISC_VOL_RE = re.compile(r"(?:SEASON|EPISODE|DISC|SERIES|S\d{1,2})", re.IGNORECASE)


def detect_disc_media_type(scan: DiscScanResult) -> Literal["movie", "tv", "unknown"]:
    """Heuristically classify a scanned disc as Movie vs TV Show."""
    episode_like = sum(1 for t in scan.titles if 1080 <= t.duration_sec <= 4500)
    movie_like = any(t.duration_sec >= 4680 for t in scan.titles)
    has_65m_main = any(t.role_guess == "main_feature" and t.duration_sec >= 3900 for t in scan.titles)

    if episode_like >= 2 and not movie_like:
        return "tv"
    if _TV_DISC_VOL_RE.search(scan.volume_name or "") and episode_like >= 2:
        return "tv"
    if has_65m_main:
        return "movie"
    if scan.tmdb_tv_matches and not scan.tmdb_movie_matches:
        return "tv"
    if scan.tmdb_movie_matches:
        return "movie"
    if episode_like >= 2:
        return "tv"
    return "unknown"


def create_app(
    enable_watcher: bool = True,
    on_drive_event: Callable[[str, DriveStatus], None] | None = None,
) -> FastAPI:
    hub = EventHub()
    activity_log = ActivityLog(publish_fn=lambda entry: hub.publish("log", entry))
    state: dict[str, Any] = {
        "last_disc_scan": None,
        "last_menu_crawl": None,
        "active_disc_fingerprint": "",
        "scan_from_cache": False,
        "menu_from_cache": False,
        "active_operation": None,
        "active_cancel_event": None,
        "last_op_result": None,
        "makemkv_session": None,
        "scan_in_progress": False,
        "scanning_volume": "",
        "scan_status": None,
        "menu_parse_in_progress": False,
        "menu_parse_status": None,
        "rip_in_progress": False,
        "rip_status": None,
    }
    drive_event_listeners: list[Callable[[str, DriveStatus], None]] = []
    if on_drive_event is not None:
        drive_event_listeners.append(on_drive_event)

    def _close_makemkv_session() -> None:
        sess: MakeMkvGuiServerSession | None = state.get("makemkv_session")
        state["makemkv_session"] = None
        if sess is not None:
            try:
                sess.close()
            except Exception as exc:
                logger.warning("Error closing MakeMKV guiserver session: %s", exc)

    def _get_loaded_drive() -> DriveStatus | None:
        drives = watcher.get_drives() if enable_watcher else list_optical_drives()
        return next((d for d in drives if d.loaded), None)

    def _current_disc_fp(drv: DriveStatus | None = None) -> str:
        d = drv or _get_loaded_drive()
        if d is not None and d.loaded:
            return disc_fingerprint(d.volume_name, d.serial, d.disc_type, d.root_path)
        scan: DiscScanResult | None = state.get("last_disc_scan")
        if scan and (scan.volume_name or scan.drive_root):
            return disc_fingerprint(scan.volume_name, "", scan.disc_type, scan.drive_root)
        return ""

    def _serialize_menu_crawl() -> dict[str, Any] | None:
        crawl = state.get("last_menu_crawl")
        if not crawl:
            return None
        return {
            "drive_root": str(crawl.get("drive_root") or ""),
            "crawled_at": str(crawl.get("crawled_at") or ""),
            "menu_entries": [
                e.model_dump() if isinstance(e, DvdMenuEntry) else dict(e)
                for e in crawl.get("menu_entries", [])
            ],
            "menu_screens": [dict(sc) for sc in crawl.get("menu_screens", [])],
        }

    def _persist_disc_cache(drv: DriveStatus | None = None) -> None:
        fp = (
            disc_fingerprint(drv.volume_name, drv.serial, drv.disc_type, drv.root_path)
            if (drv is not None and drv.loaded)
            else (state.get("active_disc_fingerprint") or _current_disc_fp(drv))
        )
        if not fp:
            return
        state["active_disc_fingerprint"] = fp
        scan: DiscScanResult | None = state.get("last_disc_scan")
        payload = {
            "last_disc_scan": scan.model_dump() if scan else None,
            "last_menu_crawl": _serialize_menu_crawl(),
        }
        try:
            save_disc_cache(fp, payload)
        except Exception as exc:
            logger.warning("Failed to save disc cache %s: %s", fp, exc)

    def _hydrate_cache_for_drive(drv: DriveStatus | None = None) -> str:
        d = drv or _get_loaded_drive()
        if d is None or not d.loaded:
            return ""
        fp = disc_fingerprint(d.volume_name, d.serial, d.disc_type, d.root_path)
        if fp != state.get("active_disc_fingerprint"):
            state["last_disc_scan"] = None
            state["last_menu_crawl"] = None
            state["scan_from_cache"] = False
            state["menu_from_cache"] = False
            state["active_disc_fingerprint"] = fp

        if state.get("last_disc_scan") is None or state.get("last_menu_crawl") is None:
            cached = load_disc_cache(fp)
            if cached:
                if state.get("last_menu_crawl") is None and isinstance(cached.get("last_menu_crawl"), dict):
                    mc = cached["last_menu_crawl"]
                    entries: list[DvdMenuEntry] = []
                    for item in mc.get("menu_entries", []):
                        try:
                            entries.append(DvdMenuEntry(**item))
                        except Exception:
                            pass
                    state["last_menu_crawl"] = {
                        "drive_root": str(mc.get("drive_root") or d.root_path),
                        "crawled_at": str(mc.get("crawled_at") or ""),
                        "menu_entries": entries,
                        "menu_screens": [dict(sc) for sc in mc.get("menu_screens", [])],
                    }
                    state["menu_from_cache"] = True

                if state.get("last_disc_scan") is None and isinstance(cached.get("last_disc_scan"), dict):
                    try:
                        restored_scan = DiscScanResult(**cached["last_disc_scan"])
                        state["last_disc_scan"] = restored_scan
                        state["scan_from_cache"] = True
                    except Exception:
                        pass

                scan_obj: DiscScanResult | None = state.get("last_disc_scan")
                crawl_obj = state.get("last_menu_crawl")
                if (
                    scan_obj is not None
                    and crawl_obj is not None
                    and scan_obj.titles
                    and not scan_obj.menu_entries
                    and not scan_obj.menu_screens
                ):
                    entries_copy = [e.model_copy(deep=True) for e in crawl_obj.get("menu_entries", [])]
                    screens_copy = [dict(sc) for sc in crawl_obj.get("menu_screens", [])]
                    map_menu_entries_to_disc_titles(
                        entries_copy,
                        scan_obj.titles,
                        screens=screens_copy,
                        messages=scan_obj.messages,
                        drive_root=scan_obj.drive_root,
                    )
                    scan_obj.menu_entries = entries_copy
                    scan_obj.menu_screens = screens_copy
        return fp

    def _start_bg_scan(
        drive_root: str = "",
        volume_name: str = "",
        disc_index: int = 0,
        force: bool = False,
    ) -> dict[str, Any]:
        if state["scan_in_progress"]:
            return {
                "started": False,
                "scan_in_progress": True,
                "drive_root": drive_root,
                "volume_name": state["scanning_volume"],
                "message": "Disc scan already in progress.",
            }
        if state["menu_parse_in_progress"] or state["rip_in_progress"]:
            raise HTTPException(
                status_code=409,
                detail="Another optical drive operation (menu crawl or rip) is already in progress.",
            )
        cfg = load_config()
        loaded = _get_loaded_drive()
        if not drive_root and loaded:
            drive_root = loaded.root_path
            volume_name = volume_name or loaded.volume_name

        matching_loaded = (
            loaded
            if (
                loaded is not None
                and (not drive_root or loaded.root_path.lower() == drive_root.lower())
                and (not volume_name or loaded.volume_name == volume_name)
            )
            else None
        )
        if matching_loaded is not None:
            _hydrate_cache_for_drive(matching_loaded)
        cached_scan: DiscScanResult | None = state.get("last_disc_scan")
        if not force and cached_scan is not None:
            last_crawl = state.get("last_menu_crawl")
            if last_crawl and not cached_scan.menu_entries and not cached_scan.menu_screens:
                entries_copy = [e.model_copy(deep=True) for e in last_crawl.get("menu_entries", [])]
                screens_copy = [dict(sc) for sc in last_crawl.get("menu_screens", [])]
                map_menu_entries_to_disc_titles(
                    entries_copy,
                    cached_scan.titles,
                    screens=screens_copy,
                    messages=cached_scan.messages,
                    drive_root=cached_scan.drive_root or drive_root,
                )
                cached_scan.menu_entries = entries_copy
                cached_scan.menu_screens = screens_copy
                _persist_disc_cache(loaded)
            state["scan_from_cache"] = True
            activity_log.emit(
                f"Loaded cached MakeMKV disc scan for '{cached_scan.volume_name or volume_name}' (click Force Rescan to re-read optical drive).",
                f"titles={len(cached_scan.titles)} cached=True",
                "info",
                "disc",
            )
            hub.publish("disc_scan_complete", cached_scan.model_dump())
            return {
                "started": False,
                "cached": True,
                "scan_in_progress": False,
                "drive_root": cached_scan.drive_root or drive_root,
                "volume_name": cached_scan.volume_name or volume_name,
            }

        cancel_ev = threading.Event()
        state["active_operation"] = "scan"
        state["active_cancel_event"] = cancel_ev
        state["last_op_result"] = None
        state["scan_in_progress"] = True
        state["scanning_volume"] = volume_name
        state["scan_status"] = {"pct": 0.0, "message": "Starting MakeMKV disc scan...", "elapsed_sec": 0}
        hub.publish("disc_scan_started", {"drive_root": drive_root, "volume_name": volume_name})

        def _bg_scan() -> None:
            def _progress(p: dict[str, Any]) -> None:
                if cancel_ev.is_set():
                    return
                state["scan_status"] = p
                hub.publish("disc_scan_progress", p)

            try:
                use_guiserver = (
                    scan_disc is _ORIG_SCAN_DISC
                    and Path(cfg.makemkvcon_path).suffix.lower() == ".exe"
                    and Path(cfg.makemkvcon_path).is_file()
                )
                if use_guiserver:
                    _close_makemkv_session()
                    fp = _current_disc_fp(matching_loaded) or disc_fingerprint(
                        volume_name, "", "", drive_root
                    )
                    sess = MakeMkvGuiServerSession(cfg.makemkvcon_path)
                    state["makemkv_session"] = sess
                    try:
                        res = sess.open_disc_and_scan(
                            disc_index=disc_index,
                            drive_root=drive_root,
                            fingerprint=fp,
                            log_cb=activity_log.emit,
                            progress_cb=_progress,
                            cancel_event=cancel_ev,
                        )
                    except Exception:
                        _close_makemkv_session()
                        raise
                else:
                    res = scan_disc(
                        cfg.makemkvcon_path,
                        disc_index=disc_index,
                        drive_root=drive_root,
                        timeout_sec=cfg.disc_scan_timeout_sec,
                        log_cb=activity_log.emit,
                        progress_cb=_progress,
                        max_total_sec=cfg.disc_max_runtime_sec,
                        cancel_event=cancel_ev,
                    )
                if cancel_ev.is_set():
                    raise OperationCancelledError("Disc scan stopped by user.")
                if cfg.tmdb_api_key and (res.volume_name or volume_name):
                    q_name = res.volume_name or volume_name
                    main_dur = next((t.duration_sec for t in res.titles if t.role_guess == "main_feature"), None)
                    tmdb = TmdbClient(cfg.tmdb_api_key)
                    try:
                        res.tmdb_movie_matches = tmdb.search_movie(q_name, runtime_sec=main_dur, limit=8)
                    except Exception as exc:
                        activity_log.emit("TMDB disc movie lookup failed.", redact_secrets(str(exc)), "warn", "tmdb")
                    try:
                        res.tmdb_tv_matches = tmdb.search_tv(q_name, limit=8)
                    except Exception as exc:
                        activity_log.emit("TMDB disc TV lookup failed.", redact_secrets(str(exc)), "warn", "tmdb")
                    if res.tmdb_movie_matches or res.tmdb_tv_matches:
                        activity_log.emit(
                            f"Found {len(res.tmdb_movie_matches)} TMDB movie(s) and {len(res.tmdb_tv_matches)} TV show(s) for '{q_name}'.",
                            f"tmdb_movies={len(res.tmdb_movie_matches)} tmdb_tv={len(res.tmdb_tv_matches)}",
                            "info",
                            "tmdb",
                        )
                res.detected_media_type = detect_disc_media_type(res)
                last_crawl = state.get("last_menu_crawl")
                if last_crawl:
                    crawl_root = str(last_crawl.get("drive_root") or "").strip().lower()
                    res_root = str(res.drive_root or drive_root or "").strip().lower()
                    if not crawl_root or not res_root or crawl_root == res_root:
                        entries_copy = [e.model_copy(deep=True) for e in last_crawl.get("menu_entries", [])]
                        screens_copy = [dict(sc) for sc in last_crawl.get("menu_screens", [])]
                        map_menu_entries_to_disc_titles(
                            entries_copy,
                            res.titles,
                            screens=screens_copy,
                            messages=res.messages,
                            drive_root=res.drive_root or drive_root,
                            log_cb=activity_log.emit,
                        )
                        res.menu_entries = entries_copy
                        res.menu_screens = screens_copy
                        matched_cnt = sum(1 for e in entries_copy if e.matched_makemkv_title_id is not None)
                        activity_log.emit(
                            f"Auto-matched {matched_cnt}/{len(entries_copy)} crawled {res.disc_type or 'disc'} menu item(s) to MakeMKV titles.",
                            f"matched={matched_cnt} total={len(entries_copy)}",
                            "info",
                            "disc_menu",
                        )
                state["last_disc_scan"] = res
                state["scan_from_cache"] = False
                _persist_disc_cache(matching_loaded)
                hub.publish("disc_scan_complete", res.model_dump())
            except OperationCancelledError as exc:
                state["last_op_result"] = {"operation": "scan", "status": "cancelled", "message": str(exc)}
                activity_log.emit("Disc scan stopped by user.", str(exc), "warn", "disc")
                hub.publish("disc_op_cancelled", {"operation": "scan", "message": str(exc)})
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                activity_log.emit(f"Disc scan error: {safe_err}", f"drive_root={drive_root} exc={safe_err}", "error", "disc")
                hub.publish("disc_scan_error", {"error": safe_err})
            finally:
                state["scan_in_progress"] = False
                state["scanning_volume"] = ""
                state["scan_status"] = None
                state["active_operation"] = None
                state["active_cancel_event"] = None

        threading.Thread(target=_bg_scan, daemon=True).start()
        return {
            "started": True,
            "scan_in_progress": True,
            "drive_root": drive_root,
            "volume_name": volume_name,
        }

    def _on_disc_event(event_name: str, drv: DriveStatus) -> None:
        hub.publish(event_name, drv.model_dump())
        if event_name == "disc_ejected":
            cancel_ev_ej: threading.Event | None = state.get("active_cancel_event")
            if cancel_ev_ej is not None:
                cancel_ev_ej.set()
            sess_ej: MakeMkvGuiServerSession | None = state.get("makemkv_session")
            if sess_ej is not None:
                sess_ej.abort()
            _close_makemkv_session()
            state["last_disc_scan"] = None
            state["last_menu_crawl"] = None
            state["active_disc_fingerprint"] = ""
            state["scan_from_cache"] = False
            state["menu_from_cache"] = False
            activity_log.emit(
                f"Disc ejected from {drv.drive_letter}.",
                f"drive={drv.drive_letter} root={drv.root_path}",
                "info",
                "disc",
            )
        elif event_name == "disc_inserted":
            _hydrate_cache_for_drive(drv)
            activity_log.emit(
                f"Detected {drv.disc_type or 'disc'} '{drv.volume_name or '(no label)'}' in {drv.drive_letter}.",
                f"drive={drv.drive_letter} type={drv.disc_type} serial={drv.serial}",
                "info",
                "disc",
            )
            cfg = load_config()
            if state.get("last_disc_scan") is not None:
                activity_log.emit(
                    f"Restored cached scan/menu data for '{drv.volume_name or drv.drive_letter}'.",
                    f"fp={state.get('active_disc_fingerprint')}",
                    "info",
                    "disc",
                )
                hub.publish("disc_scan_complete", state["last_disc_scan"].model_dump())
            elif cfg.auto_scan_on_disc:
                _start_bg_scan(drv.root_path, drv.volume_name)
            if cfg.auto_open_browser_on_disc:
                try:
                    target_url = f"{cfg.public_url.rstrip('/')}/#disc"
                    webbrowser.open(target_url)
                except Exception:
                    pass
        for cb in list(drive_event_listeners):
            try:
                cb(event_name, drv)
            except Exception:
                logger.exception("Error in drive event listener")

    watcher = DiscWatcher(poll_interval=1.5, on_event=_on_disc_event)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        hub.set_loop(asyncio.get_running_loop())
        if enable_watcher:
            watcher.start()
        yield
        _close_makemkv_session()
        if enable_watcher:
            watcher.stop()

    app = FastAPI(title="MKVAutomation", version="0.1.0", lifespan=lifespan)
    app.state.trigger_disc_scan = _start_bg_scan
    app.state.get_drives = lambda: watcher.get_drives() if enable_watcher else list_optical_drives()
    app.state.drive_event_listeners = drive_event_listeners
    app.state.simulate_disc_event = _on_disc_event

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        if not html_path.is_file():
            return HTMLResponse("<h1>MKVAutomation UI not found</h1>", status_code=404)
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        cfg = load_config()
        return {
            "status": "ok",
            "version": "0.1.0",
            "ai_provider": cfg.ai_provider,
            "ollama_base_url": cfg.ollama_base_url,
            "ollama_model": cfg.ollama_model,
            "tmdb_configured": bool(cfg.tmdb_api_key),
            "gemini_configured": bool(cfg.gemini_api_key),
            "watcher_enabled": enable_watcher,
        }

    @app.get("/api/config")
    def get_config() -> dict[str, Any]:
        return to_public_config_dict(load_config())

    @app.put("/api/config")
    def update_config(req: ConfigUpdateReq) -> dict[str, Any]:
        cur = load_config()
        data = req.model_dump(
            exclude={"clear_tmdb_api_key", "clear_gemini_api_key", "clear_ollama_api_key"}
        )
        for field in SECRET_FIELDS:
            if bool(getattr(req, f"clear_{field}", False)):
                data[field] = ""
            else:
                incoming = str(data.get(field) or "").strip()
                data[field] = incoming if incoming else getattr(cur, field, "")
        merged = AppConfig(**data)
        saved = save_config(merged)
        return to_public_config_dict(saved)

    @app.get("/api/disc/status")
    def disc_status() -> dict[str, Any]:
        drives = watcher.get_drives() if enable_watcher else list_optical_drives()
        loaded = next((d for d in drives if d.loaded), None)
        if loaded and not state["active_operation"]:
            _hydrate_cache_for_drive(loaded)
        last_scan: DiscScanResult | None = state.get("last_disc_scan")
        return {
            "drives": [d.model_dump() for d in drives],
            "loaded_drive": loaded.model_dump() if loaded else None,
            "disc_fingerprint": state.get("active_disc_fingerprint") or "",
            "last_scan": last_scan.model_dump() if last_scan else None,
            "last_menu_crawl": _serialize_menu_crawl(),
            "scan_from_cache": bool(state.get("scan_from_cache")),
            "menu_from_cache": bool(state.get("menu_from_cache")),
            "active_operation": state.get("active_operation"),
            "last_op_result": state.get("last_op_result"),
            "scan_in_progress": state["scan_in_progress"],
            "scanning_volume": state["scanning_volume"],
            "scan_status": state["scan_status"],
            "menu_parse_in_progress": state["menu_parse_in_progress"],
            "menu_parse_status": state["menu_parse_status"],
            "rip_in_progress": state["rip_in_progress"],
            "rip_status": state["rip_status"],
        }

    @app.get("/api/events")
    async def sse_events() -> StreamingResponse:
        q = hub.subscribe()

        async def _stream():
            try:
                yield "event: connected\ndata: {}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=20.0)
                        yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                hub.unsubscribe(q)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    @app.post("/api/disc/scan")
    async def api_disc_scan(req: DiscScanReq) -> dict[str, Any]:
        return _start_bg_scan(drive_root=req.drive_root, disc_index=req.disc_index, force=req.force)

    @app.post("/api/disc/stop")
    def api_disc_stop() -> dict[str, Any]:
        op = state.get("active_operation")
        cancel_ev: threading.Event | None = state.get("active_cancel_event")
        if op and cancel_ev is not None:
            cancel_ev.set()
            # Lock-free abort of MakeMKV guiserver so a blocked scan/rip RPC unblocks immediately
            sess: MakeMkvGuiServerSession | None = state.get("makemkv_session")
            if sess is not None and op in ("scan", "rip"):
                threading.Thread(target=sess.abort, daemon=True).start()
            activity_log.emit(
                f"Stop requested for {op}...",
                f"operation={op}",
                "warn",
                "disc",
            )
            hub.publish("disc_op_stopping", {"operation": op})
            return {"stopping": True, "operation": op}
        return {"stopping": False, "operation": None}

    @app.post("/api/disc/parse-menus")
    async def api_disc_parse_menus(req: DiscMenuParseReq) -> dict[str, Any]:
        if state["scan_in_progress"] or state["rip_in_progress"] or state["menu_parse_in_progress"] or state["active_operation"]:
            raise HTTPException(
                status_code=409,
                detail="Another optical drive operation (scan, rip, or menu crawl) is already in progress.",
            )
        cfg = load_config()
        loaded = _get_loaded_drive()
        drive_root = req.drive_root.strip()
        if not drive_root:
            if loaded:
                drive_root = loaded.root_path
            else:
                last_scan: DiscScanResult | None = state.get("last_disc_scan")
                if last_scan and last_scan.drive_root:
                    drive_root = last_scan.drive_root
        if not drive_root:
            raise HTTPException(status_code=400, detail="No loaded DVD or Blu-ray drive found.")

        disc_type = ""
        if loaded and (not drive_root or loaded.root_path.rstrip("\\/").lower() == drive_root.rstrip("\\/").lower()):
            disc_type = loaded.disc_type or ""
        if not disc_type:
            last_scan_dt: DiscScanResult | None = state.get("last_disc_scan")
            if last_scan_dt and last_scan_dt.disc_type:
                disc_type = last_scan_dt.disc_type
        if not disc_type and is_bluray_root(drive_root):
            disc_type = "Blu-ray"
        disc_label = disc_type if disc_type in ("DVD", "Blu-ray") else "disc"

        provider = (req.provider or cfg.ai_provider or "ollama").strip().lower()
        ollama_model = req.model if (provider == "ollama" and req.model) else cfg.ollama_model
        gemini_model = req.model if (provider == "gemini" and req.model) else cfg.gemini_model

        _hydrate_cache_for_drive(loaded)
        cached_crawl = state.get("last_menu_crawl")
        if not req.force and cached_crawl and (cached_crawl.get("menu_screens") or cached_crawl.get("menu_entries")):
            entries = [e.model_copy(deep=True) for e in cached_crawl.get("menu_entries", [])]
            screens = [dict(sc) for sc in cached_crawl.get("menu_screens", [])]
            cur_scan: DiscScanResult | None = state.get("last_disc_scan")
            if cur_scan is not None and not cur_scan.menu_entries and not cur_scan.menu_screens:
                map_menu_entries_to_disc_titles(
                    entries,
                    cur_scan.titles,
                    screens=screens,
                    messages=cur_scan.messages,
                    drive_root=cur_scan.drive_root or drive_root,
                    log_cb=activity_log.emit,
                )
                cur_scan.menu_entries = entries
                cur_scan.menu_screens = screens
                _persist_disc_cache(loaded)
            state["menu_from_cache"] = True
            payload: dict[str, Any] = (
                cur_scan.model_dump()
                if cur_scan is not None
                else {
                    "menu_entries": [e.model_dump() for e in entries],
                    "menu_screens": screens,
                    "titles": [],
                }
            )
            payload["from_cache"] = True
            activity_log.emit(
                f"Using cached {disc_label} menu crawl ({len(entries)} item(s); click Re-parse to crawl again).",
                f"entries={len(entries)} screens={len(screens)} cached=True",
                "info",
                "disc_menu",
            )
            hub.publish("disc_menu_complete", payload)
            return {"started": False, "cached": True, "drive_root": drive_root, "provider": provider}

        cancel_ev = threading.Event()
        state["active_operation"] = "menu_parse"
        state["active_cancel_event"] = cancel_ev
        state["last_op_result"] = None
        state["menu_parse_in_progress"] = True
        state["menu_parse_status"] = {"pct": 0.0, "message": "Starting headless VLC menu crawl...", "entries_found": 0}
        hub.publish("disc_menu_started", {"drive_root": drive_root, "provider": provider})

        def _worker() -> None:
            def _progress(p: dict[str, Any]) -> None:
                if cancel_ev.is_set():
                    return
                state["menu_parse_status"] = p
                hub.publish("disc_menu_progress", p)

            try:
                _close_makemkv_session()
                entries, screens = crawl_dvd_menus(
                    drive_root=drive_root,
                    vlc_path=cfg.vlc_path,
                    makemkvcon_path=cfg.makemkvcon_path,
                    disc_type=disc_type,
                    provider=provider,
                    ollama_base_url=cfg.ollama_base_url,
                    ollama_model=ollama_model,
                    ollama_api_key=cfg.ollama_api_key,
                    gemini_api_key=cfg.gemini_api_key,
                    gemini_model=gemini_model,
                    max_screens=req.max_screens,
                    max_depth=req.max_depth,
                    log_cb=activity_log.emit,
                    progress_cb=_progress,
                    cancel_event=cancel_ev,
                )
                state["last_menu_crawl"] = {
                    "drive_root": drive_root,
                    "crawled_at": datetime.now(timezone.utc).isoformat(),
                    "menu_entries": [e.model_copy(deep=True) for e in entries],
                    "menu_screens": [dict(sc) for sc in screens],
                }
                state["menu_from_cache"] = False
                cur_scan: DiscScanResult | None = state.get("last_disc_scan")
                if cur_scan is not None:
                    map_menu_entries_to_disc_titles(
                        entries,
                        cur_scan.titles,
                        screens=screens,
                        messages=cur_scan.messages,
                        drive_root=cur_scan.drive_root or drive_root,
                        log_cb=activity_log.emit,
                    )
                    cur_scan.menu_entries = entries
                    cur_scan.menu_screens = screens
                    state["last_menu_crawl"]["menu_entries"] = [e.model_copy(deep=True) for e in entries]
                    state["last_menu_crawl"]["menu_screens"] = [dict(sc) for sc in screens]
                    payload = cur_scan.model_dump()
                    msg = f"Menu crawl finished: mapped {sum(1 for e in entries if e.matched_makemkv_title_id is not None)}/{len(entries)} menu item(s) to MakeMKV titles."
                else:
                    payload = {
                        "menu_entries": [e.model_dump() for e in entries],
                        "menu_screens": screens,
                        "titles": [],
                    }
                    msg = f"Menu crawl finished: found {len(entries)} menu item(s). Run Step 2 (Scan Disc) to match them to MakeMKV titles."
                _persist_disc_cache(loaded)
                activity_log.emit(
                    msg,
                    f"screens={len(screens)} entries={len(entries)}",
                    "success",
                    "disc_menu",
                )
                hub.publish("disc_menu_complete", payload)
            except OperationCancelledError as exc:
                state["last_op_result"] = {"operation": "menu_parse", "status": "cancelled", "message": str(exc)}
                activity_log.emit(f"{disc_label} menu crawl stopped by user.", str(exc), "warn", "disc_menu")
                hub.publish("disc_op_cancelled", {"operation": "menu_parse", "message": str(exc)})
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                activity_log.emit(f"{disc_label} menu parse error: {safe_err}", safe_err, "error", "disc_menu")
                hub.publish("disc_menu_error", {"error": safe_err})
            finally:
                state["menu_parse_in_progress"] = False
                state["menu_parse_status"] = None
                state["active_operation"] = None
                state["active_cancel_event"] = None

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True, "drive_root": drive_root, "provider": provider}

    @app.post("/api/disc/associate-menu")
    def api_disc_associate_menu(req: DiscMenuAssociateReq) -> dict[str, Any]:
        cur_scan: DiscScanResult | None = state.get("last_disc_scan")
        if cur_scan is None:
            raise HTTPException(status_code=404, detail="No active disc scan loaded. Scan the disc first.")
        if req.screen_index < 0 or req.screen_index >= len(cur_scan.menu_screens):
            raise HTTPException(status_code=400, detail=f"Invalid screen_index {req.screen_index}.")

        sc = cur_scan.menu_screens[req.screen_index]
        old_tid = sc.get("matched_makemkv_title_id")
        is_comm = sc.get("kind") == "commentary"

        if old_tid is not None and old_tid != req.title_id and not is_comm:
            old_title = next((t for t in cur_scan.titles if t.title_id == old_tid), None)
            if old_title is not None:
                old_title.menu_label = ""
                old_title.menu_path = ""
                old_title.suggested_folder = ""
                old_title.suggested_filename = ""
                old_title.menu_match_diff_sec = None
                old_title.menu_match_confidence = ""

        label = (req.menu_label or sc.get("menu_title") or "").strip()
        if label:
            sc["menu_title"] = label
        sc["suggested_folder"] = req.suggested_folder
        sc["matched_makemkv_title_id"] = req.title_id

        target_title = (
            next((t for t in cur_scan.titles if t.title_id == req.title_id), None)
            if req.title_id is not None
            else None
        )
        if req.title_id is not None and target_title is None:
            raise HTTPException(status_code=404, detail=f"MakeMKV Title #{req.title_id} not found on current scan.")

        sc["matched_filename"] = target_title.output_filename if target_title else ""
        if req.title_id is not None:
            sc["match_confidence"] = "high"
            sc["match_diff_sec"] = (
                round(abs(float(target_title.duration_sec) - float(sc.get("duration_sec") or 0)), 1)
                if target_title and sc.get("duration_sec")
                else 0.0
            )
        else:
            sc["match_confidence"] = ""
            sc["match_diff_sec"] = None

        # Sync matching DvdMenuEntry
        sc_path = sc.get("menu_path", "")
        sc_dur = float(sc.get("duration_sec") or 0.0)
        for entry in cur_scan.menu_entries:
            if (sc_path and entry.menu_path == sc_path) or (
                entry.label == sc.get("menu_title") and abs(entry.duration_sec - sc_dur) < 0.5
            ):
                if label:
                    entry.label = label
                entry.suggested_folder = req.suggested_folder
                entry.matched_makemkv_title_id = req.title_id
                if req.title_id is not None:
                    entry.match_confidence = "high"
                    entry.match_diff_sec = sc["match_diff_sec"]
                else:
                    entry.match_diff_sec = None

        if target_title is not None:
            if not (is_comm and target_title.menu_label):
                target_title.menu_label = label or sc.get("menu_title") or f"Title {target_title.title_id}"
                target_title.menu_path = sc_path or target_title.menu_label
                target_title.suggested_folder = req.suggested_folder
                target_title.suggested_filename = f"{sanitize_windows_filename(target_title.menu_label)}.mkv"
                target_title.menu_match_diff_sec = 0.0
                target_title.menu_match_confidence = "high"

        if state.get("last_menu_crawl"):
            state["last_menu_crawl"]["menu_screens"] = [dict(x) for x in cur_scan.menu_screens]
            state["last_menu_crawl"]["menu_entries"] = [e.model_copy(deep=True) for e in cur_scan.menu_entries]

        _persist_disc_cache()

        activity_log.emit(
            f"Linked screenshot '{label}' -> " + (f"MakeMKV Title #{req.title_id}" if req.title_id is not None else "Unassigned"),
            f"screen_index={req.screen_index} title_id={req.title_id} folder={req.suggested_folder!r}",
            "info",
            "disc_menu",
        )
        return cur_scan.model_dump()

    @app.post("/api/disc/rip")
    async def api_disc_rip(req: DiscRipReq) -> dict[str, Any]:
        if state["rip_in_progress"] or state["scan_in_progress"] or state["menu_parse_in_progress"] or state["active_operation"]:
            raise HTTPException(
                status_code=409,
                detail="Another optical drive operation (scan, menu crawl, or rip) is already in progress.",
            )
        cfg = load_config()
        last_scan: DiscScanResult | None = state.get("last_disc_scan")
        dest_dir = req.dest_dir.strip()
        if not dest_dir:
            vol = sanitize_windows_filename(last_scan.volume_name) if last_scan and last_scan.volume_name else "DiscRip"
            dest_dir = str(Path(cfg.staging_dir) / vol)

        # Save menu-to-title mappings in .cache/menu_maps so Movies tab auto-fills Extras Triage
        if req.title_mappings or req.selected_title:
            try:
                save_dest_menu_map(
                    dest_dir,
                    {
                        "media_type": req.media_type,
                        "selected_title": req.selected_title,
                        "selected_year": req.selected_year,
                        "season_number": req.season_number,
                        "title_mappings": req.title_mappings,
                    },
                )
            except Exception as exc:
                logger.warning("Failed to save menu map cache: %s", exc)

        cancel_ev = threading.Event()
        state["active_operation"] = "rip"
        state["active_cancel_event"] = cancel_ev
        state["last_op_result"] = None
        state["rip_in_progress"] = True
        state["rip_status"] = {
            "dest_dir": dest_dir,
            "stage": "ripping",
            "substep": 1,
            "substeps": 3,
            "message": "Starting single-pass MakeMKV rip...",
        }

        all_titles_snapshot = list(last_scan.titles) if (last_scan and last_scan.titles) else None
        loaded_drv = _get_loaded_drive()
        cur_fp = _current_disc_fp(loaded_drv)
        enriched_mappings: list[dict[str, Any]] = []
        title_configs: dict[int, dict[str, Any]] = {}
        for raw_m in req.title_mappings:
            m = dict(raw_m)
            spec = compute_target_spec_for_mapping(
                m,
                dest_dir=dest_dir,
                media_type=req.media_type,
                selected_title=req.selected_title,
                selected_year=req.selected_year,
            )
            m["target_filename"] = spec["target_filename"]
            enriched_mappings.append(m)
            if m.get("title_id") is not None:
                title_configs[int(m["title_id"])] = {
                    **spec,
                    "track_edits": list(m.get("track_edits") or []),
                }

        def _worker() -> None:
            try:
                def _cb(p: dict[str, Any]) -> None:
                    if cancel_ev.is_set():
                        return
                    p["dest_dir"] = dest_dir
                    state["rip_status"] = p
                    hub.publish("rip_progress", p)

                use_guiserver = (
                    rip_titles is _ORIG_RIP_TITLES
                    and Path(cfg.makemkvcon_path).suffix.lower() == ".exe"
                    and Path(cfg.makemkvcon_path).is_file()
                )
                if use_guiserver:
                    sess: MakeMkvGuiServerSession | None = state.get("makemkv_session")
                    if (
                        sess is None
                        or not sess.is_alive()
                        or not sess.titles
                        or (cur_fp and sess.opened_fingerprint and sess.opened_fingerprint != cur_fp)
                    ):
                        _close_makemkv_session()
                        sess = MakeMkvGuiServerSession(cfg.makemkvcon_path)
                        state["makemkv_session"] = sess
                        drive_root_arg = (
                            last_scan.drive_root
                            if (last_scan and last_scan.drive_root)
                            else (loaded_drv.root_path if loaded_drv else "")
                        )
                        sess.open_disc_and_scan(
                            disc_index=req.disc_index,
                            drive_root=drive_root_arg,
                            fingerprint=cur_fp,
                            log_cb=activity_log.emit,
                            progress_cb=_cb,
                            cancel_event=cancel_ev,
                        )
                    else:
                        activity_log.emit(
                            "Reusing open MakeMKV disc session (no rescan needed) for direct selective rip.",
                            f"fp={cur_fp} selected={req.title_ids}",
                            "info",
                            "rip",
                        )
                    files = sess.rip_selected_direct(
                        req.title_ids,
                        dest_dir,
                        title_configs=title_configs,
                        use_forced_profile=req.use_forced_profile,
                        progress_cb=_cb,
                        log_cb=activity_log.emit,
                        cancel_event=cancel_ev,
                    )
                    _close_makemkv_session()
                else:
                    files = rip_titles(
                        cfg.makemkvcon_path,
                        req.disc_index,
                        req.title_ids or None,
                        dest_dir,
                        use_forced_profile=req.use_forced_profile,
                        progress_cb=_cb,
                        log_cb=activity_log.emit,
                        cancel_event=cancel_ev,
                        all_titles=all_titles_snapshot,
                    )
                if cancel_ev.is_set():
                    raise OperationCancelledError("Disc rip stopped by user.")

                final_res = finalize_ripped_files(
                    files,
                    dest_dir,
                    enriched_mappings or req.title_mappings,
                    media_type=req.media_type,
                    selected_title=req.selected_title,
                    selected_year=req.selected_year,
                    mkvmerge_path=cfg.mkvmerge_path,
                    mkvpropedit_path=cfg.mkvpropedit_path,
                    progress_cb=_cb,
                    log_cb=activity_log.emit,
                )
                final_files = final_res.get("files") or files
                renamed_files = final_res.get("renamed_files") or []
                track_edits_applied = final_res.get("track_edits_applied") or []

                if req.title_mappings and renamed_files:
                    try:
                        updated_mappings = [dict(m) for m in (enriched_mappings or req.title_mappings)]
                        rename_lookup = {str(r["from"]).lower(): Path(str(r["to"])).name for r in renamed_files}
                        for m in updated_mappings:
                            cur_fn = str(m.get("target_filename") or m.get("output_filename") or "")
                            for f_path, new_name in rename_lookup.items():
                                if cur_fn and Path(f_path).name.lower() == cur_fn.lower():
                                    m["output_filename"] = new_name
                                    break
                        save_dest_menu_map(
                            dest_dir,
                            {
                                "media_type": req.media_type,
                                "selected_title": req.selected_title,
                                "selected_year": req.selected_year,
                                "season_number": req.season_number,
                                "title_mappings": updated_mappings,
                            },
                        )
                    except Exception:
                        pass

                done_payload = {
                    "dest_dir": dest_dir,
                    "media_type": req.media_type,
                    "selected_title": req.selected_title,
                    "files": [str(f) for f in final_files],
                    "renamed_files": renamed_files,
                    "track_edits_applied": track_edits_applied,
                }
                state["rip_status"] = done_payload
                hub.publish("rip_complete", done_payload)
            except OperationCancelledError as exc:
                state["last_op_result"] = {"operation": "rip", "status": "cancelled", "message": str(exc)}
                activity_log.emit("Disc rip stopped by user.", str(exc), "warn", "rip")
                hub.publish("disc_op_cancelled", {"operation": "rip", "message": str(exc)})
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                err_payload = {"dest_dir": dest_dir, "error": safe_err}
                state["rip_status"] = err_payload
                hub.publish("rip_error", err_payload)
            finally:
                _close_makemkv_session()
                state["rip_in_progress"] = False
                state["active_operation"] = None
                state["active_cancel_event"] = None

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True, "dest_dir": dest_dir}

    @app.get("/api/movies/list")
    def api_movies_list(root: str | None = None) -> dict[str, Any]:
        cfg = load_config()
        base = Path(root or cfg.movies_dir)
        if not base.is_dir():
            return {"root": str(base), "folders": []}
        folders = [
            {"name": p.name, "path": str(p)}
            for p in sorted(base.iterdir(), key=lambda x: x.name.lower())
            if p.is_dir()
        ]
        return {"root": str(base), "folders": folders}

    @app.post("/api/movies/analyze")
    async def api_movies_analyze(req: MovieAnalyzeReq):
        cfg = load_config()
        last_scan: DiscScanResult | None = state.get("last_disc_scan")
        try:
            analysis = await asyncio.to_thread(
                analyze_movie_folder,
                req.folder_path,
                cfg,
                last_scan,
                req.canonical_title,
                req.generate_thumbs,
                activity_log.emit,
            )
            if cfg.tmdb_api_key and analysis.main_file:
                tmdb = TmdbClient(cfg.tmdb_api_key)
                activity_log.emit(
                    f"Looking up '{analysis.canonical_title}' on TMDB...",
                    f"tmdb.search_movie query={analysis.canonical_title!r} runtime_sec={analysis.main_file.duration_sec}",
                    "info",
                    "tmdb",
                )
                try:
                    analysis.tmdb_matches = await asyncio.to_thread(
                        tmdb.search_movie,
                        analysis.canonical_title,
                        analysis.main_file.duration_sec,
                    )
                    if analysis.tmdb_matches:
                        top = analysis.tmdb_matches[0]
                        activity_log.emit(
                            f"Top TMDB match: '{top.get('title')}' ({top.get('year')}).",
                            f"tmdb_matches={len(analysis.tmdb_matches)} top_id={top.get('id')} diff_s={top.get('runtime_diff_sec')}",
                            "info",
                            "tmdb",
                        )
                except Exception as exc:
                    activity_log.emit("TMDB lookup failed.", redact_secrets(str(exc)), "warn", "tmdb")
                    analysis.tmdb_matches = []
            return analysis
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=redact_secrets(str(exc)))

    @app.post("/api/movies/audit")
    async def api_movies_audit(req: MovieAuditReq) -> ChangePlan:
        cfg = load_config()
        target_dir = req.movies_dir or cfg.movies_dir
        try:
            return await asyncio.to_thread(
                build_movie_library_audit, target_dir, cfg, req.limit, activity_log.emit
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/movies/plan")
    async def api_movies_plan(req: MoviePlanReq) -> ChangePlan:
        cfg = load_config()
        last_scan: DiscScanResult | None = state.get("last_disc_scan")
        try:
            analysis = await asyncio.to_thread(
                analyze_movie_folder,
                req.folder_path,
                cfg,
                last_scan,
                req.canonical_title,
                False,
            )
            return build_movie_plan(
                analysis,
                canonical_title=req.canonical_title,
                target_filename=req.target_filename,
                track_overrides=req.track_overrides,
                extra_assignments=req.extra_assignments,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/tmdb/search-movie")
    async def api_tmdb_search_movie(
        query: str = Query(..., min_length=1),
        runtime_sec: float | None = None,
        year: int | None = None,
        limit: int = Query(default=12, ge=1, le=20),
    ) -> dict[str, Any]:
        cfg = load_config()
        if not cfg.tmdb_api_key:
            return {"configured": False, "results": []}
        tmdb = TmdbClient(cfg.tmdb_api_key)
        try:
            results = await asyncio.to_thread(
                tmdb.search_movie, query, runtime_sec, limit=limit, year=year
            )
            return {"configured": True, "results": results}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=redact_secrets(str(exc)))

    @app.get("/api/tmdb/search-tv")
    async def api_tmdb_search_tv(
        query: str = Query(..., min_length=1),
        year: int | None = None,
        limit: int = Query(default=12, ge=1, le=20),
    ) -> dict[str, Any]:
        cfg = load_config()
        if not cfg.tmdb_api_key:
            return {"configured": False, "results": []}
        tmdb = TmdbClient(cfg.tmdb_api_key)
        try:
            results = await asyncio.to_thread(
                tmdb.search_tv, query, limit=limit, year=year
            )
            return {"configured": True, "results": results}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=redact_secrets(str(exc)))

    @app.get("/api/tmdb/tv-season")
    async def api_tmdb_tv_season(tv_id: int, season: int) -> dict[str, Any]:
        cfg = load_config()
        if not cfg.tmdb_api_key:
            return {"configured": False, "episodes": []}
        tmdb = TmdbClient(cfg.tmdb_api_key)
        eps = await asyncio.to_thread(tmdb.get_tv_season, tv_id, season)
        return {"configured": True, "episodes": eps}

    @app.get("/api/tv/list")
    def api_tv_list(root: str | None = None) -> dict[str, Any]:
        cfg = load_config()
        base = Path(root or cfg.tv_dir)
        if not base.is_dir():
            return {"root": str(base), "shows": []}
        shows = [
            {"name": p.name, "path": str(p)}
            for p in sorted(base.iterdir(), key=lambda x: x.name.lower())
            if p.is_dir()
        ]
        return {"root": str(base), "shows": shows}

    @app.get("/api/tv/seasons")
    def api_tv_seasons(show_dir: str = Query(..., min_length=1)) -> dict[str, Any]:
        try:
            folders = list_tv_season_folders(show_dir)
            return {"show_dir": show_dir, "folders": folders}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    async def _fetch_tmdb_seasons(
        cfg: AppConfig, tmdb_id: int | None, seasons: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        if not (cfg.tmdb_api_key and tmdb_id and seasons):
            return {}
        tmdb = TmdbClient(cfg.tmdb_api_key)
        out: dict[int, list[dict[str, Any]]] = {}
        for s in seasons:
            try:
                out[int(s)] = await asyncio.to_thread(tmdb.get_tv_season, tmdb_id, int(s))
            except Exception:
                pass
        return out

    def _effective_seasons(seasons: list[int], season_folder: str | None) -> list[int]:
        if seasons:
            return seasons
        if season_folder:
            sm = SEASON_DIR_RE.search(season_folder)
            if sm:
                return [int(sm.group(1))]
        return []

    @app.post("/api/tv/analyze")
    async def api_tv_analyze(req: TvAnalyzeReq):
        cfg = load_config()
        eff_seasons = _effective_seasons(req.seasons, req.season_folder)
        tmdb_map = await _fetch_tmdb_seasons(cfg, req.tmdb_id, eff_seasons)
        try:
            audit = await asyncio.to_thread(
                audit_tv_show,
                req.show_dir,
                req.canonical_show_name,
                tmdb_map,
                cfg.mkvmerge_path,
                cfg.ffprobe_path,
                cfg.ffmpeg_path,
                req.generate_thumbs,
                req.season_folder,
                activity_log.emit,
            )
            audit.tmdb_id = req.tmdb_id
            return audit
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/tv/identify-gemini")
    async def api_tv_identify_gemini(req: TvGeminiReq) -> dict[str, Any]:
        cfg = load_config()
        if not cfg.gemini_api_key:
            raise HTTPException(
                status_code=400,
                detail="Gemini API key is not configured. Add it in Settings & History.",
            )
        try:
            return await asyncio.to_thread(
                identify_episode_with_gemini,
                req.video_path,
                req.show_name,
                req.candidate_episodes,
                cfg.gemini_api_key,
                cfg.gemini_model,
                cfg.ffmpeg_path,
                req.duration_sec,
                req.frame_count,
                req.obfuscate_filename,
                activity_log.emit,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=redact_secrets(str(exc)))

    @app.post("/api/tv/identify-ai")
    async def api_tv_identify_ai(req: TvAiReq) -> dict[str, Any]:
        cfg = load_config()
        provider = (req.provider or cfg.ai_provider or "ollama").strip().lower()
        ollama_model = (req.model if provider == "ollama" and req.model else cfg.ollama_model)
        gemini_model = (req.model if provider == "gemini" and req.model else cfg.gemini_model)
        try:
            return await asyncio.to_thread(
                identify_episode_with_ai,
                req.video_path,
                req.show_name,
                req.candidate_episodes,
                provider,
                cfg.ollama_base_url,
                ollama_model,
                cfg.ollama_api_key,
                cfg.gemini_api_key,
                gemini_model,
                cfg.ffmpeg_path,
                req.duration_sec,
                req.frame_count,
                req.obfuscate_filename,
                activity_log.emit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            activity_log.emit(f"AI episode identification failed: {safe_err}", safe_err, "error", "ai")
            raise HTTPException(status_code=500, detail=safe_err)

    @app.post("/api/tv/scan-title-card")
    async def api_tv_scan_title_card(req: TvTitleCardReq) -> dict[str, Any]:
        cfg = load_config()
        provider = (req.provider or cfg.ai_provider or "ollama").strip().lower()
        ollama_model = (req.model if provider == "ollama" and req.model else cfg.ollama_model)
        gemini_model = (req.model if provider == "gemini" and req.model else cfg.gemini_model)
        try:
            res = await asyncio.to_thread(
                scan_episode_title_card,
                req.video_path,
                req.show_name,
                req.candidate_episodes,
                provider,
                cfg.ollama_base_url,
                ollama_model,
                cfg.ollama_api_key,
                cfg.gemini_api_key,
                gemini_model,
                cfg.ffmpeg_path,
                req.duration_sec,
                req.window_sec,
                req.interval_sec,
                req.obfuscate_filename,
                activity_log.emit,
            )
            if not res.get("found_title_card") and req.fallback_to_general:
                activity_log.emit(
                    f"Falling back to {req.frame_count}-frame episode identification...",
                    f"fallback_to_general=True frame_count={req.frame_count}",
                    "info",
                    "title_card",
                )
                fb = await asyncio.to_thread(
                    identify_episode_with_ai,
                    req.video_path,
                    req.show_name,
                    req.candidate_episodes,
                    provider,
                    cfg.ollama_base_url,
                    ollama_model,
                    cfg.ollama_api_key,
                    cfg.gemini_api_key,
                    gemini_model,
                    cfg.ffmpeg_path,
                    req.duration_sec,
                    req.frame_count,
                    req.obfuscate_filename,
                    activity_log.emit,
                )
                fb["found_title_card"] = False
                fb["title_card_text"] = ""
                fb["title_card_thumb"] = None
                fb["fallback_used"] = True
                return fb
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            activity_log.emit(f"Title card scan failed: {safe_err}", safe_err, "error", "title_card")
            raise HTTPException(status_code=500, detail=safe_err)

    @app.post("/api/movies/classify-extra-ai")
    async def api_movies_classify_extra_ai(req: MovieClassifyExtraReq) -> dict[str, Any]:
        cfg = load_config()
        provider = (req.provider or cfg.ai_provider or "ollama").strip().lower()
        ollama_model = (req.model if provider == "ollama" and req.model else cfg.ollama_model)
        gemini_model = (req.model if provider == "gemini" and req.model else cfg.gemini_model)
        try:
            return await asyncio.to_thread(
                classify_movie_extra_with_ai,
                req.video_path,
                req.movie_title,
                req.duration_sec,
                req.has_subtitles,
                req.thumbnails,
                provider,
                cfg.ollama_base_url,
                ollama_model,
                cfg.ollama_api_key,
                cfg.gemini_api_key,
                gemini_model,
                cfg.ffmpeg_path,
                req.frame_count,
                req.obfuscate_filename,
                activity_log.emit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            activity_log.emit(f"AI extra classification failed: {safe_err}", safe_err, "error", "ai")
            raise HTTPException(status_code=500, detail=safe_err)

    @app.get("/api/ai/ollama-models")
    async def api_ollama_models(base_url: str | None = None) -> dict[str, Any]:
        cfg = load_config()
        target_url = base_url or cfg.ollama_base_url
        try:
            models = await asyncio.to_thread(
                list_ollama_models, target_url, cfg.ollama_api_key
            )
            return {"ok": True, "base_url": target_url, "models": models}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=redact_secrets(str(exc)))

    @app.post("/api/ai/test")
    async def api_ai_test(req: AiTestReq) -> dict[str, Any]:
        cfg = load_config()
        provider = (req.provider or cfg.ai_provider or "ollama").strip().lower()
        if provider == "gemini":
            if not cfg.gemini_api_key:
                return {"ok": False, "provider": "gemini", "message": "Gemini API key is not configured."}
            return {"ok": True, "provider": "gemini", "message": f"Gemini API key is configured (model: {cfg.gemini_model})."}
        target_url = req.ollama_base_url or cfg.ollama_base_url
        target_model = req.ollama_model or cfg.ollama_model
        res = await asyncio.to_thread(
            test_ollama_connection, target_url, target_model, cfg.ollama_api_key
        )
        res["provider"] = "ollama"
        return res

    @app.post("/api/tv/plan")
    async def api_tv_plan(req: TvPlanReq) -> ChangePlan:
        cfg = load_config()
        eff_seasons = _effective_seasons(req.seasons, req.season_folder)
        tmdb_map = await _fetch_tmdb_seasons(cfg, req.tmdb_id, eff_seasons)
        try:
            audit = await asyncio.to_thread(
                audit_tv_show,
                req.show_dir,
                req.canonical_show_name,
                tmdb_map,
                cfg.mkvmerge_path,
                cfg.ffprobe_path,
                cfg.ffmpeg_path,
                False,
                req.season_folder,
            )
            return build_tv_show_plan(audit, episode_overrides=req.episode_overrides)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/plan/apply")
    async def api_plan_apply(plan: ChangePlan):
        cfg = load_config()
        return await asyncio.to_thread(apply_plan, plan, cfg.mkvpropedit_path, log_cb=activity_log.emit)

    @app.post("/api/vlc/preview")
    def api_vlc_preview(req: VlcPreviewReq) -> dict[str, Any]:
        cfg = load_config()
        try:
            pid = launch_vlc(
                cfg.vlc_path,
                req.file_path,
                start_time_sec=req.start_time_sec,
                audio_track_0based=req.audio_track_0based,
                sub_track_0based=req.sub_track_0based,
            )
            return {"launched": True, "pid": pid}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/thumbs/{thumb_id}")
    def api_thumb(thumb_id: str):
        p = resolve_thumb_path(thumb_id)
        if not p:
            raise HTTPException(status_code=404, detail="Thumbnail not found")
        return FileResponse(str(p), media_type="image/jpeg")

    @app.get("/api/history")
    def api_history(limit: int = 100) -> dict[str, Any]:
        return {"items": read_history(limit=limit)}

    @app.get("/api/logs")
    def api_logs(limit: int = 1000) -> dict[str, Any]:
        return {"items": activity_log.recent(limit=limit)}

    @app.delete("/api/logs")
    def api_clear_logs() -> dict[str, Any]:
        activity_log.clear()
        return {"cleared": True}

    return app
