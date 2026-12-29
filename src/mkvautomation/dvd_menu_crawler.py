"""Headless DVD menu crawler (libvlc + AI vision) and length-to-MakeMKV mapper."""

from __future__ import annotations

import base64
import ctypes
import difflib
import hashlib
import inspect
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx
from PIL import Image, ImageChops, ImageFilter, ImageOps

from mkvautomation.activity_log import LogCallback
from mkvautomation.ai_client import ALLOWED_EXTRA_FOLDERS, call_ollama_chat_json, extract_json_object
from mkvautomation.config import DEFAULT_CACHE_DIR
from mkvautomation.makemkv import OperationCancelledError
from mkvautomation.metadata_client import sanitize_windows_filename
from mkvautomation.models import DiscTitle, DvdMenuEntry
from mkvautomation.thumbnails import THUMBS_DIR


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("DVD menu crawl stopped by user.")

NAV_ACTIVATE = 0
NAV_UP = 1
NAV_DOWN = 2
NAV_LEFT = 3
NAV_RIGHT = 4
NAV_POPUP = 5

_NAV_NAMES = {
    NAV_ACTIVATE: "ACT",
    NAV_UP: "UP",
    NAV_DOWN: "DOWN",
    NAV_LEFT: "LEFT",
    NAV_RIGHT: "RIGHT",
    NAV_POPUP: "POPUP",
}


def _fmt_nav_moves(moves: list[int]) -> str:
    return "[" + ", ".join(_NAV_NAMES.get(m, str(m)) for m in moves) + "]"


_SKIP_KINDS = {"scenes_chapters", "setup_audio", "back_or_nav"}
_SKIP_LABEL_RE = re.compile(
    r"^(?:main\s*menu|back|return|previous\s*menu|resume(?:\s+(?:film|movie|feature))?|scene\s*selections?|scenes|chapter\s*selections?|chapters|set[- ]?up|audio(?:\s+set[- ]?up)?|subtitles|languages|on|off|on(?:\s*/\s*|\s+)off|commentary\s+(?:on|off)|dvd[- ]?rom|talent\s+files?|(?:production\s+)?(?:photo|still|image|poster)\s+galler(?:y|ies)|cast\s*(?:&|and)\s*crew(?:\s+(?:bios?|filmographies?))?|(?:disney(?:'s)?\s*)?fast\s*play|(?:https?://|www\.)\S+)$",
    re.IGNORECASE,
)
_SUBMENU_CATEGORY_LABEL_RE = re.compile(
    r"\b(?:special\s+features|bonus\s+features|bonus\s+materials?|deleted\s+scenes|special\s+stuff|extras?|trailers?|previews?|featurettes?|behind\s+the\s+scenes|more\s+features)\b",
    re.IGNORECASE,
)
_LANG_GATE_OPTION_RE = re.compile(
    r"\b(?:english|descriptive\s+audio|audio\s+description|espa[nñ]ol|spanish|fran[cç]ais|french|"
    r"portugu[eê]s|portuguese|deutsch|german|italiano|italian|dvs|subtitles?|captions?|sdh)\b",
    re.IGNORECASE,
)
_LANG_GATE_ENGLISH_RE = re.compile(r"\benglish\b", re.IGNORECASE)
_LANG_GATE_DESC_AUDIO_RE = re.compile(
    r"\b(?:descriptive|audio\s+desc|visual|commentary|subtitle|caption|sdh)\b",
    re.IGNORECASE,
)
_LANG_GATE_NON_LANG_MENU_RE = re.compile(
    r"\b(?:play|movie|bonus|special|extra|feature|deleted|episode|scene|chapter|trailer|sneak|main\s*menu)\b",
    re.IGNORECASE,
)
_FASTPLAY_LABEL_RE = re.compile(r"fast\s*play", re.IGNORECASE)
_FASTPLAY_MAIN_MENU_RE = re.compile(r"main\s*menu", re.IGNORECASE)


def find_language_gate_english_index(items: list[dict[str, Any]], menu_type: str = "") -> int | None:
    """Return the index of the plain English button if items form an opening language gate."""
    if not items:
        return None
    lang_count = 0
    plain_eng_idx: int | None = None
    any_eng_idx: int | None = None
    for idx, it in enumerate(items):
        lbl = str(it.get("label") or "").strip()
        if not lbl:
            continue
        if _LANG_GATE_NON_LANG_MENU_RE.search(lbl):
            return None
        if _LANG_GATE_OPTION_RE.search(lbl):
            lang_count += 1
        if _LANG_GATE_ENGLISH_RE.search(lbl):
            if any_eng_idx is None:
                any_eng_idx = idx
            if plain_eng_idx is None and not _LANG_GATE_DESC_AUDIO_RE.search(lbl):
                plain_eng_idx = idx
    if any_eng_idx is None:
        return None
    all_lang_like = lang_count == sum(1 for it in items if str(it.get("label") or "").strip())
    is_gate = lang_count >= 2 or (menu_type.strip().lower() == "setup_audio" and all_lang_like)
    if not is_gate:
        return None
    return plain_eng_idx if plain_eng_idx is not None else any_eng_idx


def find_fastplay_main_menu_index(items: list[dict[str, Any]]) -> int | None:
    """Return the index of 'Main Menu' on a Disney FastPlay choice splash (e.g. FastPlay | Main Menu)."""
    if not items or len(items) > 4:
        return None
    has_fastplay = False
    main_menu_idx: int | None = None
    for idx, it in enumerate(items):
        lbl = str(it.get("label") or "").strip()
        if _FASTPLAY_LABEL_RE.search(lbl):
            has_fastplay = True
        elif _FASTPLAY_MAIN_MENU_RE.search(lbl):
            main_menu_idx = idx
    return main_menu_idx if (has_fastplay and main_menu_idx is not None) else None
_GENERIC_PLAY_ALL_RE = re.compile(
    r"^(?:play\s*all(?:\s+scenes)?|all\s+scenes|watch\s+all)$",
    re.IGNORECASE,
)
_MAIN_MENU_NAV_LABEL_RE = re.compile(
    r"^(?:main\s*menu|return|back|previous\s*menu|top\s*menu|exit)$",
    re.IGNORECASE,
)
_TOGGLE_OPTION_RE = re.compile(r"\bon\s*/\s*off\b", re.IGNORECASE)
_DISCLAIMER_LABEL_RE = re.compile(
    r"\b(?:contain\s+unrated\s+material|unrated\s+material|all\s+rights\s+reserved|copyright)\b",
    re.IGNORECASE,
)
_CHAPTER_RANGE_RE = re.compile(r"^\d+\s*[-–—]\s*\d+$")
_PLAY_MAIN_TITLE_RE = re.compile(r"^play(?:\s+(?:movie|film|feature))?$", re.IGNORECASE)
_VERSION_OPTION_RE = re.compile(
    r"\b(?:widescreen|full\s*screen|full\s*frame|theatrical|director|extended|unrated)\b",
    re.IGNORECASE,
)
_NEXT_PAGE_LABEL_RE = re.compile(
    r"^(?:more|next(?:\s+page)?|page\s*\d+|more\s+(?:extras|features|scenes))$",
    re.IGNORECASE,
)


def _menu_cache_path(dest_dir: str | Path, cache_dir: Path | None = None) -> Path:
    root = (cache_dir or DEFAULT_CACHE_DIR) / "menu_maps"
    key = hashlib.sha1(str(Path(dest_dir)).strip().lower().encode("utf-8")).hexdigest()[:16]
    return root / f"{key}.json"


