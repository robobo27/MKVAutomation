import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from mkvautomation import dvd_menu_crawler
from mkvautomation.app import create_app, detect_disc_media_type
from mkvautomation.config import AppConfig
from mkvautomation.dvd_menu_crawler import (
    NAV_ACTIVATE,
    NAV_DOWN,
    NAV_LEFT,
    NAV_RIGHT,
    NAV_UP,
    HeadlessDvdPlayer,
    crawl_dvd_menus,
    format_duration,
    frame_signature,
    load_dest_menu_map,
    map_menu_entries_to_disc_titles,
    normalize_extra_folder,
    save_dest_menu_map,
)
from mkvautomation.executor import apply_post_rip_track_edits
from mkvautomation.mkv_inspector import inspect_mkv
from mkvautomation.models import DiscScanResult, DiscTitle, DvdMenuEntry
from mkvautomation.planner import analyze_movie_folder


def test_dvd_mrl_candidates_video_ts_fallback():
    assert HeadlessDvdPlayer._dvd_mrl_candidates("H:\\") == [
        b"dvd:///H:/",
        b"dvd:///H:/VIDEO_TS",
    ]
    assert HeadlessDvdPlayer._dvd_mrl_candidates("H:\\VIDEO_TS") == [
        b"dvd:///H:/VIDEO_TS"
    ]


def test_map_menu_entries_to_disc_titles_by_duration():
    titles = [
        DiscTitle(title_id=0, duration_sec=5338, output_filename="B1_t00.mkv", role_guess="main_feature"),
        DiscTitle(title_id=1, duration_sec=206, output_filename="C1_t01.mkv", role_guess="extra"),
        DiscTitle(title_id=2, duration_sec=181, output_filename="C2_t02.mkv", role_guess="extra"),
        DiscTitle(title_id=3, duration_sec=111, output_filename="A1_t03.mkv", role_guess="trailer"),
        DiscTitle(title_id=4, duration_sec=826, output_filename="D1_t04.mkv", role_guess="extra"),
    ]
    entries = [
        DvdMenuEntry(label="Play Movie", menu_path="Play", kind="play_main", duration_sec=5338.5),
        DvdMenuEntry(label="Director Commentary", menu_path="eXtras > Commentary", kind="commentary", duration_sec=5338.5),
        DvdMenuEntry(label="Gags and Outtakes", menu_path="eXtras > Gags and Outtakes", kind="extra_clip", suggested_folder="Featurettes", duration_sec=206.0),
        DvdMenuEntry(label="Deleted Scene: Opening", menu_path="Deleted Scenes > Opening", kind="deleted_scene", suggested_folder="Deleted Scenes", duration_sec=180.5),
        DvdMenuEntry(label="Theatrical Trailer", menu_path="eXtras > Theatrical Trailer", kind="trailer", suggested_folder="Trailers", duration_sec=111.0),
        DvdMenuEntry(label="Unmatched Mystery Menu", menu_path="eXtras > Missing", kind="extra_clip", duration_sec=999.0),
    ]

    mapped = map_menu_entries_to_disc_titles(entries, titles)
    assert mapped[0].matched_makemkv_title_id == 0
    assert mapped[1].kind == "commentary"
    assert mapped[1].matched_makemkv_title_id == 0
    # Commentary must NOT overwrite Play Movie as main feature's menu_label
    assert titles[0].menu_label == "Play Movie"

    assert mapped[2].matched_makemkv_title_id == 1
    assert titles[1].menu_label == "Gags and Outtakes"
    assert titles[1].suggested_folder == "Featurettes"
    assert titles[1].suggested_filename == "Gags and Outtakes.mkv"

    assert mapped[3].matched_makemkv_title_id == 2
    assert titles[2].menu_label == "Deleted Scene: Opening"
    assert titles[2].suggested_folder == "Deleted Scenes"
    assert titles[2].suggested_filename == "Deleted Scene- Opening.mkv"

    assert mapped[4].matched_makemkv_title_id == 3
    assert titles[3].suggested_folder == "Trailers"

    assert mapped[5].matched_makemkv_title_id is None
    assert titles[4].menu_label == ""


def test_format_duration_and_kangaroo_jack_percentage_mapping():
    assert format_duration(109.7) == "1:50"
    assert format_duration(206.0) == "3:26"
    assert format_duration(5338.5) == "1:28:58"

    titles = [
        DiscTitle(title_id=0, duration_sec=5320, output_filename="KANGAROO JACK-A1_t00.mkv", role_guess="main_feature"),
        DiscTitle(title_id=2, duration_sec=111, output_filename="KANGAROO JACK-H8_t02.mkv", role_guess="short"),
        DiscTitle(title_id=3, duration_sec=821, output_filename="KANGAROO JACK-G6_t03.mkv", role_guess="extra"),
        DiscTitle(title_id=5, duration_sec=109, output_filename="KANGAROO JACK-B1_t05.mkv", role_guess="short"),
        DiscTitle(title_id=6, duration_sec=206, output_filename="KANGAROO JACK-C2_t06.mkv", role_guess="extra"),
        DiscTitle(title_id=7, duration_sec=181, output_filename="KANGAROO JACK-E4_t07.mkv", role_guess="extra"),
        DiscTitle(title_id=8, duration_sec=238, output_filename="KANGAROO JACK-F5_t08.mkv", role_guess="extra"),
        DiscTitle(title_id=9, duration_sec=338, output_filename="KANGAROO JACK-D3_t09.mkv", role_guess="extra"),
    ]
    entries = [
        DvdMenuEntry(label="PLAY", menu_path="PLAY", kind="play_main", duration_sec=5338.5, duration_str="1:28:59"),
        DvdMenuEntry(label="Casting Sessions — Uncut", menu_path="Extras > Casting Sessions — Uncut", kind="extra_clip", suggested_folder="Featurettes", duration_sec=109.7, duration_str="1:50"),
        DvdMenuEntry(label="Behind the Gas", menu_path="Extras > Behind the Gas", kind="extra_clip", suggested_folder="Behind The Scenes", duration_sec=206.7, duration_str="3:27"),
        DvdMenuEntry(label="Jackie Legs's Dance Grooves", menu_path="Extras > Jackie Legs's Dance Grooves", kind="extra_clip", suggested_folder="Featurettes", duration_sec=338.7, duration_str="5:39"),
        DvdMenuEntry(label="Gags and Outtakes", menu_path="Extras > Gags and Outtakes", kind="extra_clip", suggested_folder="Featurettes", duration_sec=181.2, duration_str="3:01"),
        DvdMenuEntry(label="Marsupial Magic", menu_path="Extras > Marsupial Magic", kind="extra_clip", suggested_folder="Featurettes", duration_sec=238.7, duration_str="3:59"),
        DvdMenuEntry(label="Kangaroo Commentary", menu_path="Extras > Kangaroo Commentary", kind="commentary", suggested_folder="Featurettes", duration_sec=826.3, duration_str="13:46"),
        DvdMenuEntry(label="Commentary", menu_path="Extras > Commentary", kind="commentary", suggested_folder="Featurettes", duration_sec=5338.5, duration_str="1:28:59"),
        DvdMenuEntry(label="Theatrical Trailer", menu_path="Extras > Theatrical Trailer", kind="trailer", suggested_folder="Trailers", duration_sec=111.7, duration_str="1:52"),
    ]
    screens = [
        {"thumb_id": "m1.jpg", "menu_title": "Main Menu", "menu_type": "main_menu", "menu_path": "Main Menu", "item_count": 4, "is_video": False},
        {"thumb_id": "v_play.jpg", "menu_title": "PLAY", "menu_type": "video", "menu_path": "PLAY", "item_count": 0, "is_video": True, "duration_sec": 5338.5, "duration_str": "1:28:59", "kind": "play_main", "suggested_folder": ""},
        {"thumb_id": "v_gas.jpg", "menu_title": "Behind the Gas", "menu_type": "video", "menu_path": "Extras > Behind the Gas", "item_count": 0, "is_video": True, "duration_sec": 206.7, "duration_str": "3:27", "kind": "extra_clip", "suggested_folder": "Behind The Scenes"},
        {"thumb_id": "v_comm.jpg", "menu_title": "Commentary", "menu_type": "video", "menu_path": "Extras > Commentary", "item_count": 0, "is_video": True, "duration_sec": 5338.5, "duration_str": "1:28:59", "kind": "commentary", "suggested_folder": "Featurettes"},
    ]

    mapped = map_menu_entries_to_disc_titles(entries, titles, screens=screens)
    by_lbl = {e.label: e for e in mapped}
    assert by_lbl["PLAY"].matched_makemkv_title_id == 0
    assert by_lbl["PLAY"].match_confidence == "high"
    assert by_lbl["Casting Sessions — Uncut"].matched_makemkv_title_id == 5
    assert by_lbl["Behind the Gas"].matched_makemkv_title_id == 6
    assert by_lbl["Jackie Legs's Dance Grooves"].matched_makemkv_title_id == 9
    assert by_lbl["Gags and Outtakes"].matched_makemkv_title_id == 7
    assert by_lbl["Marsupial Magic"].matched_makemkv_title_id == 8
    assert by_lbl["Kangaroo Commentary"].matched_makemkv_title_id == 3
    assert by_lbl["Kangaroo Commentary"].match_confidence == "high"
    assert by_lbl["Commentary"].matched_makemkv_title_id == 0
    assert by_lbl["Theatrical Trailer"].matched_makemkv_title_id == 2
    assert titles[0].menu_label == "PLAY"

    assert screens[1]["matched_makemkv_title_id"] == 0
    assert screens[1]["matched_filename"] == "KANGAROO JACK-A1_t00.mkv"
    assert screens[2]["matched_makemkv_title_id"] == 6
    assert screens[2]["suggested_folder"] == "Behind The Scenes"
    assert screens[3]["matched_makemkv_title_id"] == 0
    assert screens[3]["kind"] == "commentary"


def test_menu_map_cache_and_movie_analyzer_prefill(tmp_path: Path, monkeypatch):
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(dvd_menu_crawler, "DEFAULT_CACHE_DIR", cache_dir)

    movie_dir = tmp_path / "Kangaroo Jack (2003)"
    movie_dir.mkdir(parents=True)

    # Create tiny synthetic main & extra MKVs
    raw = tmp_path / "raw.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=128x96:d=4", "-t", "4", "-c:v", "mpeg2video", str(raw)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    main_mkv = movie_dir / "B1_t00.mkv"
    extra_mkv = movie_dir / "C1_t01.mkv"
    main_mkv.write_bytes(raw.read_bytes())
    extra_mkv.write_bytes(raw.read_bytes())

    save_dest_menu_map(
        movie_dir,
        {
            "media_type": "movie",
            "selected_title": "Kangaroo Jack",
            "selected_year": "2003",
            "title_mappings": [
                {
                    "title_id": 1,
                    "output_filename": "C1_t01.mkv",
                    "duration_sec": 4.0,
                    "menu_label": "Gags and Outtakes",
                    "suggested_folder": "Featurettes",
                }
            ],
        },
    )
    # Cache lives under cache_dir, NEVER inside movie_dir
    assert load_dest_menu_map(movie_dir) is not None
    assert not any(movie_dir.glob("*.json"))

    analysis = analyze_movie_folder(movie_dir, AppConfig(), generate_thumbs=False)
    assert len(analysis.extra_files) == 1
    ex = analysis.extra_files[0]
    assert ex.suggested_folder == "Featurettes"
    assert ex.suggested_title == "Gags and Outtakes"
    assert ex.suggested_filename == "Gags and Outtakes.mkv"


def test_detect_disc_media_type_movie_vs_tv():
    movie_scan = DiscScanResult(
        volume_name="KANGAROO_JACK",
        titles=[
            DiscTitle(title_id=0, duration_sec=5338, role_guess="main_feature"),
            DiscTitle(title_id=1, duration_sec=206, role_guess="extra"),
        ],
    )
    assert detect_disc_media_type(movie_scan) == "movie"

    tv_scan = DiscScanResult(
        volume_name="AVATAR_S1_DISC1",
        titles=[
            DiscTitle(title_id=0, duration_sec=1420, role_guess="main_feature"),
            DiscTitle(title_id=1, duration_sec=1410, role_guess="extra"),
            DiscTitle(title_id=2, duration_sec=1430, role_guess="extra"),
        ],
    )
    assert detect_disc_media_type(tv_scan) == "tv"


class _FakeDvdPlayer:
    def __init__(self) -> None:
        self.screen = "root"
        self.cursor = 0
        self.playback_title = 0
        self.playback_chapter = 2
        self.playback_len = 125000

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get_state(self):
        return (self.playback_title, self.playback_chapter, self.playback_len, 5000)

    def snapshot(self) -> Image.Image:
        colors = {
            "root": (20, 40, 120),
            "extras": (20, 140, 40),
            "deleted": (160, 40, 40),
        }
        img = Image.new("RGB", (320, 200), colors.get(self.screen, (0, 0, 0)))
        draw = ImageDraw.Draw(img)
        draw.text((20, 20), self.screen, fill=(255, 255, 255))
        return img

    def navigate(self, action: int, settle_sec: float = 0.0):
        if action in (NAV_RIGHT, NAV_DOWN):
            self.cursor += 1
        elif action == NAV_ACTIVATE:
            if self.screen == "root":
                if self.cursor == 0:
                    self.playback_title, self.playback_len = 1, 5338000
                elif self.cursor == 1:
                    self.screen, self.cursor, self.playback_title, self.playback_len = "extras", 0, 0, 30000
            elif self.screen == "extras":
                if self.cursor == 0:
                    self.playback_title, self.playback_len = 2, 206000
                elif self.cursor == 1:
                    self.screen, self.cursor, self.playback_title, self.playback_len = "deleted", 0, 0, 25000
            elif self.screen == "deleted":
                if self.cursor == 0:
                    self.playback_title, self.playback_len = 3, 181000

    def return_to_path(self, nav_path: list[int]):
        self.screen = "root"
        self.cursor = 0
        self.playback_title = 0
        self.playback_len = 125000
        for act in nav_path:
            self.navigate(act)


def test_crawl_dvd_menus_mocked_player_and_ai(tmp_path: Path):
    def fake_ai(img: Image.Image, menu_path: str):
        if menu_path == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "horizontal",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play Movie", "kind": "play_main", "suggested_plex_folder": None},
                    {"label": "Extras", "kind": "submenu_extras", "suggested_plex_folder": None},
                ],
            }
        if "Deleted" in menu_path:
            return {
                "menu_type": "deleted_scenes_menu",
                "menu_title": "Deleted Scenes",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Opening Scene", "kind": "deleted_scene", "suggested_plex_folder": "Deleted Scenes"},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "Extras",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Gags and Outtakes", "kind": "extra_clip", "suggested_plex_folder": "Featurettes"},
                {"label": "Deleted Scenes", "kind": "submenu_deleted_scenes", "suggested_plex_folder": "Deleted Scenes"},
            ],
        }

    entries, screens = crawl_dvd_menus(
        drive_root="H:\\",
        player_factory=_FakeDvdPlayer,
        ai_analyzer=fake_ai,
    )
    menu_cards = [s for s in screens if not s.get("is_video")]
    video_cards = [s for s in screens if s.get("is_video")]
    assert len(menu_cards) == 3
    assert len(video_cards) == 3
    assert [v["duration_str"] for v in video_cards] == ["1:28:58", "3:26", "3:01"]
    assert all(v.get("thumb_id") for v in video_cards)
    labels = [e.label for e in entries]
    assert labels == ["Play Movie", "Gags and Outtakes", "Opening Scene"]
    assert entries[0].duration_sec == 5338.0
    assert entries[0].duration_str == "1:28:58"
    assert entries[0].video_thumb
    assert entries[1].suggested_folder == "Featurettes"
    assert entries[2].suggested_folder == "Deleted Scenes"
    assert entries[2].menu_path == "Extras > Deleted Scenes > Opening Scene"


class _TransitionDvdPlayer(_FakeDvdPlayer):
    def wait_after_activate(self, prev_len: int, prev_sig: str, max_wait_sec: float = 12.0):
        # Simulates transition clip -> video and still-frame submenu transitions
        self.navigate(NAV_ACTIVATE)
        st = self.get_state()
        if st[0] >= 1 and st[2] > 0:
            vid_img = Image.new("RGB", (320, 200), (80, 120, 200))
            return ("video", st, vid_img)
        cur_img = self.snapshot()
        if st[0] == 0 and (st[2] != prev_len or frame_signature(cur_img) != prev_sig):
            return ("submenu", st, cur_img)
        return ("unchanged", st, None)


def test_crawl_dvd_menus_with_wait_after_activate(tmp_path: Path):
    def fake_ai(img: Image.Image, menu_path: str):
        if menu_path == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "horizontal",
                "highlighted_index": 0,
                "items": [
                    {"label": "PLAY", "kind": "play_main", "suggested_plex_folder": None},
                    {"label": "Extras", "kind": "submenu_extras", "suggested_plex_folder": None},
                ],
            }
        if "Deleted" in menu_path:
            return {
                "menu_type": "cast_crew_bios",
                "menu_title": "Cast & Crew",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Cast Bio", "kind": "other", "suggested_plex_folder": None},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "Extras",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Behind the Gas", "kind": "extra_clip", "suggested_plex_folder": "Behind The Scenes"},
                {"label": "Deleted Bios", "kind": "other", "suggested_plex_folder": None},
            ],
        }

    entries, screens = crawl_dvd_menus(
        drive_root="H:\\",
        player_factory=_TransitionDvdPlayer,
        ai_analyzer=fake_ai,
    )
    assert [e.label for e in entries] == ["PLAY", "Behind the Gas"]
    video_cards = [s for s in screens if s.get("is_video")]
    assert [v["menu_title"] for v in video_cards] == ["PLAY", "Behind the Gas"]
    assert [v["duration_str"] for v in video_cards] == ["1:28:58", "3:26"]
    # cast_crew_bios menu screen is recorded without clicking internal bio links
    assert any(s.get("menu_type") == "cast_crew_bios" and not s.get("is_video") for s in screens)


def test_vts_tiebreaker_and_close_enough_duration_matching():
    titles = [
        DiscTitle(title_id=0, duration_sec=5320, vts_number=1, output_filename="t00.mkv", role_guess="main_feature"),
        DiscTitle(title_id=1, duration_sec=210, vts_number=6, output_filename="t01.mkv", role_guess="extra"),
        DiscTitle(title_id=2, duration_sec=210, vts_number=9, output_filename="t02.mkv", role_guess="extra"),
        # 5% difference (190s vs 200s = 10s? even 380s vs 400s = 20s -> 5% -> low confidence pass 3)
        DiscTitle(title_id=3, duration_sec=380, vts_number=10, output_filename="t03.mkv", role_guess="extra"),
    ]
    entries = [
        DvdMenuEntry(label="Featurette A", menu_path="Extras > A", kind="extra_clip", vlc_title=9, duration_sec=210.0),
        DvdMenuEntry(label="Featurette B", menu_path="Extras > B", kind="extra_clip", vlc_title=6, duration_sec=210.0),
        DvdMenuEntry(label="Longer Making Of", menu_path="Extras > Making Of", kind="extra_clip", suggested_folder="Behind The Scenes", vlc_title=11, duration_sec=400.0),
    ]
    screens = [
        {"thumb_id": "v1.jpg", "menu_title": "Longer Making Of", "menu_type": "video", "menu_path": "Extras > Making Of", "is_video": True, "duration_sec": 400.0, "duration_str": "6:40"},
    ]
    map_menu_entries_to_disc_titles(entries, titles, screens=screens)
    assert entries[0].matched_makemkv_title_id == 2  # VTS 9 matches vlc_title=9
    assert entries[1].matched_makemkv_title_id == 1  # VTS 6 matches vlc_title=6
    assert entries[2].matched_makemkv_title_id == 3  # 5% diff matched in pass 3
    assert entries[2].match_confidence == "low"
    assert screens[0]["matched_makemkv_title_id"] == 3
    assert screens[0]["match_confidence"] == "low"


def test_apply_post_rip_track_edits_on_synthetic_mkv(tmp_path: Path):
    srt = tmp_path / "forced.srt"
    srt.write_text("1\n00:00:00,200 --> 00:00:01,500\nAlien speech\n", encoding="utf-8")
    out_mkv = tmp_path / "KANGAROO JACK-C2_t02.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=128x96:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:duration=2",
            "-i",
            str(srt),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:a",
            "-map",
            "3:s",
            "-c:v",
            "mpeg2video",
            "-c:a",
            "ac3",
            "-c:s",
            "srt",
            str(out_mkv),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cfg = AppConfig()
    results = apply_post_rip_track_edits(
        [out_mkv],
        [
            {
                "title_id": 2,
                "output_filename": "differently_named.mkv",
                "duration_sec": 2.0,
                "track_edits": [
                    {
                        "track_type": "audio",
                        "type_index": 2,
                        "lang_code": "und",
                        "name": "Director's Commentary",
                        "flag_commentary": True,
                        "flag_visual_impaired": False,
                    },
                    {
                        "track_type": "subtitles",
                        "type_index": 1,
                        "lang_code": "und",
                        "name": "Forced",
                        "flag_forced": True,
                        "flag_default": True,
                    },
                ],
            }
        ],
        mkvmerge_path=cfg.mkvmerge_path,
        mkvpropedit_path=cfg.mkvpropedit_path,
    )
    assert len(results) == 2
    assert all(r["status"] == "applied" for r in results)

    info = inspect_mkv(out_mkv, mkvmerge_path=cfg.mkvmerge_path, ffprobe_path=cfg.ffprobe_path)
    aud2 = next(tr for tr in info.tracks if tr.track_type == "audio" and tr.type_index == 2)
    sub1 = next(tr for tr in info.tracks if tr.track_type == "subtitles" and tr.type_index == 1)
    assert aud2.track_name == "Director's Commentary"
    assert aud2.flag_commentary is True
    assert sub1.track_name == "Forced"
    assert sub1.forced_track is True
    assert sub1.default_track is True


def test_api_order_independent_automatch_and_associate_endpoint(tmp_path: Path):
    fake_entries = [
        DvdMenuEntry(label="Play", menu_path="Play", kind="play_main", vlc_title=1, duration_sec=5338.5, duration_str="1:28:58"),
        DvdMenuEntry(label="Behind the Gas", menu_path="Extras > Behind the Gas", kind="extra_clip", suggested_folder="Behind The Scenes", vlc_title=9, duration_sec=206.7, duration_str="3:27"),
    ]
    fake_screens = [
        {"thumb_id": "m0.jpg", "menu_title": "Main", "menu_type": "main_menu", "is_video": False, "item_count": 2},
        {"thumb_id": "v1.jpg", "menu_title": "Behind the Gas", "menu_type": "video", "menu_path": "Extras > Behind the Gas", "is_video": True, "duration_sec": 206.7, "duration_str": "3:27", "kind": "extra_clip", "suggested_folder": "Behind The Scenes"},
    ]
    fake_scan = DiscScanResult(
        disc_index=0,
        disc_type="DVD",
        volume_name="KANGAROO_JACK",
        drive_root="H:\\",
        titles=[
            DiscTitle(title_id=0, duration_str="1:28:40", duration_sec=5320, vts_number=1, output_filename="t00.mkv", role_guess="main_feature"),
            DiscTitle(title_id=4, duration_str="0:04:32", duration_sec=272, vts_number=7, output_filename="t04.mkv", role_guess="extra"),
            DiscTitle(title_id=6, duration_str="0:03:26", duration_sec=206, vts_number=9, output_filename="t06.mkv", role_guess="extra"),
        ],
    )

    app = create_app(enable_watcher=False)
    with patch("mkvautomation.disc_cache.DEFAULT_CACHE_DIR", tmp_path), \
         patch("mkvautomation.app.crawl_dvd_menus", return_value=(fake_entries, fake_screens)), \
         patch("mkvautomation.app.scan_disc", return_value=fake_scan):
        with TestClient(app) as client:
            # 404 before any scan exists
            r_no = client.post("/api/disc/associate-menu", json={"screen_index": 0, "title_id": 0})
            assert r_no.status_code == 404

            # Crawl menus BEFORE MakeMKV scan (order-independent)
            r_menu = client.post("/api/disc/parse-menus", json={"drive_root": "H:\\", "provider": "ollama"})
            assert r_menu.status_code == 200
            for _ in range(40):
                if not client.get("/api/disc/status").json()["menu_parse_in_progress"]:
                    break
                time.sleep(0.05)

            # Now run MakeMKV scan -> should auto-match previously crawled menus!
            r_scan = client.post("/api/disc/scan", json={"drive_root": "H:\\"})
            assert r_scan.status_code == 200
            st = {}
            for _ in range(40):
                st = client.get("/api/disc/status").json()
                if not st["scan_in_progress"] and st.get("last_scan"):
                    break
                time.sleep(0.05)

            titles_by_id = {t["title_id"]: t for t in st["last_scan"]["titles"]}
            assert titles_by_id[6]["menu_label"] == "Behind the Gas"
            assert st["last_scan"]["menu_screens"][1]["matched_makemkv_title_id"] == 6

            # User clicks screenshot #1 and manually reassigns it to Title #4 ("Custom Extra" in "Featurettes")
            r_assoc = client.post(
                "/api/disc/associate-menu",
                json={
                    "screen_index": 1,
                    "title_id": 4,
                    "menu_label": "Custom Extra",
                    "suggested_folder": "Featurettes",
                },
            )
            assert r_assoc.status_code == 200
            updated = r_assoc.json()
            u_titles = {t["title_id"]: t for t in updated["titles"]}
            assert u_titles[6]["menu_label"] == ""
            assert u_titles[4]["menu_label"] == "Custom Extra"
            assert u_titles[4]["suggested_folder"] == "Featurettes"
            assert updated["menu_screens"][1]["matched_makemkv_title_id"] == 4

            # Unassign clears #4
            r_un = client.post("/api/disc/associate-menu", json={"screen_index": 1, "title_id": None, "menu_label": "Custom Extra"})
            assert r_un.status_code == 200
            assert r_un.json()["menu_screens"][1]["matched_makemkv_title_id"] is None

            # Out-of-range screen_index -> 400
            r_bad = client.post("/api/disc/associate-menu", json={"screen_index": 99, "title_id": 4})
            assert r_bad.status_code == 400


def test_api_disc_tmdb_and_menu_ui_markers():
    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        for marker in (
            "discStep1Row",
            "discTmdbBox",
            "btnDiscTypeMovie",
            "btnDiscTypeTv",
            "btnDiscTypeStaging",
            "discMenuBar",
            "btnParseDvdMenus",
            "menuParseProgressBox",
            "discMenuScreensPreview",
            "menuAssocModal",
            "menuAssocTitleSelect",
        ):
            assert marker in r_idx.text
        assert (
            r_idx.text.index('id="discScanBar"')
            < r_idx.text.index('id="discTmdbBox"')
            < r_idx.text.index('id="discMenuBar"')
        )

        r_js = client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "Step 1 Active: Scanning Optical Disc" in r_js.text
        for js_marker in (
            "parseDvdMenus",
            "setDiscMediaType",
            "selectDiscTmdbByIndex",
            "openFolderInTv",
            "menu-video-time",
            "is_video",
            "openMenuAssocModal",
            "toggleDiscTracksDrawer",
            "disc-tracks-drawer",
            "disc-track-preset-sel",
        ):
            assert js_marker in r_js.text

        r_css = client.get("/static/styles.css")
        assert r_css.status_code == 200
        for css_marker in (".menu-screen-card.is-video", ".menu-video-time", ".menu-video-meta", ".modal-backdrop", ".disc-tracks-drawer"):
            assert css_marker in r_css.text

        with patch("mkvautomation.app.list_optical_drives", return_value=[]):
            r_err = client.post("/api/disc/parse-menus", json={})
            assert r_err.status_code == 400


class _PausingFakeDvdPlayer(_FakeDvdPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.pause_calls: list[bool] = []

    def set_pause(self, paused: bool) -> None:
        self.pause_calls.append(bool(paused))


def test_crawl_pauses_player_during_ai_even_on_error(tmp_path: Path):
    holder: list[_PausingFakeDvdPlayer] = []

    def factory():
        p = _PausingFakeDvdPlayer()
        holder.append(p)
        return p

    def ok_ai(_img: Image.Image, _path: str):
        return {
            "menu_type": "main_menu",
            "menu_title": "Main Menu",
            "layout": "horizontal",
            "highlighted_index": 0,
            "items": [{"label": "Play Movie", "kind": "play_main", "suggested_plex_folder": None}],
        }

    entries, _ = crawl_dvd_menus("H:\\", player_factory=factory, ai_analyzer=ok_ai)
    assert len(entries) == 1
    assert holder[0].pause_calls == [True, False]

    holder.clear()

    def failing_ai(_img: Image.Image, _path: str):
        raise RuntimeError("boom")

    try:
        crawl_dvd_menus("H:\\", player_factory=factory, ai_analyzer=failing_ai)
        assert False, "Expected RuntimeError"
    except RuntimeError:
        pass
    assert holder[0].pause_calls == [True, False]


def test_wait_after_activate_never_returns_submenu_for_mid_jump(monkeypatch):
    player = HeadlessDvdPlayer()
    player.navigate = lambda *a, **kw: None  # type: ignore[method-assign]
    player.get_state = lambda: (0, 2, 0, 17133)  # type: ignore[method-assign]
    player.snapshot = lambda: Image.new("RGB", (64, 48), (40, 80, 120))  # type: ignore[method-assign]

    fake_clock = [0.0]

    def fake_mono():
        fake_clock[0] += 5.0
        return fake_clock[0]

    monkeypatch.setattr(dvd_menu_crawler.time, "monotonic", fake_mono)
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    outcome, st, img = player.wait_after_activate(prev_len=125466, prev_sig="prevsig12345")
    assert outcome == "unchanged"
    assert st == (0, 2, 0, 17133)
    assert img is None


def test_crawl_dvd_menus_respects_cancel_event():
    import threading
    import pytest
    from mkvautomation.makemkv import OperationCancelledError

    cancel_ev = threading.Event()
    closed = []

    class _TrackingPlayer(_FakeDvdPlayer):
        def __exit__(self, *args):
            closed.append(True)

    def cancelling_ai(_img: Image.Image, _path: str):
        cancel_ev.set()
        return {
            "menu_type": "main_menu",
            "menu_title": "Main Menu",
            "layout": "horizontal",
            "highlighted_index": 0,
            "items": [{"label": "Play Movie", "kind": "play_main"}],
        }

    with pytest.raises(OperationCancelledError):
        crawl_dvd_menus(
            "H:\\",
            player_factory=_TrackingPlayer,
            ai_analyzer=cancelling_ai,
            cancel_event=cancel_ev,
        )
    assert closed == [True]


def test_crawl_dvd_menus_reaches_5_levels_deep_by_default():
    class _DeepDvdPlayer:
        def __init__(self):
            self.screen = "d0"
            self.cursor = 0
            self.t = 0
            self.ln = 30000

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 1000)

        def snapshot(self) -> Image.Image:
            colors = {
                "d0": (10, 10, 10),
                "d1": (55, 55, 55),
                "d2": (100, 100, 100),
                "d3": (145, 145, 145),
                "d4": (190, 190, 190),
                "d5": (235, 235, 235),
            }
            return Image.new("RGB", (160, 100), colors.get(self.screen, (0, 0, 0)))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action in (NAV_RIGHT, NAV_DOWN):
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "d0":
                    self.screen, self.cursor, self.t, self.ln = "d1", 0, 0, 31000
                elif self.screen == "d1":
                    self.screen, self.cursor, self.t, self.ln = "d2", 0, 0, 32000
                elif self.screen == "d2":
                    self.screen, self.cursor, self.t, self.ln = "d3", 0, 0, 33000
                elif self.screen == "d3":
                    self.screen, self.cursor, self.t, self.ln = "d4", 0, 0, 34000
                elif self.screen == "d4":
                    if self.cursor == 0:
                        self.t, self.ln = 10, 95000
                    else:
                        self.screen, self.cursor, self.t, self.ln = "d5", 0, 0, 35000
                elif self.screen == "d5":
                    self.t, self.ln = 11, 142000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "d0", 0, 0, 30000
            for act in nav_path:
                self.navigate(act)

    def deep_ai(_img: Image.Image, menu_path: str):
        depth_lvl = menu_path.count(">") + (0 if menu_path == "Main Menu" else 1)
        if depth_lvl == 0:
            return {
                "menu_type": "main_menu",
                "menu_title": "Main",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [{"label": "Level1", "kind": "submenu_extras"}],
            }
        if depth_lvl < 4:
            return {
                "menu_type": "extras_menu",
                "menu_title": f"Menu L{depth_lvl}",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [{"label": f"Level{depth_lvl + 1}", "kind": "submenu_extras"}],
            }
        if depth_lvl == 4:
            return {
                "menu_type": "extras_menu",
                "menu_title": "Menu L4",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Depth 4 Clip", "kind": "extra_clip", "suggested_plex_folder": "Featurettes"},
                    {"label": "Level5", "kind": "submenu_extras"},
                ],
            }
        return {
            "menu_type": "deleted_scenes_menu",
            "menu_title": "Menu L5",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Depth 5 Deleted Scene", "kind": "deleted_scene", "suggested_plex_folder": "Deleted Scenes"}
            ],
        }

    entries, screens = crawl_dvd_menus(
        "H:\\",
        player_factory=_DeepDvdPlayer,
        ai_analyzer=deep_ai,
    )
    assert [e.label for e in entries] == ["Depth 4 Clip", "Depth 5 Deleted Scene"]
    assert entries[0].vlc_title == 10
    assert entries[1].vlc_title == 11
    assert any(not s.get("is_video") and "Level4 > Level5" in s.get("menu_path", "") for s in screens)


