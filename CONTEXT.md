# MKVAutomation Context

Windows optical disc ripper + Plex organizer + TV episode ID web app.
Stack: Python >=3.12, FastAPI, Uvicorn, httpx, Pydantic, pystray, Pillow, vanilla HTML/JS/CSS.
External bins: `makemkvcon64.exe`, `mkvmerge.exe`, `mkvpropedit.exe`, `mkvextract.exe`, `ffmpeg`/`ffprobe`, `vlc.exe` (+ `libvlc.dll`), 64-bit Java 8+ (BD-J), PowerShell WinRT OCR.

Run/Test/Build:
- Dev: `.venv\Scripts\python.exe run.py [--host H] [--port 3100] [--open] [--no-watcher] [--no-tray]`
- Worker (internal): `run.py --menu-crawl-worker --job <json> --events <jsonl> --result <json>`
- Tests: `.venv\Scripts\pytest.exe` (13 suites, `pythonpath=["src"]`)
- Build EXE: `scripts\build_exe.ps1` -> `dist\MKVAutomation\MKVAutomation.exe` (`--onedir --windowed`, stages in `build\dist_stage`, syncs via `robocopy /MIR`)
- Autostart: `scripts\install_startup.ps1` (AtLogOn Scheduled Task `MKVAutomation`, removes legacy `.lnk`)

Frozen vs Source paths (`config.py`):
- Bundle (`get_bundle_dir()`): `_MEIPASS` if frozen else repo root (`static/`, `profiles/`).
- Data (`get_data_dir()`): `MKVAUTOMATION_DATA_DIR` > `%LOCALAPPDATA%\MKVAutomation` (frozen) > repo root (source).
- Not a git repo (no `.git`). Runtime files ignored via `.gitignore`.

## File Map

Root / Packaging / Scripts:
- `run.py` — entrypoint. Fixes `None` stdout/stderr under `pythonw`/windowed EXE. Dispatches `--menu-crawl-worker` OR acquires Win32 single-instance mutex (`tray.py`) and runs FastAPI+Uvicorn+tray (or headless with `--no-tray`).
- `pyproject.toml`, `requirements.txt` — deps + pytest config.
- `MKVAutomation.spec` — PyInstaller spec bundling `static/` + `profiles/`; hidden imports incl. `uvicorn.*`, `pystray._win32`, `mkvautomation.{app,bluray,tray}`.
- `profiles/forced_subs.mmcp.xml` — MakeMKV profile selecting favlang/nolang + forced subs, `-sel:mvcvideo`.
- `scripts/make_icon.py` — generates `assets/mkvautomation.ico`.
- `scripts/build_exe.ps1` — stops running task/EXE, builds icon + PyInstaller into `build/dist_stage`, robocopy mirrors to `dist/MKVAutomation`.
- `scripts/install_startup.ps1`, `scripts/uninstall_startup.ps1` — manage `MKVAutomation` AtLogOn Scheduled Task.
- `scripts/e2e_playwright_hulk.py`, `scripts/e2e_playwright_kangaroo_jack.py` — live-disc Playwright E2E scripts (30–45 min timeouts).

