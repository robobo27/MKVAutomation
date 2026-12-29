"""Unit tests for Blu-ray menu detection, MPLS parsing, DLL/env prep, crawling, and exact mapping."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from mkvautomation.app import create_app
from mkvautomation.bluray import (
    NAV_ACTIVATE,
    NAV_DOWN,
    NAV_LEFT,
    NAV_RIGHT,
    NAV_UP,
    _derive_panel_box,
    _detect_highlighted_by_ocr_pixels,
    _filter_bright_ocr_lines,
    _find_bright_white_ocr_clusters,
    _find_matching_slot,
    _gallery_has_video_child,
    _is_skip_label,
    _looks_like_noisy_ocr,
    _merge_wrapped_bar_items,
    build_bluray_subprocess_env,
    clean_carousel_label,
    crawl_bluray_menus,
    has_bdj_content,
    has_bluray_encryption,
    is_bluray_root,
    parse_bdmv_playlists,
    prepare_bluray_dlls,
)
from mkvautomation.dvd_menu_crawler import (
    crawl_dvd_menus,
    extract_embedded_mkv_title,
    is_boilerplate_embedded_mkv_title,
    map_menu_entries_to_disc_titles,
    normalize_extra_folder,
)
from mkvautomation.models import DiscStream, DiscTitle, DriveStatus, DvdMenuEntry


def _make_mpls_bytes(items: list[tuple[str, float]], chapter_count: int = 1) -> bytes:
    """Build a minimal valid MPLS0200 binary payload for testing."""
    play_items_buf = bytearray()
    for clip_id, dur_sec in items:
        in_t = 45000
        out_t = in_t + int(round(dur_sec * 45000.0))
        body = bytearray(22)
        body[0:5] = clip_id[:5].encode("ascii")
        body[5:9] = b"M2TS"
        struct.pack_into(">II", body, 12, in_t, out_t)
        play_items_buf += struct.pack(">H", len(body)) + body

    pl_section = bytearray(10)
    struct.pack_into(">I", pl_section, 0, len(pl_section) - 4 + len(play_items_buf))
    struct.pack_into(">H", pl_section, 6, len(items))
    pl_section += play_items_buf

    marks_section = bytearray(6)
    struct.pack_into(">I", marks_section, 0, 2 + chapter_count * 14)
    struct.pack_into(">H", marks_section, 4, chapter_count)
    for idx in range(chapter_count):
        m = bytearray(14)
        m[1] = 1  # entry mark (chapter)
        struct.pack_into(">HI", m, 2, 0, 45000 + idx * 45000)
        marks_section += m

    pl_start = 40
    marks_start = pl_start + len(pl_section)
    header = bytearray(40)
    header[0:8] = b"MPLS0200"
    struct.pack_into(">II", header, 8, pl_start, marks_start)
    return bytes(header + pl_section + marks_section)


def test_parse_mpls_file_and_bluray_detection(tmp_path: Path) -> None:
    bd = tmp_path / "disc"
    (bd / "BDMV" / "PLAYLIST").mkdir(parents=True)
    (bd / "BDMV" / "JAR").mkdir(parents=True)
    (bd / "AACS").mkdir(parents=True)
    (bd / "BDMV" / "JAR" / "04001.jar").write_bytes(b"PK")
    (bd / "BDMV" / "PLAYLIST" / "00203.mpls").write_bytes(_make_mpls_bytes([("01241", 219.428)], chapter_count=2))
    (bd / "BDMV" / "PLAYLIST" / "00211.mpls").write_bytes(
        _make_mpls_bytes([("01370", 120.0), ("01482", 72.275)], chapter_count=1)
    )

    assert is_bluray_root(str(bd)) is True
    assert is_bluray_root(str(tmp_path / "missing")) is False
    assert has_bdj_content(str(bd)) is True
    assert has_bluray_encryption(str(bd)) is True

    pls = parse_bdmv_playlists(str(bd))
    assert set(pls.keys()) == {"00203.mpls", "00211.mpls"}
    assert pls["00203.mpls"]["duration_ms"] == 219428
    assert pls["00203.mpls"]["clips"] == ["01241.m2ts"]
    assert pls["00203.mpls"]["chapters"] == 2
    assert pls["00211.mpls"]["clips"] == ["01370.m2ts", "01482.m2ts"]
    assert pls["00211.mpls"]["duration_ms"] == 192275


def test_prepare_bluray_dlls_and_subprocess_env(tmp_path: Path) -> None:
    mkv_dir = tmp_path / "MakeMKV"
    vlc_dir = tmp_path / "VLC"
    cache_dir = tmp_path / "cache"
    mkv_dir.mkdir()
    vlc_dir.mkdir()
    (mkv_dir / "libmmbd64.dll").write_bytes(b"FAKE-MMBD-64")
    (mkv_dir / "makemkvcon64.exe").write_bytes(b"EXE")
    (vlc_dir / "vlc.exe").write_bytes(b"VLC")

    dll_dir, out_mkv, src = prepare_bluray_dlls(str(mkv_dir / "makemkvcon64.exe"), str(vlc_dir / "vlc.exe"), cache_dir)
    assert dll_dir == cache_dir / "bluray_dlls"
    assert out_mkv == mkv_dir
    assert "libmmbd64" in src
    assert (dll_dir / "libaacs.dll").read_bytes() == b"FAKE-MMBD-64"
    assert (dll_dir / "libbdplus.dll").read_bytes() == b"FAKE-MMBD-64"

    env = build_bluray_subprocess_env(
        vlc_path=str(vlc_dir / "vlc.exe"),
        makemkvcon_path=str(mkv_dir / "makemkvcon64.exe"),
        persistent_root=tmp_path / "pers",
        cache_root=tmp_path / "bd_cache",
        bd_debug_file=tmp_path / "bd.log",
        dll_dir=dll_dir,
        makemkv_dir=out_mkv,
        java_home=r"C:\Program Files\Java\jre1.8.0_451",
        base_env={"PATH": r"C:\Windows\System32"},
    )
    assert env["LIBAACS_PATH"] == str(dll_dir / "libaacs.dll")
    assert env["LIBBDPLUS_PATH"] == str(dll_dir / "libbdplus.dll")
    assert env["JAVA_HOME"] == r"C:\Program Files\Java\jre1.8.0_451"
    assert env["LIBBLURAY_PERSISTENT_STORAGE"] == "0"
    assert env["LIBBLURAY_PERSISTENT_ROOT"] == str(tmp_path / "pers")
    assert env["BD_DEBUG_MASK"] == "0x840"
    assert env["BD_DEBUG_FILE"] == str(tmp_path / "bd.log")
    assert env["PATH"].startswith(str(dll_dir))

    # When VLC already has libaacs.dll, reuse VLC directory directly
    (vlc_dir / "libaacs.dll").write_bytes(b"NATIVE")
    dll_dir2, out_mkv2, src2 = prepare_bluray_dlls(str(mkv_dir / "makemkvcon64.exe"), str(vlc_dir / "vlc.exe"), cache_dir)
    assert dll_dir2 == vlc_dir
    assert out_mkv2 is None
    assert "VLC" in src2


def test_clean_carousel_label_and_slot_matching() -> None:
    assert clean_carousel_label("Top Secret Guide to Becoming > an Elite Agent") == "Top Secret Guide to Becoming an Elite Agent"
    assert clean_carousel_label("Do the Penguin < Shake with > tWitch") == "Do the Penguin Shake with tWitch"
    assert clean_carousel_label("« \u201cCelebrate\u201d Music Video by Pitbull »") == '"Celebrate" Music Video by Pitbull'
    slots = [
        "Top Secret Guide to Becoming an Elite Agent",
        '"He is Dave" Music Video',
        "Theatrical Trailer",
    ]
    assert _find_matching_slot("Top Secret Guide to Becoming an Elite Agent", slots) == 0
    assert _find_matching_slot("He is Dave Music Video", slots) == 1
    assert _find_matching_slot("Unrelated Menu", slots) is None
    assert _is_skip_label("Intro (Audio Only)") is True
    assert _is_skip_label("Orangefinger") is False

    # Drifted AI box [97, 84, 100, 100] is ignored in favor of OCR anchor above dimmed parent
    parent_box = (66.9, 64.0, 100.0, 86.0)
    ocr = [
        {"text": "Play All", "x": 82.0, "y": 54.0, "x0": 79.0, "y0": 52.0, "x1": 85.0, "y1": 56.0},
        {"text": "Sneak Peek", "x": 82.0, "y": 75.0, "x0": 76.0, "y0": 73.0, "x1": 88.0, "y1": 77.0},
    ]
    child_box = _derive_panel_box(
        [{"label": "Play All", "x": 82, "y": 54}],
        [{"label": "EXTRAS", "x": 82, "y": 91}],
        ocr,
        [97.0, 84.0, 100.0, 100.0],
        exclude_labels={"extras", "sneak peek"},
        parent_panel_box=parent_box,
    )
    assert child_box[0] <= 67.0 and child_box[2] >= 99.0
    assert child_box[1] <= 44.0 and 63.0 <= child_box[3] <= 66.0


class _FakeBlurayPlayer:
    """Simulates a sticky Fox-style BD-J menu with a wrapping carousel and nested submenu."""

    def __init__(self) -> None:
        self.top_menu_idx = 0
        self.current_playlist = "00174.mpls"
        self.menu_playlists = {"00174.mpls"}
        self.playlist_map = {
            "00801.mpls": {"duration_ms": 5509504, "duration_sec": 5509.504, "clips": ["00002.m2ts"]},
            "00203.mpls": {"duration_ms": 219428, "duration_sec": 219.428, "clips": ["01241.m2ts"]},
            "00260.mpls": {"duration_ms": 112487, "duration_sec": 112.487, "clips": ["01261.m2ts"]},
            "00262.mpls": {"duration_ms": 127085, "duration_sec": 127.085, "clips": ["01262.m2ts"]},
            "00217.mpls": {"duration_ms": 145187, "duration_sec": 145.187, "clips": ["01375.m2ts"]},
        }
        self.mode = "root"  # root | extras | sneak | video
        self.root_idx = 0
        self.extras_idx = 0
        self.sneak_idx = 0
        self.extras_slots = [
            "Top Secret Guide",
            "Gallery",
            "Sneak Peek",
            "Theatrical Trailer",
        ]
        self.sneak_items = ["Home Trailer", "Turbo Trailer"]
        self.return_calls = 0

    def get_state(self) -> tuple[int, int, int, int]:
        return (0, 0, 0, 0)

    def snapshot(self) -> Image.Image:
        # Encode current UI state across the full frame so any crop carries (code, sub, 200)
        code = {"root": 100, "extras": 140, "sneak": 180}[self.mode]
        sub = {"root": self.root_idx, "extras": self.extras_idx, "sneak": self.sneak_idx}[self.mode]
        return Image.new("RGB", (960, 540), (code, sub, 200))

    def navigate(self, action: int, settle_sec: float = 0.0) -> None:
        _ = settle_sec
        if self.mode == "root":
            if action == NAV_RIGHT:
                self.root_idx = min(3, self.root_idx + 1)
            elif action == NAV_LEFT:
                self.root_idx = max(0, self.root_idx - 1)
            elif action == NAV_ACTIVATE and self.root_idx == 3:
                self.mode = "extras"
        elif self.mode == "extras":
            if action == NAV_RIGHT:
                self.extras_idx = (self.extras_idx + 1) % len(self.extras_slots)
            elif action == NAV_LEFT:
                self.extras_idx = (self.extras_idx - 1) % len(self.extras_slots)
            elif action == NAV_DOWN:
                self.mode = "root"
            elif action == NAV_ACTIVATE and self.extras_idx == 2:
                self.mode = "sneak"
        elif self.mode == "sneak":
            if action == NAV_DOWN:
                self.sneak_idx = min(1, self.sneak_idx + 1)
            elif action == NAV_UP:
                self.sneak_idx = max(0, self.sneak_idx - 1)
            elif action == NAV_LEFT:
                self.mode = "extras"

    def wait_after_activate(
        self, *, expect_long_video: bool = False, max_wait_sec: float = 12.0
    ) -> tuple[str, tuple[int, int, int, int], Image.Image | None, dict[str, Any]]:
        _ = (expect_long_video, max_wait_sec)
        vid_img = Image.new("RGB", (960, 540), (120, 160, 200))
        if self.mode == "root":
            if self.root_idx == 0:
                self.current_playlist = "00801.mpls"
                return ("video", (1, 0, 5509504, 1000), vid_img, {"playlist": "00801.mpls", "duration_ms": 5509504, "clips": ["00002.m2ts"]})
            if self.root_idx == 3:
                self.mode = "extras"
                return ("maybe_submenu", (0, 0, 0, 0), self.snapshot(), {})
        elif self.mode == "extras":
            slot = self.extras_slots[self.extras_idx]
            if slot == "Top Secret Guide":
                return ("video", (1, 0, 219428, 1000), vid_img, {"playlist": "00203.mpls", "duration_ms": 219428, "clips": ["01241.m2ts"]})
            if slot == "Sneak Peek":
                self.mode = "sneak"
                return ("maybe_submenu", (0, 0, 0, 0), self.snapshot(), {})
            if slot == "Theatrical Trailer":
                return ("video", (1, 0, 145187, 1000), vid_img, {"playlist": "00217.mpls", "duration_ms": 145187, "clips": ["01375.m2ts"]})
        elif self.mode == "sneak":
            item = self.sneak_items[self.sneak_idx]
            if item == "Home Trailer":
                return ("video", (1, 0, 112487, 1000), vid_img, {"playlist": "00260.mpls", "duration_ms": 112487, "clips": ["01261.m2ts"]})
            if item == "Turbo Trailer":
                return ("video", (1, 0, 127085, 1000), vid_img, {"playlist": "00262.mpls", "duration_ms": 127085, "clips": ["01262.m2ts"]})
        return ("maybe_submenu", (0, 0, 0, 0), self.snapshot(), {})

    def return_to_top_menu(self, max_wait_sec: float = 30.0) -> bool:
        _ = max_wait_sec
        self.return_calls += 1
        self.current_playlist = "00174.mpls"
        # Sticky BD-J keeps self.mode / cursor index intact!
        return True

    def close(self) -> None:
        pass

    def __enter__(self) -> "_FakeBlurayPlayer":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _decode_state(img: Image.Image) -> tuple[str, int]:
    # Full frame encodes state at (0,0); popup crop has (650..750, 320..380) -> scan first non-bg pixel
    r, g, b = img.getpixel((0, 0))
    if b != 200:
        w, h = img.size
        for x in range(0, w, 10):
            for y in range(0, h, 10):
                pr, pg, pb = img.getpixel((x, y))
                if pb == 200:
                    r, g, b = pr, pg, pb
                    break
            if b == 200:
                break
    return ({100: "root", 140: "extras", 180: "sneak"}.get(r, "unknown"), g)


def test_crawl_bluray_menus_carousel_sticky_and_dfs(tmp_path: Path) -> None:
    player = _FakeBlurayPlayer()

    def fake_ocr(img: Image.Image) -> list[dict[str, Any]]:
        mode, sub = _decode_state(img)
        if img.size != (960, 540):
            if mode == "extras":
                lbl = player.extras_slots[sub]
                return [{"text": f"< {lbl} >", "x": 50.0, "y": 50.0, "x0": 10.0, "y0": 30.0, "x1": 90.0, "y1": 70.0}]
            return []
        if mode == "root":
            return [
                {"text": "PLAY", "x": 17.0, "y": 91.0, "x0": 10.0, "y0": 88.0, "x1": 24.0, "y1": 94.0},
                {"text": "SET UP", "x": 39.0, "y": 91.0, "x0": 32.0, "y0": 88.0, "x1": 46.0, "y1": 94.0},
                {"text": "SEARCH", "x": 60.0, "y": 91.0, "x0": 53.0, "y0": 88.0, "x1": 67.0, "y1": 94.0},
                {"text": "EXTRAS", "x": 82.0, "y": 91.0, "x0": 75.0, "y0": 88.0, "x1": 89.0, "y1": 94.0},
            ]
        if mode == "extras":
            lbl = player.extras_slots[sub]
            return [
                {"text": f"{lbl} >", "x": 82.0, "y": 75.0, "x0": 70.0, "y0": 68.0, "x1": 94.0, "y1": 82.0},
                {"text": "PLAY", "x": 17.0, "y": 91.0, "x0": 10.0, "y0": 88.0, "x1": 24.0, "y1": 94.0},
                {"text": "EXTRAS", "x": 82.0, "y": 91.0, "x0": 75.0, "y0": 88.0, "x1": 89.0, "y1": 94.0},
            ]
        if mode == "sneak":
            return [
                {"text": "Home Trailer", "x": 50.0, "y": 40.0, "x0": 35.0, "y0": 35.0, "x1": 65.0, "y1": 45.0},
                {"text": "Turbo Trailer", "x": 50.0, "y": 55.0, "x0": 35.0, "y0": 50.0, "x1": 65.0, "y1": 60.0},
            ]
        return []

    def fake_ai(img: Image.Image, mpath: str, ocr_lines: list[dict[str, Any]]) -> dict[str, Any]:
        _ = ocr_lines
        mode, sub = _decode_state(img)
        if mode == "root":
            labels = ["PLAY", "SET UP", "SEARCH", "EXTRAS"]
            return {
                "menu_type": "main_menu",
                "menu_title": "Penguins of Madagascar",
                "layout": "horizontal",
                "has_carousel_arrows": False,
                "active_panel_box": None,
                "highlighted_index": sub,
                "highlighted_label": labels[sub],
                "items": [
                    {"label": "PLAY", "kind": "play_main", "is_persistent_nav": False, "x": 17, "y": 91},
                    {"label": "SET UP", "kind": "setup_audio", "is_persistent_nav": False, "x": 39, "y": 91},
                    {"label": "SEARCH", "kind": "search", "is_persistent_nav": False, "x": 60, "y": 91},
                    {"label": "EXTRAS", "kind": "submenu_extras", "is_persistent_nav": False, "x": 82, "y": 91},
                ],
            }
        if mode == "extras":
            lbl = player.extras_slots[sub]
            return {
                "menu_type": "extras_menu",
                "menu_title": "EXTRAS",
                "layout": "carousel_horizontal",
                "has_carousel_arrows": True,
                "active_panel_box": [68.0, 62.0, 96.0, 84.0],
                "highlighted_index": 0,
                "highlighted_label": lbl,
                "items": [
                    {"label": lbl, "kind": "extra_clip", "is_persistent_nav": False, "x": 82, "y": 75},
                    {"label": "PLAY", "kind": "play_main", "is_persistent_nav": True, "x": 17, "y": 91},
                    {"label": "EXTRAS", "kind": "submenu_extras", "is_persistent_nav": True, "x": 82, "y": 91},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": mpath or "Sneak Peek",
            "layout": "vertical",
            "has_carousel_arrows": False,
            "active_panel_box": None,
            "highlighted_index": sub,
            "highlighted_label": player.sneak_items[sub],
            "items": [
                {"label": "Home Trailer", "kind": "trailer", "is_persistent_nav": False, "x": 50, "y": 40},
                {"label": "Turbo Trailer", "kind": "trailer", "is_persistent_nav": False, "x": 50, "y": 55},
            ],
        }

    def fake_hl(img: Image.Image, candidates: list[str], ocr_lines: list[dict[str, Any]]) -> str | None:
        _ = (candidates, ocr_lines)
        mode, sub = _decode_state(img)
        if mode == "root":
            return ["PLAY", "SET UP", "SEARCH", "EXTRAS"][sub]
        if mode == "sneak":
            return player.sneak_items[sub]
        return None

    with patch("mkvautomation.bluray.THUMBS_DIR", tmp_path), patch("mkvautomation.dvd_menu_crawler.THUMBS_DIR", tmp_path):
        entries, screens = crawl_bluray_menus(
            drive_root="H:\\",
            player_factory=lambda: player,
            ai_analyzer=fake_ai,
            highlight_identifier=fake_hl,
            ocr_fn=fake_ocr,
        )

    assert [e.label for e in entries] == [
        "PLAY",
        "Top Secret Guide",
        "Home Trailer",
        "Turbo Trailer",
        "Theatrical Trailer",
    ]
    assert [e.source_playlist for e in entries] == [
        "00801.mpls",
        "00203.mpls",
        "00260.mpls",
        "00262.mpls",
        "00217.mpls",
    ]
    assert entries[2].suggested_folder == "Trailers"
    assert entries[3].suggested_folder == "Trailers"
    assert all(e.video_thumb for e in entries)
    assert any(sc.get("is_video") and sc.get("menu_title") == "Top Secret Guide" for sc in screens)


def test_map_menu_entries_exact_mpls_clip_and_stream_tiebreak() -> None:
    def _streams(audio_n: int, sub_n: int) -> list[DiscStream]:
        out: list[DiscStream] = []
        for i in range(audio_n):
            out.append(DiscStream(stream_id=i, stream_type="audio", lang_code="eng"))
        for i in range(sub_n):
            out.append(DiscStream(stream_id=10 + i * 2, stream_type="subtitles", is_forced=False))
            out.append(DiscStream(stream_id=11 + i * 2, stream_type="subtitles", is_forced=True))
        return out

    titles = [
        DiscTitle(title_id=0, duration_str="1:31:49", duration_sec=5509, role_guess="main_feature", output_filename="t00.mkv"),
        DiscTitle(title_id=3, duration_str="0:03:12", duration_sec=192, role_guess="extra", output_filename="t03.mkv"),
        DiscTitle(title_id=4, duration_str="0:03:12", duration_sec=192, role_guess="extra", output_filename="t04.mkv"),
        DiscTitle(title_id=16, duration_str="0:03:39", duration_sec=219, role_guess="extra", output_filename="t16.mkv"),
        DiscTitle(title_id=18, duration_str="0:02:26", duration_sec=146, role_guess="extra", output_filename="t18.mkv", streams=_streams(1, 3)),
        DiscTitle(title_id=23, duration_str="0:02:26", duration_sec=146, role_guess="extra", output_filename="t23.mkv", streams=_streams(1, 10)),
    ]
    messages = [
        "File 00801.mpls was added as title #0",
        "File 00211.mpls was added as title #3",
        "File 00212.mpls was added as title #4",
        "File 01241.m2ts was added as title #16",
        "File 01360.m2ts was added as title #18",
        "File 01367.m2ts was added as title #23",
    ]
    pl_map = {
        "00801.mpls": {"duration_ms": 5509504, "duration_sec": 5509.504, "clips": ["00002.m2ts"]},
        "00851.mpls": {"duration_ms": 5509504, "duration_sec": 5509.504, "clips": ["00002.m2ts"]},
        "00203.mpls": {"duration_ms": 219428, "duration_sec": 219.428, "clips": ["01241.m2ts"]},
        "00163.mpls": {"duration_ms": 146146, "duration_sec": 146.146, "clips": ["01360.m2ts"]},
        "00208.mpls": {"duration_ms": 146146, "duration_sec": 146.146, "clips": ["01367.m2ts"]},
    }
    entries = [
        # Duplicate alias playlist 00851.mpls -> matches 00801.mpls via shared clip 00002.m2ts
        DvdMenuEntry(label="PLAY", kind="play_main", duration_sec=5509.504, duration_ms=5509504, source_playlist="00851.mpls"),
        # Exact playlist picks #4 (00212.mpls) over identical-length #3 (00211.mpls)
        DvdMenuEntry(label="Celebrate", kind="extra_clip", duration_sec=192.275, duration_ms=192275, source_playlist="00212.mpls"),
        # Single-clip .m2ts match picks #16 (01241.m2ts)
        DvdMenuEntry(label="Top Secret Guide", kind="extra_clip", duration_sec=219.428, duration_ms=219428, source_playlist="00203.mpls", source_clips=["01241.m2ts"]),
        # No playlist/clip metadata: tie-break identical 146.146s by non-forced subtitle count (10 -> #23)
        DvdMenuEntry(label="Deleted Scene", kind="deleted_scene", duration_sec=146.146, duration_ms=146146, audio_count=1, sub_count=10),
    ]

    map_menu_entries_to_disc_titles(entries, titles, messages=messages, playlist_map=pl_map)
    assert entries[0].matched_makemkv_title_id == 0
    assert entries[1].matched_makemkv_title_id == 4
    assert entries[2].matched_makemkv_title_id == 16
    assert entries[3].matched_makemkv_title_id == 23
    assert all(e.match_confidence == "high" for e in entries)


def test_map_menu_entries_play_all_does_not_steal_specific_clip() -> None:
    titles = [
        DiscTitle(title_id=17, duration_str="0:02:26", duration_sec=146, source_filename="01358.m2ts", output_filename="t17.mkv"),
        DiscTitle(title_id=18, duration_str="0:02:26", duration_sec=146, source_filename="01360.m2ts", output_filename="t18.mkv"),
    ]
    entries = [
        DvdMenuEntry(label="Sneak Peek - Play All", duration_sec=146.146, duration_ms=146146, source_playlist="00218.mpls", source_clips=["01360.m2ts"]),
        DvdMenuEntry(label="Home", duration_sec=146.146, duration_ms=146146, source_playlist="00223.mpls", source_clips=["01360.m2ts"]),
    ]
    map_menu_entries_to_disc_titles(entries, titles)
    assert entries[1].matched_makemkv_title_id == 18
    assert entries[0].matched_makemkv_title_id is None
    assert titles[0].menu_label == ""


def test_crawl_dvd_menus_dispatches_bluray(tmp_path: Path) -> None:
    bd = tmp_path / "bd"
    (bd / "BDMV").mkdir(parents=True)
    with patch("mkvautomation.bluray.crawl_bluray_menus_subprocess", return_value=([], [])) as mock_bd:
        entries, screens = crawl_dvd_menus(drive_root=str(bd), makemkvcon_path="C:\\mk.exe")
    assert entries == [] and screens == []
    assert mock_bd.call_count == 1
    assert mock_bd.call_args.kwargs["drive_root"] == str(bd)
    assert mock_bd.call_args.kwargs["makemkvcon_path"] == "C:\\mk.exe"


def test_bluray_api_and_ui_markers(tmp_path: Path) -> None:
    app = create_app(enable_watcher=False)
    fake_drive = DriveStatus(
        drive_letter="H:",
        root_path=str(tmp_path),
        loaded=True,
        volume_name="PENGUINS_OF_MADAGASCAR",
        disc_type="Blu-ray",
    )
    fake_entry = DvdMenuEntry(label="PLAY", kind="play_main", duration_sec=5509.5, duration_ms=5509500, source_playlist="00801.mpls")
    with (
        patch("mkvautomation.disc_cache.DEFAULT_CACHE_DIR", tmp_path / "cache"),
        patch("mkvautomation.app.list_optical_drives", return_value=[fake_drive]),
        patch("mkvautomation.app.crawl_dvd_menus", return_value=([fake_entry], [])) as mock_crawl,
    ):
        with TestClient(app) as client:
            r_idx = client.get("/")
            assert r_idx.status_code == 200
            assert "Parse Disc Menus" in r_idx.text
            assert "DVD &amp; Blu-ray" in r_idx.text

            r_js = client.get("/static/app.js")
            assert r_js.status_code == 200
            assert "_isMenuCrawlableDiscType" in r_js.text

            r_post = client.post("/api/disc/parse-menus", json={"provider": "ollama"})
            assert r_post.status_code == 200
            import time

            for _ in range(40):
                if not client.get("/api/disc/status").json()["menu_parse_in_progress"]:
                    break
                time.sleep(0.05)

            assert mock_crawl.call_count == 1
            assert mock_crawl.call_args.kwargs["disc_type"] == "Blu-ray"


def test_map_menu_entries_promotes_exact_play_main_over_obfuscated_decoy() -> None:
    titles = [
        DiscTitle(title_id=15, duration_str="2:22:33", duration_sec=8553, role_guess="extra", source_filename="00665.mpls", output_filename="t15.mkv"),
        DiscTitle(title_id=19, duration_str="2:24:01", duration_sec=8641, role_guess="main_feature", source_filename="00010.mpls", output_filename="t19.mkv"),
        DiscTitle(title_id=16, duration_str="0:00:31", duration_sec=31, role_guess="short", source_filename="00702.mpls", output_filename="t16.mkv"),
    ]
    entries = [
        DvdMenuEntry(label="PLAY MOVIE", kind="play_main", duration_sec=8553.378, duration_ms=8553378, source_playlist="00665.mpls"),
        DvdMenuEntry(label="METABEAM SMART REMOTE", kind="extra_clip", duration_sec=31.875, duration_ms=31875, source_playlist="00702.mpls"),
    ]
    map_menu_entries_to_disc_titles(entries, titles)
    assert entries[0].matched_makemkv_title_id == 15
    assert titles[0].role_guess == "main_feature"
    assert titles[0].suggested_folder == ""
    assert titles[1].role_guess == "extra"
    assert titles[1].menu_label == ""
    assert entries[1].matched_makemkv_title_id == 16
    assert normalize_extra_folder("extra_clip", "ALSO FROM LIONSGATE", None, menu_path="SPECIAL FEATURES > ALSO FROM LIONSGATE") == "Trailers"


def test_vertical_reel_panel_box_noisy_ocr_and_skip_labels() -> None:
    active_items = [
        {"label": "METABEAM SMART REMOTE", "x": 19, "y": 46},
        {"label": "BD TOUCH", "x": 18, "y": 58},
    ]
    persistent_items = [
        {"label": "SPECIAL FEATURES", "x": 22, "y": 88, "is_persistent_nav": True},
        {"label": "PLAY MOVIE", "x": 48, "y": 88, "is_persistent_nav": True},
    ]
    ocr_lines = [
        {"text": "SPECIAL", "x": 19, "y": 11, "x0": 13, "y0": 10, "x1": 25, "y1": 13},
        {"text": "MEVRBERMY", "x": 18, "y": 44, "x0": 12, "y0": 43, "x1": 24, "y1": 46},
        {"text": "SMART REMOTE", "x": 19, "y": 48, "x0": 12, "y0": 47, "x1": 26, "y1": 50},
        {"text": "BD TOUCH", "x": 17, "y": 58, "x0": 12, "y0": 56, "x1": 23, "y1": 59},
    ]
    x0, y0, x1, y1 = _derive_panel_box(
        active_items,
        persistent_items,
        ocr_lines,
        None,
        exclude_labels={"special features", "play movie"},
        axis="vertical",
    )
    assert y0 >= 38.0 and y1 <= 55.0  # excludes peeking 'BD TOUCH' at y=58
    assert x0 <= 12.0 and x1 <= 33.0  # stays inside left vertical banner

    assert _looks_like_noisy_ocr("RCSDFROM LIONSGATE") is True
    assert _looks_like_noisy_ocr("BD TOUCHt") is True
    assert _looks_like_noisy_ocr("BOOkMRRKS:") is True
    assert _looks_like_noisy_ocr("Turbo F.AS.T") is True
    assert _looks_like_noisy_ocr("Orangefinger") is False
    assert _looks_like_noisy_ocr("Home") is False
    assert _is_skip_label("BD TOUCH\u2122") is True
    assert _is_skip_label("BOOKMARKS") is True


def test_detect_highlighted_by_ocr_pixels_white_and_color_outlier() -> None:
    from PIL import ImageDraw

    # 1) Rotating bar where selected button is white (255,255,255) and unselected are orange (235,155,30)
    im = Image.new("RGB", (400, 80), (10, 10, 10))
    dr = ImageDraw.Draw(im)
    dr.rectangle((20, 25, 110, 50), fill=(255, 255, 255))
    dr.rectangle((140, 25, 210, 50), fill=(235, 155, 30))
    dr.rectangle((240, 25, 310, 50), fill=(235, 155, 30))
    ocr = [
        {"text": "SPECIAL FEATURES", "x0": 5, "y0": 30, "x1": 28, "y1": 65},
        {"text": "PLAY MOVIE", "x0": 35, "y0": 30, "x1": 53, "y1": 65},
        {"text": "SET UP", "x0": 60, "y0": 30, "x1": 78, "y1": 65},
    ]
    assert _detect_highlighted_by_ocr_pixels(im, ocr, ["PLAY MOVIE", "SET UP", "SPECIAL FEATURES"]) == "SPECIAL FEATURES"

    # 2) Color outlier: 2 white unselected buttons + 1 bright green selected button
    im2 = Image.new("RGB", (400, 80), (10, 10, 10))
    dr2 = ImageDraw.Draw(im2)
    dr2.rectangle((20, 25, 100, 50), fill=(245, 245, 245))
    dr2.rectangle((140, 25, 220, 50), fill=(40, 240, 60))
    dr2.rectangle((260, 25, 340, 50), fill=(245, 245, 245))
    ocr2 = [
        {"text": "PLAY", "x0": 5, "y0": 30, "x1": 25, "y1": 65},
        {"text": "EXTRAS", "x0": 35, "y0": 30, "x1": 55, "y1": 65},
        {"text": "SETUP", "x0": 65, "y0": 30, "x1": 85, "y1": 65},
    ]
    assert _detect_highlighted_by_ocr_pixels(im2, ocr2, ["PLAY", "EXTRAS", "SETUP"]) == "EXTRAS"


def test_immediate_cancel_on_makemkv_ollama_and_bluray_worker(tmp_path: Path) -> None:
    import sys
    import threading
    import time

    from mkvautomation.ai_client import call_ollama_chat_json
    from mkvautomation.bluray import crawl_bluray_menus_subprocess
    from mkvautomation.makemkv import OperationCancelledError
    from mkvautomation.makemkv_guiserver import MakeMkvGuiServerSession

    # 1) Pre-set cancel_event aborts Ollama immediately without opening a socket
    ev_ai = threading.Event()
    ev_ai.set()
    t0 = time.monotonic()
    try:
        call_ollama_chat_json("http://127.0.0.1:11434", "gemma4:12b", "s", "u", cancel_event=ev_ai)
        raise AssertionError("Expected OperationCancelledError")
    except OperationCancelledError:
        pass
    assert (time.monotonic() - t0) < 0.5

    # 2) MakeMkvGuiServerSession.abort() unblocks a blocked _exec_cmd promptly
    import subprocess
    sess = MakeMkvGuiServerSession("makemkvcon64.exe")
    sess._proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    ev_mk = threading.Event()
    def _stop_soon() -> None:
        time.sleep(0.15)
        ev_mk.set()
        sess.abort()
    threading.Thread(target=_stop_soon, daemon=True).start()
    t1 = time.monotonic()
    try:
        sess._exec_cmd(4, cancel_event=ev_mk)
        raise AssertionError("Expected OperationCancelledError")
    except OperationCancelledError:
        pass
    assert (time.monotonic() - t1) < 2.0

    # 3) crawl_bluray_menus_subprocess terminates a sleeping worker without a 4s grace delay
    bd = tmp_path / "bd"
    (bd / "BDMV").mkdir(parents=True)
    fake_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    real_popen = subprocess.Popen

    def _selective_popen(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "--menu-crawl-worker" in cmd:
            return fake_proc
        return real_popen(cmd, *args, **kwargs)

    ev_bd = threading.Event()
    threading.Timer(0.15, ev_bd.set).start()
    t2 = time.monotonic()
    with (
        patch("mkvautomation.bluray.prepare_bluray_dlls", return_value=(None, None, "")),
        patch("mkvautomation.bluray.subprocess.Popen", side_effect=_selective_popen),
    ):
        try:
            crawl_bluray_menus_subprocess(str(bd), cancel_event=ev_bd)
            raise AssertionError("Expected OperationCancelledError")
        except OperationCancelledError:
            pass
    assert (time.monotonic() - t2) < 2.0


def test_bluray_carousel_stops_on_duplicate_loop_and_keeps_partial_on_stall() -> None:
    import time

    class _LoopPlayer:
        top_menu_idx = 0
        current_playlist = "00003.mpls"
        menu_playlists = {"00003.mpls"}
        playlist_map: dict[str, dict[str, Any]] = {}

        def __init__(self) -> None:
            self.step = 0
            self.slots = ["Play Alpha", "Play Beta", "Play Gamma"]

        def __enter__(self) -> "_LoopPlayer":
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def get_state(self) -> tuple[int, int, int, int]:
            return (0, 0, 0, 0)

        def snapshot(self) -> Image.Image:
            return Image.new("RGB", (200, 120), (40, 40, 40))

        def navigate(self, action: int, settle_sec: float = 0.0) -> None:
            if action == NAV_RIGHT:
                self.step = (self.step + 1) % len(self.slots)
            elif action == NAV_LEFT:
                self.step = (self.step - 1) % len(self.slots)

        def wait_after_activate(self, expect_long_video: bool = False):
            # Always claim a submenu opened that shows the exact same carousel!
            return ("maybe_submenu", (0, 0, 0, 0), self.snapshot(), {})

        def return_to_top_menu(self) -> bool:
            return True

    player = _LoopPlayer()
    ocr_calls = 0

    def _ocr(_im: Image.Image) -> list[dict[str, Any]]:
        nonlocal ocr_calls
        ocr_calls += 1
        # Simulate slot 0 jittering so wrap only hits slot 1 ('Beta') on the second loop
        lbl = player.slots[player.step]
        if player.step == 0 and ocr_calls > 3:
            lbl = "Play AlphaX"
        return [{"text": lbl, "x": 50, "y": 50, "x0": 30, "y0": 45, "x1": 70, "y1": 55}]

    def _ai(_im: Image.Image, mpath: str, _ocr_lines: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "menu_type": "extras_menu",
            "menu_title": "PLAY EXTRAS",
            "layout": "carousel_horizontal",
            "has_carousel_arrows": True,
            "active_panel_box": [20, 35, 80, 65],
            "highlighted_index": 0,
            "highlighted_label": "Play Alpha",
            "items": [{"label": "Play Alpha", "kind": "extra_clip", "is_persistent_nav": False, "x": 50, "y": 50}],
        }

    t0 = time.monotonic()
    entries, screens = crawl_bluray_menus(
        "H:\\",
        max_screens=35,
        max_depth=5,
        player_factory=lambda: player,
        ai_analyzer=_ai,
        ocr_fn=_ocr,
        max_duration_sec=10.0,
        max_stall_sec=5.0,
    )
    assert (time.monotonic() - t0) < 5.0
    assert len(screens) == 1  # did not recurse infinitely into the same carousel


def test_bright_white_clusters_and_filter_drop_dimmed_reel_neighbors() -> None:
    from PIL import ImageDraw

    # 400x200 frame with dark translucent column; draw white horizontal stroke stripes inside bright lines
    # (so p95=255, wf>0.03, p50<195 like real anti-aliased text) and dim gray stripes for neighbor rows.
    im = Image.new("RGB", (400, 200), (28, 38, 46))
    dr = ImageDraw.Draw(im)

    def _draw_text_stripes(x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        for yy in range(y0 + 1, y1 - 1, 3):
            for xx in range(x0 + 2, x1 - 2, 6):
                dr.rectangle((xx, yy, min(x1 - 2, xx + 2), min(y1 - 2, yy + 1)), fill=color)

    # Top header outside y_min=22 (must be ignored)
    _draw_text_stripes(48, 12, 110, 22, (240, 240, 220))
    # 4-line focused bright-white title at y=39..54%
    _draw_text_stripes(50, 78, 100, 84, (255, 255, 255))
    _draw_text_stripes(50, 86, 112, 92, (255, 255, 255))
    _draw_text_stripes(50, 94, 102, 100, (255, 255, 255))
    _draw_text_stripes(50, 102, 118, 108, (255, 255, 255))
    # 2-line dimmed gray neighbor at y=58..66%
    _draw_text_stripes(50, 116, 114, 122, (115, 115, 115))
    _draw_text_stripes(50, 124, 100, 130, (115, 115, 115))
    # Bottom bar outside y_max=82 (must be ignored)
    _draw_text_stripes(80, 170, 150, 180, (245, 245, 230))

    ocr = [
        {"text": "FEATURETTES", "x0": 12.0, "y0": 6.0, "x1": 27.5, "y1": 11.0, "x": 19.8, "y": 8.5},
        {"text": "GAME MAKER:", "x0": 12.5, "y0": 39.0, "x1": 25.0, "y1": 42.0, "x": 18.8, "y": 40.5},
        {"text": "SUZANNE COLLINS", "x0": 12.5, "y0": 43.0, "x1": 28.0, "y1": 46.0, "x": 20.3, "y": 44.5},
        {"text": "& THE HUNGER", "x0": 12.5, "y0": 47.0, "x1": 25.5, "y1": 50.0, "x": 19.0, "y": 48.5},
        {"text": "GAMES PHENOMENON", "x0": 12.5, "y0": 51.0, "x1": 29.5, "y1": 54.0, "x": 21.0, "y": 52.5},
        {"text": "LETTERS FROM THE", "x0": 12.5, "y0": 58.0, "x1": 28.5, "y1": 61.0, "x": 20.5, "y": 59.5},
        {"text": "ROSE GARDEN", "x0": 12.5, "y0": 62.0, "x1": 25.0, "y1": 65.0, "x": 18.8, "y": 63.5},
        {"text": "MARKETING", "x0": 20.0, "y0": 85.0, "x1": 37.5, "y1": 90.0, "x": 28.8, "y": 87.5},
    ]
    clusters = _find_bright_white_ocr_clusters(im, ocr, y_min=22.0, y_max=82.0)
    assert len(clusters) == 1
    assert clusters[0]["text"] == "GAME MAKER: SUZANNE COLLINS & THE HUNGER GAMES PHENOMENON"
    assert 44.0 <= clusters[0]["cy"] <= 49.0

    # _filter_bright_ocr_lines keeps all 4 bright lines and drops the 2 dimmed neighbor lines
    kept = _filter_bright_ocr_lines(im, ocr[1:7])
    assert [ln["text"] for ln in kept] == [
        "GAME MAKER:",
        "SUZANNE COLLINS",
        "& THE HUNGER",
        "GAMES PHENOMENON",
    ]
    # When all lines are equally dimmed, none are dropped
    kept_dim = _filter_bright_ocr_lines(im, ocr[5:7])
    assert len(kept_dim) == 2

    # Skip label & folder routing checks
    assert _is_skip_label("POSTER GALLERY") is True
    assert _is_skip_label("PHOTO GALLERY") is True
    assert _is_skip_label("MARKETING GALLERY") is False
    assert _is_skip_label("PROPAGANDA FILM") is False
    assert (
        normalize_extra_folder(
            "extra_clip",
            "CASTING",
            "Interviews",
            menu_path="THE WORLD IS WATCHING: MAKING THE HUNGER GAMES > CASTING",
        )
        == "Behind The Scenes"
    )
    assert (
        normalize_extra_folder(
            "extra_clip",
            "LETTERS FROM THE ROSE GARDEN",
            None,
            menu_path="FEATURETTES > LETTERS FROM THE ROSE GARDEN",
        )
        == "Featurettes"
    )


def test_embedded_mkv_title_extraction_tiebreak_backfill_and_bonus_play_all() -> None:
    assert extract_embedded_mkv_title("The Hunger Games Disc 2-SF_ArenaReady_t15.mkv") == "Arena Ready"
    assert extract_embedded_mkv_title("The Hunger Games Disc 2-SF_GameMaker_t04.mkv") == "Game Maker"
    assert extract_embedded_mkv_title("title_t00.mkv") == ""
    assert extract_embedded_mkv_title("t17.mkv") == ""
    assert extract_embedded_mkv_title("Spider-Man_t00.mkv") == ""
    assert extract_embedded_mkv_title("The Hunger Games Disc 2_t00.mkv", volume_name="The Hunger Games Disc 2") == ""
    assert is_boilerplate_embedded_mkv_title("Main Menu Loop") is True
    assert is_boilerplate_embedded_mkv_title("Photo Gallery") is True
    assert is_boilerplate_embedded_mkv_title("Photo") is True
    assert is_boilerplate_embedded_mkv_title("WIW Intro") is True
    assert is_boilerplate_embedded_mkv_title("Prop") is False

    pl_map = {
        "00451.mpls": {"clips": ["00451.m2ts"] * 74, "duration_sec": 73.0},
        "00452.mpls": {"clips": ["00452.m2ts"], "duration_sec": 94.0},
        "00455.mpls": {"clips": ["00456.m2ts"], "duration_sec": 845.0},
        "00463.mpls": {"clips": ["00472.m2ts", "00464.m2ts"], "duration_sec": 7320.0},
    }
    titles = [
        DiscTitle(title_id=0, duration_str="0:00:45", duration_sec=45, role_guess="short", output_filename="The Hunger Games Disc 2-Main Menu Loop_t00.mkv"),
        DiscTitle(title_id=1, duration_str="0:01:13", duration_sec=73, source_filename="00451.mpls", output_filename="The Hunger Games Disc 2-SF_Photo_Gallery_t01.mkv"),
        DiscTitle(title_id=2, duration_str="0:01:34", duration_sec=94, source_filename="00452.mpls", output_filename="The Hunger Games Disc 2-SF_Prop_t02.mkv"),
        DiscTitle(title_id=4, duration_str="0:14:05", duration_sec=845, source_filename="00455.mpls", output_filename="The Hunger Games Disc 2-SF_GameMaker_t04.mkv"),
        DiscTitle(title_id=9, duration_str="0:01:10", duration_sec=70, output_filename="The Hunger Games Disc 2-SF_Sneak_t09.mkv"),
        DiscTitle(title_id=11, duration_str="0:01:10", duration_sec=70, output_filename="The Hunger Games Disc 2-SF_SecondTrailer_t11.mkv"),
        DiscTitle(title_id=20, duration_str="0:00:35", duration_sec=35, role_guess="short", output_filename="The Hunger Games Disc 2-SF_WIW_Intro_t20.mkv"),
        DiscTitle(title_id=21, duration_str="2:02:00", duration_sec=7320, role_guess="main_feature", source_filename="00463.mpls", output_filename="The Hunger Games Disc 2-SF_PlayAll_t21.mkv"),
    ]
    entries = [
        DvdMenuEntry(label="GAME MAKER: SUZANNE COLLINS & THE HUNGER GAMES PHENOMENON", menu_path="FEATURETTES > GAME MAKER", kind="extra_clip", suggested_folder="Featurettes", duration_sec=845.0, duration_ms=845000, source_playlist="00455.mpls"),
        DvdMenuEntry(label="SECOND TRAILER", menu_path="MARKETING > TRAILERS > SECOND TRAILER", kind="trailer", suggested_folder="Trailers", duration_sec=70.0),
        DvdMenuEntry(label="SNEAK PEEK", menu_path="MARKETING > TRAILERS > SNEAK PEEK", kind="trailer", suggested_folder="Trailers", duration_sec=70.0),
        DvdMenuEntry(label="THE WORLD IS WATCHING: MAKING THE HUNGER GAMES - PLAY ALL", menu_path="THE WORLD IS WATCHING: MAKING THE HUNGER GAMES > PLAY ALL", kind="extra_clip", suggested_folder="Behind The Scenes", duration_sec=7320.0, duration_ms=7320000, source_playlist="00463.mpls"),
    ]
    map_menu_entries_to_disc_titles(entries, titles, playlist_map=pl_map)
    by_id = {t.title_id: t for t in titles}
    # Fuller exact menu label is preserved over abbreviated embedded title
    assert by_id[4].menu_label == "GAME MAKER: SUZANNE COLLINS & THE HUNGER GAMES PHENOMENON"
    # Identical 70s titles are disambiguated by embedded filename
    assert by_id[11].menu_label == "SECOND TRAILER"
    assert by_id[9].menu_label == "SNEAK PEEK"
    # Unique unmatched non-boilerplate title is backfilled; boilerplate & still galleries stay blank
    assert by_id[2].menu_label == "Prop"
    assert by_id[2].menu_path == "Disc filename"
    assert by_id[2].menu_match_confidence == "medium"
    assert by_id[0].menu_label == ""
    assert by_id[1].menu_label == ""
    assert by_id[20].menu_label == ""
    # Bonus-disc Play All is demoted from main_feature to extra and stays in Behind The Scenes
    assert by_id[21].role_guess == "extra"
    assert by_id[21].suggested_folder == "Behind The Scenes"


def test_non_wrapping_vertical_carousel_nudges_backward_toward_slot_zero() -> None:
    class _FakeReel:
        top_menu_idx = 0
        current_playlist = ""
        playlist_map: dict[str, Any] = {}

        def __init__(self) -> None:
            self.slots = ["PLAY ALL", "COUNTDOWN", "CASTING"]
            self.idx = 0
            self.moves: list[int] = []
            self.dropped_one_up = False
            self.activated: list[str] = []

        def __enter__(self) -> "_FakeReel":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def get_state(self) -> tuple[int, int, int, int]:
            return (0, 0, 0, 0)

        def snapshot(self) -> Image.Image:
            return Image.new("RGB", (64, 64), (10, 10, 10))

        def navigate(self, action: int, settle_sec: float = 0.35) -> None:
            self.moves.append(action)
            if action == NAV_DOWN:
                self.idx = min(len(self.slots) - 1, self.idx + 1)
            elif action == NAV_UP:
                # Drop the first UP when returning from slot 2 -> 0 so _move_to_slot enters its nudge loop
                if self.idx == 2 and not self.dropped_one_up:
                    self.dropped_one_up = True
                    return
                self.idx = max(0, self.idx - 1)

        def return_to_top_menu(self, *args: Any, **kwargs: Any) -> bool:
            return True

        def wait_after_activate(self, *args: Any, **kwargs: Any) -> tuple[str, tuple[int, int, int, int], Image.Image, dict[str, Any]]:
            self.activated.append(self.slots[self.idx])
            dur = (self.idx + 1) * 60000
            return ("video", (self.idx + 1, 0, dur, 0), self.snapshot(), {"duration_ms": dur, "playlist": f"0046{self.idx}.mpls"})

    player = _FakeReel()

    def _ocr(_im: Image.Image) -> list[dict[str, Any]]:
        return [{"text": player.slots[player.idx], "x": 16, "y": 46, "x0": 12, "y0": 44, "x1": 24, "y1": 48}]

    def _ai(_im: Image.Image, _mpath: str, _ocr_lines: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "menu_type": "extras_menu",
            "menu_title": "MAKING",
            "layout": "carousel_vertical",
            "has_carousel_arrows": True,
            "active_panel_box": [10, 40, 30, 52],
            "highlighted_index": 0,
            "highlighted_label": "PLAY ALL",
            "items": [
                {"label": "PLAY ALL", "kind": "extra_clip", "x": 16, "y": 46},
                {"label": "COUNTDOWN", "kind": "extra_clip", "x": 16, "y": 56},
                {"label": "CASTING", "kind": "extra_clip", "x": 16, "y": 66},
            ],
        }

    entries, _ = crawl_bluray_menus(
        "H:\\",
        player_factory=lambda: player,
        ai_analyzer=_ai,
        ocr_fn=_ocr,
        max_duration_sec=10.0,
    )
    assert player.activated == ["PLAY ALL", "COUNTDOWN", "CASTING"]
    assert [e.label for e in entries] == ["PLAY ALL", "COUNTDOWN", "CASTING"]


def test_merge_wrapped_bar_items_and_trailer_fallback_folder() -> None:
    split_bar = [
        {"label": "THE WORLD IS WATCHING", "kind": "extra_clip", "x": 31.0, "y": 84.0},
        {"label": "MAKING THE HUNGER GAMES", "kind": "extra_clip", "x": 32.0, "y": 90.0},
        {"label": "FEATURETTES", "kind": "extra_clip", "x": 54.0, "y": 84.0},
        {"label": "MARKETING", "kind": "extra_clip", "x": 72.0, "y": 84.0},
        {"label": "GALLERY", "kind": "gallery", "x": 72.0, "y": 90.0},
    ]
    merged, did_merge = _merge_wrapped_bar_items(split_bar)
    assert did_merge is True
    assert [m["label"] for m in merged] == [
        "THE WORLD IS WATCHING MAKING THE HUNGER GAMES",
        "FEATURETTES",
        "MARKETING GALLERY",
    ]
    assert merged[2]["kind"] == "extra_clip"
    assert merged[2]["y"] == 87.0

    # Single-row bar and vertical list are left untouched
    single_row = [
        {"label": "PLAY MOVIE", "x": 20.0, "y": 88.0},
        {"label": "SPECIAL FEATURES", "x": 50.0, "y": 88.0},
        {"label": "SETUP", "x": 80.0, "y": 88.0},
    ]
    assert _merge_wrapped_bar_items(single_row)[1] is False
    vert_list = [
        {"label": "SNEAK PEEK", "x": 16.0, "y": 46.0},
        {"label": "THEATRICAL TRAILER", "x": 16.0, "y": 56.0},
        {"label": "SECOND TRAILER", "x": 16.0, "y": 66.0},
    ]
    assert _merge_wrapped_bar_items(vert_list)[1] is False

    # Embedded MKV fallback routes Sneak / Theatrical (role=trailer) to Trailers
    assert normalize_extra_folder("extra_clip", "Sneak") == "Trailers"
    assert normalize_extra_folder("trailer", "Theatrical") == "Trailers"

    # Mixed gallery menu (Marketing Gallery with Theatrical Trailers) is entered; pure still gallery is skipped
    assert _gallery_has_video_child([{"label": "THEATRICAL TRAILERS"}, {"label": "POSTER GALLERY"}]) is True
    assert _gallery_has_video_child([{"label": "POSTER GALLERY"}, {"label": "PHOTO GALLERY"}]) is False
    assert _gallery_has_video_child([{"label": "NEXT"}, {"label": "PREVIOUS"}]) is False
    assert _looks_like_noisy_ocr("GAME MAKER:. SUZANNE COLLINS - & THE HUNGER GAMES") is True


def test_crawl_bluray_menus_language_gate_direct_to_movie() -> None:
    class _BdLangGatePlayer:
        top_menu_idx = 0
        current_playlist = ""
        playlist_map: dict[str, Any] = {}

        def __init__(self) -> None:
            self.idx = 0
            self.activated: list[int] = []

        def __enter__(self) -> "_BdLangGatePlayer":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def get_state(self) -> tuple[int, int, int, int]:
            return (0, 0, 0, 0)

        def snapshot(self) -> Image.Image:
            return Image.new("RGB", (64, 64), (20, 40, 80))

        def navigate(self, action: int, settle_sec: float = 0.35) -> None:
            if action == NAV_DOWN:
                self.idx = min(2, self.idx + 1)
            elif action == NAV_UP:
                self.idx = max(0, self.idx - 1)

        def return_to_top_menu(self, *args: Any, **kwargs: Any) -> bool:
            return True

        def wait_after_activate(self, *args: Any, **kwargs: Any) -> tuple[str, tuple[int, int, int, int], Image.Image, dict[str, Any]]:
            self.activated.append(self.idx)
            return ("video", (1, 0, 6482000, 0), self.snapshot(), {"duration_ms": 6482000, "playlist": "00800.mpls"})

    player = _BdLangGatePlayer()

    def _ai(_im: Image.Image, _mpath: str, _ocr_lines: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "menu_type": "setup_audio",
            "menu_title": "Language Selection",
            "layout": "vertical",
            "has_carousel_arrows": False,
            "highlighted_index": 0,
            "highlighted_label": "English",
            "items": [
                {"label": "English", "kind": "setup_audio", "x": 50, "y": 40},
                {"label": "English Descriptive Audio", "kind": "setup_audio", "x": 50, "y": 50},
                {"label": "Español", "kind": "setup_audio", "x": 50, "y": 60},
            ],
        }

    entries, _ = crawl_bluray_menus(
        "H:\\",
        player_factory=lambda: player,
        ai_analyzer=_ai,
        ocr_fn=lambda _im: [],
        max_duration_sec=10.0,
    )
    assert player.activated == [0]
    assert len(entries) == 1
    assert entries[0].label == "Play Movie"
    assert entries[0].kind == "play_main"
    assert entries[0].source_playlist == "00800.mpls"
    assert entries[0].duration_sec == 6482.0