def test_crawl_dvd_menus_2d_discovery_persistent_nav_and_play_all():
    # Simulates Hulk-like staggered Main Menu (DOWN -> BONUS FEATURES, RIGHT -> LANGUAGES)
    # and 2-column Deleted Scenes (PLAY ALL on left, RIGHT -> column of 3 scenes).
    class _HulkLikePlayer:
        def __init__(self):
            self.screen = "main"
            self.hl = "PLAY"
            self.t = 0
            self.ln = 30500

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_state(self):
            return (self.t, 2 if self.screen == "main" else 0, self.ln, 500)

        def snapshot(self) -> Image.Image:
            # Store current screen + highlight encoded via deterministic pixel block so AI + highlight mock read it
            palette = {
                "main": (10, 40, 20),
                "languages": (20, 20, 90),
                "bonus": (40, 80, 20),
                "deleted": (80, 30, 20),
            }
            img = Image.new("RGB", (200, 120), palette.get(self.screen, (0, 0, 0)))
            # Draw highlight index in top-left pixels as deterministic marker
            tag = (self.hl or "").encode("ascii", errors="ignore")[:30]
            for i, b in enumerate(tag):
                img.putpixel((i, 0), (b, 255, len(tag)))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.screen == "main":
                if self.hl == "PLAY":
                    if action == NAV_DOWN:
                        self.hl = "BONUS FEATURES"
                    elif action == NAV_RIGHT:
                        self.hl = "LANGUAGES"
                    elif action == NAV_LEFT:
                        self.hl = "SCENES"
                    elif action == NAV_ACTIVATE:
                        self.t, self.ln = 1, 6724000
                elif self.hl == "LANGUAGES":
                    if action == NAV_LEFT:
                        self.hl = "PLAY"
                    elif action == NAV_DOWN:
                        self.hl = "SCENES"
                    elif action == NAV_ACTIVATE:
                        self.screen, self.hl, self.t, self.ln = "languages", "MAIN MENU", 0, 1033
                elif self.hl == "BONUS FEATURES":
                    if action == NAV_UP:
                        self.hl = "PLAY"
                    elif action == NAV_ACTIVATE:
                        self.screen, self.hl, self.t, self.ln = "bonus", "DELETED SCENES", 0, 69900
            elif self.screen == "bonus":
                if self.hl == "DELETED SCENES":
                    if action == NAV_DOWN:
                        self.hl = "FEATURE COMMENTARY ON/OFF"
                    elif action == NAV_ACTIVATE:
                        self.screen, self.hl, self.t, self.ln = "deleted", "PLAY ALL", 0, 1033
                elif self.hl == "FEATURE COMMENTARY ON/OFF":
                    if action == NAV_UP:
                        self.hl = "DELETED SCENES"
                    elif action == NAV_ACTIVATE:
                        # Returns to Main Menu (animated toggle!)
                        self.screen, self.hl, self.t, self.ln = "main", "PLAY", 0, 30500
            elif self.screen == "deleted":
                col = ["BRUCE IN BRAZIL", "BRUCE MEDITATES", "RETURN"]
                if self.hl == "PLAY ALL":
                    if action == NAV_RIGHT:
                        self.hl = "BRUCE IN BRAZIL"
                    elif action == NAV_ACTIVATE:
                        self.t, self.ln = 3, 809000
                elif self.hl in col:
                    idx = col.index(self.hl)
                    if action == NAV_LEFT:
                        self.hl = "PLAY ALL"
                    elif action == NAV_DOWN and idx + 1 < len(col):
                        self.hl = col[idx + 1]
                    elif action == NAV_UP and idx - 1 >= 0:
                        self.hl = col[idx - 1]
                    elif action == NAV_ACTIVATE:
                        if self.hl == "BRUCE IN BRAZIL":
                            self.t, self.ln = 4, 191000
                        elif self.hl == "BRUCE MEDITATES":
                            self.t, self.ln = 5, 47000
                        elif self.hl == "RETURN":
                            self.screen, self.hl, self.t, self.ln = "bonus", "DELETED SCENES", 0, 69900

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.hl, self.t, self.ln = "main", "PLAY", 0, 30500
            for act in nav_path:
                self.navigate(act)

    def _read_hl(img: Image.Image, _candidates: list[str]) -> str | None:
        px0 = img.getpixel((0, 0))
        length = px0[2]
        return bytes(img.getpixel((i, 0))[0] for i in range(length)).decode("ascii", errors="ignore")

    def fake_ai(img: Image.Image, _path: str):
        bg = img.getpixel((100, 60))
        if bg == (10, 40, 20):  # main
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "grid",
                "highlighted_index": 0,
                "items": [
                    {"label": "PLAY", "kind": "play_main", "is_persistent_nav": True, "x": 30, "y": 67},
                    {"label": "LANGUAGES", "kind": "setup_audio", "is_persistent_nav": True, "x": 65, "y": 66},
                    {"label": "BONUS FEATURES", "kind": "submenu_extras", "is_persistent_nav": True, "x": 48, "y": 88},
                    {"label": "SCENES", "kind": "scenes_chapters", "is_persistent_nav": True, "x": 75, "y": 90},
                ],
            }
        if bg == (40, 80, 20):  # bonus
            return {
                "menu_type": "extras_menu",
                "menu_title": "BONUS FEATURES",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "DELETED SCENES", "kind": "submenu_deleted_scenes", "is_persistent_nav": False, "x": 31, "y": 15},
                    {"label": "FEATURE COMMENTARY ON/OFF", "kind": "commentary", "is_persistent_nav": False, "x": 31, "y": 30},
                    {"label": "PLAY", "kind": "play_main", "is_persistent_nav": True, "x": 30, "y": 86},
                    {"label": "BONUS FEATURES", "kind": "other", "is_persistent_nav": True, "x": 48, "y": 88},
                ],
            }
        return {
            "menu_type": "deleted_scenes_menu",
            "menu_title": "DELETED SCENES",
            "layout": "grid",
            "highlighted_index": 0,
            "items": [
                {"label": "PLAY ALL", "kind": "other", "is_persistent_nav": False, "x": 33, "y": 50},
                {"label": "BRUCE IN BRAZIL", "kind": "deleted_scene", "is_persistent_nav": False, "x": 60, "y": 25},
                {"label": "BRUCE MEDITATES", "kind": "deleted_scene", "is_persistent_nav": False, "x": 60, "y": 55},
                {"label": "RETURN", "kind": "back_or_nav", "is_persistent_nav": False, "x": 60, "y": 80},
                {"label": "PLAY", "kind": "play_main", "is_persistent_nav": True, "x": 30, "y": 86},
            ],
        }

    entries, _screens = crawl_dvd_menus(
        "H:\\",
        player_factory=_HulkLikePlayer,
        ai_analyzer=fake_ai,
        highlight_identifier=_read_hl,
    )
    labels = [e.label for e in entries]
    assert labels == [
        "PLAY",
        "DELETED SCENES - PLAY ALL",
        "BRUCE IN BRAZIL",
        "BRUCE MEDITATES",
    ]
    assert entries[1].suggested_folder == "Deleted Scenes"
    assert entries[2].suggested_folder == "Deleted Scenes"
    assert normalize_extra_folder("other", "PLAY ALL", menu_path="BONUS FEATURES > DELETED SCENES > PLAY ALL") == "Deleted Scenes"


def test_wait_after_activate_follows_short_bumper_and_fast_still_submenu(monkeypatch):
    # Case 1: PLAY goes through a 7s bumper title (t=12) before entering feature title (t=1)
    player = HeadlessDvdPlayer()
    states = iter([
        (12, 0, 7000, 400),
        (1, 0, 6724000, 500),
        (1, 0, 6724000, 1100),
    ])
    player.navigate = lambda *a, **kw: None  # type: ignore[method-assign]
    player.get_state = lambda: next(states, (1, 0, 6724000, 1200))  # type: ignore[method-assign]
    player.snapshot = lambda: Image.new("RGB", (64, 48), (120, 140, 100))  # type: ignore[method-assign]
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    outcome, st, img = player.wait_after_activate(prev_len=30500, prev_sig="root", expect_long_video=True)
    assert outcome == "video"
    assert st[0] == 1 and st[2] == 6724000
    assert img is not None

    # Case 2: Still-frame submenu (t=0, ln=1033ms, frozen tm=467ms) resolves rapidly without timing out
    player2 = HeadlessDvdPlayer()
    player2.navigate = lambda *a, **kw: None  # type: ignore[method-assign]
    player2.get_state = lambda: (0, 2, 1033, 467)  # type: ignore[method-assign]
    player2.snapshot = lambda: Image.new("RGB", (64, 48), (90, 40, 40))  # type: ignore[method-assign]

    outcome2, st2, img2 = player2.wait_after_activate(prev_len=69900, prev_sig="bonus")
    assert outcome2 == "submenu"
    assert st2 == (0, 2, 1033, 467)
    assert img2 is not None
    b64 = dvd_menu_crawler._encode_pil_b64(img2)
    assert isinstance(b64, str) and len(b64) > 20


def test_still_menu_pixel_diff_2012_special_features(monkeypatch):
    # Mimics 2012 (2008) SPECIAL FEATURES still menu (720x480) with 5px yellow triangle highlight,
    # non-selectable commentary heading, On/Off horizontal toggles, and persistent PLAY MOVIE / MAIN MENU.
    W, H = 720, 480
    positions = {
        "Off": (562, 185),
        "Alternate Ending": (562, 215),
        "Deleted Scenes": (562, 241),
        "Roland Emmerich: The Master of the Modern Epic": (562, 278),
        '"Time For Miracles" Music Video by Adam Lambert': (562, 321),
        "Previews": (562, 359),
        "MAIN MENU": (514, 422),
    }

    def _draw_screen(hl_name: str, bg=(25, 30, 40)) -> Image.Image:
        img = Image.new("RGB", (W, H), bg)
        draw = ImageDraw.Draw(img)
        hx, hy = positions[hl_name]
        draw.rectangle((hx - 2, hy - 3, hx + 2, hy + 3), fill=(250, 220, 40))
        return img

    img_off = _draw_screen("Off")
    img_alt = _draw_screen("Alternate Ending")
    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(img_off, img_alt, prev_hl_box=None)
    assert status == "moved"
    assert new_box is not None and 210 <= new_box[1] <= 220
    assert old_box is not None and 180 <= old_box[1] <= 190

    # Verify _normalize_item_coords scales 0..1000 cleanly by /10 (no min-max distortion)
    raw_items = [
        {"label": "Commentary with Writer/Director Roland Emmerich", "kind": "commentary", "is_persistent_nav": False, "x": 680, "y": 270},
        {"label": "On", "kind": "other", "is_persistent_nav": False, "x": 580, "y": 370},
        {"label": "Off", "kind": "other", "is_persistent_nav": False, "x": 650, "y": 370},
        {"label": "Alternate Ending", "kind": "deleted_scene", "is_persistent_nav": False, "x": 680, "y": 430},
        {"label": "Deleted Scenes", "kind": "deleted_scene", "is_persistent_nav": False, "x": 680, "y": 490},
        {"label": "Roland Emmerich: The Master of the Modern Epic", "kind": "other", "is_persistent_nav": False, "x": 680, "y": 560},
        {"label": '"Time For Miracles" Music Video by Adam Lambert', "kind": "extra_clip", "is_persistent_nav": False, "x": 680, "y": 650},
        {"label": "Previews", "kind": "trailer", "is_persistent_nav": False, "x": 680, "y": 740},
        {"label": "PLAY MOVIE", "kind": "play_main", "is_persistent_nav": True, "x": 400, "y": 950},
        {"label": "MAIN MENU", "kind": "back_or_nav", "is_persistent_nav": True, "x": 600, "y": 950},
    ]
    scaled = dvd_menu_crawler._normalize_item_coords(raw_items, "vertical")
    assert scaled[3] == (68.0, 43.0)
    assert scaled[-1] == (60.0, 95.0)

    # Full crawl with a still-menu player (no custom highlight_identifier -> exercises real pixel diff path!)
    order = [
        "Off",
        "Alternate Ending",
        "Deleted Scenes",
        "Roland Emmerich: The Master of the Modern Epic",
        '"Time For Miracles" Music Video by Adam Lambert',
        "Previews",
        "MAIN MENU",
    ]

    class _2012Player:
        def __init__(self):
            self.screen = "root"
            self.sf_idx = 0
            self.ds_idx = 0
            self.t = 0
            self.ln = 53000

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self) -> Image.Image:
            if self.screen == "root":
                img = Image.new("RGB", (W, H), (20, 40, 80))
                draw = ImageDraw.Draw(img)
                # Highlight moves cleanly between PLAY MOVIE (y=65.5%) and SPECIAL FEATURES (y=92%)
                hy = 440 if getattr(self, "_hl_sf", False) else 314
                draw.rectangle((210, hy - 3, 215, hy + 3), fill=(250, 220, 40))
                return img
            if self.screen == "sf":
                return _draw_screen(order[self.sf_idx])
            if self.screen == "deleted":
                ds_pos = [(213, 139), (309, 172), (382, 204), (471, 420)]
                img = Image.new("RGB", (W, H), (95, 95, 95))
                draw = ImageDraw.Draw(img)
                dx, dy = ds_pos[self.ds_idx]
                draw.rectangle((dx - 2, dy - 3, dx + 2, dy + 3), fill=(250, 220, 40))
                return img
            return Image.new("RGB", (W, H), (110, 40, 40))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.screen == "root":
                if action == NAV_ACTIVATE:
                    self.t, self.ln = 1, 9444000
                elif action == NAV_DOWN:
                    pass
            elif self.screen == "sf":
                if action == NAV_DOWN and self.sf_idx + 1 < len(order):
                    self.sf_idx += 1
                elif action == NAV_UP and self.sf_idx > 0:
                    self.sf_idx -= 1
                elif action == NAV_ACTIVATE:
                    cur = order[self.sf_idx]
                    if cur == "Alternate Ending":
                        self.t, self.ln = 2, 218000
                    elif cur == "Deleted Scenes":
                        self.screen, self.ds_idx, self.t, self.ln = "deleted", 0, 0, 500
                    elif cur == "Roland Emmerich: The Master of the Modern Epic":
                        self.t, self.ln = 9, 570000
                    elif cur == '"Time For Miracles" Music Video by Adam Lambert':
                        self.t, self.ln = 10, 258000
                    elif cur == "Previews":
                        self.t, self.ln = 11, 117000
            elif self.screen == "deleted":
                if action == NAV_DOWN and self.ds_idx + 1 < 4:
                    self.ds_idx += 1
                elif action == NAV_ACTIVATE:
                    if self.ds_idx == 0:
                        self.t, self.ln = 3, 298000
                    elif self.ds_idx == 1:
                        self.t, self.ln = 4, 40000
                    elif self.ds_idx == 2:
                        self.t, self.ln = 5, 80000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.sf_idx, self.t, self.ln = "root", 0, 0, 53000
            if nav_path:
                self.screen, self.sf_idx, self.t, self.ln = "sf", 0, 0, 400
                # replay remaining acts after entering sf
                for act in nav_path[2:]:
                    self.navigate(act)

    # Simplify root -> sf entry cleanly for fake player
    class _2012PlayerDirect(_2012Player):
        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.screen == "root" and action == NAV_DOWN:
                self._hl_sf = True
                return
            if self.screen == "root" and action == NAV_ACTIVATE:
                if getattr(self, "_hl_sf", False):
                    self.screen, self.sf_idx, self.t, self.ln = "sf", 0, 0, 400
                else:
                    self.t, self.ln = 1, 9444000
                return
            super().navigate(action, settle_sec)

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.sf_idx, self.ds_idx, self.t, self.ln = "root", 0, 0, 0, 53000
            self._hl_sf = False
            for act in nav_path:
                self.navigate(act)

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    def fake_ai(img: Image.Image, menu_path: str = "", **_kw):
        mpath = menu_path
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "PLAY MOVIE", "kind": "play_main", "is_persistent_nav": True, "x": 300, "y": 655},
                    {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "is_persistent_nav": True, "x": 390, "y": 920},
                ],
            }
        if "Deleted" in mpath:
            return {
                "menu_type": "deleted_scenes_menu",
                "menu_title": "Deleted Scenes",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play All", "kind": "other", "is_persistent_nav": False, "x": 38, "y": 39},
                    {"label": "Limo Drive with Twins", "kind": "deleted_scene", "is_persistent_nav": False, "x": 41, "y": 43},
                    {"label": "President Wilson talks with Sally", "kind": "deleted_scene", "is_persistent_nav": False, "x": 43, "y": 47},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": raw_items,
        }

    # Patch analyze_menu_screen_with_ai directly so crawl_dvd_menus exercises the exact live smart+still-diff path
    with (
        patch.object(dvd_menu_crawler, "ocr_menu_screen", return_value=[]),
        patch.object(dvd_menu_crawler, "analyze_menu_screen_with_ai", side_effect=fake_ai),
        patch.object(
            dvd_menu_crawler,
            "identify_highlighted_item_with_ai",
            side_effect=lambda _img, candidate_labels=None, **_kw: "PLAY MOVIE" if (candidate_labels and "PLAY MOVIE" in candidate_labels and "Alternate Ending" not in candidate_labels) else None,
        ),
    ):
        entries, _screens = crawl_dvd_menus(
            "H:\\",
            player_factory=_2012PlayerDirect,
        )

    labels = [e.label for e in entries]
    # Note: Commentary non-selectable header and On/Off MUST NOT produce duplicate Alternate Ending!
    assert "On" not in labels
    assert "Off" not in labels
    assert labels.count("Alternate Ending") == 1
    assert "Roland Emmerich: The Master of the Modern Epic" in labels
    assert '"Time For Miracles" Music Video by Adam Lambert' in labels
    assert "Previews" in labels
    assert "Deleted Scenes - Play All" in labels
    assert "Limo Drive with Twins" in labels
    assert "President Wilson talks with Sally" in labels


def test_wait_after_activate_2_uop_bumpers_and_return_to_path_uop_recovery(monkeypatch):
    # Test 1: wait_after_activate follows a 2-bumper UOP chain (t=20 9.5s -> t=21 15.8s -> t=1 2:37:44)
    player = HeadlessDvdPlayer()
    states = iter([
        (20, 0, 9500, 400),
        (21, 0, 15800, 500),
        (1, 0, 9463500, 400),
        (1, 0, 9463500, 1100),
    ])
    player.navigate = lambda *a, **kw: None  # type: ignore[method-assign]
    player.get_state = lambda: next(states, (1, 0, 9463500, 1200))  # type: ignore[method-assign]
    player.snapshot = lambda: Image.new("RGB", (64, 48), (110, 130, 100))  # type: ignore[method-assign]
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    outcome, st, _img = player.wait_after_activate(prev_len=53366, prev_sig="root2012", expect_long_video=True)
    assert outcome == "video"
    assert st[0] == 1 and st[2] == 9463500

    # Test 2: return_to_path escapes UOP-locked t != 0 via stop/play reset when set_title(0) & POPUP fail
    class _StubVlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0
            self.in_uop = True

        def libvlc_media_player_get_state(self, _mp):
            return 3  # Playing

        def libvlc_media_player_set_title(self, _mp, _t):
            pass  # UOP blocks set_title while in_uop

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1
            self.in_uop = False

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    vlc_stub = _StubVlc()
    p2 = HeadlessDvdPlayer()
    p2._vlc = vlc_stub
    p2._mp = 12345
    p2.get_state = lambda: (21, 1, 15800, 500) if vlc_stub.in_uop else (0, 1, 53366, 22000)  # type: ignore[method-assign]

    p2.return_to_path([])
    assert vlc_stub.stopped == 1
    assert vlc_stub.played == 1
    assert p2.get_state()[0] == 0


def test_return_to_path_recovers_from_stale_video_length_and_previews_rules(monkeypatch):
    class _StaleLenVlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0
            self.navs: list[int] = []
            self.stale_video = True

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1
            self.stale_video = False

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, act):
            self.navs.append(int(act))

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    vlc_stub = _StaleLenVlc()
    p = HeadlessDvdPlayer()
    p._vlc = vlc_stub
    p._mp = 999
    p.root_length_ms = 53366
    p.root_chapter = 1
    p.get_state = lambda: (0, 1, 55433, 1046) if vlc_stub.stale_video else (0, 1, 53366, 25000)  # type: ignore[method-assign]

    p.return_to_path([NAV_DOWN, NAV_DOWN, NAV_ACTIVATE])
    assert vlc_stub.stopped == 1
    assert vlc_stub.played == 1
    assert [a for a in vlc_stub.navs if a in (NAV_DOWN, NAV_ACTIVATE)] == [NAV_DOWN, NAV_DOWN, NAV_ACTIVATE]

    assert dvd_menu_crawler._SKIP_LABEL_RE.match("www.sonypictures.com/dvd")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("https://example.com/promo")
    assert not dvd_menu_crawler._SKIP_LABEL_RE.match("Salt")
    assert (
        dvd_menu_crawler.normalize_extra_folder(
            "extra_clip",
            "Salt",
            None,
            menu_path="SPECIAL FEATURES > Previews > Salt",
        )
        == "Trailers"
    )


def test_still_menu_vertical_sweep_aligns_8_compressed_previews_1_to_1(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    trailers = [
        "Salt",
        "Armored",
        "Did You Hear About The Morgans?",
        "Bounty Hunter",
        "Defendor",
        "Godzilla",
        "Angels & Demons",
        "Planet 51",
    ]
    # Real pixel-diff highlight positions from 2012 PREVIEWS + bottom SPECIAL FEATURES bar (87.6%)
    real_pos = [
        (340, 135),  # 28.1%
        (372, 168),  # 35.0%
        (549, 202),  # 42.1%
        (412, 234),  # 48.8%
        (377, 267),  # 55.6%
        (368, 298),  # 62.1%
        (434, 331),  # 69.0%
        (376, 363),  # 75.6%
        (471, 420),  # 87.5% persistent SPECIAL FEATURES nav bar
    ]
    # Compressed AI coordinates that previously shifted/skipped rows
    ai_items = [
        {"label": t, "kind": "trailer", "is_persistent_nav": False, "x": 45, "y": 38 + i * 3}
        for i, t in enumerate(trailers)
    ]

    def _draw_screen(stop_idx: int) -> Image.Image:
        img = Image.new("RGB", (720, 480), (24, 30, 38))
        px = img.load()
        cx, cy = real_pos[stop_idx]
        for dx in range(-2, 3):
            for dy in range(-5, 6):
                px[cx + dx, cy + dy] = (240, 210, 40)
        return img

    class _PreviewsPlayer:
        def __init__(self):
            self.idx = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 400, 0)

        def snapshot(self):
            return _draw_screen(self.idx)

        def navigate(self, action: int, settle_sec: float = 0.35):
            if action == dvd_menu_crawler.NAV_DOWN:
                self.idx = (self.idx + 1) % len(real_pos)

        def return_to_path(self, _nav_path: list[int]):
            self.idx = 0

    player = _PreviewsPlayer()

    def _fail_if_called(_img, _cands):
        player.ai_hl_calls += 1
        return None

    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=player,
        cur_nav_path=[dvd_menu_crawler.NAV_DOWN] * 3 + [dvd_menu_crawler.NAV_ACTIVATE],
        active_items=ai_items,
        wanted_indices=list(range(len(trailers))),
        layout="vertical",
        hl_idx=0,
        root_labels={"play movie", "languages", "scene selection", "special features"},
        identify_hl=_fail_if_called,
        all_screen_items=ai_items,
        use_still_diff=True,
    )
    assert player.ai_hl_calls == 0
    assert paths == {i: [dvd_menu_crawler.NAV_DOWN] * i for i in range(len(trailers))}


def test_return_to_path_waits_for_visual_submenu_transition_before_next_nav(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    main_img = Image.new("RGB", (64, 48), (15, 25, 45))
    sub_img = Image.new("RGB", (64, 48), (180, 140, 40))

    class _TransitionVlc:
        def __init__(self):
            self.poll = 0
            self.events: list[str] = []
            self.nav_ready = False

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_navigate(self, _mp, act):
            self.events.append(f"nav:{act}:ready={self.nav_ready}")

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    vlc_stub = _TransitionVlc()
    p = HeadlessDvdPlayer()
    p._vlc = vlc_stub
    p._mp = 456
    p.root_length_ms = 53366
    p.root_chapter = 1

    # After NAV_ACTIVATE, VLC flips ln to 400 immediately while tm=26242 and snapshot is still main_img
    # until poll 3 when submenu becomes visible and tm settles at 0.
    def _get_state():
        act_calls = sum(1 for e in vlc_stub.events if e.startswith(f"nav:{NAV_ACTIVATE}"))
        if act_calls == 0:
            return (0, 1, 53366, 25000)
        vlc_stub.poll += 1
        if vlc_stub.poll < 3:
            return (0, 1, 400, 26242)
        vlc_stub.nav_ready = True
        return (0, 1, 400, 0)

    p.get_state = _get_state  # type: ignore[method-assign]
    p.snapshot = lambda: sub_img if vlc_stub.nav_ready else main_img  # type: ignore[method-assign]

    p.return_to_path([NAV_DOWN, NAV_ACTIVATE, NAV_DOWN])
    assert vlc_stub.events == [
        f"nav:{NAV_DOWN}:ready=False",
        f"nav:{NAV_ACTIVATE}:ready=False",
        f"nav:{NAV_DOWN}:ready=True",
    ]


def test_horrible_bosses_static_menu_no_seek_and_horizontal_adjacent_boxes(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # 1. Static non-black menu (228133ms like Horrible Bosses) MUST NOT seek; animated menu MUST seek
    class _SeekSpyVlc:
        def __init__(self):
            self.seeks: list[int] = []

        def libvlc_media_player_set_time(self, _mp, ms):
            self.seeks.append(int(ms))

    static_img = Image.new("RGB", (720, 480), (20, 175, 220))
    vlc1 = _SeekSpyVlc()
    p_static = HeadlessDvdPlayer()
    p_static._vlc = vlc1
    p_static._mp = 1
    p_static.get_state = lambda: (0, 2, 228133, 0)  # type: ignore[method-assign]
    p_static.snapshot = lambda: static_img  # type: ignore[method-assign]
    p_static._skip_menu_intro_if_needed()
    assert vlc1.seeks == []

    vlc2 = _SeekSpyVlc()
    p_anim = HeadlessDvdPlayer()
    p_anim._vlc = vlc2
    p_anim._mp = 2
    anim_frames = iter([
        Image.new("RGB", (720, 480), (50, 70, 90)),
        Image.new("RGB", (720, 480), (50, 70, 90)),
        Image.new("RGB", (720, 480), (190, 200, 210)),
    ])
    p_anim.get_state = lambda: (0, 1, 53366, 0)  # type: ignore[method-assign]
    p_anim.snapshot = lambda: next(anim_frames, Image.new("RGB", (720, 480), (190, 200, 210)))  # type: ignore[method-assign]
    p_anim._skip_menu_intro_if_needed()
    assert vlc2.seeks == [24000]

    # 2. Adjacent blue highlight boxes 11px apart on white bottom bar must stay separated
    def _hb_frame(box: tuple[int, int, int, int] | None) -> Image.Image:
        img = Image.new("RGB", (720, 480), (255, 255, 255))
        if box is not None:
            draw = ImageDraw.Draw(img)
            draw.rectangle(box, outline=(20, 175, 235), width=4)
        return img

    b0 = (186, 382, 245, 429)  # PLAY MOVIE
    b1 = (254, 382, 347, 429)  # SCENE SELECTIONS
    b2 = (358, 382, 427, 429)  # DELETED SCENES (11px from b1)
    b3 = (436, 395, 533, 421)  # LANGUAGES

    kind_mv, new_b, old_b = dvd_menu_crawler._locate_new_highlight_box(_hb_frame(b1), _hb_frame(b2))
    assert kind_mv == "moved"
    assert new_b == b2
    assert old_b == b1

    # 3. Horizontal sweep with missing highlight on frame 0 (tm=0) wraps at b0 and resolves {0: [], 2: [RIGHT, RIGHT]}
    hb_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "is_persistent_nav": False, "x": 30, "y": 85},
        {"label": "SCENE SELECTIONS", "kind": "scenes_chapters", "is_persistent_nav": False, "x": 42, "y": 85},
        {"label": "DELETED SCENES", "kind": "deleted_scene", "is_persistent_nav": False, "x": 55, "y": 85},
        {"label": "LANGUAGES", "kind": "setup_audio", "is_persistent_nav": False, "x": 68, "y": 85},
    ]

    class _HBPlayer:
        def __init__(self):
            self.step = 0  # step 0 -> no blue box drawn yet (tm=0), steps 1..4 -> b1, b2, b3, b0
            self.frames = [None, b1, b2, b3, b0]
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 2, 228133, 0 if self.step == 0 else self.step * 400)

        def snapshot(self):
            return _hb_frame(self.frames[self.step])

        def navigate(self, action: int, settle_sec: float = 0.35):
            if action == dvd_menu_crawler.NAV_RIGHT:
                self.step = min(4, self.step + 1)

        def return_to_path(self, _nav_path: list[int]):
            self.step = 0

    hb_player = _HBPlayer()

    def _fail_hl(_img, _cands):
        hb_player.ai_hl_calls += 1
        return None

    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=hb_player,
        cur_nav_path=[],
        active_items=hb_items,
        wanted_indices=[0, 2],
        layout="horizontal",
        hl_idx=0,
        root_labels={"play movie", "scene selections", "deleted scenes", "languages"},
        identify_hl=_fail_hl,
        all_screen_items=hb_items,
        use_still_diff=True,
    )
    assert hb_player.ai_hl_calls == 0
    assert paths == {0: [], 2: [dvd_menu_crawler.NAV_RIGHT, dvd_menu_crawler.NAV_RIGHT]}


def test_ocr_prompt_grounding_and_highlighted_label_sync():
    captured: dict[str, object] = {}

    def _fake_ollama(**kwargs):
        captured.update(kwargs)
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "highlighted_label": "THE MAKING OF KART RACER",
            "items": [
                {"label": "JEFF GORDON'S GUIDE", "kind": "extra_clip", "is_persistent_nav": False, "x": 45, "y": 46},
                {"label": "THE MAKING OF KART RACER", "kind": "extra_clip", "is_persistent_nav": False, "x": 47, "y": 53},
            ],
        }

    ocr = [
        {"text": "JEFF GORDON'S GUIDE", "x": 45.0, "y": 46.3, "x0": 25.0, "y0": 45.0, "x1": 65.0, "y1": 47.5},
        {"text": "THE MAKING OF KART RACER", "x": 47.5, "y": 52.8, "x0": 28.0, "y0": 51.0, "x1": 67.0, "y1": 54.0},
    ]
    img = Image.new("RGB", (120, 80), (20, 20, 30))
    with patch.object(dvd_menu_crawler, "call_ollama_chat_json", side_effect=_fake_ollama):
        res = dvd_menu_crawler.analyze_menu_screen_with_ai(img, menu_path="SPECIAL FEATURES", ocr_lines=ocr)

    assert "OCR text lines detected" in str(captured["user_prompt"])
    assert "THE MAKING OF KART RACER" in str(captured["user_prompt"])
    assert "center=(47.5%, 52.8%)" in str(captured["user_prompt"])
    assert len(captured["images_b64"]) == 1  # type: ignore[arg-type]
    assert res["highlighted_index"] == 1
    assert res["highlighted_label"] == "THE MAKING OF KART RACER"

    if dvd_menu_crawler.sys.platform == "win32":
        from PIL import ImageDraw, ImageFont

        ocr_img = Image.new("RGB", (600, 200), (15, 20, 30))
        dr = ImageDraw.Draw(ocr_img)
        try:
            fnt = ImageFont.truetype("arial.ttf", 36)
        except OSError:
            fnt = ImageFont.load_default()
        dr.text((80, 40), "PLAY MOVIE", fill=(255, 255, 255), font=fnt)
        dr.text((80, 110), "SPECIAL FEATURES", fill=(255, 255, 255), font=fnt)
        detected = dvd_menu_crawler.ocr_menu_screen(ocr_img)
        joined = " ".join(r["text"].upper() for r in detected)
        assert len(detected) >= 2
        assert "PLAY" in joined and "SPECIAL" in joined