Backend (`src/mkvautomation/`):
- `models.py` — all Pydantic schemas: `DriveStatus`, `DiscStream`, `DvdMenuEntry`, `DiscTitle`, `DiscScanResult`, `MkvTrack`, `MkvFileInfo`, `TrackSuggestion`, `ExtraFile`, `ExtraGroup`, `MovieAnalysis`, `TvEpisodeAnalysis`, `TvShowAudit`, `ProposedChange`, `ChangePlan`, `ChangeExecutionItem`, `ApplyResult`.
- `config.py` — `AppConfig` + `load_config`/`save_config`/`to_public_config_dict`. Non-secrets in `config.json`; secrets in OS store; migrates legacy plaintext keys out of `config.json`.
- `secrets.py` — `SecretStore` protocol: `WindowsCredentialStore` (prod path), `DpapiFileSecretStore` (non-prod Win paths -> `.secrets.dpapi`), `DictSecretStore` (non-Win/tests). `mask_secret_hint()`, `redact_secrets()` (query `api_key`/`key`, `Bearer`, `x-goog-api-key`).
- `subprocess_utils.py` — `no_window_kwargs()` (`CREATE_NO_WINDOW` on Win).
- `activity_log.py` — thread-safe ring buffer (`maxlen=2000`), entries `{id, ts, level, stage, human, nerd}`, pushes to SSE via `publish_fn`.
- `disc_cache.py` — atomic `.cache/disc_cache/<sha1(vol|serial|type)[:16]>.json` persistence (tmp write + `replace`).
- `disc_watcher.py` — Win32 `GetDriveTypeW` + `GetVolumeInformationW` poller (`1.5s`), detects `DVD` (`VIDEO_TS`) / `Blu-ray` (`BDMV`), emits `disc_inserted`/`disc_ejected` (seeds initial state without fake insert).
- `dvd_ifo.py` — binary parser for `VTS_XX_0.IFO` (`0x202` audio count/8B entries, `0x254` sub count/6B entries) -> commentary/AD/CC/forced ext flags.
- `makemkv.py` — CLI fallback (`makemkvcon64 -r --progress=-same`). `parse_makemkv_robot_output()`, `scan_disc()` (idle timeout + max runtime + cancel), `rip_titles()` (single-pass `all` + filter OR per-title). Owns `OperationCancelledError`, `DEFAULT_PROFILE_PATH`.
- `makemkv_guiserver.py` — persistent binary RPC client (`makemkvcon64 guiserver A0001+std`). `open_disc_and_scan()` keeps disc open; `rip_selected_direct()` enables only chosen titles, sets output names/container titles/pre-rip track edits, rips once without rescan. Lock-free `abort()`.
- `dvd_menu_crawler.py` (~6.1k LOC) — `HeadlessDvdPlayer` (libvlc RV32 in-mem frames), `ocr_menu_screen()` (WinRT PowerShell OCR), AI screen/highlight/crop readers, `_discover_screen_button_paths()` (SPU pixel diff / underline / accent / sweep), `crawl_dvd_menus()` (dispatches to `bluray.crawl_bluray_menus_subprocess()` for Blu-rays), `map_menu_entries_to_disc_titles()` (Pass 0 exact `.mpls`/`.m2ts` -> duration/VTS/stream/name passes -> unique embedded MKV title backfill), `save_dest_menu_map()`/`load_dest_menu_map()` (`.cache/menu_maps/<sha1>.json`), `normalize_extra_folder()`.
- `bluray.py` (~3.8k LOC) — `is_bluray_root()`, `has_bdj_content()`, `has_bluray_encryption()`, `parse_mpls_file()`/`parse_bdmv_playlists()`, `find_java_home()`, `prepare_bluray_dlls()` (copies `libmmbd64.dll` -> `.cache/bluray_dlls/lib{aacs,bdplus}.dll`), `build_bluray_subprocess_env()`, `HeadlessBlurayPlayer` (offscreen D3D11 window), `analyze_bluray_menu_screen_with_ai()`, bright-white OCR & carousel logic, `crawl_bluray_menus()`, `crawl_bluray_menus_subprocess()`, `run_menu_crawl_worker()`.
- `metadata_client.py` — `TmdbClient` (v3 REST, supports Bearer JWT `eyJ...` or `api_key`, parallel detail fetch), `sanitize_windows_filename()` (`:` -> `-`), `normalize_plex_edition()`, `format_plex_movie_names()`, `clean_search_query()`.
- `mkv_inspector.py` — `inspect_mkv()` (`mkvmerge -J` + `ffprobe` subtitle frame-count fallback), `analyze_tracks()` (disc/IFO flags + stereo-vs-surround & low-sub-frame-ratio heuristics).
- `thumbnails.py` — FFmpeg cached JPEGs in `.cache/thumbs/<sha1>_<idx>.jpg` + safe `resolve_thumb_path()`.
- `ai_client.py` — Ollama `/api/chat` NDJSON streamer (`num_ctx` heuristic, `think=false` retry, `message.thinking` fallback, 1-shot JSON repair, cancel closes client) + Gemini REST, `extract_video_keyframes_b64()`, `classify_movie_extra_with_ai()`, `ALLOWED_EXTRA_FOLDERS`.
- `title_card.py` — TV intro scanner (`0–120s`, `3s` step, black-fade skip + static dedup) -> labeled contact sheets -> AI OCR -> Pass-2 zoom on 720px frame -> fuzzy TMDB match (`difflib` >= 0.62, >= 0.80 -> high).
- `tv_identifier.py` — `list_tv_season_folders()`, `audit_tv_show()` (skips extras dirs, flags `clean`/`needs_metadata_fix`/`unnamed`/`extra_or_short`/`play_all` vs median runtime), `identify_episode_with_gemini()` (frames + 25s 360p MP4 w/ audio), `identify_episode_with_ollama()` (frames), `identify_episode_with_ai()`.
- `planner.py` — `analyze_movie_folder()` (loads `menu_maps` cache to prefill extra folder/title/filename), `build_movie_plan()`, `build_movie_library_audit()`, `build_tv_show_plan()`, `_resolve_and_mark_duplicates()` (auto-numbers `(2)`, `(3)` preserving `{edition-...}`).
- `executor.py` — `apply_plan()` (runs enabled edits: metadata -> combined -> file moves; appends `history.jsonl`), `read_history()`, `_safe_move()` (case-only rename temp hop), `compute_target_spec_for_mapping()`, `apply_post_rip_track_edits()`, `finalize_ripped_files()` (substeps 2/3 tagging + 3/3 rename/retitle/folder sort).
- `vlc_launcher.py` — non-blocking VLC preview (`--start-time`, `--audio-track`, `--sub-track`).
- `tray.py` — `acquire_single_instance_mutex()`, `create_tray_icon_image()` (green dot when disc loaded), `run_with_tray()` (Uvicorn on daemon thread, pystray on main thread).
- `app.py` (~1.7k LOC) — FastAPI factory `create_app()`, `EventHub` (SSE), `state` dict, drive event wiring, all `/api/*` routes, background threads for scan/menu crawl/rip.