def save_dest_menu_map(
    dest_dir: str | Path,
    payload: dict[str, Any],
    cache_dir: Path | None = None,
) -> Path:
    """Persist DVD menu-to-title mapping in .cache/menu_maps (never inside media folders)."""
    p = _menu_cache_path(dest_dir, cache_dir=cache_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p


def load_dest_menu_map(
    dest_dir: str | Path,
    cache_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Load cached DVD menu-to-title mapping for dest_dir, if present."""
    p = _menu_cache_path(dest_dir, cache_dir=cache_dir)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def normalize_extra_folder(
    kind: str,
    label: str,
    suggested: str | None = None,
    menu_path: str = "",
) -> str:
    """Normalize a menu item category or AI suggestion into standard Plex extras folders."""
    low_lbl = (label or "").lower()
    low_kind = (kind or "").lower()
    low_path = (menu_path or "").lower()
    if low_kind == "play_main":
        return ""
    if low_kind == "deleted_scene" or "deleted" in low_lbl or "deleted scene" in low_path:
        return "Deleted Scenes"
    if (
        low_kind == "trailer"
        or "trailer" in low_lbl
        or "teaser" in low_lbl
        or low_lbl.strip() in ("sneak", "sneak peek", "theatrical")
        or "trailer" in low_path
        or "preview" in low_path
        or "sneak peek" in low_path
        or any(k in low_path for k in ("other great", "also available", "also from", "coming soon"))
    ):
        return "Trailers"
    if "interview" in low_lbl or "cast & crew" in low_lbl:
        return "Interviews"
    if any(k in low_lbl for k in ("gag", "outtake", "blooper", "casting session", "commentary")):
        return "Featurettes"
    if any(k in low_lbl for k in ("behind", "making of", "making the ", "documentary", "featurette")):
        return "Behind The Scenes"
    if any(k in low_path for k in ("making of", "making the ", "behind the scenes")):
        return "Behind The Scenes"
    if suggested:
        exact = next((f for f in ALLOWED_EXTRA_FOLDERS if f.lower() == suggested.strip().lower()), None)
        if exact:
            return exact
        if "deleted" in suggested.lower():
            return "Deleted Scenes"
        if "trailer" in suggested.lower():
            return "Trailers"
        if "interview" in suggested.lower():
            return "Interviews"
        if "behind" in suggested.lower():
            return "Behind The Scenes"
    return "Featurettes" if low_kind in ("extra_clip", "other") else "Other"


def format_duration(sec: float) -> str:
    """Format duration in seconds as H:MM:SS or M:SS."""
    total = max(0, int(round(sec or 0)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def _is_mostly_black(img: Image.Image, threshold: float = 14.0) -> bool:
    """Return True when a captured video frame is mostly black/fade-in."""
    small = img.convert("L").resize((32, 24))
    raw = small.tobytes()
    if not raw:
        return True
    return (sum(raw) / len(raw)) < threshold


def _is_blank_or_dark_frame(img: Image.Image) -> bool:
    """Return True for black fade-ins or uniform NTSC studio-swing black frames (luma ~16)."""
    small = img.convert("L").resize((32, 24)).tobytes()
    if not small:
        return True
    mean_luma = sum(small) / len(small)
    if mean_luma < 14.0:
        return True
    return mean_luma < 22.0 and (max(small) - min(small)) < 15


def _save_thumb(img: Image.Image, prefix: str = "menu_") -> str:
    """Save a JPEG thumbnail in THUMBS_DIR and return its thumb_id."""
    thumb_id = f"{prefix}{uuid.uuid4().hex[:10]}.jpg"
    try:
        THUMBS_DIR.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(THUMBS_DIR / thumb_id, "JPEG", quality=85)
        return thumb_id
    except Exception:
        return ""


def frame_signature(img: Image.Image) -> str:
    """Compute a coarse perceptual signature to detect DVD menu screen changes."""
    small = img.convert("L").resize((16, 12))
    # Quantize to 4-bit bins so subtle video-background compression noise doesn't look new
    quant = bytes((p >> 4) for p in small.tobytes())
    return hashlib.md5(quant).hexdigest()[:12]


class DvdPlayerProtocol(Protocol):
    def get_state(self) -> tuple[int, int, int, int]: ...
    def snapshot(self) -> Image.Image: ...
    def navigate(self, action: int, settle_sec: float = 0.35) -> None: ...
    def return_to_path(self, nav_path: list[int]) -> None: ...


class HeadlessDvdPlayer:
    """Headless libvlc DVD-Video player with RV32 in-memory frame capture and menu navigation."""

    WIDTH = 720
    HEIGHT = 480

    def __init__(
        self,
        vlc_path: str = r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        cancel_event: threading.Event | None = None,
        log_cb: LogCallback | None = None,
    ) -> None:
        self.vlc_path = vlc_path
        self.cancel_event = cancel_event
        self._log_cb = log_cb
        self._vlc = None
        self._inst = None
        self._media = None
        self._mp = None
        self._frame_lock = threading.Lock()
        self._buf = ctypes.create_string_buffer(self.WIDTH * self.HEIGHT * 4)
        self._buf_ptr = ctypes.addressof(self._buf)
        self._last_frame: bytes = b""
        self._frame_count = 0
        self._cb_refs: tuple[Any, ...] = ()
        self._dll_dir_handle: Any = None
        self.root_chapter = 2
        self.root_length_ms = 0
        self.root_reentry_length_ms = 0
        self._root_is_animated = False
        self._root_ready_tm_ms = 0
        self._force_skip_still_check = False
        self._last_intro_was_still = False
        self._root_thumb_bytes: bytes | None = None

    def _looks_like_root_frame(self, img: Image.Image) -> bool:
        if self._root_thumb_bytes is None or self._frame_count <= 0:
            return True
        cur_bytes = img.convert("RGB").resize((16, 12)).tobytes()
        if len(cur_bytes) != len(self._root_thumb_bytes):
            return True
        mae = sum(abs(a - b) for a, b in zip(cur_bytes, self._root_thumb_bytes)) / len(cur_bytes)
        return mae <= 42.0

    def _debug(self, human: str, nerd: str) -> None:
        if self._log_cb:
            self._log_cb(human, nerd, "debug", "disc_menu")

    def _init_libvlc(self) -> Any:
        vlc_dir = Path(self.vlc_path).resolve().parent if self.vlc_path else Path(r"C:\Program Files\VideoLAN\VLC")
        dll_path = vlc_dir / "libvlc.dll"
        if not dll_path.is_file():
            fallback = Path(r"C:\Program Files\VideoLAN\VLC\libvlc.dll")
            if fallback.is_file():
                vlc_dir = fallback.parent
                dll_path = fallback
            else:
                raise FileNotFoundError(f"libvlc.dll not found at {dll_path}")

        if hasattr(os, "add_dll_directory"):
            self._dll_dir_handle = os.add_dll_directory(str(vlc_dir))
        vlc = ctypes.CDLL(str(dll_path))

        vlc.libvlc_new.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_char_p)]
        vlc.libvlc_new.restype = ctypes.c_void_p
        vlc.libvlc_release.argtypes = [ctypes.c_void_p]
        vlc.libvlc_release.restype = None
        vlc.libvlc_media_new_location.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        vlc.libvlc_media_new_location.restype = ctypes.c_void_p
        vlc.libvlc_media_release.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_release.restype = None
        vlc.libvlc_media_player_new_from_media.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_new_from_media.restype = ctypes.c_void_p
        vlc.libvlc_media_player_release.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_release.restype = None
        vlc.libvlc_media_player_play.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_play.restype = ctypes.c_int
        vlc.libvlc_media_player_set_pause.argtypes = [ctypes.c_void_p, ctypes.c_int]
        vlc.libvlc_media_player_set_pause.restype = None
        vlc.libvlc_media_player_stop.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_stop.restype = None
        vlc.libvlc_media_player_get_state.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_state.restype = ctypes.c_int
        vlc.libvlc_media_player_get_title.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_title.restype = ctypes.c_int
        vlc.libvlc_media_player_get_title_count.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_title_count.restype = ctypes.c_int
        vlc.libvlc_media_player_get_chapter.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_chapter.restype = ctypes.c_int
        vlc.libvlc_media_player_set_title.argtypes = [ctypes.c_void_p, ctypes.c_int]
        vlc.libvlc_media_player_set_title.restype = None
        vlc.libvlc_media_player_set_chapter.argtypes = [ctypes.c_void_p, ctypes.c_int]
        vlc.libvlc_media_player_set_chapter.restype = None
        vlc.libvlc_media_player_get_length.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_length.restype = ctypes.c_int64
        vlc.libvlc_media_player_get_time.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_time.restype = ctypes.c_int64
        vlc.libvlc_media_player_set_time.argtypes = [ctypes.c_void_p, ctypes.c_int64]
        vlc.libvlc_media_player_set_time.restype = None
        vlc.libvlc_media_player_navigate.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        vlc.libvlc_media_player_navigate.restype = None

        lock_cb_t = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        unlock_cb_t = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        display_cb_t = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
        vlc.libvlc_video_set_callbacks.argtypes = [
            ctypes.c_void_p,
            lock_cb_t,
            unlock_cb_t,
            display_cb_t,
            ctypes.c_void_p,
        ]
        vlc.libvlc_video_set_format.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        return vlc, lock_cb_t, unlock_cb_t, display_cb_t

    @staticmethod
    def _dvd_mrl(drive_root: str) -> bytes:
        clean = (drive_root or "").strip().replace("\\", "/")
        if len(clean) >= 2 and clean[1] == ":":
            letter = clean[0].upper()
            return f"dvd:///{letter}:/".encode("utf-8")
        if not clean.endswith("/"):
            clean += "/"
        return f"dvd:///{clean.lstrip('/')}".encode("utf-8")

    @classmethod
    def _dvd_mrl_candidates(cls, drive_root: str) -> list[bytes]:
        clean = (drive_root or "").strip().replace("\\", "/").rstrip("/")
        if clean.upper().endswith("/VIDEO_TS") or clean.upper().endswith(":VIDEO_TS"):
            return [f"dvd:///{clean.lstrip('/')}".encode("utf-8")]
        primary = cls._dvd_mrl(drive_root)
        p_str = primary.decode("utf-8")
        if p_str.upper().rstrip("/").endswith("/VIDEO_TS"):
            return [primary]
        base = p_str if p_str.endswith("/") else f"{p_str}/"
        fallback = f"{base}VIDEO_TS".encode("utf-8")
        return [primary, fallback]

    def open(self, drive_root: str) -> None:
        vlc, lock_cb_t, unlock_cb_t, display_cb_t = self._init_libvlc()
        self._vlc = vlc

        frame_bytes = self.WIDTH * self.HEIGHT * 4
        buf_ptr = self._buf_ptr

        @lock_cb_t
        def _lock(_opaque: Any, planes: Any) -> None:
            planes[0] = buf_ptr
            return None

        @unlock_cb_t
        def _unlock(_opaque: Any, _pic: Any, _planes: Any) -> None:
            return None

        @display_cb_t
        def _display(_opaque: Any, _pic: Any) -> None:
            raw = ctypes.string_at(buf_ptr, frame_bytes)
            with self._frame_lock:
                self._last_frame = raw
                self._frame_count += 1

        self._cb_refs = (_lock, _unlock, _display)
        args = [b"--no-audio", b"--quiet", b"--no-video-title-show", b"--no-osd"]
        arr = (ctypes.c_char_p * len(args))(*args)
        self._inst = vlc.libvlc_new(len(args), arr)
        if not self._inst:
            raise RuntimeError("Failed to initialize libvlc instance.")

        opened = False
        opened_mrl = b""
        for mrl in self._dvd_mrl_candidates(drive_root):
            self._debug(
                f"Trying DVD MRL {mrl.decode('utf-8', 'replace')}",
                f"open mrl={mrl.decode('utf-8', 'replace')!r}",
            )
            with self._frame_lock:
                self._frame_count = 0
                self._last_frame = b""
            self._media = vlc.libvlc_media_new_location(self._inst, mrl)
            if not self._media:
                continue
            self._mp = vlc.libvlc_media_player_new_from_media(self._media)
            if not self._mp:
                vlc.libvlc_media_release(self._media)
                self._media = None
                continue

            vlc.libvlc_video_set_callbacks(self._mp, _lock, _unlock, _display, None)
            vlc.libvlc_video_set_format(self._mp, b"RV32", self.WIDTH, self.HEIGHT, self.WIDTH * 4)
            if vlc.libvlc_media_player_play(self._mp) != 0:
                vlc.libvlc_media_player_release(self._mp)
                vlc.libvlc_media_release(self._media)
                self._mp = None
                self._media = None
                continue

            start_t = time.monotonic()
            deadline = start_t + 12.0
            tried_root_from_movie = False
            saw_direct_movie = False
            while time.monotonic() < deadline:
                _check_cancel(self.cancel_event)
                time.sleep(0.35)
                st = int(vlc.libvlc_media_player_get_state(self._mp))
                with self._frame_lock:
                    fc = self._frame_count
                tc = int(vlc.libvlc_media_player_get_title_count(self._mp))
                t, c, ln, tm = self.get_state()
                if fc >= 5 and tc > 0 and t == 0 and ln > 0:
                    opened = True
                    opened_mrl = mrl
                    break
                elapsed = time.monotonic() - start_t
                if fc >= 5 and tc > 0 and t >= 1 and ln > 0:
                    saw_direct_movie = True
                    if not tried_root_from_movie and elapsed >= 6.0:
                        tried_root_from_movie = True
                        self._debug(
                            "Direct movie detected on open; trying title 0 for root menu",
                            f"open_set_title_0 state=({t},{c},{ln},{tm}) fc={fc} tc={tc}",
                        )
                        vlc.libvlc_media_player_set_title(self._mp, 0)
                        time.sleep(0.6)
                        t, c, ln, tm = self.get_state()
                        if t == 0 and ln > 0:
                            opened = True
                            opened_mrl = mrl
                            break
                if elapsed >= 1.0 and st in (6, 7) and fc == 0:
                    break

            if not opened and saw_direct_movie:
                t, _c, ln, _tm = self.get_state()
                if t >= 1 and ln > 0:
                    opened = True
                    opened_mrl = mrl

            if opened:
                self._debug(
                    f"Opened DVD stream via libvlc ({fc} frames, {tc} titles)",
                    f"opened mrl={opened_mrl.decode('utf-8', 'replace')!r} state={self.get_state()} fc={fc} tc={tc}",
                )
                break

            try:
                vlc.libvlc_media_player_stop(self._mp)
                vlc.libvlc_media_player_release(self._mp)
            finally:
                self._mp = None
            try:
                vlc.libvlc_media_release(self._media)
            finally:
                self._media = None

        if not opened:
            self.close()
            raise RuntimeError(f"VLC could not open DVD menus at '{drive_root}' (0 frames decoded).")

        t, c, ln, tm = self.get_state()
        if t == 0 and (c == 0 or (0 < ln <= 15000)):
            self._debug("Probing menu chapter 1 to bypass short/empty opening cell", f"pre_ch1 state=({t},{c},{ln},{tm})")
            vlc.libvlc_media_player_set_chapter(self._mp, 1)
            time.sleep(0.8)
            t, c, ln, tm = self.get_state()
            if t == 0 and (c == 0 or (0 < ln <= 15000)):
                self._debug("Probing menu chapter 2", f"pre_ch2 state=({t},{c},{ln},{tm})")
                vlc.libvlc_media_player_set_chapter(self._mp, 2)
                time.sleep(0.8)
                t, c, ln, tm = self.get_state()
        self._escape_opening_bumpers_if_needed()
        t, c, ln, tm = self.get_state()
        if t == 0:
            self._skip_menu_intro_if_needed()
        if _is_mostly_black(self.snapshot()):
            time.sleep(0.4)
        t, c, ln, tm = self.get_state()
        if t == 0:
            self.root_chapter = max(1, c)
            self.root_length_ms = ln
            self._root_is_animated = (ln > 15000 and not self._last_intro_was_still)
            self._root_ready_tm_ms = tm
            if self._frame_count > 0:
                root_snap = self.snapshot()
                if not _is_blank_or_dark_frame(root_snap):
                    self._root_thumb_bytes = root_snap.convert("RGB").resize((16, 12)).tobytes()
        self._debug(
            f"Root menu ready (ch={self.root_chapter}, {format_duration(self.root_length_ms / 1000.0)})",
            f"open_ready state=({t},{c},{ln},{tm}) root_chapter={self.root_chapter} root_length_ms={self.root_length_ms}",
        )

    def _escape_opening_bumpers_if_needed(self) -> tuple[int, int, int, int]:
        """Wait past blank opening bumpers / short UOP warnings until a menu or skippable title."""
        t, c, ln, tm = self.get_state()
        if not self._mp or not self._vlc or self._frame_count <= 0:
            return (t, c, ln, tm)
        needs_wait = (
            (t == 0 and 0 < ln <= 15000 and _is_mostly_black(self.snapshot()))
            or (t >= 1 and 0 < ln <= 15000)
        )
        if not needs_wait:
            return (t, c, ln, tm)
        self._debug(
            "Waiting past opening bumper/warning",
            f"escape_bumpers_start state=({t},{c},{ln},{tm})",
        )
        bumper_deadline = time.monotonic() + 24.0
        while time.monotonic() < bumper_deadline:
            _check_cancel(self.cancel_event)
            time.sleep(0.5)
            t, c, ln, tm = self.get_state()
            if t == 0 and ln > 15000:
                break
            if t == 0 and 0 < ln <= 15000 and not _is_mostly_black(self.snapshot()):
                break
            if t >= 1 and ln > 20000:
                self._vlc.libvlc_media_player_set_title(self._mp, 0)
                for _ in range(5):
                    _check_cancel(self.cancel_event)
                    time.sleep(0.4)
                    t, c, ln, tm = self.get_state()
                    if t == 0 and ln > 0:
                        break
                if t == 0 and ln > 0:
                    break
        self._debug(
            "Finished waiting past opening bumper",
            f"escape_bumpers_done state=({t},{c},{ln},{tm})",
        )
        return (t, c, ln, tm)

    def _skip_menu_intro_if_needed(self) -> None:
        t, _, ln, tm = self.get_state()
        if t != 0 or ln <= 15000:
            return
        self._last_intro_was_still = False
        if not self._force_skip_still_check and not _is_blank_or_dark_frame(self.snapshot()) and _is_still_menu(self):
            self._last_intro_was_still = True
            self._debug("Menu intro skip: frame is already still", f"intro_still state=({t},_,{ln},{tm})")
            return
        # Let animated DVD menus play naturally so buttons fade in with intact SPU highlight
        # packets (calling set_time jumps past the SPU highlight and hides cursor icons).
        if sys.platform == "win32" and self._frame_count > 0:
            if self._force_skip_still_check and self._root_ready_tm_ms > 5000 and abs(ln - self.root_length_ms) <= 250:
                target_tm = self._root_ready_tm_ms - 500
                tm_start = time.monotonic()
                tm_deadline = tm_start + 12.0
                waited_intro = False
                min_intro_tm = max(0, self._root_ready_tm_ms - 15000)
                while time.monotonic() < tm_deadline:
                    _check_cancel(self.cancel_event)
                    cur_t, _, cur_ln, cur_tm = self.get_state()
                    if cur_t != 0:
                        return
                    if cur_ln == 0:
                        time.sleep(0.25)
                        continue
                    if abs(cur_ln - self.root_length_ms) > 250:
                        break
                    if min_intro_tm <= cur_tm < target_tm:
                        waited_intro = True
                        time.sleep(0.35)
                        continue
                    if waited_intro:
                        time.sleep(0.4)
                        elapsed = round(time.monotonic() - tm_start, 2)
                        self._debug(
                            f"Root menu intro settled by timestamp in {elapsed}s (tm={cur_tm}ms)",
                            f"intro_settled_root_tm elapsed={elapsed}s tm={cur_tm} target_tm={target_tm}",
                        )
                        return
                    # Initially saw cur_tm >= target_tm (e.g. stale timestamp right after root_chapters);
                    # double-check briefly for a backwards jump into the intro window.
                    time.sleep(0.5)
                    cur_t2, _, cur_ln2, cur_tm2 = self.get_state()
                    if cur_t2 != 0:
                        return
                    if abs(cur_ln2 - self.root_length_ms) <= 250 and min_intro_tm <= cur_tm2 < target_tm:
                        waited_intro = True
                        continue
                    elapsed = round(time.monotonic() - tm_start, 2)
                    self._debug(
                        f"Root menu intro already ready by timestamp ({cur_tm2}ms)",
                        f"intro_settled_root_tm elapsed={elapsed}s tm={cur_tm2} target_tm={target_tm}",
                    )
                    return
            max_wait = min(38.0, max(10.0, (ln / 1000.0) * 0.72))
            wait_start = time.monotonic()
            wait_deadline = wait_start + max_wait
            max_iters = int(max_wait / 0.8) + 2
            non_black_since: float | None = None
            two_line_since: float | None = None
            saw_ocr_count = 0
            for _ in range(max_iters):
                if time.monotonic() >= wait_deadline:
                    break
                _check_cancel(self.cancel_event)
                cur_t, _, _, _ = self.get_state()
                if cur_t != 0:
                    return
                im = self.snapshot()
                if not _is_blank_or_dark_frame(im):
                    now = time.monotonic()
                    if non_black_since is None:
                        non_black_since = now
                    lines = ocr_menu_screen(im, cancel_event=self.cancel_event)
                    saw_ocr_count = max(saw_ocr_count, len(lines))
                    if len(lines) >= 2 and two_line_since is None:
                        two_line_since = now
                    if saw_ocr_count == 0 and (now - non_black_since) >= 7.0:
                        time.sleep(0.6)
                        elapsed = round(time.monotonic() - wait_start, 2)
                        self._debug(
                            f"Menu intro settle ended after {elapsed}s (icon-only / 0 OCR lines)",
                            f"intro_zero_ocr elapsed={elapsed}s state={self.get_state()}",
                        )
                        return
                    if ln >= 40000:
                        ready = (
                            len(lines) >= 3
                            or (len(lines) >= 2 and two_line_since is not None and (now - two_line_since) >= 3.0)
                            or (len(lines) >= 1 and (now - non_black_since) >= 5.0)
                        )
                    else:
                        ready = len(lines) >= 2 or (len(lines) >= 1 and (now - non_black_since) >= 5.0)
                    if ready:
                        time.sleep(1.2)
                        elapsed = round(time.monotonic() - wait_start, 2)
                        self._debug(
                            f"Menu intro settled in {elapsed}s ({len(lines)} OCR lines)",
                            f"intro_settled elapsed={elapsed}s ocr_count={len(lines)} state={self.get_state()}",
                        )
                        return
                time.sleep(0.8)
            if saw_ocr_count >= 2:
                self._debug(
                    "Menu intro loop reached deadline with OCR text visible",
                    f"intro_timeout_ocr max_ocr={saw_ocr_count} state={self.get_state()}",
                )
                return
        t, _, ln, tm = self.get_state()
        if t == 0 and ln > 45000 and tm < 22500:
            seek_ms = min(24000, max(2000, ln // 2))
            self._debug(
                f"Seeking animated menu intro to {seek_ms // 1000}s",
                f"intro_seek from_tm={tm} to_ms={seek_ms} ln={ln}",
            )
            self._vlc.libvlc_media_player_set_time(self._mp, seek_ms)
            time.sleep(1.2)
            settle_deadline = time.monotonic() + 3.0
            while time.monotonic() < settle_deadline:
                _check_cancel(self.cancel_event)
                cur_t, _, cur_ln, cur_tm = self.get_state()
                if cur_t != 0:
                    break
                if cur_ln > 0 and cur_tm >= seek_ms - 1500:
                    break
                time.sleep(0.3)
            time.sleep(0.4)

    def set_pause(self, paused: bool) -> None:
        if not self._mp or not self._vlc:
            return
        self._vlc.libvlc_media_player_set_pause(self._mp, 1 if paused else 0)
        if not paused:
            time.sleep(0.25)

    def get_state(self) -> tuple[int, int, int, int]:
        if not self._mp or not self._vlc:
            return (0, 0, 0, 0)
        return (
            int(self._vlc.libvlc_media_player_get_title(self._mp)),
            int(self._vlc.libvlc_media_player_get_chapter(self._mp)),
            int(self._vlc.libvlc_media_player_get_length(self._mp)),
            int(self._vlc.libvlc_media_player_get_time(self._mp)),
        )

    def snapshot(self) -> Image.Image:
        with self._frame_lock:
            raw = self._last_frame or bytes(self._buf)
        return Image.frombytes("RGB", (self.WIDTH, self.HEIGHT), raw, "raw", "BGRX")

    def navigate(self, action: int, settle_sec: float = 0.35) -> None:
        if not self._mp or not self._vlc:
            return
        self._vlc.libvlc_media_player_navigate(self._mp, int(action))
        time.sleep(settle_sec)

    def wait_after_activate(
        self,
        prev_len: int,
        prev_sig: str,
        max_wait_sec: float = 14.0,
        expect_long_video: bool = False,
    ) -> tuple[str, tuple[int, int, int, int], Image.Image | None]:
        """Navigate ACTIVATE and wait past short transition clips/bumpers to resolve video vs submenu."""
        pre_t, pre_c, pre_ln, pre_tm = self.get_state()
        start_t = time.monotonic()
        self._debug(
            f"Activating menu item (prev ln={prev_len}ms, tm={pre_tm}ms)",
            f"activate_start pre=({pre_t},{pre_c},{pre_ln},{pre_tm}) prev_len={prev_len} prev_sig={prev_sig} expect_long={expect_long_video}",
        )
        self.navigate(NAV_ACTIVATE, settle_sec=1.4)
        effective_wait = max(max_wait_sec, 24.0) if expect_long_video else max_wait_sec
        deadline = start_t + effective_wait
        hard_deadline = start_t + (max(effective_wait, 95.0) if expect_long_video else max(effective_wait, 32.0))
        transition_img: Image.Image | None = None
        unchanged_since: float | None = None
        still_polls = 0
        motion_submenu_polls = 0
        frozen_tm_polls = 0
        prev_tm = -1
        frozen_long_tm_polls = 0
        prev_long_tm = -1
        bumper_hops = 0
        checked_fastplay_titles: set[int] = set()
        last_state = self.get_state()
        last_img: Image.Image | None = None
        saw_same_pgc_jump = False

        while True:
            _check_cancel(self.cancel_event)
            if time.monotonic() >= hard_deadline:
                break
            t, c, ln, tm = self.get_state()
            last_state = (t, c, ln, tm)

            if t >= 1 and ln > 0:
                short_cap = 120000 if expect_long_video else 15000
                if ln <= short_cap and bumper_hops < 4:
                    bumper_hops += 1
                    self._debug(
                        f"Skipping short bumper/clip title {t} ({ln}ms)",
                        f"bumper_hop={bumper_hops} state=({t},{c},{ln},{tm}) expect_long={expect_long_video}",
                    )
                    short_state = (t, c, ln, tm)
                    short_img = self.snapshot()
                    if transition_img is None and not _is_mostly_black(short_img):
                        transition_img = short_img
                    if (
                        expect_long_video
                        and 8000 <= ln <= 30000
                        and t not in checked_fastplay_titles
                        and not _is_mostly_black(short_img)
                        and sys.platform == "win32"
                    ):
                        checked_fastplay_titles.add(t)
                        fp_ocr = " ".join(
                            str(row.get("text") or "").lower()
                            for row in ocr_menu_screen(short_img, cancel_event=self.cancel_event)
                        )
                        if "fastpla" in fp_ocr and ("main menu" in fp_ocr or "ain menu" in fp_ocr):
                            self.navigate(NAV_RIGHT, settle_sec=0.4)
                            self.navigate(NAV_ACTIVATE, settle_sec=1.5)
                            prev_tm = -1
                            frozen_tm_polls = 0
                            prev_long_tm = -1
                            frozen_long_tm_polls = 0
                            continue
                    sought_bumper = False
                    if ln > 20000 and 1000 <= tm < ln - 1200 and self._mp and self._vlc:
                        self._vlc.libvlc_media_player_set_time(self._mp, max(0, ln - 700))
                        sought_bumper = True
                    bumper_cap = 75.0 if expect_long_video else 30.0
                    bumper_pad = 25.0 if expect_long_video else 10.0
                    bumper_deadline = time.monotonic() + min(bumper_cap, ln / 1000.0 + bumper_pad)
                    jumped_to_menu = False
                    ended_polls = 0
                    last_ntm = tm
                    grace_used = 0.0
                    while time.monotonic() < bumper_deadline:
                        _check_cancel(self.cancel_event)
                        time.sleep(0.35)
                        nt, nc, nlen, ntm = self.get_state()
                        if nt >= 1 and nlen > 0 and (nt != t or nlen != ln):
                            t, c, ln, tm = nt, nc, nlen, ntm
                            last_state = (t, c, ln, tm)
                            hard_deadline = max(hard_deadline, time.monotonic() + 25.0)
                            break
                        if nt == 0:
                            jumped_to_menu = True
                            break
                        if (
                            not sought_bumper
                            and nt == t
                            and nlen == ln
                            and ln > 20000
                            and 1000 <= ntm < ln - 1500
                            and self._mp
                            and self._vlc
                        ):
                            self._vlc.libvlc_media_player_set_time(self._mp, max(0, ln - 700))
                            sought_bumper = True
                        if (
                            expect_long_video
                            and bumper_deadline - time.monotonic() <= 1.0
                            and grace_used < 12.0
                            and ((nt == t and nlen == 0) or (nt == t and ntm > last_ntm))
                        ):
                            bumper_deadline = min(hard_deadline, bumper_deadline + 4.0)
                            grace_used += 4.0
                        last_ntm = max(last_ntm, ntm)
                        if self._mp and self._vlc:
                            st_p = int(self._vlc.libvlc_media_player_get_state(self._mp))
                            if st_p == 7:
                                break
                            if st_p in (5, 6):
                                ended_polls += 1
                                if ended_polls >= 4:
                                    break
                            else:
                                ended_polls = 0
                    else:
                        self._debug(
                            f"Activate resolved -> video title {short_state[0]} ({short_state[2]}ms)",
                            f"activate_done outcome=video state={short_state} elapsed={round(time.monotonic() - start_t, 2)}s via=bumper_timeout",
                        )
                        return ("video", short_state, short_img if not _is_mostly_black(short_img) else transition_img)
                    if jumped_to_menu:
                        prev_tm = -1
                        frozen_tm_polls = 0
                        prev_long_tm = -1
                        frozen_long_tm_polls = 0
                        continue
                    if ln <= short_cap and bumper_hops < 4:
                        continue

                time.sleep(0.6)
                vid_img = self.snapshot()
                if _is_mostly_black(vid_img) and ln >= 6000 and self._mp and self._vlc:
                    seek_ms = min(8000, max(2000, ln // 5))
                    self._vlc.libvlc_media_player_set_time(self._mp, seek_ms)
                    time.sleep(0.7)
                    vid_img = self.snapshot()
                last_state = self.get_state()
                best_img: Image.Image | None = None
                if not _is_mostly_black(vid_img):
                    best_img = vid_img
                elif transition_img is not None and not _is_mostly_black(transition_img):
                    best_img = transition_img
                self._debug(
                    f"Activate resolved -> video title {last_state[0]} ({last_state[2]}ms)",
                    f"activate_done outcome=video state={last_state} elapsed={round(time.monotonic() - start_t, 2)}s bumper_hops={bumper_hops}",
                )
                return ("video", last_state, best_img)

            cur_img = self.snapshot()
            last_img = cur_img
            cur_sig = frame_signature(cur_img)

            now = time.monotonic()
            # Mid-jump between DVD titles/PGCs (VLC transiently reports t=0, ln=0, tm>0)
            if t == 0 and ln == 0 and tm > 0:
                unchanged_since = None
                still_polls = 0
                motion_submenu_polls = 0
                frozen_tm_polls = 0
                prev_tm = -1
                frozen_long_tm_polls = 0
                prev_long_tm = -1
                if now >= hard_deadline:
                    break
                time.sleep(0.35)
                continue

            if now >= deadline:
                break

            # Still-frame submenus (e.g. t=0, ln=1033ms, frozen tm=467ms) vs active transition animations
            if t == 0 and 0 < ln <= 15000 and tm > 0:
                if prev_tm >= 0 and tm == prev_tm:
                    frozen_tm_polls += 1
                else:
                    frozen_tm_polls = 0
                prev_tm = tm
                prev_long_tm = -1
                frozen_long_tm_polls = 0
                if not expect_long_video and frozen_tm_polls >= 2 and (ln != prev_len or cur_sig != prev_sig):
                    self._debug(
                        f"Activate resolved -> still submenu (ln={ln}ms, tm={tm}ms)",
                        f"activate_done outcome=submenu_still state={last_state} sig={cur_sig} elapsed={round(time.monotonic() - start_t, 2)}s",
                    )
                    return ("submenu", last_state, cur_img)
                unchanged_since = None
                still_polls = 0
                motion_submenu_polls = 0
                if transition_img is None and not _is_mostly_black(cur_img):
                    transition_img = cur_img
                time.sleep(0.35)
                continue

            prev_tm = -1
            frozen_tm_polls = 0
            elapsed_ms = (now - start_t) * 1000.0
            is_loop_wrap = (ln == prev_len and pre_tm >= max(0, ln - 10000) and 0 <= tm <= 10000)
            same_pgc_tm_jump = (
                t == 0
                and ln > 15000
                and ln == prev_len
                and pre_tm >= 0
                and tm > 0
                and not is_loop_wrap
                and not expect_long_video
                and abs((tm - pre_tm) - elapsed_ms) >= 6000
            )
            if t == 0 and ln > 15000 and tm > 0:
                if prev_long_tm >= 0 and tm == prev_long_tm:
                    frozen_long_tm_polls += 1
                else:
                    frozen_long_tm_polls = 0
                prev_long_tm = tm
                if (
                    not expect_long_video
                    and ln == prev_len
                    and frozen_long_tm_polls >= 2
                    and cur_sig != prev_sig
                    and not _is_blank_or_dark_frame(cur_img)
                ):
                    self._debug(
                        f"Activate resolved -> same-PGC still submenu (ln={ln}ms, tm={tm}ms)",
                        f"activate_done outcome=submenu_same_pgc_still pre_tm={pre_tm} state={last_state} sig={cur_sig} elapsed={round(time.monotonic() - start_t, 2)}s",
                    )
                    return ("submenu", last_state, cur_img)
            else:
                prev_long_tm = -1
                frozen_long_tm_polls = 0

            if same_pgc_tm_jump and _is_blank_or_dark_frame(cur_img):
                motion_submenu_polls = 0
                still_polls = 0
                unchanged_since = None
                time.sleep(0.35)
                continue

            if same_pgc_tm_jump and cur_sig != prev_sig:
                saw_same_pgc_jump = True

            changed_menu = (ln != prev_len) or (tm == 0 and cur_sig != prev_sig) or (same_pgc_tm_jump and cur_sig != prev_sig)
            if t == 0 and tm == 0 and changed_menu:
                still_polls += 1
                motion_submenu_polls = 0
                unchanged_since = None
                if still_polls >= 2:
                    self._debug(
                        f"Activate resolved -> submenu (ln={ln}ms, tm=0)",
                        f"activate_done outcome=submenu state={last_state} sig={cur_sig} elapsed={round(time.monotonic() - start_t, 2)}s",
                    )
                    return ("submenu", last_state, cur_img)
            elif t == 0 and ln > 15000 and (ln != prev_len or (same_pgc_tm_jump and cur_sig != prev_sig)):
                motion_submenu_polls += 1
                still_polls = 0
                unchanged_since = None
                if motion_submenu_polls >= 2:
                    if same_pgc_tm_jump:
                        probe_tm = tm
                        time.sleep(0.35)
                        settled_state = self.get_state()
                        if settled_state[0] == 0 and settled_state[2] == ln and settled_state[3] == probe_tm:
                            settled_img = self.snapshot()
                            if not _is_blank_or_dark_frame(settled_img):
                                self._debug(
                                    f"Activate resolved -> same-PGC still submenu (tm={probe_tm}ms)",
                                    f"activate_done outcome=submenu_same_pgc_still_probe pre_tm={pre_tm} state={settled_state} elapsed={round(time.monotonic() - start_t, 2)}s",
                                )
                                return ("submenu", settled_state, settled_img)
                        self._debug(
                            f"Detected same-PGC animated submenu jump ({pre_tm}ms -> {settled_state[3]}ms)",
                            f"same_pgc_tm_jump pre_tm={pre_tm} state={settled_state} elapsed_ms={round(elapsed_ms)}",
                        )
                    self._skip_menu_intro_if_needed()
                    settled_state = self.get_state()
                    settled_img = self.snapshot()
                    if settled_state[0] == 0 and (settled_state[2] == 0 or _is_blank_or_dark_frame(settled_img)):
                        clear_deadline = time.monotonic() + 4.5
                        while time.monotonic() < clear_deadline:
                            _check_cancel(self.cancel_event)
                            time.sleep(0.35)
                            settled_state = self.get_state()
                            settled_img = self.snapshot()
                            if settled_state[0] >= 1 or (
                                settled_state[2] > 0 and not _is_blank_or_dark_frame(settled_img)
                            ):
                                break
                        if settled_state[0] == 0 and settled_state[2] > 15000 and not _is_blank_or_dark_frame(settled_img):
                            chk_tm = settled_state[3]
                            time.sleep(0.35)
                            chk_state = self.get_state()
                            if chk_state[0] == 0 and chk_state[2] == settled_state[2] and chk_state[3] == chk_tm:
                                settled_state = chk_state
                                settled_img = self.snapshot()
                            else:
                                self._skip_menu_intro_if_needed()
                                settled_state = self.get_state()
                                settled_img = self.snapshot()
                    if settled_state[0] >= 1 and settled_state[2] > 0:
                        self._debug(
                            f"Activate resolved -> video title {settled_state[0]} after intro settle",
                            f"activate_done outcome=video_post_intro state={settled_state} elapsed={round(time.monotonic() - start_t, 2)}s",
                        )
                        return ("video", settled_state, settled_img)
                    self._debug(
                        f"Activate resolved -> animated submenu (ln={settled_state[2]}ms, tm={settled_state[3]}ms)",
                        f"activate_done outcome=submenu_motion pre_tm={pre_tm} state={settled_state} elapsed={round(time.monotonic() - start_t, 2)}s",
                    )
                    return ("submenu", settled_state, settled_img)
            else:
                still_polls = 0
                motion_submenu_polls = 0
                if t == 0 and not changed_menu:
                    if unchanged_since is None:
                        unchanged_since = time.monotonic()
                    elif (time.monotonic() - unchanged_since) >= 2.2:
                        self._debug(
                            "Activate resolved -> unchanged (same menu)",
                            f"activate_done outcome=unchanged pre_tm={pre_tm} state={last_state} sig={cur_sig} elapsed={round(time.monotonic() - start_t, 2)}s",
                        )
                        return ("unchanged", last_state, None)

            time.sleep(0.35)

        t, _, ln, tm = last_state
        if t >= 1 and ln > 0:
            self._debug(
                f"Activate deadline -> video title {t} ({ln}ms)",
                f"activate_done outcome=video_deadline state={last_state} elapsed={round(time.monotonic() - start_t, 2)}s",
            )
            return ("video", last_state, transition_img)
        if t == 0 and last_img is not None:
            final_sig = frame_signature(last_img)
            elapsed_ms = (time.monotonic() - start_t) * 1000.0
            is_loop_wrap = (ln == prev_len and pre_tm >= max(0, ln - 10000) and 0 <= tm <= 10000)
            final_same_pgc_jump = (
                ln > 15000
                and ln == prev_len
                and pre_tm >= 0
                and tm > 0
                and not is_loop_wrap
                and not expect_long_video
                and abs((tm - pre_tm) - elapsed_ms) >= 6000
                and final_sig != prev_sig
            )
            if (ln > 0 and ln != prev_len) or (tm == 0 and final_sig != prev_sig) or saw_same_pgc_jump or final_same_pgc_jump:
                if ln > 15000:
                    if not (frozen_long_tm_polls >= 2):
                        self._skip_menu_intro_if_needed()
                    settled_state = self.get_state()
                    settled_img = self.snapshot()
                    if settled_state[0] >= 1 and settled_state[2] > 0:
                        return ("video", settled_state, settled_img)
                    self._debug(
                        f"Activate deadline -> submenu (ln={settled_state[2]}ms, tm={settled_state[3]}ms)",
                        f"activate_done outcome=submenu_deadline pre_tm={pre_tm} state={settled_state} same_pgc_jump={saw_same_pgc_jump or final_same_pgc_jump}",
                    )
                    return ("submenu", settled_state, settled_img)
                return ("submenu", last_state, last_img)
        self._debug(
            "Activate deadline -> unchanged",
            f"activate_done outcome=unchanged_deadline pre_tm={pre_tm} state={last_state} elapsed={round(time.monotonic() - start_t, 2)}s",
        )
        return ("unchanged", last_state, None)

    def return_to_path(self, nav_path: list[int], _attempt: int = 0) -> None:
        if not self._mp or not self._vlc:
            return

        prev_t, _, prev_ln, prev_tm = self.get_state()
        self._debug(
            f"Returning to path {_fmt_nav_moves(nav_path)}",
            f"return_to_path target={_fmt_nav_moves(nav_path)} prev=({prev_t},_,{prev_ln},{prev_tm}) root_len={self.root_length_ms} root_reentry={self.root_reentry_length_ms}",
        )
        with self._frame_lock:
            prev_fc = self._frame_count
        prev_vid_sig = frame_signature(self.snapshot()) if (prev_t >= 1 and prev_fc > 0) else ""
        prev_looks_like_root = prev_t == 0 and self._looks_like_root_frame(self.snapshot())
        same_len_non_root = (
            prev_t == 0
            and not prev_looks_like_root
            and self.root_length_ms > 0
            and abs(prev_ln - self.root_length_ms) <= 250
        )
        strategy = "already_at_root"

        def _at_root_menu(t_val: int, ln_val: int, tm_val: int = -1) -> bool:
            if t_val != 0 or ln_val <= 0:
                return False
            if same_len_non_root and not self._looks_like_root_frame(self.snapshot()):
                return False
            if prev_t >= 1 and prev_ln > 0 and abs(ln_val - prev_ln) <= 250:
                if tm_val == prev_tm or self.root_length_ms == 0 or (
                    abs(prev_ln - self.root_length_ms) > 250
                    and (self.root_reentry_length_ms == 0 or abs(prev_ln - self.root_reentry_length_ms) > 250)
                ):
                    return False
            if (
                prev_t == 0
                and prev_ln > 0
                and abs(ln_val - prev_ln) <= 250
                and self.root_length_ms > 0
                and abs(prev_ln - self.root_length_ms) > 250
                and (self.root_reentry_length_ms == 0 or abs(prev_ln - self.root_reentry_length_ms) > 250)
            ):
                return False
            if self.root_length_ms > 0:
                if abs(ln_val - self.root_length_ms) <= 250:
                    return True
                # Some animated DVD main menus (e.g. Disney) use a shorter loop on re-entry
                if self.root_length_ms >= 20000 and (0.70 * self.root_length_ms <= ln_val <= self.root_length_ms + 250):
                    return True
                return False
            return True

        did_restart = False
        already_at_root = prev_t == 0 and prev_looks_like_root and _at_root_menu(prev_t, prev_ln, prev_tm)

        if self.root_chapter > 2:
            chapter_candidates = list(dict.fromkeys([1, 2, self.root_chapter]))
        else:
            chapter_candidates = list(dict.fromkeys([max(1, self.root_chapter), 1, 2]))

        def _try_root_chapters(require_fc: int | None = None) -> tuple[int, int, int, int]:
            st_cur = self.get_state()
            for ch in chapter_candidates:
                _check_cancel(self.cancel_event)
                if st_cur[0] != 0:
                    self._vlc.libvlc_media_player_set_title(self._mp, 0)
                    time.sleep(0.25)
                self._vlc.libvlc_media_player_set_chapter(self._mp, ch)
                for _ in range(5):
                    _check_cancel(self.cancel_event)
                    time.sleep(0.25)
                    st_cur = self.get_state()
                    with self._frame_lock:
                        cur_fc_chk = self._frame_count
                    fc_ok = (require_fc is None) or (cur_fc_chk >= require_fc)
                    if _at_root_menu(st_cur[0], st_cur[2], st_cur[3]) and fc_ok:
                        return st_cur
            return st_cur

        st_mp = int(self._vlc.libvlc_media_player_get_state(self._mp))
        if st_mp in (5, 6, 7):
            self._vlc.libvlc_media_player_play(self._mp)
            time.sleep(0.6)
        if already_at_root:
            strategy = "already_at_root"
            t, c, ln, tm = _try_root_chapters()
            if (
                self.root_chapter > 2
                and t == 0
                and abs(prev_ln - self.root_length_ms) <= 250
                and abs(ln - prev_ln) > 250
            ):
                # On discs like Atlantis, the first jump from ch=5 (57433ms) -> ch=1 (41300ms)
                # leaves the cursor on PLAY; re-entering ch=1 resets it cleanly to the entry button.
                self._vlc.libvlc_media_player_set_chapter(self._mp, chapter_candidates[0])
                time.sleep(0.6)
                t, c, ln, tm = self.get_state()
        else:
            strategy = "set_title"
            self._vlc.libvlc_media_player_set_title(self._mp, 0)
            t, c, ln, tm = self.get_state()
            for _ in range(4):
                _check_cancel(self.cancel_event)
                time.sleep(0.25)
                t, c, ln, tm = self.get_state()
                if _at_root_menu(t, ln, tm):
                    break
            if not _at_root_menu(t, ln, tm):
                strategy = "root_chapters"
                t, c, ln, tm = _try_root_chapters()
        if not _at_root_menu(t, ln, tm):
            strategy = "popup"
            # UOP-protected title, sticky submenu, or async set_title(0) still holding stale video length
            self.navigate(NAV_POPUP, settle_sec=0.8)
            t, c, ln, tm = self.get_state()
            for _ in range(6):
                _check_cancel(self.cancel_event)
                if _at_root_menu(t, ln, tm):
                    break
                time.sleep(0.25)
                t, c, ln, tm = self.get_state()
            if not _at_root_menu(t, ln, tm):
                strategy = "stop_play_restart"
                did_restart = True
                self._vlc.libvlc_media_player_stop(self._mp)
                time.sleep(0.3)
                self._vlc.libvlc_media_player_play(self._mp)
                for poll_i in range(12):
                    _check_cancel(self.cancel_event)
                    time.sleep(0.35)
                    t, c, ln, tm = self.get_state()
                    if _at_root_menu(t, ln, tm):
                        break
                    if poll_i >= 3 and self.root_length_ms == 0 and t == 0 and ln > 0:
                        break
                if not _at_root_menu(t, ln, tm):
                    t, c, ln, tm = self._escape_opening_bumpers_if_needed()
                if not _at_root_menu(t, ln, tm):
                    self._vlc.libvlc_media_player_set_title(self._mp, 0)
                    time.sleep(0.35)
                    t, c, ln, tm = self.get_state()
                    if not _at_root_menu(t, ln, tm):
                        t, c, ln, tm = _try_root_chapters()
        if t == 0 and ln == 0:
            for _ in range(12):
                _check_cancel(self.cancel_event)
                time.sleep(0.35)
                t, c, ln, tm = self.get_state()
                if _at_root_menu(t, ln, tm):
                    break
        if not _at_root_menu(t, ln, tm) and t == 0 and (c == 0 or 0 < ln <= 15000):
            if self.root_chapter != 2:
                self._vlc.libvlc_media_player_set_chapter(self._mp, 2)
                time.sleep(0.8)
                t, _, ln, tm = self.get_state()
            if not _at_root_menu(t, ln, tm) and t == 0 and 0 < ln <= 15000:
                for _ in range(20):
                    _check_cancel(self.cancel_event)
                    t, _, ln, tm = self.get_state()
                    if _at_root_menu(t, ln, tm) or (self.root_length_ms == 0 and t == 0 and ln > 15000):
                        break
                    time.sleep(0.35)
        if prev_t >= 1 and prev_fc > 0 and not did_restart:
            frame_refreshed = False
            for _ in range(15):
                _check_cancel(self.cancel_event)
                with self._frame_lock:
                    cur_fc = self._frame_count
                if cur_fc >= prev_fc + 3 and (
                    frame_signature(self.snapshot()) != prev_vid_sig
                    or cur_fc >= prev_fc + 10
                ):
                    frame_refreshed = True
                    break
                time.sleep(0.2)
            if not frame_refreshed:
                strategy = "decoder_reset"
                did_restart = True
                # libvlc occasionally freezes its video decoder when jumping directly from a title
                # back to title 0 (e.g. after seeking inside a movie). Reset via stop()/play().
                self._vlc.libvlc_media_player_stop(self._mp)
                time.sleep(0.3)
                with self._frame_lock:
                    stop_fc = self._frame_count
                self._vlc.libvlc_media_player_play(self._mp)
                for poll_i in range(12):
                    _check_cancel(self.cancel_event)
                    time.sleep(0.35)
                    t, c, ln, tm = self.get_state()
                    with self._frame_lock:
                        cur_fc = self._frame_count
                    if _at_root_menu(t, ln, tm) and cur_fc >= stop_fc + 3:
                        break
                    if poll_i >= 3 and self.root_length_ms == 0 and t == 0 and ln > 0 and cur_fc >= stop_fc + 3:
                        break
                t, c, ln, tm = self.get_state()
                if not _at_root_menu(t, ln, tm):
                    t, c, ln, tm = self._escape_opening_bumpers_if_needed()
                if not _at_root_menu(t, ln, tm):
                    self._vlc.libvlc_media_player_set_title(self._mp, 0)
                    time.sleep(0.35)
                    t, c, ln, tm = self.get_state()
                    if not _at_root_menu(t, ln, tm):
                        t, c, ln, tm = _try_root_chapters(require_fc=stop_fc + 3)
        t_chk, _, ln_chk, tm_chk = self.get_state()
        if (
            did_restart
            and self.root_reentry_length_ms > 0
            and self.root_chapter > 2
            and _at_root_menu(t_chk, ln_chk, tm_chk)
            and abs(ln_chk - self.root_length_ms) <= 250
        ):
            self._vlc.libvlc_media_player_set_chapter(self._mp, 1)
            time.sleep(0.8)
            t_chk, _, ln_chk, tm_chk = self.get_state()
        if (
            _at_root_menu(t_chk, ln_chk, tm_chk)
            and (prev_t != 0 or abs(ln_chk - prev_ln) > 250)
            and self.root_length_ms >= 20000
            and abs(ln_chk - self.root_length_ms) > 250
        ):
            self.root_reentry_length_ms = ln_chk
        self._debug(
            f"Root menu restored via {strategy}",
            f"return_root_ok strategy={strategy} state=({t_chk},_,{ln_chk},{tm_chk}) did_restart={did_restart}",
        )
        if self._frame_count > 0 and not did_restart and prev_t == 0 and prev_tm > 2000:
            seek_flush_deadline = time.monotonic() + 2.0
            while time.monotonic() < seek_flush_deadline:
                _check_cancel(self.cancel_event)
                st_f = self.get_state()
                with self._frame_lock:
                    fc_f = self._frame_count
                if fc_f >= prev_fc + 3 and (abs(st_f[3] - prev_tm) > 1500 or st_f[3] < prev_tm):
                    break
                time.sleep(0.15)
        prev_force = self._force_skip_still_check
        self._force_skip_still_check = self._root_is_animated
        try:
            self._skip_menu_intro_if_needed()
        finally:
            self._force_skip_still_check = prev_force
        for step_i, act in enumerate(nav_path):
            if act == NAV_ACTIVATE:
                before_t, _, before_len, before_tm = self.get_state()
                before_sig = frame_signature(self.snapshot())
                act_start = time.monotonic()
                self.navigate(act, settle_sec=1.2)
                prev_tm = -1
                frozen_polls = 0
                still_changed_polls = 0
                is_still_cell = False
                tm_jumped = False
                for _ in range(20):
                    _check_cancel(self.cancel_event)
                    t, _, ln, tm = self.get_state()
                    if t != 0:
                        break
                    cur_img_r = self.snapshot()
                    cur_sig = frame_signature(cur_img_r)
                    sig_changed = cur_sig != before_sig
                    if not sig_changed and ln == before_len:
                        time.sleep(0.3)
                        continue
                    if (0 < ln <= 15000 and tm > 0) or (ln == 0 and tm > 0):
                        if ln > 0 and tm == prev_tm and sig_changed:
                            frozen_polls += 1
                            if frozen_polls >= 2:
                                is_still_cell = True
                                break
                        else:
                            frozen_polls = 0
                        prev_tm = tm
                        time.sleep(0.35)
                        continue
                    if ln > 15000 and tm > 0:
                        if _is_blank_or_dark_frame(cur_img_r):
                            frozen_polls = 0
                            still_changed_polls = 0
                            time.sleep(0.35)
                            continue
                        elapsed_ms = (time.monotonic() - act_start) * 1000.0
                        is_loop_wrap = (ln == before_len and before_tm >= max(0, ln - 10000) and 0 <= tm <= 10000)
                        tm_jumped = (
                            ln == before_len
                            and before_tm >= 0
                            and not is_loop_wrap
                            and abs((tm - before_tm) - elapsed_ms) >= 6000
                        )
                        if tm == prev_tm and sig_changed:
                            frozen_polls += 1
                            if frozen_polls >= 2:
                                is_still_cell = True
                                break
                            time.sleep(0.35)
                            continue
                        else:
                            frozen_polls = 0
                        prev_tm = tm
                        if ln == before_len and not tm_jumped:
                            time.sleep(0.3)
                            continue
                        if tm_jumped and sig_changed and still_changed_polls == 0:
                            # Wait at least one more poll so a frozen still cell is detected before breaking
                            still_changed_polls = 1
                            time.sleep(0.35)
                            continue
                    if sig_changed:
                        still_changed_polls += 1
                        if still_changed_polls >= 2:
                            break
                    time.sleep(0.3)
                time.sleep(0.4)
                t_sub, _, ln_sub, tm_sub = self.get_state()
                if t_sub == 0 and (ln_sub == 0 or _is_blank_or_dark_frame(self.snapshot())):
                    clear_deadline = time.monotonic() + 4.5
                    while time.monotonic() < clear_deadline:
                        _check_cancel(self.cancel_event)
                        time.sleep(0.35)
                        t_sub, _, ln_sub, tm_sub = self.get_state()
                        if t_sub != 0 or (ln_sub > 0 and not _is_blank_or_dark_frame(self.snapshot())):
                            break
                    if t_sub == 0 and ln_sub > 15000 and not is_still_cell:
                        chk_tm = tm_sub
                        time.sleep(0.35)
                        t2, _, ln2, tm2 = self.get_state()
                        if t2 == 0 and ln2 == ln_sub and tm2 == chk_tm:
                            is_still_cell = True
                        t_sub, ln_sub, tm_sub = t2, ln2, tm2
                self._debug(
                    f"Replayed ACTIVATE step {step_i + 1}/{len(nav_path)}",
                    f"replay_act pre=({before_t},{before_len},{before_tm}) post=({t_sub},{ln_sub},{tm_sub}) tm_jumped={tm_jumped} still_cell={is_still_cell}",
                )
                if (
                    _attempt == 0
                    and t_sub == 0
                    and before_len > 15000
                    and ln_sub == before_len
                    and not tm_jumped
                    and not is_still_cell
                ):
                    self._debug(
                        f"Replay ACTIVATE step {step_i + 1}/{len(nav_path)} did not leave menu; retrying return_to_path",
                        f"replay_act_retry step={step_i + 1} len={ln_sub} pre_tm={before_tm} post_tm={tm_sub}",
                    )
                    return self.return_to_path(nav_path, _attempt=1)
                if t_sub == 0 and ln_sub > 15000 and not is_still_cell:
                    self._skip_menu_intro_if_needed()
            else:
                self.navigate(act, settle_sec=0.35)

    def _release_vlc(self) -> None:
        try:
            if self._mp and self._vlc:
                self._vlc.libvlc_media_player_stop(self._mp)
                self._vlc.libvlc_media_player_release(self._mp)
        finally:
            self._mp = None
        try:
            if self._media and self._vlc:
                self._vlc.libvlc_media_release(self._media)
        finally:
            self._media = None
        try:
            if self._inst and self._vlc:
                self._vlc.libvlc_release(self._inst)
        finally:
            self._inst = None

    def close(self) -> None:
        # Guard against libvlc_media_player_stop stalling on a spinning optical drive during Stop
        rel_thread = threading.Thread(target=self._release_vlc, daemon=True)
        rel_thread.start()
        rel_thread.join(timeout=2.5)
        if self._dll_dir_handle is not None:
            try:
                self._dll_dir_handle.close()
            except Exception:
                pass
            self._dll_dir_handle = None

    def __enter__(self) -> "HeadlessDvdPlayer":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _encode_pil_b64(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii")


_WIN_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
$imgPath = $env:MKVAUTO_OCR_IMG
if (-not $imgPath -or -not (Test-Path -LiteralPath $imgPath)) { '[]'; exit 0 }
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await-WinRt($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Foundation.IAsyncOperation`1,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $ocr) { '[]'; exit 0 }
$file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
try {
    $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $w = [double][Math]::Max(1, $bmp.PixelWidth)
    $h = [double][Math]::Max(1, $bmp.PixelHeight)
    $res = Await-WinRt ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $out = New-Object System.Collections.Generic.List[object]
    foreach ($line in $res.Lines) {
        $txt = ($line.Text -replace '\s+', ' ').Trim()
        if (-not $txt) { continue }
        $minX = $w; $minY = $h; $maxX = 0.0; $maxY = 0.0
        foreach ($wd in $line.Words) {
            $r = $wd.BoundingRect
            if ($r.X -lt $minX) { $minX = $r.X }
            if ($r.Y -lt $minY) { $minY = $r.Y }
            if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
            if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
        }
        $out.Add([pscustomobject]@{
            text = $txt
            x = [Math]::Round((($minX + $maxX) * 50.0 / $w), 1)
            y = [Math]::Round((($minY + $maxY) * 50.0 / $h), 1)
            x0 = [Math]::Round(($minX * 100.0 / $w), 1)
            y0 = [Math]::Round(($minY * 100.0 / $h), 1)
            x1 = [Math]::Round(($maxX * 100.0 / $w), 1)
            y1 = [Math]::Round(($maxY * 100.0 / $h), 1)
        })
    }
    if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $out.ToArray() -Compress -Depth 3 }
} finally {
    $stream.Dispose()
}
"""


def _unrotate_ocr_lines(
    lines: list[dict[str, Any]],
    img_size: tuple[int, int],
    angle_deg: float,
) -> list[dict[str, Any]]:
    """Map OCR line boxes from a PIL CCW-rotated (expand=False) image back to original 0..100% coords."""
    w = float(max(1, img_size[0]))
    h = float(max(1, img_size[1]))
    cx, cy = w * 0.5, h * 0.5
    rad = math.radians(angle_deg)
    cos_t = math.cos(rad)
    sin_t = math.sin(rad)
    out: list[dict[str, Any]] = []
    for ln in lines:
        x0 = float(ln.get("x0", ln.get("x", 0.0))) * w / 100.0
        y0 = float(ln.get("y0", ln.get("y", 0.0))) * h / 100.0
        x1 = float(ln.get("x1", ln.get("x", 0.0))) * w / 100.0
        y1 = float(ln.get("y1", ln.get("y", 0.0))) * h / 100.0
        orig_pts = []
        for rx, ry in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            dx = rx - cx
            dy = ry - cy
            xo = cx + dx * cos_t - dy * sin_t
            yo = cy + dx * sin_t + dy * cos_t
            orig_pts.append((xo, yo))
        ux0 = max(0.0, min(100.0, min(p[0] for p in orig_pts) * 100.0 / w))
        uy0 = max(0.0, min(100.0, min(p[1] for p in orig_pts) * 100.0 / h))
        ux1 = max(0.0, min(100.0, max(p[0] for p in orig_pts) * 100.0 / w))
        uy1 = max(0.0, min(100.0, max(p[1] for p in orig_pts) * 100.0 / h))
        out.append(
            {
                "text": str(ln.get("text") or ""),
                "x": round((ux0 + ux1) * 0.5, 1),
                "y": round((uy0 + uy1) * 0.5, 1),
                "x0": round(ux0, 1),
                "y0": round(uy0, 1),
                "x1": round(ux1, 1),
                "y1": round(uy1, 1),
            }
        )
    out.sort(key=lambda r: (r["y"], r["x"]))
    return out


def ocr_menu_screen(
    img: Image.Image,
    cancel_event: threading.Event | None = None,
    try_rotated: bool = False,
) -> list[dict[str, Any]]:
    """Run native Windows OCR on a DVD/Blu-ray menu screenshot and return text lines with 0..100% boxes."""
    if sys.platform != "win32":
        return []
    _check_cancel(cancel_event)

    def _run_win_ocr(target: Image.Image) -> list[dict[str, Any]]:
        _check_cancel(cancel_event)
        tmp_path: str | None = None
        proc: subprocess.Popen[str] | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="mkvauto_ocr_", suffix=".png")
            os.close(fd)
            target.save(tmp_path, format="PNG")
            env = dict(os.environ)
            env["MKVAUTO_OCR_IMG"] = tmp_path
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WIN_OCR_PS],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 12.0
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    raise OperationCancelledError("DVD menu crawl stopped by user.")
                if time.monotonic() >= deadline:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return []
                if cancel_event is not None:
                    cancel_event.wait(timeout=0.05)
                else:
                    time.sleep(0.05)
            if proc.returncode != 0:
                return []
            raw = (proc.stdout.read() if proc.stdout else "").strip()
            if not raw:
                return []
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            if not isinstance(data, list):
                return []
            lines: list[dict[str, Any]] = []
            for row in data:
                if not isinstance(row, dict):
                    continue
                txt = str(row.get("text") or "").strip()
                if not txt:
                    continue
                lines.append(
                    {
                        "text": txt,
                        "x": float(row.get("x") or 0.0),
                        "y": float(row.get("y") or 0.0),
                        "x0": float(row.get("x0") or 0.0),
                        "y0": float(row.get("y0") or 0.0),
                        "x1": float(row.get("x1") or 0.0),
                        "y1": float(row.get("y1") or 0.0),
                    }
                )
            lines.sort(key=lambda r: (r["y"], r["x"]))
            return lines
        except OperationCancelledError:
            raise
        except Exception:
            return []
        finally:
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    try:
        rgb = img.convert("RGB")
        w, h = rgb.size
        if w <= 0 or h <= 0:
            return []
    except Exception:
        return []

    def _maybe_autocontrast_gray(target: Image.Image, base_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not try_rotated or len(base_lines) > 2 or max_dim < 480:
            return base_lines
        gray_l = target.convert("L")
        lo, hi = gray_l.getextrema()
        if (hi - lo) < 30:
            return base_lines
        enh = ImageOps.autocontrast(gray_l.filter(ImageFilter.SMOOTH)).convert("RGB")
        best = base_lines
        _check_cancel(cancel_event)
        cand_1x = _run_win_ocr(enh)
        if len(cand_1x) > len(best):
            best = cand_1x
        if len(best) <= 2 and max_dim * 2 <= 2400:
            cand_2x = _run_win_ocr(enh.resize((w * 2, h * 2), Image.Resampling.LANCZOS))
            if len(cand_2x) > len(best):
                best = cand_2x
        return best

    def _maybe_deskew(target: Image.Image, base_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not try_rotated or len(base_lines) > 2 or max_dim < 480:
            return base_lines
        tw, th = target.size
        samples = [
            target.getpixel((0, 0)),
            target.getpixel((tw - 1, 0)),
            target.getpixel((0, th - 1)),
            target.getpixel((tw - 1, th - 1)),
            target.getpixel((tw // 2, 0)),
            target.getpixel((tw // 2, th - 1)),
        ]
        fill_rgb = tuple(int(round(sum(px[c] for px in samples) / len(samples))) for c in range(3))
        best = base_lines
        for angle in (-10.0, 10.0, -15.0, 15.0):
            _check_cancel(cancel_event)
            rot = target.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=fill_rgb)
            # Try 1x rotated frame first (WinRT layout often collapses to 0 lines on 2x-upscaled rotated DVD frames).
            cand_raw = _run_win_ocr(rot)
            if len(cand_raw) <= 2 and max(tw, th) <= 800 and max(tw, th) * 2 <= 2400:
                alt_raw = _run_win_ocr(rot.resize((tw * 2, th * 2), Image.Resampling.LANCZOS))
                if len(alt_raw) > len(cand_raw):
                    cand_raw = alt_raw
            if len(cand_raw) > len(best):
                best = _unrotate_ocr_lines(cand_raw, (tw, th), angle)
                if len(best) >= 5:
                    break
        return best

    max_dim = max(w, h)
    # Full-frame HD captures (e.g. 960x540 Blu-ray frames) work faster and more reliably at 1x because
    # upscaling noisy frames to 1920x1080 can cause WinRT's layout detector to collapse to 0-1 lines.
    # Keep 2x-first for smaller DVD frames (720x480) and tight slot crops, retrying the alternate scale
    # only when results are sparse.
    if max_dim > 800:
        lines = _run_win_ocr(rgb)
        if len(lines) <= 2 and max_dim * 2 <= 2400:
            alt = _run_win_ocr(rgb.resize((w * 2, h * 2), Image.Resampling.LANCZOS))
            if len(alt) > len(lines):
                lines = alt
        lines = _maybe_autocontrast_gray(rgb, lines)
        return _maybe_deskew(rgb, lines)

    up = rgb.resize((w * 2, h * 2), Image.Resampling.LANCZOS) if max_dim * 2 <= 2400 else rgb
    lines = _run_win_ocr(up)
    if up is not rgb and len(lines) <= (2 if max_dim >= 600 else 0):
        alt = _run_win_ocr(rgb)
        if len(alt) > len(lines):
            lines = alt
    lines = _maybe_autocontrast_gray(rgb, lines)
    return _maybe_deskew(rgb, lines)


def _format_ocr_lines_for_prompt(ocr_lines: list[dict[str, Any]] | None, limit: int = 40) -> str:
    if not ocr_lines:
        return ""
    rows: list[str] = []
    for ln in ocr_lines[:limit]:
        txt = str(ln.get("text") or "").strip()
        if not txt:
            continue
        x = float(ln.get("x") or 0.0)
        y = float(ln.get("y") or 0.0)
        if "x0" in ln and "x1" in ln and "y0" in ln and "y1" in ln:
            rows.append(
                f"- {txt!r} @ center=({x:.1f}%, {y:.1f}%) "
                f"box=[{float(ln['x0']):.0f}, {float(ln['y0']):.0f}, {float(ln['x1']):.0f}, {float(ln['y1']):.0f}]"
            )
        else:
            rows.append(f"- {txt!r} @ center=({x:.1f}%, {y:.1f}%)")
    if not rows:
        return ""
    return (
        "OCR text lines detected on this screenshot (coordinates are 0..100% of width/height):\n"
        + "\n".join(rows)
        + "\nUse these OCR boxes to anchor accurate (x, y) coordinates and text, while inspecting the "
        "actual screenshot directly to correct any OCR noise on slanted/stylized fonts, include poster-art "
        "buttons that OCR missed, and determine which single button currently holds the cursor/highlight.\n\n"
    )


def analyze_menu_screen_with_ai(
    img: Image.Image,
    menu_path: str = "",
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    log_cb: LogCallback | None = None,
    ocr_lines: list[dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Read selectable DVD menu items, layout, coordinates, and active cursor highlight via OCR + AI vision."""
    img_b64 = _encode_pil_b64(img)
    ocr_block = _format_ocr_lines_for_prompt(ocr_lines)
    system_prompt = (
        "You inspect DVD-Video menu screenshots alongside OCR text/coordinates. "
        "Read EVERY selectable button or text option on screen in visual reading order accurately, "
        "and identify which option currently has the active cursor highlight. Respond ONLY with valid JSON."
    )
    user_prompt = (
        f"Current menu breadcrumb: {menu_path or 'Main Menu'}\n\n"
        f"{ocr_block}"
        "Identify:\n"
        "1) menu_type: 'main_menu', 'extras_menu', 'deleted_scenes_menu', 'episodes_menu', "
        "'scenes_chapters', 'setup_audio', 'cast_crew_bios', or 'other'. "
        "CRITICAL: IGNORE the breadcrumb name if the screen clearly shows a Scene Selection / Chapters grid "
        "(e.g. numbered chapter thumbnails or page ranges like '1-4', '5-8', '9-12', '13-16') — ALWAYS return "
        "'scenes_chapters'! If a Languages/Audio/Subtitles setup panel is open on screen, menu_type MUST be "
        "'setup_audio' even if a persistent bottom navigation bar (PLAY / BONUS FEATURES / SCENES) is still visible.\n"
        "2) menu_title: short heading shown on screen. "
        "Do NOT put a selectable button like 'PLAY' or 'PLAY MOVIE' into menu_title instead of items — "
        "'PLAY' / 'PLAY MOVIE' is ALWAYS a selectable item (kind='play_main') on a Main Menu!\n"
        "3) layout: 'horizontal' if options are in a single left-to-right row, 'vertical' if stacked in one column, "
        "or 'grid' for staggered buttons or multi-column layouts\n"
        "4) highlighted_index: 0-based index of whichever item currently looks highlighted/selected "
        "(checkered flag, orange/yellow stripe, green/yellow pill, outline box, glowing circle, triangle, or icon next to it, default 0)\n"
        "5) highlighted_label: exact label string of the currently highlighted item (from items below, or empty string if unclear)\n"
        "6) items: ordered list of every selectable menu item on screen:\n"
        "   - On a Main Menu, ALWAYS inspect the screenshot above the first OCR line for a large/stylized 'PLAY' or "
        "'PLAY MOVIE' button (even if highlighted purple/yellow or partially overlapped by character art so OCR missed it) "
        "and include it in items with kind='play_main'.\n"
        "   - CRITICAL: Do NOT skip the currently highlighted first option just because a bright stripe, glow, "
        "or banner overlays it near the menu title! Check EVERY OCR line vertically between the heading and "
        "bottom nav bar; if it names a featurette, guide, trailer, or extra, include it. Fix any garbled OCR "
        "letters by reading the actual screenshot directly instead of blindly copying OCR typos.\n"
        "   - label: transcribe each selectable button/option EXACT letter-for-letter as shown on screen "
        "(do NOT invent words, translate, or insert underscores; e.g. write 'Marsupial Magic' not 'Marsupial_Hop'). "
        "Include selectable movie-poster/cover-art buttons if shown (e.g. 'Virginia\\'s Run', 'Just 4 Kicks', 'Sleepover'). "
        "Ignore non-selectable promotional/footer notices (like DVD-ROM, copyright URLs, or 'SPECIAL FEATURES CONTAIN UNRATED MATERIAL'), "
        "non-selectable descriptive headings above On/Off toggles (e.g. 'Commentary with Director...' when followed by separate On and Off options), "
        "AND the screen's own non-selectable section heading/title (e.g. 'MUSIC VIDEOS', 'THEATRICAL TRAILERS', 'DAMAGE CONTROL').\n"
        "   - Always include selectable quoted movie/trailer titles listed under headings like 'ALSO FROM ...:' (even when highlighted green/colored so OCR missed them).\n"
        "   - Keep multi-line button titles together as ONE single item (e.g. 'DisneyPedia: Atlantis: Fact Or Fiction', 'Beauty And The Beast', 'Cinderella II: Dreams Come True') — do NOT split stacked lines of one selectable button (including a quoted subtitle line directly beneath its title) into separate items.\n"
        "   - kind: one of 'play_main', 'submenu_extras', 'submenu_deleted_scenes', 'submenu_episodes', "
        "'extra_clip', 'deleted_scene', 'trailer', 'episode', 'commentary', 'scenes_chapters', 'setup_audio', 'back_or_nav', 'next_page', 'other' "
        "(use 'setup_audio' for standalone 'On'/'Off' commentary/audio toggle buttons; when a commentary row has separate selectable 'ON'/'OFF' buttons beside it, include 'ON' and 'OFF' as separate items with kind='setup_audio' and check if 'ON' or 'OFF' holds the highlight/underline).\n"
        "   - is_persistent_nav: true if this button belongs ONLY to a persistent bottom/root navigation bar "
        "(like PLAY / PLAY MOVIE / BONUS FEATURES / SPECIAL FEATURES / LANGUAGES / SCENES / MAIN MENU on submenus), false if it belongs to the active menu/panel itself. "
        "ALWAYS include pagination buttons like 'MORE', 'NEXT', 'NEXT PAGE', or 'PAGE 2' in items with kind='next_page' and is_persistent_nav=false.\n"
        "   - x: integer 0..100 approximate horizontal center percentage on screen (anchor to OCR box center when available)\n"
        "   - y: integer 0..100 approximate vertical center percentage on screen (anchor to OCR box center when available)\n"
        f"   - suggested_plex_folder: null or one of {json.dumps(ALLOWED_EXTRA_FOLDERS)}\n\n"
        "Return ONLY JSON:\n"
        '{"menu_type": str, "menu_title": str, "layout": "horizontal"|"vertical"|"grid", '
        '"highlighted_index": int, "highlighted_label": str, "items": [{"label": str, "kind": str, "is_persistent_nav": bool, '
        '"x": int, "y": int, "suggested_plex_folder": str|null}]}'
    )

    chosen = (provider or "ollama").strip().lower()
    if chosen == "gemini":
        if not gemini_api_key.strip():
            raise ValueError("Gemini API key is not configured.")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [
                        {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                        {"text": f"{system_prompt}\n\n{user_prompt}"},
                    ]
                }
            ],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        }
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(url, headers={"x-goog-api-key": gemini_api_key.strip()}, json=payload)
            resp.raise_for_status()
            body = resp.json()
        raw_text = (
            body.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "{}")
        )
        parsed = extract_json_object(raw_text)
    else:
        parsed = call_ollama_chat_json(
            base_url=ollama_base_url,
            model=ollama_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            images_b64=[img_b64],
            api_key=ollama_api_key,
            temperature=0.1,
            log_cb=log_cb,
            stage="disc_menu",
            cancel_event=cancel_event,
        )

    def _extract_clean(parsed_obj: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int, str]:
        raw_items = parsed_obj.get("items") or []
        if not isinstance(raw_items, list):
            raw_items = []
        raw_cnt = len(raw_items)
        cleaned = [it for it in raw_items if isinstance(it, dict) and str(it.get("label") or "").strip()]
        idx_hl = int(parsed_obj.get("highlighted_index") or 0)
        lbl_hl = str(parsed_obj.get("highlighted_label") or "").strip()
        if lbl_hl and cleaned:
            item_labels = [str(it.get("label") or "").strip() for it in cleaned]
            matched_hl = _match_candidate_label(lbl_hl, item_labels)
            if matched_hl:
                for i, il in enumerate(item_labels):
                    if il.lower() == matched_hl.lower():
                        idx_hl = i
                        break
        return cleaned, raw_cnt, idx_hl, lbl_hl

    clean_items, raw_count, hl_idx, hl_label_raw = _extract_clean(parsed)
    if chosen != "gemini":
        is_degenerated = (
            (raw_count >= len(clean_items) + 3)
            or (
                len(clean_items) <= 2
                and hl_idx >= max(2, len(clean_items))
                and len(ocr_lines or []) >= 4
            )
        )
        if is_degenerated:
            if log_cb:
                log_cb(
                    "Local LLM menu item list looked malformed; retrying once...",
                    f"ai_items_degenerated raw={raw_count} clean={len(clean_items)} hl_idx={hl_idx}",
                    "warn",
                    "disc_menu",
                )
            retry_prompt = (
                user_prompt
                + '\n\nCRITICAL: Every element inside "items" MUST be a JSON object '
                '{"label": str, "kind": str, "is_persistent_nav": bool, "x": int, "y": int, '
                '"suggested_plex_folder": str|null}. NEVER emit bare strings or placeholder text inside "items".'
            )
            retry_parsed = call_ollama_chat_json(
                base_url=ollama_base_url,
                model=ollama_model,
                system_prompt=system_prompt,
                user_prompt=retry_prompt,
                images_b64=[img_b64],
                api_key=ollama_api_key,
                temperature=0.25,
                log_cb=log_cb,
                stage="disc_menu",
                cancel_event=cancel_event,
            )
            r_clean, r_raw, r_hl_idx, r_hl_label = _extract_clean(retry_parsed)
            if len(r_clean) > len(clean_items) or (len(r_clean) == len(clean_items) and r_raw < raw_count):
                parsed = retry_parsed
                clean_items, raw_count, hl_idx, hl_label_raw = r_clean, r_raw, r_hl_idx, r_hl_label
    return {
        "menu_type": str(parsed.get("menu_type") or "other"),
        "menu_title": str(parsed.get("menu_title") or menu_path or "Menu"),
        "layout": str(parsed.get("layout") or "vertical").lower(),
        "highlighted_index": hl_idx,
        "highlighted_label": hl_label_raw,
        "items": clean_items,
    }


def identify_highlighted_item_with_ai(
    img: Image.Image,
    candidate_labels: list[str],
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    log_cb: LogCallback | None = None,
    ocr_lines: list[dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Identify which single menu option from candidate_labels is currently highlighted."""
    clean_candidates = [str(c).strip() for c in candidate_labels if str(c).strip()]
    if not clean_candidates:
        return None
    img_b64 = _encode_pil_b64(img)
    ocr_block = _format_ocr_lines_for_prompt(ocr_lines, limit=25)
    system_prompt = (
        "Identify which ONE menu button/option is currently highlighted in this DVD menu screenshot. "
        "Respond ONLY with valid JSON."
    )
    user_prompt = (
        f"Candidate buttons on screen: {json.dumps(clean_candidates)}\n"
        f"{ocr_block}"
        "Compare all candidate buttons and find the ONE button that visually stands out as selected/highlighted "
        "(e.g. a horizontal underline bar — orange, red, white, yellow, or colored line — directly beneath only that button, "
        "bold/colored accent text such as purple/orange/yellow while other options are black/white/dim, "
        "crisp bright white text while the other buttons are dim/orange/gold/gray, "
        "a brighter glowing outline box or filled highlight bar/pill, a checkered flag, "
        "a bright yellow/colored icon or symbol flanking one or both sides of only that button, "
        "or a pointer/arrow/icon beside only that button). "
        "Do NOT pick an orange/yellow button just because it is colored if another button is crisp bright white or has an underline.\n"
        'Return ONLY JSON: {"highlighted_label": "<exact label from candidates or empty string>"}'
    )
    chosen = (provider or "ollama").strip().lower()
    try:
        if chosen == "gemini":
            if not gemini_api_key.strip():
                return None
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                            {"text": f"{system_prompt}\n\n{user_prompt}"},
                        ]
                    }
                ],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            }
            with httpx.Client(timeout=45.0) as client:
                resp = client.post(url, headers={"x-goog-api-key": gemini_api_key.strip()}, json=payload)
                resp.raise_for_status()
                body = resp.json()
            raw_text = (
                body.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "{}")
            )
            parsed = extract_json_object(raw_text)
        else:
            parsed = call_ollama_chat_json(
                base_url=ollama_base_url,
                model=ollama_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images_b64=[img_b64],
                api_key=ollama_api_key,
                temperature=0.0,
                log_cb=log_cb,
                stage="disc_menu",
                cancel_event=cancel_event,
            )
    except OperationCancelledError:
        raise
    except Exception:
        return None
    raw = str(parsed.get("highlighted_label") or "").strip()
    return _match_candidate_label(raw, clean_candidates)


def read_menu_button_crop_with_ai(
    img: Image.Image,
    box: tuple[int, int, int, int],
    ocr_lines: list[dict[str, Any]] | None = None,
    existing_labels: list[str] | None = None,
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    log_cb: LogCallback | None = None,
    is_root_menu: bool = False,
    cancel_event: threading.Event | None = None,
    crop_pad_x: int = 110,
    crop_pad_y: int = 24,
) -> tuple[str, str] | None:
    """Read the exact selectable button label inside a cropped (unhighlighted) cursor region."""
    w, h = img.size
    if w <= 0 or h <= 0:
        return None
    x0 = max(0, box[0] - crop_pad_x)
    y0 = max(0, box[1] - crop_pad_y)
    x1 = min(w, box[2] + crop_pad_x)
    y1 = min(h, box[3] + crop_pad_y)
    if x1 <= x0 + 4 or y1 <= y0 + 4:
        return None
    crop = img.convert("RGB").crop((x0, y0, x1, y1))
    cw, ch = crop.size
    if max(cw, ch) * 2 <= 1800:
        crop = crop.resize((cw * 2, ch * 2), Image.Resampling.LANCZOS)
    img_b64 = _encode_pil_b64(crop)

    cy_pct = (box[1] + box[3]) * 50.0 / max(1, h)
    nearby_ocr = [
        ln for ln in (ocr_lines or [])
        if abs(float(ln.get("y") or 0.0) - cy_pct) <= 8.0
    ]
    ocr_hint = ""
    if nearby_ocr:
        ocr_hint = "Nearby OCR text: " + "; ".join(repr(ln.get("text", "")) for ln in nearby_ocr[:5]) + "\n"
    existing_hint = ""
    if existing_labels:
        existing_hint = (
            "Already-listed menu buttons (do NOT return these unless it is the exact button shown): "
            + json.dumps([str(e) for e in existing_labels[:20]])
            + "\n"
        )
    system_prompt = (
        "You are reading ONE specific selectable DVD menu button from a cropped unhighlighted image strip. "
        "Respond ONLY with valid JSON."
    )
    skip_list_txt = (
        "On, Off, Main Menu, Back, Return, Scene Selection, Audio, Subtitles"
        if is_root_menu
        else "On, Off, Main Menu, Play Movie, Back, Return, Scene Selection, Audio, Subtitles"
    )
    allowed_kinds_txt = (
        "'play_main', 'extra_clip', 'deleted_scene', 'trailer', 'submenu_extras', 'other'"
        if is_root_menu
        else "'extra_clip', 'deleted_scene', 'trailer', 'submenu_extras', 'other'"
    )
    user_prompt = (
        f"{ocr_hint}"
        f"{existing_hint}"
        "Read the single centered selectable menu button printed across the middle of this cropped image.\n"
        "- Transcribe it EXACT letter-for-letter from the image (fix any garbled OCR letters).\n"
        f"- If this strip only contains a toggle/navigation label ({skip_list_txt}) "
        "or is NOT a selectable menu button, return an empty label.\n"
        f"- kind: one of {allowed_kinds_txt}.\n"
        'Return ONLY JSON: {"label": str, "kind": str}'
    )
    chosen = (provider or "ollama").strip().lower()
    try:
        if chosen == "gemini":
            if not gemini_api_key.strip():
                return None
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                            {"text": f"{system_prompt}\n\n{user_prompt}"},
                        ]
                    }
                ],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            }
            with httpx.Client(timeout=45.0) as client:
                resp = client.post(url, headers={"x-goog-api-key": gemini_api_key.strip()}, json=payload)
                resp.raise_for_status()
                body = resp.json()
            raw_text = (
                body.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "{}")
            )
            parsed = extract_json_object(raw_text)
        else:
            parsed = call_ollama_chat_json(
                base_url=ollama_base_url,
                model=ollama_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images_b64=[img_b64],
                api_key=ollama_api_key,
                temperature=0.0,
                log_cb=log_cb,
                stage="disc_menu",
                cancel_event=cancel_event,
            )
    except OperationCancelledError:
        raise
    except Exception:
        return None
    lbl = str(parsed.get("label") or "").strip()
    knd = str(parsed.get("kind") or "extra_clip").strip().lower()
    if not lbl:
        return None
    return (lbl, knd)


