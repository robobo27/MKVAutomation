"""Configuration management for MKVAutomation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field

from mkvautomation.secrets import (
    SECRET_FIELDS,
    DictSecretStore,
    DpapiFileSecretStore,
    SecretStore,
    WindowsCredentialStore,
    mask_secret_hint,
)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Return PyInstaller _MEIPASS directory when frozen, else repository root."""
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen() and meipass:
        return Path(meipass)
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    """Return writable user data directory for config, cache, and history."""
    env_dir = os.environ.get("MKVAUTOMATION_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if is_frozen():
        if os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
            return base / "MKVAutomation"
        return Path.home() / ".local" / "share" / "MKVAutomation"
    return Path(__file__).resolve().parents[2]


BASE_DIR = get_data_dir()
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_CACHE_DIR = BASE_DIR / ".cache"
DEFAULT_HISTORY_PATH = BASE_DIR / "history.jsonl"
_PROD_CONFIG_PATH = DEFAULT_CONFIG_PATH.resolve()


def _default_secret_store(config_path: Path) -> SecretStore:
    if os.name == "nt":
        if config_path.resolve() == _PROD_CONFIG_PATH:
            return WindowsCredentialStore(target_prefix="MKVAutomation")
        return DpapiFileSecretStore(config_path.parent / ".secrets.dpapi")
    return DictSecretStore()


def _resolve_exe(preferred: str, fallback_cmd: str) -> str:
    if preferred and Path(preferred).exists():
        return preferred
    found = shutil.which(fallback_cmd)
    return found or preferred


class AppConfig(BaseModel):
    """Application settings persisted in config.json."""

    makemkvcon_path: str = Field(
        default_factory=lambda: _resolve_exe(
            r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe", "makemkvcon64"
        )
    )
    mkvmerge_path: str = Field(
        default_factory=lambda: _resolve_exe(
            r"C:\Program Files\MKVToolNix\mkvmerge.exe", "mkvmerge"
        )
    )
    mkvpropedit_path: str = Field(
        default_factory=lambda: _resolve_exe(
            r"C:\Program Files\MKVToolNix\mkvpropedit.exe", "mkvpropedit"
        )
    )
    mkvextract_path: str = Field(
        default_factory=lambda: _resolve_exe(
            r"C:\Program Files\MKVToolNix\mkvextract.exe", "mkvextract"
        )
    )
    ffmpeg_path: str = Field(default_factory=lambda: _resolve_exe("", "ffmpeg") or "ffmpeg")
    ffprobe_path: str = Field(default_factory=lambda: _resolve_exe("", "ffprobe") or "ffprobe")
    vlc_path: str = Field(
        default_factory=lambda: _resolve_exe(
            r"C:\Program Files\VideoLAN\VLC\vlc.exe", "vlc"
        )
    )
    movies_dir: str = r"F:\Movies"
    tv_dir: str = r"F:\TV"
    staging_dir: str = r"F:\_MKVStaging"
    tmdb_api_key: str = ""
    ai_provider: str = "ollama"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "gemma4:12b"
    ollama_api_key: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    auto_open_browser_on_disc: bool = True
    auto_scan_on_disc: bool = True
    auto_rip_on_disc: bool = False
    disc_scan_timeout_sec: int = 600
    disc_max_runtime_sec: int = 10800
    host: str = "0.0.0.0"
    port: int = 3100
    public_url: str = "http://desktop.local:3100"


def load_config(
    config_path: Path | None = None,
    secret_store: SecretStore | None = None,
) -> AppConfig:
    """Load non-secret config from JSON, migrate legacy plaintext keys, and read secrets from OS vault."""
    effective_path = config_path if config_path is not None else DEFAULT_CONFIG_PATH
    store = secret_store if secret_store is not None else _default_secret_store(effective_path)

    data: dict[str, Any] = {}
    if effective_path.exists():
        try:
            loaded = json.loads(effective_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    had_legacy_secrets = any(field in data for field in SECRET_FIELDS)
    if had_legacy_secrets:
        for field in SECRET_FIELDS:
            legacy_val = str(data.get(field) or "").strip()
            if legacy_val and not store.get(field):
                store.set(field, legacy_val)
            data.pop(field, None)
        try:
            effective_path.parent.mkdir(parents=True, exist_ok=True)
            effective_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    cfg = AppConfig(**{k: v for k, v in data.items() if k not in SECRET_FIELDS})
    cfg.tmdb_api_key = store.get("tmdb_api_key") or os.environ.get("TMDB_API_KEY", "").strip()
    cfg.gemini_api_key = store.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "").strip()
    cfg.ollama_api_key = store.get("ollama_api_key") or os.environ.get("OLLAMA_API_KEY", "").strip()

    if os.environ.get("OLLAMA_BASE_URL"):
        cfg.ollama_base_url = os.environ["OLLAMA_BASE_URL"].strip()
    if os.environ.get("OLLAMA_MODEL"):
        cfg.ollama_model = os.environ["OLLAMA_MODEL"].strip()
    return cfg


def save_config(
    cfg: AppConfig,
    config_path: Path | None = None,
    secret_store: SecretStore | None = None,
) -> AppConfig:
    """Persist API keys into OS vault and non-secret preferences into config.json."""
    effective_path = config_path if config_path is not None else DEFAULT_CONFIG_PATH
    store = secret_store if secret_store is not None else _default_secret_store(effective_path)

    for field in SECRET_FIELDS:
        val = str(getattr(cfg, field, "") or "").strip()
        setattr(cfg, field, val)
        store.set(field, val)

    effective_path.parent.mkdir(parents=True, exist_ok=True)
    clean_data = cfg.model_dump(exclude=set(SECRET_FIELDS))
    effective_path.write_text(json.dumps(clean_data, indent=2), encoding="utf-8")
    return cfg


def to_public_config_dict(
    cfg: AppConfig,
    config_path: Path | None = None,
    secret_store: SecretStore | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe config dict with raw secrets removed and masked hints included."""
    effective_path = config_path if config_path is not None else DEFAULT_CONFIG_PATH
    store = secret_store if secret_store is not None else _default_secret_store(effective_path)
    out = cfg.model_dump()
    for field in SECRET_FIELDS:
        raw = str(out.get(field) or "").strip()
        out[field] = ""
        out[f"{field}_configured"] = bool(raw)
        out[f"{field}_hint"] = mask_secret_hint(raw)
    out["secret_storage_backend"] = store.backend_name
    out["config_path"] = str(effective_path)
    return out