Frontend (`src/mkvautomation/static/`):
- `index.html` — 4 tabs (`disc`, `movies`, `tv`, `settings`), collapsible cards, 4-step disc pipeline, shared Step 3 Approval Panel (`#approvalPanel`), screenshot-to-title modal (`#menuAssocModal`), resizable live Activity Log dock (`#activityDock`, Nerd Log toggle).
- `app.js` (~3.2k LOC) — single global `state`, `connectEvents()` SSE client, per-tab renderers, inline disc/movie/TV editors, duplicate highlighter, TV batch confirmation/cancel loop, approval diff table, settings/history UI.
- `styles.css` — dark theme, tooltips, collapse/focus-flash/pipeline/dock styles.

Tests (`tests/`):
- `test_api.py`, `test_ai_client.py`, `test_bluray.py`, `test_dvd_ifo.py`, `test_dvd_menu_crawler.py`, `test_inspector_and_executor.py`, `test_makemkv.py`, `test_makemkv_guiserver.py`, `test_secrets_and_config_security.py`, `test_title_card.py`, `test_tmdb_search.py`, `test_tray_and_watcher.py`, `test_tv_identifier.py`.

## Dependency Graph

```
run.py -> tray.py -> app.py (EventHub, ActivityLog, state)
run.py (--menu-crawl-worker) -> bluray.run_menu_crawl_worker

app.py -> config.py -> secrets.py
app.py -> disc_watcher.py, disc_cache.py, vlc_launcher.py, thumbnails.py
app.py -> makemkv_guiserver.py / makemkv.py -> dvd_ifo.py
app.py -> dvd_menu_crawler.py -> bluray.py (subprocess) -> ai_client.py
app.py -> planner.py -> mkv_inspector.py, metadata_client.py, thumbnails.py, dvd_menu_crawler.load_dest_menu_map
app.py -> executor.py -> mkv_inspector.py, metadata_client.py
app.py -> tv_identifier.py / title_card.py -> ai_client.py, mkv_inspector.py, thumbnails.py
static/app.js <-> HTTP /api/* + SSE /api/events <-> app.py
```