def _match_candidate_label(raw: str | None, candidates: list[str]) -> str | None:
    val = str(raw or "").strip()
    if not val:
        return None
    low_map = {c.lower(): c for c in candidates}
    if val.lower() in low_map:
        return low_map[val.lower()]
    norm_val = re.sub(r"[^a-z0-9]+", " ", val.lower()).strip()
    if not norm_val:
        return None
    for c in candidates:
        nc = re.sub(r"[^a-z0-9]+", " ", c.lower()).strip()
        if nc == norm_val or (len(norm_val) >= 4 and len(nc) >= 4 and (norm_val in nc or nc in norm_val)):
            return c
    return None


def _moves_between(cur_idx: int, target_idx: int, layout: str) -> list[int]:
    delta = target_idx - cur_idx
    if delta == 0:
        return []
    if layout == "horizontal":
        act = NAV_RIGHT if delta > 0 else NAV_LEFT
    else:
        act = NAV_DOWN if delta > 0 else NAV_UP
    return [act] * abs(delta)


def _normalize_item_coords(items: list[dict[str, Any]], layout: str) -> list[tuple[float, float]]:
    raw_pts: list[tuple[float, float]] = []
    has_any = False
    for it in items:
        try:
            xv = float(it.get("x")) if it.get("x") is not None else 0.0
            yv = float(it.get("y")) if it.get("y") is not None else 0.0
        except (TypeError, ValueError):
            xv, yv = 0.0, 0.0
        if xv != 0.0 or yv != 0.0:
            has_any = True
        raw_pts.append((xv, yv))
    if not has_any:
        if layout == "horizontal":
            return [(float(i * 15), 50.0) for i in range(len(items))]
        return [(50.0, float(i * 12)) for i in range(len(items))]
    max_x = max(p[0] for p in raw_pts)
    max_y = max(p[1] for p in raw_pts)

    def _scale(val: float, mx: float) -> float:
        if mx > 100.0:
            scaled = (val / 10.0) if mx <= 1050.0 else (val * 100.0 / mx)
        else:
            scaled = val
        return round(min(100.0, max(0.0, scaled)), 1)

    return [(_scale(x, max_x), _scale(y, max_y)) for x, y in raw_pts]


def _ordered_dirs_toward(src: tuple[float, float], dst: tuple[float, float], layout: str) -> list[int]:
    dx = dst[0] - src[0]
    dy = dst[1] - src[1]
    h_act = NAV_RIGHT if dx >= 0 else NAV_LEFT
    v_act = NAV_DOWN if dy >= 0 else NAV_UP
    opp_h = NAV_LEFT if h_act == NAV_RIGHT else NAV_RIGHT
    opp_v = NAV_UP if v_act == NAV_DOWN else NAV_DOWN
    if abs(dx) > abs(dy) * 1.15 or (layout == "horizontal" and abs(dx) >= abs(dy)):
        primary = [h_act, v_act, opp_v, opp_h]
    else:
        primary = [v_act, h_act, opp_h, opp_v]
    seen: set[int] = set()
    out: list[int] = []
    for d in primary:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _opposite_nav(act: int) -> int | None:
    return {
        NAV_UP: NAV_DOWN,
        NAV_DOWN: NAV_UP,
        NAV_LEFT: NAV_RIGHT,
        NAV_RIGHT: NAV_LEFT,
    }.get(act)


def _compute_menu_panel_roi(
    img_size: tuple[int, int],
    all_items: list[dict[str, Any]],
    all_coords: list[tuple[float, float]],
    ocr_lines: list[dict[str, Any]] | None = None,
) -> tuple[int, int, int, int] | None:
    """Compute a tight pixel ROI covering the menu buttons (for animated-background DVDs)."""
    w, h = int(img_size[0]), int(img_size[1])
    if w < 80 or h < 80:
        return None
    item_words: set[str] = set()
    item_norms: list[str] = []
    for it in all_items:
        lbl = str(it.get("label") or "").strip().lower()
        if not lbl:
            continue
        item_norms.append(re.sub(r"[^a-z0-9]+", "", lbl))
        for tok in re.findall(r"[a-z0-9]{3,}", lbl):
            item_words.add(tok)

    matched_boxes: list[tuple[float, float, float, float]] = []
    matched_item_indices: set[int] = set()
    if ocr_lines and item_words:
        item_meta: list[tuple[int, str, set[str]]] = []
        for idx, it in enumerate(all_items):
            lbl = str(it.get("label") or "").strip().lower()
            if not lbl:
                continue
            item_meta.append(
                (
                    idx,
                    re.sub(r"[^a-z0-9]+", "", lbl),
                    set(re.findall(r"[a-z0-9]{3,}", lbl)),
                )
            )
        for ln in ocr_lines:
            txt = str(ln.get("text") or "").strip().lower()
            if not txt:
                continue
            tnorm = re.sub(r"[^a-z0-9]+", "", txt)
            toks = set(re.findall(r"[a-z0-9]{3,}", txt))
            ln_matched = False
            for idx, inm, itoks in item_meta:
                if (toks & itoks) or (
                    len(tnorm) >= 4 and len(inm) >= 4 and (tnorm in inm or inm in tnorm)
                ):
                    matched_item_indices.add(idx)
                    ln_matched = True
            if ln_matched:
                x0 = float(ln.get("x0", ln.get("x", 0.0)))
                y0 = float(ln.get("y0", ln.get("y", 0.0)))
                x1 = float(ln.get("x1", ln.get("x", 0.0)))
                y1 = float(ln.get("y1", ln.get("y", 0.0)))
                if x1 > x0 and y1 > y0:
                    matched_boxes.append((x0, y0, x1, y1))

    if len(matched_boxes) >= 2:
        bx0 = min(b[0] for b in matched_boxes) - 2.0
        by0 = min(b[1] for b in matched_boxes) - 3.0
        bx1 = max(b[2] for b in matched_boxes) + 2.5
        by1 = max(b[3] for b in matched_boxes) + 4.5
        for idx in range(len(all_items)):
            if idx in matched_item_indices or idx >= len(all_coords):
                continue
            it_lbl = str(all_items[idx].get("label") or "").strip()
            it_kind = str(all_items[idx].get("kind") or "").strip().lower()
            if it_kind in _SKIP_KINDS or _SKIP_LABEL_RE.match(it_lbl):
                continue
            ix, iy = all_coords[idx]
            if ix == 0.0 and iy == 0.0:
                continue
            bx0 = min(bx0, ix - 8.0)
            by0 = min(by0, iy - 3.5)
            bx1 = max(bx1, ix + 8.0)
            by1 = max(by1, iy + 3.5)
        cx = (bx0 + bx1) / 2.0
        cy = (by0 + by1) / 2.0
        if bx1 - bx0 < 14.0:
            bx0, bx1 = cx - 7.0, cx + 7.0
        if by1 - by0 < 14.0:
            by0, by1 = cy - 7.0, cy + 7.0
    elif len(all_coords) >= 2:
        bx0 = min(p[0] for p in all_coords) - 8.0
        by0 = min(p[1] for p in all_coords) - 6.0
        bx1 = max(p[0] for p in all_coords) + 8.0
        by1 = max(p[1] for p in all_coords) + 6.0
    else:
        return None

    bx0 = max(0.0, min(100.0, bx0))
    by0 = max(0.0, min(100.0, by0))
    bx1 = max(0.0, min(100.0, bx1))
    by1 = max(0.0, min(100.0, by1))
    rx0 = max(0, int(round(bx0 * w / 100.0)))
    ry0 = max(0, int(round(by0 * h / 100.0)))
    rx1 = min(w, int(round(bx1 * w / 100.0)))
    ry1 = min(h, int(round(by1 * h / 100.0)))
    rw, rh = rx1 - rx0, ry1 - ry0
    if rw < 40 or rh < 40 or (rw * rh) >= int(w * h * 0.75):
        return None
    return (rx0, ry0, rx1, ry1)


def _is_still_menu(
    player: DvdPlayerProtocol,
    wait_sec: float = 0.25,
    roi: tuple[int, int, int, int] | None = None,
) -> bool:
    """Return True when the current menu screen (or ROI panel) is static."""
    s1 = player.snapshot()
    time.sleep(wait_sec)
    s2 = player.snapshot()
    if s1.size != s2.size:
        return False
    c1 = s1.crop(roi).convert("RGB") if roi is not None else s1.convert("RGB")
    c2 = s2.crop(roi).convert("RGB") if roi is not None else s2.convert("RGB")
    diff_mask = ImageChops.difference(c1, c2).convert("L").point(
        lambda v: 255 if v > 25 else 0
    )
    if roi is not None:
        rw, rh = c1.size
        return diff_mask.histogram()[255] < max(80, int(rw * rh * 0.004))
    return diff_mask.histogram()[255] < 120


def _detect_still_or_panel_roi(
    player: DvdPlayerProtocol,
    all_items: list[dict[str, Any]],
    all_coords: list[tuple[float, float]],
    ocr_lines: list[dict[str, Any]] | None = None,
) -> tuple[bool, tuple[int, int, int, int] | None]:
    """Check full-frame stillness first, then fall back to a static menu-panel ROI."""
    s1 = player.snapshot()
    time.sleep(0.35)
    s2 = player.snapshot()
    if s1.size != s2.size:
        return (False, None)
    rgb1 = s1.convert("RGB")
    rgb2 = s2.convert("RGB")
    full_mask = ImageChops.difference(rgb1, rgb2).convert("L").point(
        lambda v: 255 if v > 25 else 0
    )
    if full_mask.histogram()[255] < 120:
        return (True, None)
    roi = _compute_menu_panel_roi(s1.size, all_items, all_coords, ocr_lines)
    if roi is not None:
        c1 = rgb1.crop(roi)
        c2 = rgb2.crop(roi)
        rw, rh = c1.size
        limit = max(80, int(rw * rh * 0.004))
        roi_mask = ImageChops.difference(c1, c2).convert("L").point(
            lambda v: 255 if v > 25 else 0
        )
        roi_diff = roi_mask.histogram()[255]
        if roi_diff < limit:
            return (True, roi)
        if roi_diff < int(rw * rh * 0.05):
            time.sleep(0.6)
            s3 = player.snapshot()
            if s3.size == s2.size:
                c3 = s3.convert("RGB").crop(roi)
                roi_mask2 = ImageChops.difference(c2, c3).convert("L").point(
                    lambda v: 255 if v > 25 else 0
                )
                if roi_mask2.histogram()[255] < limit:
                    return (True, roi)
    return (False, roi)


def _build_roi_bg_motion_mask(
    player: DvdPlayerProtocol,
    roi: tuple[int, int, int, int],
    samples: int = 5,
    wait_sec: float = 0.35,
) -> tuple[Image.Image | None, float]:
    """Capture idle frames and return a dilated mask of localized background motion inside roi.

    Returns (mask, motion_ratio) when 0.001 < motion_ratio <= 0.22 (e.g. a small flickering flame
    or an adjacent animated portrait clipping a mostly-static menu card); otherwise (None, ratio).
    """
    frames: list[Image.Image] = []
    for i in range(max(2, samples)):
        if i > 0:
            time.sleep(wait_sec)
        frames.append(player.snapshot().convert("RGB"))
    w, h = frames[0].size
    if any(f.size != (w, h) for f in frames):
        return (None, 1.0)
    union_mask = Image.new("L", (w, h), 0)
    pair_centroids: list[tuple[float, float]] = []
    for i in range(len(frames) - 1):
        dm = ImageChops.difference(frames[i], frames[i + 1]).convert("L").point(
            lambda v: 255 if v > 25 else 0
        )
        union_mask = ImageChops.lighter(union_mask, dm)
        dm_roi = dm.crop(roi)
        if dm_roi.histogram()[255] >= 40:
            bb = dm_roi.getbbox()
            if bb is not None:
                pair_centroids.append(((bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5))
    dilated = union_mask.filter(ImageFilter.MaxFilter(11))
    roi_area = max(1, (roi[2] - roi[0]) * (roi[3] - roi[1]))
    full_px = dilated.crop(roi).histogram()[255]
    motion_ratio = full_px / float(roi_area)
    ubb = dilated.crop(roi).getbbox()
    rw_r, rh_r = roi[2] - roi[0], roi[3] - roi[1]
    touches_edge = ubb is not None and (
        ubb[0] <= 2 or ubb[1] <= 2 or ubb[2] >= rw_r - 2 or ubb[3] >= rh_r - 2
    )
    max_ratio = 0.25 if touches_edge else 0.14
    if 0.001 < motion_ratio <= max_ratio:
        # Reject interior traveling background objects whose motion centroid drifts horizontally
        # across the menu panel (e.g. Simpsons motorcycle globe), while allowing fixed border
        # clips (e.g. adjacent video window or portrait oval touching an ROI edge).
        if not touches_edge and len(pair_centroids) >= 2:
            xs_c = [c[0] for c in pair_centroids]
            ys_c = [c[1] for c in pair_centroids]
            if (max(xs_c) - min(xs_c)) > 32.0 or (max(ys_c) - min(ys_c)) > 45.0:
                return (None, motion_ratio)
        return (dilated, motion_ratio)
    return (None, motion_ratio)


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int], pad: int = 8) -> bool:
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


def _is_same_or_contained_box(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
    ratio: float = 0.65,
) -> bool:
    """Return True when two boxes share >= ratio of the smaller box's area (e.g. same button or inner shadow)."""
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return (inter / min(area_a, area_b)) >= ratio


