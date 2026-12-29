import base64
import subprocess
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from mkvautomation.app import create_app
from mkvautomation.thumbnails import THUMBS_DIR
from mkvautomation.title_card import (
    build_contact_sheets,
    extract_intro_frames,
    match_title_card_to_episodes,
    scan_episode_title_card,
)


def _make_synthetic_episode(tmp_path: Path, name: str = "WRONG_EP_TITLE.mkv") -> Path:
    vid = tmp_path / name
    # 6s video switching color every 2s so deduplication keeps distinct frames
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=crimson:s=320x180:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=forestgreen:s=320x180:d=2",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
            "-c:v",
            "mpeg2video",
            str(vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return vid


def test_extract_intro_frames_and_contact_sheets(tmp_path: Path):
    vid = _make_synthetic_episode(tmp_path)
    frames = extract_intro_frames(vid, window_sec=6.0, interval_sec=1.5, width=320)
    assert len(frames) >= 2
    sheets = build_contact_sheets(frames)
    assert len(sheets) == 1
    raw_bytes = base64.b64decode(sheets[0])
    assert raw_bytes.startswith(b"\xff\xd8")  # Valid JPEG


def test_match_title_card_to_episodes():
    eps = [
        {"season_number": 1, "episode_number": 1, "name": "The Boy in the Iceberg"},
        {"season_number": 2, "episode_number": 1, "name": "The Avatar State"},
        {"season_number": 2, "episode_number": 2, "name": "The Cave of Two Lovers"},
    ]
    m1 = match_title_card_to_episodes("Chapter 1: The Avatar State", eps)
    assert m1 is not None
    assert (m1["season_number"], m1["episode_number"]) == (2, 1)

    m2 = match_title_card_to_episodes("The Boy in the Iceberg", eps)
    assert m2 is not None
    assert (m2["season_number"], m2["episode_number"]) == (1, 1)

    assert match_title_card_to_episodes("Executive Producer Credits", eps) is None


def test_scan_episode_title_card_end_to_end_mocked(tmp_path: Path):
    vid = _make_synthetic_episode(tmp_path, name="MISLEADING_S99E99.mkv")
    captured: dict = {}

    def fake_ollama(**kwargs):
        captured["user_prompt"] = kwargs["user_prompt"]
        captured["images_len"] = len(kwargs["images_b64"])
        return {
            "found_title_card": True,
            "title_card_text": "Chapter 1: The Avatar State",
            "timestamp_sec": 3.0,
            "season": None,
            "episode": None,
            "episode_title": None,
            "confidence": "medium",
            "reasoning": "Read title card at 0:03",
        }

    with patch("mkvautomation.title_card.call_ollama_chat_json", side_effect=fake_ollama):
        res = scan_episode_title_card(
            vid,
            "Avatar: The Last Airbender",
            [
                {"season_number": 2, "episode_number": 1, "name": "The Avatar State"},
                {"season_number": 2, "episode_number": 2, "name": "The Cave of Two Lovers"},
            ],
            duration_sec=6.0,
            window_sec=6.0,
            interval_sec=1.5,
            obfuscate_filename=True,
        )

    assert "MISLEADING_S99E99" not in captured["user_prompt"]
    assert res["found_title_card"] is True
    assert res["season"] == 2
    assert res["episode"] == 1
    assert res["episode_title"] == "The Avatar State"
    assert res["confidence"] == "high"
    assert res["title_card_thumb"] is not None
    thumb_path = THUMBS_DIR / res["title_card_thumb"]
    assert thumb_path.is_file()
    thumb_path.unlink(missing_ok=True)


def test_api_title_card_endpoint_and_ui(tmp_path: Path):
    vid = _make_synthetic_episode(tmp_path, name="test_ep.mkv")
    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        for marker in (
            "btnTvTitleCardBatch",
            "tvTryTitleCardFirst",
            "activityResizeHandle",
            "btnMaxLogDock",
            "tvAiWorkbench",
            "tvSelectedCountPill",
            "tvBatchConfirmBar",
            "tvBatchProgressBox",
            "btnCancelTvBatch",
            "btn-heavy-scan",
        ):
            assert marker in r_idx.text

        with patch(
            "mkvautomation.app.scan_episode_title_card",
            return_value={
                "found_title_card": True,
                "title_card_text": "The Pilot",
                "timestamp_sec": 42.0,
                "title_card_thumb": None,
                "season": 1,
                "episode": 1,
                "episode_title": "The Pilot",
                "confidence": "high",
                "reasoning": "Matched",
                "provider": "ollama",
                "model": "gemma4:12b",
                "fallback_used": False,
            },
        ):
            r = client.post(
                "/api/tv/scan-title-card",
                json={"video_path": str(vid), "show_name": "Friends", "duration_sec": 6.0},
            )
            assert r.status_code == 200
            assert r.json()["season"] == 1
            assert r.json()["episode"] == 1