Note: `app.py` checks `scan_disc is _ORIG_SCAN_DISC` and `rip_titles is _ORIG_RIP_TITLES` to choose `MakeMkvGuiServerSession` vs patched CLI (lets tests monkeypatch `scan_disc`/`rip_titles`). `dvd_menu_crawler.crawl_dvd_menus` skips Blu-ray dispatch when `player_factory` is supplied (tests).

## State Flow & Persistence

In-memory backend (`app.py` `state` dict):
- `last_disc_scan: DiscScanResult | None`, `last_menu_crawl: dict | None`, `active_disc_fingerprint: str`
- `scan_from_cache`, `menu_from_cache`
- Mutex op slot: `active_operation` (`"scan"|"menu_parse"|"rip"|None`), `active_cancel_event`, `last_op_result` -> concurrent `/api/disc/{scan,parse-menus,rip}` returns `409`.
- Flags/status: `scan_in_progress`/`scan_status`, `menu_parse_in_progress`/`menu_parse_status`, `rip_in_progress`/`rip_status`, `makemkv_session` (kept alive from scan -> rip).

SSE events (`/api/events`):
`connected`, `log`, `disc_inserted`, `disc_ejected`, `disc_scan_{started,progress,complete,error}`, `disc_menu_{started,progress,complete,error}`, `disc_op_{stopping,cancelled}`, `rip_{progress,complete,error}`.

Persistent disk state (under `get_data_dir()`):
- `config.json` — non-secret `AppConfig`.
- Win Credential Manager (`MKVAutomation:<field>`) or `.secrets.dpapi` — `tmdb_api_key`, `gemini_api_key`, `ollama_api_key`.
- `history.jsonl` — append-only applied/error change audit.
- `.cache/disc_cache/<fp>.json` — `last_disc_scan` + `last_menu_crawl` per disc fingerprint.
- `.cache/menu_maps/<sha1(dest_dir)>.json` — `title_mappings` for Movies tab auto-prefill (never written inside media folders).
- `.cache/thumbs/*.jpg` — MKV/extra thumbs (`<sha1>_<idx>.jpg`), title-card previews (`tc_<sha1>.jpg`), menu screenshots (`menu_*.jpg`).
- `.cache/bluray_dlls/lib{aacs,bdplus}.dll` — copied from MakeMKV `libmmbd64.dll`.
- `.cache/mkvautomation.log` — redirected stdout/stderr when `pythonw`/frozen.

Frontend `state` (`app.js`):
- Disc: `loadedDrive`, `discScan`, `discMenuCrawl`, `scanFromCache`, `menuFromCache`, `activeDiscOp`, `discStopping`, `discLastStoppedOp`, `ripStage`, `ripCompleteInfo`, `discMediaType`, `discSelectedMatch`, `discTmdbResults`, `discMenuParsing`, `discTitleEdits`, `discTrackEdits`, `discOpenTrackDrawers`, `assocScreenIdx`.
- Movies/TV/Plan: `movieAnalysis`, `tvAudit`, `tvTmdbId`, `tvEpisodesBySeason`, `tmdbTvResults`, `tmdbMovieResults`, `currentPlan`, `lastApplyResults`, `lastPlanScope`, `tvBatchRunning`, `tvBatchCancelled`, `tvPendingBatchMode`.
- Logs: `logs`, `logIds`, `nerdLog` (`localStorage.mkvauto_nerd_log`), `logHeightPx` (`localStorage.mkvauto_log_height`).
- SSE reconnect re-runs `refreshDiscStatus()`.

