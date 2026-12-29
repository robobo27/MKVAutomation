# MKVAutomation

Automated Windows optical disc ripper, Plex library organizer, metadata tagger, and TV episode identifier with a local web UI and system tray integration.

MKVAutomation scans DVDs and Blu-rays via MakeMKV, headlessly crawls disc menus using VLC + OCR + AI vision to map titles to their real menu names and Plex extras folders, and performs a single-pass rip, track-flagging, container retitling, and folder sort.

---

## Screenshots

### Full Disc Workflow (*Bad Boys II* DVD)

![MKVAutomation full disc workflow](docs/screenshots/overview.png)

### Step 1 & Step 4 — Disc Scan, TMDB Match & Live Rip Progress

![Disc workflow and TMDB match](docs/screenshots/disc-workflow.png)

### Step 2 & Step 3 — Parsed Menu Titles & Plex Extras Mapping

![Mapped titles and Plex extras folders](docs/screenshots/menu-mapping.png)

---

## Features

- **Single-Pass Optical Disc Ripping**: Scans once via MakeMKV (`guiserver` RPC or CLI fallback), lets you pick exact titles, tracks, and names, then rips, tags, and organizes in a single pass.
- **Headless Menu Crawling (DVD & Blu-ray)**: Drives `libvlc` headlessly with Windows OCR and local/cloud AI vision to discover menu items, match durations/VTS/playlists to MakeMKV titles, and capture menu thumbnails.
- **Automatic Plex Organization**: Places the main feature at the movie folder root and sorts extras into Plex-standard subfolders (`Trailers`, `Deleted Scenes`, `Featurettes`, `Behind The Scenes`, `Interviews`, etc.).
- **Track Inspection & Flagging**: Reads DVD `VTS_XX_0.IFO` metadata plus `mkvmerge`/`ffprobe` stream info to identify forced subtitles, audio descriptions, and commentary tracks.
- **TV Episode Identification**: Scans episode intro title cards and matches episodes against TMDB with contact sheets and optional AI verification.
- **Secure Credential Storage**: Keeps API keys out of `config.json` by storing secrets in Windows Credential Manager (or DPAPI fallback).
- **Local Web UI & Tray App**: FastAPI + Uvicorn backend serving a dark-themed single-page interface on port `3100`, with live SSE activity and nerd logs.

---

## Requirements

- **OS**: Windows 10/11 (64-bit)
- **Python**: `>= 3.12`
- **External Tools**:
  - [MakeMKV](https://www.makemkv.com/) (`makemkvcon64.exe`)
  - [MKVToolNix](https://mkvtoolnix.download/) (`mkvmerge.exe`, `mkvpropedit.exe`, `mkvextract.exe`)
  - [FFmpeg / FFprobe](https://ffmpeg.org/) (`ffmpeg.exe`, `ffprobe.exe`)
  - [VLC Media Player](https://www.videolan.org/vlc/) (`vlc.exe` and `libvlc.dll`)
  - 64-bit Java 8+ (required only for Blu-ray BD-J menus)
- **AI Vision Provider** (for menu parsing and TV episode ID):
  - Local [Ollama](https://ollama.com/) (e.g., `gemma4:12b`) **or** Gemini API key
- **TMDB API Key** (optional, recommended for movie/TV matching and runtime ranking)

---

## Setup Guide

### 1. Clone and Create a Virtual Environment

From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Or using [`uv`](https://docs.astral.sh/uv/):

```powershell
uv venv .venv
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
```

> **Note**: Installing `.[dev]` installs `pytest`, `httpx2` (used by `starlette.testclient` with zero deprecation warnings), and `pyinstaller`.

### 2. Run in Development Mode

```powershell
.\.venv\Scripts\python.exe run.py --port 3100 --open
```

Available CLI flags:

| Flag | Description |
| --- | --- |
| `--host <addr>` | Bind address |
| `--port <port>` | HTTP port (default: `3100`) |
| `--open` | Open the web UI in the default browser on launch |
| `--no-watcher` | Disable optical drive polling |
| `--no-tray` | Run headless without the Windows system tray icon |

### 3. Configure Paths & API Keys

Open `http://127.0.0.1:3100/` and go to **Settings & History**:

1. Set your **Movies Directory** and **TV Directory** (library roots).
2. Configure your **AI provider** (Ollama base URL + vision model, or Gemini API key).
3. Add your **TMDB API key** (v3 key or Bearer token).

Secrets are stored securely in the OS credential store and are never written in plaintext to `config.json`.

### 4. Build the Standalone Executable (Optional)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1
```

This builds `dist\MKVAutomation\MKVAutomation.exe` using PyInstaller (`--onedir --windowed`), bundling `src/mkvautomation/static` and `profiles/`.

### 5. Register Auto-Start at Logon (Optional)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_startup.ps1
```

To remove the Scheduled Task later:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\uninstall_startup.ps1
```

---

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -q tests
```

Notes:
- Tests run against mocked players/APIs and synthetic fixtures.
- `test_parse_loaded_hulk_ifo_readonly` in `tests/test_dvd_ifo.py` automatically skips unless that reference DVD is inserted in the optical drive.
- Live-disc Playwright verification scripts live in `scripts/` and accept relative or environment-configured destination directories (`MKVAUTO_HULK_DEST_DIR`, `MKVAUTO_KANGAROO_DEST_DIR`).

---

## Repository Structure

```text
run.py                        # Entrypoint (tray, FastAPI/Uvicorn, internal worker dispatch)
pyproject.toml                # Package metadata, dependencies, pytest config
requirements.txt              # Dependency list
profiles/forced_subs.mmcp.xml # Default MakeMKV track-selection profile
scripts/
  build_exe.ps1               # Build standalone dist/MKVAutomation/MKVAutomation.exe
  install_startup.ps1         # Register logon Scheduled Task
  uninstall_startup.ps1       # Remove logon Scheduled Task
  make_icon.py                # Generate tray/exe icon
  e2e_playwright_*.py         # Optional live-disc Playwright E2E scripts
src/mkvautomation/
  app.py                      # FastAPI routes, SSE events, background jobs
  dvd_menu_crawler.py         # Headless DVD menu crawler, OCR, SPU diffing & title mapper
  bluray.py                   # Blu-ray MPLS parsing & BD-J headless menu crawler
  makemkv.py                  # MakeMKV CLI fallback & robot-output parser
  makemkv_guiserver.py        # Persistent MakeMKV binary RPC client
  dvd_ifo.py                  # Binary VTS IFO stream-flag parser
  mkv_inspector.py            # mkvmerge/ffprobe track inspection
  ai_client.py                # Ollama & Gemini clients
  metadata_client.py          # TMDB client & Plex naming helpers
  planner.py / executor.py    # Rename/retitle/folder-sort planner & executor
  static/                     # Frontend HTML/JS/CSS
tests/                        # Pytest test suite (168 tests across 13 files)
docs/screenshots/             # README screenshots
```

---

## Data & Cache Locations

- When running from **source**, runtime files (`config.json`, `.cache/`, `history.jsonl`) are stored in the repository root and ignored by `.gitignore`.
- When running the **standalone EXE**, runtime data defaults to `%LOCALAPPDATA%\MKVAutomation` (override with the `MKVAUTOMATION_DATA_DIR` environment variable).
