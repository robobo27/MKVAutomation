"""Headless Blu-ray (HDMV & BD-J) menu navigation, MPLS parser, and worker runner.

Blu-ray discs differ from DVDs in several key ways handled here:
1. Encryption (AACS/BD+): reuses VLC's existing ``libaacs.dll`` when configured,
   or mirrors MakeMKV's ``libmmbd64.dll`` into a user-writable cache directory as
   ``libaacs.dll`` / ``libbdplus.dll`` (no admin writes to Program Files).
2. BD-J menus & overlays: VLC 3.x ``vmem`` cannot alpha-blend BD-J ``BGRA``
   overlays onto ``I420`` frames, so ``HeadlessBlurayPlayer`` attaches libvlc's
   D3D11 output to an offscreen, non-activating tool window positioned outside
   the virtual desktop and captures composited frames with ``PrintWindow``.
3. Process isolation: ``libbluray`` loads an in-process JVM (which cannot be
   safely destroyed and recreated) and reads ``LIBBLURAY_PERSISTENT_STORAGE``,
   ``LIBBLURAY_PERSISTENT_ROOT``, and ``BD_DEBUG_FILE`` from ``msvcrt.dll``
   startup environment variables. Running the crawl inside a child worker
   process guarantees clean state (never touching ``%APPDATA%\\bluray``), safe
   repeated crawls, instant cancellation, and live ``.mpls`` playlist logging.
4. Stateful menus & carousels: BD-J menus often have animated looping
   backgrounds (``ln=0, tm=0``), single-slot ``< Item >`` carousels, inline
   popups over a persistent root bar, and sticky ``set_title(top_menu)`` return
   behavior. ``crawl_bluray_menus`` uses OCR + AI vision to map each layer and
   traverse depth-first while resyncing to wherever the cursor lands.
"""

from __future__ import annotations

import ctypes
import difflib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx
from PIL import Image

from mkvautomation.activity_log import LogCallback
from mkvautomation.ai_client import ALLOWED_EXTRA_FOLDERS, call_ollama_chat_json, extract_json_object
from mkvautomation.config import DEFAULT_CACHE_DIR, is_frozen
from mkvautomation.makemkv import OperationCancelledError
from mkvautomation.models import DvdMenuEntry
from mkvautomation.thumbnails import THUMBS_DIR

NAV_ACTIVATE = 0
NAV_UP = 1
NAV_DOWN = 2
NAV_LEFT = 3
NAV_RIGHT = 4
NAV_POPUP = 5

_MPLS_SELECTED_RE = re.compile(r"Title\s+(\d{5}\.mpls)\s+selected", re.IGNORECASE)
_PSR6_PLAYLIST_RE = re.compile(r"PSR6\s+\(PLAYLIST\)\s+0x[0-9a-f]+\s*->\s*0x([0-9a-f]+)", re.IGNORECASE)
_UO_MASKED_RE = re.compile(r"UO menu call masked", re.IGNORECASE)
_ARROW_GLYPH_RE = re.compile(r"(?:^|\s)[<>«»‹›◄►◀▶▲▼\^|•]+(?:\s|$)")
_EDGE_ARROW_RE = re.compile(r"^[\s<>«»‹›◄►◀▶▲▼\^|•\-–—]+|[\s<>«»‹›◄►◀▶▲▼\^|•\-–—]+$")

_MENU_KEYWORD_RE = re.compile(
    r"\b(?:play|movie|start|resume|watch|set\s*up|setup|scenes?|chapters?|extras?|special|bonus|features?|"
    r"episodes?|audio|subtitles?|languages?|settings?|trailers?|previews?|search|gallery|credits)\b",
    re.IGNORECASE,
)

_BD_SKIP_KINDS = {
    "scenes_chapters",
    "setup_audio",
    "back_or_nav",
    "gallery",
    "game_or_interactive",
    "search",
    "cast_crew_bios",
}
_BD_SKIP_LABEL_RE = re.compile(
    r"^(?:main\s*menu|top\s*menu|pop[- ]?up\s*menu|back|return|previous\s*menu|exit|close|done|"
    r"scene\s*selections?|scenes|chapters?|chapter\s*selections?|"
    r"set[- ]?up|setup|audio|subtitles|languages|settings|options|"
    r"search|bookmark(?:s)?|my\s*scenes|bd[- ]?live|bd[- ]?touch(?:\s*(?:tm|\u2122))?|info|information|credits|help|instructions|"
    r"gallery|galleries|(?:photo|poster|still|image|art|concept\s+art|production)\s+galler(?:y|ies)|stills|"
    r"digital\s+(?:hd|copy)|on|off|on\s*/\s*off|commentary\s+(?:on|off)|(?:https?://|www\.)\S+|"
    r".*\(\s*audio\s+only\s*\).*)$",
    re.IGNORECASE,
)


_GALLERY_VIDEO_CHILD_RE = re.compile(
    r"\b(?:trailers?|teasers?|previews?|tv\s*spots?|commercials?|clips?|featurettes?|"
    r"videos?|promos?|sneak\s*peeks?|propaganda|music\s*videos?|deleted\s*scenes?|play(?:\s+all)?)\b",
    re.IGNORECASE,
)


def _gallery_has_video_child(menu_items: list[dict[str, Any]], exclude: set[str] | None = None) -> bool:
    """Return True when a 'gallery'-typed menu (e.g. Marketing Gallery) contains playable video items/submenus."""
    excl = exclude or set()
    for it in menu_items:
        lbl = str(it.get("label") or "").strip()
        if not lbl or lbl.lower() in excl:
            continue
        kind = str(it.get("kind") or "extra_clip").strip().lower()
        if _is_skip_label(lbl, kind):
            continue
        if kind in ("trailer", "deleted_scene", "play_main") or _GALLERY_VIDEO_CHILD_RE.search(lbl):
            return True
    return False


def is_bluray_root(drive_root: str) -> bool:
    """Return True when drive_root looks like a Blu-ray disc or BDMV folder."""
    if not drive_root or not drive_root.strip():
        return False
    p = Path(drive_root.strip())
    return (p / "BDMV").is_dir() or (p.name.upper() == "BDMV" and (p / "index.bdmv").is_file())


def has_bdj_content(drive_root: str) -> bool:
    """Return True if the Blu-ray contains BD-J JAR or BDJO descriptors."""
    root = Path(drive_root.strip())
    bdmv = root if root.name.upper() == "BDMV" else (root / "BDMV")
    for sub in ("JAR", "BDJO"):
        d = bdmv / sub
        try:
            if d.is_dir() and any(d.iterdir()):
                return True
        except OSError:
            continue
    return False


def has_bluray_encryption(drive_root: str) -> bool:
    """Return True if the Blu-ray root contains AACS or BD+ (BDSVM) folders."""
    root = Path(drive_root.strip())
    if root.name.upper() == "BDMV":
        root = root.parent
    return (root / "AACS").is_dir() or (root / "BDSVM").is_dir() or (root / "SLYVM").is_dir()