End-to-end flows:
1. **Disc**: `DiscWatcher` insert -> `_hydrate_cache_for_drive()` -> if cached emit `disc_scan_complete`, else auto-scan via `guiserver` (keeps disc open) + IFO parse + TMDB movie/TV search + `detect_disc_media_type()` -> auto-match if `last_menu_crawl` exists -> persist `disc_cache`. Eject cancels active op, aborts/closes `guiserver`, clears in-memory disc state.
2. **Menu Crawl**: `api_disc_parse_menus` closes `guiserver` (free drive) -> DVD in-proc libvlc OR Blu-ray isolated subprocess (`--menu-crawl-worker`, streams `events.jsonl` -> SSE) -> `map_menu_entries_to_disc_titles()` -> persist `disc_cache`. Order-independent: Step 1 or Step 2 can run first. Manual override: `/api/disc/associate-menu`.
3. **Rip**: `api_disc_rip` saves `menu_maps` cache -> reuses open `guiserver` (if alive + same fingerprint) else opens+scans, rips selected straight to `dest_dir` (fallback `rip_titles()` CLI) -> `finalize_ripped_files()`: substep 2/3 track tags, substep 3/3 container title + rename (`Play Movie` -> folder name; menu item -> `<menu_label>.mkv` in Plex subfolder) -> updates `menu_maps` output filenames -> `rip_complete`.
4. **Movie**: `analyze_movie_folder()` (root MKVs sorted by dur/size; longest = main, rest = extras; reads `menu_maps` cache; `analyze_tracks()`; FFmpeg thumbs; TMDB runtime-ranked) -> optional `classify_movie_extra_with_ai()` -> `build_movie_plan()` -> `_resolve_and_mark_duplicates()` -> Approval Panel -> `apply_plan()`.
5. **TV**: `audit_tv_show()` (optionally scoped to 1 season; skips extras dirs) -> optional batch `scan-title-card` (2-pass OCR + fuzzy TMDB; `fallback_to_general` runs full-episode AI) or `identify-ai` -> `build_tv_show_plan()` -> `_resolve_and_mark_duplicates()` -> Approval Panel -> `apply_plan()`.

## API Routes (`app.py`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/`, `/api/health` | UI HTML, liveness + active AI/watcher flags |
| GET/PUT | `/api/config` | Public masked config; merge/clear secrets |
| GET | `/api/events` | SSE stream (`20s` keepalive) |
| GET | `/api/logs`, DELETE `/api/logs` | Read/clear `ActivityLog` |
| GET | `/api/history` | Tail `history.jsonl` reversed |
| GET | `/api/thumbs/{thumb_id}` | Safe `.jpg` serving from `.cache/thumbs` |
| GET | `/api/disc/status` | Drives, cached scan/menu, op flags (hydrates cache if idle) |
| POST | `/api/disc/{scan,parse-menus,rip,stop}` | Start/cancel disc bg ops (409 on overlap) |
| POST | `/api/disc/associate-menu` | Manual screenshot <-> MakeMKV title link |
| GET | `/api/movies/list` | Movie folders under `movies_dir` |
| POST | `/api/movies/{analyze,audit,plan,classify-extra-ai}` | Inspect, read-only library audit, plan, AI extra sort |
| GET | `/api/tv/{list,seasons}` | Show folders, non-extras season folders |
| POST | `/api/tv/{analyze,plan,identify-gemini,identify-ai,scan-title-card}` | Audit, plan, multimodal ID, title-card OCR |
| GET | `/api/tmdb/{search-movie,search-tv,tv-season}` | TMDB proxy (runtime sort / year filter) |
| GET | `/api/ai/ollama-models`, POST `/api/ai/test` | Ollama `/api/tags`, provider health check |
| POST | `/api/plan/apply` | Execute approved `ChangePlan` |
| POST | `/api/vlc/preview` | Launch VLC at optional timestamp/audio/sub |

## Env Vars

`MKVAUTOMATION_DATA_DIR`, `TMDB_API_KEY`, `GEMINI_API_KEY`, `OLLAMA_API_KEY`, `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_NUM_CTX`, `MKVAUTO_WORKER_OLLAMA_KEY`, `MKVAUTO_WORKER_GEMINI_KEY`, `MKVAUTO_OCR_IMG`.