def test_crawl_dvd_menus_depth_first_order_and_chapter_disclaimer_guards():
    # Main Menu -> [Submenu A, Video B, Scenes (mislabeled extras_menu), Disclaimer];
    # Submenu A -> [Video A1, Video A2]. DFS must record A1, A2 BEFORE Video B!
    colors = {
        "root": (20, 30, 40),
        "sub_a": (120, 40, 40),
        "scenes": (40, 120, 40),
        "vid_a1": (200, 100, 50),
        "vid_a2": (50, 100, 200),
        "vid_b": (100, 200, 50),
    }

    class _DfsPlayer:
        def __init__(self):
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 500
            self.return_calls: list[list[int]] = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    if self.cursor == 0:
                        self.screen, self.cursor, self.t, self.ln = "sub_a", 0, 0, 500
                    elif self.cursor == 1:
                        self.screen, self.t, self.ln = "vid_b", 3, 90000
                    elif self.cursor == 2:
                        self.screen, self.cursor, self.t, self.ln = "scenes", 0, 0, 500
                elif self.screen == "sub_a":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "vid_a1", 1, 60000
                    elif self.cursor == 1:
                        self.screen, self.t, self.ln = "vid_a2", 2, 120000

        def return_to_path(self, nav_path: list[int]):
            self.return_calls.append(list(nav_path))
            self.screen, self.cursor, self.t, self.ln = "root", 0, 0, 500
            for act in nav_path:
                self.navigate(act)

    def _fake_ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Submenu A", "kind": "submenu_extras", "x": 50, "y": 30},
                    {"label": "Video B", "kind": "extra_clip", "x": 50, "y": 50},
                    {"label": "Mislabeled Chapters", "kind": "submenu_extras", "x": 50, "y": 70},
                    {"label": "SPECIAL FEATURES CONTAIN UNRATED MATERIAL", "kind": "other", "x": 50, "y": 85},
                ],
            }
        if mpath == "Submenu A":
            return {
                "menu_type": "extras_menu",
                "menu_title": "Submenu A",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Video A1", "kind": "extra_clip", "x": 50, "y": 35},
                    {"label": "Video A2", "kind": "extra_clip", "x": 50, "y": 60},
                ],
            }
        # Deliberately mislabel chapter-range screen as extras_menu to test deterministic guard
        return {
            "menu_type": "extras_menu",
            "menu_title": "Mislabeled Chapters",
            "layout": "grid",
            "highlighted_index": 0,
            "items": [
                {"label": "1. Intro", "kind": "extra_clip", "x": 30, "y": 30},
                {"label": "1-4", "kind": "other", "x": 30, "y": 80},
                {"label": "5-8", "kind": "other", "x": 45, "y": 80},
                {"label": "9-12", "kind": "other", "x": 60, "y": 80},
            ],
        }

    p_inst = _DfsPlayer()
    entries, _screens = crawl_dvd_menus("H:\\", player_factory=lambda: p_inst, ai_analyzer=_fake_ai)
    assert [e.label for e in entries] == ["Video A1", "Video A2", "Video B"]
    # Descending into Submenu A (already standing on it) should NOT redundantly call return_to_path([ACTIVATE])
    assert p_inst.return_calls == [[NAV_ACTIVATE], [], []]
    assert dvd_menu_crawler.normalize_extra_folder(
        "extra_clip", "Virginia's Run", None, menu_path="SPECIAL FEATURES > OTHER GREAT MGM RELEASES > Virginia's Run"
    ) == "Trailers"


def test_kart_racer_speck_shadow_and_low_root_special_features(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # 1. Large orange banner must beat a tiny slightly brighter speck, and overlapping dark shadow must NOT be old_box
    before = Image.new("RGB", (720, 480), (40, 35, 30))
    after = before.copy()
    d = ImageDraw.Draw(after)
    d.rectangle((200, 100, 204, 103), fill=(255, 255, 0))  # tiny 20-px bright speck
    d.rectangle((147, 335, 392, 399), fill=(230, 140, 20))  # large orange highlight banner
    d.rectangle((152, 340, 385, 350), fill=(5, 5, 5))  # overlapping dark shadow inside same banner
    kind, nb, ob = dvd_menu_crawler._locate_new_highlight_box(before, after)
    assert kind == "moved"
    assert nb == (147, 335, 392, 399)
    assert ob is None

    # 2. Root menu (cur_nav_path=[]) with SPECIAL FEATURES cursor at y=85.3% and missing initial highlight
    def _flag_frame(box: tuple[int, int, int, int] | None) -> Image.Image:
        img = Image.new("RGB", (720, 480), (30, 15, 10))
        if box is not None:
            ImageDraw.Draw(img).rectangle(box, fill=(240, 230, 180))
        return img

    f_play = (147, 183, 207, 227)  # y=42.7%
    f_scenes = (169, 267, 227, 317)  # y=60.8%
    f_sf = (208, 380, 259, 439)  # y=85.3% (> 80%!)

    class _KrRootPlayer:
        def __init__(self):
            self.step = 0
            self.frames = [None, f_scenes, f_sf, f_play]

        def get_state(self):
            return (0, 2, 500, 0)

        def snapshot(self):
            return _flag_frame(self.frames[self.step])

        def navigate(self, action: int, settle_sec: float = 0.35):
            if action == NAV_DOWN:
                self.step = min(3, self.step + 1)

        def return_to_path(self, _nav_path: list[int]):
            self.step = 0

    kr_items = [
        {"label": "PLAY", "kind": "play_main", "is_persistent_nav": False, "x": 36, "y": 42},
        {"label": "SCENES", "kind": "scenes_chapters", "is_persistent_nav": False, "x": 41, "y": 60},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "is_persistent_nav": False, "x": 50, "y": 80},
    ]
    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=_KrRootPlayer(),
        cur_nav_path=[],
        active_items=kr_items,
        wanted_indices=[0, 2],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "scenes", "special features"},
        identify_hl=lambda _i, _c: None,
        all_screen_items=kr_items,
        use_still_diff=True,
    )
    assert paths == {0: [], 2: [NAV_DOWN, NAV_DOWN]}

    # 3. Missed striped first button recovery: 5 real stops vs 4 AI items -> recovers Jeff Gordon's Guide at []
    sf_boxes = [
        (181, 200, 560, 236),  # y=45.4% Jeff Gordon (missed by full-screen AI)
        (173, 240, 423, 270),  # y=53.1% The Making of Kart Racer
        (166, 274, 505, 304),  # y=60.2% Revisiting Racer
        (156, 306, 337, 336),  # y=66.9% Theatrical Trailer
        (147, 338, 392, 368),  # y=73.5% Other Great MGM Releases
        (157, 405, 283, 429),  # y=86.9% persistent PLAY MOVIE bottom bar
    ]

    class _KrSfPlayer:
        def __init__(self):
            self.idx = 0

        def get_state(self):
            return (0, 2, 500, 0)

        def snapshot(self):
            return _flag_frame(sf_boxes[self.idx])

        def navigate(self, action: int, settle_sec: float = 0.35):
            if action == NAV_DOWN:
                self.idx = (self.idx + 1) % len(sf_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.idx = 0

    sf_ai_items = [
        {"label": "THE MAKING OF KART RACER", "kind": "extra_clip", "is_persistent_nav": False, "x": 41, "y": 53},
        {"label": "REVISITING RACER: WITH WILL ROTHHAAR", "kind": "extra_clip", "is_persistent_nav": False, "x": 45, "y": 60},
        {"label": "THEATRICAL TRAILER", "kind": "trailer", "is_persistent_nav": False, "x": 31, "y": 67},
        {"label": "OTHER GREAT MGM RELEASES", "kind": "submenu_extras", "is_persistent_nav": False, "x": 34, "y": 73},
    ]
    sf_raw_items = [
        *sf_ai_items,
        {"label": "PLAY MOVIE", "kind": "play_main", "is_persistent_nav": True, "x": 27, "y": 87},
    ]
    recovered: list[dict] = []
    reader_calls: list[tuple[int, int, int, int]] = []

    def _fake_reader(_img, box, _existing):
        reader_calls.append(box)
        return ("JEFF GORDON'S ULTIMATE GUIDE TO KART RACING", "extra_clip")

    sf_paths = dvd_menu_crawler._discover_screen_button_paths(
        player=_KrSfPlayer(),
        cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
        active_items=sf_ai_items,
        wanted_indices=[0, 1, 2, 3],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "scenes", "special features"},
        identify_hl=lambda _i, _c: None,
        all_screen_items=sf_raw_items,
        use_still_diff=True,
        read_missed_stop=_fake_reader,
        recovered_items=recovered,
    )
    assert sf_paths == {0: [NAV_DOWN], 1: [NAV_DOWN] * 2, 2: [NAV_DOWN] * 3, 3: [NAV_DOWN] * 4}
    assert len(reader_calls) == 1
    assert len(recovered) == 1
    assert recovered[0]["label"] == "JEFF GORDON'S ULTIMATE GUIDE TO KART RACING"
    assert recovered[0]["moves"] == []


def test_language_gate_and_fastplay_detectors():
    from mkvautomation.dvd_menu_crawler import (
        _SKIP_LABEL_RE,
        find_fastplay_main_menu_index,
        find_language_gate_english_index,
    )

    gate_items = [
        {"label": "English Descriptive Audio"},
        {"label": "English"},
        {"label": "Español"},
    ]
    assert find_language_gate_english_index(gate_items, menu_type="setup_audio") == 1
    assert find_language_gate_english_index(gate_items, menu_type="main_menu") == 1

    # Single plain English item under setup_audio counts; real main menu or mixed setup does not
    assert find_language_gate_english_index([{"label": "English"}], menu_type="setup_audio") == 0
    assert (
        find_language_gate_english_index(
            [{"label": "Play"}, {"label": "Bonus Features"}, {"label": "Set Up"}],
            menu_type="main_menu",
        )
        is None
    )
    assert (
        find_language_gate_english_index(
            [{"label": "English"}, {"label": "Subtitles"}, {"label": "Main Menu"}],
            menu_type="setup_audio",
        )
        is None
    )

    assert find_fastplay_main_menu_index([{"label": "FastPlay"}, {"label": "Main Menu"}]) == 1
    assert find_fastplay_main_menu_index([{"label": "Play"}, {"label": "Bonus Features"}]) is None
    assert _SKIP_LABEL_RE.match("Disney's FastPlay") is not None
    assert _SKIP_LABEL_RE.match("FastPlay") is not None
    assert _SKIP_LABEL_RE.match("Fast Play") is not None


def test_crawl_dvd_menus_language_gate_direct_to_movie():
    colors = {
        "gate": (20, 40, 80),
        "movie": (180, 120, 60),
    }

    class _LangDirectPlayer:
        def __init__(self):
            self.screen = "gate"
            self.cursor = 0
            self.t = 0
            self.ln = 13066
            self.activated: list[int] = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor = min(2, self.cursor + 1)
            elif action == NAV_UP:
                self.cursor = max(0, self.cursor - 1)
            elif action == NAV_ACTIVATE:
                self.activated.append(self.cursor)
                if self.screen == "gate" and self.cursor == 0:
                    self.screen, self.t, self.ln = "movie", 1, 6482000

        def return_to_path(self, _nav_path: list[int]):
            # No traditional main menu: returning stays in movie playback
            self.screen, self.t, self.ln = "movie", 1, 6482000

    def _ai(_img: Image.Image, _mpath: str):
        return {
            "menu_type": "setup_audio",
            "menu_title": "Select Language",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "English", "kind": "setup_audio", "x": 65, "y": 40},
                {"label": "English Descriptive Audio", "kind": "setup_audio", "x": 65, "y": 48},
                {"label": "Español", "kind": "setup_audio", "x": 65, "y": 56},
            ],
        }

    p = _LangDirectPlayer()
    entries, _screens = crawl_dvd_menus("H:\\", player_factory=lambda: p, ai_analyzer=_ai)
    assert p.activated == [0]  # only selected English; skipped Descriptive Audio & Español
    assert len(entries) == 1
    assert entries[0].label == "Play Movie"
    assert entries[0].kind == "play_main"
    assert entries[0].vlc_title == 1
    assert entries[0].duration_sec == 6482.0

    titles = [
        DiscTitle(title_id=2, duration_sec=6482, vts_number=2, output_filename="A3_t02.mkv", role_guess="main_feature"),
        DiscTitle(title_id=4, duration_sec=299, vts_number=3, output_filename="A1_t04.mkv", role_guess="extra"),
    ]
    map_menu_entries_to_disc_titles(entries, titles)
    assert entries[0].matched_makemkv_title_id == 2
    assert titles[0].menu_label == "Play Movie"


def test_crawl_dvd_menus_language_gate_to_fastplay_to_main_menu():
    colors = {
        "gate": (20, 40, 80),
        "fastplay": (10, 20, 140),
        "main": (30, 100, 40),
        "bonus": (140, 60, 40),
        "movie": (180, 120, 60),
        "scoretopia": (60, 180, 120),
    }

    class _ZootopiaLikePlayer:
        def __init__(self):
            self.screen = "gate"
            self.cursor = 0
            self.t = 0
            self.ln = 13066

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action in (NAV_DOWN, NAV_RIGHT):
                self.cursor += 1
            elif action in (NAV_UP, NAV_LEFT):
                self.cursor = max(0, self.cursor - 1)
            elif action == NAV_ACTIVATE:
                if self.screen == "gate":
                    assert self.cursor == 0, f"expected English, got cursor={self.cursor}"
                    self.screen, self.cursor, self.t, self.ln = "fastplay", 0, 0, 16533
                elif self.screen == "fastplay":
                    assert self.cursor == 1, f"expected Main Menu, got cursor={self.cursor}"
                    self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 58566
                elif self.screen == "main":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "movie", 2, 6482000
                    elif self.cursor == 1:
                        self.screen, self.cursor, self.t, self.ln = "bonus", 0, 0, 32500
                elif self.screen == "bonus":
                    self.screen, self.t, self.ln = "scoretopia", 3, 299000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "gate", 0, 0, 13066
            for act in nav_path:
                self.navigate(act)

    def _ai(img: Image.Image, _mpath: str):
        px = img.getpixel((0, 0))
        if px == colors["gate"]:
            return {
                "menu_type": "setup_audio",
                "menu_title": "Language",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "English", "kind": "setup_audio", "x": 65, "y": 40},
                    {"label": "English Descriptive Audio", "kind": "setup_audio", "x": 65, "y": 48},
                    {"label": "Español", "kind": "setup_audio", "x": 65, "y": 56},
                ],
            }
        if px == colors["fastplay"]:
            return {
                "menu_type": "other",
                "menu_title": "Disney's FastPlay",
                "layout": "horizontal",
                "highlighted_index": 0,
                "items": [
                    {"label": "FastPlay", "kind": "other", "x": 28, "y": 84},
                    {"label": "Main Menu", "kind": "back_or_nav", "x": 72, "y": 84},
                ],
            }
        if px == colors["main"]:
            return {
                "menu_type": "main_menu",
                "menu_title": "Zootopia",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play", "kind": "play_main", "x": 70, "y": 25},
                    {"label": "Bonus Features", "kind": "submenu_extras", "x": 70, "y": 38},
                    {"label": "Disney's FastPlay", "kind": "other", "x": 70, "y": 72},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "Bonus Features",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Scoretopia", "kind": "extra_clip", "x": 62, "y": 50},
                {"label": "Main Menu", "kind": "back_or_nav", "x": 62, "y": 75},
            ],
        }

    entries, _ = crawl_dvd_menus("H:\\", player_factory=_ZootopiaLikePlayer, ai_analyzer=_ai)
    assert [e.label for e in entries] == ["Play", "Scoretopia"]
    assert entries[0].kind == "play_main"
    assert entries[1].suggested_folder == "Featurettes"


def test_crawl_dvd_menus_direct_to_movie_without_any_menu():
    class _DirectMoviePlayer:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (1, 1, 6482000, 1200)

        def snapshot(self):
            return Image.new("RGB", (64, 48), (120, 90, 60))

        def navigate(self, action: int, settle_sec: float = 0.0):
            pass

        def return_to_path(self, _nav_path: list[int]):
            pass

    entries, screens = crawl_dvd_menus(
        "H:\\",
        player_factory=_DirectMoviePlayer,
        ai_analyzer=lambda _i, _p: (_ for _ in ()).throw(AssertionError("AI should not be called with no menu")),
    )
    assert len(entries) == 1
    assert entries[0].label == "Play Movie"
    assert entries[0].kind == "play_main"
    assert entries[0].vlc_title == 1
    assert entries[0].duration_sec == 6482.0
    assert screens[0]["is_video"] is True


def test_panel_roi_still_diff_on_animated_background_menu(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    bg_colors = [(40, 80, 140), (140, 90, 40), (60, 130, 80), (120, 60, 110)]
    item_ys_px = [125, 163, 216, 259, 293]  # 26%, 34%, 45%, 54%, 61% of 480

    class _AnimatedSignPlayer:
        def __init__(self):
            self.idx = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 58566, self.tick * 1000)

        def snapshot(self):
            self.tick += 1
            bg = bg_colors[self.tick % len(bg_colors)]
            im = Image.new("RGB", (720, 480), bg)
            dr = ImageDraw.Draw(im)
            # Static green station sign on the right (x=446..568, y=96..360)
            dr.rectangle((446, 96, 568, 360), fill=(52, 82, 58))
            hy = item_ys_px[self.idx]
            dr.rectangle((532, hy - 7, 545, hy + 7), fill=(255, 255, 255))
            return im

        def navigate(self, action: int, settle_sec: float = 0.35):
            if action == NAV_DOWN:
                self.idx = (self.idx + 1) % len(item_ys_px)

        def return_to_path(self, _nav_path: list[int]):
            self.idx = 0

    items = [
        {"label": "Play", "kind": "play_main", "x": 70, "y": 26},
        {"label": "Bonus Features", "kind": "submenu_extras", "x": 70, "y": 34},
        {"label": "Scene Selection", "kind": "scenes_chapters", "x": 70, "y": 45},
        {"label": "Set Up", "kind": "setup_audio", "x": 70, "y": 54},
        {"label": "Sneak Peeks", "kind": "submenu_extras", "x": 70, "y": 61},
    ]
    ocr = [
        {"text": "Play", "x": 70, "y": 26, "x0": 67, "y0": 24, "x1": 73, "y1": 28},
        {"text": "Bonus", "x": 70, "y": 32, "x0": 66, "y0": 30, "x1": 74, "y1": 34},
        {"text": "Features", "x": 70, "y": 36, "x0": 65, "y0": 34, "x1": 75, "y1": 38},
        {"text": "Scene", "x": 70, "y": 43, "x0": 66, "y0": 41, "x1": 74, "y1": 45},
        {"text": "Selection", "x": 70, "y": 47, "x0": 65, "y0": 45, "x1": 75, "y1": 49},
        {"text": "Set Up", "x": 70, "y": 54, "x0": 66, "y0": 52, "x1": 74, "y1": 56},
        {"text": "Sneak Peeks", "x": 70, "y": 61, "x0": 64, "y0": 59, "x1": 76, "y1": 63},
    ]

    ai_calls = 0

    def _fail_hl(_img: Image.Image, _cands: list[str]) -> str | None:
        nonlocal ai_calls
        ai_calls += 1
        raise AssertionError("Should detect highlights via static panel ROI without AI calls")

    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=_AnimatedSignPlayer(),
        cur_nav_path=[],
        active_items=items,
        wanted_indices=[0, 1, 4],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "bonus features", "scene selection", "set up", "sneak peeks"},
        identify_hl=_fail_hl,
        all_screen_items=items,
        use_still_diff=True,
        ocr_lines=ocr,
    )
    assert ai_calls == 0
    assert paths == {0: [], 1: [NAV_DOWN], 4: [NAV_DOWN] * 4}


def test_crawl_uses_live_reentry_length_for_subsequent_menu_items():
    colors = {
        "main": (30, 100, 40),
        "bonus": (140, 60, 40),
        "movie": (180, 120, 60),
        "scoretopia": (60, 180, 120),
    }

    class _ShorterReentryPlayer:
        def __init__(self):
            self.screen = "main"
            self.cursor = 0
            self.t = 0
            self.ln = 58566
            self.returned = False
            self.seen_prev_lens: list[int] = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "main":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "movie", 1, 6482000
                    elif self.cursor == 1:
                        self.screen, self.cursor, self.t, self.ln = "bonus", 0, 0, 32500
                elif self.screen == "bonus":
                    self.screen, self.t, self.ln = "scoretopia", 3, 300000

        def wait_after_activate(self, prev_len: int, _prev_sig: str, expect_long_video: bool = False):
            self.seen_prev_lens.append(prev_len)
            self.navigate(NAV_ACTIVATE)
            img = self.snapshot()
            outcome = "video" if self.t >= 1 else "submenu"
            return (outcome, self.get_state(), img)

        def return_to_path(self, nav_path: list[int]):
            self.returned = True
            # Shorter animated loop length on re-entry (like Zootopia: 58566 -> 52733)
            self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 52733
            for act in nav_path:
                self.navigate(act)

    def _ai(img: Image.Image, _mpath: str):
        if img.getpixel((0, 0)) == colors["main"]:
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play", "kind": "play_main", "x": 70, "y": 26},
                    {"label": "Bonus Features", "kind": "submenu_extras", "x": 70, "y": 34},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "Bonus Features",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Scoretopia", "kind": "extra_clip", "x": 62, "y": 50},
            ],
        }

    player = _ShorterReentryPlayer()
    entries, _ = crawl_dvd_menus("H:\\", player_factory=lambda: player, ai_analyzer=_ai)
    assert player.returned is True
    assert player.seen_prev_lens[:2] == [58566, 52733]
    assert [e.label for e in entries] == ["Play", "Scoretopia"]


def test_return_to_path_resets_frozen_decoder_after_video(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    p = HeadlessDvdPlayer()
    p._mp = 999
    p.root_length_ms = 58566
    p.root_chapter = 1
    p._frame_count = 10
    p._last_frame = bytes([20, 40, 80, 255]) * (p.WIDTH * p.HEIGHT)
    state_holder = {"t": 1, "c": 0, "ln": 6506300, "tm": 8982}

    class _FrozenVlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            if t == 0:
                state_holder.update({"t": 0, "c": 1, "ln": 52733})

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1
            p._frame_count = 15
            p._last_frame = bytes([60, 140, 90, 255]) * (p.WIDTH * p.HEIGHT)

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    vlc_stub = _FrozenVlc()
    p._vlc = vlc_stub
    p.get_state = lambda: (state_holder["t"], state_holder["c"], state_holder["ln"], state_holder["tm"])  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p.return_to_path([])
    assert vlc_stub.stopped == 1
    assert vlc_stub.played == 1


def test_compute_menu_panel_roi_unions_ocr_missed_items():
    all_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 50, "y": 58},
        {"label": "LANGUAGE SELECTION", "kind": "setup_audio", "x": 56, "y": 68},
        {"label": "SCENE SELECTION", "kind": "scenes_chapters", "x": 51, "y": 80},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 50, "y": 86},
    ]
    all_coords = [(50.0, 58.0), (56.0, 68.0), (51.0, 80.0), (50.0, 86.0)]
    # Simulate OCR missing PLAY MOVIE at y=58%
    ocr_lines = [
        {"text": "LANGUAGE SELECTION", "x": 56.0, "y": 68.0, "x0": 25.0, "y0": 65.0, "x1": 80.0, "y1": 72.0},
        {"text": "SCENE SELECTION", "x": 51.0, "y": 80.0, "x0": 25.0, "y0": 77.0, "x1": 78.0, "y1": 83.0},
        {"text": "SPECIAL FEATURES", "x": 50.0, "y": 86.0, "x0": 25.0, "y0": 84.0, "x1": 78.0, "y1": 90.0},
    ]
    roi = dvd_menu_crawler._compute_menu_panel_roi((720, 480), all_items, all_coords, ocr_lines)
    assert roi is not None
    rx0, ry0, rx1, ry1 = roi
    # Must include PLAY MOVIE around y=58% (with padding ry0 <= 55% of 480)
    assert ry0 <= int(0.55 * 480)
    assert ry1 >= int(0.88 * 480)


def test_locate_new_highlight_box_allows_large_buttons_inside_static_roi():
    from PIL import ImageDraw

    # Tight ROI (144, 240, 576, 440) -> 432x200 = 86,400 px
    # Real Simpsons dark purple (120, 46, 115) vs black (20, 20, 20) on light gray (170, 175, 195)
    before = Image.new("RGB", (720, 480), (170, 175, 195))
    after = before.copy()
    d1, d2 = ImageDraw.Draw(before), ImageDraw.Draw(after)
    d1.rectangle((180, 260, 540, 298), fill=(120, 46, 115))  # row 1 active purple
    d1.rectangle((180, 320, 540, 358), fill=(20, 20, 20))     # row 2 inactive black
    d2.rectangle((180, 260, 540, 298), fill=(20, 20, 20))     # row 1 inactive black
    d2.rectangle((180, 320, 540, 358), fill=(120, 46, 115))   # row 2 active purple

    roi = (144, 240, 576, 440)
    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(before, after, roi=roi)
    assert status == "moved"
    assert new_box is not None and old_box is not None
    assert new_box[1] >= 315 and new_box[3] <= 365
    assert old_box[1] >= 255 and old_box[3] <= 305


def test_locate_new_highlight_box_dark_underline_on_light_background():
    from PIL import ImageDraw

    # Light blue-gray sky with dark red underline moving downward (Deleted Scenes style)
    before = Image.new("RGB", (720, 480), (140, 150, 175))
    after = before.copy()
    ImageDraw.Draw(before).rectangle((328, 112, 394, 118), fill=(140, 20, 30))
    ImageDraw.Draw(after).rectangle((345, 155, 375, 159), fill=(140, 20, 30))

    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(before, after)
    assert status == "moved"
    assert new_box is not None and old_box is not None
    assert 150 <= new_box[1] <= 160
    assert 110 <= old_box[1] <= 120


def test_skip_label_re_skips_resume_film():
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Resume Film")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Resume Movie")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Resume Feature")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Resume")
    assert not dvd_menu_crawler._SKIP_LABEL_RE.match("Deleted Scenes")


def test_discover_screen_button_paths_probes_past_unlisted_toggles_and_duplicate_labels():
    # Subcase A: animated menu starting on unlisted Commentary Off, then Directors Commentary Off,
    # then Deleted Scenes, Special Stuff, A Lot of Trailers
    items_a = [
        {"label": "Deleted Scenes", "kind": "submenu_extras", "x": 50, "y": 56},
        {"label": "Special Stuff", "kind": "submenu_extras", "x": 50, "y": 71},
        {"label": "A Lot of Trailers", "kind": "submenu_extras", "x": 50, "y": 86},
    ]
    stops_a = [None, None, "Deleted Scenes", "Special Stuff", "A Lot of Trailers"]

    class _ProbePlayer:
        def __init__(self, stops):
            self.stops = stops
            self.pos = 0

        def get_state(self):
            return (0, 1, 34633, 6000)

        def snapshot(self):
            return Image.new("RGB", (64, 48), (self.pos * 30 % 255, 50, 80))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = min(len(self.stops) - 1, self.pos + 1)
            elif action == dvd_menu_crawler.NAV_UP:
                self.pos = max(0, self.pos - 1)

        def return_to_path(self, nav_path: list[int]):
            self.pos = 0
            for a in nav_path:
                self.navigate(a)

    pa = _ProbePlayer(stops_a)
    paths_a = dvd_menu_crawler._discover_screen_button_paths(
        player=pa,
        cur_nav_path=[NAV_DOWN] * 3 + [NAV_ACTIVATE],
        active_items=items_a,
        wanted_indices=[0, 1, 2],
        layout="vertical",
        hl_idx=0,
        root_labels={"play movie", "special features"},
        identify_hl=lambda _img, _cands: stops_a[pa.pos],
        all_screen_items=items_a,
        use_still_diff=False,
    )
    assert paths_a == {
        0: [NAV_DOWN, NAV_DOWN],
        1: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }

    # Subcase B: duplicate "Off" labels above "Deleted Scenes"
    items_b = [
        {"label": "Off", "kind": "other", "x": 50, "y": 26},
        {"label": "Off", "kind": "other", "x": 50, "y": 41},
        {"label": "Deleted Scenes", "kind": "submenu_extras", "x": 50, "y": 56},
    ]
    stops_b = ["Off", "Off", "Deleted Scenes"]
    pb = _ProbePlayer(stops_b)
    paths_b = dvd_menu_crawler._discover_screen_button_paths(
        player=pb,
        cur_nav_path=[NAV_DOWN] * 3 + [NAV_ACTIVATE],
        active_items=items_b,
        wanted_indices=[2],
        layout="vertical",
        hl_idx=0,
        root_labels={"play movie", "special features"},
        identify_hl=lambda _img, _cands: stops_b[pb.pos],
        all_screen_items=items_b,
        use_still_diff=False,
    )
    assert paths_b == {2: [NAV_DOWN, NAV_DOWN]}


def test_crawl_screen_does_not_misrecord_special_features_blur_as_video(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    root_img = Image.new("RGB", (64, 48), (10, 20, 30))
    blur_img = Image.new("RGB", (64, 48), (90, 90, 95))

    class _BlurSubmenuPlayer:
        def __init__(self):
            self.screen = "root"
            self.tm = 1000

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            self.tm += 500
            if self.screen == "root":
                return (0, 1, 52000, self.tm)
            return (0, 1, 34633, self.tm)

        def snapshot(self):
            return root_img if self.screen == "root" else blur_img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_ACTIVATE:
                self.screen = "sf"

        def return_to_path(self, nav_path: list[int]):
            self.screen = "sf" if nav_path else "root"

    def _ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 50, "y": 86},
                ],
            }
        return {
            "menu_type": "other",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [],
        }

    entries, _screens = crawl_dvd_menus("H:\\", player_factory=_BlurSubmenuPlayer, ai_analyzer=_ai)
    assert entries == []


def test_crawl_recovers_play_movie_from_menu_title_and_guards_bare_number_scenes():
    colors = {
        "root": (20, 30, 50),
        "movie": (180, 140, 80),
        "scenes": (80, 90, 120),
    }

    class _SimpsonsTitlePlayer:
        def __init__(self):
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 52000

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "movie", 1, 5203300
                    else:
                        self.screen, self.cursor, self.t, self.ln = "scenes", 0, 0, 12000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "root", 0, 0, 52000
            for a in nav_path:
                self.navigate(a)

    def _ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            # AI put PLAY MOVIE in menu_title and omitted it from items!
            return {
                "menu_type": "main_menu",
                "menu_title": "PLAY MOVIE",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "LANGUAGE SELECTION", "kind": "setup_audio", "x": 56, "y": 68},
                    {"label": "SCENE SELECTION", "kind": "scenes_chapters", "x": 51, "y": 80},
                    {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 50, "y": 86},
                ],
            }
        # Kent Brockman scene selection misclassified as extras_menu with bare integer labels
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "grid",
            "highlighted_index": 0,
            "items": [
                {"label": "1", "kind": "submenu_extras", "x": 55, "y": 25},
                {"label": "2", "kind": "submenu_extras", "x": 75, "y": 25},
                {"label": "3", "kind": "submenu_extras", "x": 55, "y": 55},
                {"label": "4", "kind": "submenu_extras", "x": 75, "y": 55},
            ],
        }

    entries, screens = crawl_dvd_menus("H:\\", player_factory=_SimpsonsTitlePlayer, ai_analyzer=_ai)
    assert [e.label for e in entries] == ["PLAY MOVIE"]
    assert entries[0].kind == "play_main"
    assert entries[0].vlc_title == 1
    assert any(s.get("menu_type") == "scenes_chapters" for s in screens)


def test_still_sweep_closest_y_alignment_when_ai_omits_top_button(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    # 4 physical rows: PLAY MOVIE (58%), LANGUAGE SELECTION (68%), SCENE SELECTION (80%), SPECIAL FEATURES (86%)
    row_ys = [278, 326, 384, 413]  # 58%, 68%, 80%, 86% of 480

    def _frame(active_row: int) -> Image.Image:
        img = Image.new("RGB", (720, 480), (190, 200, 210))
        dr = ImageDraw.Draw(img)
        for ri, cy in enumerate(row_ys):
            color = (150, 30, 200) if ri == active_row else (20, 20, 20)
            dr.rectangle((220, cy - 10, 500, cy + 10), fill=color)
        return img

    class _SimpsonsMainPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 52000, 1000)

        def snapshot(self):
            return _frame(self.pos)

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(row_ys)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    all_items = [
        {"label": "LANGUAGE SELECTION", "kind": "setup_audio", "x": 50, "y": 68},
        {"label": "SCENE SELECTION", "kind": "scenes_chapters", "x": 50, "y": 80},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 50, "y": 86},
    ]
    active_items = [all_items[2]]  # only SPECIAL FEATURES is wanted
    recovered: list[dict] = []
    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=_SimpsonsMainPlayer(),
        cur_nav_path=[],
        active_items=active_items,
        wanted_indices=[0],
        layout="vertical",
        hl_idx=0,
        root_labels={"language selection", "scene selection", "special features"},
        identify_hl=lambda _img, _cands: None,
        all_screen_items=all_items,
        use_still_diff=True,
        read_missed_stop=lambda _img, _box, _existing: ("PLAY MOVIE", "play_main"),
        recovered_items=recovered,
    )
    assert paths == {0: [NAV_DOWN, NAV_DOWN, NAV_DOWN]}
    assert len(recovered) == 1
    assert recovered[0]["label"] == "PLAY MOVIE"
    assert recovered[0]["kind"] == "play_main"
    assert recovered[0]["moves"] == []


def test_detect_appearing_spu_underline_on_animated_background():
    from PIL import ImageDraw

    before = Image.new("RGB", (720, 480), (45, 50, 65))
    after = Image.new("RGB", (720, 480), (45, 50, 65))
    # Moving background blob in the middle-left (simulates Homer's motorcycle)
    ImageDraw.Draw(before).ellipse((150, 200, 220, 280), fill=(180, 170, 90))
    ImageDraw.Draw(after).ellipse((190, 210, 260, 290), fill=(180, 170, 90))
    # Appearing crisp orange horizontal underline under Deleted Scenes
    ImageDraw.Draw(after).rectangle((314, 327, 404, 331), fill=(225, 120, 3))

    ubox = dvd_menu_crawler._detect_appearing_spu_underline(before, after)
    assert ubox is not None
    x0, y0, x1, y1 = ubox
    assert 310 <= x0 <= 320 and 400 <= x1 <= 410
    assert 324 <= (y0 + y1) // 2 <= 334


