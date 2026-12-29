"""TV episode title-card scanner using dense FFmpeg extraction, contact sheets, and AI OCR."""

from __future__ import annotations

import base64
import difflib
import hashlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

from mkvautomation.activity_log import LogCallback
from mkvautomation.ai_client import call_ollama_chat_json, extract_json_object
from mkvautomation.subprocess_utils import no_window_kwargs
from mkvautomation.thumbnails import THUMBS_DIR

_PREFIX_STRIP_RE = re.compile(
    r"^(?:book\s+\w+|chapter\s+\w+|episode\s+\w+|part\s+\w+)\s*[:\-–—]?\s*",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[^\w\s]")


def _fmt_ts(sec: float) -> str:
    s = max(0, int(round(sec)))
    m, rem = divmod(s, 60)
    return f"{m}:{rem:02d}"


def _normalize_title_text(text: str) -> str:
    s = (text or "").strip()
    # Strip up to two leading prefixes (e.g., "Book Two: Chapter 1: The Avatar State")
    for _ in range(2):
        s2 = _PREFIX_STRIP_RE.sub("", s).strip()
        if s2 == s:
            break
        s = s2
    s = _PUNCT_RE.sub(" ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def extract_intro_frames(
    video_path: str | Path,
    window_sec: float = 120.0,
    interval_sec: float = 3.0,
    ffmpeg_path: str = "ffmpeg",
    width: int = 480,
) -> list[tuple[float, Image.Image]]:
    """Single-pass FFmpeg extraction of frames in the first window_sec, deduplicated & fade-filtered."""
    vp = Path(video_path)
    if not vp.is_file():
        return []

    win = max(10.0, min(300.0, float(window_sec)))
    step = max(1.0, min(10.0, float(interval_sec)))
    fps_expr = f"1/{step:g}"

    frames: list[tuple[float, Image.Image]] = []
    with tempfile.TemporaryDirectory(prefix="mkvauto_tc_") as tmp:
        tmp_dir = Path(tmp)
        pattern = str(tmp_dir / "tc_%03d.jpg")
        subprocess.run(
            [
                ffmpeg_path,
                "-y",
                "-i",
                str(vp),
                "-t",
                str(win),
                "-vf",
                f"fps={fps_expr},scale={width}:-1",
                "-q:v",
                "5",
                pattern,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
            **no_window_kwargs(),
        )

        prev_tiny: Image.Image | None = None
        for idx, img_path in enumerate(sorted(tmp_dir.glob("tc_*.jpg")), start=1):
            ts = round((idx - 1) * step + step / 2.0, 1)
            try:
                with Image.open(img_path) as im:
                    rgb = im.convert("RGB")
            except Exception:
                continue

            gray = rgb.convert("L")
            mean_luma = ImageStat.Stat(gray).mean[0]
            if mean_luma < 12.0:
                continue  # Skip black fade frames

            tiny = gray.resize((16, 16), Image.Resampling.BILINEAR)
            if prev_tiny is not None:
                diff = ImageChops.difference(tiny, prev_tiny)
                mad = ImageStat.Stat(diff).mean[0]
                if mad < 4.0 and frames:
                    # Keep the later frame in a static title card so mid-fade settles
                    frames[-1] = (ts, rgb)
                    prev_tiny = tiny
                    continue

            frames.append((ts, rgb))
            prev_tiny = tiny

    return frames


def build_contact_sheets(
    frames: list[tuple[float, Image.Image]],
    cols: int = 4,
    rows: int = 3,
    tile_w: int = 440,
    tile_h: int = 248,
    max_sheets: int = 3,
) -> list[str]:
    """Pack frames into labeled JPEG contact sheets and return raw base64 strings."""
    if not frames:
        return []
    per_sheet = max(1, cols * rows)
    capped = frames[: per_sheet * max_sheets]
    font = ImageFont.load_default()
    sheets_b64: list[str] = []

    for start in range(0, len(capped), per_sheet):
        batch = capped[start : start + per_sheet]
        sheet_rows = max(1, (len(batch) + cols - 1) // cols)
        sheet = Image.new("RGB", (cols * tile_w, sheet_rows * tile_h), (12, 15, 22))
        draw = ImageDraw.Draw(sheet)

        for i, (ts, im) in enumerate(batch):
            r, c = divmod(i, cols)
            x0, y0 = c * tile_w, r * tile_h
            # Fit preserving aspect ratio inside tile
            copy = im.copy()
            copy.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
            ox = x0 + (tile_w - copy.width) // 2
            oy = y0 + (tile_h - copy.height) // 2
            sheet.paste(copy, (ox, oy))

            label = _fmt_ts(ts)
            badge_w = max(44, len(label) * 8 + 14)
            draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + badge_w, y0 + 26], fill=(10, 12, 18))
            draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + badge_w, y0 + 26], outline=(99, 102, 241), width=1)
            draw.text((x0 + 12, y0 + 10), label, fill=(240, 244, 255), font=font)

        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=85)
        sheets_b64.append(base64.b64encode(buf.getvalue()).decode("ascii"))

    return sheets_b64