## Lessons Learned / Gotchas

**MakeMKV & Ripping**:
- `guiserver A0001+std` avoids scanning optical disc twice (scan + rip). Close disc with `EjectId = AP_MAX_CDROM_DEVICES (16)` so tray stays shut.
- `abort()` MUST be lock-free (`taskkill /T /F` + kill + close pipes); acquiring `_lock` deadlocks while RPC blocks on stdout.
- CLI fallback `rip_titles()` uses single-pass `all` + post-filter when `<=40` titles and unselected bytes `<=2.5 GB` or `<=50%` of selected; else per-title rip. If filter matches nothing, keeps all ripped MKVs safely.
- `scan_disc()` uses activity-based idle timeout (`disc_scan_timeout_sec=600`), not wall timeout; `disc_max_runtime_sec=10800` caps hangs.
- DVD IFO offsets: `VTS_XX_0.IFO` audio count at `0x202` (8B entries from `0x204`), sub count at `0x254` (6B entries from `0x256`).
- `api_disc_parse_menus` closes open `guiserver` session first so VLC can lock/read the drive cleanly.

**Blu-ray & BD-J (`bluray.py`)**:
- Never write into Program Files. Copy MakeMKV's `libmmbd64.dll` to `.cache/bluray_dlls/{libaacs,libbdplus}.dll` when VLC lacks `libaacs.dll`. Pass `LIBAACS_PATH`/`LIBBDPLUS_PATH`/`JAVA_HOME`/`PATH` *before* DLL load in child env.
- Prefer 64-bit Java 8 for `libbluray` BD-J compatibility.
- Run Blu-ray crawler in isolated subprocess (`--menu-crawl-worker`) + call `os._exit()` on finish — non-daemon HotSpot/BD-J threads hang normal process teardown. Pass API keys via env (`MKVAUTO_WORKER_*`), never `job.json`.
- `LIBBLURAY_PERSISTENT_STORAGE=0` isolates resume state so old bookmarks don't hijack menu boot.
- `BD_DEBUG_MASK=0x840` + `BD_DEBUG_FILE` yields exact `Title NNNNN.mpls selected` lines (drives Pass-0 mapping).
- Offscreen D3D11 window needs `_pump_messages()` (`PeekMessageW`) and flush delay to clean IDR keyframe after seek. Guard `libvlc_media_player_stop` against BD-J `doStop()` deadlock.
- On cancel, kill disposable worker tree immediately (`taskkill /T /F`) — no grace wait while VLC/JVM/Ollama/OCR block on I/O.
- **Screen Pass / playlist obfuscation**: Pass 0 exact `.mpls`/`.m2ts` match promotes `play_main` over MakeMKV's longest-title decoy.
- **BD-J Play All**: often points at item #1's `.m2ts` and chains rest in Java — don't let it steal another same-length clip in later duration passes. On bonus-only discs (no `play_main`), longest `Play All` stays routed to its extras folder.
- **Carousels & OCR**: strip chevron/arrow OCR glyphs; stop on duplicate loop & keep partial results on stall; non-wrapping vertical carousels nudge back to slot 0; filter bright-white OCR clusters to drop dimmed neighbor rows & keep perpendicular persistent bars separate; guard stacked popups where parent label stays dimmed underneath; merge wrapped bar labels.

