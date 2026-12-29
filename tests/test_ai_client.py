import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from mkvautomation.ai_client import (
    accumulate_ollama_ndjson_line,
    call_ollama_chat_json,
    classify_movie_extra_with_ai,
    compute_frame_timestamps,
    extract_json_object,
    normalize_ollama_base_url,
    select_ollama_num_ctx,
)
from mkvautomation.app import create_app
from mkvautomation.tv_identifier import identify_episode_with_ollama


def test_ollama_url_and_ctx_helpers(monkeypatch):
    assert normalize_ollama_base_url("http://127.0.0.1:11434/v1/") == "http://127.0.0.1:11434"
    assert normalize_ollama_base_url("") == "http://127.0.0.1:11434"

    monkeypatch.delenv("OLLAMA_NUM_CTX", raising=False)
    assert select_ollama_num_ctx(1000, False) == 8192
    assert select_ollama_num_ctx(25000, True) == 16384
    assert select_ollama_num_ctx(1000, True, image_count=20) == 16384

    ts_10 = compute_frame_timestamps(1200.0, 10)
    assert len(ts_10) == 10
    assert ts_10[0] == 12.0
    assert ts_10[-1] < 1200.0
    assert len(compute_frame_timestamps(10.0, 1)) == 1
    assert len(compute_frame_timestamps(600.0, 25)) == 20  # clamped to 20


def test_accumulate_ndjson_and_extract_json():
    st: dict = {"content": "", "thinking": "", "response": ""}
    assert accumulate_ollama_ndjson_line(st, json.dumps({"message": {"thinking": "analyzing"}})) is True
    assert accumulate_ollama_ndjson_line(st, json.dumps({"message": {"content": '{"season": 1,'}})) is True
    assert accumulate_ollama_ndjson_line(
        st,
        json.dumps({"message": {"content": ' "episode": 3}'}, "done_reason": "stop", "eval_count": 12}),
    ) is True
    assert st["done_reason"] == "stop"
    assert st["eval_count"] == 12
    assert extract_json_object(st["content"]) == {"season": 1, "episode": 3}

    fenced = 'Sure!\n```json\n{"folder": "Trailers", "suggested_title": "Trailer"}\n```'
    assert extract_json_object(fenced)["folder"] == "Trailers"


class _FakeStreamResp:
    def __init__(self, status_code: int, lines: list[str]):
        self.status_code = status_code
        self._lines = lines

    def iter_lines(self):
        return iter(self._lines)


def test_call_ollama_think_retry_and_json_repair():
    calls: list[dict] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def stream(self, method, url, headers=None, json=None):
            calls.append(json)
            if len(calls) == 1:
                # Simulate HTTP 400 rejecting think=false
                yield _FakeStreamResp(400, ['{"error":"unknown option think"}'])
            elif len(calls) == 2:
                # Simulate malformed JSON requiring 1-shot repair
                yield _FakeStreamResp(200, ['{"message":{"content":"{bad json"}}'])
            else:
                # Simulate repaired JSON
                yield _FakeStreamResp(200, ['{"message":{"content":"{\\"season\\": 2, \\"episode\\": 4}"}}'])

    logs: list[tuple] = []
    with patch("mkvautomation.ai_client.httpx.Client", _FakeClient):
        out = call_ollama_chat_json(
            base_url="http://127.0.0.1:11434",
            model="gemma4:12b",
            system_prompt="sys",
            user_prompt="user",
            log_cb=lambda h, n, lvl, st: logs.append((h, lvl, st)),
        )

    assert out == {"season": 2, "episode": 4}
    assert len(calls) == 3
    assert calls[0].get("think") is False
    assert "think" not in calls[1]
    assert any("Retrying" in h for h, _, _ in logs)


def test_identify_episode_and_classify_extra_with_ollama(tmp_path: Path):
    vid = tmp_path / "sample.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=green:s=160x120:d=3",
            "-t", "3", "-c:v", "mpeg2video", str(vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    with patch(
        "mkvautomation.tv_identifier.call_ollama_chat_json",
        return_value={
            "season": 1,
            "episode": 5,
            "episode_title": "The Stock Tip",
            "confidence": "high",
            "reasoning": "Matched opening scene",
        },
    ):
        ep_res = identify_episode_with_ollama(
            vid,
            "Seinfeld",
            [{"season_number": 1, "episode_number": 5, "name": "The Stock Tip", "overview": "..."}],
            duration_sec=3.0,
        )
    assert ep_res["provider"] == "ollama"
    assert ep_res["model"] == "gemma4:12b"
    assert ep_res["episode"] == 5

    with patch(
        "mkvautomation.ai_client.call_ollama_chat_json",
        return_value={
            "folder": "Deleted Scenes",
            "suggested_title": "Deleted Scene 1",
            "confidence": "high",
            "reasoning": "Title card visible",
        },
    ):
        ex_res = classify_movie_extra_with_ai(
            vid, "Test Movie", duration_sec=3.0, provider="ollama", ollama_model="gemma4:12b"
        )
    assert ex_res["folder"] == "Deleted Scenes"
    assert ex_res["suggested_title"] == "Deleted Scene 1"
    assert ex_res["provider"] == "ollama"


def test_api_ollama_endpoints_and_ui():
    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "Local LLM" in r_idx.text
        assert "gemma4:12b" in r_idx.text
        assert "tvSeasonSelect" in r_idx.text
        assert "tvAiFrameCount" in r_idx.text
        assert "tvAiObfuscate" in r_idx.text
        assert "movieAiFrameCount" in r_idx.text
        assert "movieAiObfuscate" in r_idx.text

        with patch(
            "mkvautomation.app.list_ollama_models",
            return_value=[{"name": "gemma4:12b", "parameter_size": "11.9B"}],
        ):
            r_models = client.get("/api/ai/ollama-models")
            assert r_models.status_code == 200
            assert r_models.json()["models"][0]["name"] == "gemma4:12b"

        with patch(
            "mkvautomation.app.test_ollama_connection",
            return_value={"ok": True, "message": "Connected", "models": []},
        ):
            r_test = client.post("/api/ai/test", json={"provider": "ollama"})
            assert r_test.status_code == 200
            assert r_test.json()["ok"] is True


def test_obfuscate_filename_hides_name_from_ai_prompt(tmp_path: Path):
    vid = tmp_path / "SECRET_WRONG_EPISODE_S99E99.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=blue:s=160x120:d=3", "-t", "3", "-c:v", "mpeg2video", str(vid)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    captured: dict = {}

    def fake_ollama(**kwargs):
        captured["user_prompt"] = kwargs["user_prompt"]
        captured["img_count"] = len(kwargs["images_b64"])
        return {"season": 1, "episode": 1, "episode_title": "Pilot", "confidence": "high", "reasoning": "ok"}

    with patch("mkvautomation.tv_identifier.call_ollama_chat_json", side_effect=fake_ollama):
        identify_episode_with_ollama(
            vid,
            "Seinfeld",
            [{"season_number": 1, "episode_number": 1, "name": "Pilot", "overview": "..."}],
            duration_sec=3.0,
            frame_count=2,
            obfuscate_filename=True,
        )
    assert "SECRET_WRONG_EPISODE_S99E99" not in captured["user_prompt"]
    assert "video_file.mkv" in captured["user_prompt"]
    assert captured["img_count"] == 2
