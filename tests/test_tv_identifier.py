import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from mkvautomation.metadata_client import format_plex_movie_names, normalize_plex_edition
from mkvautomation.planner import build_tv_show_plan
from mkvautomation.subprocess_utils import NO_WINDOW_FLAGS, no_window_kwargs
from mkvautomation.tv_identifier import (
    audit_tv_show,
    build_expected_episode_names,
    identify_episode_with_gemini,
    list_tv_season_folders,
    parse_episode_filename,
)


def test_parse_episode_filename():
    s, e, title, ed, suf = parse_episode_filename(
        "Arrested Development S02E01 - The One Where Michael Leaves-B1_t00"
    )
    assert (s, e) == (2, 1)
    assert title == "The One Where Michael Leaves"
    assert ed is None
    assert suf is True

    s2, e2, title2, ed2, suf2 = parse_episode_filename(
        "Seinfeld S01E01 - The Seinfeld Chronicles (Pilot) - {edition-Alternate Episode}"
    )
    assert (s2, e2) == (1, 1)
    assert "Seinfeld Chronicles" in title2
    assert ed2 == "{edition-Alternate Episode}"
    assert suf2 is False


def test_build_expected_episode_names_sanitizes_colon():
    fname, ctitle = build_expected_episode_names(
        "Avatar: The Last Airbender", 1, 1, "The Boy in the Iceberg"
    )
    assert fname == "Avatar- The Last Airbender - S01E01 - The Boy in the Iceberg.mkv"
    assert ctitle == "Avatar: The Last Airbender - S01E01 - The Boy in the Iceberg"


def test_audit_tv_show_detects_mismatches_and_unnamed(tmp_path: Path):
    show_dir = tmp_path / "Seinfeld"
    s1 = show_dir / "Season 01"
    s1.mkdir(parents=True)

    # Create tiny synthetic MKV with wrong container title and suffix
    raw = tmp_path / "base.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=128x96:d=1",
            "-t", "1", "-c:v", "mpeg2video", str(raw),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ep1 = s1 / "Seinfeld S01E01 - The Seinfeld Chronicles-B1_t00.mkv"
    subprocess.run(
        ["mkvmerge", "-o", str(ep1), "--title", "Seinfeld S01E04 - The Robbery", str(raw)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    unnamed = s1 / "DISC1_t02.mkv"
    subprocess.run(
        ["mkvmerge", "-o", str(unnamed), str(raw)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    audit = audit_tv_show(
        show_dir,
        tmdb_episodes_by_season={
            1: [{"season_number": 1, "episode_number": 1, "name": "The Seinfeld Chronicles"}]
        },
        generate_thumbs=False,
    )
    assert audit.summary["needs_metadata_fix"] == 1
    assert audit.summary["unnamed"] == 1

    fix_ep = next(e for e in audit.episodes if e.status == "needs_metadata_fix")
    assert fix_ep.suggested_filename == "Seinfeld - S01E01 - The Seinfeld Chronicles.mkv"
    assert fix_ep.suggested_container_title == "Seinfeld - S01E01 - The Seinfeld Chronicles"


def test_identify_episode_with_gemini_mocked(tmp_path: Path):
    vid = tmp_path / "clip.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=red:s=160x120:d=5",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", "5", "-c:v", "mpeg2video", "-c:a", "ac3", str(vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "season": 1,
                                    "episode": 2,
                                    "episode_title": "The Stakeout",
                                    "confidence": "high",
                                    "reasoning": "Matched character dialogue",
                                }
                            )
                        }
                    ]
                }
            }
        ]
    }

    with patch("mkvautomation.tv_identifier.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp
        res = identify_episode_with_gemini(
            vid,
            "Seinfeld",
            [{"season_number": 1, "episode_number": 2, "name": "The Stakeout", "overview": "..."}],
            gemini_api_key="fake-key",
            duration_sec=5.0,
        )
    assert res["season"] == 1
    assert res["episode"] == 2
    assert res["episode_title"] == "The Stakeout"
    assert res["confidence"] == "high"
    post_kwargs = mock_client.post.call_args.kwargs
    assert post_kwargs.get("headers") == {"x-goog-api-key": "fake-key"}
    assert "params" not in post_kwargs


def test_no_window_kwargs_on_windows():
    import os
    kw = no_window_kwargs()
    if os.name == "nt":
        assert kw.get("creationflags") == NO_WINDOW_FLAGS
        assert NO_WINDOW_FLAGS != 0


def test_plex_naming_helpers_and_disc_flattening(tmp_path: Path):
    assert normalize_plex_edition("{edition - Original Uncut Animatic}") == "{edition-Original Uncut Animatic}"
    mf, mtitle = format_plex_movie_names("2001: A Space Odyssey", year="1968", edition="{edition - Remastered}")
    assert mf == "2001- A Space Odyssey (1968) {edition-Remastered}.mkv"
    assert mtitle == "2001: A Space Odyssey"

    ef, etitle = build_expected_episode_names(
        "Avatar: The Last Airbender", 2, 1, "The Avatar State ", edition="{edition - Uncut}"
    )
    assert ef == "Avatar- The Last Airbender - S02E01 - The Avatar State {edition-Uncut}.mkv"
    assert etitle == "Avatar: The Last Airbender - S02E01 - The Avatar State {edition-Uncut}"

    # Season folder listing, filtering, and Disc 1 flattening
    show_dir = tmp_path / "Friends"
    s1 = show_dir / "Season 01"
    s2_disc = show_dir / "Season 02" / "Disc 1"
    bts = show_dir / "Behind The Scenes"
    s1.mkdir(parents=True)
    s2_disc.mkdir(parents=True)
    bts.mkdir(parents=True)

    raw = tmp_path / "base.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=128x96:d=1", "-t", "1", "-c:v", "mpeg2video", str(raw)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    ep_s1 = s1 / "Friends - S01E01 - The Pilot.mkv"
    subprocess.run(["mkvmerge", "-o", str(ep_s1), "--title", "Friends - S01E01 - The Pilot", str(raw)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ep_s2 = s2_disc / "Friends S02E01 - Ross's New Girlfriend-B1_t00.mkv"
    subprocess.run(["mkvmerge", "-o", str(ep_s2), "--title", "Wrong", str(raw)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    seasons = list_tv_season_folders(show_dir)
    assert [s["name"] for s in seasons] == ["Season 01", "Season 02"]
    assert seasons[0]["mkv_count"] == 1
    assert seasons[1]["mkv_count"] == 1

    audit_s2 = audit_tv_show(show_dir, season_folder="Season 02", generate_thumbs=False)
    assert len(audit_s2.episodes) == 1
    assert audit_s2.episodes[0].rel_path.startswith("Season 02")

    plan = build_tv_show_plan(audit_s2)
    assert len(plan.changes) == 1
    rename_ch = plan.changes[0]
    assert rename_ch.category == "rename_and_retitle"
    assert rename_ch.params["update_title"] is True
    assert rename_ch.params["rename_file"] is True
    assert rename_ch.params["dest_path"] == str(show_dir / "Season 02" / "Friends - S02E01 - Ross's New Girlfriend.mkv")
    assert str(Path("Season 02") / "Friends - S02E01 - Ross's New Girlfriend.mkv") in rename_ch.after