def test_discover_screen_button_paths_animated_underline_sweep_maps_simpsons_sf(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    # 5 stops matching Simpsons SPECIAL FEATURES (wrapping at DOWN*5):
    # (x0, x1, y)
    ul_stops = [
        (378, 397, 183),  # Commentary Off (y=38.1%, narrow)
        (378, 397, 294),  # Directors Commentary Off (y=61.2%, narrow)
        (314, 425, 329),  # Deleted Scenes (y=68.5%, wide)
        (336, 416, 367),  # Special Stuff (y=76.5%, wide)
        (324, 429, 404),  # A Lot of Trailers (y=84.2%, wide)
    ]

    class _AnimSfPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 34633, 6200 + self.tick * 250)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (45, 50, 65))
            dr = ImageDraw.Draw(img)
            # Animated motorcycle globe blob so _detect_still_or_panel_roi returns still_mode=False
            bx = 260 + (self.tick * 17) % 120
            dr.rectangle((bx, 180, bx + 45, 240), fill=(210, 200, 120))
            x0, x1, y = ul_stops[self.pos]
            dr.rectangle((x0, y - 2, x1, y + 2), fill=(225, 120, 3))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(ul_stops)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    sf_items = [
        {"label": "Resume Film", "kind": "play_main", "x": 24, "y": 11},
        {"label": "Commentary", "kind": "commentary", "x": 50, "y": 11},
        {"label": "On", "kind": "setup_audio", "x": 47, "y": 26},
        {"label": "Off", "kind": "setup_audio", "x": 53, "y": 26},
        {"label": "Directors Commentary", "kind": "commentary", "x": 50, "y": 36},
        {"label": "On", "kind": "setup_audio", "x": 47, "y": 49},
        {"label": "Off", "kind": "setup_audio", "x": 53, "y": 49},
        {"label": "Deleted Scenes", "kind": "submenu_deleted_scenes", "x": 50, "y": 59},
        {"label": "Special Stuff", "kind": "other", "x": 50, "y": 71},
        {"label": "A Lot of Trailers", "kind": "trailer", "x": 50, "y": 85},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 74, "y": 11},
    ]
    p_sf = _AnimSfPlayer()

    def _fail_hl(_img, _cands):
        p_sf.ai_hl_calls += 1
        return None

    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=p_sf,
        cur_nav_path=[NAV_DOWN] * 3 + [NAV_ACTIVATE],
        active_items=sf_items,
        wanted_indices=[7, 8, 9],
        layout="vertical",
        hl_idx=0,
        root_labels={"play movie", "special features"},
        identify_hl=_fail_hl,
        all_screen_items=sf_items,
        use_still_diff=True,
    )
    assert p_sf.ai_hl_calls == 0
    assert paths == {
        7: [NAV_DOWN, NAV_DOWN],
        8: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        9: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_discover_screen_button_paths_falls_back_to_underline_sweep_after_mid_sweep_motion(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    ul_stops = [
        (378, 397, 183),  # Commentary Off (y=38.1%, narrow)
        (378, 397, 294),  # Directors Commentary Off (y=61.2%, narrow)
        (314, 425, 329),  # Deleted Scenes (y=68.5%, wide)
        (336, 416, 367),  # Special Stuff (y=76.5%, wide)
        (324, 429, 404),  # A Lot of Trailers (y=84.2%, wide)
    ]

    class _MidMotionSfPlayer:
        def __init__(self):
            self.pos = 0
            self.phase = "still"
            self.step_count = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 34633, 5700 + self.step_count * 350)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (45, 50, 65))
            dr = ImageDraw.Draw(img)
            if self.phase == "motion_trigger":
                # Huge background burst (>20%) forces _locate_new_highlight_box -> "motion"
                dr.rectangle((0, 0, 500, 480), fill=(120, 110, 140))
                self.phase = "underline"
            x0, x1, y = ul_stops[self.pos]
            dr.rectangle((x0, y - 2, x1, y + 2), fill=(225, 120, 3))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.step_count += 1
                self.pos = (self.pos + 1) % len(ul_stops)
                if self.phase == "still" and self.step_count == 3:
                    self.phase = "motion_trigger"

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    sf_items = [
        {"label": "Resume Film", "kind": "play_main", "x": 24, "y": 11},
        {"label": "Commentary", "kind": "commentary", "x": 50, "y": 11},
        {"label": "On", "kind": "setup_audio", "x": 47, "y": 26},
        {"label": "Off", "kind": "setup_audio", "x": 53, "y": 26},
        {"label": "Directors Commentary", "kind": "commentary", "x": 50, "y": 36},
        {"label": "On", "kind": "setup_audio", "x": 47, "y": 49},
        {"label": "Off", "kind": "setup_audio", "x": 53, "y": 49},
        {"label": "Deleted Scenes", "kind": "submenu_deleted_scenes", "x": 50, "y": 59},
        {"label": "Special Stuff", "kind": "other", "x": 50, "y": 71},
        {"label": "A Lot of Trailers", "kind": "trailer", "x": 50, "y": 85},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 74, "y": 11},
    ]
    p_sf = _MidMotionSfPlayer()

    def _fail_hl(_img, _cands):
        p_sf.ai_hl_calls += 1
        return None

    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=p_sf,
            cur_nav_path=[NAV_DOWN] * 3 + [NAV_ACTIVATE],
            active_items=sf_items,
            wanted_indices=[7, 8, 9],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=_fail_hl,
            all_screen_items=sf_items,
            use_still_diff=True,
        )
    assert p_sf.ai_hl_calls == 0
    assert paths == {
        7: [NAV_DOWN, NAV_DOWN],
        8: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        9: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_skip_label_re_skips_chapter_selection_and_dvd_rom():
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("CHAPTER SELECTION")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Chapter Selection")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("Chapters")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("DVD-ROM")
    assert dvd_menu_crawler._SKIP_LABEL_RE.match("DVD ROM")
    assert not dvd_menu_crawler._SKIP_LABEL_RE.match("Digital Models")


def test_return_to_path_accepts_shorter_reentry_without_forcing_set_chapter(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    p = HeadlessDvdPlayer()
    p._mp = 777
    p.root_length_ms = 57433
    p.root_chapter = 5
    state_holder = {"t": 16, "c": 0, "ln": 133600, "tm": 5000}

    class _FastReentryVlc:
        def __init__(self):
            self.set_chapter_calls: list[int] = []
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            if t == 0:
                # Atlantis fast re-entry menu: c=0, ln=41300 (0.719x of 57433ms)
                state_holder.update({"t": 0, "c": 0, "ln": 41300, "tm": 500})

        def libvlc_media_player_set_chapter(self, _mp, c):
            self.set_chapter_calls.append(int(c))

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    vlc_stub = _FastReentryVlc()
    p._vlc = vlc_stub
    p.get_state = lambda: (state_holder["t"], state_holder["c"], state_holder["ln"], state_holder["tm"])  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p.return_to_path([])
    assert vlc_stub.set_chapter_calls == []
    assert vlc_stub.stopped == 0
    assert vlc_stub.played == 0


def test_crawl_play_widescreen_fullscreen_version_submenu_keeps_widescreen_as_play_main():
    colors = {
        "main": (20, 40, 80),
        "gate": (40, 60, 110),
        "ws": (180, 140, 60),
        "fs": (140, 90, 120),
    }

    class _AtlantisPlayPlayer:
        def __init__(self):
            self.screen = "main"
            self.cursor = 0
            self.t = 0
            self.ln = 41300

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "main":
                    self.screen, self.cursor, self.t, self.ln = "gate", 0, 0, 600
                elif self.screen == "gate":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "fs", 7, 5729000
                    else:
                        self.screen, self.t, self.ln = "ws", 1, 5731000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 41300
            for a in nav_path:
                self.navigate(a)

    def _ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "ATLANTIS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "PLAY", "kind": "play_main", "x": 50, "y": 60},
                ],
            }
        return {
            "menu_type": "other",
            "menu_title": "VERSION",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "FULLSCREEN", "kind": "play_main", "x": 35, "y": 50},
                {"label": "WIDESCREEN", "kind": "play_main", "x": 65, "y": 50},
            ],
        }

    entries, _ = crawl_dvd_menus("H:\\", player_factory=_AtlantisPlayPlayer, ai_analyzer=_ai)
    by_lbl = {e.label: e for e in entries}
    assert by_lbl["WIDESCREEN"].kind == "play_main"
    assert by_lbl["WIDESCREEN"].suggested_folder == ""
    assert by_lbl["WIDESCREEN"].vlc_title == 1
    assert by_lbl["FULLSCREEN"].kind in ("extra_clip", "other")
    assert by_lbl["FULLSCREEN"].suggested_folder == "Featurettes"
    assert by_lbl["FULLSCREEN"].vlc_title == 7


def test_return_to_path_tries_ch1_before_high_root_chapter_to_avoid_movie_jump(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    p = HeadlessDvdPlayer()
    p._mp = 888
    p.root_length_ms = 57433
    p.root_chapter = 5
    state_holder = {"t": 18, "c": 0, "ln": 125733, "tm": 2500}

    class _AtlantisChVlc:
        def __init__(self):
            self.set_chapter_calls: list[int] = []
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            if t == 0:
                # Lands on FULLSCREEN/WIDESCREEN still (0, 2, 600, 0)
                state_holder.update({"t": 0, "c": 2, "ln": 600, "tm": 0})

        def libvlc_media_player_set_chapter(self, _mp, c):
            self.set_chapter_calls.append(int(c))
            if c == 1:
                state_holder.update({"t": 0, "c": 1, "ln": 41300, "tm": 150})
            elif c == 5:
                state_holder.update({"t": 1, "c": 0, "ln": 5740933, "tm": 0})

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    vlc_stub = _AtlantisChVlc()
    p._vlc = vlc_stub
    p.get_state = lambda: (state_holder["t"], state_holder["c"], state_holder["ln"], state_holder["tm"])  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p.return_to_path([])
    assert vlc_stub.set_chapter_calls == [1]
    assert 5 not in vlc_stub.set_chapter_calls
    assert vlc_stub.stopped == 0
    assert vlc_stub.played == 0
    assert p.get_state() == (0, 1, 41300, 150)


def test_horizontal_still_sweep_falls_back_to_nav_left_from_rightmost_button(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    def _gate_frame(active: int) -> Image.Image:
        img = Image.new("RGB", (720, 480), (25, 50, 95))
        dr = ImageDraw.Draw(img)
        if active == 0:
            dr.rectangle((180, 140, 330, 260), outline=(240, 235, 30), width=6)
        else:
            dr.rectangle((390, 140, 540, 260), outline=(240, 235, 30), width=6)
        return img

    class _RightStartGatePlayer:
        def __init__(self):
            self.pos = 1  # Starts on rightmost WIDESCREEN
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 0, 600, 0)

        def snapshot(self):
            return _gate_frame(self.pos)

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == dvd_menu_crawler.NAV_LEFT:
                self.pos = max(0, self.pos - 1)
            elif action == dvd_menu_crawler.NAV_RIGHT:
                self.pos = min(1, self.pos + 1)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 1

    gate_items = [
        {"label": "FULLSCREEN", "kind": "other", "x": 36, "y": 59},
        {"label": "WIDESCREEN", "kind": "play_main", "x": 63, "y": 59},
    ]
    gp = _RightStartGatePlayer()

    def _fail_hl(_img, _cands):
        gp.ai_hl_calls += 1
        return None

    paths = dvd_menu_crawler._discover_screen_button_paths(
        player=gp,
        cur_nav_path=[NAV_DOWN, NAV_ACTIVATE],
        active_items=gate_items,
        wanted_indices=[0, 1],
        layout="horizontal",
        hl_idx=1,
        root_labels={"play", "bonus features"},
        identify_hl=_fail_hl,
        all_screen_items=gate_items,
        use_still_diff=True,
    )
    assert gp.ai_hl_calls == 0
    assert paths == {0: [dvd_menu_crawler.NAV_LEFT], 1: []}


def test_crawl_play_version_gate_keeps_widescreen_even_when_ai_kinds_setup_audio():
    colors = {
        "main": (20, 40, 80),
        "gate": (40, 60, 110),
        "ws": (180, 140, 60),
        "fs": (140, 90, 120),
    }

    class _GateSetupKindPlayer:
        def __init__(self):
            self.screen = "main"
            self.cursor = 0
            self.t = 0
            self.ln = 41300

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == dvd_menu_crawler.NAV_LEFT:
                self.cursor = max(0, self.cursor - 1)
            elif action == NAV_ACTIVATE:
                if self.screen == "main":
                    self.screen, self.cursor, self.t, self.ln = "gate", 1, 0, 600
                elif self.screen == "gate":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "fs", 7, 5729000
                    else:
                        self.screen, self.t, self.ln = "ws", 1, 5731000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 41300
            for a in nav_path:
                self.navigate(a)

    def _ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "ATLANTIS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [{"label": "PLAY", "kind": "play_main", "x": 50, "y": 60}],
            }
        # Deliberately misclassify WIDESCREEN as setup_audio
        return {
            "menu_type": "other",
            "menu_title": "VERSION",
            "layout": "horizontal",
            "highlighted_index": 1,
            "items": [
                {"label": "FULLSCREEN", "kind": "other", "x": 36, "y": 59},
                {"label": "WIDESCREEN", "kind": "setup_audio", "x": 63, "y": 59},
            ],
        }

    entries, _ = crawl_dvd_menus("H:\\", player_factory=_GateSetupKindPlayer, ai_analyzer=_ai)
    by_lbl = {e.label: e for e in entries}
    assert by_lbl["WIDESCREEN"].kind == "play_main"
    assert by_lbl["WIDESCREEN"].suggested_folder == ""
    assert by_lbl["WIDESCREEN"].vlc_title == 1
    assert by_lbl["FULLSCREEN"].kind in ("extra_clip", "other")
    assert by_lbl["FULLSCREEN"].suggested_folder == "Featurettes"
    assert by_lbl["FULLSCREEN"].vlc_title == 7


def test_crawl_play_version_gate_uses_direct_moves_when_still_spu_does_not_repaint():
    colors = {
        "main": (20, 40, 80),
        "gate": (40, 60, 110),
        "ws": (180, 140, 60),
        "fs": (140, 90, 120),
    }

    class _NoRepaintGatePlayer:
        def __init__(self):
            self.screen = "main"
            self.cursor = 0
            self.t = 0
            self.ln = 41300

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            # Gate frame is identical regardless of cursor (simulating libvlc no-repaint still SPU)
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == dvd_menu_crawler.NAV_LEFT:
                self.cursor = max(0, self.cursor - 1)
            elif action == NAV_ACTIVATE:
                if self.screen == "main":
                    self.screen, self.cursor, self.t, self.ln = "gate", 1, 0, 600
                elif self.screen == "gate":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "fs", 7, 5729000
                    else:
                        self.screen, self.t, self.ln = "ws", 1, 5731000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 41300
            for a in nav_path:
                self.navigate(a)

    def _ai(_img: Image.Image, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "ATLANTIS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [{"label": "PLAY", "kind": "play_main", "x": 50, "y": 60}],
            }
        return {
            "menu_type": "other",
            "menu_title": "VERSION",
            "layout": "horizontal",
            "highlighted_index": 1,
            "items": [
                {"label": "FULLSCREEN", "kind": "other", "x": 36, "y": 59},
                {"label": "WIDESCREEN", "kind": "other", "x": 63, "y": 59},
            ],
        }

    entries, _ = crawl_dvd_menus(
        "H:\\",
        player_factory=_NoRepaintGatePlayer,
        ai_analyzer=_ai,
        highlight_identifier=lambda _img, _cands: "WIDESCREEN",
    )
    by_lbl = {e.label: e for e in entries}
    assert by_lbl["WIDESCREEN"].kind == "play_main"
    assert by_lbl["WIDESCREEN"].suggested_folder == ""
    assert by_lbl["WIDESCREEN"].vlc_title == 1
    assert by_lbl["FULLSCREEN"].suggested_folder == "Featurettes"
    assert by_lbl["FULLSCREEN"].vlc_title == 7


def test_detect_appearing_spu_accent_paired_and_single_ignores_cyan_art():
    from PIL import ImageDraw

    # 1) Animated cyan/blue stone mask on right + paired neon-yellow swirls flanking a left-column button
    before = Image.new("RGB", (720, 480), (40, 65, 75))
    after = Image.new("RGB", (720, 480), (40, 65, 75))
    ImageDraw.Draw(before).rectangle((420, 90, 520, 210), fill=(95, 200, 230))
    ImageDraw.Draw(after).rectangle((470, 90, 570, 210), fill=(95, 200, 230))
    # Old yellow swirl pair on row 1 (removed)
    d_b = ImageDraw.Draw(before)
    d_b.rectangle((145, 206, 166, 231), fill=(225, 220, 35))
    d_b.rectangle((379, 206, 400, 231), fill=(225, 220, 35))
    # New yellow swirl pair on row 2 (appeared)
    d_a = ImageDraw.Draw(after)
    d_a.rectangle((145, 256, 166, 281), fill=(225, 220, 35))
    d_a.rectangle((379, 256, 400, 281), fill=(225, 220, 35))

    paired = dvd_menu_crawler._detect_appearing_spu_accent(before, after)
    assert paired is not None
    px0, py0, px1, py1 = paired
    assert 140 <= px0 <= 150 and 375 <= px1 <= 405
    assert 252 <= (py0 + py1) // 2 <= 284

    # 2) Single neon-yellow swirl on an animated diamond grid menu
    g_before = Image.new("RGB", (720, 480), (25, 70, 125))
    g_after = Image.new("RGB", (720, 480), (25, 70, 125))
    # Moving fish art
    ImageDraw.Draw(g_before).ellipse((540, 260, 580, 290), fill=(70, 110, 140))
    ImageDraw.Draw(g_after).ellipse((590, 260, 630, 290), fill=(70, 110, 140))
    ImageDraw.Draw(g_before).rectangle((318, 228, 340, 256), fill=(232, 218, 35))
    ImageDraw.Draw(g_after).rectangle((394, 218, 417, 247), fill=(232, 218, 35))

    single = dvd_menu_crawler._detect_appearing_spu_accent(g_before, g_after)
    assert single is not None
    sx0, sy0, sx1, sy1 = single
    assert 390 <= sx0 <= 400 and 412 <= sx1 <= 422
    assert 215 <= (sy0 + sy1) // 2 <= 250


def test_discover_screen_button_paths_animated_accent_grid_and_vertical_wrap(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # (a) Animated 5-button diamond grid (Atlantis Main Menu)
    grid_swirls = {
        0: [(318, 228, 340, 256)],  # CHAPTER SELECTION
        1: [(394, 218, 417, 247)],  # BONUS FEATURES
        2: [(290, 279, 314, 307), (398, 279, 422, 307)],  # PLAY
        3: [(274, 334, 298, 362)],  # SNEAK PEEKS
        4: [(418, 334, 442, 362)],  # SETUP
    }
    grid_moves = {
        (0, NAV_DOWN): 2,
        (0, NAV_RIGHT): 1,
        (1, NAV_LEFT): 0,
        (1, NAV_DOWN): 4,
        (2, NAV_UP): 0,
        (2, NAV_DOWN): 3,
        (2, NAV_RIGHT): 1,
        (3, NAV_UP): 2,
        (3, NAV_RIGHT): 4,
        (4, NAV_UP): 1,
        (4, NAV_LEFT): 3,
    }

    class _AtlantisGridPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.ai_hl_calls = 0
            self.return_calls = 0

        def get_state(self):
            return (0, 1, 57433, 30000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (25, 70, 125))
            dr = ImageDraw.Draw(img)
            fx = 500 + (self.tick * 23) % 140
            dr.ellipse((fx, 250, fx + 38, 280), fill=(95, 200, 230))
            for box in grid_swirls[self.pos]:
                dr.rectangle(box, fill=(232, 222, 38))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            self.pos = grid_moves.get((self.pos, action), self.pos)

        def return_to_path(self, nav_path: list[int]):
            self.return_calls += 1
            self.pos = 0
            for a in nav_path:
                self.navigate(a)

    grid_items = [
        {"label": "CHAPTER SELECTION", "kind": "scenes_chapters", "x": 32, "y": 50},
        {"label": "BONUS FEATURES", "kind": "submenu_extras", "x": 69, "y": 48},
        {"label": "PLAY", "kind": "play_main", "x": 50, "y": 61},
        {"label": "SNEAK PEEKS", "kind": "submenu_extras", "x": 30, "y": 72},
        {"label": "SETUP", "kind": "setup_audio", "x": 69, "y": 72},
    ]
    gp = _AtlantisGridPlayer()

    def _fail_grid_hl(_img, _cands):
        gp.ai_hl_calls += 1
        return None

    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, None)):
        g_paths = dvd_menu_crawler._discover_screen_button_paths(
            player=gp,
            cur_nav_path=[],
            active_items=grid_items,
            wanted_indices=[1, 2, 3],
            layout="grid",
            hl_idx=0,
            root_labels={"chapter selection", "bonus features", "play", "sneak peeks", "setup"},
            identify_hl=_fail_grid_hl,
            all_screen_items=grid_items,
            use_still_diff=True,
        )
    assert gp.ai_hl_calls == 0
    assert gp.return_calls == 0
    assert g_paths[2] == [NAV_DOWN]
    assert g_paths[3] == [NAV_DOWN, NAV_DOWN]
    assert len({tuple(v) for v in g_paths.values()}) == 3
    pos_chk = 0
    for mv in g_paths[1]:
        pos_chk = grid_moves.get((pos_chk, mv), pos_chk)
    assert pos_chk == 1

    # Regression: even when BONUS FEATURES is slightly closer to PLAY than SNEAK PEEKS,
    # walking PLAY -> BONUS FEATURES -> LEFT -> CHAPTER SELECTION -> DOWN -> SNEAK PEEKS
    # must find distinct valid paths with zero return_to_path() calls and no [2] collision.
    grid_items_bf_first = [
        {"label": "CHAPTER SELECTION", "kind": "scenes_chapters", "x": 32, "y": 50},
        {"label": "BONUS FEATURES", "kind": "submenu_extras", "x": 66, "y": 48},
        {"label": "PLAY", "kind": "play_main", "x": 50, "y": 61},
        {"label": "SNEAK PEEKS", "kind": "submenu_extras", "x": 30, "y": 72},
        {"label": "SETUP", "kind": "setup_audio", "x": 69, "y": 72},
    ]
    gp2 = _AtlantisGridPlayer()
    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, None)):
        g_paths2 = dvd_menu_crawler._discover_screen_button_paths(
            player=gp2,
            cur_nav_path=[],
            active_items=grid_items_bf_first,
            wanted_indices=[1, 2, 3],
            layout="grid",
            hl_idx=0,
            root_labels={"chapter selection", "bonus features", "play", "sneak peeks", "setup"},
            identify_hl=_fail_grid_hl,
            all_screen_items=grid_items_bf_first,
            use_still_diff=True,
        )
    assert gp2.ai_hl_calls == 0
    assert gp2.return_calls == 0
    assert len({tuple(v) for v in g_paths2.values()}) == 3
    assert g_paths2[2] == [NAV_DOWN]
    assert g_paths2[3] == [NAV_DOWN, NAV_DOWN]
    assert g_paths2[1] in ([NAV_RIGHT], [NAV_DOWN, NAV_RIGHT])

    # (b) Animated vertical BONUS FEATURES starting on row 1 (The Viking Prologue),
    # with split 2-line DisneyPedia button, spinning cyan mask on right, and
    # off-ROI bottom-right gold 'A' return button between DVD-ROM and Audio Commentary.
    bonus_stops = [
        [(145, 113, 166, 137), (379, 113, 400, 137)],  # Audio Commentary (y=26%)
        [(145, 161, 166, 185), (379, 161, 400, 185)],  # The Viking Prologue (y=36%)
        [(145, 204, 166, 228), (379, 204, 400, 228)],  # How To Speak Atlantean (y=45%)
        [(145, 256, 166, 280), (379, 256, 400, 280)],  # DisneyPedia (y=56%)
        [(145, 324, 166, 348), (379, 324, 400, 348)],  # Digital Models (y=70%)
        [(145, 366, 166, 390), (379, 366, 400, 390)],  # DVD-ROM (y=79%)
        [(518, 380, 574, 431)],  # Off-ROI bottom-right gold 'A' button (x=76%, y=85%)
    ]

    class _AtlantisBonusPlayer:
        def __init__(self):
            self.pos = 1  # Starts on The Viking Prologue
            self.tick = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 37733, 10000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (40, 65, 75))
            dr = ImageDraw.Draw(img)
            mx = 420 + (self.tick * 31) % 130
            dr.rectangle((mx, 90, mx + 90, 220), fill=(95, 200, 230))
            for box in bonus_stops[self.pos]:
                if self.pos == 6:
                    dr.rectangle(box, outline=(215, 225, 42), width=5)
                else:
                    dr.rectangle(box, fill=(215, 225, 42))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(bonus_stops)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 1

    bonus_items = [
        {"label": "Audio Commentary", "kind": "commentary", "x": 38, "y": 26},
        {"label": "The Viking Prologue", "kind": "extra_clip", "x": 38, "y": 36},
        {"label": "How To Speak Atlantean", "kind": "extra_clip", "x": 38, "y": 45},
        {"label": "DisneyPedia", "kind": "extra_clip", "x": 38, "y": 54},
        {"label": "Atlantis: Fact Or Fiction", "kind": "extra_clip", "x": 38, "y": 59},
        {"label": "Digital Models", "kind": "submenu_extras", "x": 38, "y": 70},
        {"label": "DVD-ROM", "kind": "other", "x": 38, "y": 79},
    ]
    bp = _AtlantisBonusPlayer()

    def _fail_bonus_hl(_img, _cands):
        bp.ai_hl_calls += 1
        return None

    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (158, 110, 382, 389))):
        b_paths = dvd_menu_crawler._discover_screen_button_paths(
            player=bp,
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE],
            active_items=bonus_items,
            wanted_indices=[0, 1, 2, 3, 4, 5],
            layout="vertical",
            hl_idx=1,
            root_labels={"play", "bonus features", "sneak peeks"},
            identify_hl=_fail_bonus_hl,
            all_screen_items=bonus_items,
            use_still_diff=True,
        )
    assert bp.ai_hl_calls == 0
    assert b_paths[1] == []
    assert b_paths[2] == [NAV_DOWN]
    assert b_paths[3] == [NAV_DOWN, NAV_DOWN]
    assert b_paths[4] == [NAV_DOWN, NAV_DOWN]
    assert b_paths[5] == [NAV_DOWN, NAV_DOWN, NAV_DOWN]
    assert b_paths[0] == [NAV_DOWN] * 6