**DVD Menu Crawler (`dvd_menu_crawler.py`)**:
- `HeadlessDvdPlayer` uses libvlc RV32 in-mem frame capture; `ocr_menu_screen()` spawns hidden PowerShell WinRT OCR with `12s` hard timeout + cancel poll.
- Pause VLC during AI calls (even on exception) so looping motion/audio doesn't drift cursor state.
- **Bumpers & UOPs**: expect 2+ UOP bumpers and up to ~34s bumper before main movie; `return_to_path` must reject stale video lengths (even with `tm` jitter) and bonus-submenu lengths, try ch1 before high root chapter, wait for visual submenu transition, and reset frozen libvlc decoder after video playback.
- **Highlights**: still menus use pixel diff (allow large boxes inside static ROI, dark underlines on light bg, horizontal adjacent + left-wrap fallback). Animated backgrounds need panel ROI masking (ignore localized flame/oval art) and appearing SPU underline/accent detection (ignore cyan art; handle saturated swirls). Hover banners must not hijack grid items (Bad Boys / Damage Control). Compressed AI `y` coords drift -> rebuild from crops / closest-y / x-scoring.
- **Menu graph guards**: language gates (`English`) and Disney FastPlay (`Main Menu`) auto-selected and cleared so they don't pollute depth-0 persistent-bar filtering. `Play` -> Widescreen/Fullscreen gate keeps Widescreen as `play_main`. Keep `More`/next-page even if persistent; skip `Main Menu` at `depth>0`, `Resume Film`, `Chapter Selection`, `DVD-ROM` (still step past mid-menu toggles/DVD-ROM). Merge wrapped colon title lines. Shared transition wipe frames must not poison `visited_sigs`.
- **Mapping (`map_menu_entries_to_disc_titles`)**: commentary entries (same duration as main) must NOT overwrite main feature label. Pass order: Pass 0 exact `.mpls`/`.m2ts` -> high (`3.5s`/`0.8%`, or `12s`/`2%` on VTS match) -> medium (`12s`/`3%`) -> low (`25s`/`6%`, role penalty 0). Tiebreakers: role, VTS number, audio/sub counts (excl. forced subs), embedded MKV title name. Backfill unmatched >=30s titles only if embedded filename title is unique, non-boilerplate, and not a repeated still-gallery clip.

**AI / Ollama / Title Card**:
- Ollama `/api/chat` streamed as NDJSON: `num_ctx` scales with prompt + `400*images` (8k..24k); sends `think: false` first, retries without on HTTP 400 mentioning `think`; falls back to `message.thinking` if `content` empty; 1-shot JSON repair pass. Cancel watcher thread closes `httpx.Client` to unblock stream immediately.
- Title-card scan (`title_card.py`): 1-pass FFmpeg extract, skip black fade (`mean_luma < 12`), dedup static runs keeping *later* settled frame, 4x3 labeled contact sheets -> Pass 1 -> Pass 2 720px zoom if low confidence/blank text -> fuzzy TMDB match.
- `obfuscate_filename=True` hides real filenames from AI to prevent misleading filename bias.

**Windows / Security / File Ops**:
- Under `pythonw.exe` / `--windowed` EXE, `sys.stdout`/`sys.stderr` are `None` -> Uvicorn crashes unless redirected to `.cache/mkvautomation.log`.
- Always pass `**no_window_kwargs()` on Windows subprocesses to avoid flashing consoles.
- Secrets never written to `config.json`, never returned raw by `/api/config` (blank + `*_configured`/`*_hint`), empty incoming key preserves existing unless `clear_*_api_key=true`. Scrub errors via `redact_secrets()`.
- `mkvpropedit` uses 1-based Matroska track number `track:@N` (`MkvTrack.number`), NOT 0-based `mkvmerge` `id`.
- `apply_plan()` runs metadata edits first, combined rename+retitle second, file moves last. `_safe_move()` does temp-rename hop for Windows case-only renames. `_resolve_and_mark_duplicates()` auto-numbers `(2)`, `(3)` while keeping `{edition-...}` at the end.
- Never write cache/metadata sidecars inside `movies_dir` / `tv_dir` — keep in `.cache/menu_maps`.
- `tmdb.search_movie()` ranks by runtime proximity when `runtime_sec` known; `search_tv()` enriches remakes with `year_span`, networks, episode count.
- `inspect_mkv()` falls back to `ffprobe` for subtitle frame counts when `mkvmerge -J` omits tags; forced-sub heuristic ignores tracks >2500 when 500–2500 dialogue tracks exist.
- `tv_identifier.py` excludes extras dirs (`EXTRAS_DIR_NAMES`), skips `clean` files by default in UI table (toggleable), and handles `play_all` (>1.85x median) / `extra_or_short` (<0.55x median).