def parse_mpls_file(path: Path) -> dict[str, Any] | None:
    """Parse a single BDMV ``*.mpls`` file for exact duration, clips, and chapter marks."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 20 or not data.startswith(b"MPLS"):
        return None
    try:
        playlist_start = struct.unpack_from(">I", data, 8)[0]
        marks_start = struct.unpack_from(">I", data, 12)[0]
        if playlist_start + 10 > len(data):
            return None
        num_items = struct.unpack_from(">H", data, playlist_start + 6)[0]
        off = playlist_start + 10
        total_45k = 0
        clips: list[str] = []
        for _ in range(num_items):
            if off + 2 > len(data):
                break
            item_len = struct.unpack_from(">H", data, off)[0]
            if off + 2 + max(20, item_len) > len(data):
                break
            clip_id = data[off + 2 : off + 7].decode("ascii", "ignore").strip()
            codec_id = data[off + 7 : off + 11].decode("ascii", "ignore").strip().upper()
            in_t, out_t = struct.unpack_from(">II", data, off + 14)
            if out_t > in_t:
                total_45k += out_t - in_t
            if clip_id:
                ext = ".m2ts" if codec_id in ("M2TS", "FMTS", "") else f".{codec_id.lower()}"
                clips.append(f"{clip_id}{ext}")
            off += 2 + item_len

        chapters = 0
        if marks_start and marks_start + 6 <= len(data):
            num_marks = struct.unpack_from(">H", data, marks_start + 4)[0]
            moff = marks_start + 6
            for _ in range(num_marks):
                if moff + 14 > len(data):
                    break
                mark_type = data[moff + 1]
                if mark_type == 1:  # entry mark (chapter)
                    chapters += 1
                moff += 14

        dur_sec = total_45k / 45000.0
        return {
            "playlist": path.name.lower(),
            "duration_ms": int(round(dur_sec * 1000.0)),
            "duration_sec": round(dur_sec, 3),
            "clips": clips,
            "chapters": chapters,
        }
    except struct.error:
        return None


def parse_bdmv_playlists(drive_root: str) -> dict[str, dict[str, Any]]:
    """Parse all ``BDMV/PLAYLIST/*.mpls`` files under drive_root keyed by lowercase filename."""
    if not drive_root or not drive_root.strip():
        return {}
    root = Path(drive_root.strip())
    bdmv = root if root.name.upper() == "BDMV" else (root / "BDMV")
    pl_dir = bdmv / "PLAYLIST"
    if not pl_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        entries = sorted(pl_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return {}
    for p in entries:
        if p.suffix.lower() != ".mpls":
            continue
        info = parse_mpls_file(p)
        if info is not None:
            out[p.name.lower()] = info
    return out


def _is_valid_java_home(candidate: Path) -> bool:
    return (candidate / "bin" / "server" / "jvm.dll").is_file() or (candidate / "bin" / "client" / "jvm.dll").is_file()


def find_java_home() -> str | None:
    """Locate a 64-bit Java JRE/JDK installation, preferring Java 8 for libbluray BD-J compatibility."""
    if sys.platform != "win32":
        env_jh = os.environ.get("JAVA_HOME", "").strip()
        return env_jh or None

    candidates: list[Path] = []
    env_jh = os.environ.get("JAVA_HOME", "").strip()
    if env_jh:
        candidates.append(Path(env_jh))

    roots = [
        Path(r"C:\Program Files\Java"),
        Path(r"C:\Program Files\Eclipse Adoptium"),
        Path(r"C:\Program Files\AdoptOpenJDK"),
        Path(r"C:\Program Files\Microsoft"),
        Path(r"C:\Program Files\Zulu"),
        Path(r"C:\Program Files\BellSoft"),
    ]
    for r in roots:
        try:
            if r.is_dir():
                for child in sorted(r.iterdir()):
                    if child.is_dir():
                        candidates.append(child)
        except OSError:
            continue

    valid: list[Path] = []
    seen: set[str] = set()
    for c in candidates:
        try:
            key = str(c.resolve()).lower()
        except OSError:
            key = str(c).lower()
        if key in seen:
            continue
        seen.add(key)
        if _is_valid_java_home(c):
            valid.append(c)

    if not valid:
        return None

    def _rank(p: Path) -> tuple[int, str]:
        name = p.name.lower()
        if "1.8" in name or re.search(r"(?:jre|jdk)-?8\b", name) or "zulu-8" in name:
            return (0, name)
        if re.search(r"(?:jre|jdk)-?11\b", name) or "zulu-11" in name:
            return (1, name)
        if re.search(r"(?:jre|jdk)-?17\b", name) or "zulu-17" in name:
            return (2, name)
        return (3, name)

    valid.sort(key=_rank)
    return str(valid[0])


def prepare_bluray_dlls(
    makemkvcon_path: str = r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
    vlc_path: str = r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    cache_dir: Path | None = None,
) -> tuple[Path | None, Path | None, str]:
    """Ensure ``libaacs.dll`` / ``libbdplus.dll`` are available without writing to Program Files.

    Returns ``(dll_dir, makemkv_dir, source_label)``.
    """
    vlc_dir = Path(vlc_path).resolve().parent if vlc_path else Path(r"C:\Program Files\VideoLAN\VLC")
    if (vlc_dir / "libaacs.dll").is_file():
        return (vlc_dir, None, "VLC libaacs.dll")

    mmbd_candidates: list[Path] = []
    if makemkvcon_path:
        mmbd_candidates.append(Path(makemkvcon_path).resolve().parent / "libmmbd64.dll")
    mmbd_candidates.append(Path(r"C:\Program Files (x86)\MakeMKV\libmmbd64.dll"))
    mmbd_candidates.append(Path(r"C:\Program Files\MakeMKV\libmmbd64.dll"))

    mmbd = next((p for p in mmbd_candidates if p.is_file()), None)
    if mmbd is None:
        return (None, None, "")

    target_dir = (cache_dir or DEFAULT_CACHE_DIR) / "bluray_dlls"
    target_dir.mkdir(parents=True, exist_ok=True)
    src_size = mmbd.stat().st_size
    for dll_name in ("libaacs.dll", "libbdplus.dll"):
        dst = target_dir / dll_name
        if not dst.is_file() or dst.stat().st_size != src_size:
            shutil.copy2(mmbd, dst)
    return (target_dir, mmbd.parent, f"MakeMKV {mmbd.name}")


def build_bluray_subprocess_env(
    *,
    vlc_path: str,
    makemkvcon_path: str,
    persistent_root: Path,
    cache_root: Path,
    bd_debug_file: Path,
    dll_dir: Path | None,
    makemkv_dir: Path | None,
    java_home: str | None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build child-process environment read by ``msvcrt.dll``/``libbluray`` before DLL load."""
    env = dict(os.environ if base_env is None else base_env)
    vlc_dir = Path(vlc_path).resolve().parent if vlc_path else Path(r"C:\Program Files\VideoLAN\VLC")
    path_parts: list[str] = []
    for d in (dll_dir, makemkv_dir, vlc_dir):
        if d is not None:
            path_parts.append(str(d))
    existing_path = env.get("PATH", "")
    if existing_path:
        path_parts.append(existing_path)
    env["PATH"] = os.pathsep.join(path_parts)

    if dll_dir is not None:
        aacs = dll_dir / "libaacs.dll"
        bdplus = dll_dir / "libbdplus.dll"
        if aacs.is_file():
            env["LIBAACS_PATH"] = str(aacs)
        if bdplus.is_file():
            env["LIBBDPLUS_PATH"] = str(bdplus)

    if java_home:
        env["JAVA_HOME"] = java_home

    # Isolate BD-J persistent storage so prior resume points never hijack menu boot
    env["LIBBLURAY_PERSISTENT_STORAGE"] = "0"
    env["LIBBLURAY_PERSISTENT_ROOT"] = str(persistent_root)
    env["LIBBLURAY_CACHE_ROOT"] = str(cache_root)

    # DBG_BLURAY (0x40) | DBG_CRIT (0x800) emits exact "Title NNNNN.mpls selected" lines
    env["BD_DEBUG_MASK"] = "0x840"
    env["BD_DEBUG_FILE"] = str(bd_debug_file)
    return env


def clean_carousel_label(text: str) -> str:
    """Strip stray chevron/arrow OCR glyphs (e.g. ``<``, ``>``) and collapse whitespace."""
    if not text:
        return ""
    s = text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    # Repeatedly strip isolated arrow tokens (handles adjacent '< >')
    for _ in range(3):
        s2 = _ARROW_GLYPH_RE.sub(" ", s)
        if s2 == s:
            break
        s = s2
    s = _EDGE_ARROW_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean_carousel_label(text).lower())


def _labels_similar(a: str, b: str, threshold: float = 0.78) -> bool:
    ka, kb = _norm_key(a), _norm_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    if min(len(ka), len(kb)) >= 6 and (ka in kb or kb in ka):
        return True
    return difflib.SequenceMatcher(None, ka, kb).ratio() >= threshold


def _find_matching_slot(label: str, slots: list[str], threshold: float = 0.78) -> int | None:
    if not label or not slots:
        return None
    kl = _norm_key(label)
    if not kl:
        return None
    for i, s in enumerate(slots):
        if _norm_key(s) == kl:
            return i
    best_i: int | None = None
    best_r = 0.0
    for i, s in enumerate(slots):
        ks = _norm_key(s)
        if not ks:
            continue
        r = difflib.SequenceMatcher(None, kl, ks).ratio()
        if min(len(kl), len(ks)) >= 6 and (kl in ks or ks in kl):
            r = max(r, 0.88)
        if r > best_r:
            best_r = r
            best_i = i
    return best_i if (best_i is not None and best_r >= threshold) else None


def _is_skip_label(label: str, kind: str = "") -> bool:
    if (kind or "").strip().lower() in _BD_SKIP_KINDS:
        return True
    clean = clean_carousel_label(label)
    if not clean:
        return True
    return bool(_BD_SKIP_LABEL_RE.match(clean))


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("Blu-ray menu crawl stopped by user.")


class BlurayPlayerProtocol(Protocol):
    top_menu_idx: int
    current_playlist: str
    menu_playlists: set[str]
    playlist_map: dict[str, dict[str, Any]]

    def get_state(self) -> tuple[int, int, int, int]: ...
    def snapshot(self) -> Image.Image: ...
    def navigate(self, action: int, settle_sec: float = 0.45) -> None: ...
    def wait_after_activate(
        self,
        *,
        expect_long_video: bool = False,
        max_wait_sec: float = 12.0,
    ) -> tuple[str, tuple[int, int, int, int], Image.Image | None, dict[str, Any]]: ...
    def return_to_top_menu(self, max_wait_sec: float = 25.0) -> bool: ...
    def close(self) -> None: ...


class HeadlessBlurayPlayer:
    """Offscreen D3D11 libvlc Blu-ray player that composites BD-J/HDMV overlays invisibly."""

    WIDTH = 960
    HEIGHT = 540

    def __init__(
        self,
        vlc_path: str = r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        bd_debug_file: Path | None = None,
        dll_dir: Path | None = None,
        makemkv_dir: Path | None = None,
        region: str = "A",
        cancel_event: threading.Event | None = None,
        log_cb: LogCallback | None = None,
    ) -> None:
        self.vlc_path = vlc_path
        self.bd_debug_file = bd_debug_file
        self.dll_dir = dll_dir
        self.makemkv_dir = makemkv_dir
        self.region = (region or "A").strip().upper()[:1] or "A"
        self.cancel_event = cancel_event
        self._log_cb = log_cb

        self._vlc: Any = None
        self._inst: Any = None
        self._media: Any = None
        self._mp: Any = None
        self._hwnd: int = 0
        self._wnd_class: str = ""
        self._wndproc_ref: Any = None
        self._dll_handles: list[Any] = []
        self._bd_log_offset: int = 0
        self._bd_log_tail: str = ""
        self._uo_masked_count: int = 0

        self.top_menu_idx: int = 0
        self.current_playlist: str = ""
        self.menu_playlists: set[str] = set()
        self.playlist_map: dict[str, dict[str, Any]] = {}
        self._title_flags: dict[int, int] = {}

    def _debug(self, human: str, nerd: str) -> None:
        if self._log_cb:
            self._log_cb(human, nerd, "debug", "disc_menu")

    def _pump_messages(self) -> None:
        if sys.platform != "win32" or not self._hwnd:
            return
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        while user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _wait(self, sec: float) -> None:
        end = time.monotonic() + max(0.0, sec)
        while time.monotonic() < end:
            _check_cancel(self.cancel_event)
            self._pump_messages()
            time.sleep(min(0.06, max(0.01, end - time.monotonic())))

    def _create_offscreen_window(self) -> int:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        wndproc_t = ctypes.WINFUNCTYPE(
            ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_longlong

        @wndproc_t
        def _wndproc(hwnd: Any, msg: Any, wp: Any, lp: Any) -> int:
            return int(user32.DefWindowProcW(hwnd, msg, wp, lp))

        class _WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        self._wndproc_ref = _wndproc
        self._wnd_class = f"MKVAutoBDHost_{uuid.uuid4().hex[:10]}"
        hinst = kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSW(lpfnWndProc=_wndproc, hInstance=hinst, lpszClassName=self._wnd_class)
        if not user32.RegisterClassW(ctypes.byref(wc)):
            raise RuntimeError("Failed to register offscreen Win32 window class for Blu-ray rendering.")

        # Position cleanly outside the entire virtual desktop (multi-monitor safe) without using -32000
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        ws_popup = 0x80000000
        ws_ex_toolwindow = 0x00000080
        ws_ex_noactivate = 0x08000000
        sw_shownoactivate = 4

        hwnd = int(
            user32.CreateWindowExW(
                ws_ex_toolwindow | ws_ex_noactivate,
                self._wnd_class,
                "MKVAutomation Blu-ray",
                ws_popup,
                vx - self.WIDTH - 1000,
                vy - self.HEIGHT - 1000,
                self.WIDTH,
                self.HEIGHT,
                0,
                0,
                hinst,
                0,
            )
        )
        if not hwnd:
            raise RuntimeError("Failed to create offscreen Win32 window for Blu-ray rendering.")
        user32.ShowWindow(hwnd, sw_shownoactivate)
        self._pump_messages()
        return hwnd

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
            for d in (self.dll_dir, self.makemkv_dir, vlc_dir):
                if d is not None and d.is_dir():
                    self._dll_handles.append(os.add_dll_directory(str(d)))

        class _TitleDesc(ctypes.Structure):
            _fields_ = [
                ("i_duration", ctypes.c_int64),
                ("psz_name", ctypes.c_char_p),
                ("i_flags", ctypes.c_uint),
            ]

        self._title_desc_t = _TitleDesc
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
        vlc.libvlc_media_player_set_hwnd.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        vlc.libvlc_media_player_set_hwnd.restype = None
        vlc.libvlc_media_player_play.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_play.restype = ctypes.c_int
        vlc.libvlc_media_player_stop.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_stop.restype = None
        vlc.libvlc_media_player_get_state.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_state.restype = ctypes.c_int
        vlc.libvlc_media_player_get_title.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_title.restype = ctypes.c_int
        vlc.libvlc_media_player_get_title_count.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_title_count.restype = ctypes.c_int
        vlc.libvlc_media_player_set_title.argtypes = [ctypes.c_void_p, ctypes.c_int]
        vlc.libvlc_media_player_set_title.restype = None
        vlc.libvlc_media_player_get_chapter.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_chapter.restype = ctypes.c_int
        vlc.libvlc_media_player_next_chapter.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_next_chapter.restype = None
        vlc.libvlc_media_player_get_length.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_length.restype = ctypes.c_int64
        vlc.libvlc_media_player_get_time.argtypes = [ctypes.c_void_p]
        vlc.libvlc_media_player_get_time.restype = ctypes.c_int64
        vlc.libvlc_media_player_set_time.argtypes = [ctypes.c_void_p, ctypes.c_int64]
        vlc.libvlc_media_player_set_time.restype = None
        vlc.libvlc_media_player_navigate.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        vlc.libvlc_media_player_navigate.restype = None
        vlc.libvlc_audio_get_track_count.argtypes = [ctypes.c_void_p]
        vlc.libvlc_audio_get_track_count.restype = ctypes.c_int
        vlc.libvlc_video_get_spu_count.argtypes = [ctypes.c_void_p]
        vlc.libvlc_video_get_spu_count.restype = ctypes.c_int
        vlc.libvlc_media_player_get_full_title_descriptions.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(_TitleDesc))),
        ]
        vlc.libvlc_media_player_get_full_title_descriptions.restype = ctypes.c_int
        vlc.libvlc_title_descriptions_release.argtypes = [
            ctypes.POINTER(ctypes.POINTER(_TitleDesc)),
            ctypes.c_uint,
        ]
        vlc.libvlc_title_descriptions_release.restype = None
        return vlc

    def _poll_bd_debug_log(self) -> list[str]:
        """Tail ``BD_DEBUG_FILE`` incrementally to capture exact selected ``.mpls`` playlists."""
        if not self.bd_debug_file or not self.bd_debug_file.is_file():
            return []
        try:
            with self.bd_debug_file.open("rb") as fh:
                fh.seek(self._bd_log_offset)
                chunk = fh.read()
                self._bd_log_offset += len(chunk)
        except OSError:
            return []
        if not chunk:
            return []
        text = self._bd_log_tail + chunk.decode("utf-8", "replace")
        if "\n" in text:
            body, self._bd_log_tail = text.rsplit("\n", 1)
            lines = body.splitlines()
        else:
            # Also scan partial single line if complete match already arrived
            lines = [text]
            self._bd_log_tail = ""
        new_pls: list[str] = []
        for ln in lines:
            mo = _MPLS_SELECTED_RE.search(ln)
            if mo:
                pl = mo.group(1).lower()
                self.current_playlist = pl
                new_pls.append(pl)
                continue
            mp = _PSR6_PLAYLIST_RE.search(ln)
            if mp:
                try:
                    num = int(mp.group(1), 16)
                    if 0 <= num <= 9999:
                        pl = f"{num:05d}.mpls"
                        if pl in self.playlist_map:
                            self.current_playlist = pl
                            new_pls.append(pl)
                except ValueError:
                    pass
                continue
            if _UO_MASKED_RE.search(ln):
                self._uo_masked_count += 1
        return new_pls

    @staticmethod
    def _bluray_mrl(drive_root: str) -> bytes:
        clean = (drive_root or "").strip().replace("\\", "/")
        if clean.upper().endswith("/BDMV"):
            clean = clean[:-5]
        if len(clean) >= 2 and clean[1] == ":" and len(clean) <= 3:
            return f"bluray:///{clean[0].upper()}:/".encode("utf-8")
        if not clean.endswith("/"):
            clean += "/"
        return f"bluray:///{clean.lstrip('/')}".encode("utf-8")

    def _discover_top_menu_index(self) -> int:
        if not self._mp or not self._vlc:
            return 0
        pp = ctypes.POINTER(ctypes.POINTER(self._title_desc_t))()
        n = int(self._vlc.libvlc_media_player_get_full_title_descriptions(self._mp, ctypes.byref(pp)))
        if n <= 0 or not pp:
            return 0
        top_idx: int | None = None
        fallback_menu: int | None = None
        try:
            for i in range(n):
                td = pp[i].contents
                flags = int(td.i_flags)
                self._title_flags[i] = flags
                name = td.psz_name.decode("utf-8", "replace").strip() if td.psz_name else ""
                if flags & 1:  # libvlc_title_menu
                    if "top" in name.lower():
                        top_idx = i
                    elif fallback_menu is None:
                        fallback_menu = i
        finally:
            self._vlc.libvlc_title_descriptions_release(pp, n)
        if top_idx is not None:
            return top_idx
        if fallback_menu is not None:
            return fallback_menu
        return 0

    def get_state(self) -> tuple[int, int, int, int]:
        if not self._mp or not self._vlc:
            return (0, 0, 0, 0)
        self._poll_bd_debug_log()
        return (
            int(self._vlc.libvlc_media_player_get_title(self._mp)),
            int(self._vlc.libvlc_media_player_get_chapter(self._mp)),
            int(self._vlc.libvlc_media_player_get_length(self._mp)),
            int(self._vlc.libvlc_media_player_get_time(self._mp)),
        )

    def get_active_track_counts(self) -> tuple[int | None, int | None]:
        if not self._mp or not self._vlc:
            return (None, None)
        ac_raw = int(self._vlc.libvlc_audio_get_track_count(self._mp))
        sc_raw = int(self._vlc.libvlc_video_get_spu_count(self._mp))
        ac = max(0, ac_raw - 1) if ac_raw > 0 else (0 if ac_raw == 0 else None)
        sc = max(0, sc_raw - 1) if sc_raw > 0 else (0 if sc_raw == 0 else None)
        return (ac, sc)

    def snapshot(self) -> Image.Image:
        if sys.platform != "win32" or not self._hwnd:
            return Image.new("RGB", (self.WIDTH, self.HEIGHT), (0, 0, 0))
        from ctypes import wintypes

        self._pump_messages()
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        w, h = self.WIDTH, self.HEIGHT

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        hdc = user32.GetDC(self._hwnd)
        memdc = gdi32.CreateCompatibleDC(hdc)
        hbmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
        old = gdi32.SelectObject(memdc, hbmp)
        try:
            user32.PrintWindow(self._hwnd, memdc, 2)  # PW_RENDERFULLCONTENT
            bmi = _BITMAPINFOHEADER(
                biSize=ctypes.sizeof(_BITMAPINFOHEADER),
                biWidth=w,
                biHeight=-h,
                biPlanes=1,
                biBitCount=32,
            )
            buf = ctypes.create_string_buffer(w * h * 4)
            gdi32.GetDIBits(memdc, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
            return Image.frombytes("RGB", (w, h), buf.raw, "raw", "BGRX")
        finally:
            gdi32.SelectObject(memdc, old)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(memdc)
            user32.ReleaseDC(self._hwnd, hdc)

    def set_pause(self, paused: bool) -> None:
        # Intentionally keep BD-J / D3D11 presentation running so overlays stay responsive
        _ = paused

    def navigate(self, action: int, settle_sec: float = 0.5) -> None:
        if not self._mp or not self._vlc:
            return
        self._vlc.libvlc_media_player_navigate(self._mp, int(action))
        self._wait(settle_sec)
        self._poll_bd_debug_log()

    def _is_at_menu_state(self, t: int, ln: int) -> bool:
        if t == self.top_menu_idx:
            if ln == 0:
                return True
            if self.current_playlist and self.current_playlist in self.menu_playlists:
                return True
        return False

    def open(self, drive_root: str) -> None:
        from mkvautomation.dvd_menu_crawler import _is_mostly_black, ocr_menu_screen

        if sys.platform != "win32":
            raise RuntimeError("Headless Blu-ray menu rendering currently requires Windows (D3D11 PrintWindow).")

        self.playlist_map = parse_bdmv_playlists(drive_root)
        self._hwnd = self._create_offscreen_window()
        vlc = self._init_libvlc()
        self._vlc = vlc

        mrl = self._bluray_mrl(drive_root)
        opened = False
        last_err = ""
        for vout in (b"direct3d11", b"direct3d9"):
            args = [
                b"--aout=dummy",
                b"--quiet",
                b"--no-video-title-show",
                b"--no-osd",
                b"--bluray-menu",
                f"--bluray-region={self.region}".encode("ascii"),
                b"--vout=" + vout,
                b"--no-mouse-events",
                b"--no-keyboard-events",
            ]
            arr = (ctypes.c_char_p * len(args))(*args)
            self._inst = vlc.libvlc_new(len(args), arr)
            if not self._inst:
                last_err = "Failed to initialize libvlc instance."
                continue
            self._media = vlc.libvlc_media_new_location(self._inst, mrl)
            if not self._media:
                last_err = f"libvlc rejected Blu-ray MRL {mrl!r}."
                self._release_vlc()
                continue
            self._mp = vlc.libvlc_media_player_new_from_media(self._media)
            if not self._mp:
                last_err = "Failed to create libvlc media player."
                self._release_vlc()
                continue
            vlc.libvlc_media_player_set_hwnd(self._mp, ctypes.c_void_p(self._hwnd))
            if vlc.libvlc_media_player_play(self._mp) != 0:
                last_err = f"libvlc_media_player_play failed for {vout.decode()}."
                self._release_vlc()
                continue

            start_t = time.monotonic()
            deadline = start_t + 65.0
            while time.monotonic() < deadline:
                self._wait(0.8)
                st = int(vlc.libvlc_media_player_get_state(self._mp))
                tc = int(vlc.libvlc_media_player_get_title_count(self._mp))
                if tc > 0 and st in (3, 4):
                    opened = True
                    break
                if (time.monotonic() - start_t) >= 6.0 and st in (6, 7):
                    last_err = f"VLC stopped/errored opening Blu-ray (state={st})."
                    break

            if opened:
                break
            self._release_vlc()

        if not opened:
            self.close()
            raise RuntimeError(
                last_err
                or f"VLC could not open Blu-ray menus at '{drive_root}'. Verify MakeMKV decryption and Java 8+ (for BD-J)."
            )

        self.top_menu_idx = self._discover_top_menu_index()
        self._debug(
            f"Discovered Blu-ray Top Menu title index {self.top_menu_idx}",
            f"bd_open top_menu_idx={self.top_menu_idx} playlists={len(self.playlist_map)} state={self.get_state()}",
        )

        def _nudge_to_top_menu(same_calls: int) -> bool:
            """Request Top Menu and skip past UO-masked pre-menu warnings/trailers.

            Returns True when playback position/title/playlist advanced.
            """
            t, c, ln, _tm = self.get_state()
            if t == self.top_menu_idx:
                return False
            prev_pl = self.current_playlist
            prev_uo = self._uo_masked_count
            vlc.libvlc_media_player_set_title(self._mp, self.top_menu_idx)
            self._wait(0.6)
            t1, c1, ln1, tm1 = self.get_state()
            if t1 == self.top_menu_idx:
                return True
            cur_ln = ln1 if ln1 > 0 else ln
            uo_blocked = self._uo_masked_count > prev_uo
            if (uo_blocked or same_calls >= 3) and cur_ln > 0:
                self._debug(
                    f"Skipping UO-masked/stuck pre-menu title {t} (playlist={prev_pl})",
                    f"bd_nudge_skip title={t} ch={c} ln={cur_ln} uo_blocked={uo_blocked} same_calls={same_calls} pl={prev_pl!r}",
                )
                vlc.libvlc_media_player_next_chapter(self._mp)
                self._wait(1.6)
                t2, c2, ln2, tm2 = self.get_state()
                if t2 == t1 and c2 == c1 and ln2 > 10000 and tm2 < ln2 - 4000:
                    vlc.libvlc_media_player_set_time(self._mp, max(0, ln2 - 800))
                    self._wait(1.8)
                    t2, c2, ln2, tm2 = self.get_state()
                return (t2 != t) or (c2 != c) or (self.current_playlist != prev_pl)
            return (t1 != t) or (c1 != c) or (self.current_playlist != prev_pl)

        # Skip First Play logos/warnings/pre-menu trailers by calling Top Menu once unmasked,
        # falling back to next_chapter / seek when a studio (e.g. Lionsgate) UO-masks Top Menu.
        jump_hard_deadline = time.monotonic() + 180.0
        jump_deadline = time.monotonic() + 75.0
        last_jump_t = 0.0
        last_stuck_key: tuple[int, str] | None = None
        same_title_calls = 0
        while time.monotonic() < min(jump_deadline, jump_hard_deadline):
            t, _c, ln, _tm = self.get_state()
            if t == self.top_menu_idx:
                break
            now = time.monotonic()
            if now - last_jump_t >= 1.6:
                skey = (t, self.current_playlist)
                if skey == last_stuck_key and ln > 0:
                    same_title_calls += 1
                else:
                    last_stuck_key = skey
                    same_title_calls = 1
                advanced = _nudge_to_top_menu(same_title_calls)
                last_jump_t = time.monotonic()
                if advanced:
                    jump_deadline = max(jump_deadline, last_jump_t + 45.0)
                    continue
            self._wait(0.45)

        # Wait for the Top Menu graphics/buttons to fade in and become readable.
        # Reset the idle timer if BD-J bounces out of top_menu_idx (e.g. during VFSCache copy)
        # or switches playlists (e.g. logo -> menu background), bounded by a 120s hard cap.
        hard_ready_deadline = time.monotonic() + 120.0
        ready_deadline = time.monotonic() + 50.0
        last_pl = self.current_playlist
        non_black_since: float | None = None
        ready_bounce_calls = 0
        while time.monotonic() < min(ready_deadline, hard_ready_deadline):
            t, _c, ln, _tm = self.get_state()
            if t != self.top_menu_idx:
                non_black_since = None
                ready_deadline = max(ready_deadline, time.monotonic() + 35.0)
                ready_bounce_calls += 1
                _nudge_to_top_menu(ready_bounce_calls)
                self._wait(0.8)
                continue
            ready_bounce_calls = 0
            if self.current_playlist and self.current_playlist != last_pl:
                last_pl = self.current_playlist
                non_black_since = None
                ready_deadline = max(ready_deadline, time.monotonic() + 30.0)
            im = self.snapshot()
            if not _is_mostly_black(im):
                if non_black_since is None:
                    non_black_since = time.monotonic()
                lines = ocr_menu_screen(im)
                has_menu_kw = any(_MENU_KEYWORD_RE.search(str(ln.get("text") or "")) for ln in lines)
                if (len(lines) >= 2 and has_menu_kw) or len(lines) >= 3:
                    self._wait(1.5)
                    break
                if (time.monotonic() - non_black_since) >= 28.0:
                    break
            else:
                non_black_since = None
            self._wait(0.8)

        self._poll_bd_debug_log()
        ft, _fc, fln, _ftm = self.get_state()
        if ft != self.top_menu_idx and fln > 0:
            pl_desc = self.current_playlist or "unknown"
            self.close()
            raise RuntimeError(
                f"Could not reach Blu-ray Top Menu past pre-menu intro/trailers "
                f"(still on title {ft}, playlist {pl_desc})."
            )
        if self.current_playlist and ft == self.top_menu_idx:
            self.menu_playlists.add(self.current_playlist)
        self._debug(
            f"Blu-ray Top Menu ready (title={ft}, playlist={self.current_playlist or '?'})",
            f"bd_open_ready state={self.get_state()} menu_playlists={sorted(self.menu_playlists)}",
        )

    def _build_video_meta(self, ln_ms: int) -> dict[str, Any]:
        self._poll_bd_debug_log()
        pl = self.current_playlist
        pl_info = self.playlist_map.get(pl) if pl else None
        dur_ms = int(pl_info["duration_ms"]) if (pl_info and pl_info.get("duration_ms")) else int(max(0, ln_ms))
        ac, sc = self.get_active_track_counts()
        return {
            "playlist": pl if (pl and pl not in self.menu_playlists) else "",
            "duration_ms": dur_ms,
            "clips": list(pl_info["clips"]) if pl_info else [],
            "chapters": int(pl_info.get("chapters") or 0) if pl_info else 0,
            "audio_count": ac,
            "sub_count": sc,
        }

    def wait_after_activate(
        self,
        *,
        expect_long_video: bool = False,
        max_wait_sec: float = 12.0,
    ) -> tuple[str, tuple[int, int, int, int], Image.Image | None, dict[str, Any]]:
        """Press ACTIVATE and resolve whether a video started or the UI stayed on a menu/submenu."""
        from mkvautomation.dvd_menu_crawler import _is_mostly_black, frame_signature

        self._poll_bd_debug_log()
        before_pl = self.current_playlist
        before_t, _bc, _bl, _btm = self.get_state()
        pre_activate_sig = frame_signature(self.snapshot())
        self._debug(
            f"Activating Blu-ray item (pl={before_pl or '?'}, t={before_t})",
            f"bd_activate_start pre_t={before_t} pre_pl={before_pl!r} expect_long={expect_long_video}",
        )

        self.navigate(NAV_ACTIVATE, settle_sec=1.5)
        start_t = time.monotonic()
        effective_wait = max(max_wait_sec, 30.0) if expect_long_video else max_wait_sec
        hard_deadline = start_t + (95.0 if expect_long_video else max(effective_wait + 15.0, 35.0))
        deadline = start_t + effective_wait
        max_bumpers = 6 if expect_long_video else 4
        bumper_hops = 0
        transition_img: Image.Image | None = None
        last_state = self.get_state()
        menu_idle_since: float | None = None

        while time.monotonic() < min(deadline, hard_deadline):
            t, c, ln, tm = self.get_state()
            last_state = (t, c, ln, tm)
            pl = self.current_playlist
            is_new_pl = bool(pl and pl != before_pl and pl not in self.menu_playlists)
            pl_info = self.playlist_map.get(pl) if pl else None
            pl_dur_ms = int(pl_info["duration_ms"]) if pl_info else 0
            eff_ln = ln if ln > 0 else (pl_dur_ms if (is_new_pl and t != self.top_menu_idx) else 0)

            if (t != self.top_menu_idx and eff_ln > 0) or (is_new_pl and ln > 0):
                short_cap = 120000 if expect_long_video else 18000
                if eff_ln <= short_cap and bumper_hops < max_bumpers:
                    bumper_hops += 1
                    short_state = last_state
                    short_img = self.snapshot()
                    if transition_img is None and not _is_mostly_black(short_img):
                        transition_img = short_img
                    if ln > 12000 and tm >= 600 and tm < ln - 1000 and self._mp and self._vlc:
                        self._vlc.libvlc_media_player_set_time(self._mp, max(0, ln - 600))
                    if eff_ln <= 4000 and not expect_long_video:
                        bumper_deadline = time.monotonic() + min(6.0, eff_ln / 1000.0 + 3.0)
                    else:
                        bumper_deadline = time.monotonic() + min(30.0, eff_ln / 1000.0 + 10.0)
                    returned_to_menu = False
                    frozen_tm_since: float | None = None
                    last_bumper_tm = tm
                    tried_nudge_bumper = False
                    while time.monotonic() < min(bumper_deadline, hard_deadline):
                        self._wait(0.45)
                        nt, nc, nlen, ntm = self.get_state()
                        npl = self.current_playlist
                        if nt != self.top_menu_idx and nlen > 0 and (nt != t or nlen != ln or npl != pl):
                            last_state = (nt, nc, nlen, ntm)
                            deadline = max(deadline, time.monotonic() + 22.0)
                            break
                        if self._is_at_menu_state(nt, nlen):
                            returned_to_menu = True
                            deadline = max(deadline, time.monotonic() + 10.0)
                            break
                        if ntm == last_bumper_tm and ntm == 0:
                            if frozen_tm_since is None:
                                frozen_tm_since = time.monotonic()
                            elif not tried_nudge_bumper and (time.monotonic() - frozen_tm_since) >= 6.0 and self._mp and self._vlc:
                                tried_nudge_bumper = True
                                self._vlc.libvlc_media_player_next_chapter(self._mp)
                                if ln > 2000:
                                    self._vlc.libvlc_media_player_set_time(self._mp, max(0, ln - 500))
                        else:
                            frozen_tm_since = None
                            last_bumper_tm = ntm
                        st_p = int(self._vlc.libvlc_media_player_get_state(self._mp))
                        if st_p in (5, 6, 7):
                            break
                    else:
                        meta = self._build_video_meta(short_state[2])
                        if (expect_long_video and short_state[2] <= 60000) or (
                            not expect_long_video and short_state[2] <= 4000
                        ):
                            meta["stalled_bumper"] = True
                        return (
                            "video",
                            short_state,
                            short_img if not _is_mostly_black(short_img) else transition_img,
                            meta,
                        )
                    if returned_to_menu:
                        menu_idle_since = None
                        continue
                    continue

                # Wait for real sequential playback (an IDR keyframe of the new playlist)
                # so animated menu frames aren't mistaken for the video and we avoid corrupt
                # mid-GOP frames from premature hardware-decoded seeks.
                target_tm = min(2800, max(1200, (ln or eff_ln) // 6))
                play_wait_start = time.monotonic()
                init_tm = tm
                while (time.monotonic() - play_wait_start) < 5.0:
                    self._wait(0.45)
                    pt, _pc, plen, ptm = self.get_state()
                    elapsed_p = time.monotonic() - play_wait_start
                    if pt != t and plen > 0:
                        t, ln = pt, plen
                        break
                    if elapsed_p >= 2.0 and (ptm >= target_tm or (ptm - init_tm) >= 1600):
                        break
                vid_img = self.snapshot()
                vid_stale = _is_mostly_black(vid_img) or frame_signature(vid_img) == pre_activate_sig
                if vid_stale and ln >= 8000 and self._mp and self._vlc:
                    seek_ms = min(12000, max(4500, ln // 8))
                    self._vlc.libvlc_media_player_set_time(self._mp, seek_ms)
                    # Wait for D3D11VA to flush to a clean IDR keyframe after seeking
                    self._wait(2.8)
                    vid_img2 = self.snapshot()
                    if not _is_mostly_black(vid_img2) and frame_signature(vid_img2) != pre_activate_sig:
                        vid_img = vid_img2
                        vid_stale = False
                if vid_stale:
                    self._wait(2.0)
                    vid_img2 = self.snapshot()
                    if not _is_mostly_black(vid_img2):
                        vid_img = vid_img2
                last_state = self.get_state()
                meta = self._build_video_meta(last_state[2] or eff_ln)
                best_img = vid_img if not _is_mostly_black(vid_img) else transition_img
                self._debug(
                    f"Blu-ray activate -> video pl={meta.get('playlist') or '?'} ({meta.get('duration_ms')}ms)",
                    f"bd_activate_done outcome=video state={last_state} meta={meta} elapsed={round(time.monotonic() - start_t, 2)}s",
                )
                return ("video", last_state, best_img, meta)

            # In-title JMF/BD-J playback where libvlc leaves ln=0 while switching to a real playlist
            if is_new_pl and pl_dur_ms >= 20000 and (time.monotonic() - start_t) >= 2.2:
                self._wait(0.8)
                im = self.snapshot()
                if not _is_mostly_black(im):
                    meta = self._build_video_meta(pl_dur_ms)
                    return ("video", (max(1, t), c, pl_dur_ms, tm), im, meta)

            # Interactive submenu/popup/gallery (stays at top_menu or switches to another ln==0 BD-J title)
            if ln == 0 and (t == self.top_menu_idx or (t != before_t and (time.monotonic() - start_t) >= 2.2)):
                im = self.snapshot()
                if not _is_mostly_black(im):
                    if menu_idle_since is None:
                        menu_idle_since = time.monotonic()
                    need_idle = 0.8 if t == self.top_menu_idx else 3.5
                    if (time.monotonic() - menu_idle_since) >= need_idle:
                        if self.current_playlist and t == self.top_menu_idx:
                            self.menu_playlists.add(self.current_playlist)
                        self._debug(
                            f"Blu-ray activate -> maybe_submenu (t={t}, pl={self.current_playlist or '?'})",
                            f"bd_activate_done outcome=maybe_submenu state={last_state} pl={self.current_playlist!r} elapsed={round(time.monotonic() - start_t, 2)}s",
                        )
                        return ("maybe_submenu", last_state, im, {})
                else:
                    menu_idle_since = None

            self._wait(0.35)

        t, _c, ln, _tm = last_state
        if t != self.top_menu_idx and ln > 0:
            meta = self._build_video_meta(ln)
            if expect_long_video and ln <= 60000:
                meta["stalled_bumper"] = True
            return ("video", last_state, transition_img, meta)
        return ("maybe_submenu", last_state, self.snapshot(), {})

    def return_to_top_menu(self, max_wait_sec: float = 35.0) -> bool:
        """Return from video playback or a separate BD-J title to the interactive Top Menu."""
        from mkvautomation.dvd_menu_crawler import _is_mostly_black, ocr_menu_screen

        if not self._mp or not self._vlc:
            return False

        t, _c, ln, _tm = self.get_state()
        if self._is_at_menu_state(t, ln):
            im0 = self.snapshot()
            if not _is_mostly_black(im0) and len(ocr_menu_screen(im0)) >= 1:
                return True

        deadline = time.monotonic() + max_wait_sec
        last_call = 0.0
        tried_popup = False
        non_black_menu_since: float | None = None
        while time.monotonic() < deadline:
            t, _c, ln, tm = self.get_state()
            if self._is_at_menu_state(t, ln):
                im = self.snapshot()
                if not _is_mostly_black(im):
                    if non_black_menu_since is None:
                        non_black_menu_since = time.monotonic()
                    # Wait for BD-J menu overlay text to finish fading in over animated backgrounds
                    if len(ocr_menu_screen(im)) >= 1:
                        self._wait(0.5)
                        self._debug("Returned to Blu-ray Top Menu", f"bd_return_top_ok state={self.get_state()} pl={self.current_playlist!r}")
                        return True
                    if (time.monotonic() - non_black_menu_since) >= 8.0:
                        return True
                    self._wait(0.4)
                    continue
                non_black_menu_since = None
            non_black_menu_since = None
            st_p = int(self._vlc.libvlc_media_player_get_state(self._mp))
            if st_p in (5, 6, 7):
                self._vlc.libvlc_media_player_play(self._mp)
                self._wait(0.8)
            now = time.monotonic()
            if now - last_call >= 1.6:
                prev_uo = self._uo_masked_count
                self._vlc.libvlc_media_player_set_title(self._mp, self.top_menu_idx)
                last_call = now
                self._wait(0.35)
                self._poll_bd_debug_log()
                if self._uo_masked_count > prev_uo and 0 < ln <= 30000 and tm < ln - 800:
                    self._vlc.libvlc_media_player_set_time(self._mp, max(0, ln - 500))
                if not tried_popup and (max_wait_sec - (deadline - now)) >= 10.0:
                    tried_popup = True
                    self._vlc.libvlc_media_player_navigate(self._mp, NAV_POPUP)
            self._wait(0.3)

        return False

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
        # Guard against BD-J Xlet doStop() deadlocking inside libvlc_media_player_stop
        rel_thread = threading.Thread(target=self._release_vlc, daemon=True)
        rel_thread.start()
        rel_thread.join(timeout=6.0)
        if sys.platform == "win32" and self._hwnd:
            try:
                ctypes.windll.user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = 0
        if sys.platform == "win32" and self._wnd_class:
            try:
                hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
                ctypes.windll.user32.UnregisterClassW(self._wnd_class, hinst)
            except Exception:
                pass
            self._wnd_class = ""
        for h in self._dll_handles:
            try:
                h.close()
            except Exception:
                pass
        self._dll_handles.clear()

    def __enter__(self) -> "HeadlessBlurayPlayer":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def analyze_bluray_menu_screen_with_ai(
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
) -> dict[str, Any]:
    """Read a Blu-ray menu screenshot alongside OCR lines, detecting popups and carousels."""
    from mkvautomation.dvd_menu_crawler import _encode_pil_b64, _format_ocr_lines_for_prompt, _match_candidate_label

    img_b64 = _encode_pil_b64(img)
    ocr_block = _format_ocr_lines_for_prompt(ocr_lines)
    system_prompt = (
        "You inspect Blu-ray (HDMV / BD-J) menu screenshots alongside OCR text/coordinates. "
        "Read EVERY selectable button or option on screen accurately, detect single-slot arrow carousels "
        "(e.g. '< Title >' or '^ Title v') and active popup panels overlaid on a persistent bar, "
        "and identify which option currently has the active cursor highlight. Respond ONLY with valid JSON."
    )
    user_prompt = (
        f"Current menu breadcrumb: {menu_path or 'Main Menu'}\n\n"
        f"{ocr_block}"
        "Identify:\n"
        "1) menu_type: 'main_menu', 'extras_menu', 'deleted_scenes_menu', 'episodes_menu', "
        "'scenes_chapters', 'setup_audio', 'gallery', 'game_or_interactive', 'search', "
        "'cast_crew_bios', 'video_playing', or 'other'.\n"
        "   - Use 'video_playing' if NO clickable menu buttons are visible yet (e.g. only a movie title logo, character portraits, or opening intro animation) — in that case return items=[]. NEVER invent actor names or character names as menu buttons.\n"
        "   - Use 'gallery' for still-photo/image/concept-art galleries.\n"
        "   - Use 'game_or_interactive' for quizzes, trivia, interactive maps, or games.\n"
        "   - Use 'search' for keyword/scene/tag search bars.\n"
        "   - Use 'scenes_chapters' for numbered chapter/scene grids (e.g. '1-4', '5-8').\n"
        "   - Use 'setup_audio' for audio track/subtitle/language toggle panels (NOT playable bonus clips like 'Sound Check' demos — use 'extras_menu' for those).\n"
        "2) menu_title: short heading shown on screen (or the parent category like 'EXTRAS').\n"
        "3) layout: one of 'horizontal', 'vertical', 'carousel_horizontal', 'carousel_vertical', "
        "'grid', or 'single_button'.\n"
        "   - Use 'carousel_horizontal' when the active popup box shows ONLY ONE item flanked by '<' and '>' arrows.\n"
        "   - Use 'carousel_vertical' when the active popup box shows ONLY ONE item flanked by up/down arrows, OR when a vertical menu panel has an up/down scroll arrow/triangle indicating more off-screen items and scrolls items through a fixed highlighted center slot (even if 1-2 dimmed neighbor items peek above/below).\n"
        "4) has_carousel_arrows: true if the currently focused box/panel has '<'/'>' or up/down scroll arrows/triangles indicating more off-screen items can be scrolled, else false.\n"
        "5) active_panel_box: [x0, y0, x1, y1] integer 0..100% bounding box tightly covering the active popup/carousel box (or the single focused center slot when scrolling through a vertical/horizontal reel, excluding dimmed neighbor items above/below, the persistent bottom/root bar, and any dimmed parent popup box), or null if the whole screen is one flat menu.\n"
        "6) highlighted_index: 0-based index of the currently highlighted/focused option in items.\n"
        "7) highlighted_label: exact label string of the currently highlighted option (or empty string).\n"
        "8) items: ordered list of every visible selectable menu option (ALWAYS include the text inside the active popup/carousel box!):\n"
        "   - label: exact letter-for-letter text (fix garbled OCR visually, strip decorative '<'/'>' arrows, do NOT invent words).\n"
        "   - kind: 'play_main', 'submenu_extras', 'submenu_deleted_scenes', 'submenu_episodes', "
        "'extra_clip', 'deleted_scene', 'trailer', 'episode', 'commentary', 'scenes_chapters', "
        "'setup_audio', 'gallery', 'game_or_interactive', 'search', 'back_or_nav', 'next_page', 'other'.\n"
        "   - is_persistent_nav: true if this button belongs ONLY to an unfocused persistent bottom/root navigation bar "
        "OR a dimmed parent box in a stacked popup (e.g. when '< Play All >' is stacked above dimmed 'Sneak Peek' above 'EXTRAS', "
        "ONLY 'Play All' has is_persistent_nav=false), false for the currently active/topmost menu/panel itself.\n"
        "   - x, y: integer 0..100% center coordinates.\n"
        f"   - suggested_plex_folder: null or one of {json.dumps(ALLOWED_EXTRA_FOLDERS)}\n\n"
        "Return ONLY JSON:\n"
        '{"menu_type": str, "menu_title": str, '
        '"layout": "horizontal"|"vertical"|"carousel_horizontal"|"carousel_vertical"|"grid"|"single_button", '
        '"has_carousel_arrows": bool, "active_panel_box": [int,int,int,int]|null, '
        '"highlighted_index": int, "highlighted_label": str, '
        '"items": [{"label": str, "kind": str, "is_persistent_nav": bool, '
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
        )

    items = parsed.get("items") or []
    if not isinstance(items, list):
        items = []
    clean_items: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        lbl = clean_carousel_label(str(it.get("label") or ""))
        if not lbl:
            continue
        copy_it = dict(it)
        copy_it["label"] = lbl
        clean_items.append(copy_it)

    hl_idx = int(parsed.get("highlighted_index") or 0)
    hl_label_raw = clean_carousel_label(str(parsed.get("highlighted_label") or ""))
    if hl_label_raw and clean_items:
        item_labels = [str(it["label"]) for it in clean_items]
        matched_hl = _match_candidate_label(hl_label_raw, item_labels)
        if matched_hl:
            for i, il in enumerate(item_labels):
                if il.lower() == matched_hl.lower():
                    hl_idx = i
                    break

    raw_box = parsed.get("active_panel_box")
    panel_box: list[float] | None = None
    if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
        try:
            bx0, by0, bx1, by1 = [float(v) for v in raw_box]
            if bx1 > bx0 + 5.0 and by1 > by0 + 4.0:
                panel_box = [
                    max(0.0, min(100.0, bx0)),
                    max(0.0, min(100.0, by0)),
                    max(0.0, min(100.0, bx1)),
                    max(0.0, min(100.0, by1)),
                ]
        except (TypeError, ValueError):
            panel_box = None

    return {
        "menu_type": str(parsed.get("menu_type") or "other").strip().lower(),
        "menu_title": clean_carousel_label(str(parsed.get("menu_title") or menu_path or "Menu")),
        "layout": str(parsed.get("layout") or "horizontal").strip().lower(),
        "has_carousel_arrows": bool(parsed.get("has_carousel_arrows")),
        "active_panel_box": panel_box,
        "highlighted_index": max(0, min(hl_idx, max(0, len(clean_items) - 1))),
        "highlighted_label": hl_label_raw,
        "items": clean_items,
    }


def _crop_pct(img: Image.Image, box_pct: tuple[float, float, float, float]) -> Image.Image:
    w, h = img.size
    x0 = max(0, min(w - 1, int(round(box_pct[0] * w / 100.0))))
    y0 = max(0, min(h - 1, int(round(box_pct[1] * h / 100.0))))
    x1 = max(x0 + 1, min(w, int(round(box_pct[2] * w / 100.0))))
    y1 = max(y0 + 1, min(h, int(round(box_pct[3] * h / 100.0))))
    return img.crop((x0, y0, x1, y1))


def _looks_like_noisy_ocr(text: str) -> bool:
    """Return True when a short OCR string likely contains stylized-font misreads."""
    s = (text or "").strip()
    if not s or len(s) < 3:
        return True
    if "\ufffd" in s:
        return True
    if re.search(r"[:_|~`^\\=/'\"]{1,}$", s) or re.search(r"[~`|\\/]|[:;]\.|\s[-–—]\s*&", s):
        return True
    if s.count("(") != s.count(")") or s.count("[") != s.count("]"):
        return True
    if re.match(r"^\d{2,}\s+[A-Z]", s):
        return True
    # Uppercase word with stray trailing lowercase letter (e.g. 'TOUCHt'), internal glitch ('BOOkMRRKS'),
    # or stray digit embedded inside letters (e.g. 'Vv1RRT', excluding 2D/3D/4K/1st/2nd/3rd/20th)
    for tok in re.findall(r"[A-Za-z0-9]+", s):
        if re.search(r"[A-Za-z]\d|\d[A-Za-z]", tok) and not re.match(r"^(?:\d+[DK]|\d+(?:st|nd|rd|th))$", tok, re.IGNORECASE):
            return True
        if len(tok) >= 4 and re.search(r"[A-Z]{3,}[a-z]$", tok) and not tok.endswith("s"):
            return True
        if len(tok) >= 4 and re.search(r"[A-Z]{2,}[a-z][A-Z]{2,}", tok):
            return True
        # 5+ consecutive consonants in an all-caps token (e.g. 'RCSDFROM', 'LIONSGRTS')
        if tok.isalpha() and tok.isupper() and re.search(r"[BCDFGHJKLMNPQRSTVWXYZ]{5,}", tok):
            return True
    # Broken initialism like 'F.AS.T' (dot next to 2+ uppercase letters)
    if re.search(r"\.[A-Z]{2,}(?:\.|$)", s):
        return True
    return False


def _refine_slot_label_with_ai(
    crop: Image.Image,
    ocr_hint: str,
    *,
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    log_cb: LogCallback | None = None,
    bright_only: bool = False,
) -> str:
    """Ask the vision LLM to transcribe a single tightly cropped menu-slot image."""
    import base64
    from io import BytesIO

    up = crop
    if up.width < 320 and up.height < 160:
        up = up.resize((up.width * 2, up.height * 2), Image.Resampling.LANCZOS)
    buf = BytesIO()
    up.save(buf, format="JPEG", quality=90)
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    sys_prompt = "Transcribe the exact visible menu item title in this cropped Blu-ray menu slot. Output ONLY JSON."
    bright_note = (
        " If multiple stacked items are visible (e.g. a scrolling vertical list), transcribe ONLY the crisp bright "
        "highlighted item (typically bright white, often framed by horizontal divider lines) and ignore dimmed gray/orange "
        "neighbor rows above or below.\n"
        if bright_only
        else ""
    )
    usr_prompt = (
        f"Noisy OCR hint: {ocr_hint!r}\n"
        "Return the exact clean text shown inside this highlighted slot (ignore decorative arrows, fix any OCR typos, do not invent words).\n"
        f"{bright_note}"
        'Return ONLY JSON: {"label": str}'
    )
    try:
        chosen = (provider or "ollama").strip().lower()
        if chosen == "gemini" and gemini_api_key.strip():
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                            {"text": f"{sys_prompt}\n\n{usr_prompt}"},
                        ]
                    }
                ],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            }
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(url, headers={"x-goog-api-key": gemini_api_key.strip()}, json=payload)
                resp.raise_for_status()
                body = resp.json()
            raw = body.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            parsed = extract_json_object(raw)
        else:
            parsed = call_ollama_chat_json(
                base_url=ollama_base_url,
                model=ollama_model,
                system_prompt=sys_prompt,
                user_prompt=usr_prompt,
                images_b64=[img_b64],
                api_key=ollama_api_key,
                temperature=0.0,
                log_cb=log_cb,
                stage="disc_menu",
            )
        cleaned = clean_carousel_label(str(parsed.get("label") or ""))
        return cleaned if cleaned else ocr_hint
    except Exception:
        return ocr_hint


def _line_box_pct(ln: dict[str, Any], pad: float = 0.0) -> tuple[float, float, float, float]:
    """Return a clamped (x0, y0, x1, y1) box in 0..100% coordinates for an OCR line dict."""
    lx0 = float(ln.get("x0", ln.get("x", 0.0)))
    ly0 = float(ln.get("y0", ln.get("y", 0.0)))
    lx1 = float(ln.get("x1", ln.get("x", 0.0)))
    ly1 = float(ln.get("y1", ln.get("y", 0.0)))
    if lx1 <= lx0:
        lx0, lx1 = lx0 - 4.0, lx1 + 4.0
    if ly1 <= ly0:
        ly0, ly1 = ly0 - 2.0, ly1 + 2.0
    return (
        max(0.0, lx0 - pad),
        max(0.0, ly0 - pad),
        min(100.0, lx1 + pad),
        min(100.0, ly1 + pad),
    )


def _ocr_box_lum_stats(
    rgb: Image.Image,
    box_pct: tuple[float, float, float, float],
) -> tuple[float, float, float, tuple[float, float, float]]:
    """Return ``(white_frac, p95_lum, p50_lum, mean_rgb_at_p95)`` for a 0..100% crop."""
    sub = _crop_pct(rgb, box_pct)
    raw = sub.tobytes()
    n = len(raw) // 3
    if n == 0:
        return (0.0, 0.0, 0.0, (0.0, 0.0, 0.0))
    lums = [0.0] * n
    white = 0
    for i in range(n):
        r = raw[i * 3]
        g = raw[i * 3 + 1]
        b = raw[i * 3 + 2]
        lums[i] = 0.299 * r + 0.587 * g + 0.114 * b
        if r > 210 and g > 210 and b > 210:
            white += 1
    sorted_lums = sorted(lums)
    p50 = sorted_lums[(n - 1) // 2]
    p95 = sorted_lums[int((n - 1) * 0.95)]
    sr = sg = sb = cnt = 0
    for i, lv in enumerate(lums):
        if lv >= p95:
            sr += raw[i * 3]
            sg += raw[i * 3 + 1]
            sb += raw[i * 3 + 2]
            cnt += 1
    mean_rgb = (sr / cnt, sg / cnt, sb / cnt) if cnt else (0.0, 0.0, 0.0)
    return (white / n, p95, p50, mean_rgb)


def _find_bright_white_ocr_clusters(
    img: Image.Image,
    ocr_lines: list[dict[str, Any]],
    *,
    y_min: float = 22.0,
    y_max: float = 82.0,
    exclude_labels: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Find crisp bright-white text clusters (e.g. focused vertical-reel slots) inside ``[y_min, y_max]``."""
    if not ocr_lines:
        return []
    rgb = img.convert("RGB")
    if rgb.width < 10 or rgb.height < 10:
        return []
    excl_keys = {_norm_key(lbl) for lbl in (exclude_labels or set()) if _norm_key(lbl)}
    bright: list[dict[str, Any]] = []
    for ln in ocr_lines:
        txt = clean_carousel_label(str(ln.get("text") or ""))
        if not txt or not _norm_key(txt):
            continue
        x0, y0, x1, y1 = _line_box_pct(ln, pad=0.0)
        cy = (y0 + y1) / 2.0
        if not (y_min <= cy <= y_max):
            continue
        wf, p95, p50, _ = _ocr_box_lum_stats(rgb, (x0, y0, x1, y1))
        if p95 >= 215.0 and wf >= 0.03 and p50 <= 195.0:
            bright.append(
                {
                    "line": ln,
                    "text": txt,
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                    "cx": (x0 + x1) / 2.0,
                    "cy": cy,
                    "wf": wf,
                    "p95": p95,
                }
            )
    if not bright:
        return []
    bright.sort(key=lambda b: (b["y0"], b["x0"]))
    clusters: list[dict[str, Any]] = []
    for b in bright:
        best_cl: dict[str, Any] | None = None
        best_gap = 999.0
        for cl in clusters:
            v_gap = b["y0"] - cl["y1"]
            horiz_ok = (b["x0"] <= cl["x1"] + 6.0 and b["x1"] >= cl["x0"] - 6.0) or abs(b["cx"] - cl["cx"]) <= 16.0
            if -2.0 <= v_gap <= 4.5 and horiz_ok and v_gap < best_gap:
                best_gap = v_gap
                best_cl = cl
        if best_cl is not None:
            best_cl["items"].append(b)
            best_cl["x0"] = min(best_cl["x0"], b["x0"])
            best_cl["y0"] = min(best_cl["y0"], b["y0"])
            best_cl["x1"] = max(best_cl["x1"], b["x1"])
            best_cl["y1"] = max(best_cl["y1"], b["y1"])
            best_cl["cx"] = (best_cl["x0"] + best_cl["x1"]) / 2.0
            best_cl["cy"] = (best_cl["y0"] + best_cl["y1"]) / 2.0
        else:
            clusters.append(
                {
                    "items": [b],
                    "x0": b["x0"],
                    "y0": b["y0"],
                    "x1": b["x1"],
                    "y1": b["y1"],
                    "cx": b["cx"],
                    "cy": b["cy"],
                }
            )
    out: list[dict[str, Any]] = []
    for cl in clusters:
        items = cl["items"]
        text = clean_carousel_label(" ".join(it["text"] for it in items))
        if not text or _norm_key(text) in excl_keys:
            continue
        mean_wf = sum(it["wf"] for it in items) / len(items)
        max_p95 = max(it["p95"] for it in items)
        out.append(
            {
                "lines": [it["line"] for it in items],
                "text": text,
                "x0": cl["x0"],
                "y0": cl["y0"],
                "x1": cl["x1"],
                "y1": cl["y1"],
                "cx": cl["cx"],
                "cy": cl["cy"],
                "mean_wf": mean_wf,
                "max_p95": max_p95,
            }
        )
    out.sort(key=lambda c: (round(c["mean_wf"] * c["max_p95"], 1), -abs(c["cy"] - 48.0), len(c["lines"])), reverse=True)
    return out


def _filter_bright_ocr_lines(
    crop_img: Image.Image,
    lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only the crisp highlighted OCR lines inside a vertical-reel crop, dropping dimmed neighbors."""
    if len(lines) < 2:
        return lines
    rgb = crop_img.convert("RGB")
    if rgb.width < 10 or rgb.height < 10:
        return lines
    scored: list[tuple[dict[str, Any], float, float]] = []
    for ln in lines:
        wf, p95, _p50, _ = _ocr_box_lum_stats(rgb, _line_box_pct(ln, pad=0.0))
        scored.append((ln, wf, p95))
    best_p95 = max(s[2] for s in scored)
    min_p95 = min(s[2] for s in scored)
    best_wf = max(s[1] for s in scored)
    if best_p95 >= 215.0 and best_wf >= 0.03:
        kept = [ln for ln, wf, p95 in scored if p95 >= best_p95 - 40.0 and wf >= max(0.015, best_wf * 0.20)]
        if kept:
            return kept
    elif best_p95 >= 190.0 and min_p95 <= best_p95 - 55.0:
        kept = [ln for ln, _wf, p95 in scored if p95 >= best_p95 - 40.0]
        if kept:
            return kept
    return lines


def _detect_highlighted_by_ocr_pixels(
    img: Image.Image,
    ocr_lines: list[dict[str, Any]],
    candidate_labels: list[str],
    match_fn: Callable[[str, list[str]], str | None] | None = None,
) -> str | None:
    """Detect the highlighted button deterministically from pixel brightness/color inside OCR boxes.

    Works on static and rotating bars/lists (uses live OCR coordinates). Returns ``None`` when
    fewer than 2 candidates are matched or no button stands out clearly, so the caller can fall
    back to vision-LLM highlight identification.
    """
    if not ocr_lines or len(candidate_labels) < 2:
        return None
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w < 10 or h < 10:
        return None

    def _box_stats(box_pct: tuple[float, float, float, float]) -> tuple[float, float, tuple[float, float, float]]:
        wf, p95, _p50, mean_rgb = _ocr_box_lum_stats(rgb, box_pct)
        return (wf, p95, mean_rgb)

    # Match OCR lines to candidate labels (group multi-line labels into one merged bbox per candidate)
    cand_boxes: dict[str, list[float]] = {}
    unmatched_white = 0.0
    used_lines: set[int] = set()
    for li, ln in enumerate(ocr_lines):
        txt = clean_carousel_label(str(ln.get("text") or ""))
        if not txt:
            continue
        matched: str | None = match_fn(txt, candidate_labels) if match_fn else None
        if matched is None:
            kl = _norm_key(txt)
            if len(kl) >= 3:
                best_c: str | None = None
                best_r = 0.0
                for c in candidate_labels:
                    kc = _norm_key(c)
                    if not kc:
                        continue
                    r = difflib.SequenceMatcher(None, kl, kc).ratio()
                    if kl in kc and len(kl) >= 4:
                        r = max(r, 0.65)
                    if r > best_r:
                        best_r = r
                        best_c = c
                if best_c is not None and best_r >= 0.48:
                    matched = best_c
        lx0 = float(ln.get("x0", ln.get("x", 0.0)))
        ly0 = float(ln.get("y0", ln.get("y", 0.0)))
        lx1 = float(ln.get("x1", ln.get("x", 0.0)))
        ly1 = float(ln.get("y1", ln.get("y", 0.0)))
        if lx1 <= lx0:
            lx0, lx1 = max(0.0, lx0 - 4.0), min(100.0, lx1 + 4.0)
        if ly1 <= ly0:
            ly0, ly1 = max(0.0, ly0 - 2.0), min(100.0, ly1 + 2.0)
        if matched is not None:
            used_lines.add(li)
            cur = cand_boxes.get(matched)
            if cur is None:
                cand_boxes[matched] = [lx0, ly0, lx1, ly1]
            else:
                cur[0] = min(cur[0], lx0)
                cur[1] = min(cur[1], ly0)
                cur[2] = max(cur[2], lx1)
                cur[3] = max(cur[3], ly1)
        else:
            wf, _, _ = _box_stats((max(0.0, lx0 - 1.5), max(0.0, ly0 - 1.5), min(100.0, lx1 + 1.5), min(100.0, ly1 + 1.5)))
            unmatched_white = max(unmatched_white, wf)

    if len(cand_boxes) < 2:
        return None

    stats: list[tuple[str, float, float, tuple[float, float, float]]] = []
    for lbl, b in cand_boxes.items():
        pad_box = (max(0.0, b[0] - 1.5), max(0.0, b[1] - 1.5), min(100.0, b[2] + 1.5), min(100.0, b[3] + 1.5))
        wf, p95, mrgb = _box_stats(pad_box)
        stats.append((lbl, wf, p95, mrgb))

    # 1) Crisp bright-white text/highlight outlier (beats dim/orange/gold/translucent buttons)
    by_white = sorted(stats, key=lambda s: (s[1], s[2]), reverse=True)
    top_lbl, top_w, top_p95, _ = by_white[0]
    sec_w, sec_p95 = by_white[1][1], by_white[1][2]
    all_matched = len(cand_boxes) == len(candidate_labels)
    if (
        top_w >= 0.02
        and top_w >= max(0.015, sec_w * 3.0)
        and top_p95 >= sec_p95 + 12.0
        and (all_matched or top_w > unmatched_white * 1.15)
    ):
        return top_lbl

    # 2) Color-outlier highlight (e.g. one yellow/red/green button among 2+ white/gray buttons)
    if len(stats) >= 3 and all_matched:
        dists: list[tuple[float, str]] = []
        for i, (lbl, _wf, _p95, rgb_i) in enumerate(stats):
            others = [stats[j][3] for j in range(len(stats)) if j != i]
            med = tuple(sorted(o[c] for o in others)[len(others) // 2] for c in range(3))
            d = sum((rgb_i[c] - med[c]) ** 2 for c in range(3)) ** 0.5
            dists.append((d, lbl))
        dists.sort(reverse=True)
        if dists[0][0] >= 65.0 and dists[0][0] >= dists[1][0] * 2.2:
            return dists[0][1]

    return None


def _merge_wrapped_bar_items(raw_items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Merge 2-3 line wrapped labels split into stacked items along a compact top/bottom nav bar.

    For example, a bottom bar where ``'MARKETING'`` (y=84) and ``'GALLERY'`` (y=90) share x=72
    (separated by a decorative arrow line) is merged back into a single ``'MARKETING GALLERY'``
    button so highlight detection and skip-label checks do not treat the lower line separately.
    """
    if len(raw_items) < 3:
        return raw_items, False
    coords: list[tuple[int, float, float, dict[str, Any]]] = []
    for i, it in enumerate(raw_items):
        if it.get("x") is None or it.get("y") is None:
            return raw_items, False
        try:
            coords.append((i, float(it["x"]), float(it["y"]), it))
        except (TypeError, ValueError):
            return raw_items, False
    xs = [c[1] for c in coords]
    ys = [c[2] for c in coords]
    in_bottom_bar = min(ys) >= 70.0
    in_top_bar = max(ys) <= 22.0
    if not (in_bottom_bar or in_top_bar):
        return raw_items, False
    if (max(ys) - min(ys)) > 12.0 or (max(xs) - min(xs)) < 25.0:
        return raw_items, False

    coords.sort(key=lambda c: (c[1], c[2]))
    columns: list[list[tuple[int, float, float, dict[str, Any]]]] = []
    for entry in coords:
        _, ex, ey, _ = entry
        placed = False
        for col in columns:
            col_cx = sum(c[1] for c in col) / len(col)
            if abs(ex - col_cx) <= 8.0:
                col_ys = sorted(c[2] for c in col)
                if any(abs(ey - cy) < 1.5 for cy in col_ys):
                    continue
                if (ey - col_ys[-1]) <= 9.0 and (col_ys[0] - ey) <= 9.0 and len(col) < 3:
                    col.append(entry)
                    placed = True
                    break
        if not placed:
            columns.append([entry])

    did_merge = any(len(col) >= 2 for col in columns)
    if not did_merge or len(columns) < 2:
        return raw_items, False

    merged: list[dict[str, Any]] = []
    for col in sorted(columns, key=lambda c: sum(p[1] for p in c) / len(c)):
        col.sort(key=lambda p: p[2])
        if len(col) == 1:
            merged.append(dict(col[0][3]))
            continue
        base = dict(col[0][3])
        parts = [str(p[3].get("label") or "").strip() for p in col if str(p[3].get("label") or "").strip()]
        base["label"] = clean_carousel_label(" ".join(parts))
        base["x"] = round(sum(p[1] for p in col) / len(col), 1)
        base["y"] = round(sum(p[2] for p in col) / len(col), 1)
        kinds = [str(p[3].get("kind") or "extra_clip").strip().lower() for p in col]
        if "play_main" in kinds:
            base["kind"] = "play_main"
        elif kinds[0] in _BD_SKIP_KINDS:
            non_skip = next((k for k in kinds[1:] if k not in _BD_SKIP_KINDS), None)
            if non_skip:
                base["kind"] = non_skip
        base["is_persistent_nav"] = any(bool(p[3].get("is_persistent_nav")) for p in col)
        merged.append(base)
    return merged, True


def _derive_panel_box(
    active_items: list[dict[str, Any]],
    persistent_items: list[dict[str, Any]],
    ocr_lines: list[dict[str, Any]],
    ai_box: list[float] | None,
    *,
    exclude_labels: set[str] | None = None,
    parent_panel_box: tuple[float, float, float, float] | None = None,
    axis: str = "horizontal",
) -> tuple[float, float, float, float]:
    """Compute a 0..100% crop box anchored to real OCR text (never trusting drifted AI boxes)."""
    excl_keys = {_norm_key(lbl) for lbl in (exclude_labels or set()) if _norm_key(lbl)}
    p_cx = (parent_panel_box[0] + parent_panel_box[2]) / 2.0 if parent_panel_box else None
    p_cy = (parent_panel_box[1] + parent_panel_box[3]) / 2.0 if parent_panel_box else None
    is_vert_reel = axis == "vertical" and len(active_items) >= 2

    first_lbl = str(active_items[0].get("label") or "") if active_items else ""
    first_words = {w for w in re.findall(r"[a-z0-9]{3,}", first_lbl.lower())}
    first_x = float(active_items[0].get("x") or 0.0) if (active_items and active_items[0].get("x") is not None) else None
    first_y = float(active_items[0].get("y") or 0.0) if (active_items and active_items[0].get("y") is not None) else None
    first_is_excl = _norm_key(first_lbl) in excl_keys

    # Collect OCR lines that are not persistent/ancestor labels and (for stacked popups) sit outside parent
    cand_ocr: list[dict[str, Any]] = []
    for ln in ocr_lines:
        txt = str(ln.get("text") or "").strip()
        k = _norm_key(txt)
        if not k or k in excl_keys:
            continue
        lx, ly = float(ln.get("x", 0.0)), float(ln.get("y", 0.0))
        if (persistent_items or first_is_excl) and ly >= 85.0:
            continue
        if parent_panel_box is not None and p_cy is not None and p_cx is not None:
            if ly >= p_cy - 6.0 or abs(lx - p_cx) > 32.0:
                continue
        cand_ocr.append(ln)

    matched_ocr: list[dict[str, Any]] = []
    if cand_ocr and first_words and not first_is_excl:
        matched_ocr = [
            ln for ln in cand_ocr
            if any(w in str(ln.get("text") or "").lower() for w in first_words)
        ]
    if not matched_ocr and cand_ocr and first_x is not None and first_y is not None and not first_is_excl:
        matched_ocr = [
            ln for ln in cand_ocr
            if abs(float(ln.get("x", 0.0)) - first_x) <= 22.0 and abs(float(ln.get("y", 0.0)) - first_y) <= 15.0
        ]
    if not matched_ocr and cand_ocr:
        if first_is_excl or is_vert_reel:
            # Exclude top title logo/header lines (y < 22%) and bottom bar (y >= 82%), then pick a
            # single compact cluster near the active parent button's x column so unrelated logo text
            # across the screen (or peeking neighbor slots) doesn't stretch the crop box.
            pool = [ln for ln in cand_ocr if 22.0 <= float(ln.get("y", 0.0)) < 82.0] or cand_ocr
            if first_x is not None and len(pool) > 1:
                col = [ln for ln in pool if abs(float(ln.get("x", 0.0)) - first_x) <= 22.0]
                if col:
                    pool = col
            if axis == "vertical":
                anchor = min(pool, key=lambda ln: float(ln.get("y", 0.0)))
            elif first_x is not None:
                anchor = min(pool, key=lambda ln: abs(float(ln.get("x", 0.0)) - first_x))
            else:
                anchor = pool[0]
            ax, ay = float(anchor.get("x", 0.0)), float(anchor.get("y", 0.0))
            c_dy = 6.0 if axis == "vertical" else 11.0
            c_dx = 14.0 if axis == "vertical" else 18.0
            matched_ocr = [
                ln for ln in pool
                if abs(float(ln.get("x", 0.0)) - ax) <= c_dx and abs(float(ln.get("y", 0.0)) - ay) <= c_dy
            ] or [anchor]
        else:
            matched_ocr = cand_ocr

    if matched_ocr:
        ox0 = min(float(ln.get("x0", ln.get("x", 0.0))) for ln in matched_ocr)
        oy0 = min(float(ln.get("y0", ln.get("y", 0.0))) for ln in matched_ocr)
        ox1 = max(float(ln.get("x1", ln.get("x", 0.0))) for ln in matched_ocr)
        oy1 = max(float(ln.get("y1", ln.get("y", 0.0))) for ln in matched_ocr)
        cx = (ox0 + ox1) / 2.0
        cy = (oy0 + oy1) / 2.0
        # Include any adjacent OCR line stacked tightly inside the same box (e.g. short middle line).
        # For vertical scrolling reels with peeking neighbor items, keep the merge tight so the
        # dimmed previous/next slot above or below is not absorbed into the focused slot crop.
        merge_dy = 6.0 if is_vert_reel else 11.0
        merge_dx = 12.0 if is_vert_reel else 18.0
        for ln in cand_ocr:
            lx, ly = float(ln.get("x", 0.0)), float(ln.get("y", 0.0))
            if abs(lx - cx) <= merge_dx and abs(ly - cy) <= merge_dy:
                ox0 = min(ox0, float(ln.get("x0", lx)))
                oy0 = min(oy0, float(ln.get("y0", ly)))
                ox1 = max(ox1, float(ln.get("x1", lx)))
                oy1 = max(oy1, float(ln.get("y1", ly)))
        cx = (ox0 + ox1) / 2.0
        cy = (oy0 + oy1) / 2.0
        if parent_panel_box is not None and p_cx is not None and abs(cx - p_cx) <= 20.0:
            x0 = min(parent_panel_box[0], max(0.0, ox0 - 7.0))
            x1 = max(parent_panel_box[2], min(100.0, ox1 + 7.0))
        elif is_vert_reel:
            x0 = max(0.0, min(ox0 - 5.0, cx - 12.0))
            x1 = min(100.0, max(ox1 + 5.0, cx + 12.0))
        else:
            x0 = max(0.0, min(ox0 - 7.0, cx - 15.0))
            x1 = min(100.0, max(ox1 + 7.0, cx + 15.0))
        if is_vert_reel:
            ref_y = cy if first_is_excl else (first_y if first_y is not None else cy)
            neighbor_dys = [
                abs(float(it.get("y")) - ref_y)
                for it in active_items[1:]
                if it.get("y") is not None
                and _norm_key(str(it.get("label") or "")) not in excl_keys
                and 6.0 <= abs(float(it.get("y")) - ref_y) <= 28.0
            ]
            for ln in cand_ocr:
                lx, ly = float(ln.get("x", 0.0)), float(ln.get("y", 0.0))
                if abs(lx - cx) <= 15.0 and 6.5 <= abs(ly - cy) <= 25.0:
                    neighbor_dys.append(abs(ly - cy))
            half_gap = max(5.8, min(8.5, (min(neighbor_dys) / 2.0) if neighbor_dys else 6.8))
            y0 = max(0.0, cy - half_gap)
            y1 = min(100.0, cy + half_gap)
        else:
            # Ensure at least 22% height symmetrically around cy so 2-3 line items aren't clipped
            y0 = max(0.0, min(oy0 - 5.0, cy - 11.0))
            y1 = min(100.0, max(oy1 + 5.0, cy + 11.0))
    else:
        # Validate ai_box before trusting it (reject tiny corner hallucinations)
        ai_ok = False
        if ai_box is not None:
            bx0, by0, bx1, by1 = ai_box
            bw, bh = bx1 - bx0, by1 - by0
            bcx, bcy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
            if 10.0 <= bw <= 85.0 and 8.0 <= bh <= 50.0:
                if first_x is None or first_y is None or (abs(bcx - first_x) <= 28.0 and abs(bcy - first_y) <= 22.0):
                    ai_ok = True
        if ai_ok and ai_box is not None:
            x0 = max(0.0, ai_box[0] - 3.0)
            y0 = max(0.0, ai_box[1] - 3.0)
            x1 = min(100.0, ai_box[2] + 3.0)
            y1 = min(100.0, ai_box[3] + 3.0)
        elif active_items and first_x is not None and first_y is not None and not first_is_excl:
            x0 = max(0.0, first_x - 16.0)
            x1 = min(100.0, first_x + 16.0)
            y0 = max(0.0, first_y - 11.0)
            y1 = min(100.0, first_y + 11.0)
        else:
            return (10.0, 10.0, 90.0, 82.0)

    # Keep stacked popup strictly above dimmed parent center
    if parent_panel_box is not None and p_cy is not None and y0 < p_cy - 6.0:
        max_y1 = p_cy - 10.0
        if y1 > max_y1:
            y1 = max(y0 + 10.0, max_y1)
            if y1 - y0 < 21.0:
                y0 = max(0.0, y1 - 21.0)

    # Keep the crop strictly above a separate persistent bottom bar
    if persistent_items:
        p_ys = [float(it.get("y") or 92.0) for it in persistent_items]
        if p_ys and min(p_ys) >= 82.0 and y0 < min(p_ys) - 10.0:
            y1 = min(y1, min(p_ys) - 5.0)
            if not is_vert_reel and y1 - y0 < 20.0:
                y0 = max(0.0, y1 - 21.0)
    if y1 <= y0 + 5.0:
        y0 = max(0.0, y1 - 18.0)
    return (round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))


def crawl_bluray_menus(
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
    player_factory: Callable[[], BlurayPlayerProtocol] | None = None,
    ai_analyzer: Callable[[Image.Image, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    highlight_identifier: Callable[[Image.Image, list[str], list[dict[str, Any]]], str | None] | None = None,
    ocr_fn: Callable[[Image.Image], list[dict[str, Any]]] | None = None,
    bd_debug_file: Path | None = None,
    dll_dir: Path | None = None,
    makemkv_dir: Path | None = None,
    cancel_event: threading.Event | None = None,
    max_duration_sec: float = 900.0,
    max_stall_sec: float = 180.0,
) -> tuple[list[DvdMenuEntry], list[dict[str, Any]]]:
    """Open a Blu-ray headlessly, map each menu layer with OCR + AI, and crawl depth-first."""
    from mkvautomation.dvd_menu_crawler import (
        _CHAPTER_RANGE_RE,
        _DISCLAIMER_LABEL_RE,
        _GENERIC_PLAY_ALL_RE,
        _is_mostly_black,
        _match_candidate_label,
        _save_thumb,
        find_language_gate_english_index,
        format_duration,
        identify_highlighted_item_with_ai,
        normalize_extra_folder,
        ocr_menu_screen,
    )

    _check_cancel(cancel_event)
    if log_cb:
        log_cb(
            f"Opening Blu-ray menus headlessly via libvlc for '{drive_root}'...",
            f"crawl_bluray_menus drive={drive_root} provider={provider} max_screens={max_screens} max_depth={max_depth}",
            "info",
            "disc_menu",
        )
    if progress_cb:
        progress_cb({"pct": 5.0, "message": "Opening Blu-ray menus (VLC + MakeMKV/BD-J)...", "entries_found": 0})

    def _run_default_ocr(im: Image.Image) -> list[dict[str, Any]]:
        return ocr_menu_screen(im, cancel_event=cancel_event)

    run_ocr = ocr_fn or _run_default_ocr

    def _default_analyzer(img: Image.Image, mpath: str, ocr_lines: list[dict[str, Any]]) -> dict[str, Any]:
        return analyze_bluray_menu_screen_with_ai(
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
        )

    def _default_hl(img: Image.Image, candidates: list[str], ocr_lines: list[dict[str, Any]]) -> str | None:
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
            ocr_lines=ocr_lines or None,
        )

    analyzer = ai_analyzer or _default_analyzer
    hl_fn = highlight_identifier or _default_hl

    def _default_player() -> HeadlessBlurayPlayer:
        p = HeadlessBlurayPlayer(
            vlc_path=vlc_path,
            bd_debug_file=bd_debug_file,
            dll_dir=dll_dir,
            makemkv_dir=makemkv_dir,
            cancel_event=cancel_event,
            log_cb=log_cb,
        )
        p.open(drive_root)
        return p

    entries: list[DvdMenuEntry] = []
    screens: list[dict[str, Any]] = []
    seen_entry_keys: set[tuple[str, int, str]] = set()
    visited_menu_keys: set[tuple[str, tuple[str, ...]]] = set()
    visited_carousel_sigs: list[set[str]] = []
    root_labels: set[str] = set()
    root_items_ref: list[str] = []
    crawled_menu_count = 0
    crawl_started_t = time.monotonic()
    last_progress_t = crawl_started_t
    budget_stop_reason = ""

    def _mark_progress() -> None:
        nonlocal last_progress_t
        last_progress_t = time.monotonic()

    def _budget_exceeded() -> bool:
        nonlocal budget_stop_reason
        if budget_stop_reason:
            return True
        now = time.monotonic()
        if max_duration_sec > 0 and (now - crawl_started_t) >= max_duration_sec:
            budget_stop_reason = f"maximum menu crawl time ({int(max_duration_sec)}s)"
        elif max_stall_sec > 0 and crawled_menu_count > 0 and (now - last_progress_t) >= max_stall_sec:
            budget_stop_reason = f"{int(max_stall_sec)}s with no new menu items or screens"
        if budget_stop_reason and log_cb:
            log_cb(
                f"Stopping Blu-ray menu crawl after reaching {budget_stop_reason}; keeping {len(entries)} item(s) found so far.",
                f"reason={budget_stop_reason!r} screens={crawled_menu_count} entries={len(entries)}",
                "warn",
                "disc_menu",
            )
        return bool(budget_stop_reason)

    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    player_ctx = player_factory() if player_factory else _default_player()

    def _record_video(
        *,
        label: str,
        full_breadcrumb: str,
        kind: str,
        suggested_plex: str | None,
        vlc_title: int,
        vlc_chapter: int,
        meta: dict[str, Any],
        ln_ms: int,
        best_img: Image.Image | None,
        fallback_img: Image.Image,
        menu_thumb_id: str,
    ) -> None:
        dur_ms = int(meta.get("duration_ms") or ln_ms or 0)
        if dur_ms <= 0:
            return
        dur_sec = round(dur_ms / 1000.0, 3)
        dur_str = format_duration(dur_sec)
        playlist = str(meta.get("playlist") or "").lower()
        clips = list(meta.get("clips") or [])
        audio_count = meta.get("audio_count")
        sub_count = meta.get("sub_count")

        key_id = playlist or f"t{vlc_title}"
        dedupe_key = (key_id, int(round(dur_sec)), _norm_key(label))
        if dedupe_key in seen_entry_keys:
            return
        seen_entry_keys.add(dedupe_key)
        _mark_progress()

        folder = normalize_extra_folder(kind, label, suggested_plex, menu_path=full_breadcrumb)
        chosen_img = best_img if (best_img is not None and not _is_mostly_black(best_img)) else fallback_img
        vid_thumb_id = _save_thumb(chosen_img, prefix="menu_vid_")

        entry = DvdMenuEntry(
            label=label,
            menu_path=full_breadcrumb,
            kind=kind,
            suggested_folder=folder,
            vlc_title=max(1, vlc_title),
            vlc_chapter=vlc_chapter,
            duration_sec=dur_sec,
            duration_ms=dur_ms,
            duration_str=dur_str,
            source_playlist=playlist,
            source_clips=clips,
            audio_count=audio_count,
            sub_count=sub_count,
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
                "duration_ms": dur_ms,
                "duration_str": dur_str,
                "vlc_title": max(1, vlc_title),
                "source_playlist": playlist,
                "source_clips": clips,
                "kind": kind,
                "suggested_folder": folder,
                "matched_makemkv_title_id": None,
                "matched_filename": "",
            }
        )
        if log_cb:
            pl_tag = f" [{playlist}]" if playlist else f" [VLC Title {vlc_title}]"
            log_cb(
                f"Menu item '{label}' -> {dur_str}{pl_tag}",
                f"path={full_breadcrumb!r} kind={kind} folder={folder!r} ms={dur_ms} clips={clips[:3]} a={audio_count} s={sub_count}",
                "info",
                "disc_menu",
            )
        if progress_cb:
            progress_cb(
                {
                    "pct": min(95.0, 15.0 + len(entries) * 3.5),
                    "message": f"Mapped '{label}' ({dur_str})...",
                    "entries_found": len(entries),
                }
            )

    def _read_crop_text(
        player: BlurayPlayerProtocol,
        box_pct: tuple[float, float, float, float],
        *,
        bright_only: bool = False,
    ) -> str:
        for attempt in range(3):
            im = player.snapshot()
            crop = _crop_pct(im, box_pct)
            # Upscale tiny crops 2x when running real WinRT OCR to improve stylized-font accuracy
            candidates = [crop]
            if ocr_fn is None and crop.width < 360 and crop.height < 160:
                candidates = [
                    crop.resize((crop.width * 2, crop.height * 2), Image.Resampling.LANCZOS),
                    crop,
                ]
            for cimg in candidates:
                lines = run_ocr(cimg)
                if bright_only and ocr_fn is None and len(lines) >= 2:
                    lines = _filter_bright_ocr_lines(cimg, lines)
                joined = clean_carousel_label(" ".join(str(ln.get("text") or "") for ln in lines))
                if joined:
                    return joined
            if attempt < 2:
                time.sleep(0.35)
        return ""

    def _inspect_screen(
        player: BlurayPlayerProtocol,
        mpath: str,
        img_override: Image.Image | None = None,
        ocr_override: list[dict[str, Any]] | None = None,
    ) -> tuple[Image.Image, list[dict[str, Any]], dict[str, Any]]:
        img = img_override if img_override is not None else player.snapshot()
        ocr_lines = ocr_override if ocr_override is not None else run_ocr(img)
        if log_cb:
            preview = [f"{ln['text']}@({ln['x']:.0f},{ln['y']:.0f})" for ln in ocr_lines[:15]]
            log_cb(
                f"OCR detected {len(ocr_lines)} text line(s) on '{mpath}'.",
                f"ocr={preview}",
                "info",
                "disc_menu",
            )
        analysis = analyzer(img, mpath, ocr_lines)
        return img, ocr_lines, analysis

    def _filter_persistent(
        raw_items: list[dict[str, Any]],
        depth: int,
        ancestor_labels: set[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if depth == 0:
            return raw_items, []
        root_has_play = ("play" in root_labels) or ("play movie" in root_labels)
        active: list[dict[str, Any]] = []
        persistent: list[dict[str, Any]] = []
        for it in raw_items:
            lbl_s = str(it.get("label") or "").strip()
            lbl_low = lbl_s.lower()
            is_root_alias = (lbl_low in ("play", "play movie") and root_has_play)
            if bool(it.get("is_persistent_nav")) or (
                (lbl_low in root_labels or lbl_low in ancestor_labels or is_root_alias)
                and not _GENERIC_PLAY_ALL_RE.match(lbl_s)
            ):
                persistent.append(it)
            else:
                active.append(it)
        if active:
            return active, persistent
        return raw_items, []

    with player_ctx as player:  # type: ignore[attr-defined]
        if log_cb:
            log_cb(
                f"Reached Blu-ray Top Menu (title {player.top_menu_idx}).",
                f"top_menu={player.top_menu_idx} playlist={player.current_playlist!r} mpls_count={len(player.playlist_map)}",
                "info",
                "disc_menu",
            )

        def _ensure_at_root() -> bool:
            return player.return_to_top_menu()

        def _crawl_screen(
            cur_path: str,
            depth: int,
            ensure_parent: Callable[[], bool],
            parent_open_label: str = "",
            ancestor_labels: set[str] | None = None,
            parent_panel_box: tuple[float, float, float, float] | None = None,
            pre_img: Image.Image | None = None,
            pre_ocr: list[dict[str, Any]] | None = None,
            pre_analysis: dict[str, Any] | None = None,
            gate_hops: int = 0,
        ) -> None:
            nonlocal crawled_menu_count
            if crawled_menu_count >= max_screens or depth > max_depth or _budget_exceeded():
                return
            _check_cancel(cancel_event)

            if progress_cb:
                progress_cb(
                    {
                        "pct": min(90.0, 12.0 + crawled_menu_count * 8.0),
                        "message": f"Reading menu '{cur_path or 'Main Menu'}' with OCR + AI...",
                        "entries_found": len(entries),
                    }
                )

            if pre_analysis is not None and pre_img is not None:
                img, ocr_lines, analysis = pre_img, (pre_ocr or []), pre_analysis
            else:
                # At depth 0 (or when animated background obscures text), retry briefly if no items appear yet
                max_attempts = 4 if depth == 0 else 1
                img, ocr_lines, analysis = player.snapshot(), [], {}
                for attempt in range(max_attempts):
                    cand_img = pre_img if (attempt == 0 and pre_img is not None) else player.snapshot()
                    cand_ocr = run_ocr(cand_img)
                    if depth == 0 and len(cand_ocr) < 2 and pre_img is None:
                        for _ in range(2):
                            time.sleep(0.9)
                            alt_img = player.snapshot()
                            alt_ocr = run_ocr(alt_img)
                            if len(alt_ocr) > len(cand_ocr):
                                cand_img, cand_ocr = alt_img, alt_ocr
                    img, ocr_lines, analysis = _inspect_screen(
                        player, cur_path or "Main Menu", img_override=cand_img, ocr_override=cand_ocr
                    )
                    _check_cancel(cancel_event)
                    det_items = analysis.get("items") or []
                    det_mtype = str(analysis.get("menu_type") or "").lower()
                    has_real_btn = any(_MENU_KEYWORD_RE.search(str(it.get("label") or "")) for it in det_items)
                    if det_items and det_mtype != "video_playing" and (depth > 0 or has_real_btn or attempt + 1 >= max_attempts):
                        break
                    if attempt + 1 < max_attempts:
                        if log_cb:
                            log_cb(
                                f"Top Menu buttons not visible yet (attempt {attempt + 1}/{max_attempts}); waiting 5s...",
                                f"menu_type={analysis.get('menu_type')!r} ocr_count={len(ocr_lines)}",
                                "info",
                                "disc_menu",
                            )
                        time.sleep(5.0)
                        player.return_to_top_menu()

            menu_type = str(analysis.get("menu_type") or "other").strip().lower()
            menu_title = str(analysis.get("menu_title") or cur_path or "Main Menu").strip()
            layout = str(analysis.get("layout") or "horizontal").strip().lower()
            has_arrows = bool(analysis.get("has_carousel_arrows"))
            raw_items: list[dict[str, Any]] = analysis.get("items") or []
            hl_idx = int(analysis.get("highlighted_index") or 0)
            hl_label = str(analysis.get("highlighted_label") or "").strip()
            raw_items, bar_merged = _merge_wrapped_bar_items(raw_items)
            if bar_merged:
                if layout == "grid":
                    layout = "horizontal"
                if hl_label:
                    hl_k = _norm_key(hl_label)
                    matched_mi = next(
                        (
                            j
                            for j, it in enumerate(raw_items)
                            if hl_k and hl_k in _norm_key(str(it.get("label") or ""))
                        ),
                        None,
                    )
                    if matched_mi is not None:
                        hl_idx = matched_mi
                        hl_label = str(raw_items[matched_mi].get("label") or "")
                hl_idx = max(0, min(hl_idx, max(0, len(raw_items) - 1)))

            chapter_range_count = sum(
                1 for it in raw_items if _CHAPTER_RANGE_RE.match(str(it.get("label") or "").strip())
            )
            if chapter_range_count >= 2:
                menu_type = "scenes_chapters"

            if depth == 0:
                for it in raw_items:
                    lbl = str(it.get("label") or "").strip()
                    if lbl and not _GENERIC_PLAY_ALL_RE.match(lbl):
                        root_labels.add(lbl.lower())
                        root_items_ref.append(lbl)

            anc = set(ancestor_labels or set())
            if parent_open_label:
                anc.add(parent_open_label.strip().lower())
            items, persistent_items = _filter_persistent(raw_items, depth, anc)

            # Check if we are in a carousel (single-slot or scrolling reel with scroll arrows)
            is_carousel = layout in ("carousel_horizontal", "carousel_vertical") or (
                has_arrows and len(items) <= 4
            )
            carousel_axis = "vertical" if layout in ("vertical", "carousel_vertical") else "horizontal"
            # Trust active-item geometry when a persistent perpendicular bar (e.g. horizontal
            # bottom bar beneath a vertical submenu banner) confuses the AI's layout field.
            all_items_persistent = depth > 0 and all(
                (str(it.get("label") or "").strip().lower() in (root_labels | anc)) for it in items
            )
            if len(items) >= 2 and layout != "grid" and not all_items_persistent:
                ixs = [float(it["x"]) for it in items if it.get("x") is not None]
                iys = [float(it["y"]) for it in items if it.get("y") is not None]
                if len(ixs) >= 2 and len(iys) >= 2:
                    x_span = max(ixs) - min(ixs)
                    y_span = max(iys) - min(iys)
                    if y_span >= max(5.0, x_span * 1.2):
                        carousel_axis = "vertical"
                        if not is_carousel:
                            layout = "vertical"
                    elif x_span >= max(10.0, y_span * 1.5):
                        carousel_axis = "horizontal"
                        if not is_carousel:
                            layout = "horizontal"
            elif is_carousel and all_items_persistent and ocr_lines:
                # AI omitted the active banner items and returned only the persistent bottom bar;
                # if OCR shows 2+ distinct vertically spaced items (gap >= 7.5%) stacked above the
                # bar in one column, treat the reel as vertical rather than inheriting horizontal.
                col_ys_by_bin: dict[int, list[float]] = {}
                for ln in ocr_lines:
                    lx = float(ln.get("x", 0.0))
                    ly = float(ln.get("y", 0.0))
                    if 22.0 <= ly < 82.0 and _norm_key(str(ln.get("text") or "")):
                        col_ys_by_bin.setdefault(int(lx // 20), []).append(ly)
                for ys_list in col_ys_by_bin.values():
                    ys_sorted = sorted(ys_list)
                    if len(ys_sorted) >= 2 and any((ys_sorted[k + 1] - ys_sorted[k]) >= 7.5 for k in range(len(ys_sorted) - 1)):
                        carousel_axis = "vertical"
                        break
            if not is_carousel and depth > 0 and len(items) == 1:
                # Check OCR lines near the single item for '<' / '>' chevron markers
                if any("<" in str(ln.get("text") or "") or ">" in str(ln.get("text") or "") for ln in ocr_lines):
                    is_carousel = True
                    carousel_axis = "horizontal"

            if depth >= 2 and all_items_persistent:
                return
            item_sig = tuple(sorted(_norm_key(str(it.get("label") or "")) for it in items))
            menu_key = (
                _norm_key(menu_title) if not is_carousel else f"{_norm_key(menu_title)}|{_norm_key(parent_open_label)}",
                item_sig,
            )
            if depth > 0 and menu_key in visited_menu_keys:
                return
            visited_menu_keys.add(menu_key)
            _mark_progress()

            thumb_id = _save_thumb(img, prefix="menu_")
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
                    f"items={[it.get('label') for it in items]} hl_idx={hl_idx} hl_label={hl_label!r} layout={layout} axis={carousel_axis} carousel={is_carousel}",
                    "info",
                    "disc_menu",
                )

            is_audio_demo_sub = bool(re.search(r"\b(?:sound|audio)\s*check\b", (cur_path or "").lower()))
            is_mixed_gallery = menu_type == "gallery" and _gallery_has_video_child(items, root_labels | anc)
            lang_gate_idx = (
                find_language_gate_english_index(items, menu_type)
                if (depth == 0 and gate_hops < 2)
                else None
            )
            if menu_type in ("scenes_chapters", "setup_audio", "gallery", "game_or_interactive", "search", "cast_crew_bios"):
                if not ((menu_type == "setup_audio" and is_audio_demo_sub) or is_mixed_gallery or lang_gate_idx is not None):
                    return

            if lang_gate_idx is not None:
                target_lbl = str(items[lang_gate_idx].get("label") or "").strip()
                if log_cb:
                    log_cb(
                        f"Opening Blu-ray screen is a language selection gate; selecting '{target_lbl}'...",
                        f"gate_hops={gate_hops} target_idx={lang_gate_idx} items={[it.get('label') for it in items]}",
                        "info",
                        "disc_menu",
                    )
                start_i = max(0, min(hl_idx, len(items) - 1))
                delta = lang_gate_idx - start_i
                step_key = (
                    (NAV_DOWN if delta > 0 else NAV_UP)
                    if carousel_axis == "vertical"
                    else (NAV_RIGHT if delta > 0 else NAV_LEFT)
                )
                for _ in range(abs(delta)):
                    _check_cancel(cancel_event)
                    player.navigate(step_key, settle_sec=0.5)
                hl_img = player.snapshot()
                outcome, (nt, nc, nlen, _ntm), best_img, vmeta = player.wait_after_activate(
                    expect_long_video=True,
                )
                _check_cancel(cancel_event)
                root_labels.clear()
                root_items_ref.clear()
                if outcome == "video" and not vmeta.get("stalled_bumper"):
                    dur_ms = int(vmeta.get("duration_ms") or nlen or 0)
                    if dur_ms >= 1800000 or dur_ms > 0:
                        _record_video(
                            label="Play Movie",
                            full_breadcrumb=f"{target_lbl} > Play Movie",
                            kind="play_main",
                            suggested_plex=None,
                            vlc_title=nt,
                            vlc_chapter=nc,
                            meta=vmeta,
                            ln_ms=nlen,
                            best_img=best_img,
                            fallback_img=hl_img,
                            menu_thumb_id=thumb_id,
                        )
                    player.return_to_top_menu()
                    return
                if outcome != "video" and depth < max_depth and crawled_menu_count < max_screens:
                    post_img = best_img if best_img is not None else player.snapshot()
                    p_ocr = run_ocr(post_img)

                    def _reopen_after_gate() -> bool:
                        if not ensure_parent():
                            return False
                        for _ in range(abs(delta)):
                            player.navigate(step_key, settle_sec=0.5)
                        player.navigate(NAV_ACTIVATE, settle_sec=1.5)
                        return True

                    _crawl_screen(
                        cur_path="",
                        depth=0,
                        ensure_parent=_reopen_after_gate,
                        pre_img=post_img,
                        pre_ocr=p_ocr,
                        gate_hops=gate_hops + 1,
                    )
                return

            if is_carousel and items:
                # Anchor the crop box on the currently highlighted item (for reels with peeking neighbors).
                # Prefer deterministic OCR pixel brightness when available so a hallucinated full-frame
                # hl_label never shifts the anchor box onto a dimmed neighbor row.
                focus_i = 0
                item_labels = [str(x.get("label") or "") for x in items]
                if hl_label:
                    m_hl = _match_candidate_label(hl_label, item_labels)
                    if m_hl:
                        focus_i = next(
                            (j for j, x in enumerate(items) if str(x.get("label") or "").lower() == m_hl.lower()),
                            0,
                        )
                if ocr_fn is None and len(items) >= 2 and ocr_lines:
                    if depth > 0 and (persistent_items or all_items_persistent or carousel_axis == "vertical"):
                        hl_ocr = [ln for ln in ocr_lines if 20.0 <= float(ln.get("y", 0.0)) < 85.0]
                        if len(hl_ocr) < 2:
                            hl_ocr = [ln for ln in ocr_lines if float(ln.get("y", 0.0)) < 85.0]
                    else:
                        hl_ocr = ocr_lines
                    pix_hl = _detect_highlighted_by_ocr_pixels(img, hl_ocr, item_labels, match_fn=_match_candidate_label)
                    if pix_hl:
                        focus_i = next(
                            (j for j, x in enumerate(items) if str(x.get("label") or "").lower() == pix_hl.lower()),
                            focus_i,
                        )
                ordered_items = [items[focus_i]] + [x for j, x in enumerate(items) if j != focus_i]
                derived_box: tuple[float, float, float, float] | None = None
                if carousel_axis == "vertical" and ocr_fn is None and depth > 0:
                    excl_set = root_labels | anc
                    clusters = _find_bright_white_ocr_clusters(img, ocr_lines, y_min=22.0, y_max=82.0, exclude_labels=excl_set)
                    if not clusters:
                        # Retry OCR on the active vertical column when full-frame WinRT OCR missed the reel text
                        fx_hint = float(ordered_items[0].get("x") or 0.0) if ordered_items[0].get("x") is not None else 0.0
                        col_box = (0.0, 20.0, 42.0, 82.0) if fx_hint <= 42.0 else (max(0.0, fx_hint - 20.0), 20.0, min(100.0, fx_hint + 20.0), 82.0)
                        col_lines = run_ocr(_crop_pct(img, col_box))
                        if col_lines:
                            cw = col_box[2] - col_box[0]
                            ch = col_box[3] - col_box[1]
                            remapped = [
                                {
                                    **ln,
                                    "x": col_box[0] + float(ln.get("x", 0.0)) * cw / 100.0,
                                    "y": col_box[1] + float(ln.get("y", 0.0)) * ch / 100.0,
                                    "x0": col_box[0] + float(ln.get("x0", ln.get("x", 0.0))) * cw / 100.0,
                                    "y0": col_box[1] + float(ln.get("y0", ln.get("y", 0.0))) * ch / 100.0,
                                    "x1": col_box[0] + float(ln.get("x1", ln.get("x", 0.0))) * cw / 100.0,
                                    "y1": col_box[1] + float(ln.get("y1", ln.get("y", 0.0))) * ch / 100.0,
                                }
                                for ln in col_lines
                            ]
                            clusters = _find_bright_white_ocr_clusters(img, remapped, y_min=22.0, y_max=82.0, exclude_labels=excl_set)
                    if clusters:
                        chosen_cl = clusters[0]
                        first_is_excl = _norm_key(str(ordered_items[0].get("label") or "")) in {_norm_key(s) for s in excl_set}
                        if not first_is_excl and ordered_items[0].get("x") is not None:
                            fx0 = float(ordered_items[0]["x"])
                            col_match = [c for c in clusters if abs(c["cx"] - fx0) <= 22.0]
                            if col_match:
                                chosen_cl = col_match[0]
                        # Generous height (cy ± 11.5%) captures 1- to 4-line focused titles without clipping;
                        # bright_only filtering in _read_crop_text drops any dimmed neighbor peeking at the edges.
                        derived_box = (
                            round(max(0.0, min(chosen_cl["x0"] - 5.0, chosen_cl["cx"] - 12.0)), 1),
                            round(max(20.0, min(chosen_cl["y0"] - 4.0, chosen_cl["cy"] - 11.5)), 1),
                            round(min(100.0, max(chosen_cl["x1"] + 7.0, chosen_cl["cx"] + 15.0)), 1),
                            round(min(82.0, max(chosen_cl["y1"] + 4.0, chosen_cl["cy"] + 11.5)), 1),
                        )
                if derived_box is None:
                    derived_box = _derive_panel_box(
                        ordered_items,
                        persistent_items,
                        ocr_lines,
                        analysis.get("active_panel_box"),
                        exclude_labels=(root_labels | anc),
                        parent_panel_box=parent_panel_box,
                        axis=carousel_axis,
                    )
                _crawl_carousel(
                    cur_path=cur_path,
                    menu_title=menu_title,
                    depth=depth,
                    first_item=ordered_items[0],
                    panel_box=derived_box,
                    axis=carousel_axis,
                    thumb_id=thumb_id,
                    screen_card=screen_card,
                    ensure_parent=ensure_parent,
                    parent_open_label=parent_open_label,
                    ancestor_labels=anc,
                )
                return

            if not items:
                return

            # Regular list / horizontal bar / grid menu
            _crawl_list_menu(
                cur_path=cur_path,
                menu_title=menu_title,
                depth=depth,
                items=items,
                raw_items=raw_items,
                persistent_items=persistent_items,
                layout=layout,
                initial_hl_idx=hl_idx,
                initial_hl_label=hl_label,
                thumb_id=thumb_id,
                ensure_parent=ensure_parent,
                ancestor_labels=anc,
                parent_panel_box=parent_panel_box,
            )

        def _crawl_carousel(
            *,
            cur_path: str,
            menu_title: str,
            depth: int,
            first_item: dict[str, Any],
            panel_box: tuple[float, float, float, float],
            axis: str,
            thumb_id: str,
            screen_card: dict[str, Any],
            ensure_parent: Callable[[], bool],
            parent_open_label: str,
            ancestor_labels: set[str],
        ) -> None:
            is_vert = axis == "vertical"
            step_fwd = NAV_RIGHT if axis == "horizontal" else NAV_DOWN
            step_back = NAV_LEFT if axis == "horizontal" else NAV_UP
            exit_key = NAV_DOWN if axis == "horizontal" else NAV_LEFT
            home_title = player.get_state()[0]

            def _read_slot() -> str:
                return _read_crop_text(player, panel_box, bright_only=is_vert)

            # Step 1: Map the entire carousel layer once via fast crop OCR until wrap
            first_label = clean_carousel_label(str(first_item.get("label") or ""))
            first_ocr = _read_slot()
            # If AI omitted the popup text and fell back to a persistent ancestor/root label (e.g. 'PLAY'),
            # or a dimmed neighbor row below the focused slot, prefer the actual OCR text read inside
            # panel_box and clear any stale kind / folder hint.
            first_is_ancestor = (
                bool(first_item.get("is_persistent_nav"))
                or first_label.lower() in root_labels
                or first_label.lower() in ancestor_labels
            )
            first_replaced = False
            if first_ocr and (
                not first_label
                or first_is_ancestor
                or not _labels_similar(first_label, first_ocr, 0.55)
            ):
                first_replaced = True
                first_label = first_ocr
                if ai_analyzer is None and _looks_like_noisy_ocr(first_label):
                    first_label = _refine_slot_label_with_ai(
                        _crop_pct(player.snapshot(), panel_box),
                        first_label,
                        provider=provider,
                        ollama_base_url=ollama_base_url,
                        ollama_model=ollama_model,
                        ollama_api_key=ollama_api_key,
                        gemini_api_key=gemini_api_key,
                        gemini_model=gemini_model,
                        log_cb=log_cb,
                        bright_only=is_vert,
                    )
            first_meta = dict(first_item)
            first_meta["label"] = first_label
            if depth > 0 and str(first_meta.get("kind") or "").lower() == "play_main":
                first_meta["kind"] = "deleted_scene" if "deleted" in cur_path.lower() else "extra_clip"
            if first_is_ancestor or first_replaced:
                first_meta["kind"] = "deleted_scene" if "deleted" in cur_path.lower() else "extra_clip"
                first_meta["suggested_plex_folder"] = None

            slot_labels: list[str] = [first_label]
            slot_ocr: list[str] = [first_ocr or first_label]
            slot_meta: list[dict[str, Any]] = [first_meta]

            wrapped = False
            unchanged_streak = 0
            cur_slot = 0
            max_slots = 35
            for _ in range(max_slots):
                _check_cancel(cancel_event)
                if _budget_exceeded():
                    break
                player.navigate(step_fwd, settle_sec=0.75)
                # Ensure stepping did not accidentally leave the menu into a video
                st_t, _, st_ln, _ = player.get_state()
                if st_t != home_title and st_ln > 0:
                    player.return_to_top_menu()
                    break
                txt = _read_slot()
                if not txt:
                    # Fallback: check full frame OCR once or stop if popup vanished
                    full_img = player.snapshot()
                    full_lines = run_ocr(full_img)
                    in_box = [
                        ln
                        for ln in full_lines
                        if panel_box[0] - 4 <= float(ln.get("x", 0)) <= panel_box[2] + 4
                        and panel_box[1] - 4 <= float(ln.get("y", 0)) <= panel_box[3] + 4
                    ]
                    if is_vert and ocr_fn is None and len(in_box) >= 2:
                        in_box = _filter_bright_ocr_lines(full_img, in_box)
                    txt = clean_carousel_label(" ".join(str(ln.get("text") or "") for ln in in_box))
                if not txt:
                    unchanged_streak += 1
                    if unchanged_streak >= 2:
                        break
                    continue
                if _labels_similar(txt, slot_ocr[0], 0.80) or _labels_similar(txt, slot_labels[0], 0.80):
                    wrapped = True
                    cur_slot = 0
                    break
                if _labels_similar(txt, slot_ocr[-1], 0.85):
                    unchanged_streak += 1
                    if unchanged_streak >= 2:
                        break
                    continue
                if len(slot_ocr) >= 2:
                    dup_i = _find_matching_slot(txt, slot_ocr, threshold=0.84)
                    if dup_i is not None:
                        if dup_i <= 1:
                            wrapped = True
                            cur_slot = dup_i
                        break
                slot_crop_img = _crop_pct(player.snapshot(), panel_box) if ai_analyzer is None else None
                display_lbl = txt
                if slot_crop_img is not None and _looks_like_noisy_ocr(txt):
                    display_lbl = _refine_slot_label_with_ai(
                        slot_crop_img,
                        txt,
                        provider=provider,
                        ollama_base_url=ollama_base_url,
                        ollama_model=ollama_model,
                        ollama_api_key=ollama_api_key,
                        gemini_api_key=gemini_api_key,
                        gemini_model=gemini_model,
                        log_cb=log_cb,
                        bright_only=is_vert,
                    )
                    if _labels_similar(display_lbl, slot_labels[0], 0.85):
                        wrapped = True
                        cur_slot = 0
                        break
                    if _labels_similar(display_lbl, slot_labels[-1], 0.85):
                        unchanged_streak += 1
                        if unchanged_streak >= 2:
                            break
                        continue
                unchanged_streak = 0
                slot_labels.append(display_lbl)
                slot_ocr.append(txt)
                slot_meta.append({"label": display_lbl, "kind": "extra_clip", "suggested_plex_folder": None})
                cur_slot = len(slot_labels) - 1
                if log_cb:
                    log_cb(
                        f"Carousel slot #{cur_slot}: '{display_lbl}'",
                        f"bd_carousel_slot idx={cur_slot} ocr={txt!r} display={display_lbl!r} refined={display_lbl != txt}",
                        "debug",
                        "disc_menu",
                    )

            # If a single-slot popup didn't wrap and only had 1 item, it wasn't a multi-item carousel
            screen_card["item_count"] = len(slot_labels)
            if log_cb:
                log_cb(
                    f"Mapped {len(slot_labels)} carousel item(s) on '{cur_path or menu_title}'; traversing depth-first...",
                    f"slots={slot_labels} wrapped={wrapped} box={[round(v, 1) for v in panel_box]}",
                    "info",
                    "disc_menu",
                )

            slot_key_set = {_norm_key(lbl) for lbl in slot_labels if _norm_key(lbl)}
            if depth > 0 and slot_key_set:
                for prev_set in visited_carousel_sigs:
                    overlap = len(slot_key_set & prev_set)
                    if overlap >= max(1, int(round(0.8 * max(len(slot_key_set), len(prev_set))))):
                        return
                visited_carousel_sigs.append(slot_key_set)

            def _move_to_slot(target: int, known_cur: int) -> tuple[bool, int]:
                n = len(slot_labels)
                if n == 0:
                    return False, 0
                if known_cur == target:
                    return True, target
                # Pick shortest direction when carousel wraps
                if wrapped:
                    fwd_d = (target - known_cur) % n
                    bwd_d = (known_cur - target) % n
                    key = step_fwd if fwd_d <= bwd_d else step_back
                    steps = min(fwd_d, bwd_d)
                else:
                    key = step_fwd if target > known_cur else step_back
                    steps = abs(target - known_cur)
                for _ in range(steps):
                    _check_cancel(cancel_event)
                    player.navigate(key, settle_sec=0.55)
                # Verify via crop OCR and nudge if a keypress was dropped (or collapse stray stacked popup)
                stuck_same = 0
                prev_idx_now = known_cur
                max_nudges = max(6, n + 4)
                for _ in range(max_nudges):
                    txt = _read_slot()
                    if txt and (_labels_similar(txt, slot_ocr[target], 0.78) or _labels_similar(txt, slot_labels[target], 0.78)):
                        return True, target
                    idx_now = _find_matching_slot(txt, slot_ocr) if txt else None
                    if idx_now is None and txt:
                        idx_now = _find_matching_slot(txt, slot_labels)
                    if idx_now == target:
                        return True, target
                    if idx_now is not None:
                        if idx_now == prev_idx_now:
                            stuck_same += 1
                            if stuck_same >= 2:
                                # Focus may be trapped in a stacked child popup above panel_box; collapse & retry
                                player.navigate(exit_key, settle_sec=0.6)
                                stuck_same = 0
                        else:
                            stuck_same = 0
                        prev_idx_now = idx_now
                        known_cur = idx_now
                        if wrapped:
                            nudge_key = step_fwd if ((target - known_cur) % n) <= ((known_cur - target) % n) else step_back
                        else:
                            nudge_key = step_fwd if target > known_cur else step_back
                    else:
                        nudge_key = step_fwd if (wrapped or target >= known_cur) else step_back
                    player.navigate(nudge_key, settle_sec=0.55)
                return False, known_cur

            def _ensure_at_carousel() -> int | None:
                def _match_now() -> int | None:
                    txt = _read_slot()
                    if not txt:
                        return None
                    idx_m = _find_matching_slot(txt, slot_ocr)
                    if idx_m is None:
                        idx_m = _find_matching_slot(txt, slot_labels)
                    return idx_m

                # Fast path: sticky BD-J already returned us to a known slot of this carousel
                hit = _match_now()
                if hit is not None:
                    return hit
                # Otherwise return to Top Menu (waiting for overlay text) and ask parent to reopen.
                # Cap retries at 1 for nested depth >= 2 to prevent exponential 2^depth retry blowups.
                reopen_attempts = 1 if depth >= 2 else 2
                for attempt in range(reopen_attempts):
                    _check_cancel(cancel_event)
                    if _budget_exceeded():
                        return None
                    player.return_to_top_menu()
                    hit = _match_now()
                    if hit is not None:
                        return hit
                    if ensure_parent():
                        txt = _read_slot()
                        if txt:
                            idx_m = _find_matching_slot(txt, slot_ocr)
                            if idx_m is None:
                                idx_m = _find_matching_slot(txt, slot_labels)
                            return idx_m if idx_m is not None else 0
                    if attempt == 0:
                        time.sleep(0.8)
                return None

            # Return to slot 0 first if carousel did not wrap back automatically
            if cur_slot != 0 and len(slot_labels) > 1:
                ok0, cur_slot = _move_to_slot(0, cur_slot)
                if not ok0:
                    cur_slot = 0

            consecutive_misses = 0
            for i, raw_label in enumerate(slot_labels):
                _check_cancel(cancel_event)
                if _budget_exceeded():
                    break
                meta_it = slot_meta[i]
                kind = str(meta_it.get("kind") or "extra_clip").strip().lower()
                if _is_skip_label(raw_label, kind) or _DISCLAIMER_LABEL_RE.search(raw_label):
                    continue
                if _GENERIC_PLAY_ALL_RE.match(raw_label) and cur_path:
                    parent_seg = cur_path.split(" > ")[-1].strip()
                    label = f"{parent_seg} - {raw_label}" if parent_seg else raw_label
                else:
                    label = raw_label
                full_breadcrumb = f"{cur_path} > {label}" if cur_path else label

                landed = _ensure_at_carousel()
                if landed is None:
                    if log_cb:
                        log_cb(
                            f"Could not return to menu '{cur_path or menu_title}' before '{label}'; moving on.",
                            f"slot={i}/{len(slot_labels)}",
                            "warn",
                            "disc_menu",
                        )
                    break
                cur_slot = landed
                ok_mv, cur_slot = _move_to_slot(i, cur_slot)
                if not ok_mv:
                    consecutive_misses += 1
                    if log_cb:
                        log_cb(
                            f"Could not focus carousel slot '{label}'; skipping.",
                            f"target={i} cur={cur_slot} misses={consecutive_misses}",
                            "warn",
                            "disc_menu",
                        )
                    if consecutive_misses >= 4:
                        break
                    continue
                consecutive_misses = 0

                hl_img = player.snapshot()
                before_ocr_keys = {_norm_key(str(ln.get("text") or "")) for ln in run_ocr(hl_img) if ln.get("text")}
                expect_long = kind == "play_main"
                outcome, (nt, nc, nlen, _ntm), best_img, vmeta = player.wait_after_activate(
                    expect_long_video=expect_long,
                )
                _check_cancel(cancel_event)

                if outcome == "video":
                    if vmeta.get("stalled_bumper"):
                        if log_cb:
                            log_cb(
                                f"Skipped stalled short clip/still screen after '{label}' ({format_duration((vmeta.get('duration_ms') or nlen) / 1000.0)} [{vmeta.get('playlist', '')}]).",
                                f"path={full_breadcrumb!r} stalled_bumper=True",
                                "info",
                                "disc_menu",
                            )
                    else:
                        _record_video(
                            label=label,
                            full_breadcrumb=full_breadcrumb,
                            kind=kind,
                            suggested_plex=meta_it.get("suggested_plex_folder"),
                            vlc_title=nt,
                            vlc_chapter=nc,
                            meta=vmeta,
                            ln_ms=nlen,
                            best_img=best_img,
                            fallback_img=hl_img,
                            menu_thumb_id=thumb_id,
                        )
                    player.return_to_top_menu()
                else:
                    # Check if a genuinely new submenu/stacked popup opened (note: on stacked carousels,
                    # panel_box still shows the dimmed parent label while a new box opens above it!).
                    post_img = best_img if best_img is not None else player.snapshot()
                    p_ocr = run_ocr(post_img)
                    ignore_keys = {_norm_key(r) for r in (root_labels | ancestor_labels | {raw_label, slot_ocr[i]})}
                    post_ocr_keys = {
                        _norm_key(str(ln.get("text") or ""))
                        for ln in p_ocr
                        if ln.get("text")
                        and float(ln.get("y", 0.0)) < 85.0
                        and len(_norm_key(str(ln.get("text") or ""))) >= 2
                    }
                    new_ocr_keys = {k for k in (post_ocr_keys - before_ocr_keys) if k not in ignore_keys}
                    post_crop = _read_slot() if nt == home_title else ""
                    same_slot = bool(
                        post_crop
                        and (_labels_similar(post_crop, slot_ocr[i], 0.85) or _labels_similar(post_crop, raw_label, 0.85))
                    )
                    if same_slot and not new_ocr_keys and nt == home_title:
                        continue
                    # Fast-exit simple On/Off audio/commentary toggle popups without calling AI
                    if nt == home_title and new_ocr_keys and new_ocr_keys <= {"on", "off", "yes", "no", "onoff"}:
                        player.navigate(exit_key, settle_sec=0.65)
                        continue
                    if depth < max_depth and crawled_menu_count < max_screens:
                        p_analysis = analyzer(post_img, full_breadcrumb, p_ocr)
                        child_anc = set(ancestor_labels) | {raw_label.strip().lower()}
                        child_is_audio_demo = bool(re.search(r"\b(?:sound|audio)\s*check\b", raw_label.lower()))
                        p_mtype = p_analysis.get("menu_type")
                        child_is_mixed_gallery = p_mtype == "gallery" and _gallery_has_video_child(
                            p_analysis.get("items") or [], root_labels | child_anc
                        )
                        if (
                            p_mtype
                            not in (
                                "gallery",
                                "game_or_interactive",
                                "scenes_chapters",
                                "setup_audio",
                                "search",
                                "cast_crew_bios",
                                "video_playing",
                            )
                            or (p_mtype == "setup_audio" and child_is_audio_demo)
                            or child_is_mixed_gallery
                        ):
                            def _reopen_child(slot_idx: int = i) -> bool:
                                idx_c = _ensure_at_carousel()
                                if idx_c is None:
                                    return False
                                ok_c, _ = _move_to_slot(slot_idx, idx_c)
                                if not ok_c:
                                    return False
                                player.navigate(NAV_ACTIVATE, settle_sec=1.5)
                                return True

                            _crawl_screen(
                                cur_path=full_breadcrumb,
                                depth=depth + 1,
                                ensure_parent=_reopen_child,
                                parent_open_label=raw_label,
                                ancestor_labels=child_anc,
                                parent_panel_box=panel_box,
                                pre_img=post_img,
                                pre_ocr=p_ocr,
                                pre_analysis=p_analysis,
                            )
                        # Exit submenu back toward this carousel. For a stacked popup, panel_box still matches
                        # slot i, so check if a different title or new stacked OCR lines remain before skipping exit.
                        if nt != home_title:
                            player.return_to_top_menu()
                        else:
                            child_layout = str(p_analysis.get("layout") or "").strip().lower()
                            child_exit = NAV_LEFT if child_layout in ("vertical", "carousel_vertical") else NAV_DOWN
                            for cand_exit in dict.fromkeys((child_exit, exit_key, NAV_LEFT, NAV_DOWN, NAV_POPUP)):
                                cur_crop_ok = _find_matching_slot(_read_slot(), slot_ocr) is not None
                                cur_keys = {_norm_key(str(ln.get("text") or "")) for ln in run_ocr(player.snapshot()) if ln.get("text")}
                                has_stray_popup = bool(new_ocr_keys and (cur_keys & new_ocr_keys))
                                if cur_crop_ok and not has_stray_popup:
                                    break
                                player.navigate(cand_exit, settle_sec=0.7)
                                st_e, _, st_eln, _ = player.get_state()
                                if st_e != home_title and st_eln > 0:
                                    player.return_to_top_menu()
                            if _find_matching_slot(_read_slot(), slot_ocr) is None:
                                player.return_to_top_menu()

            # Close carousel popup when returning up to parent layer
            player.navigate(exit_key, settle_sec=0.7)

        def _crawl_list_menu(
            *,
            cur_path: str,
            menu_title: str,
            depth: int,
            items: list[dict[str, Any]],
            raw_items: list[dict[str, Any]],
            persistent_items: list[dict[str, Any]],
            layout: str,
            initial_hl_idx: int,
            initial_hl_label: str,
            thumb_id: str,
            ensure_parent: Callable[[], bool],
            ancestor_labels: set[str],
            parent_panel_box: tuple[float, float, float, float] | None,
        ) -> None:
            labels = [str(it.get("label") or "").strip() for it in items]
            all_labels = [str(it.get("label") or "").strip() for it in raw_items] or labels

            # Map initial highlighted label to items index
            cur_idx = 0
            if initial_hl_label:
                m = _match_candidate_label(initial_hl_label, labels)
                if m:
                    cur_idx = next((i for i, l in enumerate(labels) if l.lower() == m.lower()), 0)
            elif 0 <= initial_hl_idx < len(raw_items):
                hl_raw_lbl = str(raw_items[initial_hl_idx].get("label") or "").strip()
                cur_idx = next((i for i, l in enumerate(labels) if l.lower() == hl_raw_lbl.lower()), 0)

            wanted: list[int] = []
            for idx, it in enumerate(items):
                lbl = labels[idx]
                kind = str(it.get("kind") or "extra_clip").strip().lower()
                if _is_skip_label(lbl, kind) or _DISCLAIMER_LABEL_RE.search(lbl):
                    continue
                if "commentary" in lbl.lower():
                    nxt = [labels[j].lower() for j in range(idx + 1, min(len(labels), idx + 3))]
                    if any(nl in ("on", "off", "on/off", "yes", "no") for nl in nxt):
                        continue
                wanted.append(idx)

            if not wanted:
                return

            is_vert = layout == "vertical"
            step_fwd = NAV_DOWN if is_vert else NAV_RIGHT
            step_back = NAV_UP if is_vert else NAV_LEFT

            if log_cb:
                log_cb(
                    f"Mapped {len(wanted)} option(s) on '{cur_path or menu_title}'; traversing depth-first...",
                    f"wanted={[labels[w] for w in wanted]} layout={layout} start_idx={cur_idx}",
                    "info",
                    "disc_menu",
                )

            # Compute a tight crop around the active items when they sit in a compact bar/panel so
            # animated video backgrounds don't distract vision-based highlight detection.
            strip_box: tuple[float, float, float, float] | None = None
            strip_items = items if (depth > 0 and len(items) >= 2) else (raw_items or items)
            if highlight_identifier is None and len(strip_items) >= 2:
                xs = [float(it.get("x") or 50.0) for it in strip_items if it.get("x") is not None]
                ys = [float(it.get("y") or 50.0) for it in strip_items if it.get("y") is not None]
                if xs and ys:
                    sx0 = max(0.0, min(xs) - 16.0)
                    sx1 = min(100.0, max(xs) + 16.0)
                    sy0 = max(0.0, min(ys) - 10.0)
                    sy1 = min(100.0, max(ys) + 10.0)
                    if ((sx1 - sx0) * (sy1 - sy0)) < 6800.0 and (sx1 - sx0) >= 12.0 and (sy1 - sy0) >= 8.0:
                        strip_box = (sx0, sy0, sx1, sy1)

            last_hl_raw = ""

            def _detect_current_idx(img_now: Image.Image) -> int | None:
                nonlocal last_hl_raw
                probe_img = _crop_pct(img_now, strip_box) if strip_box is not None else img_now
                cand_labels = labels if (strip_box is not None and depth > 0 and len(items) >= 2) else all_labels
                ocr_now = run_ocr(probe_img)
                if ocr_fn is None and len(ocr_now) < 2 and probe_img.width < 980 and probe_img.height < 220:
                    alt_ocr = run_ocr(probe_img.resize((probe_img.width * 2, probe_img.height * 2), Image.Resampling.LANCZOS))
                    if len(alt_ocr) > len(ocr_now):
                        ocr_now = alt_ocr
                det: str | None = None
                det_src = "ai"
                if highlight_identifier is None and ocr_now:
                    det = _detect_highlighted_by_ocr_pixels(
                        probe_img, ocr_now, cand_labels, match_fn=_match_candidate_label
                    )
                    if det:
                        det_src = "ocr_pixels"
                if not det:
                    det = hl_fn(probe_img, cand_labels, ocr_now)
                last_hl_raw = str(det or "")
                if log_cb:
                    log_cb(
                        f"Highlight check ({det_src}): {last_hl_raw or 'none'}",
                        f"bd_hl_detect source={det_src} result={last_hl_raw!r} ocr_count={len(ocr_now)} strip={strip_box}",
                        "debug",
                        "disc_menu",
                    )
                if not det:
                    return None
                m = _match_candidate_label(det, labels)
                if not m:
                    return None
                return next((i for i, l in enumerate(labels) if l.lower() == m.lower()), None)

            def _focus_item(target_idx: int, known_idx: int) -> tuple[bool, int]:
                if len(items) == 1:
                    return True, 0
                if layout == "grid":
                    # Step along whichever axis reduces distance most, checking highlight with AI
                    for _ in range(max(6, len(items) * 2)):
                        if known_idx == target_idx:
                            break
                        tx, ty = float(items[target_idx].get("x") or 50), float(items[target_idx].get("y") or 50)
                        cx, cy = float(items[known_idx].get("x") or 50), float(items[known_idx].get("y") or 50)
                        if abs(tx - cx) >= abs(ty - cy):
                            act = NAV_RIGHT if tx > cx else NAV_LEFT
                        else:
                            act = NAV_DOWN if ty > cy else NAV_UP
                        player.navigate(act, settle_sec=0.55)
                        det_i = _detect_current_idx(player.snapshot())
                        if det_i is not None:
                            known_idx = det_i
                        else:
                            break
                    if known_idx == target_idx:
                        return True, known_idx
                else:
                    delta = target_idx - known_idx
                    if delta != 0:
                        act = step_fwd if delta > 0 else step_back
                        for _ in range(abs(delta)):
                            player.navigate(act, settle_sec=0.5)
                # Confirm target is highlighted before activating; nudge and wait out brief post-video
                # BD-J input lockouts if the highlight stops moving.
                hl_hist: list[str] = []
                prev_det: int | None = None
                stuck_det = 0
                none_streak = 0
                for _ in range(max(8, len(items) * 3)):
                    det_i = _detect_current_idx(player.snapshot())
                    hl_hist.append(last_hl_raw or "?")
                    if det_i == target_idx:
                        return True, target_idx
                    if det_i is not None:
                        none_streak = 0
                        if det_i == prev_det:
                            stuck_det += 1
                            if stuck_det == 3:
                                time.sleep(2.5)
                                player.return_to_top_menu()
                                stuck_det = 0
                        else:
                            stuck_det = 0
                        prev_det = det_i
                        known_idx = det_i
                        nudge = step_fwd if target_idx > known_idx else step_back
                        player.navigate(nudge, settle_sec=0.6)
                    else:
                        none_streak += 1
                        if none_streak % 2 == 1:
                            # Wait for fading menu bar before blindly sending keypresses
                            time.sleep(1.0)
                        else:
                            player.navigate(step_fwd, settle_sec=0.6)
                if log_cb:
                    log_cb(
                        f"Highlight history while focusing '{labels[target_idx]}': {hl_hist}",
                        f"target={target_idx} hl_hist={hl_hist} strip={strip_box}",
                        "warn",
                        "disc_menu",
                    )
                return False, known_idx

            for pos, idx in enumerate(wanted):
                _check_cancel(cancel_event)
                if _budget_exceeded():
                    break
                it = items[idx]
                raw_label = labels[idx]
                kind = str(it.get("kind") or "extra_clip").strip().lower()
                if depth > 0 and kind == "play_main":
                    kind = "deleted_scene" if "deleted" in cur_path.lower() else "extra_clip"
                if _GENERIC_PLAY_ALL_RE.match(raw_label) and cur_path:
                    parent_seg = cur_path.split(" > ")[-1].strip()
                    label = f"{parent_seg} - {raw_label}" if parent_seg else raw_label
                else:
                    label = raw_label
                full_breadcrumb = f"{cur_path} > {label}" if cur_path else label

                if pos == 0 and highlight_identifier is None and strip_box is not None:
                    det_init = _detect_current_idx(player.snapshot())
                    if det_init is not None:
                        cur_idx = det_init
                elif pos > 0:
                    # Fast path: sticky BD-J may already have returned directly to this menu
                    det_after = _detect_current_idx(player.snapshot())
                    if det_after is None:
                        ensure_parent()
                        det_after = _detect_current_idx(player.snapshot())
                    if det_after is not None:
                        cur_idx = det_after
                    elif depth == 0:
                        # A popup might still be open over the root bar; try collapsing it with DOWN
                        player.navigate(NAV_DOWN, settle_sec=0.6)
                        det_after = _detect_current_idx(player.snapshot())
                        if det_after is not None:
                            cur_idx = det_after

                ok_f, cur_idx = _focus_item(idx, cur_idx)
                if not ok_f:
                    if log_cb:
                        log_cb(
                            f"Could not verify highlight on '{label}'; skipping.",
                            f"target={idx} labels={labels} last_hl={last_hl_raw!r} strip={strip_box}",
                            "warn",
                            "disc_menu",
                        )
                    continue

                hl_img = player.snapshot()
                before_ocr_keys = {_norm_key(str(ln.get("text") or "")) for ln in run_ocr(hl_img) if ln.get("text")}
                outcome, (nt, nc, nlen, _ntm), best_img, vmeta = player.wait_after_activate(
                    expect_long_video=(kind == "play_main"),
                )
                _check_cancel(cancel_event)

                if outcome == "video":
                    if vmeta.get("stalled_bumper"):
                        if log_cb:
                            log_cb(
                                f"Skipped stalled short bumper after '{label}' ({format_duration((vmeta.get('duration_ms') or nlen) / 1000.0)} [{vmeta.get('playlist', '')}]).",
                                f"path={full_breadcrumb!r} stalled_bumper=True",
                                "warn",
                                "disc_menu",
                            )
                    else:
                        _record_video(
                            label=label,
                            full_breadcrumb=full_breadcrumb,
                            kind=kind,
                            suggested_plex=it.get("suggested_plex_folder"),
                            vlc_title=nt,
                            vlc_chapter=nc,
                            meta=vmeta,
                            ln_ms=nlen,
                            best_img=best_img,
                            fallback_img=hl_img,
                            menu_thumb_id=thumb_id,
                        )
                    player.return_to_top_menu()
                elif depth < max_depth and crawled_menu_count < max_screens:
                    post_img = best_img if best_img is not None else player.snapshot()
                    p_ocr, p_analysis = run_ocr(post_img), None
                    post_ocr_keys = {_norm_key(str(ln.get("text") or "")) for ln in p_ocr if ln.get("text")}
                    # Check if a new submenu/popup opened (either new OCR text or AI detects non-persistent child items)
                    p_analysis = analyzer(post_img, full_breadcrumb, p_ocr)
                    child_anc = set(ancestor_labels) | {raw_label.strip().lower()}
                    p_active, _ = _filter_persistent(p_analysis.get("items") or [], depth + 1, child_anc)
                    p_sig = tuple(sorted(_norm_key(str(x.get("label") or "")) for x in p_active))
                    cur_sig = tuple(sorted(_norm_key(l) for l in labels))
                    if p_sig == cur_sig and post_ocr_keys == before_ocr_keys and nt == player.top_menu_idx:
                        continue

                    def _reopen_from_list(target_i: int = idx) -> bool:
                        if not ensure_parent():
                            return False
                        d_i = _detect_current_idx(player.snapshot())
                        ok_r, _ = _focus_item(target_i, d_i if d_i is not None else 0)
                        if not ok_r:
                            return False
                        player.navigate(NAV_ACTIVATE, settle_sec=1.8)
                        st_t, _, st_ln, _ = player.get_state()
                        if st_t != player.top_menu_idx and st_ln > 0:
                            player.return_to_top_menu()
                            return False
                        return True

                    _crawl_screen(
                        cur_path=full_breadcrumb,
                        depth=depth + 1,
                        ensure_parent=_reopen_from_list,
                        parent_open_label=raw_label,
                        ancestor_labels=child_anc,
                        parent_panel_box=parent_panel_box,
                        pre_img=post_img,
                        pre_ocr=p_ocr,
                        pre_analysis=p_analysis,
                    )
                    if pos + 1 < len(wanted):
                        # Collapse popup or return to Top Menu before next sibling
                        child_layout = str(p_analysis.get("layout") or "").strip().lower()
                        child_exit = NAV_LEFT if child_layout in ("vertical", "carousel_vertical") else NAV_DOWN
                        for cand_exit in dict.fromkeys((child_exit, NAV_DOWN, NAV_LEFT, NAV_POPUP)):
                            if _detect_current_idx(player.snapshot()) is not None:
                                break
                            player.navigate(cand_exit, settle_sec=0.7)
                        if _detect_current_idx(player.snapshot()) is None:
                            player.return_to_top_menu()

        _crawl_screen(cur_path="", depth=0, ensure_parent=_ensure_at_root)

    if progress_cb:
        progress_cb(
            {
                "pct": 100.0,
                "message": f"Crawled {crawled_menu_count} Blu-ray menu screen(s) and found {len(entries)} playable item(s).",
                "entries_found": len(entries),
            }
        )
    return entries, screens


def crawl_bluray_menus_subprocess(
    drive_root: str,
    vlc_path: str = r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    makemkvcon_path: str = r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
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
    cancel_event: threading.Event | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[DvdMenuEntry], list[dict[str, Any]]]:
    """Run ``crawl_bluray_menus`` in an isolated hidden child process for clean JVM & env state."""
    _check_cancel(cancel_event)

    encrypted = has_bluray_encryption(drive_root)
    is_bdj = has_bdj_content(drive_root)
    dll_dir, makemkv_dir, dll_src = prepare_bluray_dlls(
        makemkvcon_path=makemkvcon_path,
        vlc_path=vlc_path,
        cache_dir=cache_dir,
    )
    if encrypted and dll_dir is None:
        raise RuntimeError(
            "This Blu-ray is encrypted (AACS/BD+), and neither VLC's libaacs.dll nor MakeMKV's "
            "libmmbd64.dll was found. Install MakeMKV (or enable VLC integration) and try again."
        )

    java_home = find_java_home() if is_bdj else None
    if is_bdj and not java_home and log_cb:
        log_cb(
            "No 64-bit Java runtime found; BD-J Blu-ray menus require 64-bit Java (JRE/JDK 8 recommended).",
            "has_bdj=True java_home=None",
            "warn",
            "disc_menu",
        )
    elif log_cb:
        log_cb(
            f"Prepared Blu-ray runtime ({'BD-J' if is_bdj else 'HDMV'}, decryption: {dll_src or 'none needed'}).",
            f"encrypted={encrypted} bdj={is_bdj} dll_src={dll_src!r} java_home={java_home!r}",
            "info",
            "disc_menu",
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="mkvauto_bdcrawl_"))
    try:
        pers_root = tmp_dir / "persistent"
        bd_cache_root = tmp_dir / "bd_cache"
        pers_root.mkdir(parents=True, exist_ok=True)
        bd_cache_root.mkdir(parents=True, exist_ok=True)
        bd_debug_file = tmp_dir / "bd_debug.log"
        job_path = tmp_dir / "job.json"
        events_path = tmp_dir / "events.jsonl"
        result_path = tmp_dir / "result.json"
        cancel_path = tmp_dir / "cancel.flag"

        job = {
            "drive_root": drive_root,
            "vlc_path": vlc_path,
            "provider": provider,
            "ollama_base_url": ollama_base_url,
            "ollama_model": ollama_model,
            "gemini_model": gemini_model,
            "max_screens": max_screens,
            "max_depth": max_depth,
            "bd_debug_file": str(bd_debug_file),
            "dll_dir": str(dll_dir) if dll_dir else "",
            "makemkv_dir": str(makemkv_dir) if makemkv_dir else "",
            "cancel_file": str(cancel_path),
        }
        job_path.write_text(json.dumps(job), encoding="utf-8")

        env = build_bluray_subprocess_env(
            vlc_path=vlc_path,
            makemkvcon_path=makemkvcon_path,
            persistent_root=pers_root,
            cache_root=bd_cache_root,
            bd_debug_file=bd_debug_file,
            dll_dir=dll_dir,
            makemkv_dir=makemkv_dir,
            java_home=java_home,
        )
        # Pass API keys via process environment instead of writing them to job.json
        if ollama_api_key:
            env["MKVAUTO_WORKER_OLLAMA_KEY"] = ollama_api_key
        if gemini_api_key:
            env["MKVAUTO_WORKER_GEMINI_KEY"] = gemini_api_key

        if is_frozen():
            cmd = [
                sys.executable,
                "--menu-crawl-worker",
                "--job",
                str(job_path),
                "--events",
                str(events_path),
                "--result",
                str(result_path),
            ]
        else:
            run_py = Path(__file__).resolve().parents[2] / "run.py"
            cmd = [
                sys.executable,
                str(run_py),
                "--menu-crawl-worker",
                "--job",
                str(job_path),
                "--events",
                str(events_path),
                "--result",
                str(result_path),
            ]

        events_offset = 0
        events_buf = b""

        def _drain_events() -> None:
            nonlocal events_offset, events_buf
            if not events_path.is_file():
                return
            try:
                with events_path.open("rb") as ef:
                    ef.seek(events_offset)
                    chunk = ef.read()
                    events_offset += len(chunk)
            except OSError:
                return
            if not chunk:
                return
            events_buf += chunk
            if b"\n" not in events_buf:
                return
            complete, events_buf = events_buf.rsplit(b"\n", 1)
            for line in complete.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "log" and log_cb:
                    log_cb(
                        str(ev.get("human") or ""),
                        str(ev.get("nerd") or ""),
                        str(ev.get("level") or "info"),
                        str(ev.get("stage") or "disc_menu"),
                    )
                elif etype == "progress" and progress_cb:
                    progress_cb(dict(ev.get("payload") or {}))

        def _kill_proc_tree() -> None:
            if proc.poll() is not None:
                return
            if sys.platform == "win32":
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2.0,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
            if proc.poll() is None:
                proc.kill()

        timeout_sec = 1080.0
        start_t = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while proc.poll() is None:
                _drain_events()
                if cancel_event is not None and cancel_event.is_set():
                    # Kill the disposable worker tree immediately (no multi-second grace wait
                    # while VLC/JVM/Ollama/OCR are blocked on I/O).
                    _kill_proc_tree()
                    raise OperationCancelledError("Blu-ray menu crawl stopped by user.")
                if (time.monotonic() - start_t) > timeout_sec:
                    _kill_proc_tree()
                    raise RuntimeError(f"Blu-ray menu crawl timed out after {int(timeout_sec)} seconds.")
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.2):
                        _kill_proc_tree()
                        raise OperationCancelledError("Blu-ray menu crawl stopped by user.")
                else:
                    time.sleep(0.2)
        finally:
            if proc.poll() is None:
                _kill_proc_tree()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        _drain_events()

        if result_path.is_file():
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            if payload.get("cancelled"):
                raise OperationCancelledError(str(payload.get("error") or "Blu-ray menu crawl stopped by user."))
            if not payload.get("ok"):
                err_msg = str(payload.get("error") or "Blu-ray menu crawl worker failed.")
                if is_bdj and not java_home and "java" not in err_msg.lower():
                    err_msg += " (This disc uses BD-J menus; install 64-bit Java 8+ JRE/JDK.)"
                raise RuntimeError(err_msg)
            entries = [DvdMenuEntry.model_validate(e) for e in (payload.get("entries") or [])]
            screens = [dict(sc) for sc in (payload.get("screens") or [])]
            return entries, screens

        err_tail = ""
        if bd_debug_file.is_file():
            try:
                size = bd_debug_file.stat().st_size
                with bd_debug_file.open("rb") as df:
                    if size > 1024:
                        df.seek(size - 1024)
                    err_tail = df.read().decode("utf-8", "replace").strip()[-400:]
            except OSError:
                err_tail = ""
        raise RuntimeError(
            f"Blu-ray menu crawl worker exited unexpectedly (code {proc.returncode})."
            + (f" Details: {err_tail}" if err_tail else "")
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_menu_crawl_worker(job_path: str, events_path: str, result_path: str) -> int:
    """Entry point invoked by ``run.py --menu-crawl-worker`` inside the child process."""
    ev_lock = threading.Lock()
    ev_file = Path(events_path)

    def _emit_event(obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with ev_lock:
            with ev_file.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def _log(human: str, nerd: str = "", level: str = "info", stage: str = "disc_menu") -> None:
        _emit_event({"type": "log", "human": human, "nerd": nerd, "level": level, "stage": stage})

    def _progress(payload: dict[str, Any]) -> None:
        _emit_event({"type": "progress", "payload": payload})

    cancel_ev = threading.Event()
    stop_watch = threading.Event()
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        cancel_file = Path(job["cancel_file"]) if job.get("cancel_file") else None

        if cancel_file is not None:
            def _watch_cancel() -> None:
                while not stop_watch.is_set():
                    if cancel_file.is_file():
                        cancel_ev.set()
                        return
                    time.sleep(0.2)

            threading.Thread(target=_watch_cancel, daemon=True).start()

        entries, screens = crawl_bluray_menus(
            drive_root=str(job["drive_root"]),
            vlc_path=str(job.get("vlc_path") or ""),
            provider=str(job.get("provider") or "ollama"),
            ollama_base_url=str(job.get("ollama_base_url") or "http://127.0.0.1:11434"),
            ollama_model=str(job.get("ollama_model") or "gemma4:12b"),
            ollama_api_key=os.environ.get("MKVAUTO_WORKER_OLLAMA_KEY", "") or str(job.get("ollama_api_key") or ""),
            gemini_api_key=os.environ.get("MKVAUTO_WORKER_GEMINI_KEY", "") or str(job.get("gemini_api_key") or ""),
            gemini_model=str(job.get("gemini_model") or "gemini-2.5-flash"),
            max_screens=int(job.get("max_screens") or 35),
            max_depth=int(job.get("max_depth") or 5),
            log_cb=_log,
            progress_cb=_progress,
            bd_debug_file=Path(job["bd_debug_file"]) if job.get("bd_debug_file") else None,
            dll_dir=Path(job["dll_dir"]) if job.get("dll_dir") else None,
            makemkv_dir=Path(job["makemkv_dir"]) if job.get("makemkv_dir") else None,
            cancel_event=cancel_ev,
        )
        Path(result_path).write_text(
            json.dumps(
                {
                    "ok": True,
                    "entries": [e.model_dump() for e in entries],
                    "screens": screens,
                }
            ),
            encoding="utf-8",
        )
        stop_watch.set()
        # Exit immediately so non-daemon HotSpot/BD-J threads cannot block worker teardown
        os._exit(0)
    except OperationCancelledError as exc:
        Path(result_path).write_text(json.dumps({"ok": False, "cancelled": True, "error": str(exc)}), encoding="utf-8")
        stop_watch.set()
        os._exit(2)
    except Exception as exc:
        Path(result_path).write_text(json.dumps({"ok": False, "error": str(exc)}), encoding="utf-8")
        stop_watch.set()
        os._exit(1)
    finally:
        stop_watch.set()