def test_return_to_path_rejects_bonus_submenu_length_and_escapes_bumpers_on_decoder_reset(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # 1) Reject 37733ms (0.657x of 57433ms, BONUS FEATURES submenu) and escape to real 41300ms (0.719x)
    p = HeadlessDvdPlayer()
    p._mp = 601
    p.root_length_ms = 57433
    p.root_chapter = 5
    p._frame_count = 20
    p._last_frame = bytes([10, 20, 30, 255]) * (p.WIDTH * p.HEIGHT)
    st = {"t": 0, "c": 1, "ln": 37733, "tm": 9500}
    escaped = []

    class _SubmenuEscapeVlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1
            st.update({"t": 0, "c": 2, "ln": 2000, "tm": 100})

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    def _fake_escape():
        escaped.append(True)
        st.update({"t": 0, "c": 1, "ln": 41300, "tm": 0})
        return (0, 1, 41300, 0)

    v1 = _SubmenuEscapeVlc()
    p._vlc = v1
    p.get_state = lambda: (st["t"], st["c"], st["ln"], st["tm"])  # type: ignore[method-assign]
    p._escape_opening_bumpers_if_needed = _fake_escape  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p.return_to_path([])
    assert v1.stopped == 1
    assert v1.played == 1
    assert escaped == [True]
    assert p.root_reentry_length_ms == 41300

    # 2) Block 2 (decoder reset after prev_t=15) calls _escape_opening_bumpers_if_needed()
    p2 = HeadlessDvdPlayer()
    p2._mp = 602
    p2.root_length_ms = 57433
    p2.root_chapter = 5
    p2._frame_count = 10
    p2._last_frame = bytes([20, 40, 80, 255]) * (p2.WIDTH * p2.HEIGHT)
    st2 = {"t": 15, "c": 0, "ln": 30000, "tm": 2500}
    escaped2 = []

    class _FrozenT15Vlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            if t == 0:
                st2.update({"t": 0, "c": 1, "ln": 41300, "tm": 0})

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1
            p2._frame_count = 16
            st2.update({"t": 0, "c": 2, "ln": 2000, "tm": 100})

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    def _fake_escape2():
        escaped2.append(True)
        p2._last_frame = bytes([80, 160, 110, 255]) * (p2.WIDTH * p2.HEIGHT)
        st2.update({"t": 0, "c": 1, "ln": 41300, "tm": 0})
        return (0, 1, 41300, 0)

    v2 = _FrozenT15Vlc()
    p2._vlc = v2
    p2.get_state = lambda: (st2["t"], st2["c"], st2["ln"], st2["tm"])  # type: ignore[method-assign]
    p2._escape_opening_bumpers_if_needed = _fake_escape2  # type: ignore[method-assign]
    p2._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p2.return_to_path([])
    assert v2.stopped == 1
    assert v2.played == 1
    assert escaped2 == [True]
    assert p2.get_state() == (0, 1, 41300, 0)


def test_wait_after_activate_waits_past_34s_uop_bumper_when_expect_long_video(monkeypatch):
    clock = {"t": 0.0}

    def _fake_monotonic() -> float:
        return clock["t"]

    def _fake_sleep(sec: float) -> None:
        clock["t"] += float(sec)

    monkeypatch.setattr(dvd_menu_crawler.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", _fake_sleep)

    p = HeadlessDvdPlayer()
    p._mp = 505
    p._last_frame = bytes([90, 90, 90, 255]) * (p.WIDTH * p.HEIGHT)

    class _BumperVlc:
        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_time(self, _mp, _ms):
            # UOP-protected bumper ignores seek
            pass

    p._vlc = _BumperVlc()
    p.navigate = lambda _act, settle_sec=0.35: _fake_sleep(settle_sec)  # type: ignore[method-assign]

    def _fake_get_state():
        # Plays t=12 (33600ms) until t=35.0s, then transitions into movie t=1 (5740933ms)
        if clock["t"] < 35.0:
            return (12, 0, 33600, int(clock["t"] * 1000))
        return (1, 0, 5740933, 500)

    p.get_state = _fake_get_state  # type: ignore[method-assign]

    outcome, state, _img = p.wait_after_activate(600, "prev_sig", expect_long_video=True)
    assert outcome == "video"
    assert state[0] == 1
    assert state[2] == 5740933
    assert clock["t"] >= 35.0


def test_return_to_path_resets_cursor_when_already_at_root_and_skips_reboot_on_active_frames(monkeypatch):
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # (a) Already at root menu (prev_t=0, prev_ln=57433, root_chapter=5): calls set_chapter(1) immediately
    p1 = HeadlessDvdPlayer()
    p1._mp = 701
    p1.root_length_ms = 57433
    p1.root_chapter = 5
    st1 = {"t": 0, "c": 5, "ln": 57433, "tm": 31000}

    class _AlreadyAtRootVlc:
        def __init__(self):
            self.set_chapter_calls: list[int] = []
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, c):
            self.set_chapter_calls.append(int(c))
            if c == 1:
                st1.update({"t": 0, "c": 1, "ln": 41300, "tm": 0})

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    v1 = _AlreadyAtRootVlc()
    p1._vlc = v1
    p1.get_state = lambda: (st1["t"], st1["c"], st1["ln"], st1["tm"])  # type: ignore[method-assign]
    p1._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p1.return_to_path([])
    assert v1.set_chapter_calls == [1, 1]
    assert v1.stopped == 0
    assert v1.played == 0
    assert p1.get_state() == (0, 1, 41300, 0)
    assert p1.root_reentry_length_ms == 41300

    # (b) Active decoder delivering frames during dark fade-in (cur_fc >= prev_fc + 10) skips cold stop()/play()
    p2 = HeadlessDvdPlayer()
    p2._mp = 702
    p2.root_length_ms = 57433
    p2.root_chapter = 5
    p2._frame_count = 10
    p2._last_frame = bytes([5, 5, 5, 255]) * (p2.WIDTH * p2.HEIGHT)
    st2 = {"t": 3, "c": 0, "ln": 125600, "tm": 5000}

    class _ActiveDarkDecoderVlc:
        def __init__(self):
            self.stopped = 0
            self.played = 0

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            if t == 0:
                st2.update({"t": 0, "c": 1, "ln": 41300, "tm": 0})
                p2._frame_count = 22

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_stop(self, _mp):
            self.stopped += 1

        def libvlc_media_player_play(self, _mp):
            self.played += 1

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_set_time(self, _mp, _ms):
            pass

    v2 = _ActiveDarkDecoderVlc()
    p2._vlc = v2
    p2.get_state = lambda: (st2["t"], st2["c"], st2["ln"], st2["tm"])  # type: ignore[method-assign]
    p2._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    p2.return_to_path([])
    assert v2.stopped == 0
    assert v2.played == 0


def test_discover_screen_button_paths_masks_localized_flame_and_oval_inside_static_panel_roi(monkeypatch):
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # (a) School of Rock Main Menu: static tan paper panel with green active text +
    # small animated black flame (310..390, 260..302) toggling inside panel_roi every frame.
    row_boxes = [
        (182, 262, 290, 308),  # PLAY (y=59%)
        (315, 316, 450, 345),  # SET UP (y=69%)
        (224, 354, 549, 388),  # SPECIAL FEATURES (y=77%)
        (224, 394, 549, 422),  # SCENE SELECTION (y=85%)
    ]

    class _SorMainPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 34633, 5000 + self.tick * 350)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (60, 50, 40))
            dr = ImageDraw.Draw(img)
            # Animated video window above menu panel
            dr.rectangle((180, 60, 540, 240), fill=((self.tick * 47) % 255, 80, 70))
            # Static tan paper menu panel
            dr.rectangle((160, 250, 565, 440), fill=(215, 200, 170))
            # Localized flickering black flame next to PLAY (inside panel_roi!)
            if self.tick % 2 == 0:
                dr.rectangle((312, 262, 388, 302), fill=(30, 25, 20))
            for idx, box in enumerate(row_boxes):
                color = (81, 116, 36) if idx == self.pos else (35, 30, 25)
                dr.rectangle(box, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(row_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    main_items = [
        {"label": "PLAY", "kind": "play_main", "x": 33, "y": 59},
        {"label": "SET UP", "kind": "setup_audio", "x": 50, "y": 69},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 53, "y": 77},
        {"label": "SCENE SELECTION", "kind": "scenes_chapters", "x": 50, "y": 85},
    ]
    main_ocr = [
        {"text": "SPECIAL FEATURES", "x": 53.0, "y": 77.7, "x0": 31.0, "y0": 74.0, "x1": 76.0, "y1": 81.0},
        {"text": "SCENE SELECTION", "x": 50.0, "y": 85.3, "x0": 26.0, "y0": 82.0, "x1": 76.0, "y1": 89.0},
    ]
    mp = _SorMainPlayer()

    def _fail_hl(_img, _cands):
        mp.ai_hl_calls += 1
        return None

    m_paths = dvd_menu_crawler._discover_screen_button_paths(
        player=mp,
        cur_nav_path=[],
        active_items=main_items,
        wanted_indices=[0, 2],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "set up", "special features", "scene selection"},
        identify_hl=_fail_hl,
        all_screen_items=main_items,
        use_still_diff=True,
        ocr_lines=main_ocr,
    )
    assert mp.ai_hl_calls == 0
    assert m_paths == {0: [], 2: [NAV_DOWN, NAV_DOWN]}

    # (a2) Same School of Rock Main Menu when AI guesses PLAY/SET UP y-coords too high
    # (46% and 55% instead of 59% and 69%), clipping the animated video window at top of ROI.
    drifted_main_items = [
        {"label": "PLAY", "kind": "play_main", "x": 31, "y": 46},
        {"label": "SET UP", "kind": "setup_audio", "x": 51, "y": 55},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 53, "y": 78},
        {"label": "SCENE SELECTION", "kind": "scenes_chapters", "x": 50, "y": 86},
    ]
    mp2 = _SorMainPlayer()
    m_paths2 = dvd_menu_crawler._discover_screen_button_paths(
        player=mp2,
        cur_nav_path=[],
        active_items=drifted_main_items,
        wanted_indices=[0, 2],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "set up", "special features", "scene selection"},
        identify_hl=lambda _i, _c: (_ for _ in ()).throw(AssertionError("should not call AI")),
        all_screen_items=drifted_main_items,
        use_still_diff=True,
        ocr_lines=main_ocr,
    )
    assert m_paths2 == {0: [], 2: [NAV_DOWN, NAV_DOWN]}

    # (b) School of Rock Special Features Page 1: static right paper card with dark purple skull
    # highlights + animated circular portrait oval clipping the left edge of panel_roi (x=266..318).
    sf_highlights = [
        (332, 92, 356, 118),   # COMMENTARY (y=22%)
        (332, 148, 356, 176),  # KIDS' KOMMENTARY (y=34%)
        (528, 205, 551, 235),  # LESSONS LEARNED (y=46%)
        (521, 252, 544, 281),  # PITCH TO LED ZEPPELIN (y=56%)
        (480, 370, 560, 422),  # MORE (y=82%)
    ]

    class _SorSfPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.ai_hl_calls = 0

        def get_state(self):
            return (0, 1, 45700, 7000 + self.tick * 350)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (70, 55, 45))
            dr = ImageDraw.Draw(img)
            # Static right paper card
            dr.rectangle((290, 55, 595, 455), fill=(215, 200, 170))
            # Animated oval portrait on the left clipping into x=266..318
            lum = 40 + (self.tick * 53) % 180
            dr.ellipse((120, 110, 318, 375), fill=(lum, lum, lum))
            # Active purple skull/flames highlight
            dr.rectangle(sf_highlights[self.pos], fill=(70, 22, 130))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(sf_highlights)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    sf_items = [
        {"label": "COMMENTARY BY ACTOR JACK BLACK AND DIRECTOR RICHARD LINKLATER", "kind": "commentary", "x": 60, "y": 23},
        {"label": "KIDS' KOMMENTARY", "kind": "commentary", "x": 60, "y": 34},
        {"label": "LESSONS LEARNED IN SCHOOL OF ROCK", "kind": "extra_clip", "x": 60, "y": 44},
        {"label": "JACK BLACK'S PITCH TO LED ZEPPELIN", "kind": "extra_clip", "x": 60, "y": 54},
        {"label": "MAIN MENU", "kind": "back_or_nav", "x": 45, "y": 84},
        {"label": "MORE", "kind": "next_page", "x": 74, "y": 84},
    ]
    sf_ocr = [
        {"text": "COMMENTARY BY", "x": 60.0, "y": 20.1, "x0": 45.0, "y0": 18.0, "x1": 76.0, "y1": 23.0},
        {"text": "KIDS KOMMENTARY", "x": 60.5, "y": 33.8, "x0": 48.0, "y0": 32.0, "x1": 74.0, "y1": 36.0},
        {"text": "LESSONS LEARNED IN", "x": 60.3, "y": 42.0, "x0": 47.0, "y0": 39.0, "x1": 75.0, "y1": 46.0},
        {"text": "PITCH TO LED ZEPPELIN", "x": 60.9, "y": 53.0, "x0": 47.0, "y0": 50.0, "x1": 75.0, "y1": 56.0},
        {"text": "MORE", "x": 74.0, "y": 84.9, "x0": 68.0, "y0": 82.0, "x1": 79.0, "y1": 87.0},
    ]
    sp = _SorSfPlayer()

    def _fail_sf_hl(_img, _cands):
        sp.ai_hl_calls += 1
        return None

    sf_paths = dvd_menu_crawler._discover_screen_button_paths(
        player=sp,
        cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
        active_items=sf_items,
        wanted_indices=[0, 1, 2, 3, 5],
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "set up", "special features", "scene selection"},
        identify_hl=_fail_sf_hl,
        all_screen_items=sf_items,
        use_still_diff=True,
        ocr_lines=sf_ocr,
    )
    assert sp.ai_hl_calls == 0
    assert sf_paths == {
        0: [],
        1: [NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        5: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }

    # (c) Kids' Kommentary spelling maps as commentary without overwriting main feature
    entries = [
        DvdMenuEntry(label="PLAY", menu_path="PLAY", kind="play_main", suggested_folder="", vlc_title=1, vlc_chapter=0, duration_sec=6546.0, duration_str="1:49:06"),
        DvdMenuEntry(label="KIDS' KOMMENTARY", menu_path="SPECIAL FEATURES > KIDS' KOMMENTARY", kind="extra_clip", suggested_folder="Featurettes", vlc_title=1, vlc_chapter=0, duration_sec=6546.0, duration_str="1:49:06"),
    ]
    titles = [
        DiscTitle(title_id=0, duration_sec=6531, vts_number=1, output_filename="B1_t00.mkv", role_guess="main_feature"),
    ]
    map_menu_entries_to_disc_titles(entries, titles)
    assert entries[1].kind == "commentary"
    assert titles[0].menu_label == "PLAY"


def test_crawl_keeps_more_next_page_even_if_marked_persistent_and_skips_main_menu_at_depth_gt_0():
    colors = {
        "main": (30, 50, 80),
        "sf1": (60, 90, 50),
        "sf2": (140, 110, 160),
        "movie": (180, 140, 60),
        "clip1": (120, 180, 90),
        "clip2": (180, 90, 120),
    }

    class _PagedExtrasPlayer:
        def __init__(self):
            self.screen = "main"
            self.cursor = 0
            self.t = 0
            self.ln = 34633

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "main":
                    if self.cursor == 0:
                        self.screen, self.t, self.ln = "movie", 1, 6546000
                    elif self.cursor == 1:
                        self.screen, self.cursor, self.t, self.ln = "sf1", 0, 0, 45700
                elif self.screen == "sf1":
                    if self.cursor == 0:
                        # Commentary toggle bounces back to Main Menu
                        self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 34633
                    elif self.cursor == 1:
                        self.screen, self.t, self.ln = "clip1", 4, 1490000
                    elif self.cursor == 2:
                        self.screen, self.cursor, self.t, self.ln = "sf2", 0, 0, 37066
                elif self.screen == "sf2":
                    self.screen, self.t, self.ln = "clip2", 7, 493000

        def return_to_path(self, nav_path: list[int]):
            self.screen, self.cursor, self.t, self.ln = "main", 0, 0, 34633
            for a in nav_path:
                self.navigate(a)

    ai_calls: list[str] = []

    def _ai(img: Image.Image, mpath: str):
        ai_calls.append(mpath)
        px = img.getpixel((0, 0))
        if px == colors["main"]:
            return {
                "menu_type": "main_menu",
                "menu_title": "MAIN MENU" if mpath != "Main Menu" else "BATTLE OF THE BANDS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "PLAY", "kind": "play_main", "x": 33, "y": 59},
                    {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 53, "y": 77},
                ],
            }
        if px == colors["sf1"]:
            return {
                "menu_type": "extras_menu",
                "menu_title": "SPECIAL FEATURES",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "KIDS' KOMMENTARY", "kind": "commentary", "x": 60, "y": 34},
                    {"label": "LESSONS LEARNED IN SCHOOL OF ROCK", "kind": "extra_clip", "x": 60, "y": 44},
                    {"label": "MORE", "kind": "next_page", "is_persistent_nav": True, "x": 74, "y": 85},
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "KIDS' VIDEO DIARY: TORONTO FILM FESTIVAL", "kind": "extra_clip", "x": 60, "y": 28},
            ],
        }

    entries, _screens = crawl_dvd_menus("H:\\", player_factory=_PagedExtrasPlayer, ai_analyzer=_ai)
    labels = [e.label for e in entries]
    assert "PLAY" in labels
    assert "LESSONS LEARNED IN SCHOOL OF ROCK" in labels
    assert "KIDS' VIDEO DIARY: TORONTO FILM FESTIVAL" in labels
    # Main Menu should NOT be re-crawled at depth 2 when Commentary bounces back to it
    assert sum(1 for c in ai_calls if c == "Main Menu") == 1


def test_match_point_side_by_side_bottom_row_prefers_more_over_main_menu():
    """On School of Rock SF Page 1, MAIN MENU (45, 80) and MORE (74, 85) sit side-by-side.

    A highlight flame at (483, 376, 499, 395) on 720x480 (~68.2%, 80.3%) must match MORE
    rather than MAIN MENU so the DOWN sweep maps MORE to [2,2,2,2] instead of breaking early.
    """
    from mkvautomation.dvd_menu_crawler import _match_point_to_item

    all_items = [
        {"label": "COMMENTARY", "kind": "commentary", "x": 60, "y": 24},
        {"label": "KIDS' KOMMENTARY", "kind": "commentary", "x": 60, "y": 34},
        {"label": "LESSONS LEARNED", "kind": "extra_clip", "x": 60, "y": 44},
        {"label": "JACK BLACK'S PITCH", "kind": "extra_clip", "x": 60, "y": 54},
        {"label": "MAIN MENU", "kind": "navigation", "x": 45, "y": 80},
        {"label": "MORE", "kind": "next_page", "x": 74, "y": 85},
    ]
    all_coords = [(float(it["x"]), float(it["y"])) for it in all_items]
    # MAIN MENU (idx 4) is filtered out of active_items; MORE (idx 5) is active_idx 4
    active_by_raw = {0: 0, 1: 1, 2: 2, 3: 3, 5: 4}

    raw_idx, is_act, act_idx = _match_point_to_item(
        (483, 376, 499, 395), (720, 480), all_items, all_coords, active_by_raw
    )
    assert raw_idx == 5
    assert is_act is True
    assert act_idx == 4

    # Highlight on MAIN MENU (left side of bottom row) still matches MAIN MENU
    raw_l, is_act_l, act_l = _match_point_to_item(
        (275, 376, 305, 395), (720, 480), all_items, all_coords, active_by_raw
    )
    assert raw_l == 4
    assert is_act_l is False
    assert act_l is None


def test_discover_screen_button_paths_steps_past_mid_menu_dvd_rom():
    """A skipped mid-menu item like DVD-ROM must not abort the DOWN sweep or steal the next item's path."""
    from PIL import ImageDraw
    from mkvautomation.dvd_menu_crawler import _discover_screen_button_paths

    rows_y = [100, 140, 180, 220, 260, 300, 410]  # 6 menu items + MAIN MENU at bottom

    class _Sf2Player:
        def __init__(self):
            self.cursor = 0

        def get_state(self):
            return (0, 1, 37066, 0)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (220, 210, 190))
            d = ImageDraw.Draw(img)
            y = rows_y[self.cursor]
            d.rectangle((330, y - 10, 360, y + 10), fill=(150, 40, 200))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor = (self.cursor + 1) % len(rows_y)

        def return_to_path(self, _nav_path: list[int]):
            self.cursor = 0

    all_items = [
        {"label": "SCHOOL OF ROCK MUSIC VIDEO", "kind": "extra_clip", "x": 60, "y": 21},
        {"label": "KIDS VIDEO DIARY", "kind": "extra_clip", "x": 60, "y": 29},
        {"label": "MTV'S DIARY OF JACK BLACK", "kind": "extra_clip", "x": 60, "y": 37},
        {"label": "DVD-ROM", "kind": "other", "x": 60, "y": 46},
        {"label": "THEATRICAL TRAILER", "kind": "trailer", "x": 60, "y": 54},
        {"label": "PREVIEWS", "kind": "trailer", "x": 60, "y": 62},
        {"label": "MAIN MENU", "kind": "navigation", "x": 45, "y": 85},
    ]
    # DVD-ROM (idx 3) and MAIN MENU (idx 6) are filtered out of active_items
    active_items = [all_items[i] for i in (0, 1, 2, 4, 5)]
    wanted_indices = [0, 1, 2, 3, 4]

    paths = _discover_screen_button_paths(
        player=_Sf2Player(),
        cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
        active_items=active_items,
        wanted_indices=wanted_indices,
        layout="vertical",
        hl_idx=0,
        root_labels={"play", "special features"},
        identify_hl=lambda _img, _cands: None,
        all_screen_items=all_items,
        use_still_diff=True,
    )
    assert paths == {
        0: [],
        1: [NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],  # skipped DVD-ROM at [2,2,2]!
        4: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_crawl_merges_wrapped_colon_title_lines():
    """AI splitting 'KIDS VIDEO DIARY:' and 'TORONTO FILM FESTIVAL' (3% apart) merges into one item."""
    colors = {"main": (10, 20, 30), "clip": (200, 150, 80)}

    class _ColonWrapPlayer:
        def __init__(self):
            self.screen = "main"
            self.t = 0
            self.ln = 37066

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_ACTIVATE and self.screen == "main":
                self.screen, self.t, self.ln = "clip", 7, 493000

        def return_to_path(self, _nav_path: list[int]):
            self.screen, self.t, self.ln = "main", 0, 37066

    def _ai(_img: Image.Image, _mpath: str):
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "KIDS VIDEO DIARY:", "kind": "extra_clip", "x": 60, "y": 27},
                {"label": "TORONTO FILM FESTIVAL", "kind": "extra_clip", "x": 60, "y": 30},
            ],
        }

    entries, _screens = crawl_dvd_menus("H:\\", player_factory=_ColonWrapPlayer, ai_analyzer=_ai)
    assert len(entries) == 1
    assert entries[0].label == "KIDS VIDEO DIARY: TORONTO FILM FESTIVAL"


def test_bad_boys_main_menu_hover_banner_discovery(monkeypatch):
    """Icon-only animated grid with appearing/disappearing white SPU hover banners discovers real labels."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    banners = {
        0: ((120, 62, 320, 108), "PLAY MOVIE", "play_main"),
        1: ((120, 210, 325, 256), "SCENE SELECTIONS", "scenes_chapters"),
        2: ((120, 360, 315, 406), "SUBTITLES", "setup_audio"),
        3: ((360, 210, 565, 256), "SPECIAL FEATURES", "submenu_extras"),
        4: ((360, 360, 560, 406), "AUDIO SET-UP", "setup_audio"),
    }
    transitions = {
        (0, NAV_DOWN): 1,
        (1, NAV_DOWN): 2,
        (2, NAV_DOWN): 0,
        (0, NAV_UP): 2,
        (1, NAV_UP): 0,
        (2, NAV_UP): 1,
        (0, NAV_RIGHT): 3,
        (1, NAV_RIGHT): 3,
        (2, NAV_RIGHT): 4,
        (3, NAV_LEFT): 1,
        (4, NAV_LEFT): 2,
        (3, NAV_DOWN): 4,
        (4, NAV_UP): 3,
    }

    class _HoverGridPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.return_calls = 0

        def get_state(self):
            return (0, 1, 198600, 147000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            # Orange sky behind banner 0 (PLAY MOVIE) to test blended-white hover detection
            img = Image.new("RGB", (720, 480), (238, 165, 60))
            dr = ImageDraw.Draw(img)
            dr.rectangle((0, 150, 720, 480), fill=(20, 35, 65))
            # Animated blue movie strip in bottom region
            sx = (self.tick * 47) % 240
            dr.rectangle((0, 310, 720, 350), fill=(30, 75, 130))
            dr.rectangle((sx, 310, sx + 120, 350), fill=(70, 130, 190))
            box, _lbl, _k = banners[self.pos]
            fill_col = (255, 238, 157) if self.pos == 0 else (245, 245, 245)
            dr.rectangle(box, fill=fill_col)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            self.pos = transitions.get((self.pos, action), self.pos)

        def return_to_path(self, nav_path: list[int]):
            self.return_calls += 1
            self.pos = 0
            for a in nav_path:
                self.navigate(a)

    def _read_hover(_img: Image.Image, box: tuple[int, int, int, int]):
        cy = (box[1] + box[3]) * 0.5
        cx = (box[0] + box[2]) * 0.5
        for b_box, lbl, kind in banners.values():
            if abs(((b_box[1] + b_box[3]) * 0.5) - cy) <= 35 and abs(((b_box[0] + b_box[2]) * 0.5) - cx) <= 60:
                return (lbl, kind)
        return None

    ai_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 20, "y": 18},
        {"label": "TRAILERS", "kind": "trailer", "x": 65, "y": 48},
        {"label": "NEXT", "kind": "other", "x": 65, "y": 80},
    ]
    hp = _HoverGridPlayer()
    recovered: list[dict[str, object]] = []
    # Even when bg_mask flips still_mode=True on root menu with ocr_lines=[], hover-banner discovery must still run
    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, (36, 19, 677, 408))):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=hp,
            cur_nav_path=[],
            active_items=ai_items,
            wanted_indices=[0, 1, 2],
            layout="grid",
            hl_idx=0,
            root_labels={"play movie", "trailers", "next"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=ai_items,
            use_still_diff=True,
            recovered_items=recovered,
            read_hover_banner=_read_hover,
            ocr_lines=[],
        )
    assert hp.return_calls <= 1
    assert paths == {0: []}
    assert len(recovered) == 1
    assert recovered[0]["label"] == "SPECIAL FEATURES"
    assert recovered[0]["kind"] == "submenu_extras"
    assert recovered[0]["moves"] == [NAV_RIGHT]

    # Single-char icon labels must never substring-match real button names
    assert dvd_menu_crawler._match_candidate_label("SPECIAL FEATURES", ["S", "PLAY MOVIE"]) is None
    assert dvd_menu_crawler._match_candidate_label("On", ["On", "Off"]) == "On"

    # Single-char badge (e.g. 'M') returned by hover reader is skipped
    banners[5] = ((570, 38, 660, 118), "M", "play_main")
    transitions[(0, NAV_LEFT)] = 5
    transitions[(5, NAV_RIGHT)] = 0
    recovered_m: list[dict[str, object]] = []
    hp2 = _HoverGridPlayer()
    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, None)):
        dvd_menu_crawler._discover_screen_button_paths(
            player=hp2,
            cur_nav_path=[],
            active_items=ai_items,
            wanted_indices=[0, 1, 2],
            layout="grid",
            hl_idx=0,
            root_labels={"play movie"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=ai_items,
            use_still_diff=True,
            recovered_items=recovered_m,
            read_hover_banner=_read_hover,
            ocr_lines=[],
        )
    assert all(r["label"] != "M" for r in recovered_m)
    assert hp2.return_calls <= 1


def test_bad_boys_special_features_m_start_mint_green_and_missed_stop(monkeypatch):
    """M-start noop on DOWN -> [LEFT] entry prefix -> mint-green white-to-color sweep + missed-stop recovery."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # Confirm pass-2 white-to-color detector ignores mid-gray-to-cyan motion (mx1=75 < 165)
    bg1 = Image.new("RGB", (320, 200), (40, 65, 75))
    bg2 = bg1.copy()
    ImageDraw.Draw(bg2).rectangle((80, 60, 180, 110), fill=(95, 200, 230))
    assert dvd_menu_crawler._detect_appearing_spu_text_color(bg1, bg2) is None

    # Special Features rows (0=M, 1=OFF, 2=BOOM, 3=DAMAGE CONTROL, 4=MUSIC VIDEOS, 5=TALENT, 6=TRAILERS, 7=PHOTO)
    rows = [
        (560, 40, 640, 100),   # 0: M diamond (persistent nav)
        (480, 114, 535, 134),  # 1: OFF
        (170, 150, 550, 174),  # 2: THE BOOM & BANG OF BAD BOYS (y=33.7%, missed by AI!)
        (170, 194, 340, 238),  # 3: DAMAGE CONTROL (y=45.0%)
        (170, 250, 350, 276),  # 4: MUSIC VIDEOS (y=54.8%)
        (170, 290, 340, 314),  # 5: TALENT FILES (y=62.9%)
        (290, 330, 560, 356),  # 6: THEATRICAL TRAILERS (y=71.5%)
        (360, 372, 565, 420),  # 7: PRODUCTION PHOTO GALLERY (y=82.5%)
    ]

    class _SfMintPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 288500, 6000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg_lum = 25 + (self.tick * 39) % 110
            img = Image.new("RGB", (720, 480), (bg_lum, bg_lum // 2, 15))
            dr = ImageDraw.Draw(img)
            # Flickering bright orange/yellow fire-spark patch in animated background
            if self.tick % 2 == 0:
                dr.rectangle((368, 116, 392, 142), fill=(255, 190, 20))
            for idx, rbox in enumerate(rows):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(rbox, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.pos == 0:
                if action == NAV_LEFT:
                    self.pos = 1
                # NAV_DOWN on M is a no-op!
                return
            if action == NAV_DOWN:
                self.pos = 1 if self.pos >= 7 else self.pos + 1
            elif action == NAV_UP:
                self.pos = 7 if self.pos <= 1 else self.pos - 1

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    sf_items = [
        {"label": "COMMENTARY", "kind": "commentary", "x": 35, "y": 13},
        {"label": "ON", "kind": "setup_audio", "x": 61, "y": 25},
        {"label": "OFF", "kind": "setup_audio", "x": 71, "y": 25},
        {"label": "DAMAGE CONTROL", "kind": "submenu_extras", "x": 31, "y": 45},
        {"label": "MUSIC VIDEOS", "kind": "extra_clip", "x": 39, "y": 55},
        {"label": "TALENT FILES", "kind": "submenu_extras", "x": 34, "y": 63},
        {"label": "THEATRICAL TRAILERS", "kind": "trailer", "x": 59, "y": 71},
        {"label": "PRODUCTION PHOTO GALLERY", "kind": "submenu_extras", "x": 64, "y": 83},
    ]
    # Note: ON/OFF/TALENT FILES/PRODUCTION PHOTO GALLERY are filtered out via _SKIP_LABEL_RE
    active = [sf_items[3], sf_items[4], sf_items[6]]
    recovered: list[dict[str, object]] = []

    def _read_missed(_img: Image.Image, box: tuple[int, int, int, int], _known: list[str]):
        cy = (box[1] + box[3]) * 50.0 / 480.0
        if 30.0 <= cy <= 37.0:
            return ("THE BOOM & BANG OF BAD BOYS", "extra_clip")
        return None

    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, None)):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfMintPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE],
            active_items=active,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_items,
            use_still_diff=True,
            read_missed_stop=_read_missed,
            recovered_items=recovered,
        )
    assert paths == {
        0: [NAV_LEFT, NAV_DOWN, NAV_DOWN],
        1: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }
    assert len(recovered) == 1
    assert recovered[0]["label"] == "THE BOOM & BANG OF BAD BOYS"
    assert recovered[0]["moves"] == [NAV_LEFT, NAV_DOWN]


def test_bad_boys_special_features_roi_mismatch_and_delayed_spark_retry(monkeypatch):
    """3-frame full-frame idle check catches above-ROI sparks; delayed in-ROI sparks trigger text_only retry."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    rows = [
        (560, 40, 640, 100),   # 0: M diamond (persistent nav)
        (480, 114, 535, 134),  # 1: OFF
        (170, 150, 550, 174),  # 2: THE BOOM & BANG OF BAD BOYS (y=33.7%, missed by AI)
        (170, 194, 340, 238),  # 3: DAMAGE CONTROL (y=45.0%)
        (170, 250, 350, 276),  # 4: MUSIC VIDEOS (y=54.8%)
        (170, 290, 340, 314),  # 5: TALENT FILES (y=62.9%)
        (290, 330, 560, 356),  # 6: THEATRICAL TRAILERS (y=71.5%)
        (360, 372, 565, 420),  # 7: PRODUCTION PHOTO GALLERY (y=82.5%)
    ]
    sf_items = [
        {"label": "DAMAGE CONTROL", "kind": "submenu_extras", "x": 31, "y": 45},
        {"label": "MUSIC VIDEOS", "kind": "extra_clip", "x": 39, "y": 55},
        {"label": "TALENT FILES", "kind": "submenu_extras", "x": 34, "y": 63},
        {"label": "THEATRICAL TRAILERS", "kind": "trailer", "x": 59, "y": 71},
        {"label": "PRODUCTION PHOTO GALLERY", "kind": "submenu_extras", "x": 64, "y": 83},
    ]
    active = [sf_items[0], sf_items[1], sf_items[3]]
    panel_roi = (153, 173, 579, 408)

    def _read_missed(_img: Image.Image, box: tuple[int, int, int, int], _known: list[str]):
        cy = (box[1] + box[3]) * 50.0 / 480.0
        if 30.0 <= cy <= 37.0:
            return ("THE BOOM & BANG OF BAD BOYS", "extra_clip")
        return None

    class _SfSparkPlayer:
        def __init__(self, spark_box: tuple[int, int, int, int], start_tick: int, stop_tick: int | None = None):
            self.pos = 0
            self.tick = 0
            self.spark_box = spark_box
            self.start_tick = start_tick
            self.stop_tick = stop_tick

        def get_state(self):
            return (0, 1, 288500, 6000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg_lum = 25 + (self.tick * 37) % 105
            img = Image.new("RGB", (720, 480), (bg_lum, bg_lum // 2, 15))
            dr = ImageDraw.Draw(img)
            in_window = self.tick >= self.start_tick and (self.stop_tick is None or self.tick <= self.stop_tick)
            if in_window and self.tick % 2 == 1:
                dr.rectangle(self.spark_box, fill=(255, 190, 20))
            for idx, rbox in enumerate(rows):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(rbox, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.pos == 0:
                if action == NAV_LEFT:
                    self.pos = 1
                return
            if action == NAV_DOWN:
                self.pos = 1 if self.pos >= 7 else self.pos + 1
            elif action == NAV_UP:
                self.pos = 7 if self.pos <= 1 else self.pos - 1

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    # (a) Above-ROI spark quiet on idle frames 1-2 (ticks 3-4), fires on 3rd idle frame (tick 5+) -> disables icon pass
    logs_a: list[str] = []
    rec_a: list[dict[str, object]] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, panel_roi)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.77)),
    ):
        paths_a = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfSparkPlayer((370, 116, 401, 137), start_tick=5),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE],
            active_items=active,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_items,
            use_still_diff=True,
            read_missed_stop=_read_missed,
            recovered_items=rec_a,
            log_cb=lambda _m, d="", _lvl="", _st="": logs_a.append(d),
        )
    assert any("allow_icon_full=False" in d for d in logs_a)
    assert paths_a == {
        0: [NAV_LEFT, NAV_DOWN, NAV_DOWN],
        1: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }
    assert [r["label"] for r in rec_a] == ["THE BOOM & BANG OF BAD BOYS"]

    # (b) Quiet during all 3 idle frames (ticks 3-5), then in-ROI spark fires on first DOWN no-op (ticks 7-11) -> text_only retry
    logs_b: list[str] = []
    rec_b: list[dict[str, object]] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, panel_roi)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.77)),
    ):
        paths_b = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfSparkPlayer((354, 180, 377, 195), start_tick=7, stop_tick=11),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE],
            active_items=active,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_items,
            use_still_diff=True,
            read_missed_stop=_read_missed,
            recovered_items=rec_b,
            log_cb=lambda _m, d="", _lvl="", _st="": logs_b.append(d),
        )
    assert any("allow_icon_roi=True" in d for d in logs_b)
    assert any("accent_retry mode=text_only" in d for d in logs_b)
    assert paths_b == {
        0: [NAV_LEFT, NAV_DOWN, NAV_DOWN],
        1: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }
    assert [r["label"] for r in rec_b] == ["THE BOOM & BANG OF BAD BOYS"]


def test_wait_after_activate_and_return_to_path_same_pgc_multicell(monkeypatch):
    """Detect animated tm jumps and frozen still cells inside the same long PGC (ln=288500)."""
    clock = {"t": 0.0}
    monkeypatch.setattr(dvd_menu_crawler.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + float(s)))

    # 1) Animated same-PGC jump: tm jumps 5000 -> 77800
    p1 = HeadlessDvdPlayer()
    p1._mp = 901
    p1._last_frame = bytes([10, 10, 10, 255]) * (p1.WIDTH * p1.HEIGHT)
    st1 = {"t": 0, "c": 1, "ln": 288500, "tm": 5000}
    p1.get_state = lambda: (st1["t"], st1["c"], st1["ln"], st1["tm"])  # type: ignore[method-assign]
    p1._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    def _nav1(act, settle_sec=0.35):
        clock["t"] += settle_sec
        if act == NAV_ACTIVATE:
            st1["tm"] = 77800
            p1._last_frame = bytes([180, 40, 20, 255]) * (p1.WIDTH * p1.HEIGHT)

    p1.navigate = _nav1  # type: ignore[method-assign]
    out1, s1, _img1 = p1.wait_after_activate(288500, "old_sig")
    assert out1 == "submenu"
    assert s1[2] == 288500
    assert s1[3] >= 77800

    # 2) Frozen still cell inside same long PGC: tm freezes at 247000
    p2 = HeadlessDvdPlayer()
    p2._mp = 902
    p2._last_frame = bytes([10, 10, 10, 255]) * (p2.WIDTH * p2.HEIGHT)
    st2 = {"t": 0, "c": 1, "ln": 288500, "tm": 8000}
    intro_calls: list[bool] = []
    p2.get_state = lambda: (st2["t"], st2["c"], st2["ln"], st2["tm"])  # type: ignore[method-assign]
    p2._skip_menu_intro_if_needed = lambda: intro_calls.append(True)  # type: ignore[method-assign]

    def _nav2(act, settle_sec=0.35):
        clock["t"] += settle_sec
        if act == NAV_ACTIVATE:
            st2["tm"] = 247000
            p2._last_frame = bytes([90, 90, 180, 255]) * (p2.WIDTH * p2.HEIGHT)

    p2.navigate = _nav2  # type: ignore[method-assign]
    out2, s2, _img2 = p2.wait_after_activate(288500, "old_sig")
    assert out2 == "submenu"
    assert s2[3] == 247000
    assert intro_calls == []

    # 3) Normal 1x playback with same frame -> unchanged
    p3 = HeadlessDvdPlayer()
    p3._mp = 903
    p3._last_frame = bytes([50, 50, 50, 255]) * (p3.WIDTH * p3.HEIGHT)
    base_sig3 = dvd_menu_crawler.frame_signature(p3.snapshot())
    t0 = clock["t"]
    p3.get_state = lambda: (0, 1, 288500, 10000 + int((clock["t"] - t0) * 1000))  # type: ignore[method-assign]
    p3.navigate = lambda _act, settle_sec=0.35: clock.__setitem__("t", clock["t"] + settle_sec)  # type: ignore[method-assign]
    out3, _s3, _img3 = p3.wait_after_activate(288500, base_sig3)
    assert out3 == "unchanged"

    # 4) Loop wrap near end of PGC (286000 -> 1500) -> unchanged
    p4 = HeadlessDvdPlayer()
    p4._mp = 904
    p4._last_frame = bytes([60, 60, 60, 255]) * (p4.WIDTH * p4.HEIGHT)
    base_sig4 = dvd_menu_crawler.frame_signature(p4.snapshot())
    st4 = {"t": 0, "c": 1, "ln": 288500, "tm": 286000}
    p4.get_state = lambda: (st4["t"], st4["c"], st4["ln"], st4["tm"])  # type: ignore[method-assign]

    def _nav4(_act, settle_sec=0.35):
        clock["t"] += settle_sec
        st4["tm"] = 1500

    p4.navigate = _nav4  # type: ignore[method-assign]
    out4, _s4, _img4 = p4.wait_after_activate(288500, base_sig4)
    assert out4 == "unchanged"

    # 5) return_to_path intra-PGC NAV_ACTIVATE skips _skip_menu_intro_if_needed on frozen still cell
    p5 = HeadlessDvdPlayer()
    p5._mp = 905
    p5.root_length_ms = 288500
    p5.root_chapter = 1
    p5._last_frame = bytes([15, 25, 35, 255]) * (p5.WIDTH * p5.HEIGHT)
    st5 = {"t": 0, "c": 1, "ln": 288500, "tm": 5000}
    intro_calls5: list[bool] = []

    class _NoopVlc:
        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

    p5._vlc = _NoopVlc()
    p5.get_state = lambda: (st5["t"], st5["c"], st5["ln"], st5["tm"])  # type: ignore[method-assign]
    p5._skip_menu_intro_if_needed = lambda: intro_calls5.append(True)  # type: ignore[method-assign]

    def _nav5(act, settle_sec=0.35):
        clock["t"] += settle_sec
        if act == NAV_ACTIVATE:
            st5["tm"] = 247000
            p5._last_frame = bytes([120, 40, 160, 255]) * (p5.WIDTH * p5.HEIGHT)

    p5.navigate = _nav5  # type: ignore[method-assign]
    p5.return_to_path([NAV_ACTIVATE])
    # Called once for root menu, NOT again after settling on frozen still cell 247000
    assert len(intro_calls5) == 1

    # 6) Uniform NTSC studio-black (16, 16, 16) + transient ln=0 mid-jump waits until real submenu frame
    p6 = HeadlessDvdPlayer()
    p6._mp = 906
    p6._last_frame = bytes([100, 80, 60, 255]) * (p6.WIDTH * p6.HEIGHT)
    old_sig6 = dvd_menu_crawler.frame_signature(p6.snapshot())
    polls6 = {"n": 0, "activated": False}

    def _get6():
        if not polls6["activated"]:
            return (0, 1, 288500, 6500)
        polls6["n"] += 1
        if polls6["n"] <= 2:
            p6._last_frame = bytes([16, 16, 16, 255]) * (p6.WIDTH * p6.HEIGHT)
            return (0, 1, 288500, 77061)
        if polls6["n"] <= 4:
            p6._last_frame = bytes([16, 16, 16, 255]) * (p6.WIDTH * p6.HEIGHT)
            return (0, 1, 0, 79615)
        p6._last_frame = bytes([90, 120, 150, 255]) * (p6.WIDTH * p6.HEIGHT)
        return (0, 1, 288500, 247000)

    def _nav6(act, settle_sec=0.35):
        clock["t"] += settle_sec
        if act == NAV_ACTIVATE:
            polls6["activated"] = True

    p6.get_state = _get6  # type: ignore[method-assign]
    p6.navigate = _nav6  # type: ignore[method-assign]
    p6._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]
    out6, s6, img6 = p6.wait_after_activate(288500, old_sig6)
    assert out6 == "submenu"
    assert s6[2] == 288500
    assert img6 is not None and not dvd_menu_crawler._is_blank_or_dark_frame(img6)


def test_bad_boys_damage_control_grid_auto_promotion(monkeypatch):
    """AI returning layout='vertical' for a 2-row screen is promoted to grid and solved via accent BFS."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    dc_boxes = {
        0: (170, 326, 320, 356),  # FIREARMS (x=39, y=71)
        1: (375, 326, 560, 356),  # PYROTECHNICS (x=68, y=71)
        2: (175, 398, 565, 426),  # THE BOOM & BANG (x=57, y=86)
    }
    moves = {
        (0, NAV_RIGHT): 1,
        (1, NAV_LEFT): 0,
        (0, NAV_DOWN): 2,
        (1, NAV_DOWN): 2,
        (2, NAV_UP): 0,
    }

    class _DcPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0
            self.ai_calls = 0

        def get_state(self):
            return (0, 1, 288500, 78000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg = 40 + (self.tick * 31) % 80
            img = Image.new("RGB", (720, 480), (bg, 20, 20))
            dr = ImageDraw.Draw(img)
            for idx, box in dc_boxes.items():
                col = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(box, fill=col)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            self.pos = moves.get((self.pos, action), self.pos)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    dc_items = [
        {"label": "FIREARMS", "kind": "extra_clip", "x": 39, "y": 71},
        {"label": "PYROTECHNICS", "kind": "extra_clip", "x": 68, "y": 71},
        {"label": "THE BOOM & BANG OF BAD BOYS", "kind": "extra_clip", "x": 57, "y": 86},
    ]
    dp = _DcPlayer()

    def _fail_hl(_i, _c):
        dp.ai_calls += 1
        return None

    with patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, None)):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=dp,
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=dc_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie"},
            identify_hl=_fail_hl,
            all_screen_items=dc_items,
            use_still_diff=True,
        )
    assert dp.ai_calls == 0
    assert paths == {0: [], 1: [NAV_RIGHT], 2: [NAV_DOWN]}