def _locate_new_highlight_box(
    before_img: Image.Image,
    after_img: Image.Image,
    prev_hl_box: tuple[int, int, int, int] | None = None,
    roi: tuple[int, int, int, int] | None = None,
    max_changed_ratio: float = 0.20,
    ignore_mask: Image.Image | None = None,
) -> tuple[str, tuple[int, int, int, int] | None, tuple[int, int, int, int] | None]:
    """Detect cursor highlight movement between two still-menu frames.

    Returns (status, new_hl_box, disappeared_hl_box), where status is
    'noop', 'motion', or 'moved'.
    """
    if before_img.size != after_img.size:
        return ("motion", None, None)
    if ignore_mask is not None and ignore_mask.size == before_img.size:
        neutral = Image.new("RGB", before_img.size, (128, 128, 128))
        b_clean = before_img.convert("RGB").copy()
        a_clean = after_img.convert("RGB").copy()
        b_clean.paste(neutral, mask=ignore_mask)
        a_clean.paste(neutral, mask=ignore_mask)
        before_img = b_clean
        after_img = a_clean
    if roi is not None:
        rx0, ry0, rx1, ry1 = roi
        local_prev = (
            (prev_hl_box[0] - rx0, prev_hl_box[1] - ry0, prev_hl_box[2] - rx0, prev_hl_box[3] - ry0)
            if prev_hl_box is not None
            else None
        )
        status, nb, ob = _locate_new_highlight_box(
            before_img.crop(roi),
            after_img.crop(roi),
            prev_hl_box=local_prev,
            roi=None,
            max_changed_ratio=0.65,
        )
        nb_full = (nb[0] + rx0, nb[1] + ry0, nb[2] + rx0, nb[3] + ry0) if nb is not None else None
        ob_full = (ob[0] + rx0, ob[1] + ry0, ob[2] + rx0, ob[3] + ry0) if ob is not None else None
        return (status, nb_full, ob_full)
    rgb1 = before_img.convert("RGB")
    rgb2 = after_img.convert("RGB")
    diff_rgb = ImageChops.difference(rgb2, rgb1)
    r, g, b = diff_rgb.split()
    diff_max = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mask = diff_max.point(lambda v: 255 if v > 28 else 0)
    changed_px = int(mask.histogram()[255])
    if changed_px < 5:
        return ("noop", None, None)
    w, h = rgb1.size
    if changed_px > int(w * h * max_changed_ratio):
        return ("motion", None, None)

    bbox = mask.getbbox()
    if bbox is None:
        return ("noop", None, None)
    bx0, by0, bx1, by1 = bbox
    cw = bx1 - bx0
    crop_bytes = mask.crop(bbox).tobytes()
    cell = 8
    pos_cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    neg_cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    px_before = rgb1.load()
    px_after = rgb2.load()
    for idx, val in enumerate(crop_bytes):
        if val:
            px = bx0 + (idx % cw)
            py = by0 + (idx // cw)
            r1, g1, b1 = px_before[px, py]
            r2, g2, b2 = px_after[px, py]
            v1 = (r1 + g1 + b1) / 3.0 + (max(r1, g1, b1) - min(r1, g1, b1))
            v2 = (r2 + g2 + b2) / 3.0 + (max(r2, g2, b2) - min(r2, g2, b2))
            target_cells = pos_cells if (v2 - v1) >= 0 else neg_cells
            target_cells.setdefault((px // cell, py // cell), []).append((px, py))

    clusters: list[tuple[tuple[int, int, int, int], float, int]] = []
    for cells_map in (pos_cells, neg_cells):
        visited_cells: set[tuple[int, int]] = set()
        for start_cell in cells_map:
            if start_cell in visited_cells:
                continue
            q = deque([start_cell])
            visited_cells.add(start_cell)
            pts: list[tuple[int, int]] = []
            while q:
                cx, cy = q.popleft()
                pts.extend(cells_map[(cx, cy)])
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nb = (cx + dx, cy + dy)
                        if nb in cells_map and nb not in visited_cells:
                            visited_cells.add(nb)
                            q.append(nb)
            if len(pts) < 4:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            cbox = (min(xs), min(ys), max(xs), max(ys))
            step = max(1, len(pts) // 200)
            sample = pts[::step]
            delta_sum = 0.0
            for px, py in sample:
                r1, g1, b1 = px_before[px, py]
                r2, g2, b2 = px_after[px, py]
                v1 = (r1 + g1 + b1) / 3.0 + (max(r1, g1, b1) - min(r1, g1, b1))
                v2 = (r2 + g2 + b2) / 3.0 + (max(r2, g2, b2) - min(r2, g2, b2))
                delta_sum += (v2 - v1)
            v_delta = delta_sum / len(sample)

            x0, y0, x1, y1 = cbox
            ring_top: list[tuple[int, int, int]] = []
            ring_bot: list[tuple[int, int, int]] = []
            ring_left: list[tuple[int, int, int]] = []
            ring_right: list[tuple[int, int, int]] = []
            x_step = max(1, (x1 - x0 + 8) // 20)
            y_step = max(1, (y1 - y0 + 6) // 10)
            for rx in range(max(0, x0 - 4), min(w, x1 + 5), x_step):
                if y0 - 3 >= 0:
                    ring_top.append(px_before[rx, y0 - 3])
                if y1 + 3 < h:
                    ring_bot.append(px_before[rx, y1 + 3])
            for ry in range(max(0, y0 - 3), min(h, y1 + 4), y_step):
                if x0 - 3 >= 0:
                    ring_left.append(px_before[x0 - 3, ry])
                if x1 + 3 < w:
                    ring_right.append(px_before[x1 + 3, ry])
            side_meds: list[tuple[int, int, int]] = []
            for side_px in (ring_top, ring_bot, ring_left, ring_right):
                if side_px:
                    mid = len(side_px) // 2
                    side_meds.append(
                        (
                            sorted(p[0] for p in side_px)[mid],
                            sorted(p[1] for p in side_px)[mid],
                            sorted(p[2] for p in side_px)[mid],
                        )
                    )
            if side_meds:
                d1_sum = 0.0
                d2_sum = 0.0
                for px, py in sample:
                    r1, g1, b1 = px_before[px, py]
                    r2, g2, b2 = px_after[px, py]
                    d1_sum += min(
                        (abs(r1 - sr) + abs(g1 - sg) + abs(b1 - sb)) / 3.0
                        for sr, sg, sb in side_meds
                    )
                    d2_sum += min(
                        (abs(r2 - sr) + abs(g2 - sg) + abs(b2 - sb)) / 3.0
                        for sr, sg, sb in side_meds
                    )
                d1_avg = d1_sum / len(sample)
                d2_avg = d2_sum / len(sample)
                c_delta = d2_avg - d1_avg
                if min(d1_avg, d2_avg) < 35.0 and abs(c_delta) >= 25.0:
                    score = c_delta * 1.5
                else:
                    score = v_delta
            else:
                score = v_delta
            clusters.append((cbox, score, len(pts)))

    if not clusters:
        return ("noop", None, None)

    candidates = clusters
    prev_is_small_hl = False
    prev_area = 0
    if prev_hl_box is not None:
        prev_bw = prev_hl_box[2] - prev_hl_box[0] + 1
        prev_bh = prev_hl_box[3] - prev_hl_box[1] + 1
        prev_area = max(1, prev_bw * prev_bh)
        prev_is_small_hl = prev_area < w * h * 0.04 and prev_bh < h * 0.16
        non_prev = [c for c in clusters if not _is_same_or_contained_box(c[0], prev_hl_box, ratio=0.65)]
        if non_prev:
            candidates = non_prev

    has_normal_cand = any(
        (c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1) <= w * h * 0.04
        and (c[0][3] - c[0][1] + 1) <= int(h * 0.20)
        for c in candidates
    )
    filter_giant_art = prev_is_small_hl or (prev_hl_box is None and has_normal_cand)

    def _is_giant_art_flip(cbox: tuple[int, int, int, int]) -> bool:
        bw = cbox[2] - cbox[0] + 1
        bh = cbox[3] - cbox[1] + 1
        area = bw * bh
        if prev_is_small_hl:
            return area > w * h * 0.05 and bh > max(90, int(h * 0.20)) and area > prev_area * 4.0
        if prev_hl_box is None and has_normal_cand:
            return area > w * h * 0.08 and bh > max(120, int(h * 0.35))
        return False

    giant_boxes = [c[0] for c in clusters if _is_giant_art_flip(c[0])] if filter_giant_art else []

    def _is_art_flip_or_fragment(cbox: tuple[int, int, int, int]) -> bool:
        if not filter_giant_art:
            return False
        return _is_giant_art_flip(cbox) or any(_boxes_overlap(cbox, gb, pad=24) for gb in giant_boxes)

    if filter_giant_art:
        normal_cands = [c for c in candidates if not _is_art_flip_or_fragment(c[0])]
        if normal_cands:
            candidates = normal_cands

    def _cluster_score(c: tuple[tuple[int, int, int, int], float, int]) -> tuple[float, float, int]:
        weight = c[1] * (c[2] ** 0.5) if c[1] > 0 else c[1]
        return (weight, c[1], c[2])

    best_cluster = max(candidates, key=_cluster_score)
    disappeared: tuple[int, int, int, int] | None = None
    negatives = [
        c for c in clusters
        if c[0] != best_cluster[0] and c[1] < -12.0 and not _is_same_or_contained_box(c[0], best_cluster[0], ratio=0.65)
    ]
    if filter_giant_art:
        normal_negs = [c for c in negatives if not _is_art_flip_or_fragment(c[0])]
        if normal_negs:
            negatives = normal_negs
    if negatives:
        disappeared = min(negatives, key=lambda c: c[1] * (c[2] ** 0.5))[0]
    elif len(clusters) == 2:
        other = [
            c for c in clusters
            if c[0] != best_cluster[0] and not _is_same_or_contained_box(c[0], best_cluster[0], ratio=0.65)
        ]
        if filter_giant_art:
            normal_other = [c for c in other if not _is_art_flip_or_fragment(c[0])]
            if normal_other:
                other = normal_other
        if other:
            disappeared = other[0][0]
    return ("moved", best_cluster[0], disappeared)


def _detect_appearing_spu_underline(
    before_img: Image.Image,
    after_img: Image.Image,
    roi: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Detect a crisp appearing horizontal SPU underline bar between two animated menu frames."""
    if before_img.size != after_img.size:
        return None
    w, h = after_img.size
    if w < 80 or h < 80:
        return None
    if roi is not None:
        rx0 = max(20, int(roi[0]))
        ry0 = max(20, int(roi[1]))
        rx1 = min(w - 20, int(roi[2]))
        ry1 = min(h - 10, int(roi[3]))
    else:
        rx0, ry0, rx1, ry1 = 20, 20, w - 20, h - 10
    if rx1 <= rx0 or ry1 <= ry0:
        return None
    pb = before_img.convert("RGB").load()
    pa = after_img.convert("RGB").load()
    best: tuple[int, int, int, int] | None = None  # (run_len, x0, x1, y)
    for y in range(ry0, ry1):
        run_len = 0
        run_x0 = 0
        for x in range(rx0, rx1):
            r, g, b = pa[x, y]
            rb, gb, bb = pb[x, y]
            if max(abs(r - rb), abs(g - gb), abs(b - bb)) < 45:
                if run_len >= 16 and (best is None or run_len > best[0]):
                    best = (run_len, run_x0, run_x0 + run_len, y)
                run_len = 0
                continue
            ru, gu, bu = pa[x, y - 4]
            rd, gd, bd = pa[x, y + 4]
            du = abs(r - ru) + abs(g - gu) + abs(b - bu)
            dd = abs(r - rd) + abs(g - gd) + abs(b - bd)
            chroma = max(r, g, b) - min(r, g, b)
            luma = (r + g + b) / 3.0
            is_bar_px = (chroma >= 85 or luma >= 210) and du >= 110 and dd >= 110
            if run_len > 0:
                rp, gp, bp = pa[x - 1, y]
                same = (abs(r - rp) + abs(g - gp) + abs(b - bp)) < 40
            else:
                same = True
            if is_bar_px and same:
                if run_len == 0:
                    run_x0 = x
                run_len += 1
            else:
                if run_len >= 16 and (best is None or run_len > best[0]):
                    best = (run_len, run_x0, run_x0 + run_len, y)
                run_len = 0
        if run_len >= 16 and (best is None or run_len > best[0]):
            best = (run_len, run_x0, run_x0 + run_len, y)
    if best is None:
        return None
    _rl, x0, x1, y = best
    return (x0, max(0, y - 4), x1, min(h - 1, y + 4))


def _detect_appearing_spu_text_color(
    before_img: Image.Image,
    after_img: Image.Image,
    roi: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Detect neutral white menu text shifting to a saturated highlight color over animated video."""
    if before_img.size != after_img.size:
        return None
    w, h = after_img.size
    if w < 80 or h < 80:
        return None
    if roi is not None:
        pad_x = min(80, int(w * 0.12))
        x0 = max(10, int(roi[0]) - pad_x)
        y0 = max(20, int(roi[1]) - 24)
        x1 = min(w - 10, int(roi[2]) + pad_x)
        y1 = min(h - 20, int(roi[3]) + 24)
    else:
        x0, y0, x1, y1 = 10, 20, w - 10, h - 20
    if x1 <= x0 or y1 <= y0:
        return None

    pb = before_img.convert("RGB").load()
    pa = after_img.convert("RGB").load()
    cells: dict[tuple[int, int], list[tuple[int, int, int, int, int]]] = {}
    for y in range(y0, y1):
        for x in range(x0, x1):
            r1, g1, b1 = pb[x, y]
            mx1 = max(r1, g1, b1)
            chroma1 = mx1 - min(r1, g1, b1)
            if chroma1 > 55 or mx1 < 165:
                continue
            r2, g2, b2 = pa[x, y]
            mx2 = max(r2, g2, b2)
            chroma2 = mx2 - min(r2, g2, b2)
            if chroma2 < 65 or mx2 < 130:
                continue
            if max(abs(r2 - r1), abs(g2 - g1), abs(b2 - b1)) < 55:
                continue
            cells.setdefault((x // 12, y // 12), []).append((x, y, r2, g2, b2))

    if not cells:
        return None

    visited: set[tuple[int, int]] = set()
    raw_clusters: list[dict[str, Any]] = []
    for start_cell in cells:
        if start_cell in visited:
            continue
        q = deque([start_cell])
        visited.add(start_cell)
        pts: list[tuple[int, int, int, int, int]] = []
        while q:
            cx, cy = q.popleft()
            pts.extend(cells[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in cells and nb not in visited:
                        visited.add(nb)
                        q.append(nb)
        n = len(pts)
        if n < 12:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
        mr = sum(p[2] for p in pts) / n
        mg = sum(p[3] for p in pts) / n
        mb = sum(p[4] for p in pts) / n
        raw_clusters.append(
            {
                "n": n,
                "box": (bx0, by0, bx1, by1),
                "cy": (by0 + by1) * 50.0 / h,
                "rgb": (mr, mg, mb),
                "chroma": max(mr, mg, mb) - min(mr, mg, mb),
            }
        )

    if not raw_clusters:
        return None

    # Merge nearby words / 2-line titles sharing the same highlight hue in one vertical band
    used = [False] * len(raw_clusters)
    merged: list[dict[str, Any]] = []
    max_bw = int(w * 0.85)
    max_bh = int(h * 0.30)
    for i in range(len(raw_clusters)):
        if used[i]:
            continue
        used[i] = True
        group = [raw_clusters[i]]
        changed = True
        while changed:
            changed = False
            for j in range(len(raw_clusters)):
                if used[j]:
                    continue
                cj = raw_clusters[j]
                if any(
                    abs(cj["cy"] - cg["cy"]) <= 7.0
                    and sum(abs(a - b) for a, b in zip(cj["rgb"], cg["rgb"])) <= 75.0
                    and (
                        min(abs(cj["box"][0] - cg["box"][2]), abs(cg["box"][0] - cj["box"][2])) <= 60
                        or not (cj["box"][2] < cg["box"][0] or cg["box"][2] < cj["box"][0])
                    )
                    for cg in group
                ):
                    used[j] = True
                    group.append(cj)
                    changed = True
        total_n = sum(g["n"] for g in group)
        bx0 = min(g["box"][0] for g in group)
        by0 = min(g["box"][1] for g in group)
        bx1 = max(g["box"][2] for g in group)
        by1 = max(g["box"][3] for g in group)
        if 120 <= total_n <= 18000 and (bx1 - bx0 + 1) <= max_bw and (by1 - by0 + 1) <= max_bh:
            mean_chroma = sum(g["chroma"] * g["n"] for g in group) / total_n
            merged.append({"n": total_n, "box": (bx0, by0, bx1, by1), "chroma": mean_chroma})

    if not merged:
        return None
    best = max(merged, key=lambda c: c["chroma"] * (c["n"] ** 0.5))
    return best["box"]


def _detect_appearing_spu_hover_banner(
    before_img: Image.Image,
    after_img: Image.Image,
    ignore_mask: Image.Image | None = None,
) -> tuple[int, int, int, int] | None:
    """Detect a crisp appearing white or blended-white SPU hover-text banner between frames."""
    if before_img.size != after_img.size:
        return None
    w, h = after_img.size
    if w < 80 or h < 80:
        return None
    if ignore_mask is not None and ignore_mask.size == before_img.size:
        neutral = Image.new("RGB", before_img.size, (128, 128, 128))
        b_clean = before_img.convert("RGB").copy()
        a_clean = after_img.convert("RGB").copy()
        b_clean.paste(neutral, mask=ignore_mask)
        a_clean.paste(neutral, mask=ignore_mask)
        before_img = b_clean
        after_img = a_clean
    pb = before_img.convert("RGB").load()
    pa = after_img.convert("RGB").load()
    cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for y in range(10, h - 10):
        for x in range(10, w - 10):
            r2, g2, b2 = pa[x, y]
            mx2 = max(r2, g2, b2)
            mn2 = min(r2, g2, b2)
            if mx2 < 210 or mn2 < 145 or (mx2 - mn2) > 115:
                continue
            r1, g1, b1 = pb[x, y]
            mn1 = min(r1, g1, b1)
            if (mn2 - mn1) < 65:
                continue
            cells.setdefault((x // 14, y // 14), []).append((x, y))

    if not cells:
        return None

    visited: set[tuple[int, int]] = set()
    raw_clusters: list[dict[str, Any]] = []
    for start_cell in cells:
        if start_cell in visited:
            continue
        q = deque([start_cell])
        visited.add(start_cell)
        pts: list[tuple[int, int]] = []
        while q:
            cx, cy = q.popleft()
            pts.extend(cells[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in cells and nb not in visited:
                        visited.add(nb)
                        q.append(nb)
        if len(pts) < 20:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
        raw_clusters.append(
            {
                "n": len(pts),
                "box": (bx0, by0, bx1, by1),
                "cy": (by0 + by1) * 50.0 / h,
            }
        )

    if not raw_clusters:
        return None

    used = [False] * len(raw_clusters)
    merged: list[dict[str, Any]] = []
    for i in range(len(raw_clusters)):
        if used[i]:
            continue
        used[i] = True
        group = [raw_clusters[i]]
        changed = True
        while changed:
            changed = False
            for j in range(len(raw_clusters)):
                if used[j]:
                    continue
                cj = raw_clusters[j]
                if any(
                    abs(cj["cy"] - cg["cy"]) <= 9.0
                    and (
                        min(abs(cj["box"][0] - cg["box"][2]), abs(cg["box"][0] - cj["box"][2])) <= 55
                        or not (cj["box"][2] < cg["box"][0] or cg["box"][2] < cj["box"][0])
                    )
                    for cg in group
                ):
                    used[j] = True
                    group.append(cj)
                    changed = True
        total_n = sum(g["n"] for g in group)
        bx0 = min(g["box"][0] for g in group)
        by0 = min(g["box"][1] for g in group)
        bx1 = max(g["box"][2] for g in group)
        by1 = max(g["box"][3] for g in group)
        bw, bh = bx1 - bx0 + 1, by1 - by0 + 1
        if total_n >= 1000 and 35 <= bw <= 480 and 14 <= bh <= 180:
            merged.append({"n": total_n, "box": (bx0, by0, bx1, by1)})

    if not merged:
        return None
    best = max(merged, key=lambda c: c["n"])
    return best["box"]


def _detect_appearing_spu_icon_accent(
    before_img: Image.Image,
    after_img: Image.Image,
    roi: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Detect bright saturated appearing SPU highlight icon(s) (paired or single) between animated frames."""
    if before_img.size != after_img.size:
        return None
    w, h = after_img.size
    if w < 80 or h < 80:
        return None
    if roi is not None:
        pad_x = min(80, int(w * 0.12))
        x0 = max(10, int(roi[0]) - pad_x)
        y0 = max(20, int(roi[1]) - 24)
        x1 = min(w - 10, int(roi[2]) + pad_x)
        y1 = min(h - 20, int(roi[3]) + 24)
    else:
        x0, y0, x1, y1 = 10, 20, w - 10, h - 20
    if x1 <= x0 or y1 <= y0:
        return None

    pb = before_img.convert("RGB").load()
    pa = after_img.convert("RGB").load()
    cells: dict[tuple[int, int], list[tuple[int, int, int, int, int]]] = {}
    for y in range(y0, y1):
        for x in range(x0, x1):
            r2, g2, b2 = pa[x, y]
            mx2 = max(r2, g2, b2)
            chroma2 = mx2 - min(r2, g2, b2)
            if chroma2 < 150 or mx2 < 185 or chroma2 < int(mx2 * 0.65):
                continue
            r1, g1, b1 = pb[x, y]
            if max(abs(r2 - r1), abs(g2 - g1), abs(b2 - b1)) < 50:
                continue
            chroma1 = max(r1, g1, b1) - min(r1, g1, b1)
            if chroma1 >= 110:
                continue
            cells.setdefault((x // 10, y // 10), []).append((x, y, r2, g2, b2))

    if not cells:
        return None

    max_bw = int(w * 0.45)
    max_bh = int(h * 0.25)
    visited: set[tuple[int, int]] = set()
    clusters: list[dict[str, Any]] = []
    for start_cell in cells:
        if start_cell in visited:
            continue
        q = deque([start_cell])
        visited.add(start_cell)
        pts: list[tuple[int, int, int, int, int]] = []
        while q:
            cx, cy = q.popleft()
            pts.extend(cells[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in cells and nb not in visited:
                        visited.add(nb)
                        q.append(nb)
        n = len(pts)
        if n < 20 or n > 2500:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
        if (bx1 - bx0 + 1) > max_bw or (by1 - by0 + 1) > max_bh:
            continue
        mr = sum(p[2] for p in pts) / n
        mg = sum(p[3] for p in pts) / n
        mb = sum(p[4] for p in pts) / n
        mchroma = max(mr, mg, mb) - min(mr, mg, mb)
        clusters.append(
            {
                "n": n,
                "box": (bx0, by0, bx1, by1),
                "cy": (by0 + by1) * 50.0 / h,
                "rgb": (mr, mg, mb),
                "chroma": mchroma,
            }
        )

    if not clusters:
        return None

    best_pair: tuple[float, tuple[int, int, int, int]] | None = None
    for i in range(len(clusters)):
        for j in range(i + 1, len(clusters)):
            c1, c2 = clusters[i], clusters[j]
            if abs(c1["cy"] - c2["cy"]) > 2.5:
                continue
            rgb_diff = sum(abs(a - b) for a, b in zip(c1["rgb"], c2["rgb"]))
            if rgb_diff > 60:
                continue
            sz_ratio = min(c1["n"], c2["n"]) / max(c1["n"], c2["n"])
            if sz_ratio < 0.55:
                continue
            score = (c1["chroma"] + c2["chroma"]) * ((c1["n"] + c2["n"]) ** 0.5)
            if best_pair is None or score > best_pair[0]:
                merged = (
                    min(c1["box"][0], c2["box"][0]),
                    min(c1["box"][1], c2["box"][1]),
                    max(c1["box"][2], c2["box"][2]),
                    max(c1["box"][3], c2["box"][3]),
                )
                best_pair = (score, merged)
    if best_pair is not None:
        return best_pair[1]

    best_single = max(clusters, key=lambda c: (c["chroma"] ** 2) * (c["n"] ** 0.5))
    return best_single["box"]


def _detect_appearing_spu_accent(
    before_img: Image.Image,
    after_img: Image.Image,
    roi: tuple[int, int, int, int] | None = None,
    allow_icon_pass: bool = True,
) -> tuple[int, int, int, int] | None:
    """Detect white-to-color text shifts first, then bright saturated SPU highlight icon(s)."""
    text_box = _detect_appearing_spu_text_color(before_img, after_img, roi=roi)
    if text_box is not None:
        return text_box
    if not allow_icon_pass:
        return None
    return _detect_appearing_spu_icon_accent(before_img, after_img, roi=roi)


def _match_point_to_item(
    box: tuple[int, int, int, int] | None,
    img_size: tuple[int, int],
    all_items: list[dict[str, Any]],
    all_coords: list[tuple[float, float]],
    active_by_raw_idx: dict[int, int],
    max_dist: float = 42.0,
) -> tuple[int | None, bool, int | None]:
    """Match a screen highlight pixel box to the closest menu item (raw_idx, is_active, active_idx)."""
    if box is None or not all_items:
        return (None, False, None)
    w, h = max(1, img_size[0]), max(1, img_size[1])
    hx = ((box[0] + box[2]) * 0.5) * 100.0 / w
    hy = ((box[1] + box[3]) * 0.5) * 100.0 / h

    best_raw: int | None = None
    best_dist = 1e9
    for i, (_it, (ix, iy)) in enumerate(zip(all_items, all_coords)):
        # If another item sits side-by-side on the same row (e.g. MAIN MENU | MORE),
        # give horizontal separation strong weight so a small vertical icon offset
        # cannot misassign the right-side button to the left-side button.
        has_row_neighbor = any(
            j != i and abs(all_coords[j][1] - iy) <= 7.0 and abs(all_coords[j][0] - ix) >= 15.0
            for j in range(len(all_coords))
        )
        if has_row_neighbor:
            dist = abs(hy - iy) * 1.5 + abs(hx - ix) * 1.2
        else:
            # Vertical alignment is much tighter than horizontal triangle-to-label offset
            dist = abs(hy - iy) * 2.5 + abs(hx - ix) * 0.5
        if dist < best_dist:
            best_dist = dist
            best_raw = i

    if best_raw is None or best_dist > max_dist:
        return (None, False, None)
    if best_raw in active_by_raw_idx:
        return (best_raw, True, active_by_raw_idx[best_raw])
    return (best_raw, False, None)


def _discover_screen_button_paths(
    player: DvdPlayerProtocol,
    cur_nav_path: list[int],
    active_items: list[dict[str, Any]],
    wanted_indices: list[int],
    layout: str,
    hl_idx: int,
    root_labels: set[str],
    identify_hl: Callable[[Image.Image, list[str]], str | None],
    cancel_event: threading.Event | None = None,
    all_screen_items: list[dict[str, Any]] | None = None,
    use_still_diff: bool = False,
    read_missed_stop: Callable[[Image.Image, tuple[int, int, int, int], list[str]], tuple[str, str] | None] | None = None,
    recovered_items: list[dict[str, Any]] | None = None,
    ocr_lines: list[dict[str, Any]] | None = None,
    log_cb: LogCallback | None = None,
    read_hover_banner: Callable[[Image.Image, tuple[int, int, int, int]], tuple[str, str] | None] | None = None,
    menu_title: str = "",
) -> dict[int, list[int]]:
    """Discover real arrow key sequences to reach every wanted item using highlight feedback."""
    if not wanted_indices:
        return {}

    def _dbg(human: str, nerd: str) -> None:
        if log_cb:
            log_cb(human, nerd, "debug", "disc_menu")

    coords = _normalize_item_coords(active_items, layout)
    all_items = all_screen_items if all_screen_items else active_items
    all_coords = _normalize_item_coords(all_items, layout)
    active_by_raw: dict[int, int] = {}
    used_active: set[int] = set()
    for ri, rit in enumerate(all_items):
        for ai, ait in enumerate(active_items):
            if ai not in used_active and rit is ait:
                active_by_raw[ri] = ai
                used_active.add(ai)
                break
    if not active_by_raw and len(all_items) == len(active_items):
        active_by_raw = {i: i for i in range(len(active_items))}

    active_labels = [str(it.get("label") or "").strip() for it in active_items]
    candidate_labels = list(active_labels)
    active_low = {lbl.lower() for lbl in active_labels}
    for rl in sorted(root_labels):
        if rl.lower() not in active_low:
            candidate_labels.append(rl)

    panel_roi: tuple[int, int, int, int] | None = None
    bg_ignore_mask: Image.Image | None = None
    motion_ratio = 0.0
    if use_still_diff:
        still_mode, panel_roi = _detect_still_or_panel_roi(player, all_items, all_coords, ocr_lines)
        if panel_roi is not None:
            cand_mask, motion_ratio = _build_roi_bg_motion_mask(player, panel_roi)
            if cand_mask is not None:
                if still_mode or motion_ratio > 0.002:
                    still_mode = True
                    bg_ignore_mask = cand_mask
    else:
        still_mode = False
    _dbg(
        f"Button discovery mode: {'still/ROI' if still_mode else 'animated'} (layout={layout}, wanted={len(wanted_indices)})",
        f"discover_init path={_fmt_nav_moves(cur_nav_path)} still_mode={still_mode} roi={panel_roi} bg_mask={bg_ignore_mask is not None} mratio={motion_ratio:.4f} ocr={len(ocr_lines or [])}",
    )
    discovered: dict[int, list[int]] = {}
    prev_hl_box: tuple[int, int, int, int] | None = None

    eff_layout = layout
    if eff_layout == "grid" and len(wanted_indices) >= 2:
        wxs = [coords[w][0] for w in wanted_indices]
        wys = [coords[w][1] for w in wanted_indices]
        if (max(wys) - min(wys)) <= 12.0 and (max(wxs) - min(wxs)) >= 20.0:
            eff_layout = "horizontal"
        elif (max(wxs) - min(wxs)) <= 12.0 and (max(wys) - min(wys)) >= 20.0:
            eff_layout = "vertical"
    elif eff_layout in ("vertical", "horizontal"):
        check_coords = [coords[w] for w in wanted_indices]
        if len(wanted_indices) >= 3:
            wys = [c[1] for c in check_coords]
            has_row_pair = any(
                abs(check_coords[i][1] - check_coords[j][1]) <= 3.5
                and abs(check_coords[i][0] - check_coords[j][0]) >= 18.0
                for i in range(len(check_coords))
                for j in range(i + 1, len(check_coords))
            )
            if has_row_pair and (max(wys) - min(wys)) >= 10.0:
                eff_layout = "grid"
        elif eff_layout == "horizontal" and len(wanted_indices) == 2 and len(all_coords) >= 3:
            all_ys = [c[1] for c in all_coords]
            has_row_pair_all = any(
                abs(all_coords[i][1] - all_coords[j][1]) <= 3.5
                and abs(all_coords[i][0] - all_coords[j][0]) >= 18.0
                for i in range(len(all_coords))
                for j in range(i + 1, len(all_coords))
            )
            if (
                has_row_pair_all
                and (max(all_ys) - min(all_ys)) >= 10.0
                and abs(check_coords[0][1] - check_coords[1][1]) >= 10.0
            ):
                eff_layout = "grid"
    if eff_layout != layout:
        _dbg(
            f"Adjusted layout '{layout}' -> '{eff_layout}' from item coordinates",
            f"layout_adjust from={layout} to={eff_layout} wanted_coords={[(coords[w][0], coords[w][1]) for w in wanted_indices]}",
        )

    def _finish(result: dict[int, list[int]], reason: str) -> dict[int, list[int]]:
        dbg_map = {
            (active_labels[k] if 0 <= k < len(active_labels) else f"#{k}"): _fmt_nav_moves(v)
            for k, v in result.items()
        }
        _dbg(
            f"Discovery complete ({reason}): {len(result)}/{len(wanted_indices)} wanted path(s)",
            f"discover_done reason={reason} paths={dbg_map} recovered={len(recovered_items or [])}",
        )
        return result

    def _identify_current_idx_ai(snap: Image.Image | None = None) -> tuple[int | None, str | None]:
        img_s = snap if snap is not None else player.snapshot()
        probe = img_s
        if use_still_diff and panel_roi is not None:
            pw, ph = img_s.size
            rx0, ry0, rx1, ry1 = panel_roi
            probe = img_s.crop((max(0, rx0 - 24), max(0, ry0 - 20), min(pw, rx1 + 24), min(ph, ry1 + 20)))
        lbl = _match_candidate_label(identify_hl(probe, candidate_labels), candidate_labels)
        if not lbl:
            return None, None
        for i, al in enumerate(active_labels):
            if al.lower() == lbl.lower():
                return i, lbl
        return None, lbl

    # Icon-only animated menus with on-hover white/blended-white SPU text banners (e.g. Bad Boys Main Menu)
    ocr_text_blob = " ".join(str(ol.get("text") or "").lower() for ol in (ocr_lines or []))
    ocr_matches_active = bool(ocr_text_blob) and any(
        any(tok in ocr_text_blob for tok in re.findall(r"[a-z]{4,}", lbl.lower()))
        for lbl in active_labels
    )
    if (
        use_still_diff
        and read_hover_banner is not None
        and recovered_items is not None
        and (not cur_nav_path or (eff_layout == "grid" and not still_mode))
        and len(ocr_lines or []) <= 2
        and not ocr_matches_active
    ):
        probe_before = player.snapshot()
        iw, ih = max(1, probe_before.size[0]), max(1, probe_before.size[1])
        hover_confirmed = False
        first_old_box: tuple[int, int, int, int] | None = None
        first_new_box: tuple[int, int, int, int] | None = None
        first_act: int | None = None
        first_after: Image.Image | None = None
        for probe_act in (NAV_DOWN, NAV_RIGHT):
            _check_cancel(cancel_event)
            player.navigate(probe_act, settle_sec=0.45)
            if player.get_state()[0] != 0:
                player.return_to_path(cur_nav_path)
                break
            p_after = player.snapshot()
            nb = _detect_appearing_spu_hover_banner(probe_before, p_after, ignore_mask=bg_ignore_mask)
            ob = _detect_appearing_spu_hover_banner(p_after, probe_before, ignore_mask=bg_ignore_mask)
            tc_fwd = _detect_appearing_spu_text_color(probe_before, p_after)
            tc_rev = _detect_appearing_spu_text_color(p_after, probe_before)
            is_inverted_text_color = False
            if tc_fwd is not None or tc_rev is not None:
                if bool(cur_nav_path):
                    is_inverted_text_color = True
                elif nb is not None and ob is not None:
                    nb_cx = (nb[0] + nb[2]) * 0.5
                    nb_cy = (nb[1] + nb[3]) * 0.5
                    ob_cx = (ob[0] + ob[2]) * 0.5
                    ob_cy = (ob[1] + ob[3]) * 0.5
                    if (probe_act == NAV_DOWN and nb_cy < ob_cy - 10.0) or (probe_act == NAV_RIGHT and nb_cx < ob_cx - 10.0):
                        is_inverted_text_color = True
            if is_inverted_text_color:
                _dbg(
                    "Hover-banner probe aborted (white-to-color text highlight detected)",
                    "hover_probe_abort reason=text_color",
                )
                player.return_to_path(cur_nav_path)
                break
            _dbg(
                f"Hover-banner probe {_NAV_NAMES.get(probe_act)}: new={nb} old={ob}",
                f"hover_probe act={_NAV_NAMES.get(probe_act)} new_box={nb} old_box={ob}",
            )
            if nb is not None and ob is not None and not _is_same_or_contained_box(nb, ob, ratio=0.4):
                hover_confirmed = True
                first_old_box = ob
                first_new_box = nb
                first_act = probe_act
                first_after = p_after
                break
            player.return_to_path(cur_nav_path)
            probe_before = player.snapshot()

        if hover_confirmed and first_old_box is not None and first_new_box is not None and first_act is not None and first_after is not None:
            def _box_center_pct(bx: tuple[int, int, int, int]) -> tuple[float, float]:
                return (((bx[0] + bx[2]) * 50.0) / iw, ((bx[1] + bx[3]) * 50.0) / ih)

            hover_stops: list[dict[str, Any]] = [
                {
                    "moves": [],
                    "box": first_old_box,
                    "center": _box_center_pct(first_old_box),
                    "frame": probe_before,
                },
                {
                    "moves": [first_act],
                    "box": first_new_box,
                    "center": _box_center_pct(first_new_box),
                    "frame": first_after,
                },
            ]

            def _find_hover_stop(cx: float, cy: float) -> int | None:
                for si, hs in enumerate(hover_stops):
                    if abs(hs["center"][0] - cx) <= 10.0 and abs(hs["center"][1] - cy) <= 8.0:
                        return si
                return None

            edges: dict[int, dict[int, int]] = {0: {first_act: 1}, 1: {}}
            tried: set[tuple[int, int]] = {(0, first_act)}
            cur_h_idx = 1
            cur_h_frame = first_after
            max_hover_stops = 8
            hover_deadline = time.monotonic() + 45.0
            hover_returns = 0
            max_hover_returns = 2
            nav_dirs = (NAV_DOWN, NAV_RIGHT, NAV_LEFT, NAV_UP)

            def _shortest_edge_path(src: int, dst: int) -> list[int] | None:
                if src == dst:
                    return []
                q_bfs: deque[tuple[int, list[int]]] = deque([(src, [])])
                seen_bfs = {src}
                while q_bfs:
                    node, pth = q_bfs.popleft()
                    for mv_k, nxt in edges.get(node, {}).items():
                        if nxt == node or nxt in seen_bfs:
                            continue
                        npth = [*pth, mv_k]
                        if nxt == dst:
                            return npth
                        seen_bfs.add(nxt)
                        q_bfs.append((nxt, npth))
                return None

            def _compute_moves_from_zero() -> dict[int, list[int]]:
                out: dict[int, list[int]] = {0: []}
                q_bfs: deque[int] = deque([0])
                while q_bfs:
                    node = q_bfs.popleft()
                    for mv_k, nxt in edges.get(node, {}).items():
                        if nxt == node or nxt in out:
                            continue
                        out[nxt] = [*out[node], mv_k]
                        q_bfs.append(nxt)
                return out

            while time.monotonic() < hover_deadline:
                _check_cancel(cancel_event)
                untried = [mv for mv in nav_dirs if (cur_h_idx, mv) not in tried]
                if not untried:
                    pending = [
                        si for si in range(len(hover_stops))
                        if any((si, mv) not in tried for mv in nav_dirs)
                    ]
                    if not pending:
                        break
                    # Prefer the nearest stop reachable via already-discovered edges (zero return_to_path)
                    reachable: list[tuple[int, int, list[int]]] = []
                    for si in pending:
                        ep = _shortest_edge_path(cur_h_idx, si)
                        if ep is not None:
                            reachable.append((len(ep), si, ep))
                    if reachable:
                        reachable.sort(key=lambda t: (t[0], t[1]))
                        _elen, target_si, ep = reachable[0]
                        walk_ok = True
                        for step_mv in ep:
                            _check_cancel(cancel_event)
                            player.navigate(step_mv, settle_sec=0.35)
                            if player.get_state()[0] != 0:
                                walk_ok = False
                                break
                        if walk_ok:
                            cur_h_idx = target_si
                            cur_h_frame = player.snapshot()
                            untried = [mv for mv in nav_dirs if (cur_h_idx, mv) not in tried]
                        else:
                            if hover_returns >= max_hover_returns:
                                break
                            hover_returns += 1
                            base_map = _compute_moves_from_zero()
                            base_mvs = base_map.get(target_si, [])
                            player.return_to_path([*cur_nav_path, *base_mvs])
                            cur_h_idx = target_si
                            cur_h_frame = player.snapshot()
                            untried = [mv for mv in nav_dirs if (cur_h_idx, mv) not in tried]
                    elif hover_returns < max_hover_returns:
                        target_si = pending[0]
                        hover_returns += 1
                        base_map = _compute_moves_from_zero()
                        base_mvs = base_map.get(target_si, [])
                        player.return_to_path([*cur_nav_path, *base_mvs])
                        cur_h_idx = target_si
                        cur_h_frame = player.snapshot()
                        untried = [mv for mv in nav_dirs if (cur_h_idx, mv) not in tried]
                    else:
                        break
                    if not untried:
                        continue

                mv = untried[0]
                tried.add((cur_h_idx, mv))
                b_img = cur_h_frame
                cur_box = hover_stops[cur_h_idx]["box"]
                player.navigate(mv, settle_sec=0.45)
                if player.get_state()[0] != 0:
                    if hover_returns >= max_hover_returns:
                        break
                    hover_returns += 1
                    base_map = _compute_moves_from_zero()
                    base_mvs = base_map.get(cur_h_idx, [])
                    player.return_to_path([*cur_nav_path, *base_mvs])
                    cur_h_frame = player.snapshot()
                    edges.setdefault(cur_h_idx, {})[mv] = cur_h_idx
                    continue
                a_img = player.snapshot()
                nb = _detect_appearing_spu_hover_banner(b_img, a_img, ignore_mask=bg_ignore_mask)
                ob = _detect_appearing_spu_hover_banner(a_img, b_img, ignore_mask=bg_ignore_mask)
                if (
                    nb is None
                    or ob is None
                    or _is_same_or_contained_box(nb, ob, ratio=0.4)
                    or not _boxes_overlap(ob, cur_box, pad=16)
                ):
                    edges.setdefault(cur_h_idx, {})[mv] = cur_h_idx
                    continue
                ncx, ncy = _box_center_pct(nb)
                existing_si = _find_hover_stop(ncx, ncy)
                if existing_si is None:
                    if len(hover_stops) >= max_hover_stops:
                        edges.setdefault(cur_h_idx, {})[mv] = cur_h_idx
                        continue
                    existing_si = len(hover_stops)
                    hover_stops.append(
                        {
                            "moves": [*hover_stops[cur_h_idx]["moves"], mv],
                            "box": nb,
                            "center": (ncx, ncy),
                            "frame": a_img,
                        }
                    )
                    edges.setdefault(existing_si, {})
                    _dbg(
                        f"Hover BFS discovered stop #{existing_si} at ({ncx:.1f}%, {ncy:.1f}%)",
                        f"hover_stop={existing_si} from={cur_h_idx} act={_NAV_NAMES.get(mv)} box={nb}",
                    )
                edges.setdefault(cur_h_idx, {})[mv] = existing_si
                cur_h_idx = existing_si
                cur_h_frame = a_img

            shortest_moves = _compute_moves_from_zero()
            for si, hs in enumerate(hover_stops):
                if si in shortest_moves:
                    hs["moves"] = shortest_moves[si]

            hover_map: dict[int, list[int]] = {}
            seen_hover_labels: set[str] = set()
            for si, hs in enumerate(hover_stops):
                if si not in shortest_moves:
                    continue
                info = read_hover_banner(hs["frame"], hs["box"])
                if not info:
                    _dbg(f"Hover stop #{si} yielded no readable label", f"hover_read stop={si} box={hs['box']} result=None")
                    continue
                rec_lbl, rec_kind = info
                rec_lbl = rec_lbl.strip()
                rec_low = rec_lbl.lower()
                if not rec_lbl or rec_low in seen_hover_labels:
                    continue
                if len(rec_lbl) <= 1:
                    _dbg(
                        f"Hover stop #{si} '{rec_lbl}' skipped (single-char badge)",
                        f"hover_skip_char stop={si} label={rec_lbl!r} moves={_fmt_nav_moves(hs['moves'])}",
                    )
                    continue
                if _SKIP_LABEL_RE.match(rec_lbl) or _DISCLAIMER_LABEL_RE.search(rec_lbl):
                    _dbg(
                        f"Hover stop #{si} '{rec_lbl}' skipped by rule",
                        f"hover_skip stop={si} label={rec_lbl!r} moves={_fmt_nav_moves(hs['moves'])}",
                    )
                    continue
                seen_hover_labels.add(rec_low)
                if _SUBMENU_CATEGORY_LABEL_RE.search(rec_lbl):
                    rec_kind = "submenu_extras"
                elif not cur_nav_path and _PLAY_MAIN_TITLE_RE.match(rec_lbl):
                    rec_kind = "play_main"
                elif not rec_kind:
                    rec_kind = "extra_clip"
                matched_lbl = _match_candidate_label(rec_lbl, active_labels)
                matched_ai = (
                    next((i for i, al in enumerate(active_labels) if al.lower() == matched_lbl.lower()), None)
                    if matched_lbl
                    else None
                )
                if matched_ai is not None and matched_ai in wanted_indices and matched_ai not in hover_map:
                    hover_map[matched_ai] = list(hs["moves"])
                else:
                    recovered_items.append(
                        {
                            "label": rec_lbl,
                            "kind": rec_kind,
                            "is_persistent_nav": False,
                            "x": round(hs["center"][0], 1),
                            "y": round(hs["center"][1], 1),
                            "moves": list(hs["moves"]),
                        }
                    )
                _dbg(
                    f"Hover stop #{si} -> '{rec_lbl}' ({rec_kind})",
                    f"hover_read stop={si} label={rec_lbl!r} kind={rec_kind} moves={_fmt_nav_moves(hs['moves'])} matched_ai={matched_ai}",
                )
            player.return_to_path(cur_nav_path)
            if hover_map or recovered_items:
                return _finish(hover_map, "hover_banner_bfs")

    # On non-horizontal still menus, sweep DOWN first with zero-cost pixel-diff tracking
    wrapped_around = False
    if still_mode and eff_layout != "horizontal":
        sweep_moves: list[int] = []
        # Each stop: (moves, hy_pct, matched_active_idx, hl_box, clean_unhighlighted_img)
        sweep_stops: list[tuple[list[int], float, int | None, tuple[int, int, int, int] | None, Image.Image | None]] = []
        before_img = player.snapshot()
        img_sz = before_img.size
        sweep_limit = min(max(10, len(all_items) + 4), 24)
        init_resolved = False
        last_hy: float | None = None
        last_active_idx: int | None = None
        init_row_y: float | None = None
        has_low_wanted = any(coords[w][1] >= 78.0 for w in wanted_indices)
        wanted_set_sweep = set(wanted_indices)
        wanted_set_raw = {ri for ri, ai in active_by_raw.items() if ai in wanted_set_sweep}
        min_wanted_y = min(coords[w][1] for w in wanted_indices)
        top_toggle_xs = [
            all_coords[ri][0]
            for ri, it in enumerate(all_items)
            if ri not in wanted_set_raw
            and re.fullmatch(r"on|off|on\s*/\s*off", str(it.get("label") or "").strip(), re.IGNORECASE)
            and all_coords[ri][1] < min_wanted_y
        ]
        wanted_col_x = sorted(coords[w][0] for w in wanted_indices)[len(wanted_indices) // 2]
        low_skipped_xs = [
            all_coords[ri][0]
            for ri in range(len(all_items))
            if ri not in active_by_raw and all_coords[ri][1] >= 80.0
        ]
        y_order = sorted(range(len(active_items)), key=lambda ai: (coords[ai][1], ai))
        last_hx: float | None = None
        retried_step0 = False
        for step in range(sweep_limit):
            _check_cancel(cancel_event)
            player.navigate(NAV_DOWN, settle_sec=0.35)
            st_t, _, _, _ = player.get_state()
            if st_t != 0:
                break
            after_img = player.snapshot()
            prev_frame = before_img
            kind_mv, new_box, old_box = _locate_new_highlight_box(
                prev_frame, after_img, prev_hl_box=prev_hl_box, roi=panel_roi, ignore_mask=bg_ignore_mask
            )
            _dbg(
                f"Still DOWN step {step}: {kind_mv}",
                f"still_down step={step} status={kind_mv} new_box={new_box} old_box={old_box}",
            )
            if (
                step == 0
                and panel_roi is None
                and not retried_step0
                and kind_mv == "moved"
                and new_box is not None
                and (new_box[3] - new_box[1]) > img_sz[1] * 0.35
                and (new_box[2] - new_box[0]) * (new_box[3] - new_box[1]) > img_sz[0] * img_sz[1] * 0.08
            ):
                retried_step0 = True
                time.sleep(0.5)
                player.navigate(NAV_UP, settle_sec=0.4)
                before_img = player.snapshot()
                prev_frame = before_img
                player.navigate(NAV_DOWN, settle_sec=0.35)
                st_t, _, _, _ = player.get_state()
                if st_t != 0:
                    break
                after_img = player.snapshot()
                kind_mv, new_box, old_box = _locate_new_highlight_box(
                    prev_frame, after_img, prev_hl_box=prev_hl_box, roi=panel_roi, ignore_mask=bg_ignore_mask
                )
                _dbg(
                    f"Still DOWN step 0 giant-flash retry: {kind_mv}",
                    f"still_down_step0_retry status={kind_mv} new_box={new_box} old_box={old_box}",
                )
            if kind_mv == "noop":
                break
            if kind_mv == "motion":
                recovered_col = False
                if panel_roi is None:
                    small_stops = [
                        s[3]
                        for s in sweep_stops
                        if s[3] is not None
                        and (s[3][3] - s[3][1]) < img_sz[1] * 0.25
                        and (s[3][2] - s[3][0]) < img_sz[0] * 0.50
                    ]
                    if (
                        prev_hl_box is not None
                        and (prev_hl_box[3] - prev_hl_box[1]) < img_sz[1] * 0.25
                        and (prev_hl_box[2] - prev_hl_box[0]) < img_sz[0] * 0.50
                    ):
                        small_stops.append(prev_hl_box)
                    if len(small_stops) >= 2:
                        sx0 = min(b[0] for b in small_stops) - 24
                        sx1 = max(b[2] for b in small_stops) + 30
                        if (sx1 - sx0) < 120:
                            scx = (sx0 + sx1) // 2
                            sx0, sx1 = scx - 60, scx + 60
                        sy0 = max(0, min(b[1] for b in small_stops) - 24)
                        col_roi = (max(0, sx0), sy0, min(img_sz[0], sx1), img_sz[1])
                    elif small_stops:
                        b0 = small_stops[-1]
                        col_roi = (
                            max(0, b0[0] - 60),
                            0,
                            min(img_sz[0], b0[2] + 60),
                            img_sz[1],
                        )
                    else:
                        col_roi = (
                            max(0, int((wanted_col_x - 16.0) * img_sz[0] / 100.0)),
                            0,
                            min(img_sz[0], int((wanted_col_x + 18.0) * img_sz[0] / 100.0)),
                            img_sz[1],
                        )
                    full_still = _is_still_menu(player, wait_sec=0.25)
                    col_still = False if full_still else _is_still_menu(player, wait_sec=0.25, roi=col_roi)
                    if full_still or col_still:
                        r_kind, r_new, r_old = _locate_new_highlight_box(
                            prev_frame,
                            after_img,
                            prev_hl_box=prev_hl_box,
                            roi=col_roi,
                            ignore_mask=bg_ignore_mask,
                        )
                        _dbg(
                            f"Still DOWN step {step} col_roi retry: {r_kind}",
                            f"still_down_col_retry step={step} roi={col_roi} col_still={col_still} status={r_kind} new_box={r_new} old_box={r_old}",
                        )
                        if r_kind == "moved":
                            kind_mv, new_box, old_box = r_kind, r_new, r_old
                            recovered_col = True
                            if col_still and eff_layout == "vertical":
                                panel_roi = col_roi
                if not recovered_col:
                    still_mode = False
                    discovered.clear()
                    init_resolved = False
                    break
            new_hy = ((new_box[1] + new_box[3]) * 50.0 / max(1, img_sz[1])) if new_box is not None else None
            if step == 0 and not init_resolved and old_box is not None:
                old_hy = ((old_box[1] + old_box[3]) * 50.0 / max(1, img_sz[1]))
                drop_inverted_old = False
                if new_hy is not None and new_hy < old_hy - 6.0:
                    min_all_y = min(p[1] for p in all_coords) if all_coords else 0.0
                    max_all_y = max(p[1] for p in all_coords) if all_coords else 100.0
                    if not (old_hy >= max_all_y - 10.0 and new_hy <= min_all_y + 10.0):
                        drop_inverted_old = True
                        _dbg(
                            f"Ignoring inverted step-0 old highlight box at y={old_hy:.1f}% (above new={new_hy:.1f}%)",
                            f"still_down_drop_inverted_old old_box={old_box} old_hy={old_hy:.1f} new_box={new_box} new_hy={new_hy:.1f}",
                        )
                if not drop_inverted_old:
                    last_hy = old_hy
                    old_bw = old_box[2] - old_box[0] + 1
                    old_hx = (old_box[0] + old_box[2]) * 50.0 / max(1, img_sz[0])
                    last_hx = old_hx
                    if (
                        top_toggle_xs
                        and old_bw <= max(36, int(img_sz[0] * 0.06))
                        and new_hy is not None
                        and old_hy < new_hy - 3.5
                        and min(abs(old_hx - tx) for tx in top_toggle_xs) <= 18.0
                    ):
                        sweep_stops.append(([], last_hy, -1, old_box, after_img))
                        init_resolved = True
                        _dbg(
                            f"Skipping narrow top ON/OFF toggle at ({old_hx:.1f}%, {old_hy:.1f}%)",
                            f"still_down_top_toggle_skip old_box={old_box} bw={old_bw} new_hy={new_hy:.1f} toggle_xs={top_toggle_xs}",
                        )
                    else:
                        old_raw, old_act, old_aidx = _match_point_to_item(old_box, img_sz, all_items, all_coords, active_by_raw)
                        if (
                            old_act
                            and old_aidx is not None
                            and new_box is not None
                            and new_hy is not None
                            and new_hy > old_hy + 2.0
                        ):
                            _nr, _na, _naidx = _match_point_to_item(new_box, img_sz, all_items, all_coords, active_by_raw)
                            if _na and _naidx == old_aidx:
                                above_cands = [
                                    ai
                                    for ai in range(len(active_items))
                                    if ai != old_aidx
                                    and coords[ai][1] < coords[old_aidx][1] - 1.5
                                    and (old_hy - coords[ai][1]) <= 10.0
                                    and abs(coords[ai][0] - coords[old_aidx][0]) <= 12.0
                                ]
                                if above_cands:
                                    best_above = max(above_cands, key=lambda ai: coords[ai][1])
                                    old_aidx = best_above
                                    old_raw = next((ri for ri, ai in active_by_raw.items() if ai == best_above), old_raw)
                                    _dbg(
                                        f"Shifted colliding step-0 underline match up to '{active_items[best_above].get('label', '')}'",
                                        f"still_down_step0_shift_up old_hy={old_hy:.1f} new_hy={new_hy:.1f} shifted_aidx={best_above}",
                                    )
                        old_stop_aidx = -1 if (old_raw is not None and not old_act) else (old_aidx if old_act else None)
                        # after_img has cursor moved off old_box, so old_box is unhighlighted there
                        sweep_stops.append(([], last_hy, old_stop_aidx, old_box, after_img))
                        if old_raw is not None:
                            init_row_y = all_coords[old_raw][1]
                        if old_act and old_aidx is not None and old_aidx not in discovered:
                            discovered[old_aidx] = []
                            init_resolved = True
                            last_active_idx = old_aidx

            raw_idx, is_act, aidx = _match_point_to_item(new_box, img_sz, all_items, all_coords, active_by_raw)
            new_hx = ((new_box[0] + new_box[2]) * 50.0 / max(1, img_sz[0])) if new_box is not None else None
            if (
                bool(cur_nav_path)
                and raw_idx is not None
                and not is_act
                and new_hx is not None
                and all_coords[raw_idx][1] >= 80.0
                and abs(new_hx - all_coords[raw_idx][0]) >= 22.0
                and abs(new_hx - wanted_col_x) <= 18.0
            ):
                raw_idx, is_act, aidx = None, False, None

            if new_hy is not None and last_hy is not None and new_hy < last_hy - 6.0:
                recovered_below = False
                has_more_rows_below = (
                    any(w not in discovered and coords[w][1] > last_hy + 1.0 for w in wanted_indices)
                    or (panel_roi is not None and len(sweep_stops) < len(all_items))
                )
                if (
                    prev_hl_box is not None
                    and (
                        (len(sweep_stops) >= 3 and new_hy > sweep_stops[0][1] + 14.0)
                        or (len(sweep_stops) >= 2 and has_more_rows_below)
                    )
                ):
                    stop_boxes = [s[3] for s in sweep_stops if s[3] is not None]
                    below_roi: tuple[int, int, int, int] | None = None
                    if panel_roi is not None:
                        below_roi = (
                            panel_roi[0],
                            max(panel_roi[1], prev_hl_box[1]),
                            panel_roi[2],
                            panel_roi[3],
                        )
                    elif stop_boxes:
                        below_roi = (
                            max(0, min(b[0] for b in stop_boxes) - 80),
                            max(0, prev_hl_box[1]),
                            min(img_sz[0], max(b[2] for b in stop_boxes) + 80),
                            img_sz[1],
                        )
                    if below_roi is not None and (below_roi[3] - below_roi[1]) >= 20 and (below_roi[2] - below_roi[0]) >= 40:
                        r_status, rbox, _rob = _locate_new_highlight_box(
                            prev_frame,
                            after_img,
                            prev_hl_box=prev_hl_box,
                            roi=below_roi,
                            ignore_mask=bg_ignore_mask,
                        )
                        if (
                            r_status == "moved"
                            and rbox is not None
                            and not _is_same_or_contained_box(rbox, prev_hl_box, ratio=0.65)
                        ):
                            rhy = (rbox[1] + rbox[3]) * 50.0 / max(1, img_sz[1])
                            if rhy > last_hy + 1.0:
                                _dbg(
                                    f"Recovered below-row highlight at y={rhy:.1f}% past mid-screen noise (y={new_hy:.1f}%)",
                                    f"still_down_below_retry step={step} roi={below_roi} noise_box={new_box} rbox={rbox} rhy={rhy:.1f}",
                                )
                                new_box = rbox
                                new_hy = rhy
                                new_hx = (rbox[0] + rbox[2]) * 50.0 / max(1, img_sz[0])
                                raw_idx, is_act, aidx = _match_point_to_item(
                                    new_box, img_sz, all_items, all_coords, active_by_raw
                                )
                                if (
                                    bool(cur_nav_path)
                                    and raw_idx is not None
                                    and not is_act
                                    and all_coords[raw_idx][1] >= 80.0
                                    and abs(new_hx - all_coords[raw_idx][0]) >= 22.0
                                    and abs(new_hx - wanted_col_x) <= 18.0
                                ):
                                    raw_idx, is_act, aidx = None, False, None
                                recovered_below = True
                prev_hl_box = new_box
                before_img = after_img
                sweep_moves.append(NAV_DOWN)
                if not recovered_below:
                    wrapped_around = True
                    # Highlight wrapped back up to the top of the menu
                    if not init_resolved:
                        if aidx is not None and aidx not in discovered:
                            discovered[aidx] = []
                        init_resolved = True
                        if not sweep_stops or new_hy <= sweep_stops[0][1] - 1.5:
                            sweep_stops.insert(0, ([], new_hy, aidx, new_box, prev_frame))
                    break
            else:
                prev_hl_box = new_box
                before_img = after_img
                sweep_moves.append(NAV_DOWN)
            if (
                bool(cur_nav_path)
                and not has_low_wanted
                and new_hy is not None
                and new_hy >= 80.0
                and (raw_idx is None or not is_act)
                and (last_hy is None or new_hy - last_hy >= 8.0)
            ):
                keep_col_stop = False
                if raw_idx is None and new_hy < 86.0 and new_hx is not None:
                    non_skipped_count = sum(
                        1 for s in sweep_stops if not (s[2] is not None and s[2] not in wanted_set_sweep)
                    )
                    if (
                        non_skipped_count < len(wanted_indices)
                        and abs(new_hx - wanted_col_x) <= 18.0
                        and (
                            not low_skipped_xs
                            or abs(new_hx - wanted_col_x) < min(abs(new_hx - sx) for sx in low_skipped_xs)
                        )
                    ):
                        keep_col_stop = True
                if not keep_col_stop:
                    # Reached bottom persistent nav bar on a submenu (e.g. MAIN MENU / SPECIAL FEATURES)
                    break
            is_known_skipped = raw_idx is not None and not is_act
            if bool(cur_nav_path) and is_known_skipped:
                # Hit a skipped item (e.g. MAIN MENU / PLAY MOVIE bottom bar, or mid-menu DVD-ROM):
                # only break when no wanted item sits at or below this row.
                raw_iy = all_coords[raw_idx][1]
                has_wanted_at_or_below = any(coords[w][1] >= raw_iy - 8.0 for w in wanted_indices)
                if not has_wanted_at_or_below:
                    break

            # Handle compressed AI vertical scales (e.g. 39..59% vs actual 29..63%) and tilted horizontal
            # bottom strips (e.g. Superbad Previews stepping right with small dy): advance monotonically forward.
            moving_down = new_hy is not None and (last_hy is None or new_hy >= last_hy + 1.5)
            moving_diag_right = (
                new_hx is not None
                and last_hx is not None
                and new_hx >= last_hx + 4.0
                and (new_hy is None or last_hy is None or new_hy >= last_hy - 1.5)
            )
            moving_forward = moving_down or moving_diag_right
            if (
                moving_forward
                and not is_known_skipped
                and aidx is not None
                and aidx not in discovered
                and last_active_idx is not None
                and new_hy is not None
            ):
                mid_cand = next(
                    (
                        mi
                        for mi in y_order
                        if mi not in discovered
                        and str(active_items[mi].get("label") or "").strip()
                        and coords[last_active_idx][1] < coords[mi][1] < coords[aidx][1]
                        and abs(coords[mi][0] - coords[aidx][0]) <= 12.0
                        and abs(new_hy - coords[mi][1]) <= 6.0
                    ),
                    None,
                )
                if mid_cand is not None:
                    aidx = mid_cand
            if moving_forward and not is_known_skipped and (aidx is None or aidx in discovered):
                min_y = (coords[last_active_idx][1] + 1.0) if last_active_idx is not None else ((init_row_y + 1.0) if init_row_y is not None else -1.0)
                mono_next = next(
                    (
                        ai
                        for ai in y_order
                        if ai not in discovered
                        and str(active_items[ai].get("label") or "").strip()
                        and coords[ai][1] >= min_y
                        and (ai in wanted_set_sweep or new_hy is None or abs(coords[ai][1] - new_hy) <= 15.0)
                    ),
                    None,
                )
                if mono_next is not None:
                    aidx = mono_next

            if new_hy is not None and (not sweep_stops or new_hy >= sweep_stops[-1][1] + 1.5):
                # prev_frame had cursor on previous row, so new_box is unhighlighted there
                stop_aidx = -1 if is_known_skipped else aidx
                sweep_stops.append((list(sweep_moves), new_hy, stop_aidx, new_box, prev_frame))

            if new_hy is not None:
                last_hy = new_hy
            if new_hx is not None:
                last_hx = new_hx

            if aidx is not None:
                if aidx in discovered:
                    if not moving_forward:
                        # Wrapped back around without clear vertical/diagonal jump
                        break
                else:
                    discovered[aidx] = list(sweep_moves)
                    last_active_idx = aidx
                    if eff_layout == "grid" and all(w in discovered for w in wanted_indices):
                        return _finish({w: discovered[w] for w in wanted_indices}, "still_down_grid")

        wanted_set_sweep = set(wanted_indices)
        wanted_y_order = sorted(wanted_indices, key=lambda ai: (coords[ai][1], ai))
        if still_mode and eff_layout != "grid" and sweep_stops and len(sweep_stops) > len(all_items):
            # More physical cursor stops than AI returned (e.g. AI dropped top PLAY MOVIE or listed
            # only a non-selectable heading like THEATRICAL TRAILERS): align within 7.0% vertically.
            raw_pairs: list[tuple[float, int, int]] = []
            for ri in range(len(all_items)):
                for si, stop_rec in enumerate(sweep_stops):
                    dist = abs(stop_rec[1] - all_coords[ri][1])
                    if dist <= 7.0:
                        raw_pairs.append((dist, ri, si))
            raw_pairs.sort(key=lambda t: t[0])
            paired_raw: dict[int, int] = {}
            paired_stop_idx: dict[int, int] = {}
            for _dist, ri, si in raw_pairs:
                if ri not in paired_raw and si not in paired_stop_idx:
                    paired_raw[ri] = si
                    paired_stop_idx[si] = ri
            raw_by_active = {ai: ri for ri, ai in active_by_raw.items()}
            mapped_from_raw: dict[int, list[int]] = {}
            for wi in wanted_indices:
                ri = raw_by_active.get(wi)
                if ri is not None and ri in paired_raw:
                    mapped_from_raw[wi] = list(sweep_stops[paired_raw[ri]][0])
            inspected_stops = set(paired_stop_idx)
            if read_missed_stop is not None and recovered_items is not None:
                root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
                known_labels = [str(it.get("label") or "").strip() for it in all_items if str(it.get("label") or "").strip()]
                for si, stop_rec in enumerate(sweep_stops):
                    if si in paired_stop_idx:
                        continue
                    s_moves, s_hy, _s_aidx, s_box, s_clean = stop_rec
                    if s_box is None or s_clean is None:
                        continue
                    inspected_stops.add(si)
                    info = read_missed_stop(s_clean, s_box, known_labels)
                    _dbg(
                        f"Missed-stop recovery check at y={s_hy:.1f}% -> {info[0] if info else None}",
                        f"missed_stop stop={si} y={s_hy:.1f} box={s_box} result={info}",
                    )
                    if not info:
                        continue
                    rec_lbl, rec_kind = info
                    rec_low = rec_lbl.strip().lower()
                    if (
                        not rec_low
                        or _SKIP_LABEL_RE.match(rec_lbl)
                        or _DISCLAIMER_LABEL_RE.search(rec_lbl)
                        or (bool(cur_nav_path) and (rec_low in root_labels or (rec_low in ("play", "play movie") and root_has_play)))
                        or _match_candidate_label(rec_lbl, known_labels) is not None
                    ):
                        continue
                    cx_pct = round(((s_box[0] + s_box[2]) * 50.0) / max(1, img_sz[0]), 1)
                    recovered_items.append(
                        {
                            "label": rec_lbl.strip(),
                            "kind": rec_kind or ("play_main" if (not cur_nav_path and _PLAY_MAIN_TITLE_RE.match(rec_lbl.strip())) else "extra_clip"),
                            "is_persistent_nav": False,
                            "x": cx_pct,
                            "y": round(s_hy, 1),
                            "moves": list(s_moves),
                        }
                    )
                    known_labels.append(rec_lbl.strip())
            if len(mapped_from_raw) == len(wanted_indices) or (
                recovered_items and len(inspected_stops) == len(sweep_stops)
            ):
                return _finish(mapped_from_raw, "still_down_raw_aligned")

        if still_mode and eff_layout != "grid" and sweep_stops:
            # Exact 1-to-1 vertical-order alignment when every item on screen is active (no filtered
            # persistent bottom bar) and corresponds to a distinct physical stop (immune to AI y-drift).
            if len(sweep_stops) == len(all_items) == len(active_items) and len(all_items) >= 2:
                all_y_order = sorted(range(len(all_items)), key=lambda ri: (all_coords[ri][1], ri))
                distinct_rows = all(
                    (all_coords[all_y_order[i + 1]][1] - all_coords[all_y_order[i]][1]) >= 2.0
                    for i in range(len(all_y_order) - 1)
                )
                if distinct_rows:
                    stops_by_y = sorted(sweep_stops, key=lambda s: s[1])
                    raw_to_moves = {
                        all_y_order[i]: list(stops_by_y[i][0])
                        for i in range(len(all_y_order))
                    }
                    exact_rank_map = {
                        active_by_raw[ri]: raw_to_moves[ri]
                        for ri in all_y_order
                        if ri in active_by_raw and active_by_raw[ri] in wanted_set_sweep
                    }
                    if len(exact_rank_map) == len(wanted_indices):
                        return _finish(exact_rank_map, "still_down_exact_rank")

            # Always exclude stops that matched skipped/unwanted buttons before 1-to-1 alignment
            candidate_stops = [
                s for s in sweep_stops
                if not (s[2] is not None and s[2] not in wanted_set_sweep)
            ]
            if len(candidate_stops) == len(wanted_y_order):
                return _finish(
                    {
                        wanted_y_order[i]: list(candidate_stops[i][0])
                        for i in range(len(wanted_y_order))
                    },
                    "still_down_candidate_1to1",
                )
            # When the real DVD cursor visited more selectable rows than AI returned (e.g. a highlighted
            # top item obscured by an orange stripe), recover the missed button(s) from unhighlighted crops.
            extra_gap = len(candidate_stops) - len(wanted_y_order)
            if 0 < extra_gap <= 4 and read_missed_stop is not None and recovered_items is not None:
                pairs: list[tuple[float, int, int]] = []
                for si, stop_rec in enumerate(candidate_stops):
                    for wi in wanted_y_order:
                        pairs.append((abs(stop_rec[1] - coords[wi][1]), si, wi))
                pairs.sort(key=lambda t: t[0])
                paired_stops: dict[int, int] = {}
                paired_wanted: dict[int, int] = {}
                for _dist, si, wi in pairs:
                    if si not in paired_stops and wi not in paired_wanted:
                        paired_stops[si] = wi
                        paired_wanted[wi] = si
                root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
                known_labels = list(active_labels)
                for si, stop_rec in enumerate(candidate_stops):
                    if si in paired_stops:
                        continue
                    s_moves, s_hy, _s_aidx, s_box, s_clean = stop_rec
                    if s_box is None or s_clean is None:
                        continue
                    info = read_missed_stop(s_clean, s_box, known_labels)
                    _dbg(
                        f"Missed-stop recovery check at y={s_hy:.1f}% -> {info[0] if info else None}",
                        f"missed_stop_extra stop={si} y={s_hy:.1f} box={s_box} result={info}",
                    )
                    if not info:
                        continue
                    rec_lbl, rec_kind = info
                    rec_low = rec_lbl.strip().lower()
                    if (
                        not rec_low
                        or _SKIP_LABEL_RE.match(rec_lbl)
                        or _DISCLAIMER_LABEL_RE.search(rec_lbl)
                        or (bool(cur_nav_path) and (rec_low in root_labels or (rec_low in ("play", "play movie") and root_has_play)))
                        or _match_candidate_label(rec_lbl, known_labels) is not None
                    ):
                        continue
                    cx_pct = round(((s_box[0] + s_box[2]) * 50.0) / max(1, img_sz[0]), 1)
                    recovered_items.append(
                        {
                            "label": rec_lbl.strip(),
                            "kind": rec_kind or "extra_clip",
                            "is_persistent_nav": False,
                            "x": cx_pct,
                            "y": round(s_hy, 1),
                            "moves": list(s_moves),
                        }
                    )
                    known_labels.append(rec_lbl.strip())
                if len(paired_wanted) == len(wanted_y_order) and (recovered_items or extra_gap > 0):
                    return _finish(
                        {wi: list(candidate_stops[paired_wanted[wi]][0]) for wi in wanted_y_order},
                        "still_down_recovered",
                    )

            if wrapped_around and discovered and sweep_stops:
                heading_norms = (
                    {re.sub(r"[^a-z0-9]+", "", menu_title.lower())}
                    if menu_title and re.sub(r"[^a-z0-9]+", "", menu_title.lower())
                    else set()
                )
                unmapped = [w for w in wanted_indices if w not in discovered]
                if unmapped and all(
                    re.sub(r"[^a-z0-9]+", "", active_labels[w].lower()) in heading_norms
                    and all(abs(st[1] - coords[w][1]) > 7.0 for st in sweep_stops)
                    for w in unmapped
                ):
                    _dbg(
                        f"Ignoring unmapped section heading(s) {[active_labels[w] for w in unmapped]} after full sweep",
                        f"skip_heading_after_wrap unmapped={[active_labels[w] for w in unmapped]} headings={sorted(heading_norms)}",
                    )
                    return _finish({w: discovered[w] for w in wanted_indices if w in discovered}, "still_down_heading_filtered")

        if not all(w in discovered for w in wanted_indices):
            if bg_ignore_mask is not None and len(sweep_stops) <= 1 and len(sweep_moves) <= 1:
                discovered.clear()
            player.return_to_path(cur_nav_path)
            prev_hl_box = None
            if 0 in wanted_indices and 0 not in discovered and still_mode:
                # Check if initial position (before DOWN*1) belongs to an active wanted item
                init_idx_ai, _ = _identify_current_idx_ai(player.snapshot())
                if init_idx_ai is not None and init_idx_ai not in discovered:
                    for stale_k in [k for k, v in discovered.items() if v == []]:
                        del discovered[stale_k]
                    discovered[init_idx_ai] = []
        elif not still_mode and not init_resolved:
            player.return_to_path(cur_nav_path)

    elif still_mode and eff_layout == "horizontal":
        sweep_moves = []
        h_sweep_stops: list[tuple[list[int], float, int | None]] = []
        before_img = player.snapshot()
        img_sz = before_img.size
        sweep_limit = min(max(8, len(all_items) + 3), 18)
        init_resolved = False
        last_hx: float | None = None
        last_active_idx = None
        init_col_x: float | None = None
        x_order = sorted(range(len(active_items)), key=lambda ai: (coords[ai][0], ai))
        for step in range(sweep_limit):
            _check_cancel(cancel_event)
            player.navigate(NAV_RIGHT, settle_sec=0.35)
            st_t, _, _, _ = player.get_state()
            if st_t != 0:
                break
            after_img = player.snapshot()
            kind_mv, new_box, old_box = _locate_new_highlight_box(
                before_img, after_img, prev_hl_box=prev_hl_box, roi=panel_roi, ignore_mask=bg_ignore_mask
            )
            if kind_mv == "noop":
                if step == 0 and still_mode and not h_sweep_stops:
                    # Cursor started on the rightmost button (e.g. WIDESCREEN on FULLSCREEN | WIDESCREEN);
                    # sweep NAV_LEFT symmetrically.
                    left_moves: list[int] = []
                    left_stops: list[tuple[list[int], float, int | None]] = []
                    left_before = before_img
                    left_prev_box = prev_hl_box
                    left_last_hx: float | None = None
                    left_init_resolved = False
                    for lstep in range(sweep_limit):
                        _check_cancel(cancel_event)
                        player.navigate(NAV_LEFT, settle_sec=0.35)
                        if player.get_state()[0] != 0:
                            break
                        left_after = player.snapshot()
                        lkind, lnew_box, lold_box = _locate_new_highlight_box(
                            left_before, left_after, prev_hl_box=left_prev_box, roi=panel_roi, ignore_mask=bg_ignore_mask
                        )
                        if lkind == "noop":
                            break
                        if lkind == "motion":
                            still_mode = False
                            discovered.clear()
                            init_resolved = False
                            break
                        if lstep == 0 and not left_init_resolved and lold_box is not None:
                            left_last_hx = ((lold_box[0] + lold_box[2]) * 50.0 / max(1, img_sz[0]))
                            _oraw, oact, oaidx = _match_point_to_item(lold_box, img_sz, all_items, all_coords, active_by_raw)
                            left_stops.append(([], left_last_hx, oaidx if oact else None))
                            if oact and oaidx is not None and oaidx not in discovered:
                                discovered[oaidx] = []
                                left_init_resolved = True
                        lnew_hx = ((lnew_box[0] + lnew_box[2]) * 50.0 / max(1, img_sz[0])) if lnew_box is not None else None
                        _lraw, lact, laidx = _match_point_to_item(lnew_box, img_sz, all_items, all_coords, active_by_raw)
                        left_prev_box = lnew_box
                        left_before = left_after
                        left_moves.append(NAV_LEFT)
                        if lnew_hx is not None and left_last_hx is not None and lnew_hx > left_last_hx + 6.0:
                            break
                        if lnew_hx is not None and (not left_stops or lnew_hx <= left_stops[-1][1] - 1.5):
                            left_stops.append((list(left_moves), lnew_hx, laidx if lact else None))
                        if lnew_hx is not None:
                            left_last_hx = lnew_hx
                        if lact and laidx is not None and laidx not in discovered:
                            discovered[laidx] = list(left_moves)
                    if left_stops:
                        left_stops.sort(key=lambda s: s[1])
                        h_sweep_stops = left_stops
                        init_resolved = left_init_resolved
                break
            if kind_mv == "motion":
                still_mode = False
                discovered.clear()
                init_resolved = False
                break
            if step == 0 and not init_resolved and old_box is not None:
                last_hx = ((old_box[0] + old_box[2]) * 50.0 / max(1, img_sz[0]))
                old_raw, old_act, old_aidx = _match_point_to_item(old_box, img_sz, all_items, all_coords, active_by_raw)
                h_sweep_stops.append(([], last_hx, old_aidx if old_act else None))
                if old_raw is not None:
                    init_col_x = all_coords[old_raw][0]
                if old_act and old_aidx is not None and old_aidx not in discovered:
                    discovered[old_aidx] = []
                    init_resolved = True
                    last_active_idx = old_aidx

            new_hx = ((new_box[0] + new_box[2]) * 50.0 / max(1, img_sz[0])) if new_box is not None else None
            raw_idx, is_act, aidx = _match_point_to_item(new_box, img_sz, all_items, all_coords, active_by_raw)
            prev_hl_box = new_box
            before_img = after_img
            sweep_moves.append(NAV_RIGHT)

            if new_hx is not None and last_hx is not None and new_hx < last_hx - 6.0:
                # Wrapped left back to the starting button (helps when initial box was invisible at tm=0)
                if not init_resolved and aidx is not None and aidx not in discovered:
                    discovered[aidx] = []
                    init_resolved = True
                    if not h_sweep_stops or new_hx <= h_sweep_stops[0][1] - 1.5:
                        h_sweep_stops.insert(0, ([], new_hx, aidx))
                break

            moving_right = new_hx is not None and (last_hx is None or new_hx >= last_hx + 1.5)
            if moving_right and (aidx is None or aidx in discovered):
                min_x = (coords[last_active_idx][0] + 1.0) if last_active_idx is not None else ((init_col_x + 1.0) if init_col_x is not None else -1.0)
                mono_next = next(
                    (
                        ai
                        for ai in x_order
                        if ai not in discovered
                        and str(active_items[ai].get("label") or "").strip()
                        and coords[ai][0] >= min_x
                    ),
                    None,
                )
                if mono_next is not None:
                    aidx = mono_next

            if new_hx is not None and (not h_sweep_stops or new_hx >= h_sweep_stops[-1][1] + 1.5):
                h_sweep_stops.append((list(sweep_moves), new_hx, aidx))

            if new_hx is not None:
                last_hx = new_hx

            if aidx is not None and aidx not in discovered:
                discovered[aidx] = list(sweep_moves)
                last_active_idx = aidx

        wanted_set_h = set(wanted_indices)
        wanted_x_order = sorted(wanted_indices, key=lambda ai: (coords[ai][0], ai))
        if still_mode and h_sweep_stops:
            candidate_h = [
                s for s in h_sweep_stops
                if not (s[2] is not None and s[2] not in wanted_set_h)
            ]
            if len(candidate_h) == len(wanted_x_order):
                return {
                    wanted_x_order[i]: list(candidate_h[i][0])
                    for i in range(len(wanted_x_order))
                }

        if not all(w in discovered for w in wanted_indices):
            player.return_to_path(cur_nav_path)
            prev_hl_box = None
            if not init_resolved and still_mode:
                init_idx_ai, _ = _identify_current_idx_ai(player.snapshot())
                if init_idx_ai is not None and init_idx_ai not in discovered:
                    discovered[init_idx_ai] = []

    if not still_mode and use_still_diff and eff_layout == "vertical" and not all(w in discovered for w in wanted_indices):
        ul_moves: list[int] = []
        ul_stops: list[tuple[list[int], float, int]] = []  # (moves, y_pct, width_px)
        last_uhy: float | None = None
        ul_limit = min(max(10, len(all_items) + 2), 18)
        for step in range(ul_limit):
            _check_cancel(cancel_event)
            before_ul = player.snapshot()
            player.navigate(NAV_DOWN, settle_sec=0.35)
            ul_moves.append(NAV_DOWN)
            if player.get_state()[0] != 0:
                break
            after_ul = player.snapshot()
            ubox = _detect_appearing_spu_underline(before_ul, after_ul)
            if ubox is None:
                break
            uhy = ((ubox[1] + ubox[3]) * 50.0) / max(1, after_ul.size[1])
            uw = ubox[2] - ubox[0]
            if last_uhy is not None and uhy < last_uhy - 6.0:
                if not ul_stops or uhy <= ul_stops[0][1] - 1.5:
                    ul_stops.insert(0, ([], uhy, uw))
                break
            if not ul_stops or uhy >= ul_stops[-1][1] + 1.5:
                ul_stops.append((list(ul_moves), uhy, uw))
            last_uhy = uhy

        if len(ul_stops) >= len(wanted_indices):
            ul_stops.sort(key=lambda s: s[1])
            wanted_set_ul = set(wanted_indices)
            wanted_y_order_ul = sorted(wanted_indices, key=lambda ai: (coords[ai][1], ai))
            wanted_xs = sorted(coords[w][0] for w in wanted_indices)
            col_x = wanted_xs[len(wanted_xs) // 2]
            col_rows: list[tuple[float, int | None]] = []
            for ai in sorted(range(len(active_items)), key=lambda i: (coords[i][1], i)):
                lbl_ai = str(active_items[ai].get("label") or "").strip()
                if not lbl_ai:
                    continue
                if ai not in wanted_set_ul and abs(coords[ai][0] - col_x) > 18.0:
                    continue
                if "commentary" in lbl_ai.lower():
                    next_lbls = [
                        str(nxt.get("label") or "").strip().lower()
                        for nxt in active_items[ai + 1 : ai + 3]
                    ]
                    if any(nl in ("on", "off", "on/off", "yes", "no") for nl in next_lbls):
                        continue
                iy_ai = coords[ai][1]
                if ai not in wanted_set_ul and col_rows and col_rows[-1][1] is None and abs(iy_ai - col_rows[-1][0]) <= 4.0:
                    continue
                col_rows.append((iy_ai, ai if ai in wanted_set_ul else None))

            if len(ul_stops) == len(col_rows):
                ul_map = {
                    row_wi: list(ul_stops[idx][0])
                    for idx, (_ry, row_wi) in enumerate(col_rows)
                    if row_wi is not None
                }
                if len(ul_map) == len(wanted_indices):
                    return ul_map
            elif len(ul_stops) == len(wanted_y_order_ul) and len(col_rows) <= len(wanted_y_order_ul):
                return {
                    wanted_y_order_ul[i]: list(ul_stops[i][0])
                    for i in range(len(wanted_y_order_ul))
                }
            else:
                wide_stops = [s for s in ul_stops if s[2] >= 40]
                if len(wide_stops) == len(wanted_y_order_ul):
                    return {
                        wanted_y_order_ul[i]: list(wide_stops[i][0])
                        for i in range(len(wanted_y_order_ul))
                    }

        if ul_moves:
            player.return_to_path(cur_nav_path)

    wanted_ys_span = (
        max(coords[w][1] for w in wanted_indices) - min(coords[w][1] for w in wanted_indices)
        if len(wanted_indices) >= 2
        else 0.0
    )
    if (
        not still_mode
        and use_still_diff
        and eff_layout == "horizontal"
        and wanted_ys_span <= 14.0
        and not all(w in discovered for w in wanted_indices)
    ):
        idle0 = player.snapshot()
        iw, ih = idle0.size
        if panel_roi is not None:
            ul_roi: tuple[int, int, int, int] | None = (
                max(0, panel_roi[0] - 16),
                max(0, panel_roi[1] - 8),
                min(iw, panel_roi[2] + 16),
                min(ih, panel_roi[3] + 16),
            )
        elif all_coords:
            min_y_px = max(0, int((min(c[1] for c in all_coords) - 6.0) * ih / 100.0))
            max_y_px = min(ih, int((max(c[1] for c in all_coords) + 12.0) * ih / 100.0))
            ul_roi = (0, min_y_px, iw, max_y_px) if max_y_px > min_y_px + 16 else None
        else:
            ul_roi = None
        time.sleep(0.35)
        idle1 = player.snapshot()
        idle_noise = (
            _detect_appearing_spu_underline(idle0, idle1, roi=ul_roi) is not None
            or _detect_appearing_spu_underline(idle1, idle0, roi=ul_roi) is not None
        )
        if idle_noise:
            _dbg(
                "Skipping horizontal SPU underline sweep due to animated background noise in row ROI",
                f"spu_ul_h_idle_noisy roi={ul_roi}",
            )
        else:
            hul_moves: list[int] = []
            hul_stops: list[tuple[list[int], float, int]] = []  # (moves, x_pct, width_px)
            last_uhx: float | None = None
            initial_uhx: float | None = None
            hul_limit = min(max(8, len(all_items) + 2), 18)
            for step in range(hul_limit):
                _check_cancel(cancel_event)
                before_ul = player.snapshot()
                player.navigate(NAV_RIGHT, settle_sec=0.35)
                hul_moves.append(NAV_RIGHT)
                if player.get_state()[0] != 0:
                    break
                after_ul = player.snapshot()
                ubox = _detect_appearing_spu_underline(before_ul, after_ul, roi=ul_roi)
                if ubox is None:
                    break
                uhx = ((ubox[0] + ubox[2]) * 50.0) / max(1, after_ul.size[0])
                uw = ubox[2] - ubox[0]
                if step == 0:
                    old_ubox = _detect_appearing_spu_underline(after_ul, before_ul, roi=ul_roi)
                    if old_ubox is not None:
                        old_uhx = ((old_ubox[0] + old_ubox[2]) * 50.0) / max(1, after_ul.size[0])
                        old_uw = old_ubox[2] - old_ubox[0]
                        if abs(old_uhx - uhx) >= 1.5:
                            hul_stops.append(([], old_uhx, old_uw))
                            initial_uhx = old_uhx
                _dbg(
                    f"Horizontal underline step {step}: x={uhx:.1f}% (w={uw}px)",
                    f"spu_ul_h_step step={step} uhx={uhx:.2f} uw={uw} ubox={ubox} roi={ul_roi}",
                )
                if step > 0 and initial_uhx is not None and abs(uhx - initial_uhx) <= 2.5:
                    break
                if last_uhx is not None and uhx < last_uhx - 6.0:
                    if initial_uhx is None:
                        if not hul_stops or uhx <= hul_stops[0][1] - 1.5:
                            hul_stops.insert(0, ([], uhx, uw))
                        break
                    elif any(abs(s[1] - uhx) <= 2.5 for s in hul_stops):
                        break
                if not any(abs(s[1] - uhx) <= 2.5 for s in hul_stops):
                    hul_stops.append((list(hul_moves), uhx, uw))
                last_uhx = uhx

            if len(hul_stops) >= len(wanted_indices):
                hul_stops.sort(key=lambda s: s[1])
                wanted_set_ul = set(wanted_indices)
                wanted_x_order_ul = sorted(wanted_indices, key=lambda ai: (coords[ai][0], ai))
                wanted_ys = sorted(coords[w][1] for w in wanted_indices)
                row_y = wanted_ys[len(wanted_ys) // 2]
                row_cols: list[tuple[float, int | None]] = []
                for ai in sorted(range(len(active_items)), key=lambda i: (coords[i][0], i)):
                    lbl_ai = str(active_items[ai].get("label") or "").strip()
                    if not lbl_ai:
                        continue
                    if ai not in wanted_set_ul and abs(coords[ai][1] - row_y) > 14.0:
                        continue
                    ix_ai = coords[ai][0]
                    if ai not in wanted_set_ul and row_cols and row_cols[-1][1] is None and abs(ix_ai - row_cols[-1][0]) <= 4.0:
                        continue
                    row_cols.append((ix_ai, ai if ai in wanted_set_ul else None))

                if len(hul_stops) == len(row_cols):
                    ul_map = {
                        row_wi: list(hul_stops[idx][0])
                        for idx, (_rx, row_wi) in enumerate(row_cols)
                        if row_wi is not None
                    }
                    if len(ul_map) == len(wanted_indices):
                        return _finish(ul_map, "spu_underline_horizontal")
                elif len(hul_stops) == len(wanted_x_order_ul) and len(row_cols) <= len(wanted_x_order_ul):
                    return _finish(
                        {
                            wanted_x_order_ul[i]: list(hul_stops[i][0])
                            for i in range(len(wanted_x_order_ul))
                        },
                        "spu_underline_horizontal_wanted",
                    )

            if hul_moves:
                player.return_to_path(cur_nav_path)

    allow_icon_roi = True
    allow_icon_full = True

    def _detect_accent_box(
        b_img: Image.Image,
        a_img: Image.Image,
        *,
        force_text_only: bool = False,
    ) -> tuple[int, int, int, int] | None:
        text_box = _detect_appearing_spu_text_color(b_img, a_img, roi=panel_roi)
        if text_box is not None:
            return text_box
        if panel_roi is not None:
            text_box = _detect_appearing_spu_text_color(b_img, a_img, roi=None)
            if text_box is not None:
                return text_box
        if force_text_only:
            return None
        if panel_roi is not None and allow_icon_roi:
            icon_box = _detect_appearing_spu_icon_accent(b_img, a_img, roi=panel_roi)
            if icon_box is not None:
                return icon_box
        if allow_icon_full:
            return _detect_appearing_spu_icon_accent(b_img, a_img, roi=None)
        return None

    if not still_mode and use_still_diff and not all(w in discovered for w in wanted_indices):
        idle_frames = [player.snapshot()]
        for _ in range(2):
            time.sleep(0.35)
            idle_frames.append(player.snapshot())
        idle_pairs = [
            (idle_frames[i], idle_frames[j])
            for i, j in ((0, 1), (1, 0), (1, 2), (2, 1), (0, 2), (2, 0))
        ]
        allow_icon_full = all(
            _detect_appearing_spu_icon_accent(a, b, roi=None) is None
            for a, b in idle_pairs
        )
        allow_icon_roi = (
            allow_icon_full
            if panel_roi is None
            else all(
                _detect_appearing_spu_icon_accent(a, b, roi=panel_roi) is None
                for a, b in idle_pairs
            )
        )
        _dbg(
            f"Accent detector mode: roi={'text+icon' if allow_icon_roi else 'text_only'}, full={'text+icon' if allow_icon_full else 'text_only'}",
            f"accent_mode allow_icon_roi={allow_icon_roi} allow_icon_full={allow_icon_full} roi={panel_roi}",
        )

    # Animated vertical menus with bright saturated SPU accent icons (e.g. Disney neon-yellow swirls)
    # or white-to-color text shifts (e.g. Bad Boys mint green highlights)
    if not still_mode and use_still_diff and eff_layout == "vertical" and not all(w in discovered for w in wanted_indices):
        sweep_modes = [False, True] if (allow_icon_roi or allow_icon_full) else [True]
        for mode_idx, force_text_only in enumerate(sweep_modes):
            ac_moves: list[int] = []
            # Each stop: (moves, hy_pct, hx_pct, box, clean_before_img)
            ac_stops: list[tuple[list[int], float, float, tuple[int, int, int, int], Image.Image | None]] = []
            init_hy: float | None = None
            init_hx: float | None = None
            last_ahy: float | None = None
            cycled_back = False
            entry_prefix: list[int] = []
            ac_limit = min(max(10, len(all_items) + 4), 18)

            def _detect_ac_with_fallback(
                b_img: Image.Image,
                a_img: Image.Image,
                _force_text_only: bool = force_text_only,
            ) -> tuple[int, int, int, int] | None:
                return _detect_accent_box(b_img, a_img, force_text_only=_force_text_only)

            for step in range(ac_limit):
                _check_cancel(cancel_event)
                before_ac = player.snapshot()
                player.navigate(NAV_DOWN, settle_sec=0.45)
                ac_moves.append(NAV_DOWN)
                if player.get_state()[0] != 0:
                    break
                after_ac = player.snapshot()
                new_box = _detect_ac_with_fallback(before_ac, after_ac)
                if new_box is None:
                    time.sleep(0.35)
                    after_ac = player.snapshot()
                    new_box = _detect_ac_with_fallback(before_ac, after_ac)
                if new_box is None and step == 0 and not ac_stops:
                    # Initial cursor may sit on a persistent non-list button (e.g. top-right 'M') where DOWN is a no-op.
                    prefix_candidates = [[NAV_LEFT], [NAV_RIGHT], [NAV_RIGHT, NAV_RIGHT], [NAV_UP]]
                    for pi, prefix in enumerate(prefix_candidates):
                        _check_cancel(cancel_event)
                        if pi > 0:
                            player.return_to_path(cur_nav_path)
                        left_m = False
                        for pmv in prefix:
                            player.navigate(pmv, settle_sec=0.4)
                            if player.get_state()[0] != 0:
                                left_m = True
                                break
                        if left_m:
                            _dbg(
                                f"Accent entry prefix {_fmt_nav_moves(prefix)} left menu",
                                f"accent_prefix prefix={_fmt_nav_moves(prefix)} result=left_menu",
                            )
                            continue
                        pb_img = player.snapshot()
                        player.navigate(NAV_DOWN, settle_sec=0.45)
                        if player.get_state()[0] != 0:
                            _dbg(
                                f"Accent entry prefix {_fmt_nav_moves(prefix)} + DOWN left menu",
                                f"accent_prefix prefix={_fmt_nav_moves(prefix)} result=down_left_menu",
                            )
                            continue
                        pa_img = player.snapshot()
                        pbox = _detect_ac_with_fallback(pb_img, pa_img)
                        if pbox is None:
                            time.sleep(0.35)
                            pa_img = player.snapshot()
                            pbox = _detect_ac_with_fallback(pb_img, pa_img)
                        _dbg(
                            f"Accent entry prefix {_fmt_nav_moves(prefix)} -> {'hit ' + str(pbox) if pbox else 'miss'}",
                            f"accent_prefix prefix={_fmt_nav_moves(prefix)} new_box={pbox}",
                        )
                        if pbox is not None:
                            entry_prefix = list(prefix)
                            ac_moves = [*entry_prefix, NAV_DOWN]
                            before_ac = pb_img
                            after_ac = pa_img
                            new_box = pbox
                            break
                if new_box is None:
                    _dbg(f"Accent sweep step {step} stopped (no highlight box)", f"accent_down step={step} moves={_fmt_nav_moves(ac_moves)} result=None")
                    break
                aw, ah = max(1, after_ac.size[0]), max(1, after_ac.size[1])
                if step == 0:
                    old_box = _detect_ac_with_fallback(after_ac, before_ac)
                    if old_box is not None:
                        bw, bh = max(1, before_ac.size[0]), max(1, before_ac.size[1])
                        init_hy = ((old_box[1] + old_box[3]) * 50.0) / bh
                        init_hx = ((old_box[0] + old_box[2]) * 50.0) / bw
                        ac_stops.append((list(entry_prefix), init_hy, init_hx, old_box, after_ac))
                        last_ahy = init_hy
                        _dbg(
                            f"Accent sweep initial stop at ({init_hx:.1f}%, {init_hy:.1f}%)",
                            f"accent_init moves={_fmt_nav_moves(entry_prefix)} box={old_box}",
                        )
                new_hy = ((new_box[1] + new_box[3]) * 50.0) / ah
                new_hx = ((new_box[0] + new_box[2]) * 50.0) / aw
                _dbg(
                    f"Accent DOWN step {step}: ({new_hx:.1f}%, {new_hy:.1f}%)",
                    f"accent_down step={step} moves={_fmt_nav_moves(ac_moves)} box={new_box}",
                )
                if init_hy is not None and step >= 1 and abs(new_hy - init_hy) <= 3.5 and (init_hx is None or abs(new_hx - init_hx) <= 20.0):
                    cycled_back = True
                    break
                if step >= 2 and any(abs(new_hy - s[1]) <= 3.0 and abs(new_hx - s[2]) <= 15.0 for s in ac_stops):
                    cycled_back = True
                    break
                if init_hy is None and last_ahy is not None and new_hy < last_ahy - 6.0:
                    if not ac_stops or new_hy <= ac_stops[0][1] - 1.5:
                        ac_stops.insert(0, (list(entry_prefix), new_hy, new_hx, new_box, before_ac))
                    cycled_back = True
                    break
                if all(abs(new_hy - s[1]) > 3.0 or abs(new_hx - s[2]) > 20.0 for s in ac_stops):
                    ac_stops.append((list(ac_moves), new_hy, new_hx, new_box, before_ac))
                last_ahy = new_hy

            ac_map: dict[int, list[int]] = {}
            if len(ac_stops) >= 2:
                wanted_col_x = sorted(coords[w][0] for w in wanted_indices)[len(wanted_indices) // 2]
                col_stops = [s for s in ac_stops if abs(s[2] - wanted_col_x) <= 30.0]
                match_stops = col_stops if col_stops else ac_stops
                for wi in wanted_indices:
                    wx, wy = coords[wi]
                    best_stop = min(
                        match_stops,
                        key=lambda s: abs(s[1] - wy) + abs(s[2] - wx) * 0.5 + len(s[0]) * 0.05,
                    )
                    if abs(best_stop[1] - wy) <= 9.0 and abs(best_stop[2] - wx) <= 22.0:
                        ac_map[wi] = list(best_stop[0])
                    elif col_stops is not ac_stops:
                        alt_hits = [s for s in ac_stops if abs(s[1] - wy) <= 9.0 and abs(s[2] - wx) <= 22.0]
                        if alt_hits:
                            ac_map[wi] = list(min(alt_hits, key=lambda s: abs(s[1] - wy) + abs(s[2] - wx))[0])

                col_wanted = [w for w in wanted_indices if abs(coords[w][0] - wanted_col_x) <= 18.0]
                root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
                known_labels = [str(it.get("label") or "").strip() for it in all_items if str(it.get("label") or "").strip()]
                stop_reads: dict[int, tuple[str, str] | None] = {}
                drifted_known_stop = False
                rec_start_len = len(recovered_items) if recovered_items is not None else 0

                # Recover any swept button missed by AI (e.g. >7% vertically from all known AI items)
                if (ac_map or force_text_only) and read_missed_stop is not None and recovered_items is not None:
                    for si, stop_rec in enumerate(match_stops):
                        s_moves, s_hy, s_hx, s_box, s_clean = stop_rec
                        if s_clean is None or not all(abs(s_hy - ac_pt[1]) > 7.0 for ac_pt in all_coords):
                            continue
                        info = read_missed_stop(s_clean, s_box, known_labels)
                        stop_reads[si] = info
                        _dbg(
                            f"Accent missed-stop check at y={s_hy:.1f}% -> {info[0] if info else None}",
                            f"accent_missed_stop stop={si} y={s_hy:.1f} x={s_hx:.1f} box={s_box} result={info}",
                        )
                        if not info:
                            continue
                        rec_lbl, rec_kind = info
                        rec_low = rec_lbl.strip().lower()
                        if _match_candidate_label(rec_lbl, known_labels) is not None:
                            drifted_known_stop = True
                            continue
                        if (
                            not rec_low
                            or _SKIP_LABEL_RE.match(rec_lbl)
                            or _DISCLAIMER_LABEL_RE.search(rec_lbl)
                            or (bool(cur_nav_path) and (rec_low in root_labels or (rec_low in ("play", "play movie") and root_has_play)))
                        ):
                            continue
                        recovered_items.append(
                            {
                                "label": rec_lbl.strip(),
                                "kind": rec_kind or ("submenu_extras" if _SUBMENU_CATEGORY_LABEL_RE.search(rec_lbl) else "extra_clip"),
                                "is_persistent_nav": False,
                                "x": round(s_hx, 1),
                                "y": round(s_hy, 1),
                                "moves": list(s_moves),
                            }
                        )
                        known_labels.append(rec_lbl.strip())

                has_move_collision = len({tuple(v) for v in ac_map.values()}) < len(ac_map)
                has_unmatched_col = any(w not in ac_map for w in col_wanted)
                if (ac_map or force_text_only) and read_missed_stop is not None and (has_move_collision or has_unmatched_col or drifted_known_stop):
                    orig_known_labels = [str(it.get("label") or "").strip() for it in all_items if str(it.get("label") or "").strip()]
                    rebuilt_map: dict[int, list[int]] = {}
                    rebuilt_recovered: list[dict[str, Any]] = []
                    seen_rec_low: set[str] = set()
                    for si, (s_moves, s_hy, s_hx, s_box, s_clean) in enumerate(match_stops):
                        if si not in stop_reads and s_clean is not None:
                            stop_reads[si] = read_missed_stop(s_clean, s_box, orig_known_labels)
                        info = stop_reads.get(si)
                        if not info:
                            continue
                        rec_lbl, rec_kind = info
                        rec_lbl = rec_lbl.strip()
                        rec_low = rec_lbl.lower()
                        if not rec_low:
                            continue
                        matched_active = _match_candidate_label(rec_lbl, active_labels)
                        if matched_active is not None:
                            assigned_wi = next(
                                (
                                    wi for wi in wanted_indices
                                    if active_labels[wi].lower() == matched_active.lower() and wi not in rebuilt_map
                                ),
                                None,
                            )
                            if assigned_wi is not None:
                                rebuilt_map[assigned_wi] = list(s_moves)
                            continue
                        if (
                            _SKIP_LABEL_RE.match(rec_lbl)
                            or _DISCLAIMER_LABEL_RE.search(rec_lbl)
                            or (bool(cur_nav_path) and (rec_low in root_labels or (rec_low in ("play", "play movie") and root_has_play)))
                            or _match_candidate_label(rec_lbl, orig_known_labels) is not None
                        ):
                            continue
                        if recovered_items is not None and rec_low not in seen_rec_low:
                            seen_rec_low.add(rec_low)
                            rebuilt_recovered.append(
                                {
                                    "label": rec_lbl,
                                    "kind": rec_kind or ("submenu_extras" if _SUBMENU_CATEGORY_LABEL_RE.search(rec_lbl) else "extra_clip"),
                                    "is_persistent_nav": False,
                                    "x": round(s_hx, 1),
                                    "y": round(s_hy, 1),
                                    "moves": list(s_moves),
                                }
                            )
                    if rebuilt_map:
                        ac_map = rebuilt_map
                        if recovered_items is not None:
                            recovered_items[rec_start_len:] = rebuilt_recovered
                        _dbg(
                            f"Rebuilt accent sweep map from button crops ({len(ac_map)}/{len(wanted_indices)})",
                            f"accent_crop_rebuild map={len(ac_map)} recovered={len(rebuilt_recovered)}",
                        )

                unmapped_wanted = [w for w in wanted_indices if w not in ac_map]
                unmapped_other_col = any(
                    abs(coords[w][0] - wanted_col_x) > 18.0
                    for w in unmapped_wanted
                )
                max_stop_y = max(s[1] for s in match_stops)
                all_col_mapped = len(col_wanted) >= 3 and all(w in ac_map for w in col_wanted)
                only_below_outlier = (
                    bool(unmapped_wanted)
                    and all(
                        abs(coords[w][0] - wanted_col_x) > 18.0
                        and coords[w][1] > max_stop_y + 8.0
                        and not _NEXT_PAGE_LABEL_RE.match(active_labels[w])
                        for w in unmapped_wanted
                    )
                )
                if (
                    len(ac_map) == len(wanted_indices)
                    or (cycled_back and ac_map and not unmapped_other_col)
                    or (all_col_mapped and only_below_outlier)
                ):
                    return _finish(ac_map, "accent_down_sweep")
                for k, v in ac_map.items():
                    discovered.setdefault(k, v)

            if not ac_map and mode_idx + 1 < len(sweep_modes):
                if ac_moves or entry_prefix:
                    player.return_to_path(cur_nav_path)
                _dbg(
                    "Accent sweep matched 0 wanted items with icon pass; retrying text_only",
                    "accent_retry mode=text_only",
                )
                continue

            if ac_moves or entry_prefix:
                player.return_to_path(cur_nav_path)
            break

    if all(w in discovered for w in wanted_indices):
        return {w: discovered[w] for w in wanted_indices}

    cur_idx: int | None = None
    if 0 in discovered and discovered[0] == []:
        cur_idx = 0
    else:
        for k, pth in discovered.items():
            if pth == []:
                cur_idx = k
                break
    init_probe_moves: list[int] = []
    accent_mode = False
    if cur_idx is None:
        if not still_mode and use_still_diff and not discovered:
            probe_act = NAV_RIGHT if eff_layout == "horizontal" else NAV_DOWN
            b_pr = player.snapshot()
            player.navigate(probe_act, settle_sec=0.45)
            if player.get_state()[0] == 0:
                a_pr = player.snapshot()
                old_ab = _detect_accent_box(a_pr, b_pr)
                new_ab = _detect_accent_box(b_pr, a_pr)
                if old_ab is None and new_ab is None:
                    time.sleep(0.35)
                    a_pr = player.snapshot()
                    old_ab = _detect_accent_box(a_pr, b_pr)
                    new_ab = _detect_accent_box(b_pr, a_pr)
                if old_ab is not None or new_ab is not None:
                    accent_mode = True
                if old_ab is not None:
                    _old_raw, old_act, old_aidx = _match_point_to_item(
                        old_ab, b_pr.size, all_items, all_coords, active_by_raw
                    )
                    if old_act and old_aidx is not None:
                        discovered[old_aidx] = []
                if new_ab is not None:
                    _new_raw, new_act, new_aidx = _match_point_to_item(
                        new_ab, a_pr.size, all_items, all_coords, active_by_raw
                    )
                    if new_act and new_aidx is not None:
                        cur_idx = new_aidx
                        init_probe_moves = [probe_act]
                        discovered[new_aidx] = [probe_act]
            if cur_idx is None:
                player.return_to_path(cur_nav_path)
        if cur_idx is None:
            cur_idx, _ = _identify_current_idx_ai()
        if cur_idx is None and not still_mode and not discovered:
            primary_act = NAV_RIGHT if eff_layout == "horizontal" else NAV_DOWN
            probe_moves: list[int] = []
            left_menu = False
            for _ in range(4):
                _check_cancel(cancel_event)
                player.navigate(primary_act, settle_sec=0.35)
                if player.get_state()[0] != 0:
                    left_menu = True
                    break
                probe_moves.append(primary_act)
                probe_idx, _ = _identify_current_idx_ai()
                if probe_idx is not None:
                    cur_idx = probe_idx
                    init_probe_moves = list(probe_moves)
                    discovered[cur_idx] = list(init_probe_moves)
                    break
            if cur_idx is None and (probe_moves or left_menu):
                player.return_to_path(cur_nav_path)
        if cur_idx is None and 0 <= hl_idx < len(active_items) and not still_mode:
            cur_idx = hl_idx
        if cur_idx is not None and cur_idx not in discovered:
            discovered[cur_idx] = list(init_probe_moves)

    if len(wanted_indices) == 1 and cur_idx == wanted_indices[0]:
        return discovered

    cur_moves: list[int] = list(init_probe_moves)
    dead_moves: dict[int, set[int]] = {}
    anchor_idx = cur_idx
    anchor_moves: list[int] = list(init_probe_moves)
    max_steps = max(14, len(active_items) * 4)
    steps_used = 0
    bfs_restores = 0
    max_bfs_restores = 3 if len(cur_nav_path) >= 4 else 6
    bfs_deadline = time.monotonic() + ((40.0 if len(cur_nav_path) >= 4 else 75.0) if discovered else 75.0)
    wanted_set = set(wanted_indices)
    consec_same_roi_landed = 0
    last_roi_landed: int | None = None

    def _restore_anchor() -> bool:
        nonlocal cur_idx, cur_moves, prev_hl_box, bfs_restores
        if bfs_restores >= max_bfs_restores or time.monotonic() >= bfs_deadline:
            return False
        bfs_restores += 1
        _dbg(
            f"BFS restoring anchor #{anchor_idx} via {_fmt_nav_moves(anchor_moves)}",
            f"bfs_restore={bfs_restores}/{max_bfs_restores} anchor={anchor_idx} moves={_fmt_nav_moves(anchor_moves)}",
        )
        player.return_to_path([*cur_nav_path, *anchor_moves])
        cur_idx = anchor_idx
        cur_moves = list(anchor_moves)
        prev_hl_box = None
        return True

    while any(w not in discovered for w in wanted_indices) and steps_used < max_steps and time.monotonic() < bfs_deadline:
        _check_cancel(cancel_event)
        remaining = [w for w in wanted_indices if w not in discovered]

        if cur_idx is None:
            usable_anchors = [k for k in discovered if len(dead_moves.get(k, set())) < 4]
            if not usable_anchors:
                break
            target = remaining[0]
            best_a = min(
                usable_anchors,
                key=lambda k: abs(coords[target][0] - coords[k][0]) + abs(coords[target][1] - coords[k][1]),
            )
            anchor_idx = best_a
            anchor_moves = list(discovered[best_a])
            if not _restore_anchor():
                break
            continue

        target = min(
            remaining,
            key=lambda w: abs(coords[w][0] - coords[cur_idx][0]) + abs(coords[w][1] - coords[cur_idx][1]),
        )
        if len(cur_moves) >= 3:
            cur_dist = abs(coords[target][0] - coords[cur_idx][0]) + abs(coords[target][1] - coords[cur_idx][1])
            shorter_anchors = [
                k for k in discovered
                if k != cur_idx
                and len(dead_moves.get(k, set())) < 4
                and len(discovered[k]) < len(cur_moves)
                and (abs(coords[target][0] - coords[k][0]) + abs(coords[target][1] - coords[k][1])) <= cur_dist - 10.0
            ]
            if shorter_anchors:
                best_a = min(
                    shorter_anchors,
                    key=lambda k: (
                        len(discovered[k]),
                        abs(coords[target][0] - coords[k][0]) + abs(coords[target][1] - coords[k][1]),
                    ),
                )
                anchor_idx = best_a
                anchor_moves = list(discovered[best_a])
                if not _restore_anchor():
                    break
                continue
        dirs = [
            d for d in _ordered_dirs_toward(coords[cur_idx], coords[target], layout)
            if d not in dead_moves.get(cur_idx, set())
        ]
        if not dirs:
            usable_anchors = [k for k in discovered if len(dead_moves.get(k, set())) < 4]
            if not usable_anchors:
                break
            best_a = min(
                usable_anchors,
                key=lambda k: abs(coords[target][0] - coords[k][0]) + abs(coords[target][1] - coords[k][1]),
            )
            anchor_idx = best_a
            anchor_moves = list(discovered[best_a])
            if not _restore_anchor():
                break
            continue

        act = dirs[0]
        dead_moves.setdefault(cur_idx, set()).add(act)
        steps_used += 1
        prev_idx = cur_idx
        before_step_img = player.snapshot() if (still_mode or use_still_diff) else None
        player.navigate(act, settle_sec=0.35 if still_mode else 0.45)

        st_t, _, _, _ = player.get_state()
        if st_t != 0:
            if not _restore_anchor():
                break
            continue

        landed_idx: int | None = None
        landed_lbl: str | None = None
        if still_mode and before_step_img is not None:
            after_step_img = player.snapshot()
            kind_mv, new_box, _old_box = _locate_new_highlight_box(
                before_step_img, after_step_img, prev_hl_box=prev_hl_box, roi=panel_roi, ignore_mask=bg_ignore_mask
            )
            if kind_mv == "noop":
                continue
            if kind_mv == "moved" and new_box is not None:
                prev_hl_box = new_box
                raw_m, is_act, aidx_m = _match_point_to_item(
                    new_box, after_step_img.size, all_items, all_coords, active_by_raw
                )
                if raw_m is not None:
                    landed_lbl = str(all_items[raw_m].get("label") or "").strip()
                    landed_idx = aidx_m if is_act else None
                if panel_roi is not None and bg_ignore_mask is None:
                    touches_roi_corner = (
                        (new_box[0] <= panel_roi[0] + 2 or new_box[2] >= panel_roi[2] - 2)
                        and (new_box[1] <= panel_roi[1] + 2 or new_box[3] >= panel_roi[3] - 2)
                    )
                    if landed_idx is not None and landed_idx in discovered and landed_idx != prev_idx:
                        if landed_idx == last_roi_landed:
                            consec_same_roi_landed += 1
                        else:
                            last_roi_landed = landed_idx
                            consec_same_roi_landed = 1
                    else:
                        last_roi_landed = None
                        consec_same_roi_landed = 0
                    if touches_roi_corner or consec_same_roi_landed >= 2:
                        ai_idx, ai_lbl = _identify_current_idx_ai(after_step_img)
                        if ai_idx is not None and ai_idx != landed_idx:
                            _dbg(
                                "BFS still-ROI diff disagreed with AI; switching to AI verification",
                                f"bfs_roi_noise_fallback box={new_box} diff_idx={landed_idx} ai_idx={ai_idx} ai_lbl={ai_lbl!r}",
                            )
                            landed_idx, landed_lbl = ai_idx, ai_lbl
                            still_mode = False
                            prev_hl_box = None
                            consec_same_roi_landed = 0
                            last_roi_landed = None
            elif kind_mv == "motion":
                if panel_roi is None and _is_still_menu(player, wait_sec=0.25):
                    recovered_bfs = False
                    if prev_hl_box is not None and act in (NAV_UP, NAV_DOWN):
                        aw_s, ah_s = after_step_img.size
                        col_roi = (
                            max(0, prev_hl_box[0] - 90),
                            0,
                            min(aw_s, prev_hl_box[2] + 90),
                            ah_s,
                        )
                        r_kind, rbox, _rob = _locate_new_highlight_box(
                            before_step_img,
                            after_step_img,
                            prev_hl_box=prev_hl_box,
                            roi=col_roi,
                            ignore_mask=bg_ignore_mask,
                        )
                        if r_kind == "moved" and rbox is not None:
                            prev_hl_box = rbox
                            raw_m, is_act, aidx_m = _match_point_to_item(
                                rbox, after_step_img.size, all_items, all_coords, active_by_raw
                            )
                            if raw_m is not None:
                                landed_lbl = str(all_items[raw_m].get("label") or "").strip()
                                landed_idx = aidx_m if is_act else None
                            recovered_bfs = True
                    if not recovered_bfs:
                        landed_idx, landed_lbl = _identify_current_idx_ai(after_step_img)
                else:
                    still_mode = False
                    landed_idx, landed_lbl = _identify_current_idx_ai(after_step_img)
        elif not still_mode and use_still_diff and before_step_img is not None:
            after_step_img = player.snapshot()
            ab = _detect_accent_box(before_step_img, after_step_img)
            if ab is None:
                time.sleep(0.35)
                after_step_img = player.snapshot()
                ab = _detect_accent_box(before_step_img, after_step_img)
            if ab is not None:
                raw_m, is_act, aidx_m = _match_point_to_item(
                    ab, after_step_img.size, all_items, all_coords, active_by_raw
                )
                if raw_m is not None:
                    landed_lbl = str(all_items[raw_m].get("label") or "").strip()
                    landed_idx = aidx_m if is_act else None
                else:
                    landed_idx, landed_lbl = _identify_current_idx_ai(after_step_img)
            else:
                if accent_mode:
                    old_ab = _detect_accent_box(after_step_img, before_step_img)
                    if old_ab is None:
                        continue
                landed_idx, landed_lbl = _identify_current_idx_ai(after_step_img)
        else:
            landed_idx, landed_lbl = _identify_current_idx_ai()

        if landed_idx is None:
            if landed_lbl and landed_lbl.lower() not in active_low:
                opp = _opposite_nav(act)
                if opp is not None:
                    before_opp = player.snapshot() if (still_mode or use_still_diff) else None
                    player.navigate(opp, settle_sec=0.3 if still_mode else 0.45)
                    if still_mode and before_opp is not None:
                        _, chk_box, _ = _locate_new_highlight_box(
                            before_opp, player.snapshot(), prev_hl_box=prev_hl_box, roi=panel_roi, ignore_mask=bg_ignore_mask
                        )
                        if chk_box is not None:
                            _, chk_act, chk_idx = _match_point_to_item(
                                chk_box, before_opp.size, all_items, all_coords, active_by_raw
                            )
                            if chk_act and chk_idx == prev_idx:
                                prev_hl_box = chk_box
                                cur_idx = prev_idx
                                continue
                    elif not still_mode and use_still_diff and before_opp is not None:
                        after_opp = player.snapshot()
                        opp_ab = _detect_accent_box(before_opp, after_opp)
                        if opp_ab is not None:
                            _, chk_act, chk_idx = _match_point_to_item(
                                opp_ab, after_opp.size, all_items, all_coords, active_by_raw
                            )
                            if chk_act and chk_idx == prev_idx:
                                cur_idx = prev_idx
                                continue
                        else:
                            chk_idx, _ = _identify_current_idx_ai(after_opp)
                            if chk_idx == prev_idx:
                                cur_idx = prev_idx
                                continue
                    else:
                        chk_idx, _ = _identify_current_idx_ai()
                        if chk_idx == prev_idx:
                            cur_idx = prev_idx
                            continue
            if not _restore_anchor():
                break
            continue

        if landed_idx == prev_idx:
            if not still_mode and landed_lbl:
                px_c, py_c = coords[prev_idx]
                dup_candidates: list[tuple[float, int]] = []
                for alt_i, al in enumerate(active_labels):
                    if alt_i == prev_idx or al.lower() != landed_lbl.lower():
                        continue
                    ax_c, ay_c = coords[alt_i]
                    if act == NAV_DOWN and ay_c <= py_c:
                        continue
                    if act == NAV_UP and ay_c >= py_c:
                        continue
                    if act == NAV_RIGHT and ax_c <= px_c:
                        continue
                    if act == NAV_LEFT and ax_c >= px_c:
                        continue
                    dist_c = abs(ax_c - px_c) + abs(ay_c - py_c)
                    dup_candidates.append((dist_c, alt_i))
                if dup_candidates:
                    dup_candidates.sort(key=lambda t: t[0])
                    landed_idx = dup_candidates[0][1]
                else:
                    continue
            else:
                continue

        if landed_idx in discovered and len(discovered[landed_idx]) <= len(cur_moves) + 1:
            cur_moves = list(discovered[landed_idx])
        else:
            cur_moves.append(act)
            if (
                (landed_idx not in discovered or len(cur_moves) < len(discovered[landed_idx]))
                and not any(k != landed_idx and v == cur_moves for k, v in discovered.items())
            ):
                if landed_idx in discovered:
                    dead_moves.pop(landed_idx, None)
                discovered[landed_idx] = list(cur_moves)
        cur_idx = landed_idx
        if landed_idx in discovered and (landed_idx in wanted_set or len(dead_moves.get(landed_idx, set())) < 4):
            anchor_idx = landed_idx
            anchor_moves = list(discovered[landed_idx])
        _dbg(
            f"BFS step {steps_used}: {_NAV_NAMES.get(act)} from #{prev_idx} -> #{landed_idx} ({landed_lbl or '?'})",
            f"bfs_step={steps_used} act={_NAV_NAMES.get(act)} prev={prev_idx} landed={landed_idx} label={landed_lbl!r} cur_moves={_fmt_nav_moves(cur_moves)}",
        )

    return _finish({w: discovered[w] for w in wanted_indices if w in discovered}, "bfs")


_FUZZY_SUBMENU_STRIP_TOKENS = frozenset(
    {
        "mainmenu",
        "playmovie",
        "play",
        "specialfeatures",
        "bonusfeatures",
        "on",
        "off",
        "onoff",
        "more",
        "next",
        "nextpage",
        "back",
        "return",
        "previews",
    }
)


def _is_fuzzy_duplicate_submenu(
    menu_title: str,
    raw_item_sig: tuple[str, ...],
    visited_menu_item_sigs: set[tuple[str, tuple[str, ...]]],
) -> bool:
    """Detect repeated submenus (e.g. Commentary ON/OFF PGC toggles) despite minor OCR/AI spelling drift."""
    cur_t = re.sub(r"[^a-z0-9]+", "", (menu_title or "").lower())
    if not cur_t or len(raw_item_sig) < 4:
        return False
    cur_content = [tok for tok in raw_item_sig if tok and tok not in _FUZZY_SUBMENU_STRIP_TOKENS]
    if len(cur_content) < 3:
        return False
    for prev_title, prev_sig in visited_menu_item_sigs:
        if re.sub(r"[^a-z0-9]+", "", (prev_title or "").lower()) != cur_t:
            continue
        prev_content = [tok for tok in prev_sig if tok and tok not in _FUZZY_SUBMENU_STRIP_TOKENS]
        if len(prev_content) < 3:
            continue
        used_prev: set[int] = set()
        matched = 0
        for tok in cur_content:
            best_j = -1
            best_r = 0.0
            for j, ptok in enumerate(prev_content):
                if j in used_prev:
                    continue
                r = 1.0 if tok == ptok else difflib.SequenceMatcher(None, tok, ptok).ratio()
                if r > best_r:
                    best_r = r
                    best_j = j
            if best_j >= 0 and best_r >= 0.72:
                used_prev.add(best_j)
                matched += 1
        if matched / max(len(cur_content), len(prev_content)) >= 0.65:
            return True
    return False


def crawl_dvd_menus(
    drive_root: str,
    vlc_path: str = r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    max_screens: int = 35,
    max_depth: int = 5,
    log_cb: LogCallback | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    player_factory: Callable[[], DvdPlayerProtocol] | None = None,
    ai_analyzer: Callable[[Image.Image, str], dict[str, Any]] | None = None,
    highlight_identifier: Callable[[Image.Image, list[str]], str | None] | None = None,
    cancel_event: threading.Event | None = None,
    makemkvcon_path: str = r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
    disc_type: str = "",
) -> tuple[list[DvdMenuEntry], list[dict[str, Any]]]:
    """Headlessly open a DVD or Blu-ray via libvlc, read menus with OCR + AI, and record playable items."""
    _check_cancel(cancel_event)
    if player_factory is None:
        from mkvautomation.bluray import crawl_bluray_menus_subprocess, is_bluray_root

        if (disc_type or "").strip().lower() in ("blu-ray", "bluray", "bd") or is_bluray_root(drive_root):
            return crawl_bluray_menus_subprocess(
                drive_root=drive_root,
                vlc_path=vlc_path,
                makemkvcon_path=makemkvcon_path,
                provider=provider,
                ollama_base_url=ollama_base_url,
                ollama_model=ollama_model,
                ollama_api_key=ollama_api_key,
                gemini_api_key=gemini_api_key,
                gemini_model=gemini_model,
                max_screens=max_screens,
                max_depth=max_depth,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
    if log_cb:
        log_cb(
            f"Opening DVD menus headlessly via libvlc for '{drive_root}'...",
            f"crawl_dvd_menus drive={drive_root} provider={provider} max_screens={max_screens} max_depth={max_depth}",
            "info",
            "disc_menu",
        )
    if progress_cb:
        progress_cb({"pct": 5.0, "message": "Opening DVD menus headlessly (VLC)...", "entries_found": 0})

    cur_ocr_lines: list[dict[str, Any]] = []

    def _default_analyzer(img: Image.Image, mpath: str) -> dict[str, Any]:
        nonlocal cur_ocr_lines
        ocr_lines = ocr_menu_screen(img, cancel_event=cancel_event, try_rotated=True)
        cur_ocr_lines = ocr_lines
        if log_cb:
            preview = [f"{ln['text']}@({ln['x']:.0f},{ln['y']:.0f})" for ln in ocr_lines[:15]]
            log_cb(
                f"OCR detected {len(ocr_lines)} text line(s) on '{mpath}'.",
                f"ocr={preview}",
                "info",
                "disc_menu",
            )
        return analyze_menu_screen_with_ai(
            img,
            menu_path=mpath,
            provider=provider,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            ollama_api_key=ollama_api_key,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            log_cb=log_cb,
            ocr_lines=ocr_lines,
            cancel_event=cancel_event,
        )

    def _default_highlight_identifier(img: Image.Image, candidates: list[str]) -> str | None:
        return identify_highlighted_item_with_ai(
            img,
            candidate_labels=candidates,
            provider=provider,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            ollama_api_key=ollama_api_key,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            log_cb=log_cb,
            ocr_lines=cur_ocr_lines or None,
            cancel_event=cancel_event,
        )

    cur_is_root_menu = False

    def _default_missed_stop_reader(
        clean_img: Image.Image,
        box: tuple[int, int, int, int],
        existing: list[str],
    ) -> tuple[str, str] | None:
        return read_menu_button_crop_with_ai(
            clean_img,
            box,
            ocr_lines=cur_ocr_lines or None,
            existing_labels=existing,
            provider=provider,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            ollama_api_key=ollama_api_key,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            log_cb=log_cb,
            is_root_menu=cur_is_root_menu,
            cancel_event=cancel_event,
        )

    def _default_hover_banner_reader(
        banner_img: Image.Image,
        box: tuple[int, int, int, int],
    ) -> tuple[str, str] | None:
        return read_menu_button_crop_with_ai(
            banner_img,
            box,
            ocr_lines=None,
            existing_labels=None,
            provider=provider,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            ollama_api_key=ollama_api_key,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            log_cb=log_cb,
            is_root_menu=cur_is_root_menu,
            cancel_event=cancel_event,
            crop_pad_x=50,
            crop_pad_y=20,
        )

    analyzer = ai_analyzer or _default_analyzer
    use_smart_discovery = (ai_analyzer is None) or (highlight_identifier is not None)
    hl_fn = highlight_identifier or _default_highlight_identifier
    missed_reader_fn = _default_missed_stop_reader if (ai_analyzer is None and highlight_identifier is None) else None
    hover_reader_fn = _default_hover_banner_reader if (ai_analyzer is None and highlight_identifier is None) else None

    def _default_player() -> HeadlessDvdPlayer:
        p = HeadlessDvdPlayer(vlc_path=vlc_path, cancel_event=cancel_event, log_cb=log_cb)
        p.open(drive_root)
        return p

    entries: list[DvdMenuEntry] = []
    screens: list[dict[str, Any]] = []
    seen_entry_keys: set[tuple[int, int, int, str]] = set()
    visited_sigs: set[str] = set()
    visited_menu_keys: set[tuple[str, int]] = set()
    visited_menu_item_sigs: set[tuple[str, tuple[str, ...]]] = set()
    root_labels: set[str] = set()
    crawled_menu_count = 0
    crawl_started_t = time.monotonic()
    last_progress_t = crawl_started_t
    budget_stop_reason = ""
    max_duration_sec = 1200.0
    max_stall_sec = 180.0

    def _budget_exceeded() -> bool:
        nonlocal budget_stop_reason
        if budget_stop_reason:
            return True
        now = time.monotonic()
        if (now - crawl_started_t) >= max_duration_sec:
            budget_stop_reason = f"maximum menu crawl time ({int(max_duration_sec)}s)"
        elif crawled_menu_count > 0 and (now - last_progress_t) >= max_stall_sec:
            budget_stop_reason = f"{int(max_stall_sec)}s with no new menu items or screens"
        if budget_stop_reason and log_cb:
            log_cb(
                f"Stopping DVD menu crawl after reaching {budget_stop_reason}; keeping {len(entries)} item(s) found so far.",
                f"reason={budget_stop_reason!r} screens={crawled_menu_count} entries={len(entries)}",
                "warn",
                "disc_menu",
            )
        return bool(budget_stop_reason)

    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    player_ctx = player_factory() if player_factory else _default_player()

    with player_ctx as player:  # type: ignore[attr-defined]
        wait_supports_long = False
        if hasattr(player, "wait_after_activate"):
            try:
                wait_supports_long = "expect_long_video" in inspect.signature(player.wait_after_activate).parameters
            except (TypeError, ValueError):
                wait_supports_long = False

        seen_screen_videos_global: set[tuple[int, int, int]] = set()

        def _record_video_entry(
            *,
            label: str,
            full_breadcrumb: str,
            kind: str,
            nt: int,
            nc: int,
            nlen: int,
            best_img: Image.Image | None,
            fallback_img: Image.Image,
            menu_thumb_id: str,
            suggested_plex: str | None = None,
            screen_videos_seen: set[tuple[int, int, int]] | None = None,
        ) -> bool:
            nonlocal last_progress_t
            dur_sec = round(nlen / 1000.0, 1)
            dur_str = format_duration(dur_sec)
            screen_vid_key = (nt, nc, int(round(dur_sec)))
            dedupe_key = (nt, nc, int(round(dur_sec)), label.lower())
            if (screen_videos_seen is not None and screen_vid_key in screen_videos_seen) or dedupe_key in seen_entry_keys:
                if log_cb:
                    log_cb(
                        f"Skipped duplicate video entry '{label}' (VLC Title {nt}, {dur_str})",
                        f"dedupe_skip label={label!r} key={dedupe_key} screen_dup={bool(screen_videos_seen is not None and screen_vid_key in screen_videos_seen)}",
                        "debug",
                        "disc_menu",
                    )
                return False
            if screen_videos_seen is not None:
                screen_videos_seen.add(screen_vid_key)
            seen_screen_videos_global.add(screen_vid_key)
            seen_entry_keys.add(dedupe_key)
            last_progress_t = time.monotonic()
            folder = (
                ""
                if kind == "play_main"
                else normalize_extra_folder(kind, label, suggested_plex, menu_path=full_breadcrumb)
            )
            chosen_img = best_img if (best_img is not None and not _is_mostly_black(best_img)) else fallback_img
            vid_thumb_id = _save_thumb(chosen_img, prefix="menu_vid_")
            entry = DvdMenuEntry(
                label=label,
                menu_path=full_breadcrumb,
                kind=kind,
                suggested_folder=folder,
                vlc_title=nt,
                vlc_chapter=nc,
                duration_sec=dur_sec,
                duration_str=dur_str,
                menu_thumb=menu_thumb_id or None,
                video_thumb=vid_thumb_id or menu_thumb_id or None,
            )
            entries.append(entry)
            screens.append(
                {
                    "thumb_id": vid_thumb_id or menu_thumb_id,
                    "menu_title": label,
                    "menu_type": "video",
                    "menu_path": full_breadcrumb,
                    "item_count": 0,
                    "is_video": True,
                    "duration_sec": dur_sec,
                    "duration_str": dur_str,
                    "vlc_title": nt,
                    "kind": kind,
                    "suggested_folder": folder,
                    "matched_makemkv_title_id": None,
                    "matched_filename": "",
                }
            )
            if log_cb:
                log_cb(
                    f"Menu item '{label}' -> VLC Title {nt} ({dur_str})",
                    f"path={full_breadcrumb!r} kind={kind} folder={folder!r}",
                    "info",
                    "disc_menu",
                )
            if progress_cb:
                progress_cb(
                    {
                        "pct": min(95.0, 15.0 + len(entries) * 6.0),
                        "message": f"Mapped '{label}' ({dur_str})...",
                        "entries_found": len(entries),
                    }
                )
            return True

        def _crawl_screen(
            cur_nav_path: list[int],
            cur_path: str,
            depth: int,
            already_at_screen: bool = False,
            gate_hops: int = 0,
        ) -> None:
            nonlocal crawled_menu_count, cur_ocr_lines, last_progress_t, cur_is_root_menu
            if crawled_menu_count >= max_screens or depth > max_depth or _budget_exceeded():
                return
            _check_cancel(cancel_event)
            if cur_nav_path and not already_at_screen:
                player.return_to_path(cur_nav_path)

            cur_t, _cur_c, cur_len, cur_tm = player.get_state()
            if cur_t != 0:
                # Direct-to-movie disc with no opening menu structure
                if depth == 0 and not cur_nav_path and cur_t >= 1 and cur_len > 0:
                    snap_img = player.snapshot()
                    if (
                        _is_mostly_black(snap_img)
                        and cur_len >= 6000
                        and getattr(player, "_mp", None)
                        and getattr(player, "_vlc", None)
                    ):
                        seek_ms = min(8000, max(2000, cur_len // 5))
                        player._vlc.libvlc_media_player_set_time(player._mp, seek_ms)  # type: ignore[attr-defined]
                        time.sleep(0.7)
                        snap_img = player.snapshot()
                    if log_cb:
                        log_cb(
                            f"Disc opened straight to movie playback (VLC Title {cur_t}, {format_duration(cur_len / 1000.0)}).",
                            f"direct_to_movie title={cur_t} chapter={_cur_c} len_ms={cur_len}",
                            "info",
                            "disc_menu",
                        )
                    _record_video_entry(
                        label="Play Movie",
                        full_breadcrumb="Play Movie",
                        kind="play_main",
                        nt=cur_t,
                        nc=_cur_c,
                        nlen=cur_len,
                        best_img=snap_img,
                        fallback_img=snap_img,
                        menu_thumb_id="",
                    )
                return

            img = player.snapshot()
            sig = frame_signature(img)
            is_blank_screen = _is_blank_or_dark_frame(img)
            if not is_blank_screen and sig in visited_sigs:
                if log_cb:
                    log_cb(
                        f"Skipping already-visited menu frame at '{cur_path or 'Main Menu'}'",
                        f"skip_visited_sig path={cur_path!r} sig={sig} state=({cur_t},{_cur_c},{cur_len},{cur_tm})",
                        "debug",
                        "disc_menu",
                    )
                return
            if not is_blank_screen:
                visited_sigs.add(sig)

            thumb_id = _save_thumb(img, prefix="menu_")

            if progress_cb:
                progress_cb(
                    {
                        "pct": min(90.0, 10.0 + crawled_menu_count * 12.0),
                        "message": f"Reading menu screen '{cur_path or 'Main Menu'}' with OCR + AI...",
                        "entries_found": len(entries),
                    }
                )

            cur_ocr_lines = []
            if hasattr(player, "set_pause"):
                player.set_pause(True)
            try:
                analysis = analyzer(img, cur_path or "Main Menu")
            finally:
                if hasattr(player, "set_pause"):
                    player.set_pause(False)
            _check_cancel(cancel_event)
            screen_ocr_lines = list(cur_ocr_lines)
            menu_type = str(analysis.get("menu_type") or "other").strip().lower()
            menu_title = str(analysis.get("menu_title") or cur_path or "Main Menu").strip()
            layout = str(analysis.get("layout") or "vertical").strip().lower()
            hl_idx = max(0, int(analysis.get("highlighted_index") or 0))
            raw_items: list[dict[str, Any]] = analysis.get("items") or []

            # Recover PLAY / PLAY MOVIE if AI placed it in menu_title instead of items on the Main Menu
            if (
                depth == 0
                and menu_type == "main_menu"
                and _PLAY_MAIN_TITLE_RE.match(menu_title)
                and not any(
                    str(it.get("kind") or "").strip().lower() == "play_main"
                    or _PLAY_MAIN_TITLE_RE.match(str(it.get("label") or "").strip())
                    for it in raw_items
                )
            ):
                top_x = float(raw_items[0].get("x") or 50) if raw_items else 50.0
                min_y = min((float(it.get("y") or 60) for it in raw_items), default=60.0)
                raw_items = [
                    {
                        "label": menu_title,
                        "kind": "play_main",
                        "is_persistent_nav": False,
                        "x": int(round(top_x)),
                        "y": max(10, int(round(min_y - 10))),
                    },
                    *raw_items,
                ]
                hl_idx = 0

            # Deterministic chapter-grid guard (e.g. '1-4', '5-8', '9-12', '13-16') regardless of breadcrumb
            chapter_range_count = sum(
                1 for it in raw_items
                if _CHAPTER_RANGE_RE.match(str(it.get("label") or "").strip())
            )
            if chapter_range_count >= 2:
                menu_type = "scenes_chapters"
            bare_num_count = sum(
                1 for it in raw_items
                if re.fullmatch(r"\d{1,2}", str(it.get("label") or "").strip())
            )
            if bare_num_count >= 3 and bare_num_count >= max(2, len(raw_items) - 2):
                menu_type = "scenes_chapters"

            # Remember depth-0 root bar labels to avoid re-crawling persistent bottom bars at depth > 0
            if depth == 0:
                for it in raw_items:
                    lbl = str(it.get("label") or "").strip()
                    if lbl and not _GENERIC_PLAY_ALL_RE.match(lbl):
                        root_labels.add(lbl.lower())

            # Guard against AI misclassifying a depth>0 submenu with a persistent 'Main Menu' link as main_menu
            if depth > 0 and menu_type == "main_menu":
                low_non_persist = {
                    str(it.get("label") or "").strip().lower()
                    for it in raw_items
                    if not bool(it.get("is_persistent_nav")) and str(it.get("label") or "").strip()
                }
                root_overlap = len(low_non_persist & root_labels) if root_labels else 0
                has_play_movie = any(
                    _PLAY_MAIN_TITLE_RE.match(str(it.get("label") or "").strip())
                    and not bool(it.get("is_persistent_nav"))
                    for it in raw_items
                )
                title_is_main = bool(re.search(r"\b(?:main|top|root)\s*menu\b", menu_title, re.IGNORECASE))
                is_real_root = (
                    not root_labels
                    or root_overlap >= max(2, len(root_labels) // 2)
                    or (has_play_movie and (root_overlap >= 1 or title_is_main))
                )
                if not is_real_root:
                    menu_type = "extras_menu"
                    if log_cb:
                        log_cb(
                            f"Reclassified false main_menu '{menu_title}' at depth={depth} as extras_menu",
                            f"reclassify_false_main_menu path={cur_path!r} root_overlap={root_overlap} non_persist={sorted(low_non_persist)}",
                            "debug",
                            "disc_menu",
                        )

            # Deduplicate animated menus (both Main Menu and looping submenus) by title/length and item labels
            menu_id_key = (menu_title.lower(), int(round(cur_len / 5000.0)) if cur_len > 0 else 0)
            raw_item_sig = tuple(sorted(re.sub(r"[^a-z0-9]+", "", str(it.get("label") or "").lower()) for it in raw_items if it.get("label")))
            menu_items_key = (menu_title.lower(), raw_item_sig)
            is_fuzzy_repeat = (
                depth > 0
                and menu_type != "main_menu"
                and bool(raw_item_sig)
                and menu_items_key not in visited_menu_item_sigs
                and _is_fuzzy_duplicate_submenu(menu_title, raw_item_sig, visited_menu_item_sigs)
            )
            if depth > 0 and (
                menu_type == "main_menu"
                or (raw_item_sig and menu_items_key in visited_menu_item_sigs)
                or is_fuzzy_repeat
            ):
                if log_cb:
                    tag = "skip_menu_repeat_fuzzy" if is_fuzzy_repeat else "skip_menu_repeat"
                    log_cb(
                        f"Skipping repeated/root menu '{menu_title}' at depth={depth}",
                        f"{tag} path={cur_path!r} menu_type={menu_type} sig={raw_item_sig}",
                        "debug",
                        "disc_menu",
                    )
                return
            visited_menu_keys.add(menu_id_key)
            if raw_item_sig:
                visited_menu_item_sigs.add(menu_items_key)
            last_progress_t = time.monotonic()

            # Merge wrapped 2-line titles that AI accidentally split (e.g. 'KIDS VIDEO DIARY:' + 'TORONTO FILM FESTIVAL')
            if len(raw_items) >= 2:
                merged_raw: list[dict[str, Any]] = []
                i_m = 0
                while i_m < len(raw_items):
                    cur_it = dict(raw_items[i_m])
                    cur_lbl = str(cur_it.get("label") or "").strip()
                    if i_m + 1 < len(raw_items) and (
                        cur_lbl.endswith((":", "-", "–"))
                        or bool(re.search(r"\b(?:also\s+from|more\s+from|making\s+of|behind\s+the)$", cur_lbl, re.IGNORECASE))
                    ):
                        nxt_it = raw_items[i_m + 1]
                        nxt_lbl = str(nxt_it.get("label") or "").strip()
                        try:
                            raw_cx1, raw_cy1 = float(cur_it.get("x") or 0.0), float(cur_it.get("y") or 0.0)
                            raw_cx2, raw_cy2 = float(nxt_it.get("x") or 0.0), float(nxt_it.get("y") or 0.0)
                        except (TypeError, ValueError):
                            raw_cx1 = raw_cy1 = raw_cx2 = raw_cy2 = 0.0
                        if max(raw_cx1, raw_cy1, raw_cx2, raw_cy2) > 100.0:
                            cx1, cy1, cx2, cy2 = raw_cx1 / 10.0, raw_cy1 / 10.0, raw_cx2 / 10.0, raw_cy2 / 10.0
                        else:
                            cx1, cy1, cx2, cy2 = raw_cx1, raw_cy1, raw_cx2, raw_cy2
                        if (
                            nxt_lbl
                            and abs(cx1 - cx2) <= 10.0
                            and 0.0 < (cy2 - cy1) <= 5.0
                            and not _SKIP_LABEL_RE.match(nxt_lbl)
                            and not _NEXT_PAGE_LABEL_RE.match(nxt_lbl)
                            and not _PLAY_MAIN_TITLE_RE.match(nxt_lbl)
                        ):
                            cur_it["label"] = f"{cur_lbl} {nxt_lbl}"
                            cur_it["y"] = round((raw_cy1 + raw_cy2) / 2.0, 1)
                            merged_raw.append(cur_it)
                            i_m += 2
                            continue
                    merged_raw.append(cur_it)
                    i_m += 1
                raw_items = merged_raw

            # Recover pagination buttons ('MORE', 'NEXT PAGE') seen in OCR when AI omitted them
            if depth > 0 and menu_type in ("extras_menu", "deleted_scenes_menu", "episodes_menu", "other") and screen_ocr_lines:
                existing_low = {str(it.get("label") or "").strip().lower() for it in raw_items}
                for oln in screen_ocr_lines:
                    otxt = str(oln.get("text") or "").strip()
                    oy = float(oln.get("y") or 0.0)
                    if oy >= 65.0 and _NEXT_PAGE_LABEL_RE.match(otxt) and otxt.lower() not in existing_low:
                        raw_items = [
                            *raw_items,
                            {
                                "label": otxt,
                                "kind": "next_page",
                                "is_persistent_nav": False,
                                "x": int(round(float(oln.get("x") or 75.0))),
                                "y": int(round(oy)),
                            },
                        ]
                        existing_low.add(otxt.lower())

            root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
            if depth > 0 and raw_items:
                non_persistent: list[dict[str, Any]] = []
                for it in raw_items:
                    lbl_s = str(it.get("label") or "").strip()
                    lbl_low = lbl_s.lower()
                    it_kind = str(it.get("kind") or "").strip().lower()
                    is_next_pg = it_kind == "next_page" or bool(_NEXT_PAGE_LABEL_RE.match(lbl_s))
                    is_root_alias = (lbl_low in ("play", "play movie") and root_has_play)
                    if not is_next_pg and bool(it.get("is_persistent_nav")):
                        continue
                    if not is_next_pg and (lbl_low in root_labels or is_root_alias) and not _GENERIC_PLAY_ALL_RE.match(lbl_s):
                        continue
                    non_persistent.append(it)
                items = non_persistent if non_persistent else raw_items
            else:
                items = raw_items

            crawled_menu_count += 1

            screen_card: dict[str, Any] = {
                "thumb_id": thumb_id,
                "menu_title": menu_title,
                "menu_type": menu_type,
                "menu_path": cur_path or menu_title,
                "item_count": len(items),
                "is_video": False,
                "duration_sec": None,
                "duration_str": "",
            }
            screens.append(screen_card)
            if log_cb:
                log_cb(
                    f"Menu '{menu_title}' ({menu_type}, depth={depth}): found {len(items)} item(s).",
                    f"items={[it.get('label') for it in items]} hl_idx={hl_idx} layout={layout}",
                    "info",
                    "disc_menu",
                )
                ai_detail = [
                    {
                        "label": str(it.get("label") or "").strip(),
                        "kind": str(it.get("kind") or ""),
                        "x": it.get("x"),
                        "y": it.get("y"),
                        "persistent": bool(it.get("is_persistent_nav")),
                    }
                    for it in raw_items
                ]
                log_cb(
                    f"AI parsed {len(raw_items)} raw item(s) on '{menu_title}' (state t={cur_t} ln={cur_len}ms tm={cur_tm}ms)",
                    f"ai_raw depth={depth} path={cur_path!r} sig={sig} state=({cur_t},{_cur_c},{cur_len},{cur_tm}) raw_items={ai_detail}",
                    "debug",
                    "disc_menu",
                )

            # Fallback for title==0 video clips with no selectable menu structure
            if cur_nav_path and not items and cur_len > 15000:
                is_submenu_cat = bool(_SUBMENU_CATEGORY_LABEL_RE.search(cur_path or ""))
                if sys.platform == "win32" and getattr(player, "_frame_count", 0) > 0:
                    retry_deadline = time.monotonic() + 4.0
                    recovered_ocr: list[dict[str, Any]] = []
                    recovered_img: Image.Image | None = None
                    while time.monotonic() < retry_deadline:
                        _check_cancel(cancel_event)
                        time.sleep(0.8)
                        cand_img = player.snapshot()
                        cand_ocr = ocr_menu_screen(cand_img, cancel_event=cancel_event)
                        if len(cand_ocr) >= 2:
                            recovered_ocr = cand_ocr
                            recovered_img = cand_img
                            break
                    if recovered_img is not None:
                        cur_ocr_lines = []
                        if hasattr(player, "set_pause"):
                            player.set_pause(True)
                        try:
                            analysis = analyzer(recovered_img, cur_path or "Main Menu")
                        finally:
                            if hasattr(player, "set_pause"):
                                player.set_pause(False)
                        _check_cancel(cancel_event)
                        screen_ocr_lines = list(cur_ocr_lines) or recovered_ocr
                        menu_type = str(analysis.get("menu_type") or "other").strip().lower()
                        menu_title = str(analysis.get("menu_title") or cur_path or "Main Menu").strip()
                        layout = str(analysis.get("layout") or "vertical").strip().lower()
                        hl_idx = max(0, int(analysis.get("highlighted_index") or 0))
                        raw_items = analysis.get("items") or []
                        root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
                        if depth > 0 and raw_items:
                            non_persistent = [
                                it for it in raw_items
                                if not bool(it.get("is_persistent_nav"))
                                and not (
                                    (str(it.get("label") or "").strip().lower() in root_labels
                                     or (str(it.get("label") or "").strip().lower() in ("play", "play movie") and root_has_play))
                                    and not _GENERIC_PLAY_ALL_RE.match(str(it.get("label") or "").strip())
                                )
                            ]
                            items = non_persistent if non_persistent else raw_items
                        else:
                            items = raw_items
                        if items:
                            visited_sigs.discard(sig)
                            img = recovered_img
                            sig = frame_signature(img)
                            visited_sigs.add(sig)
                            thumb_id = _save_thumb(img, prefix="menu_")
                            screen_card.update(
                                {
                                    "thumb_id": thumb_id,
                                    "menu_title": menu_title,
                                    "menu_type": menu_type,
                                    "item_count": len(items),
                                }
                            )
                            if log_cb:
                                log_cb(
                                    f"Recovered animated submenu '{menu_title}' after intro settled ({len(items)} item(s)).",
                                    f"items={[it.get('label') for it in items]} hl_idx={hl_idx} layout={layout}",
                                    "info",
                                    "disc_menu",
                                )
                if not items:
                    if is_submenu_cat:
                        if log_cb:
                            log_cb(
                                f"Skipping unparsed submenu '{cur_path}' rather than recording it as a video clip.",
                                f"cur_len={cur_len} cur_tm={cur_tm}",
                                "warn",
                                "disc_menu",
                            )
                        return
                    time.sleep(0.6)
                    _, _, _, tm2 = player.get_state()
                    if tm2 > cur_tm:
                        dur_sec = round(cur_len / 1000.0, 1)
                        dur_str = format_duration(dur_sec)
                        fallback_label = cur_path.split(" > ")[-1].strip() if cur_path else menu_title
                        kind = "extra_clip"
                        folder = normalize_extra_folder(kind, fallback_label, None, menu_path=cur_path)
                        dedupe_key = (0, _cur_c, int(round(dur_sec)), fallback_label.lower())
                        if dedupe_key not in seen_entry_keys:
                            seen_entry_keys.add(dedupe_key)
                            last_progress_t = time.monotonic()
                            entries.append(
                                DvdMenuEntry(
                                    label=fallback_label,
                                    menu_path=cur_path or fallback_label,
                                    kind=kind,
                                    suggested_folder=folder,
                                    vlc_title=0,
                                    vlc_chapter=_cur_c,
                                    duration_sec=dur_sec,
                                    duration_str=dur_str,
                                    menu_thumb=thumb_id or None,
                                    video_thumb=thumb_id or None,
                                )
                            )
                        screen_card.update(
                            {
                                "menu_title": fallback_label,
                                "menu_type": "video",
                                "is_video": True,
                                "duration_sec": dur_sec,
                                "duration_str": dur_str,
                                "vlc_title": 0,
                                "kind": kind,
                                "suggested_folder": folder,
                                "matched_makemkv_title_id": None,
                                "matched_filename": "",
                            }
                        )
                    return

            if menu_type in ("scenes_chapters", "setup_audio", "cast_crew_bios"):
                if not (depth == 0 and gate_hops < 2 and find_language_gate_english_index(raw_items, menu_type) is not None):
                    if log_cb:
                        log_cb(
                            f"Skipping non-extras menu '{menu_title}' ({menu_type})",
                            f"skip_menu_type path={cur_path!r} menu_type={menu_type} depth={depth}",
                            "debug",
                            "disc_menu",
                        )
                    return

            # Opening language-selection gate (e.g. English / English Descriptive Audio / Español)
            # or Disney FastPlay choice splash (FastPlay | Main Menu)
            if depth == 0 and gate_hops < 2:
                gate_idx = find_language_gate_english_index(raw_items, menu_type)
                fp_idx = None if gate_idx is not None else find_fastplay_main_menu_index(raw_items)
                if gate_idx is not None or fp_idx is not None:
                    target_i = gate_idx if gate_idx is not None else fp_idx
                    assert target_i is not None
                    target_lbl = str(raw_items[target_i].get("label") or "").strip()
                    gate_kind_txt = "language selection gate" if gate_idx is not None else "FastPlay splash screen"
                    if log_cb:
                        log_cb(
                            f"Opening screen is a {gate_kind_txt}; selecting '{target_lbl}' to reach main menu or movie...",
                            f"gate_hops={gate_hops} target_idx={target_i} items={[it.get('label') for it in raw_items]}",
                            "info",
                            "disc_menu",
                        )
                    moves = _moves_between(hl_idx, target_i, layout)
                    for mv in moves:
                        player.navigate(mv, settle_sec=0.35)
                    hl_img = player.snapshot()
                    if hasattr(player, "wait_after_activate"):
                        if wait_supports_long:
                            outcome, (nt, nc, nlen, _ntm), best_img = player.wait_after_activate(  # type: ignore[attr-defined]
                                cur_len,
                                sig,
                                expect_long_video=(gate_idx is not None),
                            )
                        else:
                            outcome, (nt, nc, nlen, _ntm), best_img = player.wait_after_activate(cur_len, sig)  # type: ignore[attr-defined]
                        post_img = best_img if best_img is not None else player.snapshot()
                    else:
                        player.navigate(NAV_ACTIVATE, settle_sec=2.0)
                        nt, nc, nlen, _ntm = player.get_state()
                        post_img = player.snapshot()
                        post_sig_tmp = frame_signature(post_img)
                        if nt >= 1 and nlen > 0:
                            outcome = "video"
                            best_img = post_img
                        elif nt == 0 and (post_sig_tmp != sig or nlen != cur_len):
                            outcome = "submenu"
                            best_img = post_img
                        else:
                            outcome = "unchanged"
                            best_img = None
                    _check_cancel(cancel_event)
                    # Clear gate labels so e.g. 'English'/'Español' don't pollute persistent root filtering
                    root_labels.clear()
                    if outcome == "submenu" and nt == 0:
                        _crawl_screen(
                            [*cur_nav_path, *moves, NAV_ACTIVATE],
                            "",
                            0,
                            already_at_screen=True,
                            gate_hops=gate_hops + 1,
                        )
                        return
                    if outcome == "video" and nt >= 1 and nlen > 0:
                        _record_video_entry(
                            label="Play Movie",
                            full_breadcrumb=f"{target_lbl} > Play Movie",
                            kind="play_main",
                            nt=nt,
                            nc=nc,
                            nlen=nlen,
                            best_img=best_img,
                            fallback_img=post_img if not _is_mostly_black(post_img) else hl_img,
                            menu_thumb_id=thumb_id,
                        )
                        # Check if a real Main Menu exists behind the movie/gate
                        if hasattr(player, "return_to_path"):
                            player.return_to_path([])
                            rt_t, _rt_c, _rt_ln, _rt_tm = player.get_state()
                            if rt_t == 0 and frame_signature(player.snapshot()) not in visited_sigs:
                                _crawl_screen([], "", 0, already_at_screen=True, gate_hops=gate_hops + 1)
                        return
                    return

            is_play_version_gate = (
                depth == 1 and cur_path.strip().lower() in ("play", "play movie", "play film")
            )
            _COMMENTARY_STOP_KINDS = {
                "play_main",
                "trailer",
                "deleted_scene",
                "episode",
                "submenu_deleted_scenes",
                "submenu_extras",
                "submenu_episodes",
                "next_page",
            }
            _TOGGLE_PAIR_LABELS = {"on", "off", "on/off", "on off", "yes", "no", "yes/no", "yes no"}
            commentary_block_indices: set[int] = set()
            for ci, cit in enumerate(items):
                clbl = str(cit.get("label") or "").strip()
                ckind = str(cit.get("kind") or "extra_clip").strip().lower()
                if "commentary" in clbl.lower() or "kommentary" in clbl.lower() or ckind == "commentary":
                    for ni in range(ci + 1, min(len(items), ci + 5)):
                        nlbl = str(items[ni].get("label") or "").strip().lower()
                        nkind = str(items[ni].get("kind") or "").strip().lower()
                        if nlbl in _TOGGLE_PAIR_LABELS:
                            commentary_block_indices.update(range(ci, ni))
                            break
                        if nkind in _COMMENTARY_STOP_KINDS:
                            break
            wanted_indices: list[int] = []
            for idx, item in enumerate(items):
                label = str(item.get("label") or "").strip()
                kind = str(item.get("kind") or "extra_clip").strip().lower()
                is_version_opt = is_play_version_gate and bool(_VERSION_OPTION_RE.search(label))
                if not label:
                    continue
                if not is_version_opt and (
                    kind in _SKIP_KINDS or _SKIP_LABEL_RE.match(label) or _DISCLAIMER_LABEL_RE.search(label)
                ):
                    if log_cb:
                        reason = (
                            "skip_kind" if kind in _SKIP_KINDS
                            else ("skip_label" if _SKIP_LABEL_RE.match(label) else "disclaimer")
                        )
                        log_cb(
                            f"Filtered out '{label}' ({reason})",
                            f"filter_item path={cur_path!r} label={label!r} kind={kind} reason={reason}",
                            "debug",
                            "disc_menu",
                        )
                    continue
                if idx in commentary_block_indices:
                    if log_cb:
                        log_cb(
                            f"Filtered out '{label}' (commentary_toggle)",
                            f"filter_item path={cur_path!r} label={label!r} kind={kind} reason=commentary_toggle",
                            "debug",
                            "disc_menu",
                        )
                    continue
                wanted_indices.append(idx)

            if not wanted_indices:
                if log_cb:
                    log_cb(
                        f"No selectable target items left on '{menu_title}'",
                        f"no_wanted path={cur_path!r} items={[it.get('label') for it in items]}",
                        "debug",
                        "disc_menu",
                    )
                return

            cur_ocr_lines = screen_ocr_lines
            cur_is_root_menu = not bool(cur_nav_path)
            recovered_items: list[dict[str, Any]] = []
            if is_play_version_gate and len(wanted_indices) <= 2 and len(items) <= 3:
                discovered_paths = {w: _moves_between(hl_idx, w, layout) for w in wanted_indices}
                active_wanted = sorted(wanted_indices, key=lambda w: (len(discovered_paths[w]), w))
            elif use_smart_discovery and (len(wanted_indices) > 1 or len(items) > 1 or layout == "grid" or cur_path):
                if hasattr(player, "set_pause"):
                    player.set_pause(False)
                discovered_paths = _discover_screen_button_paths(
                    player=player,
                    cur_nav_path=cur_nav_path,
                    active_items=items,
                    wanted_indices=wanted_indices,
                    layout=layout,
                    hl_idx=hl_idx,
                    root_labels=root_labels,
                    identify_hl=hl_fn,
                    cancel_event=cancel_event,
                    all_screen_items=raw_items,
                    use_still_diff=(highlight_identifier is None),
                    read_missed_stop=missed_reader_fn,
                    recovered_items=recovered_items,
                    ocr_lines=screen_ocr_lines,
                    log_cb=log_cb,
                    read_hover_banner=hover_reader_fn,
                    menu_title=menu_title,
                )
                for rec in recovered_items:
                    rec_moves = list(rec.pop("moves", []))
                    new_idx = len(items)
                    items.append(rec)
                    wanted_indices.append(new_idx)
                    discovered_paths[new_idx] = rec_moves
                    if depth == 0:
                        rl_rec = str(rec.get("label") or "").strip()
                        if rl_rec and not _GENERIC_PLAY_ALL_RE.match(rl_rec):
                            root_labels.add(rl_rec.lower())
                    if log_cb:
                        log_cb(
                            f"Recovered missed menu button '{rec['label']}' from cursor sweep.",
                            f"y={rec.get('y')} moves={rec_moves} kind={rec.get('kind')}",
                            "info",
                            "disc_menu",
                        )
                if recovered_items:
                    screen_card["item_count"] = len(items)
                if discovered_paths or recovered_items:
                    last_progress_t = time.monotonic()
                # Reset player cleanly to cur_nav_path before activating discovered items
                player.return_to_path(cur_nav_path)
                if discovered_paths:
                    active_wanted = [w for w in wanted_indices if w in discovered_paths]
                    if recovered_items:
                        active_wanted.sort(key=lambda w: (float(items[w].get("y") or 0.0), w))
                else:
                    # Fallback only for single-item or totally undiscovered screens without collisions
                    discovered_paths = {wanted_indices[0]: _moves_between(hl_idx, wanted_indices[0], layout)}
                    active_wanted = [wanted_indices[0]]
            else:
                discovered_paths = {w: _moves_between(hl_idx, w, layout) for w in wanted_indices}
                active_wanted = list(wanted_indices)

            if log_cb:
                mapped_dbg = {str(items[w].get("label") or ""): discovered_paths.get(w, []) for w in active_wanted}
                log_cb(
                    f"Mapped {len(active_wanted)} option(s) on '{menu_title}'; traversing depth-first...",
                    f"paths={mapped_dbg}",
                    "info",
                    "disc_menu",
                )

            seen_screen_moves: set[tuple[int, ...]] = set()
            deduped_wanted: list[int] = []
            for w in active_wanted:
                mk = tuple(discovered_paths.get(w, []))
                if mk not in seen_screen_moves:
                    seen_screen_moves.add(mk)
                    deduped_wanted.append(w)
            active_wanted = deduped_wanted

            seen_screen_videos: set[tuple[int, int, int]] = set()
            label_totals: dict[str, int] = {}
            for w in active_wanted:
                lk = str(items[w].get("label") or "").strip().lower()
                if lk:
                    label_totals[lk] = label_totals.get(lk, 0) + 1
            label_seen_counts: dict[str, int] = {}
            for pos, idx in enumerate(active_wanted):
                _check_cancel(cancel_event)
                if _budget_exceeded():
                    break
                moves = discovered_paths.get(idx, [])
                item = items[idx]
                raw_label = str(item.get("label") or "").strip()
                kind = str(item.get("kind") or "extra_clip").strip().lower()
                if depth > 0 and kind == "play_main":
                    if depth == 1 and cur_path.strip().lower() in ("play", "play movie", "play film"):
                        if "widescreen" in raw_label.lower() or "theatrical" in raw_label.lower():
                            kind = "play_main"
                        else:
                            kind = "extra_clip"
                    else:
                        kind = "deleted_scene" if "deleted" in cur_path.lower() else "extra_clip"
                elif (
                    depth == 1
                    and cur_path.strip().lower() in ("play", "play movie", "play film")
                    and ("widescreen" in raw_label.lower() or "theatrical" in raw_label.lower())
                ):
                    kind = "play_main"
                item_suggested_plex = item.get("suggested_plex_folder")
                if (
                    kind == "deleted_scene"
                    and menu_type != "deleted_scenes_menu"
                    and "deleted" not in cur_path.lower()
                    and not any(
                        k in raw_label.lower()
                        for k in ("deleted", "extended", "alternate", "cut scene", "unused", "outtake", "blooper")
                    )
                ):
                    kind = "extra_clip"
                    if str(item_suggested_plex or "").strip().lower() == "deleted scenes":
                        item_suggested_plex = None
                if _GENERIC_PLAY_ALL_RE.match(raw_label) and cur_path:
                    parent_seg = cur_path.split(" > ")[-1].strip()
                    label = f"{parent_seg} - {raw_label}" if parent_seg else raw_label
                else:
                    label = raw_label
                lk_cur = raw_label.lower()
                if label_totals.get(lk_cur, 0) > 1:
                    occ = label_seen_counts.get(lk_cur, 0) + 1
                    label_seen_counts[lk_cur] = occ
                    label = f"{label} ({occ})"

                item_nav_path = [*cur_nav_path, *moves, NAV_ACTIVATE]

                for mv in moves:
                    player.navigate(mv, settle_sec=0.35)
                hl_img = player.snapshot()
                st_pre_t, st_pre_c, st_pre_len, st_pre_tm = player.get_state()
                act_prev_len = st_pre_len if (st_pre_t == 0 and st_pre_len > 0) else cur_len
                act_prev_sig = frame_signature(hl_img) if pos > 0 else sig

                if hasattr(player, "wait_after_activate"):
                    if wait_supports_long:
                        outcome, (nt, nc, nlen, _ntm), best_img = player.wait_after_activate(  # type: ignore[attr-defined]
                            act_prev_len,
                            act_prev_sig,
                            expect_long_video=(kind == "play_main" or is_play_version_gate),
                        )
                    else:
                        outcome, (nt, nc, nlen, _ntm), best_img = player.wait_after_activate(act_prev_len, act_prev_sig)  # type: ignore[attr-defined]
                    post_img = best_img if best_img is not None else player.snapshot()
                else:
                    player.navigate(NAV_ACTIVATE, settle_sec=2.0)
                    nt, nc, nlen, _ntm = player.get_state()
                    post_img = player.snapshot()
                    post_sig_tmp = frame_signature(post_img)
                    if nt >= 1 and nlen > 0:
                        outcome = "video"
                        best_img = post_img
                    elif nt == 0 and (post_sig_tmp != act_prev_sig or nlen != act_prev_len):
                        outcome = "submenu"
                        best_img = post_img
                    else:
                        outcome = "unchanged"
                        best_img = None
                _check_cancel(cancel_event)

                post_sig = frame_signature(post_img)
                full_breadcrumb = f"{cur_path} > {label}" if cur_path else label
                if log_cb:
                    log_cb(
                        f"Activated '{label}' via {_fmt_nav_moves(moves)} -> {outcome} (t={nt}, ln={nlen}ms)",
                        f"activate path={full_breadcrumb!r} moves={_fmt_nav_moves(moves)} pre=({st_pre_t},{st_pre_c},{st_pre_len},{st_pre_tm}) post=({nt},{nc},{nlen},{_ntm}) pre_sig={act_prev_sig} post_sig={post_sig} outcome={outcome}",
                        "debug",
                        "disc_menu",
                    )

                if outcome == "video" and nt >= 1 and nlen > 0:
                    _record_video_entry(
                        label=label,
                        full_breadcrumb=full_breadcrumb,
                        kind=kind,
                        nt=nt,
                        nc=nc,
                        nlen=nlen,
                        best_img=best_img,
                        fallback_img=hl_img,
                        menu_thumb_id=thumb_id,
                        suggested_plex=item_suggested_plex,
                        screen_videos_seen=seen_screen_videos,
                    )
                elif outcome == "submenu" and nt == 0 and (post_sig != act_prev_sig or nlen != act_prev_len):
                    # Depth-first submenu traversal: immediately explore children, then return up for next sibling
                    is_toggle = bool(_TOGGLE_OPTION_RE.search(raw_label)) or bool(_MAIN_MENU_NAV_LABEL_RE.match(raw_label))
                    root_len_ms = int(getattr(player, "root_length_ms", 0) or 0)
                    bounced_to_root_commentary = (
                        depth > 0
                        and root_len_ms >= 10000
                        and abs(nlen - root_len_ms) <= 250
                        and ("commentary" in raw_label.lower() or "kommentary" in raw_label.lower())
                    )
                    post_is_blank = _is_blank_or_dark_frame(post_img)
                    if (
                        not is_toggle
                        and not bounced_to_root_commentary
                        and (post_is_blank or post_sig not in visited_sigs)
                        and depth < max_depth
                        and crawled_menu_count < max_screens
                    ):
                        _crawl_screen(item_nav_path, full_breadcrumb, depth + 1, already_at_screen=True)
                    elif log_cb:
                        s_reason = (
                            "toggle" if is_toggle
                            else ("bounced_commentary" if bounced_to_root_commentary
                                  else ("visited_sig" if (not post_is_blank and post_sig in visited_sigs) else "depth_or_screen_cap"))
                        )
                        log_cb(
                            f"Skipped recursing into submenu '{label}' ({s_reason})",
                            f"skip_submenu path={full_breadcrumb!r} reason={s_reason} post_sig={post_sig} depth={depth}",
                            "debug",
                            "disc_menu",
                        )

                if pos + 1 < len(active_wanted):
                    player.return_to_path(cur_nav_path)

        _crawl_screen([], "", 0, already_at_screen=True)

    if progress_cb:
        progress_cb(
            {
                "pct": 100.0,
                "message": f"Crawled {crawled_menu_count} menu screen(s) and found {len(entries)} playable item(s).",
                "entries_found": len(entries),
            }
        )
    return entries, screens


_MAKEMKV_FILE_ADDED_RE = re.compile(r"File\s+(\S+)\s+was\s+added\s+as\s+title\s+#(\d+)", re.IGNORECASE)


_EMBEDDED_MKV_TAG_RE = re.compile(
    r"^(?:SF|BF|EXT|BONUS|EXTRA|TRL|DLT|DEL|BTS)[_\-\s]+",
    re.IGNORECASE,
)
_EMBEDDED_MKV_DASH_TAG_RE = re.compile(
    r"^.+?-\s*((?:SF|BF|EXT|BONUS|EXTRA|TRL|DLT|DEL|BTS)[_\-\s]+.+)$",
    re.IGNORECASE,
)
_GENERIC_MKV_STEM_RE = re.compile(
    r"^(?:title\s*\d*|[A-Z]\d+|t\d+|disc\s*\d+|track\s*\d+|movie|feature|extra|video)$",
    re.IGNORECASE,
)
_BOILERPLATE_MKV_TITLE_RE = re.compile(
    r"^(?:main\s*menu(?:\s+loop)?|menu(?:\s+loop)?|top\s*menu|pop[- ]?up\s*menu|"
    r"(?:photo|poster|still|image|art)\s*(?:galler(?:y|ies)|s)?|stills|"
    r"(?:fbi\s*)?warning|copyright|disclaimer|legal|logo|bumper|black|blank|placeholder|"
    r"bd[- ]?live|bd[- ]?touch|dvd[- ]?rom|.*?\bintro(?:\s*\d+)?)$",
    re.IGNORECASE,
)


def _strip_mkv_index_suffix(output_filename: str) -> str:
    name = Path(str(output_filename or "").strip()).name
    stem = re.sub(r"\.mkv$", "", name, flags=re.IGNORECASE)
    return re.sub(r"_t\d+$", "", stem, flags=re.IGNORECASE).strip()


def _infer_common_mkv_prefix(titles: list[DiscTitle]) -> str:
    """Return the longest shared ``<prefix>-`` across MakeMKV filenames that varies after the dash."""
    stems = [_strip_mkv_index_suffix(t.output_filename) for t in titles if t.output_filename]
    if len(stems) < 2:
        return ""
    min_count = max(2, (len(stems) + 1) // 2)
    by_prefix: dict[str, tuple[str, int, set[str]]] = {}
    for stem in stems:
        for m in re.finditer(r"-", stem):
            pref = stem[: m.end()]
            rest = stem[m.end() :].strip()
            if len(pref.rstrip("-").strip()) < 3 or not rest:
                continue
            key = pref.lower()
            rk = re.sub(r"[^a-z0-9]+", "", rest.lower())
            cur = by_prefix.get(key)
            if cur is None:
                by_prefix[key] = (pref, 1, {rk} if rk else set())
            else:
                if rk:
                    cur[2].add(rk)
                by_prefix[key] = (cur[0], cur[1] + 1, cur[2])
    candidates = [
        pref
        for pref, cnt, rests in by_prefix.values()
        if cnt >= min_count and len(rests) >= 2
    ]
    if not candidates:
        return ""
    return max(candidates, key=len)


def extract_embedded_mkv_title(
    output_filename: str,
    volume_name: str = "",
    common_prefix: str = "",
) -> str:
    """Extract and humanize a non-generic embedded title from a MakeMKV filename.

    For example, ``'The Hunger Games Disc 2-SF_ArenaReady_t15.mkv'`` -> ``'Arena Ready'``.
    Generic names such as ``'title_t00.mkv'``, ``'t17.mkv'``, ``'Spider-Man_t00.mkv'``, or
    ``'<Volume>_t04.mkv'`` return ``''``.
    """
    stem = _strip_mkv_index_suffix(output_filename)
    if not stem or _GENERIC_MKV_STEM_RE.match(stem):
        return ""
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    suffix = ""
    if common_prefix and stem.lower().startswith(common_prefix.lower()):
        suffix = stem[len(common_prefix) :]
    elif volume_name and volume_name.strip():
        vol = volume_name.strip()
        if norm(stem) == norm(vol):
            return ""
        vol_toks = [re.escape(tok) for tok in re.findall(r"[A-Za-z0-9]+", vol)]
        if vol_toks:
            mo = re.match(r"^" + r"[\s_\-:]+".join(vol_toks) + r"[\s_\-:]+(.+)$", stem, flags=re.IGNORECASE)
            if mo:
                suffix = mo.group(1)
    if not suffix:
        mo_tag = _EMBEDDED_MKV_DASH_TAG_RE.match(stem)
        if mo_tag:
            suffix = mo_tag.group(1)
    if not suffix:
        return ""
    suffix = _EMBEDDED_MKV_TAG_RE.sub("", suffix.strip())
    suffix = re.sub(r"^[\s_\-:]+|[\s_\-:]+$", "", suffix)
    if not suffix or _GENERIC_MKV_STEM_RE.match(suffix):
        return ""
    suffix = suffix.replace("_", " ")
    suffix = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", suffix)
    suffix = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", suffix)
    suffix = re.sub(r"\s+", " ", suffix).strip()
    return suffix if len(norm(suffix)) >= 2 else ""


def is_boilerplate_embedded_mkv_title(title: str) -> bool:
    """Return True for non-content embedded MakeMKV names (menu loops, still galleries, intros)."""
    return bool(_BOILERPLATE_MKV_TITLE_RE.match((title or "").strip()))


def _embedded_title_matches_label(embedded: str, label: str) -> bool:
    emb_low = (embedded or "").strip().lower()
    lbl_low = (label or "").strip().lower()
    if not emb_low or not lbl_low:
        return False
    emb_key = re.sub(r"[^a-z0-9]+", "", emb_low)
    lbl_key = re.sub(r"[^a-z0-9]+", "", lbl_low)
    if emb_key and lbl_key and (emb_key in lbl_key or lbl_key in emb_key):
        return True
    if difflib.SequenceMatcher(None, emb_key, lbl_key).ratio() >= 0.55:
        return True
    for ew in re.findall(r"[a-z0-9]{4,}", emb_low):
        stem = ew[:5] if len(ew) >= 6 else ew
        if stem in lbl_low:
            return True
    return False


def map_menu_entries_to_disc_titles(
    entries: list[DvdMenuEntry],
    titles: list[DiscTitle],
    screens: list[dict[str, Any]] | None = None,
    messages: list[str] | None = None,
    drive_root: str = "",
    playlist_map: dict[str, dict[str, Any]] | None = None,
    volume_name: str = "",
    log_cb: LogCallback | None = None,
) -> list[DvdMenuEntry]:
    """Match crawled DVD/Blu-ray menu entries to MakeMKV DiscTitle objects."""
    if not entries or not titles:
        return entries

    def _map_dbg(human: str, nerd: str) -> None:
        if log_cb:
            log_cb(human, nerd, "debug", "disc_menu")

    _map_dbg(
        f"Mapping {len(entries)} menu item(s) to {len(titles)} MakeMKV title(s)",
        f"map_start entries={len(entries)} titles={len(titles)} drive_root={drive_root!r}",
    )

    # Backfill source_filename (e.g. '00801.mpls', '01241.m2ts') from MakeMKV messages for cached scans
    msg_sources: dict[int, str] = {}
    if messages:
        for m in messages:
            mo = _MAKEMKV_FILE_ADDED_RE.search(str(m))
            if mo:
                msg_sources[int(mo.group(2))] = mo.group(1).strip()

    # Reset prior mapping fields before applying fresh match
    for t in titles:
        if not t.source_filename and t.title_id in msg_sources:
            t.source_filename = msg_sources[t.title_id]
        t.menu_label = ""
        t.menu_path = ""
        t.suggested_folder = ""
        t.suggested_filename = ""
        t.menu_match_diff_sec = None
        t.menu_match_confidence = ""

    needs_bd_map = any(
        (e.source_playlist or e.source_clips or e.duration_ms > 0) for e in entries
    ) or any(bool(t.source_filename) for t in titles)
    pl_map: dict[str, dict[str, Any]] = {}
    if playlist_map is not None:
        pl_map = {k.lower(): v for k, v in playlist_map.items()}
    elif drive_root and needs_bd_map:
        from mkvautomation.bluray import is_bluray_root, parse_bdmv_playlists

        if is_bluray_root(drive_root):
            pl_map = parse_bdmv_playlists(drive_root)

    clip_to_dur_sec: dict[str, float] = {}
    for info in pl_map.values():
        clips = info.get("clips") or []
        dsec = float(info.get("duration_sec") or 0.0)
        if len(clips) == 1 and dsec > 0:
            clip_to_dur_sec.setdefault(str(clips[0]).lower(), dsec)

    def _title_exact_dur_sec(t: DiscTitle) -> float:
        src = (t.source_filename or "").strip().lower()
        if src in pl_map and float(pl_map[src].get("duration_sec") or 0.0) > 0:
            return float(pl_map[src]["duration_sec"])
        if src in clip_to_dur_sec:
            return clip_to_dur_sec[src]
        return float(t.duration_sec)

    def _entry_exact_dur_sec(entry: DvdMenuEntry) -> float:
        if entry.duration_ms and entry.duration_ms > 0:
            return float(entry.duration_ms) / 1000.0
        return float(entry.duration_sec)

    max_title_dur = max((t.duration_sec for t in titles), default=0)
    used_title_ids: set[int] = set()
    used_entry_idxs: set[int] = set()

    # Flag commentary toggles (same duration as main feature) so they don't overwrite main feature label
    for idx, entry in enumerate(entries):
        if (
            ("commentary" in entry.label.lower() or "kommentary" in entry.label.lower())
            and max_title_dur > 0
            and abs(entry.duration_sec - max_title_dur) <= max(25.0, 0.01 * max_title_dur)
        ):
            entry.kind = "commentary"
            main_t = max(titles, key=lambda t: t.duration_sec)
            entry.matched_makemkv_title_id = main_t.title_id
            entry.match_diff_sec = round(abs(entry.duration_sec - main_t.duration_sec), 1)
            entry.match_confidence = "high"
            used_entry_idxs.add(idx)
            _map_dbg(
                f"Flagged commentary '{entry.label}' -> Title #{main_t.title_id}",
                f"map_commentary entry={entry.label!r} tid={main_t.title_id} diff={entry.match_diff_sec}s",
            )

    title_by_id = {t.title_id: t for t in titles}
    common_mkv_prefix = _infer_common_mkv_prefix(titles)
    emb_by_tid: dict[int, str] = {
        t.title_id: extract_embedded_mkv_title(t.output_filename, volume_name=volume_name, common_prefix=common_mkv_prefix)
        for t in titles
    }
    emb_counts: dict[str, int] = {}
    for emb in emb_by_tid.values():
        ek = re.sub(r"[^a-z0-9]+", "", emb.lower())
        if ek:
            emb_counts[ek] = emb_counts.get(ek, 0) + 1
    has_play_main_entry = any(e.kind == "play_main" for e in entries)

    def _assign_match(ei: int, tid: int, diff: float, conf: str, reason: str = "") -> None:
        used_entry_idxs.add(ei)
        used_title_ids.add(tid)
        entry = entries[ei]
        t = title_by_id[tid]

        entry.matched_makemkv_title_id = tid
        entry.match_diff_sec = round(diff, 1)
        entry.match_confidence = conf  # type: ignore[assignment]

        t.menu_label = entry.label
        t.menu_path = entry.menu_path
        t.suggested_folder = entry.suggested_folder or (
            "" if t.role_guess == "main_feature" else normalize_extra_folder(entry.kind, entry.label, menu_path=entry.menu_path)
        )
        t.suggested_filename = f"{sanitize_windows_filename(entry.label)}.mkv"
        t.menu_match_diff_sec = round(diff, 1)
        t.menu_match_confidence = conf
        _map_dbg(
            f"Matched '{entry.label}' -> Title #{tid} ({conf}, diff={round(diff, 1)}s)",
            f"map_hit {reason} entry={entry.label!r} e_dur={entry.duration_sec}s vlc_t={entry.vlc_title} tid={tid} t_dur={t.duration_sec}s vts={t.vts_number} file={t.output_filename!r} diff={round(diff, 1)}s conf={conf}",
        )

    # Pass 0: Exact Blu-ray .mpls playlist or .m2ts clip-sequence match (solves ties & playlist obfuscation)
    def _is_play_all_entry(entry: DvdMenuEntry) -> bool:
        low = (entry.label or "").strip().lower()
        return low.endswith("play all") or low.endswith("watch all") or bool(_GENERIC_PLAY_ALL_RE.match(low))

    def _entry_clips_lower(entry: DvdMenuEntry) -> tuple[str, ...]:
        e_pl = (entry.source_playlist or "").strip().lower()
        e_clips = [str(c).strip().lower() for c in (entry.source_clips or []) if str(c).strip()]
        if not e_clips and e_pl in pl_map:
            e_clips = [str(c).strip().lower() for c in (pl_map[e_pl].get("clips") or [])]
        return tuple(e_clips)

    exact_pairs: list[tuple[int, int, int, float, int, int]] = []
    for ei, entry in enumerate(entries):
        if ei in used_entry_idxs:
            continue
        e_pl = (entry.source_playlist or "").strip().lower()
        e_clips = list(_entry_clips_lower(entry))
        if not e_pl and not e_clips:
            continue
        e_dur = _entry_exact_dur_sec(entry)
        play_all_pen = 1 if _is_play_all_entry(entry) else 0
        for t in titles:
            if t.title_id in used_title_ids:
                continue
            t_src = (t.source_filename or "").strip().lower()
            if not t_src:
                continue
            rank: int | None = None
            if e_pl and t_src == e_pl:
                rank = 0
            elif len(e_clips) == 1 and t_src == e_clips[0]:
                rank = 1
            elif e_clips and t_src in pl_map:
                t_clips = [str(c).strip().lower() for c in (pl_map[t_src].get("clips") or [])]
                if t_clips and t_clips == e_clips:
                    rank = 2
            if rank is None:
                continue
            diff = abs(_title_exact_dur_sec(t) - e_dur)
            ref_dur = max(_title_exact_dur_sec(t), e_dur, 1.0)
            if diff > max(25.0, 0.05 * ref_dur):
                continue
            role_penalty = 0
            if entry.kind == "play_main" and t.role_guess != "main_feature":
                role_penalty = 1
            elif entry.kind != "play_main" and t.role_guess == "main_feature" and len(titles) > 1:
                role_penalty = 1
            exact_pairs.append((rank, role_penalty, play_all_pen, diff, ei, t.title_id))

    exact_pairs.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    matched_specific_clips: set[tuple[str, ...]] = set()
    for _rank, _rpen, _papen, diff, ei, tid in exact_pairs:
        if ei in used_entry_idxs or tid in used_title_ids:
            continue
        _assign_match(ei, tid, diff, "high", reason=f"pass=0_exact rank={_rank} rpen={_rpen} papen={_papen}")
        # When "Play Movie" maps to an exact Blu-ray playlist/clip sequence (e.g. Lionsgate Screen Pass
        # playlist obfuscation), promote it over MakeMKV's longest-title heuristic guess.
        matched_entry = entries[ei]
        if matched_entry.kind == "play_main" and _entry_exact_dur_sec(matched_entry) >= 1800.0:
            for other_t in titles:
                if other_t.title_id != tid and other_t.role_guess == "main_feature":
                    other_t.role_guess = "extra"
            title_by_id[tid].role_guess = "main_feature"
            title_by_id[tid].suggested_folder = ""
        elif (
            not has_play_main_entry
            and title_by_id[tid].role_guess == "main_feature"
            and _is_play_all_entry(matched_entry)
            and bool(matched_entry.suggested_folder)
            and " > " in (matched_entry.menu_path or "")
        ):
            # On bonus/special-features discs with no "Play Movie" entry, MakeMKV tags the longest
            # "Play All" documentary reel as main_feature; keep it routed to its extras folder.
            title_by_id[tid].role_guess = "extra"
        if _papen == 0:
            ec = _entry_clips_lower(matched_entry)
            if ec:
                matched_specific_clips.add(ec)

    # On BD-J discs, "Play All" often plays the exact same first .m2ts clip as item #1 and chains the rest
    # in Java. Avoid letting that wrapper hijack a different same-length clip in later duration passes.
    for ei, entry in enumerate(entries):
        if ei in used_entry_idxs or not _is_play_all_entry(entry):
            continue
        ec = _entry_clips_lower(entry)
        if ec and ec in matched_specific_clips:
            used_entry_idxs.add(ei)

    def _run_pass(abs_tol: float, pct_tol: float, conf: str, require_zero_role_penalty: bool = False) -> None:
        # Build all candidate pairs (role_penalty, vts_pen, stream_pen, name_pen, diff, entry_idx, title_id)
        pairs: list[tuple[int, int, int, int, float, int, int]] = []
        for ei, entry in enumerate(entries):
            e_dur = _entry_exact_dur_sec(entry)
            if ei in used_entry_idxs or e_dur <= 0:
                continue
            for t in titles:
                t_dur = _title_exact_dur_sec(t)
                if t.title_id in used_title_ids or t_dur <= 0:
                    continue
                diff = abs(t_dur - e_dur)
                ref_dur = max(t_dur, e_dur)
                vts_match = bool(
                    t.vts_number is not None
                    and entry.vlc_title > 0
                    and int(t.vts_number) == int(entry.vlc_title)
                )
                vts_pen = 0 if vts_match else 1
                max_diff = max(abs_tol, pct_tol * ref_dur)
                if conf == "high" and vts_match:
                    max_diff = max(max_diff, 12.0, 0.02 * ref_dur)
                if diff > max_diff:
                    continue
                role_penalty = 0
                if entry.kind == "play_main" and t.role_guess != "main_feature":
                    role_penalty = 1
                elif entry.kind != "play_main" and t.role_guess == "main_feature" and len(titles) > 1:
                    role_penalty = 1
                if require_zero_role_penalty and role_penalty != 0:
                    continue
                stream_pen = 0
                if diff <= 1.2 and t.streams and (entry.audio_count is not None or entry.sub_count is not None):
                    if entry.audio_count is not None:
                        t_audio = sum(1 for s in t.streams if s.stream_type == "audio")
                        if t_audio != entry.audio_count:
                            stream_pen += 2
                    if entry.sub_count is not None:
                        t_sub = sum(1 for s in t.streams if s.stream_type == "subtitles" and not s.is_forced)
                        if t_sub != entry.sub_count:
                            stream_pen += 1
                emb = emb_by_tid.get(t.title_id, "")
                if emb and not is_boilerplate_embedded_mkv_title(emb):
                    name_pen = 0 if _embedded_title_matches_label(emb, entry.label) else 2
                else:
                    name_pen = 1
                pairs.append((role_penalty, vts_pen, stream_pen, name_pen, diff, ei, t.title_id))

        pairs.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
        for _rpen, _vpen, _spen, _npen, diff, ei, tid in pairs:
            if ei in used_entry_idxs or tid in used_title_ids:
                continue
            _assign_match(ei, tid, diff, conf, reason=f"pass={conf} vts_match={_vpen == 0} spen={_spen} npen={_npen} rpen={_rpen}")

    _run_pass(3.5, 0.008, "high")
    _run_pass(12.0, 0.03, "medium")
    _run_pass(25.0, 0.06, "low", require_zero_role_penalty=True)

    for ei, entry in enumerate(entries):
        if entry.matched_makemkv_title_id is not None:
            continue
        e_dur = _entry_exact_dur_sec(entry)
        remaining_t = [t for t in titles if t.title_id not in used_title_ids]
        if remaining_t:
            closest = min(remaining_t, key=lambda t: abs(_title_exact_dur_sec(t) - e_dur))
            cdiff = round(abs(_title_exact_dur_sec(closest) - e_dur), 1)
            _map_dbg(
                f"Unmatched '{entry.label}' ({format_duration(e_dur)}); closest Title #{closest.title_id} diff={cdiff}s",
                f"map_miss entry={entry.label!r} e_dur={e_dur}s vlc_t={entry.vlc_title} closest_tid={closest.title_id} closest_dur={closest.duration_sec}s closest_vts={closest.vts_number} diff={cdiff}s",
            )
        else:
            _map_dbg(
                f"Unmatched '{entry.label}' ({format_duration(e_dur)}); no remaining titles",
                f"map_miss entry={entry.label!r} e_dur={e_dur}s vlc_t={entry.vlc_title} closest=None",
            )

    # Backfill any still-unmatched titles that carry unique, descriptive embedded MakeMKV filenames
    # (never overwriting fuller exact menu labels, and skipping menu loops, intros, and still galleries).
    for t in titles:
        if t.title_id in used_title_ids or t.menu_label or t.duration_sec < 30:
            continue
        emb = emb_by_tid.get(t.title_id, "")
        ek = re.sub(r"[^a-z0-9]+", "", emb.lower())
        if not emb or not ek or emb_counts.get(ek, 0) != 1 or is_boilerplate_embedded_mkv_title(emb):
            continue
        t_src = (t.source_filename or "").strip().lower()
        if t_src in pl_map:
            t_clips = [str(c).strip().lower() for c in (pl_map[t_src].get("clips") or []) if str(c).strip()]
            if len(t_clips) >= 5 and len(set(t_clips)) == 1:
                continue
        t.menu_label = emb
        t.menu_path = "Disc filename"
        fb_kind = "trailer" if t.role_guess == "trailer" else "extra_clip"
        t.suggested_folder = "" if t.role_guess == "main_feature" else normalize_extra_folder(fb_kind, emb)
        t.suggested_filename = f"{sanitize_windows_filename(emb)}.mkv"
        t.menu_match_diff_sec = None
        t.menu_match_confidence = "medium"
        _map_dbg(
            f"Backfilled embedded title '{emb}' -> Title #{t.title_id}",
            f"map_backfill tid={t.title_id} embedded={emb!r} file={t.output_filename!r}",
        )

    if screens:
        entry_by_path_dur = {
            (e.menu_path, round(e.duration_sec, 1)): e for e in entries
        }
        for sc in screens:
            if not sc.get("is_video"):
                continue
            sdur = round(float(sc.get("duration_sec") or 0.0), 1)
            matched_e = entry_by_path_dur.get((sc.get("menu_path", ""), sdur))
            if matched_e is None:
                matched_e = next(
                    (
                        e
                        for e in entries
                        if e.label == sc.get("menu_title") and abs(e.duration_sec - sdur) < 0.5
                    ),
                    None,
                )
            if matched_e is not None:
                mtid = matched_e.matched_makemkv_title_id
                sc["matched_makemkv_title_id"] = mtid
                sc["matched_filename"] = title_by_id[mtid].output_filename if (mtid is not None and mtid in title_by_id) else ""
                sc["suggested_folder"] = matched_e.suggested_folder
                sc["kind"] = matched_e.kind
                sc["match_diff_sec"] = matched_e.match_diff_sec
                sc["match_confidence"] = matched_e.match_confidence
    return entries
