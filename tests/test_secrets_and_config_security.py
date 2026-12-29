import json
import os
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from mkvautomation import config
from mkvautomation.app import create_app
from mkvautomation.metadata_client import TmdbClient
from mkvautomation.secrets import WindowsCredentialStore, redact_secrets


@pytest.mark.skipif(os.name != "nt", reason="Windows Credential Manager test only applies on Windows")
def test_windows_credential_store_roundtrip():
    prefix = f"MKVAutomationTest_{uuid.uuid4().hex}"
    store = WindowsCredentialStore(target_prefix=prefix)
    try:
        assert store.get("tmdb_api_key") == ""
        store.set("tmdb_api_key", "secret_val_1234")
        assert store.get("tmdb_api_key") == "secret_val_1234"
        store.set("tmdb_api_key", "secret_val_5678")
        assert store.get("tmdb_api_key") == "secret_val_5678"
        store.delete("tmdb_api_key")
        assert store.get("tmdb_api_key") == ""
    finally:
        store.delete("tmdb_api_key")


def test_save_config_never_writes_plaintext_keys_to_json(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg = config.AppConfig(
        movies_dir=r"F:\Movies",
        tmdb_api_key="tmdb_secret_alpha_1111",
        gemini_api_key="gemini_secret_beta_2222",
        ollama_api_key="ollama_secret_gamma_3333",
    )
    config.save_config(cfg, config_path=cfg_path)

    raw_json = cfg_path.read_text(encoding="utf-8")
    assert "tmdb_secret_alpha_1111" not in raw_json
    assert "gemini_secret_beta_2222" not in raw_json
    assert "ollama_secret_gamma_3333" not in raw_json
    assert "tmdb_api_key" not in raw_json
    assert "gemini_api_key" not in raw_json
    assert "ollama_api_key" not in raw_json

    loaded = config.load_config(config_path=cfg_path)
    assert loaded.tmdb_api_key == "tmdb_secret_alpha_1111"
    assert loaded.gemini_api_key == "gemini_secret_beta_2222"
    assert loaded.ollama_api_key == "ollama_secret_gamma_3333"


def test_legacy_plaintext_config_migrates_and_purges(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "movies_dir": r"F:\Movies",
                "tmdb_api_key": "legacy_tmdb_4444",
                "gemini_api_key": "legacy_gem_5555",
                "ollama_api_key": "legacy_oll_6666",
            }
        ),
        encoding="utf-8",
    )

    loaded = config.load_config(config_path=cfg_path)
    assert loaded.tmdb_api_key == "legacy_tmdb_4444"
    assert loaded.gemini_api_key == "legacy_gem_5555"
    assert loaded.ollama_api_key == "legacy_oll_6666"

    rewritten = cfg_path.read_text(encoding="utf-8")
    assert "legacy_tmdb_4444" not in rewritten
    assert "legacy_gem_5555" not in rewritten
    assert "legacy_oll_6666" not in rewritten
    assert "tmdb_api_key" not in rewritten


def test_api_config_never_exposes_raw_secrets_and_preserves_on_update(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", cfg_path)
    app = create_app(enable_watcher=False)

    with TestClient(app) as client:
        r_put = client.put(
            "/api/config",
            json={
                "movies_dir": r"F:\Movies",
                "tmdb_api_key": "tmdb_super_secret_7890",
            },
        )
        assert r_put.status_code == 200
        assert "tmdb_super_secret_7890" not in r_put.text
        body = r_put.json()
        assert body["tmdb_api_key"] == ""
        assert body["tmdb_api_key_configured"] is True
        assert body["tmdb_api_key_hint"] == "••••7890"

        r_get = client.get("/api/config")
        assert r_get.status_code == 200
        assert "tmdb_super_secret_7890" not in r_get.text
        get_body = r_get.json()
        assert get_body["tmdb_api_key"] == ""
        assert get_body["tmdb_api_key_configured"] is True
        assert get_body["tmdb_api_key_hint"] == "••••7890"

        # Updating non-secret field with blank tmdb_api_key must preserve existing vault key
        r_put2 = client.put(
            "/api/config",
            json={
                "movies_dir": r"D:\OtherMovies",
                "tmdb_api_key": "",
            },
        )
        assert r_put2.status_code == 200
        assert config.load_config(cfg_path).tmdb_api_key == "tmdb_super_secret_7890"

        # Explicit clear flag removes secret from vault
        r_clear = client.put(
            "/api/config",
            json={
                "movies_dir": r"D:\OtherMovies",
                "clear_tmdb_api_key": True,
            },
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["tmdb_api_key_configured"] is False
        assert config.load_config(cfg_path).tmdb_api_key == ""


def test_redact_secrets_and_tmdb_error_sanitization():
    msg = (
        "Client error '401 Unauthorized' for url "
        "'https://api.themoviedb.org/3/search/movie?api_key=MY_SECRET_321&query=Hulk' "
        "with header x-goog-api-key=AIzaFakeSecret999 and Authorization Bearer tok_abc_999"
    )
    cleaned = redact_secrets(msg)
    assert "MY_SECRET_321" not in cleaned
    assert "AIzaFakeSecret999" not in cleaned
    assert "tok_abc_999" not in cleaned
    assert "[REDACTED]" in cleaned

    req = httpx.Request(
        "GET",
        "https://api.themoviedb.org/3/search/movie?api_key=SUPER_TMDB_999&query=Hulk",
    )
    resp = httpx.Response(401, request=req)
    with patch("mkvautomation.metadata_client.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.side_effect = (
            httpx.HTTPStatusError("401 Unauthorized for url 'https://api.themoviedb.org/3/search/movie?api_key=SUPER_TMDB_999'", request=req, response=resp)
        )
        tmdb = TmdbClient("SUPER_TMDB_999")
        with pytest.raises(RuntimeError) as exc_info:
            tmdb._get("/search/movie", {"query": "Hulk"})
        assert "SUPER_TMDB_999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