def test_bad_boys_firearms_duplicates_trailers_heading_and_crop_cancel(monkeypatch):
    """Disambiguate duplicate labels, protect trailer heading from stealing stop, and fix cancel_event NameError."""
    from PIL import ImageDraw

    # 1) normalize_extra_folder routes items under THEATRICAL TRAILERS to Trailers
    assert (
        dvd_menu_crawler.normalize_extra_folder(
            "extra_clip", "Blue Streak", None, menu_path="SPECIAL FEATURES > THEATRICAL TRAILERS > Blue Streak"
        )
        == "Trailers"
    )
    # 2) Skip labels include Talent Files, Production Photo Gallery, Audio Set-Up
    for skip_lbl in ("TALENT FILES", "PRODUCTION PHOTO GALLERY", "Photo Gallery", "AUDIO SET-UP", "Cast & Crew"):
        assert dvd_menu_crawler._SKIP_LABEL_RE.match(skip_lbl)

    # 3) Duplicate labels ("9mm Sub Machine Gun" x3) disambiguated cleanly
    colors = {"fa": (25, 25, 55), "v1": (120, 40, 40), "v2": (40, 120, 40), "v3": (40, 40, 140)}

    class _DupPlayer:
        def __init__(self):
            self.screen = "fa"
            self.cursor = 0
            self.t = 0
            self.ln = 288500

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 156000)

        def snapshot(self):
            return Image.new("RGB", (64, 48), colors[self.screen])

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE and self.screen == "fa":
                idx = self.cursor
                self.screen = ("v1", "v2", "v3")[idx]
                self.t = 16 + idx
                self.ln = 66000

        def return_to_path(self, _nav_path: list[int]):
            self.screen = "fa"
            self.cursor = 0
            self.t = 0
            self.ln = 288500

    def _dup_ai(_img: Image.Image, _mpath: str):
        return {
            "menu_type": "extras_menu",
            "menu_title": "DAMAGE CONTROL: FIREARMS",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 37},
                {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 46},
                {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 54},
            ],
        }

    entries, _screens = crawl_dvd_menus("H:\\", player_factory=_DupPlayer, ai_analyzer=_dup_ai)
    assert [e.label for e in entries] == [
        "9mm Sub Machine Gun (1)",
        "9mm Sub Machine Gun (2)",
        "9mm Sub Machine Gun (3)",
    ]
    titles = [
        DiscTitle(title_id=i, duration_sec=66, vts_number=16 + i, output_filename=f"C{i}_t0{i}.mkv", role_guess="extra")
        for i in range(3)
    ]
    map_menu_entries_to_disc_titles(entries, titles)
    assert [t.menu_label for t in titles] == [
        "9mm Sub Machine Gun (1)",
        "9mm Sub Machine Gun (2)",
        "9mm Sub Machine Gun (3)",
    ]

    # 4) Still menu where AI only emitted heading "THEATRICAL TRAILERS" (y=48%) recovers all 3 trailers
    tr_boxes = [
        (210, 108, 365, 130),  # y=24.8% "Bad Boys"
        (210, 146, 395, 168),  # y=32.7% "Men in Black"
        (210, 174, 390, 196),  # y=38.5% "Blue Streak"
    ]

    class _TrStillPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 288500, 248000)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (45, 25, 15))
            dr = ImageDraw.Draw(img)
            for idx, box in enumerate(tr_boxes):
                dr.rectangle(box, fill=(102, 210, 139) if idx == self.pos else (245, 245, 245))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % 3

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    def _read_tr(_img: Image.Image, box: tuple[int, int, int, int], _known: list[str]):
        cy = (box[1] + box[3]) * 50.0 / 480.0
        if cy < 29.0:
            return ("Bad Boys", "trailer")
        if cy < 35.5:
            return ("Men in Black", "trailer")
        return ("Blue Streak", "trailer")

    heading_only = [{"label": "THEATRICAL TRAILERS", "kind": "trailer", "x": 53, "y": 48}]
    rec_tr: list[dict[str, object]] = []
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    tr_paths = dvd_menu_crawler._discover_screen_button_paths(
        player=_TrStillPlayer(),
        cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_ACTIVATE],
        active_items=heading_only,
        wanted_indices=[0],
        layout="vertical",
        hl_idx=0,
        root_labels={"play movie"},
        identify_hl=lambda _i, _c: None,
        all_screen_items=heading_only,
        use_still_diff=True,
        read_missed_stop=_read_tr,
        recovered_items=rec_tr,
        menu_title="THEATRICAL TRAILERS",
    )
    assert tr_paths == {}
    assert [r["label"] for r in rec_tr] == ["Bad Boys", "Men in Black", "Blue Streak"]

    # 5) read_menu_button_crop_with_ai accepts cancel_event under ollama without NameError
    import threading
    with patch.object(dvd_menu_crawler, "call_ollama_chat_json", return_value={"label": "PLAY MOVIE", "kind": "play_main"}) as mock_ol:
        res = dvd_menu_crawler.read_menu_button_crop_with_ai(
            Image.new("RGB", (200, 120), (30, 30, 30)),
            (40, 40, 120, 70),
            provider="ollama",
            cancel_event=threading.Event(),
        )
    assert res == ("PLAY MOVIE", "play_main")
    assert mock_ol.call_count == 1


def test_nerd_log_debug_events_from_crawl_and_mapping():
    logs: list[tuple[str, str, str, str]] = []

    class _SimplePlayer:
        def __init__(self):
            self.t = 0
            self.ln = 40000

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 0)

        def snapshot(self):
            return Image.new("RGB", (64, 48), (10, 20, 30) if self.t == 0 else (200, 120, 50))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_ACTIVATE:
                self.t, self.ln = 1, 7110000

        def return_to_path(self, _nav_path: list[int]):
            self.t, self.ln = 0, 40000

    def _ai(_img: Image.Image, _mpath: str):
        return {
            "menu_type": "main_menu",
            "menu_title": "BAD BOYS",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "PLAY MOVIE", "kind": "play_main", "x": 20, "y": 20},
                {"label": "AUDIO SET-UP", "kind": "setup_audio", "x": 65, "y": 80},
            ],
        }

    entries, _screens = crawl_dvd_menus(
        "H:\\",
        player_factory=_SimplePlayer,
        ai_analyzer=_ai,
        log_cb=lambda h, n="", lv="info", st="system": logs.append((h, n, lv, st)),
    )
    debug_crawl = [x for x in logs if x[2] == "debug"]
    assert debug_crawl
    assert all(h and n for h, n, _lv, _st in debug_crawl)
    assert any("AUDIO SET-UP" in h for h, _n, _lv, _st in debug_crawl)

    map_logs: list[tuple[str, str, str, str]] = []
    titles = [DiscTitle(title_id=0, duration_sec=7110, vts_number=1, output_filename="A5_t00.mkv", role_guess="main_feature")]
    unmatched = DvdMenuEntry(label="Missing Clip", menu_path="Extras > Missing Clip", kind="extra_clip", duration_sec=95.0, vlc_title=9)
    map_menu_entries_to_disc_titles(
        [*entries, unmatched],
        titles,
        log_cb=lambda h, n="", lv="info", st="system": map_logs.append((h, n, lv, st)),
    )
    debug_map = [x for x in map_logs if x[2] == "debug"]
    assert any("map_hit" in n for _h, n, _lv, _st in debug_map)
    assert any("map_miss" in n for _h, n, _lv, _st in debug_map)


def test_bad_boys_damage_control_blocks_hover_banner_hijack(monkeypatch):
    """OCR matching active labels skips hover-banner probe; text-color shift aborts it even with 0 OCR."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    dc_items = [
        {"label": "FIREARMS", "kind": "submenu_extras", "x": 39, "y": 68},
        {"label": "PYROTECHNICS", "kind": "submenu_extras", "x": 65, "y": 68},
        {"label": "THE BOOM & BANG OF BAD BOYS", "kind": "extra_clip", "x": 58, "y": 86},
    ]
    dc_boxes = [
        (170, 315, 340, 345),  # 0: FIREARMS
        (385, 315, 560, 345),  # 1: PYROTECHNICS
        (180, 400, 620, 428),  # 2: THE BOOM & BANG OF BAD BOYS
    ]
    moves_tbl = {
        (0, NAV_RIGHT): 1,
        (0, NAV_DOWN): 2,
        (1, NAV_LEFT): 0,
        (1, NAV_DOWN): 2,
        (2, NAV_UP): 0,
    }

    class _DcPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 288500, 82000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg = 20 + (self.tick * 29) % 70
            img = Image.new("RGB", (720, 480), (bg, bg // 3, 10))
            dr = ImageDraw.Draw(img)
            for idx, box in enumerate(dc_boxes):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(box, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            self.pos = moves_tbl.get((self.pos, action), self.pos)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    def _fail_hover(_img, _box):
        raise AssertionError("read_hover_banner must not be called on text-highlighted submenu")

    # (a) OCR already reads wanted label text -> skips hover-banner probe entirely
    logs_a: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (58, 310, 665, 444))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.60)),
    ):
        paths_a = dvd_menu_crawler._discover_screen_button_paths(
            player=_DcPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=dc_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=dc_items,
            use_still_diff=True,
            ocr_lines=[
                {"text": "select FIREARMS or", "x": 32, "y": 72},
                {"text": "Or Play & BANG OF BAD BOYS", "x": 50, "y": 86},
            ],
            read_hover_banner=_fail_hover,
            recovered_items=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs_a.append(d),
        )
    assert not any("hover_probe" in d for d in logs_a)
    assert paths_a == {0: [], 1: [NAV_RIGHT], 2: [NAV_DOWN]}

    # (b) Even with 0 OCR lines, white-to-mint-green text shift aborts hover-banner probe
    logs_b: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (58, 310, 665, 444))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.60)),
    ):
        paths_b = dvd_menu_crawler._discover_screen_button_paths(
            player=_DcPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=dc_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=dc_items,
            use_still_diff=True,
            ocr_lines=[],
            read_hover_banner=_fail_hover,
            recovered_items=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs_b.append(d),
        )
    assert any("hover_probe_abort reason=text_color" in d for d in logs_b)
    assert paths_b == {0: [], 1: [NAV_RIGHT], 2: [NAV_DOWN]}

    # (c) Root-level hover banner whose disappearing white box overlaps red background still uses hover_banner_bfs
    class _RootHoverPlayer:
        def __init__(self):
            self.pos = 0
            self.nav_calls = 0

        def get_state(self):
            return (0, 1, 198600, 146500)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (150, 25, 25))
            dr = ImageDraw.Draw(img)
            if self.pos == 0:
                dr.rectangle((162, 55, 323, 104), fill=(245, 245, 245))
            elif self.pos == 1:
                dr.rectangle((161, 205, 323, 281), fill=(245, 245, 245))
            elif self.pos == 2:
                dr.rectangle((401, 202, 562, 288), fill=(245, 245, 245))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            self.nav_calls += 1
            if self.pos == 0 and action == NAV_DOWN:
                self.pos = 1
            elif self.pos == 1 and action == NAV_UP:
                self.pos = 0
            elif self.pos == 0 and action == NAV_RIGHT:
                self.pos = 2
            elif self.pos == 2 and action == NAV_LEFT:
                self.pos = 0

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    def _read_root_hover(_img, box):
        cy = (box[1] + box[3]) * 0.5
        cx = (box[0] + box[2]) * 0.5
        if cy < 150:
            return ("PLAY MOVIE", "play_main")
        if cx < 360:
            return ("SCENE SELECTIONS", "scenes_chapters")
        return ("SPECIAL FEATURES", "submenu_extras")

    logs_c: list[str] = []
    rec_c: list[dict[str, object]] = []
    root_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 33, "y": 10},
        {"label": "TRAILERS", "kind": "trailer", "x": 85, "y": 51},
    ]
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, (36, 19, 677, 403))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.22)),
    ):
        paths_c = dvd_menu_crawler._discover_screen_button_paths(
            player=_RootHoverPlayer(),
            cur_nav_path=[],
            active_items=root_items,
            wanted_indices=[0, 1],
            layout="grid",
            hl_idx=0,
            root_labels=set(),
            identify_hl=lambda _i, _c: None,
            all_screen_items=root_items,
            use_still_diff=True,
            ocr_lines=[],
            read_hover_banner=_read_root_hover,
            recovered_items=rec_c,
            log_cb=lambda _m, d="", _lvl="", _st="": logs_c.append(d),
        )
    assert not any("hover_probe_abort" in d for d in logs_c)
    assert any("discover_done reason=hover_banner_bfs" in d for d in logs_c)
    assert paths_c == {0: []}
    assert [r["label"] for r in rec_c] == ["SPECIAL FEATURES"]


def test_bad_boys_firearms_accent_sweep_keeps_column_with_below_outlier(monkeypatch):
    """8 vertical firearms swept with no wrap keep all 8 matches despite 1 below-right outlier caption."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    fa_boxes = [
        (328, 47, 463, 65),    # 0: 9mm Pistol (y=11.7%)
        (258, 86, 463, 107),   # 1: .45 Caliber Pistol (y=20.1%)
        (248, 128, 478, 171),  # 2: 12 Gauge Shotgun (y=31.1%)
        (188, 170, 464, 189),  # 3: 9mm Sub Machine Gun (1) (y=37.4%)
        (188, 210, 464, 231),  # 4: 9mm Sub Machine Gun (2) (y=45.9%)
        (188, 252, 464, 272),  # 5: 9mm Sub Machine Gun (3) (y=54.6%)
        (244, 294, 463, 313),  # 6: M-16 Machine Gun (y=63.2%)
        (273, 334, 462, 355),  # 7: .50 Caliber BMG (y=71.8%)
    ]
    fa_items = [
        {"label": "9mm Pistol", "kind": "extra_clip", "x": 54, "y": 10},
        {"label": ".45 Caliber Pistol", "kind": "extra_clip", "x": 50, "y": 20},
        {"label": "12 Gauge Shotgun", "kind": "extra_clip", "x": 47, "y": 29},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 37},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 46},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 54},
        {"label": "M-16 Machine Gun", "kind": "extra_clip", "x": 49, "y": 63},
        {"label": ".50 Caliber BMG", "kind": "extra_clip", "x": 40, "y": 71},
        {"label": "PYROTECHNICS", "kind": "other", "x": 74, "y": 86},
    ]

    class _FaPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 288500, 156000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg = 30 + (self.tick * 27) % 60
            img = Image.new("RGB", (720, 480), (bg, bg // 2, bg + 15))
            dr = ImageDraw.Draw(img)
            for idx, box in enumerate(fa_boxes):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(box, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN and self.pos < 7:
                self.pos += 1

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (172, 71, 665, 443))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.27)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_FaPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_ACTIVATE],
            active_items=fa_items,
            wanted_indices=list(range(9)),
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=fa_items,
            use_still_diff=True,
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("discover_done reason=accent_down_sweep" in d for d in logs)
    assert paths == {i: [NAV_DOWN] * i for i in range(8)}


def test_return_to_path_skips_still_check_on_animated_root_and_retries_stuck_replay(monkeypatch):
    """Animated root skips stale still-frame check during return_to_path and retries once if replay_act stays on root."""
    clock = {"t": 0.0}
    monkeypatch.setattr(dvd_menu_crawler.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + float(s)))

    # (a) _force_skip_still_check=True prevents _skip_menu_intro_if_needed from bailing out on _is_still_menu
    p_still = HeadlessDvdPlayer()
    p_still._mp = 701
    p_still._frame_count = 10
    p_still._root_is_animated = True
    p_still._last_frame = bytes([120, 120, 120, 255]) * (p_still.WIDTH * p_still.HEIGHT)
    p_still.get_state = lambda: (0, 1, 198600, 146000)  # type: ignore[method-assign]
    still_check_calls = {"n": 0}
    ocr_calls = {"n": 0}

    def _fake_is_still(_pl):
        still_check_calls["n"] += 1
        return True

    def _fake_ocr(_img, cancel_event=None):
        ocr_calls["n"] += 1
        return [{"text": "BAD BOYS", "x": 50, "y": 20}] * 3

    with (
        patch.object(dvd_menu_crawler, "_is_still_menu", side_effect=_fake_is_still),
        patch.object(dvd_menu_crawler, "ocr_menu_screen", side_effect=_fake_ocr),
    ):
        p_still._force_skip_still_check = True
        p_still._skip_menu_intro_if_needed()
    assert still_check_calls["n"] == 0
    assert ocr_calls["n"] >= 1

    # (a2) _root_ready_tm_ms settles animated root by timestamp with 0 OCR calls:
    #      (i) climbing 140500 -> 146200, and (ii) stale 152448 -> 140500 -> 146200 (after root_chapters)
    p_tm = HeadlessDvdPlayer()
    p_tm._mp = 703
    p_tm._frame_count = 15
    p_tm.root_length_ms = 198600
    p_tm._root_ready_tm_ms = 146500
    p_tm._force_skip_still_check = True
    p_tm._last_frame = bytes([120, 120, 120, 255]) * (p_tm.WIDTH * p_tm.HEIGHT)

    tm_seq1 = {"tm": 140500, "polls": 0}
    ocr_calls_tm = {"n": 0}

    def _get_tm_state1():
        tm_seq1["polls"] += 1
        if tm_seq1["polls"] >= 4:
            tm_seq1["tm"] = 146200
        return (0, 1, 198600, tm_seq1["tm"])

    p_tm.get_state = _get_tm_state1  # type: ignore[method-assign]
    with patch.object(
        dvd_menu_crawler,
        "ocr_menu_screen",
        side_effect=lambda *_a, **_kw: (ocr_calls_tm.__setitem__("n", ocr_calls_tm["n"] + 1) or []),
    ):
        p_tm._skip_menu_intro_if_needed()
    assert tm_seq1["tm"] == 146200
    assert tm_seq1["polls"] >= 4
    assert ocr_calls_tm["n"] == 0

    tm_seq2 = {"seq": [152448, 140500, 142000, 146200, 146200], "idx": 0}

    def _get_tm_state2():
        i = min(tm_seq2["idx"], len(tm_seq2["seq"]) - 1)
        val = tm_seq2["seq"][i]
        tm_seq2["idx"] += 1
        return (0, 1, 198600, val)

    p_tm.get_state = _get_tm_state2  # type: ignore[method-assign]
    with patch.object(
        dvd_menu_crawler,
        "ocr_menu_screen",
        side_effect=lambda *_a, **_kw: (ocr_calls_tm.__setitem__("n", ocr_calls_tm["n"] + 1) or []),
    ):
        p_tm._skip_menu_intro_if_needed()
    assert tm_seq2["idx"] >= 4
    assert ocr_calls_tm["n"] == 0

    # (b) return_to_path retries once when replay_act fails to leave animated root (ln=198600)
    class _RetryVlc:
        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, _c):
            pass

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

    p_retry = HeadlessDvdPlayer()
    p_retry._vlc = _RetryVlc()
    p_retry._mp = 702
    p_retry._frame_count = 20
    p_retry.root_length_ms = 198600
    p_retry.root_chapter = 1
    p_retry._root_is_animated = True
    state = {"ln": 198600, "tm": 139000, "act_n": 0}
    logs: list[str] = []
    p_retry._log_cb = lambda _m, d="", _lvl="", _st="": logs.append(d)
    p_retry.get_state = lambda: (0, 1, state["ln"], state["tm"])  # type: ignore[method-assign]
    p_retry.snapshot = lambda: Image.new("RGB", (64, 48), (15, 25, 45) if state["ln"] == 198600 else (180, 120, 40))  # type: ignore[method-assign]

    skip_flags: list[bool] = []
    p_retry._skip_menu_intro_if_needed = lambda: skip_flags.append(p_retry._force_skip_still_check)  # type: ignore[method-assign]

    def _nav_retry(act, settle_sec=0.35):
        clock["t"] += settle_sec
        if act == NAV_ACTIVATE:
            state["act_n"] += 1
            if state["act_n"] == 1:
                state["ln"] = 198600
                state["tm"] = 146500
            else:
                state["ln"] = 288500
                state["tm"] = 5000

    p_retry.navigate = _nav_retry  # type: ignore[method-assign]
    p_retry.return_to_path([NAV_RIGHT, NAV_ACTIVATE])
    assert state["act_n"] == 2
    assert state["ln"] == 288500
    assert any("replay_act_retry" in d for d in logs)
    assert skip_flags[0] is True
    assert p_retry._force_skip_still_check is False


def test_bad_boys_special_features_compressed_ai_y_rebuilds_from_crops(monkeypatch):
    """Compressed AI y-coords causing collision/drift trigger crop-based rebuild of accent_down_sweep."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    rows = [
        (560, 40, 640, 100),   # 0: M diamond (persistent nav)
        (496, 112, 535, 133),  # 1: OFF (y=25.5%)
        (166, 150, 561, 171),  # 2: THE BOOM & BANG OF BAD BOYS (y=33.4%)
        (168, 188, 279, 237),  # 3: DAMAGE CONTROL (y=44.3%)
        (168, 254, 345, 275),  # 4: MUSIC VIDEOS (y=55.1%)
        (167, 292, 321, 313),  # 5: TALENT FILES (y=63.0%)
        (282, 332, 561, 353),  # 6: THEATRICAL TRAILERS (y=71.4%)
        (364, 370, 561, 421),  # 7: PRODUCTION PHOTO GALLERY (y=82.4%)
    ]
    labels_by_row = {
        1: ("OFF", "setup_audio"),
        2: ("THE BOOM & BANG OF BAD BOYS", "extra_clip"),
        3: ("DAMAGE CONTROL", "submenu_extras"),
        4: ("MUSIC VIDEOS", "submenu_extras"),
        5: ("TALENT FILES", "submenu_extras"),
        6: ("THEATRICAL TRAILERS", "trailer"),
        7: ("PRODUCTION PHOTO GALLERY", "submenu_extras"),
    }

    class _SfCompressedPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 288500, 6000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg = 25 + (self.tick * 37) % 100
            img = Image.new("RGB", (720, 480), (bg, bg // 2, 15))
            dr = ImageDraw.Draw(img)
            for idx, box in enumerate(rows):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(box, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if self.pos == 0:
                if action == NAV_LEFT:
                    self.pos = 1
                return
            if action == NAV_DOWN:
                self.pos = 1 if self.pos >= 7 else self.pos + 1

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    # Exact compressed AI y-coords from task-679 (~0.67x scale)
    sf_items = [
        {"label": "ON", "kind": "setup_audio", "x": 58.0, "y": 16.8},
        {"label": "OFF", "kind": "setup_audio", "x": 65.5, "y": 16.8},
        {"label": "DAMAGE CONTROL", "kind": "submenu_extras", "x": 31.5, "y": 25.5},
        {"label": "MUSIC VIDEOS", "kind": "submenu_extras", "x": 36.0, "y": 32.0},
        {"label": "TALENT FILES", "kind": "submenu_extras", "x": 33.0, "y": 38.5},
        {"label": "THEATRICAL TRAILERS", "kind": "trailer", "x": 58.5, "y": 47.5},
        {"label": "PRODUCTION PHOTO GALLERY", "kind": "submenu_extras", "x": 64.0, "y": 55.0},
    ]
    active = [sf_items[2], sf_items[3], sf_items[5]]
    recovered: list[dict[str, object]] = []
    logs: list[str] = []

    def _read_crop(_img: Image.Image, box: tuple[int, int, int, int], _known: list[str]):
        cy = (box[1] + box[3]) * 50.0 / 480.0
        for idx, rbox in labels_by_row.items():
            rcy = (rows[idx][1] + rows[idx][3]) * 50.0 / 480.0
            if abs(cy - rcy) <= 4.0:
                return rbox
        return None

    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (169, 52, 529, 293))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.43)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfCompressedPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE],
            active_items=active,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_items,
            use_still_diff=True,
            read_missed_stop=_read_crop,
            recovered_items=recovered,
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("accent_crop_rebuild" in d for d in logs)
    assert paths == {
        0: [NAV_LEFT, NAV_DOWN, NAV_DOWN],
        1: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }
    assert [(r["label"], r["moves"]) for r in recovered] == [
        ("THE BOOM & BANG OF BAD BOYS", [NAV_LEFT, NAV_DOWN]),
    ]


def test_shared_submenu_transition_wipe_does_not_poison_visited_sigs(monkeypatch):
    """Sibling submenus sharing a non-blank transition wipe discard wipe sig on recovery so both crawl."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)
    monkeypatch.setattr(dvd_menu_crawler.sys, "platform", "win32")

    root_img = Image.new("RGB", (80, 60), (15, 25, 45))
    wipe_img = Image.new("RGB", (80, 60), (10, 20, 80))
    ImageDraw.Draw(wipe_img).ellipse((15, 10, 65, 50), fill=(40, 90, 220))
    mv_img = Image.new("RGB", (80, 60), (180, 120, 40))
    tt_img = Image.new("RGB", (80, 60), (200, 60, 30))
    vid_mv = Image.new("RGB", (80, 60), (20, 160, 90))
    vid_tt = Image.new("RGB", (80, 60), (160, 40, 140))

    assert not dvd_menu_crawler._is_blank_or_dark_frame(wipe_img)

    class _WipePlayer:
        def __init__(self):
            self._frame_count = 10
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 288500
            self.wipe_pending = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 1, self.ln, 5000 if self.screen == "root" else 247000)

        def snapshot(self):
            if self.t >= 1:
                return vid_mv if self.t == 6 else vid_tt
            if self.screen in ("mv", "tt") and self.wipe_pending:
                self.wipe_pending = False
                return wipe_img
            if self.screen == "mv":
                return mv_img
            if self.screen == "tt":
                return tt_img
            return root_img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                if self.screen == "root":
                    self.cursor = 1 if self.cursor == 0 else 0
                return
            if action == NAV_ACTIVATE:
                if self.screen == "root":
                    self.screen = "mv" if self.cursor == 0 else "tt"
                    self.cursor = 0
                    self.t = 0
                    self.ln = 288500
                    self.wipe_pending = True
                elif self.screen == "mv":
                    self.t = 6
                    self.ln = 274000
                elif self.screen == "tt":
                    self.t = 2
                    self.ln = 143000

        def return_to_path(self, nav_path: list[int]):
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 288500
            self.wipe_pending = False
            for a in nav_path:
                self.navigate(a)

    def _ai(img: Image.Image, _mpath: str):
        if img is wipe_img:
            return {"menu_type": "other", "menu_title": _mpath, "layout": "vertical", "highlighted_index": 0, "items": []}
        if img is root_img:
            return {
                "menu_type": "extras_menu",
                "menu_title": "SPECIAL FEATURES",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "MUSIC VIDEOS", "kind": "submenu_extras", "x": 40, "y": 40},
                    {"label": "THEATRICAL TRAILERS", "kind": "trailer", "x": 40, "y": 65},
                ],
            }
        if img is mv_img:
            return {
                "menu_type": "extras_menu",
                "menu_title": "MUSIC VIDEOS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [{"label": "Shy Guy", "kind": "extra_clip", "x": 45, "y": 45}],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "THEATRICAL TRAILERS",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [{"label": "Bad Boys", "kind": "trailer", "x": 45, "y": 45}],
        }

    with patch.object(
        dvd_menu_crawler,
        "ocr_menu_screen",
        return_value=[{"text": "ITEM1", "x": 50, "y": 30}, {"text": "ITEM2", "x": 50, "y": 60}],
    ):
        entries, _screens = crawl_dvd_menus(
            "H:\\",
            player_factory=_WipePlayer,
            ai_analyzer=_ai,
        )
    by_lbl = {e.label: e for e in entries}
    assert set(by_lbl) == {"Shy Guy", "Bad Boys"}
    assert by_lbl["Shy Guy"].vlc_title == 6
    assert by_lbl["Bad Boys"].vlc_title == 2
    assert by_lbl["Bad Boys"].suggested_folder == "Trailers"