def match_title_card_to_episodes(
    title_card_text: str,
    candidate_episodes: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Fuzzy-match OCR title-card text against TMDB episode names."""
    norm_ocr = _normalize_title_text(title_card_text)
    raw_norm = re.sub(r"\s+", " ", _PUNCT_RE.sub(" ", (title_card_text or "").lower())).strip()
    if not norm_ocr and not raw_norm:
        return None

    best: dict[str, Any] | None = None
    best_score = 0.0
    for ep in candidate_episodes:
        ename = str(ep.get("name") or "")
        norm_ep = _normalize_title_text(ename)
        if not norm_ep:
            continue
        score = max(
            difflib.SequenceMatcher(None, norm_ocr, norm_ep).ratio() if norm_ocr else 0.0,
            difflib.SequenceMatcher(None, raw_norm, norm_ep).ratio() if raw_norm else 0.0,
        )
        # Boost exact substring or strong token overlap
        if norm_ep in raw_norm or (len(norm_ocr) >= 5 and norm_ocr in norm_ep):
            score = max(score, 0.90)
        else:
            ocr_tokens = set(norm_ocr.split())
            ep_tokens = set(norm_ep.split())
            if ep_tokens and len(ocr_tokens & ep_tokens) / len(ep_tokens) >= 0.8:
                score = max(score, 0.82)

        if score > best_score:
            best_score = score
            best = {
                "season_number": ep.get("season_number"),
                "episode_number": ep.get("episode_number"),
                "name": ename,
                "score": round(score, 3),
            }

    if best and best_score >= 0.62:
        return best
    return None


def save_title_card_preview(
    video_path: str | Path,
    timestamp_sec: float,
    ffmpeg_path: str = "ffmpeg",
) -> str | None:
    """Extract a crisp 720px JPEG preview at timestamp_sec into THUMBS_DIR and return thumb_id."""
    vp = Path(video_path)
    if not vp.is_file():
        return None
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    stat = vp.stat()
    raw = f"tc|{vp.resolve()}|{stat.st_size}|{int(stat.st_mtime)}|{round(timestamp_sec, 1)}".encode("utf-8")
    tid = f"tc_{hashlib.sha1(raw).hexdigest()[:16]}.jpg"
    out_path = THUMBS_DIR / tid
    if not out_path.exists():
        subprocess.run(
            [
                ffmpeg_path,
                "-y",
                "-ss",
                str(max(0.0, float(timestamp_sec))),
                "-i",
                str(vp),
                "-frames:v",
                "1",
                "-vf",
                "scale=720:-1",
                "-q:v",
                "3",
                str(out_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
            **no_window_kwargs(),
        )
    return tid if (out_path.is_file() and out_path.stat().st_size > 0) else None


def _call_ai_with_images(
    system_prompt: str,
    user_prompt: str,
    images_b64: list[str],
    provider: str,
    ollama_base_url: str,
    ollama_model: str,
    ollama_api_key: str,
    gemini_api_key: str,
    gemini_model: str,
    log_cb: LogCallback | None,
) -> tuple[dict[str, Any], str]:
    chosen = (provider or "ollama").strip().lower()
    if chosen == "gemini":
        if not gemini_api_key.strip():
            raise ValueError("Gemini API key is not configured.")
        parts: list[dict[str, Any]] = [
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}}
            for b64 in images_b64
        ]
        parts.append({"text": f"{system_prompt}\n\n{user_prompt}"})
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent"
        if log_cb:
            log_cb(
                f"Sending {len(images_b64)} image(s) to Gemini ({gemini_model}) for title-card scan...",
                f"POST {url} images={len(images_b64)}",
                "info",
                "title_card",
            )
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(
                url,
                headers={"x-goog-api-key": gemini_api_key.strip()},
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
                },
            )
            resp.raise_for_status()
            body = resp.json()
        raw = (
            body.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "{}")
        )
        return extract_json_object(raw), gemini_model

    parsed = call_ollama_chat_json(
        base_url=ollama_base_url,
        model=ollama_model,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        images_b64=images_b64,
        api_key=ollama_api_key,
        temperature=0.1,
        log_cb=log_cb,
        stage="title_card",
    )
    return parsed, ollama_model


def scan_episode_title_card(
    video_path: str | Path,
    show_name: str,
    candidate_episodes: list[dict[str, Any]],
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    ffmpeg_path: str = "ffmpeg",
    duration_sec: float = 0.0,
    window_sec: float = 120.0,
    interval_sec: float = 3.0,
    obfuscate_filename: bool = False,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Scan the first window_sec of a TV episode for an on-screen title card and match it."""
    vp = Path(video_path)
    if not vp.is_file():
        raise FileNotFoundError(f"Video file not found: {vp}")

    eff_window = min(window_sec, duration_sec) if duration_sec > 0 else window_sec
    if log_cb:
        log_cb(
            f"Scanning first {int(round(eff_window))}s of '{vp.name}' for an episode title card...",
            f"extract_intro_frames path={vp} window={eff_window}s interval={interval_sec}s obfuscate={obfuscate_filename}",
            "info",
            "title_card",
        )

    frames = extract_intro_frames(
        vp,
        window_sec=eff_window,
        interval_sec=interval_sec,
        ffmpeg_path=ffmpeg_path,
        width=480,
    )
    sheets = build_contact_sheets(frames)
    if not sheets:
        raise RuntimeError("No usable frames found in the opening window for title-card scanning.")

    if log_cb:
        log_cb(
            f"Extracted {len(frames)} distinct intro frames into {len(sheets)} contact sheet(s). Reading for title cards...",
            f"frames={len(frames)} contact_sheets={len(sheets)} timestamps=[{_fmt_ts(frames[0][0])}..{_fmt_ts(frames[-1][0])}]",
            "info",
            "title_card",
        )

    ep_lines = []
    for ep in candidate_episodes:
        snum = ep.get("season_number", "?")
        enum = ep.get("episode_number", "?")
        ename = ep.get("name", "")
        ep_lines.append(f"- S{int(snum):02d}E{int(enum):02d}: {ename}")

    file_hint = (
        "video_file.mkv (filename intentionally hidden)"
        if obfuscate_filename
        else vp.name
    )
    sys_prompt = (
        "You inspect TV episode opening contact sheets to locate and transcribe on-screen episode title cards. "
        "Reply ONLY with a single valid JSON object."
    )
    user_prompt = (
        f"TV Show: '{show_name}'\n"
        f"File: '{file_hint}'\n"
        "Each tile in the attached contact sheet(s) shows a frame from the first 2 minutes of the episode, "
        "labeled in the top-left corner with its timestamp (M:SS).\n"
        "Look carefully for an episode title card or on-screen episode title text "
        "(ignore generic show logos/credits unless an episode-specific title appears).\n\n"
        + ("Candidate episodes:\n" + "\n".join(ep_lines) + "\n\n" if ep_lines else "")
        + "Return ONLY JSON matching:\n"
        '{"found_title_card": bool, "title_card_text": str, "timestamp_sec": float|null, '
        '"season": int|null, "episode": int|null, "episode_title": str|null, '
        '"confidence": "high"|"medium"|"low", "reasoning": str}'
    )

    chosen = (provider or "ollama").strip().lower()
    parsed, used_model = _call_ai_with_images(
        sys_prompt,
        user_prompt,
        sheets,
        chosen,
        ollama_base_url,
        ollama_model,
        ollama_api_key,
        gemini_api_key,
        gemini_model,
        log_cb,
    )

    found = bool(parsed.get("found_title_card"))
    tc_text = str(parsed.get("title_card_text") or "").strip()
    ts_raw = parsed.get("timestamp_sec")
    ts_val: float | None = None
    if ts_raw is not None:
        try:
            ts_val = max(0.0, float(ts_raw))
        except (ValueError, TypeError):
            ts_val = None

    thumb_id: str | None = None
    if found and ts_val is not None:
        thumb_id = save_title_card_preview(vp, ts_val, ffmpeg_path=ffmpeg_path)
        # Pass 2: Zoom-in OCR verification when Pass 1 wasn't already high-confidence with text
        if thumb_id and (parsed.get("confidence") != "high" or not tc_text):
            thumb_path = THUMBS_DIR / thumb_id
            if thumb_path.is_file():
                if log_cb:
                    log_cb(
                        f"Zooming in on title card at {_fmt_ts(ts_val)} for higher-resolution OCR...",
                        f"pass2_zoom ts={ts_val}s thumb={thumb_id}",
                        "info",
                        "title_card",
                    )
                zoom_b64 = base64.b64encode(thumb_path.read_bytes()).decode("ascii")
                zoom_prompt = (
                    f"TV Show: '{show_name}'. Read ALL exact text visible on this full-resolution frame "
                    "and identify the episode title.\n"
                    + ("Candidate episodes:\n" + "\n".join(ep_lines) + "\n\n" if ep_lines else "")
                    + 'Return ONLY JSON: {"title_card_text": str, "season": int|null, "episode": int|null, "episode_title": str|null, "confidence": "high"|"medium"|"low", "reasoning": str}'
                )
                zoom_parsed, _ = _call_ai_with_images(
                    sys_prompt,
                    zoom_prompt,
                    [zoom_b64],
                    chosen,
                    ollama_base_url,
                    ollama_model,
                    ollama_api_key,
                    gemini_api_key,
                    gemini_model,
                    None,
                )
                if zoom_parsed.get("title_card_text"):
                    tc_text = str(zoom_parsed["title_card_text"]).strip()
                for k in ("season", "episode", "episode_title", "confidence", "reasoning"):
                    if zoom_parsed.get(k) is not None:
                        parsed[k] = zoom_parsed[k]

    season = parsed.get("season")
    episode = parsed.get("episode")
    ep_title = parsed.get("episode_title")
    confidence = parsed.get("confidence", "medium")
    reasoning = str(parsed.get("reasoning") or "")

    # TMDB fuzzy match against candidate episodes using detected title-card text
    match_text = tc_text or (str(ep_title) if ep_title else "")
    matched = match_title_card_to_episodes(match_text, candidate_episodes) if (match_text and candidate_episodes) else None
    if matched:
        season = matched["season_number"]
        episode = matched["episode_number"]
        ep_title = matched["name"]
        if matched["score"] >= 0.80:
            confidence = "high"
        reasoning = f"{reasoning} (TMDB title match {matched['score']:.0%}: '{matched['name']}')".strip()

    result = {
        "found_title_card": found,
        "title_card_text": tc_text,
        "timestamp_sec": ts_val,
        "title_card_thumb": thumb_id,
        "season": season,
        "episode": episode,
        "episode_title": ep_title,
        "confidence": confidence if found else "low",
        "reasoning": reasoning,
        "provider": chosen,
        "model": used_model,
        "fallback_used": False,
    }
    if log_cb:
        if found:
            s_code = f"S{int(season):02d}E{int(episode):02d}" if (season is not None and episode is not None) else "S??E??"
            log_cb(
                f"Title card found at {_fmt_ts(ts_val or 0)} on '{vp.name}': \"{tc_text}\" -> {s_code} '{ep_title or ''}' ({confidence}).",
                f"title_card_result={json.dumps(result)}",
                "success",
                "title_card",
            )
        else:
            log_cb(
                f"No episode title card detected in first {int(round(eff_window))}s of '{vp.name}'.",
                f"title_card_result={json.dumps(result)}",
                "warn",
                "title_card",
            )
    return result