def test_bad_boys_firearms_x_scoring_and_trailers_wrap_exact_rank(monkeypatch):
    """Right-side icon stops do not steal firearm rows, and drifted still-menu wrap inserts top stop."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    # (a) FIREARMS: after 8 firearm rows (x=45..55%), DOWN continues onto right-side icons (x=71..87%)
    fa_stops = [
        (328, 47, 463, 65),    # 0: 9mm Pistol (54.9%, 11.7%)
        (258, 86, 463, 107),   # 1: .45 Caliber Pistol (50.1%, 20.1%)
        (248, 128, 478, 171),  # 2: 12 Gauge Shotgun (50.4%, 31.1%)
        (188, 170, 464, 189),  # 3: 9mm Sub Machine Gun (1) (45.3%, 37.4%)
        (188, 210, 464, 231),  # 4: 9mm Sub Machine Gun (2) (45.3%, 45.9%)
        (188, 252, 464, 272),  # 5: 9mm Sub Machine Gun (3) (45.3%, 54.6%)
        (244, 294, 463, 313),  # 6: M-16 Machine Gun (49.1%, 63.2%)
        (273, 334, 462, 355),  # 7: .50 Caliber BMG (51.0%, 71.8%)
        (506, 322, 552, 354),  # 8: right-side preview/icon (73.5%, 70.4%)
        (590, 48, 657, 115),   # 9: right-side M diamond (86.6%, 17.0%)
        (487, 198, 555, 269),  # 10: right-side preview (72.4%, 48.6%)
        (478, 240, 551, 280),  # 11: right-side preview (71.5%, 54.2%)
        (507, 146, 552, 207),  # 12: right-side icon (73.5%, 36.8%)
    ]
    fa_items = [
        {"label": "9mm Pistol", "kind": "extra_clip", "x": 54, "y": 11},
        {"label": ".45 Caliber Pistol", "kind": "extra_clip", "x": 50, "y": 20},
        {"label": "12 Gauge Shotgun", "kind": "extra_clip", "x": 47, "y": 29},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 37},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 46},
        {"label": "9mm Sub Machine Gun", "kind": "extra_clip", "x": 45, "y": 54},
        {"label": "M-16 Machine Gun", "kind": "extra_clip", "x": 49, "y": 63},
        {"label": ".50 Caliber BMG", "kind": "extra_clip", "x": 40, "y": 71},
        {"label": "PYROTECHNICS", "kind": "other", "x": 74, "y": 86},
    ]

    class _FaWrapPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 288500, 156000 + self.tick * 400)

        def snapshot(self):
            self.tick += 1
            bg = 30 + (self.tick * 27) % 60
            img = Image.new("RGB", (720, 480), (bg, bg // 2, bg + 15))
            dr = ImageDraw.Draw(img)
            for idx, box in enumerate(fa_stops):
                color = (102, 210, 139) if idx == self.pos else (245, 249, 249)
                dr.rectangle(box, fill=color)
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = 9 if self.pos == 12 else self.pos + 1

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (172, 71, 665, 443))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.27)),
    ):
        fa_paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_FaWrapPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_ACTIVATE],
            active_items=fa_items,
            wanted_indices=list(range(9)),
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=fa_items,
            use_still_diff=True,
        )
    assert fa_paths == {i: [NAV_DOWN] * i for i in range(8)}

    # (b) THEATRICAL TRAILERS: still-mode wrap with drifted AI y-coords (15, 21, 27 vs actual 24.5, 27.5, 37.6)
    tt_items = [
        {"label": "Bad Boys", "kind": "trailer", "x": 40, "y": 15},
        {"label": "Men in Black", "kind": "trailer", "x": 40, "y": 21},
        {"label": "Blue Streak", "kind": "trailer", "x": 40, "y": 27},
    ]

    class _TtStillPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 288500, 248000)

        def snapshot(self):
            return Image.new("RGB", (720, 480), (40 + self.pos * 10, 20, 10))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % 3

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    locate_seq = iter([
        ("moved", (238, 105, 419, 159), None),                   # step 0 -> y=27.5% (merged box, old=None)
        ("moved", (238, 170, 403, 191), (238, 138, 419, 159)),   # step 1 -> y=37.6%
        ("moved", (304, 106, 373, 129), (238, 170, 403, 191)),   # step 2 -> wrap back to y=24.5%
    ])
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_locate_new_highlight_box", side_effect=lambda *_a, **_kw: next(locate_seq)),
    ):
        tt_paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_TtStillPlayer(),
            cur_nav_path=[NAV_RIGHT, NAV_ACTIVATE, NAV_LEFT, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=tt_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=tt_items,
            use_still_diff=True,
        )
    assert tt_paths == {0: [], 1: [NAV_DOWN], 2: [NAV_DOWN, NAV_DOWN]}


def test_return_to_path_rejects_stale_video_length_even_when_tm_jitters(monkeypatch):
    """Returning from a video (e.g. Men in Black 151000ms) must reject stale ln=151000 even if tm jitters."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    class _JitterVlc:
        def __init__(self):
            self.set_chapter_calls: list[int] = []
            self.at_root = False

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, _t):
            pass

        def libvlc_media_player_set_chapter(self, _mp, ch):
            self.set_chapter_calls.append(ch)
            self.at_root = True

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

    vlc_stub = _JitterVlc()
    p = HeadlessDvdPlayer()
    p._vlc = vlc_stub
    p._mp = 808
    p._frame_count = 0
    p.root_length_ms = 198600
    p.root_chapter = 1

    calls = {"n": 0}

    def _get_state():
        calls["n"] += 1
        if calls["n"] == 1:
            # Initial state: playing Men in Black trailer (title 3, 151000ms, tm=1261)
            return (3, 0, 151000, 1261)
        if not vlc_stub.at_root:
            # After set_title(0), libvlc reports t=0 with stale video length 151000ms and jittered tm=1259
            return (0, 0, 151000, 1259)
        return (0, 1, 198600, 146500)

    p.get_state = _get_state  # type: ignore[method-assign]
    p.snapshot = lambda: Image.new("RGB", (64, 48), (40, 40, 40))  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    logs: list[str] = []
    p._log_cb = lambda _m, d="", _lvl="", _st="": logs.append(d)
    p.return_to_path([])

    assert vlc_stub.set_chapter_calls == [1]
    assert any("strategy=root_chapters" in d for d in logs)


def test_superbad_main_menu_ignores_inverted_step0_old_box(monkeypatch):
    """Inverted step-0 noisy old_box below new_box must be dropped so still_down maps all 5 rows."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    mm_items = [
        {"label": "Play Movie", "kind": "play_main", "x": 63, "y": 55},
        {"label": "Languages", "kind": "setup_audio", "x": 63, "y": 63},
        {"label": "Scene Selections", "kind": "scenes_chapters", "x": 60, "y": 70},
        {"label": "Special Features", "kind": "submenu_extras", "x": 60, "y": 75},
        {"label": "Previews", "kind": "trailer", "x": 64, "y": 81},
    ]
    # y% centers: 55%, 61.1%, 69.0%, 75.0%, 81.0%
    row_boxes = [
        (410, 260, 495, 268),
        (404, 280, 493, 307),
        (404, 324, 480, 338),
        (400, 355, 495, 365),
        (410, 384, 486, 394),
    ]

    class _MainMenuPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 23533, 2100 + self.pos * 300)

        def snapshot(self):
            return Image.new("RGB", (720, 480), (20, 20, 20))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % 5
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % 5

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    locate_calls = {"n": 0}

    def _fake_locate(_before, _after, prev_hl_box=None, roi=None, ignore_mask=None):
        n = locate_calls["n"]
        locate_calls["n"] += 1
        if n == 0:
            # Noisy step-0 ROI diff reports old_box at y=68.6% below new_box at y=61.1%
            return ("moved", row_boxes[1], (412, 324, 471, 335))
        if n == 1:
            return ("moved", row_boxes[2], row_boxes[1])
        if n == 2:
            return ("moved", row_boxes[3], row_boxes[2])
        if n == 3:
            return ("moved", row_boxes[4], row_boxes[3])
        return ("moved", row_boxes[0], row_boxes[4])

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, (344, 241, 519, 414))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.05)),
        patch.object(dvd_menu_crawler, "_locate_new_highlight_box", side_effect=_fake_locate),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_MainMenuPlayer(),
            cur_nav_path=[],
            active_items=mm_items,
            wanted_indices=[0, 3, 4],
            layout="vertical",
            hl_idx=0,
            root_labels=set(),
            identify_hl=lambda _i, _c: "Play Movie",
            all_screen_items=mm_items,
            use_still_diff=True,
            ocr_lines=[{"text": it["label"], "x": it["x"], "y": it["y"]} for it in mm_items],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_drop_inverted_old" in d for d in logs)
    assert paths == {
        0: [],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        4: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }
    assert len({tuple(v) for v in paths.values()}) == 3


def test_locate_new_highlight_box_rejects_periodic_art_flip():
    """Small text/underline prev highlight rejects giant cartoon card flip while poster-to-poster still works."""
    from PIL import ImageDraw

    # Case A: small underline prev_hl_box + giant left-side art flip + real right-side underline
    before = Image.new("RGB", (720, 480), (190, 225, 225))
    after = before.copy()
    db = ImageDraw.Draw(before)
    da = ImageDraw.Draw(after)
    prev_box = (480, 340, 560, 350)
    db.rectangle(prev_box, fill=(220, 30, 30))
    # Giant cartoon card flip on the left (240x240 px > 5% area, > 20% height)
    db.rectangle((150, 120, 390, 360), fill=(210, 160, 90))
    da.rectangle((150, 120, 390, 360), fill=(40, 80, 180))
    # Real underline cluster on the right (115x45 px)
    real_box = (416, 362, 531, 407)
    da.rectangle((420, 380, 526, 390), fill=(220, 30, 30))

    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(
        before, after, prev_hl_box=prev_box
    )
    assert status == "moved"
    assert new_box is not None
    assert new_box[0] >= 400 and new_box[2] <= 550
    assert old_box is not None and old_box[0] >= 450

    # Case B: poster-to-poster navigation (large prev_hl_box 120x160) must keep the new large poster
    p_before = Image.new("RGB", (720, 480), (30, 30, 30))
    p_after = p_before.copy()
    ImageDraw.Draw(p_before).rectangle((100, 100, 220, 260), fill=(240, 220, 80))
    ImageDraw.Draw(p_after).rectangle((300, 100, 420, 260), fill=(240, 220, 80))
    p_status, p_new, _p_old = dvd_menu_crawler._locate_new_highlight_box(
        p_before, p_after, prev_hl_box=(100, 100, 220, 260)
    )
    assert p_status == "moved"
    assert p_new is not None
    assert p_new[0] >= 290 and p_new[2] <= 430


def test_superbad_deleted_scenes_column_aligned_y80_and_no_dup_empty_moves(monkeypatch):
    """Column-aligned 4th scene at y=80.1% is kept instead of breaking as bottom nav, mapping all 4 uniquely."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    ds_raw = [
        {"label": "Play All", "kind": "play_main", "x": 28, "y": 34, "is_persistent_nav": False},
        {"label": "Evan's House", "kind": "deleted_scene", "x": 28, "y": 41, "is_persistent_nav": False},
        {"label": "Slater Talks About His Wives", "kind": "deleted_scene", "x": 28, "y": 50, "is_persistent_nav": False},
        {"label": "The Semen Conversation", "kind": "deleted_scene", "x": 28, "y": 60, "is_persistent_nav": False},
        {"label": "Special Features", "kind": "back_or_nav", "x": 68, "y": 88, "is_persistent_nav": True},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 75, "y": 90, "is_persistent_nav": True},
    ]
    ds_active = ds_raw[:4]
    # Actual pixel red underlines: y=39.5%, 49.5%, 59.9%, 80.1% in left column x~31.7%
    ds_boxes = [
        (168, 180, 219, 199),
        (158, 222, 243, 253),
        (160, 262, 285, 313),
        (184, 362, 273, 407),
    ]

    class _DsPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 30000, 1599 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (235, 235, 240))
            ImageDraw.Draw(img).rectangle(ds_boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % 4
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % 4

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_DsPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_DOWN, NAV_ACTIVATE],
            active_items=ds_active,
            wanted_indices=[0, 1, 2, 3],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: "Play All",
            all_screen_items=ds_raw,
            use_still_diff=True,
            ocr_lines=[{"text": "SCENES", "x": 27, "y": 23}, {"text": "Menu", "x": 76, "y": 88}],
        )
    assert paths == {
        0: [],
        1: [NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_superbad_special_features_starts_on_off_and_dense_vertical_stays_vertical(monkeypatch):
    """Dense vertical list with dx stagger stays vertical and excludes skipped initial OFF stop."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    sf_raw = [
        {"label": "OFF", "kind": "setup_audio", "x": 74, "y": 15, "is_persistent_nav": False},
        {"label": "Deleted & Extended Scenes", "kind": "submenu_deleted_scenes", "x": 62, "y": 21, "is_persistent_nav": False},
        {"label": "Line-O-Rama", "kind": "extra_clip", "x": 64, "y": 27, "is_persistent_nav": False},
        {"label": "Gag Reel", "kind": "extra_clip", "x": 70, "y": 32, "is_persistent_nav": False},
        {"label": "Cop Car Confessions", "kind": "extra_clip", "x": 73, "y": 39, "is_persistent_nav": False},
        {"label": "The Making of Superbad", "kind": "extra_clip", "x": 72, "y": 46, "is_persistent_nav": False},
        {"label": "The Vag-Tastic Voyage", "kind": "extra_clip", "x": 73, "y": 53, "is_persistent_nav": False},
        {"label": "Original Table Read", "kind": "extra_clip", "x": 71, "y": 61, "is_persistent_nav": False},
        {"label": "Dancing Title Sequence", "kind": "extra_clip", "x": 74, "y": 69, "is_persistent_nav": False},
        {"label": "Pineapple Express", "kind": "trailer", "x": 54, "y": 74, "is_persistent_nav": False},
        {"label": "Previews", "kind": "trailer", "x": 62, "y": 88, "is_persistent_nav": True},
    ]
    sf_active = sf_raw[1:10]
    sf_boxes = [
        (526, 70, 541, 74),    # 0: OFF (y=15.0%)
        (424, 98, 495, 105),   # 1: Deleted & Extended Scenes (y=21.1%)
        (430, 126, 510, 134),  # 2: Line-O-Rama (y=27.1%)
        (475, 150, 540, 158),  # 3: Gag Reel (y=32.1%)
        (490, 183, 565, 191),  # 4: Cop Car Confessions (y=39.0%)
        (485, 217, 560, 225),  # 5: The Making of Superbad (y=46.0%)
        (490, 250, 565, 258),  # 6: The Vag-Tastic Voyage (y=52.9%)
        (475, 289, 555, 297),  # 7: Original Table Read (y=61.0%)
        (490, 327, 575, 335),  # 8: Dancing Title Sequence (y=69.0%)
        (360, 351, 440, 359),  # 9: Pineapple Express (y=74.0%)
        (420, 418, 480, 426),  # 10: Previews (y=87.9%)
    ]

    class _SfPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 38866, 11000 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (195, 232, 232))
            ImageDraw.Draw(img).rectangle(sf_boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(sf_boxes)
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % len(sf_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=sf_active,
            wanted_indices=list(range(len(sf_active))),
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_raw,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert not any("layout_adjust from=vertical to=grid" in d for d in logs)
    assert paths == {i: [NAV_DOWN] * (i + 1) for i in range(len(sf_active))}


def test_wait_after_activate_seeks_bumper_after_tm_advances_and_extends_transition(monkeypatch):
    """29s bumper entered at tm=0 gets sought once tm>=1000 and transitions past ln=0 to Title 1."""
    fake_now = {"t": 0.0}
    monkeypatch.setattr(dvd_menu_crawler.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(dvd_menu_crawler, "ocr_menu_screen", lambda *_a, **_kw: [])

    class _BumperVlc:
        def __init__(self):
            self.set_time_calls: list[int] = []
            self.sought = False

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_time(self, _mp, ms):
            self.set_time_calls.append(int(ms))
            self.sought = True

    vlc_stub = _BumperVlc()
    p = HeadlessDvdPlayer()
    p._vlc = vlc_stub
    p._mp = 909
    p._frame_count = 0

    def _sleep(sec: float):
        fake_now["t"] += sec

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", _sleep)

    def _get_state():
        t = fake_now["t"]
        if t < 1.5:
            return (34, 0, 29000, 0)
        if not vlc_stub.sought:
            return (34, 0, 29000, 1400)
        if t < 2.2:
            return (34, 0, 29000, 28300)
        if t < 3.5:
            return (34, 0, 0, 398)
        return (1, 0, 7112366, 0)

    p.get_state = _get_state  # type: ignore[method-assign]
    p.snapshot = lambda: Image.new("RGB", (64, 48), (90, 90, 90))  # type: ignore[method-assign]

    outcome, state, _img = p.wait_after_activate(23533, "prev_sig", expect_long_video=True)
    assert outcome == "video"
    assert state[0] == 1 and state[2] == 7112366
    assert vlc_stub.set_time_calls == [28300]


def test_return_to_path_same_length_submenu_forces_real_root_return(monkeypatch):
    """Submenu whose length equals root_length_ms must NOT short-circuit as already_at_root."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    class _SameLenVlc:
        def __init__(self):
            self.set_title_calls: list[int] = []
            self.at_root = False

        def libvlc_media_player_get_state(self, _mp):
            return 3

        def libvlc_media_player_set_title(self, _mp, t):
            self.set_title_calls.append(t)
            self.at_root = True

        def libvlc_media_player_set_chapter(self, _mp, _ch):
            pass

        def libvlc_media_player_navigate(self, _mp, _act):
            pass

    vlc_stub = _SameLenVlc()
    p = HeadlessDvdPlayer()
    p._vlc = vlc_stub
    p._mp = 707
    p._frame_count = 10
    p.root_length_ms = 23533
    p.root_chapter = 1
    root_img = Image.new("RGB", (64, 48), (220, 170, 30))
    sub_img = Image.new("RGB", (64, 48), (40, 120, 200))
    p._root_thumb_bytes = root_img.resize((16, 12)).tobytes()

    p.get_state = lambda: (0, 2, 23533, 1600)  # type: ignore[method-assign]
    p.snapshot = lambda: root_img if vlc_stub.at_root else sub_img  # type: ignore[method-assign]
    p._skip_menu_intro_if_needed = lambda: None  # type: ignore[method-assign]

    logs: list[str] = []
    p._log_cb = lambda _m, d="", _lvl="", _st="": logs.append(d)
    p.return_to_path([])

    assert vlc_stub.set_title_calls == [0]
    assert any("strategy=set_title" in d for d in logs)


def test_fuzzy_duplicate_submenu_dedupes_commentary_pgc_not_page2():
    """Fuzzy submenu dedupe catches minor OCR/AI drift + ON/OFF toggles, while allowing distinct Page 2."""
    import re

    visit1_sig = tuple(
        sorted(
            re.sub(r"[^a-z0-9]+", "", s.lower())
            for s in [
                "Commentary with Filmmakers and Cast",
                "Deleted & Extended Scenes",
                "Line-O-Rama",
                "Bag Reel",
                "Cop Car Confessions",
                "The Making of Superbad",
                "The Award-Winning Voyage",
                "Original Takes: Read 2002 Seth Reels Seth",
                "Dancing Off Sequence",
                "Pineapple Express: Exclusive First Look",
                "Previews",
                "Play Movie",
                "Main Menu",
            ]
        )
    )
    visited = {("SPECIAL FEATURES", visit1_sig)}
    visit2_sig = tuple(
        sorted(
            re.sub(r"[^a-z0-9]+", "", s.lower())
            for s in [
                "Commentary with Filmmakers and Cast",
                "ON",
                "OFF",
                "Deleted & Extended Scenes",
                "Line-of-Rama",
                "Bag Reel",
                "Cop Car Confessions",
                "The Making of Superbad",
                "The Award Show Voyage",
                "Original Trailer",
                "Reed 2002 Seth Reeds Seth",
                "Dancing with the Sequence",
                "Pineapple Express, Exclusive First Look",
                "Previews",
                "Play Movie",
                "Main Menu",
            ]
        )
    )
    page2_sig = tuple(
        sorted(
            re.sub(r"[^a-z0-9]+", "", s.lower())
            for s in [
                "Audition Tapes",
                "TV Spots",
                "Radio Interviews",
                "Photo Gallery",
                "Storyboard Comparison",
                "Main Menu",
            ]
        )
    )
    assert dvd_menu_crawler._is_fuzzy_duplicate_submenu("SPECIAL FEATURES", visit2_sig, visited) is True
    assert dvd_menu_crawler._is_fuzzy_duplicate_submenu("SPECIAL FEATURES", page2_sig, visited) is False


def test_unrotate_ocr_lines_roundtrip():
    """_unrotate_ocr_lines maps CCW-rotated OCR boxes back to original coords within ±1.5%."""
    import math

    w, h = 720.0, 480.0
    cx, cy = w * 0.5, h * 0.5
    orig_x0, orig_y0, orig_x1, orig_y1 = 60.0, 30.0, 74.0, 34.0
    for angle in (-10.0, 10.0):
        rad = math.radians(angle)
        cos_t, sin_t = math.cos(rad), math.sin(rad)
        rot_pts = []
        for px, py in (
            (orig_x0 * w / 100.0, orig_y0 * h / 100.0),
            (orig_x1 * w / 100.0, orig_y0 * h / 100.0),
            (orig_x1 * w / 100.0, orig_y1 * h / 100.0),
            (orig_x0 * w / 100.0, orig_y1 * h / 100.0),
        ):
            dx, dy = px - cx, py - cy
            rx = cx + dx * cos_t + dy * sin_t
            ry = cy - dx * sin_t + dy * cos_t
            rot_pts.append((rx * 100.0 / w, ry * 100.0 / h))
        rot_box = {
            "text": "Gag Reel",
            "x0": min(p[0] for p in rot_pts),
            "y0": min(p[1] for p in rot_pts),
            "x1": max(p[0] for p in rot_pts),
            "y1": max(p[1] for p in rot_pts),
            "x": (min(p[0] for p in rot_pts) + max(p[0] for p in rot_pts)) * 0.5,
            "y": (min(p[1] for p in rot_pts) + max(p[1] for p in rot_pts)) * 0.5,
        }
        unrot = dvd_menu_crawler._unrotate_ocr_lines([rot_box], (int(w), int(h)), angle)
        assert len(unrot) == 1
        got = unrot[0]
        assert abs(got["x"] - (orig_x0 + orig_x1) * 0.5) <= 1.5
        assert abs(got["y"] - (orig_y0 + orig_y1) * 0.5) <= 1.5


def test_locate_new_highlight_box_rejects_adjacent_art_flip_fragment():
    """Detached dot 17px right of a giant cartoon flip is rejected so the real underline wins."""
    from PIL import ImageDraw

    before = Image.new("RGB", (720, 480), (190, 225, 225))
    after = before.copy()
    db = ImageDraw.Draw(before)
    da = ImageDraw.Draw(after)
    prev_box = (488, 342, 569, 351)
    db.rectangle(prev_box, fill=(220, 30, 30))
    # Giant cartoon card flip on left (154,223,391,461)
    db.rectangle((154, 223, 391, 461), fill=(210, 160, 90))
    da.rectangle((154, 223, 391, 461), fill=(40, 80, 180))
    # Detached fragment dot 17px to the right of the giant card flip (408,224,429,251)
    da.rectangle((408, 224, 429, 251), fill=(255, 255, 255))
    # Real underline (Pineapple Express) at (416,362,531,407)
    da.rectangle((416, 380, 531, 390), fill=(220, 30, 30))

    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(
        before, after, prev_hl_box=prev_box
    )
    assert status == "moved"
    assert new_box is not None
    assert new_box[1] >= 360 and new_box[3] <= 415
    assert old_box is not None and old_box[0] >= 470


def test_superbad_special_features_narrow_off_box_skipped_despite_y_compression(monkeypatch):
    """Narrow top OFF box (bw=15px) is skipped via top_toggle_xs even when AI compresses y so it sits closer to row 1."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    sf_raw = [
        {"label": "Commentary with Filmmakers and Cast", "kind": "commentary", "x": 58, "y": 7, "is_persistent_nav": False},
        {"label": "ON", "kind": "setup_audio", "x": 63, "y": 7, "is_persistent_nav": False},
        {"label": "OFF", "kind": "setup_audio", "x": 68, "y": 7, "is_persistent_nav": False},
        {"label": "Deleted & Extended Scenes", "kind": "submenu_deleted_scenes", "x": 61, "y": 11, "is_persistent_nav": False},
        {"label": "Line-O-Rama", "kind": "extra_clip", "x": 61, "y": 15, "is_persistent_nav": False},
        {"label": "Gag Reel", "kind": "extra_clip", "x": 61, "y": 19, "is_persistent_nav": False},
        {"label": "Cop Car Confessions", "kind": "extra_clip", "x": 61, "y": 23, "is_persistent_nav": False},
        {"label": "The Making of Superbad", "kind": "extra_clip", "x": 71, "y": 33, "is_persistent_nav": False},
        {"label": "The Vag-Tastic Voyage", "kind": "extra_clip", "x": 71, "y": 48, "is_persistent_nav": False},
        {"label": "Original Table Read", "kind": "extra_clip", "x": 61, "y": 59, "is_persistent_nav": False},
        {"label": "Dancing Title Sequence", "kind": "extra_clip", "x": 75, "y": 70, "is_persistent_nav": False},
        {"label": "Pineapple Express: Exclusive First Look", "kind": "trailer", "x": 61, "y": 83, "is_persistent_nav": False},
        {"label": "Previews", "kind": "trailer", "x": 58, "y": 90, "is_persistent_nav": True},
        {"label": "Play Movie", "kind": "play_main", "x": 71, "y": 88, "is_persistent_nav": True},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 71, "y": 93, "is_persistent_nav": True},
    ]
    sf_active = sf_raw[3:12]
    # Real boxes: OFF is narrow (15px wide) at y=14.9% (closer to AI's Deleted Scenes y=11 than OFF y=7!)
    sf_boxes = [
        (526, 70, 541, 73),    # 0: OFF
        (424, 100, 455, 103),  # 1: Deleted & Extended Scenes
        (492, 120, 549, 137),  # 2: Line-O-Rama
        (524, 145, 573, 153),  # 3: Gag Reel
        (516, 186, 571, 189),  # 4: Cop Car Confessions
        (514, 208, 565, 227),  # 5: The Making of Superbad
        (482, 248, 565, 253),  # 6: The Vag-Tastic Voyage
        (474, 286, 547, 291),  # 7: Original Table Read
        (488, 342, 569, 351),  # 8: Dancing Title Sequence
        (416, 362, 531, 407),  # 9: Pineapple Express
        (420, 424, 480, 434),  # 10: Previews (y=89.4%)
    ]

    class _SfPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 38866, 11000 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (195, 232, 232))
            ImageDraw.Draw(img).rectangle(sf_boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(sf_boxes)
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % len(sf_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_SfPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=sf_active,
            wanted_indices=list(range(len(sf_active))),
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=sf_raw,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_top_toggle_skip" in d for d in logs)
    assert paths == {i: [NAV_DOWN] * (i + 1) for i in range(len(sf_active))}


def test_still_down_recovers_from_transient_periodic_art_flip_motion(monkeypatch):
    """A 1-frame periodic art flip causing 'motion' keeps still_mode=True and recovers via col_roi."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    items = [
        {"label": "Walk Hard", "kind": "trailer", "x": 31, "y": 19},
        {"label": "Talladega Nights", "kind": "trailer", "x": 31, "y": 27},
        {"label": "Reign Over Me", "kind": "trailer", "x": 31, "y": 35},
        {"label": "Vantage Point", "kind": "trailer", "x": 31, "y": 43},
    ]
    boxes = [
        (190, 90, 270, 96),
        (186, 124, 285, 131),
        (192, 164, 279, 171),
        (192, 204, 275, 211),
    ]

    class _PreviewsPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 32133, 3500 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (195, 225, 225))
            dr = ImageDraw.Draw(img)
            # Large bagpiper art flip on the right ONLY on step 2 (pos == 2)
            if self.pos == 2:
                dr.rectangle((340, 10, 680, 380), fill=(30, 120, 50))
            dr.rectangle(boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
        patch.object(dvd_menu_crawler, "_is_still_menu", return_value=True),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_PreviewsPlayer(),
            cur_nav_path=[NAV_UP, NAV_ACTIVATE],
            active_items=items,
            wanted_indices=[0, 1, 2, 3],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_col_retry" in d for d in logs)
    assert paths == {
        0: [],
        1: [NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_depth_gt_zero_false_main_menu_not_skipped_but_real_root_return_skipped(monkeypatch):
    """COP CAR CONFESSIONS mislabeled main_menu at depth=2 is crawled; real root bounce is skipped."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    class _MenuPlayer:
        def __init__(self):
            self.screen = "root"
            self.cur_t = 0
            self.cur_ln = 23533
            self.idx = 0

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.cur_t, 1, self.cur_ln, 1500)

        def snapshot(self):
            from PIL import ImageDraw

            img = Image.new("RGB", (64, 48), (20, 20, 20))
            dr = ImageDraw.Draw(img)
            if self.screen == "root":
                dr.rectangle((0, 0, 32, 48), fill=(220, 170, 30))
                dr.rectangle((32, 24, 64, 48), fill=(20, 200, 200))
            elif self.screen == "sf":
                dr.rectangle((0, 0, 64, 24), fill=(200, 80, 220))
            elif self.screen == "copcar":
                dr.rectangle((16, 0, 48, 48), fill=(80, 220, 100))
                dr.rectangle((0, 32, 64, 48), fill=(240, 240, 40))
            elif self.screen == "bounce":
                dr.rectangle((0, 0, 32, 24), fill=(240, 50, 50))
                dr.rectangle((32, 0, 64, 48), fill=(40, 80, 240))
            else:
                dr.rectangle((0, 24, 64, 48), fill=(180, 180, 180))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.idx += 1
            elif action == NAV_UP:
                self.idx = max(0, self.idx - 1)
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    self.screen = "sf"
                    self.cur_ln = 38866
                    self.idx = 0
                elif self.screen == "sf":
                    if self.idx == 0:
                        self.screen = "copcar"
                        self.cur_ln = 23533
                        self.idx = 0
                    else:
                        self.screen = "bounce"
                        self.cur_ln = 23533
                        self.idx = 0
                elif self.screen == "copcar":
                    self.cur_t = 8
                    self.cur_ln = 583000
                    self.screen = "vid"

        def return_to_path(self, nav_path: list[int]):
            self.cur_t = 0
            self.screen = "root"
            self.cur_ln = 23533
            self.idx = 0
            for mv in nav_path:
                self.navigate(mv)

    def _ai(_img, path):
        if path == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play Movie", "kind": "play_main", "x": 60, "y": 55},
                    {"label": "Special Features", "kind": "submenu_extras", "x": 60, "y": 75},
                ],
            }
        if path == "Special Features":
            return {
                "menu_type": "extras_menu",
                "menu_title": "SPECIAL FEATURES",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Cop Car Confessions", "kind": "submenu_extras", "x": 60, "y": 40},
                    {"label": "Back To Root", "kind": "submenu_extras", "x": 60, "y": 60},
                ],
            }
        if "Cop Car Confessions" in path:
            return {
                "menu_type": "main_menu",  # misclassified by LLM because of persistent Main Menu button!
                "menu_title": "COP CAR CONFESSIONS",
                "layout": "vertical",
                "highlighted_index": 0,
                "items": [
                    {"label": "Play All", "kind": "extra_clip", "x": 70, "y": 25, "is_persistent_nav": False},
                    {"label": "Craig Robinson", "kind": "extra_clip", "x": 70, "y": 35, "is_persistent_nav": False},
                    {"label": "Judd Apatow", "kind": "extra_clip", "x": 70, "y": 45, "is_persistent_nav": False},
                    {"label": "Kristen Wiig", "kind": "extra_clip", "x": 70, "y": 55, "is_persistent_nav": False},
                    {"label": "Justin Long", "kind": "extra_clip", "x": 70, "y": 65, "is_persistent_nav": False},
                    {"label": "Main Menu", "kind": "back_or_nav", "x": 70, "y": 88, "is_persistent_nav": True},
                ],
            }
        # Bounce back to root menu
        return {
            "menu_type": "main_menu",
            "menu_title": "Main Menu",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "Play Movie", "kind": "play_main", "x": 60, "y": 55},
                {"label": "Special Features", "kind": "submenu_extras", "x": 60, "y": 75},
            ],
        }

    # Test with direct root->sf->copcar path
    logs: list[str] = []

    class _DirectPlayer(_MenuPlayer):
        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.idx += 1
            elif action == NAV_UP:
                self.idx = max(0, self.idx - 1)
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    if self.idx == 0:
                        self.cur_t = 1
                        self.cur_ln = 7098000
                        self.screen = "vid"
                    else:
                        self.screen = "sf"
                        self.cur_ln = 38866
                        self.idx = 0
                elif self.screen == "sf":
                    if self.idx == 0:
                        self.screen = "copcar"
                        self.cur_ln = 23533
                        self.idx = 0
                    else:
                        self.screen = "bounce"
                        self.cur_ln = 23533
                        self.idx = 0
                elif self.screen == "copcar":
                    self.cur_t = 8
                    self.cur_ln = 583000
                    self.screen = "vid"

    active_player = _DirectPlayer()
    entries, _screens = crawl_dvd_menus(
        "H:\\",
        player_factory=lambda: active_player,
        ai_analyzer=_ai,
        highlight_identifier=lambda _i, c: c[active_player.idx] if c and 0 <= active_player.idx < len(c) else None,
        log_cb=lambda _h, n="", _lv="info", _st="": logs.append(n),
    )
    assert any("reclassify_false_main_menu" in n for n in logs)
    assert any("skip_menu_repeat path='Special Features > Back To Root'" in n for n in logs)
    assert any("Cop Car Confessions - Play All" == e.label for e in entries)


def test_locate_new_highlight_box_rejects_step0_giant_flash_when_prev_none():
    """On step 0 (prev_hl_box=None), a 195x281 giant flash is rejected in favor of the real underline."""
    from PIL import ImageDraw

    before = Image.new("RGB", (720, 480), (190, 225, 225))
    after = before.copy()
    ImageDraw.Draw(after).rectangle((420, 0, 615, 281), fill=(40, 80, 180))
    # Normal-sized red underline at bottom right (outside flash+pad=24)
    ImageDraw.Draw(after).rectangle((420, 340, 490, 350), fill=(220, 30, 30))

    status, new_box, _old_box = dvd_menu_crawler._locate_new_highlight_box(
        before, after, prev_hl_box=None
    )
    assert status == "moved"
    assert new_box is not None
    assert new_box[1] >= 330 and new_box[3] <= 360


def test_still_down_previews_tilted_strip_no_skip_and_diag_right(monkeypatch):
    """Tilted bottom strip keeps Hostel Part II without skipping onto Seinfeld or false-wrapping on diag right."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    items = [
        {"label": "Feel The Noise", "kind": "trailer", "x": 30, "y": 74},
        {"label": "Hostel Part II", "kind": "trailer", "x": 30, "y": 78},
        {"label": "Seinfeld Season 9", "kind": "trailer", "x": 30, "y": 82},
        {"label": "Resident Evil: Extinction", "kind": "trailer", "x": 30, "y": 88},
    ]
    # Actual pixel boxes: Feel The Noise (30.2%,73.6%), Hostel (26.2%,80.6%), Seinfeld (35.1%,81.1%), RE (36.0%,88.8%)
    boxes = [
        (182, 342, 253, 365),
        (160, 379, 217, 395),
        (224, 380, 281, 399),
        (224, 418, 295, 434),
    ]

    class _StripPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 32133, 7000 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (195, 225, 225))
            ImageDraw.Draw(img).rectangle(boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_StripPlayer(),
            cur_nav_path=[NAV_UP, NAV_ACTIVATE],
            active_items=items,
            wanted_indices=[0, 1, 2, 3],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=items,
            use_still_diff=True,
            ocr_lines=[],
        )
    assert paths == {
        0: [],
        1: [NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_ocr_menu_screen_deskew_rotates_1x_before_upscale(monkeypatch):
    """_maybe_deskew tries 1x rotated frame first, falling back to 2x only when 1x returns <=2 lines."""
    import json

    monkeypatch.setattr(dvd_menu_crawler.sys, "platform", "win32")
    saved_sizes: list[tuple[int, int]] = []
    orig_save = Image.Image.save

    def _spy_save(self, fp, *args, **kwargs):
        saved_sizes.append(self.size)
        return orig_save(self, fp, *args, **kwargs)

    call_idx = {"n": 0}
    hit_call = {"idx": 2}

    class _FakeStdout:
        def __init__(self, payload: str):
            self._payload = payload

        def read(self):
            return self._payload

        def close(self):
            pass

    class _FakeProc:
        def __init__(self, payload: str):
            self.returncode = 0
            self.stdout = _FakeStdout(payload)

        def poll(self):
            return 0

        def kill(self):
            pass

    def _fake_popen(*_args, **_kwargs):
        n = call_idx["n"]
        call_idx["n"] += 1
        if n == hit_call["idx"]:
            rows = [
                {"text": f"Item {i}", "x": 65.0, "y": 20.0 + i * 10.0, "x0": 55.0, "y0": 18.0 + i * 10.0, "x1": 75.0, "y1": 22.0 + i * 10.0}
                for i in range(5)
            ]
            return _FakeProc(json.dumps(rows))
        return _FakeProc("[]")

    monkeypatch.setattr(Image.Image, "save", _spy_save)
    monkeypatch.setattr(dvd_menu_crawler.subprocess, "Popen", _fake_popen)
    src = Image.new("RGB", (720, 480), (190, 225, 225))

    # (a) -10deg 1x returns 5 clean lines -> stops without upscaling rotated frame
    lines = dvd_menu_crawler.ocr_menu_screen(src, try_rotated=True)
    assert len(lines) == 5
    assert saved_sizes[:3] == [(1440, 960), (720, 480), (720, 480)]

    # (b) -10deg 1x returns empty -> falls back to -10deg 2x and succeeds
    saved_sizes.clear()
    call_idx["n"] = 0
    hit_call["idx"] = 3
    lines_2x = dvd_menu_crawler.ocr_menu_screen(src, try_rotated=True)
    assert len(lines_2x) == 5
    assert saved_sizes[:4] == [(1440, 960), (720, 480), (720, 480), (1440, 960)]


def test_analyze_menu_screen_retries_on_degenerated_string_items():
    """When Ollama emits bare placeholder strings inside items, analyze_menu_screen_with_ai retries once."""
    calls: list[dict] = []
    logs: list[str] = []

    def _fake_ollama(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {
                "menu_type": "extras_menu",
                "menu_title": "SPECIAL FEATURES",
                "layout": "vertical",
                "highlighted_index": 10,
                "highlighted_label": "Main Menu",
                "items": [
                    {"label": "ON", "kind": "setup_audio", "is_persistent_nav": False, "x": 64, "y": 8},
                    "label_hidden",
                    "label_hidden",
                    "label_hidden",
                ],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "highlighted_label": "Deleted & Extended Scenes",
            "items": [
                {"label": "Deleted & Extended Scenes", "kind": "submenu_deleted_scenes", "is_persistent_nav": False, "x": 64, "y": 19},
                {"label": "Line-O-Rama", "kind": "extra_clip", "is_persistent_nav": False, "x": 69, "y": 25},
                {"label": "Gag Reel", "kind": "extra_clip", "is_persistent_nav": False, "x": 75, "y": 30},
            ],
        }

    src = Image.new("RGB", (720, 480), (190, 225, 225))
    ocr = [{"text": f"Line {i}", "x": 70.0, "y": 20.0 + i * 10.0} for i in range(5)]
    with patch.object(dvd_menu_crawler, "call_ollama_chat_json", side_effect=_fake_ollama):
        res = dvd_menu_crawler.analyze_menu_screen_with_ai(
            src,
            menu_path="Special Features",
            ocr_lines=ocr,
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert len(calls) == 2
    assert any("ai_items_degenerated" in d for d in logs)
    assert [it["label"] for it in res["items"]] == [
        "Deleted & Extended Scenes",
        "Line-O-Rama",
        "Gag Reel",
    ]


def test_superbad_main_menu_roi_corner_leg_sway_still_down_and_bfs_fallback(monkeypatch):
    """Unmasked ROI-corner leg sway recovers in still_down_below_retry and falls back to AI in BFS."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    panel_roi = (364, 213, 548, 392)
    all_items = [
        {"label": "Play Movie", "kind": "play_main", "x": 64, "y": 51},
        {"label": "Languages", "kind": "setup_audio", "x": 65, "y": 59},
        {"label": "Scene Selections", "kind": "scenes_chapters", "x": 63, "y": 66},
        {"label": "Special Features", "kind": "submenu_extras", "x": 63, "y": 72},
        {"label": "Previews", "kind": "trailer", "x": 68, "y": 76},
    ]
    active_items = [all_items[0], all_items[3], all_items[4]]
    hl_boxes = [
        (410, 240, 505, 255),  # 0: Play Movie (y=51.6%)
        (404, 280, 493, 307),  # 1: Languages (y=61.1%)
        (412, 324, 471, 335),  # 2: Scene Selections (y=68.6%)
        (364, 342, 465, 367),  # 3: Special Features (y=73.9%)
        (455, 372, 525, 384),  # 4: Previews (y=78.8%)
    ]
    labels = [it["label"] for it in all_items]

    # (a) still_down_below_retry recovers Previews below the silhouette leg noise
    class _MainStillPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 23533, 2000 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (190, 60, 20))
            dr = ImageDraw.Draw(img)
            if self.pos >= 4:
                # Top-left ROI corner silhouette leg sway exposing bright yellow behind it (beats Previews underline)
                dr.rectangle((364, 213, 404, 263), fill=(255, 245, 180))
            dr.rectangle(hl_boxes[self.pos], fill=(245, 245, 245))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(hl_boxes)
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % len(hl_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs_a: list[str] = []
    id_calls_a = {"n": 0}
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, panel_roi)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0008)),
    ):
        paths_a = dvd_menu_crawler._discover_screen_button_paths(
            player=_MainStillPlayer(),
            cur_nav_path=[],
            active_items=active_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: (id_calls_a.__setitem__("n", id_calls_a["n"] + 1) or None),
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs_a.append(d),
        )
    assert any("still_down_below_retry" in d for d in logs_a)
    assert id_calls_a["n"] == 0
    assert paths_a == {
        0: [],
        1: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }

    # (b) BFS fallback: step 3+ only shows ROI-corner silhouette leg sway (no lower underline diff)
    class _MainBfsPlayer:
        def __init__(self):
            self.pos = 0
            self.sway_tick = 0

        def get_state(self):
            return (0, 1, 23533, 2000 + self.pos * 300)

        def snapshot(self):
            self.sway_tick += 1
            img = Image.new("RGB", (720, 480), (190, 60, 20))
            dr = ImageDraw.Draw(img)
            if self.pos >= 4:
                # Only leg sway appears at ROI top-left corner (no lower Previews underline diff)
                col = (10, 10, 10) if self.sway_tick % 2 == 0 else (245, 245, 245)
                dr.rectangle((364, 213, 379, 247), fill=col)
            else:
                dr.rectangle(hl_boxes[self.pos], fill=(245, 245, 245))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(hl_boxes)
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % len(hl_boxes)

        def return_to_path(self, nav_path: list[int]):
            self.pos = 0
            for a in nav_path:
                self.navigate(a)

    p_b = _MainBfsPlayer()
    logs_b: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, panel_roi)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0008)),
    ):
        paths_b = dvd_menu_crawler._discover_screen_button_paths(
            player=p_b,
            cur_nav_path=[],
            active_items=active_items,
            wanted_indices=[0, 1, 2],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: labels[p_b.pos],
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs_b.append(d),
        )
    assert any("bfs_roi_noise_fallback" in d for d in logs_b)
    # BFS discovers the optimal 1-step UP wrap from #0 (Play Movie) -> #4 (Previews)
    assert paths_b == {
        0: [],
        1: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        2: [NAV_UP],
    }


def test_superbad_cop_car_confessions_static_column_motion_recovery(monkeypatch):
    """Animated left fish tank triggers col_roi stillness check and recovers all 5 Cop Car Confessions items."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    all_items = [
        {"label": "Play All", "kind": "play_main", "x": 71, "y": 24},
        {"label": "Craig Robinson", "kind": "extra_clip", "x": 71, "y": 30},
        {"label": "Judd Apatow", "kind": "extra_clip", "x": 71, "y": 36},
        {"label": "Kristen Wiig", "kind": "extra_clip", "x": 73, "y": 41},
        {"label": "Justin Long", "kind": "extra_clip", "x": 75, "y": 48},
        {"label": "Special Features", "kind": "back_or_nav", "x": 61, "y": 88, "is_persistent_nav": True},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 66, "y": 94, "is_persistent_nav": True},
    ]
    active_items = all_items[:5]
    hl_boxes = [
        (522, 172, 567, 175),  # 0: Play All
        (486, 197, 585, 213),  # 1: Craig Robinson
        (500, 224, 577, 253),  # 2: Judd Apatow
        (492, 258, 553, 283),  # 3: Kristen Wiig
        (496, 300, 555, 317),  # 4: Justin Long
        (476, 400, 553, 409),  # 5: Special Features (bottom persistent nav)
    ]

    class _CopCarPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 2, 23533, 1600 + self.tick * 250)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (190, 225, 235))
            dr = ImageDraw.Draw(img)
            # Continuous animated fish-tank burst on left (~60% of frame) starting at step 2 (pos >= 3)
            if self.pos >= 3:
                col = (240, 90, 30) if self.tick % 2 == 0 else (20, 120, 220)
                dr.rectangle((20, 40, 440, 460), fill=col)
            dr.rectangle(hl_boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(hl_boxes)
            elif action == NAV_UP:
                self.pos = (self.pos - 1) % len(hl_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_CopCarPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=active_items,
            wanted_indices=[0, 1, 2, 3, 4],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_col_retry" in d and "col_still=True" in d for d in logs)
    assert paths == {i: [NAV_DOWN] * i for i in range(5)}


def test_locate_new_highlight_box_white_underline_on_colored_stripes():
    """Per-side median ring contrast avoids inverting white underlines on bright saturated stripes."""
    from PIL import ImageDraw

    before = Image.new("RGB", (720, 480), (220, 175, 20))
    db = ImageDraw.Draw(before)
    db.rectangle((0, 258, 720, 298), fill=(219, 7, 16))    # red stripe
    db.rectangle((0, 299, 720, 337), fill=(240, 125, 18))  # orange stripe
    db.rectangle((0, 338, 720, 370), fill=(116, 203, 41))  # green stripe
    after = before.copy()
    ImageDraw.Draw(before).rectangle((406, 286, 492, 294), fill=(245, 245, 245))
    ImageDraw.Draw(after).rectangle((406, 326, 492, 334), fill=(245, 245, 245))

    status, new_box, old_box = dvd_menu_crawler._locate_new_highlight_box(before, after)
    assert status == "moved"
    assert new_box is not None and 320 <= new_box[1] <= 336
    assert old_box is not None and 280 <= old_box[1] <= 296


def test_still_down_step0_underline_collision_shifts_up_on_grid(monkeypatch):
    """Colliding step-0 underline match on a grid shifts old_box up one row instead of stealing row 1."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    items = [
        {"label": "Walk Hard", "kind": "trailer", "x": 33, "y": 13},
        {"label": "Talladega Nights", "kind": "trailer", "x": 33, "y": 24},
        {"label": "Reign Over Me", "kind": "trailer", "x": 33, "y": 31},
        {"label": "Life of Brian", "kind": "trailer", "x": 58, "y": 75},
    ]
    boxes = [
        (214, 90, 267, 95),   # 0: Walk Hard (y=19.3%, closer to Talladega Nights y=24 than Walk Hard y=13!)
        (186, 120, 285, 131), # 1: Talladega Nights (y=26.1%)
        (192, 154, 279, 157), # 2: Reign Over Me (y=32.4%)
        (410, 355, 470, 365), # 3: Life of Brian (right column)
    ]

    class _GridPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 32133, 5500 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (195, 225, 225))
            ImageDraw.Draw(img).rectangle(boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % 3
            elif action == NAV_RIGHT and self.pos <= 2:
                self.pos = 3

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_GridPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=items,
            wanted_indices=[0, 1, 2, 3],
            layout="grid",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_step0_shift_up" in d for d in logs)
    assert paths[0] == []
    assert paths[1] == [NAV_DOWN]
    assert paths[2] == [NAV_DOWN, NAV_DOWN]


def test_superbad_main_menu_underline_offset_still_recovers_5th_stop_exact_rank(monkeypatch):
    """Main Menu underline ~4.5% below text still triggers below_retry for stop 5 and exact_rank alignment."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    panel_roi = (344, 241, 519, 421)
    all_items = [
        {"label": "Play Movie", "kind": "play_main", "x": 63, "y": 56},
        {"label": "Languages", "kind": "setup_audio", "x": 63, "y": 64},
        {"label": "Scene Selections", "kind": "scenes_chapters", "x": 60, "y": 70},
        {"label": "Special Features", "kind": "submenu_extras", "x": 60, "y": 76},
        {"label": "Previews", "kind": "trailer", "x": 64, "y": 81},
    ]
    hl_boxes = [
        (404, 280, 493, 307),  # 0: Play Movie (61.1%)
        (432, 325, 468, 333),  # 1: Languages (68.5%)
        (361, 341, 463, 366),  # 2: Scene Selections (73.6%)
        (361, 370, 462, 396),  # 3: Special Features (79.8%)
        (394, 400, 473, 421),  # 4: Previews (85.5%)
    ]

    class _MainOffsetPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 23533, 2000 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (190, 60, 20))
            dr = ImageDraw.Draw(img)
            if self.pos >= 4:
                # Bright silhouette leg noise box at top of ROI beating Previews underline on first pass
                dr.rectangle((344, 241, 434, 275), fill=(255, 250, 190))
            dr.rectangle(hl_boxes[self.pos], fill=(245, 245, 245))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(hl_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, panel_roi)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.005)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_MainOffsetPlayer(),
            cur_nav_path=[],
            active_items=all_items,
            wanted_indices=[0, 3, 4],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: None,
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert any("still_down_below_retry" in d for d in logs)
    assert any("discover_done reason=still_down_exact_rank" in d for d in logs)
    assert paths == {
        0: [],
        3: [NAV_DOWN, NAV_DOWN, NAV_DOWN],
        4: [NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN],
    }


def test_superbad_cop_car_confessions_mono_next_ignores_distant_main_menu(monkeypatch):
    """mono_next does not stamp distant Main Menu (y=94%) onto Kristen Wiig (y=56.4%) on Cop Car Confessions."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    all_items = [
        {"label": "Play All", "kind": "play_main", "x": 71, "y": 24},
        {"label": "Craig Robinson", "kind": "extra_clip", "x": 71, "y": 30},
        {"label": "Judd Apatow", "kind": "extra_clip", "x": 71, "y": 36},
        {"label": "Kristen Wiig", "kind": "extra_clip", "x": 73, "y": 41},
        {"label": "Justin Long", "kind": "extra_clip", "x": 75, "y": 48},
        {"label": "Special Features", "kind": "submenu_extras", "x": 68, "y": 88},
        {"label": "Main Menu", "kind": "back_or_nav", "x": 68, "y": 94},
    ]
    active_items = [*all_items[:5], all_items[6]]
    hl_boxes = [
        (522, 172, 567, 175),  # 0: Play All (36.1%)
        (486, 197, 585, 213),  # 1: Craig Robinson (42.7%)
        (500, 224, 577, 253),  # 2: Judd Apatow (49.7%)
        (493, 258, 553, 283),  # 3: Kristen Wiig (56.4%)
        (496, 300, 555, 317),  # 4: Justin Long (64.3%)
        (476, 400, 553, 409),  # 5: Special Features (84.3%)
    ]

    class _CopCarMonoPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 2, 23533, 1600 + self.pos * 300)

        def snapshot(self):
            img = Image.new("RGB", (720, 480), (190, 225, 235))
            ImageDraw.Draw(img).rectangle(hl_boxes[self.pos], fill=(220, 30, 30))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.pos = (self.pos + 1) % len(hl_boxes)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    ai_calls = {"n": 0}
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, None)),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_CopCarMonoPlayer(),
            cur_nav_path=[NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_DOWN, NAV_ACTIVATE],
            active_items=active_items,
            wanted_indices=[0, 1, 2, 3, 4],
            layout="vertical",
            hl_idx=0,
            root_labels={"play movie", "special features", "previews"},
            identify_hl=lambda _i, _c: (ai_calls.__setitem__("n", ai_calls["n"] + 1) or None),
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _m, d="", _lvl="", _st="": logs.append(d),
        )
    assert ai_calls["n"] == 0
    assert any("discover_done reason=still_down_candidate_1to1" in d for d in logs)
    assert paths == {i: [NAV_DOWN] * i for i in range(5)}


def test_commentary_kind_heading_split_before_on_off_is_filtered(monkeypatch):
    """Multi-line commentary heading split into a second kind='commentary' item before ON/OFF is skipped."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    class _SimplePlayer:
        def __init__(self):
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 51066

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 0, self.ln, 1000)

        def snapshot(self):
            from PIL import ImageDraw

            img = Image.new("RGB", (64, 48), (20, 20, 20))
            dr = ImageDraw.Draw(img)
            if self.screen == "root":
                dr.rectangle((0, 0, 64, 24), fill=(220, 180, 40))
            else:
                dr.rectangle((0, 24, 64, 48), fill=(40, 180, 220))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    self.screen = "sf"
                    self.ln = 400
                    self.cursor = 0
                elif self.screen == "sf":
                    if self.cursor == 0:
                        self.t = 2
                        self.ln = 404000
                    elif self.cursor >= 1:
                        self.t = 3
                        self.ln = 277600
                    self.screen = "vid"

        def return_to_path(self, nav_path: list[int]):
            self.screen = "root"
            self.t = 0
            self.ln = 51066
            self.cursor = 0
            for a in nav_path:
                self.navigate(a)

    def _ai(_img, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "horizontal",
                "highlighted_index": 0,
                "items": [{"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 69, "y": 87}],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "DIVERGENT - SNEAK PEEK", "kind": "trailer", "x": 43, "y": 38},
                {"label": "AUDIO COMMENTARY", "kind": "commentary", "x": 43, "y": 46},
                {"label": "DIRECTOR FRANCIS LAWRENCE PRODUCER NINA JACOBSON", "kind": "commentary", "x": 43, "y": 53},
                {"label": "ON", "kind": "setup_audio", "x": 36, "y": 58},
                {"label": "OFF", "kind": "setup_audio", "x": 41, "y": 58},
                {"label": "DELETED SCENES", "kind": "submenu_deleted_scenes", "x": 43, "y": 66},
            ],
        }

    logs: list[str] = []
    p = _SimplePlayer()
    with patch.object(dvd_menu_crawler, "ocr_menu_screen", return_value=[]):
        entries, _screens = crawl_dvd_menus(
            "H:\\",
            player_factory=lambda: p,
            ai_analyzer=_ai,
            log_cb=lambda _h, n="", _lv="info", _st="": logs.append(n),
        )
    assert any("DIRECTOR FRANCIS LAWRENCE PRODUCER NINA JACOBSON" in n and "commentary_toggle" in n for n in logs)
    assert {e.label for e in entries} == {"DIVERGENT - SNEAK PEEK", "DELETED SCENES"}


def test_ocr_menu_screen_falls_back_to_autocontrast_gray_before_deskew(monkeypatch):
    """Non-flat dark frames try autocontrast grayscale OCR before rotated deskew."""
    import json
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.sys, "platform", "win32")
    saved_sizes: list[tuple[int, int]] = []
    orig_save = Image.Image.save

    def _spy_save(self, fp, *args, **kwargs):
        saved_sizes.append(self.size)
        return orig_save(self, fp, *args, **kwargs)

    call_idx = {"n": 0}

    class _FakeStdout:
        def __init__(self, payload: str):
            self._payload = payload

        def read(self):
            return self._payload

        def close(self):
            pass

    class _FakeProc:
        def __init__(self, payload: str):
            self.returncode = 0
            self.stdout = _FakeStdout(payload)

        def poll(self):
            return 0

        def kill(self):
            pass

    def _fake_popen(*_args, **_kwargs):
        n = call_idx["n"]
        call_idx["n"] += 1
        if n == 2:
            rows = [
                {"text": f"Line {i}", "x": 45.0, "y": 25.0 + i * 10.0, "x0": 35.0, "y0": 23.0 + i * 10.0, "x1": 55.0, "y1": 27.0 + i * 10.0}
                for i in range(5)
            ]
            return _FakeProc(json.dumps(rows))
        return _FakeProc("[]")

    monkeypatch.setattr(Image.Image, "save", _spy_save)
    monkeypatch.setattr(dvd_menu_crawler.subprocess, "Popen", _fake_popen)
    src = Image.new("RGB", (720, 480), (25, 25, 25))
    ImageDraw.Draw(src).rectangle((100, 100, 400, 300), fill=(180, 180, 180))

    lines = dvd_menu_crawler.ocr_menu_screen(src, try_rotated=True)
    assert len(lines) == 5
    assert saved_sizes == [(1440, 960), (720, 480), (720, 480)]


def test_h_sweep_motion_abort_clears_stale_discovered_before_bfs(monkeypatch):
    """Aborting h_sweep on 'motion' clears stale motion-corrupted discovered entries before BFS."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    active_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 27, "y": 86},
        {"label": "SCENES", "kind": "scenes_chapters", "x": 42, "y": 86},
        {"label": "SET UP", "kind": "setup_audio", "x": 59, "y": 86},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 74, "y": 86},
    ]

    class _HorizMotionPlayer:
        def __init__(self):
            self.pos = 0

        def get_state(self):
            return (0, 1, 51066, 1000 + self.pos * 300)

        def snapshot(self):
            return Image.new("RGB", (720, 480), (20, 20, 20))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_RIGHT:
                self.pos = (self.pos + 1) % len(active_items)
            elif action == NAV_LEFT:
                self.pos = (self.pos - 1) % len(active_items)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    locate_calls = {"n": 0}

    def _fake_locate(*_args, **_kwargs):
        locate_calls["n"] += 1
        if locate_calls["n"] == 1:
            # Bogus motion box landing near SET UP (x=59%) during still h_sweep
            return ("moved", (390, 410, 460, 430), None)
        return ("motion", None, None)

    player = _HorizMotionPlayer()
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(True, (120, 380, 600, 460))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
        patch.object(dvd_menu_crawler, "_locate_new_highlight_box", side_effect=_fake_locate),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=player,
            cur_nav_path=[],
            active_items=active_items,
            wanted_indices=[0, 3],
            layout="horizontal",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _img, _cands: active_items[player.pos]["label"],
            all_screen_items=active_items,
            use_still_diff=True,
            ocr_lines=[],
        )

    assert paths[0] == []
    assert paths[3] == [NAV_RIGHT, NAV_RIGHT, NAV_RIGHT]
    assert 2 not in paths or paths[2] == [NAV_RIGHT, NAV_RIGHT]


def test_horizontal_animated_spu_underline_sweep_maps_catching_fire_main_menu(monkeypatch):
    """Animated horizontal menu with crisp white SPU underline bar inside panel_roi maps with 0 AI calls."""
    from PIL import ImageDraw

    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    active_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 27, "y": 86},
        {"label": "SCENES", "kind": "scenes_chapters", "x": 42, "y": 86},
        {"label": "SET UP", "kind": "setup_audio", "x": 57, "y": 86},
        {"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 73, "y": 86},
    ]
    hl_bars = [(144, 243), (262, 342), (374, 446), (464, 588)]

    class _CatchingFireMainPlayer:
        def __init__(self):
            self.pos = 0
            self.tick = 0

        def get_state(self):
            return (0, 1, 51066, 1000 + self.tick * 250)

        def snapshot(self):
            self.tick += 1
            img = Image.new("RGB", (720, 480), (18, 22, 28))
            dr = ImageDraw.Draw(img)
            # Animated upper video band (must be ignored by ul_roi)
            band_x = (self.tick * 67) % 520
            dr.rectangle((band_x, 80, band_x + 120, 260), fill=(240, 240, 240))
            x0, x1 = hl_bars[self.pos]
            dr.rectangle((x0, 427, x1, 429), fill=(235, 236, 241))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_RIGHT:
                self.pos = (self.pos + 1) % len(hl_bars)
            elif action == NAV_LEFT:
                self.pos = (self.pos - 1) % len(hl_bars)

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    ai_calls = {"n": 0}
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (130, 387, 595, 454))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=_CatchingFireMainPlayer(),
            cur_nav_path=[],
            active_items=active_items,
            wanted_indices=[0, 3],
            layout="horizontal",
            hl_idx=0,
            root_labels={"play movie", "special features"},
            identify_hl=lambda _i, _c: (ai_calls.__setitem__("n", ai_calls["n"] + 1) or None),
            all_screen_items=active_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _h, n="", _lv="", _st="": logs.append(n),
        )

    assert ai_calls["n"] == 0
    assert any("discover_done reason=spu_underline_horizontal" in d for d in logs)
    assert paths == {0: [], 3: [NAV_RIGHT, NAV_RIGHT, NAV_RIGHT]}


def test_commentary_block_with_other_kind_credits_and_wrapped_also_from_is_filtered(monkeypatch):
    """Multi-line commentary credits with kind='other' before ON OFF are filtered and ALSO FROM+LIONSGATE merges."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    class _CatchingFireSfPlayer:
        def __init__(self):
            self.screen = "root"
            self.cursor = 0
            self.t = 0
            self.ln = 51066

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def get_state(self):
            return (self.t, 0, self.ln, 1000)

        def snapshot(self):
            from PIL import ImageDraw

            img = Image.new("RGB", (64, 48), (20, 20, 20))
            dr = ImageDraw.Draw(img)
            if self.screen == "root":
                dr.rectangle((0, 0, 64, 24), fill=(220, 180, 40))
            else:
                dr.rectangle((0, 24, 64, 48), fill=(40, 180, 220))
            return img

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_DOWN:
                self.cursor += 1
            elif action == NAV_ACTIVATE:
                if self.screen == "root":
                    self.screen = "sf"
                    self.ln = 400
                    self.cursor = 0
                elif self.screen == "sf":
                    if self.cursor == 0:
                        self.t = 2
                        self.ln = 404000
                    elif self.cursor == 5:
                        self.t = 3
                        self.ln = 277600
                    else:
                        self.t = 5
                        self.ln = 151433
                    self.screen = "vid"

        def return_to_path(self, nav_path: list[int]):
            self.screen = "root"
            self.t = 0
            self.ln = 51066
            self.cursor = 0
            for a in nav_path:
                self.navigate(a)

    def _ai(_img, mpath: str):
        if mpath == "Main Menu":
            return {
                "menu_type": "main_menu",
                "menu_title": "Main Menu",
                "layout": "horizontal",
                "highlighted_index": 0,
                "items": [{"label": "SPECIAL FEATURES", "kind": "submenu_extras", "x": 69, "y": 87}],
            }
        return {
            "menu_type": "extras_menu",
            "menu_title": "SPECIAL FEATURES",
            "layout": "vertical",
            "highlighted_index": 0,
            "items": [
                {"label": "DIVERGENT - SNEAK PEEK", "kind": "trailer", "x": 46.9, "y": 28.6},
                {"label": "AUDIO COMMENTARY", "kind": "commentary", "x": 46.0, "y": 34.4},
                {"label": "DIRECTOR FRANCIS LAWRENCE PRODUCER", "kind": "other", "x": 48.0, "y": 38.7},
                {"label": "NINA JACOBSON", "kind": "other", "x": 43.8, "y": 43.1},
                {"label": "ON OFF", "kind": "setup_audio", "x": 40.6, "y": 46.0},
                {"label": "DELETED SCENES", "kind": "submenu_deleted_scenes", "x": 44.4, "y": 51.7},
                {"label": "ALSO FROM", "kind": "other", "x": 41.2, "y": 57.5},
                {"label": "LIONSGATE", "kind": "other", "x": 41.2, "y": 60.4},
            ],
        }

    logs: list[str] = []
    p = _CatchingFireSfPlayer()
    with patch.object(dvd_menu_crawler, "ocr_menu_screen", return_value=[]):
        entries, _screens = crawl_dvd_menus(
            "H:\\",
            player_factory=lambda: p,
            ai_analyzer=_ai,
            log_cb=lambda _h, n="", _lv="info", _st="": logs.append(n),
        )

    assert any("AUDIO COMMENTARY" in n and "commentary_toggle" in n for n in logs)
    assert any("DIRECTOR FRANCIS LAWRENCE PRODUCER" in n and "commentary_toggle" in n for n in logs)
    assert any("NINA JACOBSON" in n and "commentary_toggle" in n for n in logs)
    assert any("ON OFF" in n and "skip_kind" in n for n in logs)
    assert {e.label for e in entries} == {"DIVERGENT - SNEAK PEEK", "DELETED SCENES", "ALSO FROM LIONSGATE"}


def test_two_row_horizontal_main_menu_promotes_to_grid_for_bad_boys_2(monkeypatch):
    """A 2-row main menu labeled 'horizontal' with 2 wanted items across rows promotes to 'grid'."""
    monkeypatch.setattr(dvd_menu_crawler.time, "sleep", lambda *_: None)

    all_items = [
        {"label": "PLAY MOVIE", "kind": "play_main", "x": 27, "y": 22},
        {"label": "AUDIO SET UP", "kind": "setup_audio", "x": 49, "y": 22},
        {"label": "SUBTITLES", "kind": "setup_audio", "x": 73, "y": 22},
        {"label": "SCENE SELECTIONS", "kind": "scenes_chapters", "x": 42, "y": 87},
        {"label": "TRAILERS", "kind": "submenu_extras", "x": 65, "y": 87},
    ]

    class _BadBoys2MainPlayer:
        def __init__(self):
            # 2-row grid: row 0 = [0, 1, 2], row 1 = [3, 4]
            self.pos = 0

        def get_state(self):
            return (0, 1, 121000, 56238)

        def snapshot(self):
            return Image.new("RGB", (720, 480), (20, 20, 20))

        def navigate(self, action: int, settle_sec: float = 0.0):
            if action == NAV_RIGHT:
                if self.pos in (0, 1):
                    self.pos += 1
                elif self.pos == 2:
                    self.pos = 0
                elif self.pos == 3:
                    self.pos = 4
                else:
                    self.pos = 3
            elif action == NAV_LEFT:
                if self.pos in (1, 2):
                    self.pos -= 1
                elif self.pos == 0:
                    self.pos = 2
                elif self.pos == 4:
                    self.pos = 3
                else:
                    self.pos = 4
            elif action == NAV_DOWN:
                self.pos = 3 if self.pos in (0, 1) else (4 if self.pos == 2 else (0 if self.pos == 3 else 2))
            elif action == NAV_UP:
                self.pos = 0 if self.pos == 3 else (2 if self.pos == 4 else (3 if self.pos in (0, 1) else 4))

        def return_to_path(self, _nav_path: list[int]):
            self.pos = 0

    logs: list[str] = []
    player = _BadBoys2MainPlayer()
    with (
        patch.object(dvd_menu_crawler, "_detect_still_or_panel_roi", return_value=(False, (135, 81, 590, 448))),
        patch.object(dvd_menu_crawler, "_build_roi_bg_motion_mask", return_value=(None, 0.0)),
    ):
        paths = dvd_menu_crawler._discover_screen_button_paths(
            player=player,
            cur_nav_path=[],
            active_items=all_items,
            wanted_indices=[0, 4],
            layout="horizontal",
            hl_idx=0,
            root_labels={it["label"].lower() for it in all_items},
            identify_hl=lambda _img, _cands: all_items[player.pos]["label"],
            all_screen_items=all_items,
            use_still_diff=True,
            ocr_lines=[],
            log_cb=lambda _h, n="", _lv="", _st="": logs.append(n),
        )

    assert any("layout_adjust from=horizontal to=grid" in d for d in logs)
    assert paths[0] == []
    assert paths[4] != [NAV_RIGHT, NAV_RIGHT]
    # Replaying the discovered path from pos=0 must actually land on TRAILERS (pos=4)
    player.return_to_path([])
    for mv in paths[4]:
        player.navigate(mv)
    assert player.pos == 4











