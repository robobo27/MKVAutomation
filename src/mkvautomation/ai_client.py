"""Local LLM (Ollama) & Gemini AI helpers modeled on the Recipes streaming architecture."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from mkvautomation.activity_log import LogCallback
from mkvautomation.subprocess_utils import no_window_kwargs
from mkvautomation.thumbnails import resolve_thumb_path

ALLOWED_EXTRA_FOLDERS = [
    "Behind The Scenes",
    "Deleted Scenes",
    "Featurettes",
    "Interviews",
    "Scenes",
    "Shorts",
    "Trailers",
    "Other",
]


def normalize_ollama_base_url(url: str | None) -> str:
    """Normalize Ollama base URL (strip trailing slash and /v1)."""
    raw = (url or "").strip() or "http://127.0.0.1:11434"
    raw = raw.rstrip("/")
    if raw.lower().endswith("/v1"):
        raw = raw[:-3].rstrip("/")
    return raw


def select_ollama_num_ctx(
    prompt_chars: int, has_images: bool, image_count: int = 0
) -> int:
    """Select context window size matching Recipes selectOllamaNumCtx heuristic."""
    env_raw = os.environ.get("OLLAMA_NUM_CTX", "").strip()
    if env_raw:
        try:
            env_val = int(float(env_raw))
            if env_val >= 2048:
                return env_val
        except ValueError:
            pass
    img_tokens = (image_count * 400) if image_count > 0 else (1500 if has_images else 0)
    estimated_tokens = int((prompt_chars / 3.5) + img_tokens + 4096)
    if estimated_tokens <= 8192:
        return 8192
    if estimated_tokens <= 12288:
        return 12288
    if estimated_tokens <= 16384:
        return 16384
    return 24576


def compute_frame_timestamps(duration_sec: float, frame_count: int = 6) -> list[float]:
    """Compute N (1..20) representative timestamps across a video."""
    n = max(1, min(20, int(frame_count)))
    if duration_sec <= 0:
        defaults = [5.0, 15.0, 30.0, 60.0, 120.0, 180.0]
        if n <= len(defaults):
            return defaults[:n]
        return [round(5.0 + i * 20.0, 1) for i in range(n)]

    max_ts = max(0.5, duration_sec - 1.0)
    if n >= 3 and duration_sec >= 120:
        early = [12.0, 45.0]
        rem = n - 2
        if rem == 1:
            spread = [round(min(max_ts, duration_sec * 0.45), 1)]
        else:
            spread = [
                round(min(max_ts, duration_sec * (0.15 + i * (0.73 / (rem - 1)))), 1)
                for i in range(rem)
            ]
        return early + spread

    if n == 1:
        return [round(min(max_ts, max(0.5, duration_sec * 0.25)), 1)]
    return [
        round(min(max_ts, max(0.5, duration_sec * (0.10 + i * (0.75 / (n - 1))))), 1)
        for i in range(n)
    ]


def accumulate_ollama_ndjson_line(state: dict[str, Any], raw_line: str) -> bool:
    """Parse one NDJSON line from Ollama /api/chat and update state; returns True if tokens arrived."""
    line = raw_line.strip()
    if not line:
        return False
    try:
        obj = json.loads(line)
    except Exception:
        return False
    if not isinstance(obj, dict):
        return False

    produced = False
    msg = obj.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str) and content:
            state["content"] = state.get("content", "") + content
            produced = True
        thinking = msg.get("thinking")
        if isinstance(thinking, str) and thinking:
            state["thinking"] = state.get("thinking", "") + thinking
            produced = True

    resp = obj.get("response")
    if isinstance(resp, str) and resp:
        state["response"] = state.get("response", "") + resp
        produced = True

    if isinstance(obj.get("done_reason"), str):
        state["done_reason"] = obj["done_reason"]
    if isinstance(obj.get("prompt_eval_count"), int):
        state["prompt_eval_count"] = obj["prompt_eval_count"]
    if isinstance(obj.get("eval_count"), int):
        state["eval_count"] = obj["eval_count"]
    if isinstance(obj.get("error"), str) and obj["error"]:
        state["error"] = obj["error"]
    return produced


def extract_json_object(raw: str) -> dict[str, Any]:
    """Extract and parse the first valid JSON object from raw model output or fenced blocks."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Empty AI response")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1).strip())
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    # Scan for balanced {...} object
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = text[start : i + 1]
                        try:
                            parsed = json.loads(candidate)
                            if isinstance(parsed, dict):
                                return parsed
                        except Exception:
                            break
        start = text.find("{", start + 1)

    raise ValueError(f"Could not parse JSON object from AI output: {text[:200]}")


def _ollama_headers(api_key: str = "") -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


def list_ollama_models(base_url: str, api_key: str = "") -> list[dict[str, Any]]:
    """Fetch installed Ollama models via GET /api/tags."""
    norm = normalize_ollama_base_url(base_url)
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{norm}/api/tags", headers=_ollama_headers(api_key))
        resp.raise_for_status()
        data = resp.json()
    out: list[dict[str, Any]] = []
    for m in data.get("models", []):
        details = m.get("details") or {}
        out.append(
            {
                "name": m.get("name") or m.get("model") or "",
                "size": m.get("size"),
                "parameter_size": details.get("parameter_size", ""),
                "family": details.get("family", ""),
            }
        )
    return [m for m in out if m["name"]]


def test_ollama_connection(base_url: str, model: str, api_key: str = "") -> dict[str, Any]:
    """Verify Ollama reachability and whether the configured model is installed."""
    norm = normalize_ollama_base_url(base_url)
    target_model = (model or "gemma4:12b").strip()
    try:
        models = list_ollama_models(norm, api_key=api_key)
    except Exception as exc:
        return {
            "ok": False,
            "message": f"Cannot reach Ollama at {norm}: {exc}",
            "models": [],
        }
    names = [m["name"] for m in models]
    found = any(n == target_model or n.split(":")[0] == target_model for n in names)
    if found:
        return {
            "ok": True,
            "message": f"Connected to Ollama at {norm}; model '{target_model}' is ready ({len(names)} installed).",
            "models": models,
        }
    return {
        "ok": False,
        "message": f"Connected to Ollama at {norm}, but model '{target_model}' was not found. Installed: {', '.join(names) or '(none)'}",
        "models": models,
    }


def _stream_ollama_chat(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    started: float,
    log_cb: LogCallback | None,
    stage: str,
    cancel_event: threading.Event | None = None,
) -> tuple[int, dict[str, Any], str]:
    from mkvautomation.makemkv import OperationCancelledError

    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("Operation stopped by user.")

    state: dict[str, Any] = {"content": "", "thinking": "", "response": ""}
    raw_chunks: list[str] = []
    first_token_logged = False
    timeout = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)
    done_ev = threading.Event()

    with httpx.Client(timeout=timeout) as client:
        if cancel_event is not None:
            def _watch() -> None:
                while not done_ev.is_set():
                    if cancel_event.wait(timeout=0.05):
                        try:
                            client.close()
                        except Exception:
                            pass
                        return

            threading.Thread(target=_watch, daemon=True).start()
        try:
            with client.stream("POST", url, headers=headers, json=body) as resp:
                status = resp.status_code
                for line in resp.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        raise OperationCancelledError("Operation stopped by user.")
                    if len("".join(raw_chunks)) < 4096:
                        raw_chunks.append(line + "\n")
                    produced = accumulate_ollama_ndjson_line(state, line)
                    if produced and not first_token_logged:
                        first_token_logged = True
                        if log_cb:
                            elapsed = round(time.monotonic() - started, 1)
                            log_cb(
                                f"Local LLM started responding ({elapsed}s)...",
                                f"ollama first_token={elapsed}s model={body.get('model')}",
                                "info",
                                stage,
                            )
        except OperationCancelledError:
            raise
        except Exception:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Operation stopped by user.") from None
            raise
        finally:
            done_ev.set()
    return status, state, "".join(raw_chunks)


def call_ollama_chat_json(
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    images_b64: list[str] | None = None,
    api_key: str = "",
    temperature: float = 0.2,
    log_cb: LogCallback | None = None,
    stage: str = "ai",
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Call Ollama /api/chat with NDJSON streaming, think=false retry, and 1-shot JSON repair."""
    started = time.monotonic()
    norm = normalize_ollama_base_url(base_url)
    target_model = (model or "gemma4:12b").strip()
    headers = _ollama_headers(api_key)
    has_images = bool(images_b64)
    img_cnt = len(images_b64) if images_b64 else 0
    num_ctx = select_ollama_num_ctx(len(system_prompt) + len(user_prompt), has_images, image_count=img_cnt)
    num_predict = min(2048, max(512, num_ctx // 4))

    user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
    if images_b64:
        user_msg["images"] = images_b64

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        user_msg,
    ]

    def _build_body(include_think_false: bool, msgs: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": target_model,
            "stream": True,
            "format": "json",
            "options": {
                "temperature": temperature,
                "num_ctx": num_ctx,
                "num_predict": num_predict,
            },
            "messages": msgs,
        }
        if include_think_false:
            payload["think"] = False
        return payload

    if log_cb:
        log_cb(
            f"Sending request to local LLM ({target_model})...",
            f"POST {norm}/api/chat model={target_model} num_ctx={num_ctx} images={len(images_b64 or [])}",
            "info",
            stage,
        )

    use_think_false = True
    url = f"{norm}/api/chat"
    status, state, raw_body = _stream_ollama_chat(
        url, headers, _build_body(True, messages), started, log_cb, stage, cancel_event=cancel_event
    )
    if status == 400 and "think" in raw_body.lower():
        if log_cb:
            log_cb(
                f"Retrying local LLM ({target_model}) without think=false...",
                f"HTTP 400 raw={raw_body[:200]}",
                "warn",
                stage,
            )
        use_think_false = False
        status, state, raw_body = _stream_ollama_chat(
            url, headers, _build_body(False, messages), started, log_cb, stage, cancel_event=cancel_event
        )

    if status < 200 or status >= 300:
        err_msg = state.get("error") or raw_body[:300] or f"HTTP {status}"
        raise RuntimeError(f"Ollama error ({status}): {err_msg}")
    if state.get("error"):
        raise RuntimeError(f"Ollama stream error: {state['error']}")

    content = state.get("content") or state.get("response") or ""
    if not content.strip() and state.get("thinking"):
        if log_cb:
            log_cb(
                "Extracting JSON from local LLM reasoning output...",
                "content empty; falling back to message.thinking",
                "warn",
                stage,
            )
        content = state["thinking"]

    if log_cb:
        log_cb(
            f"Local LLM ({target_model}) replied.",
            f"done_reason={state.get('done_reason')} prompt_tokens={state.get('prompt_eval_count')} eval_tokens={state.get('eval_count')} chars={len(content)}",
            "info",
            stage,
        )

    try:
        return extract_json_object(content)
    except Exception as parse_err:
        if log_cb:
            log_cb(
                "Repairing malformed JSON from local LLM...",
                f"parse_err={parse_err}",
                "warn",
                stage,
            )
        repair_msgs = [
            {
                "role": "system",
                "content": "You fix malformed JSON. Output ONLY a single valid JSON object.",
            },
            {
                "role": "user",
                "content": f"Fix the JSON syntax error ({parse_err}) and return ONLY a single valid JSON object:\n\n{content[:12000]}",
            },
        ]
        r_status, r_state, _ = _stream_ollama_chat(
            url, headers, _build_body(use_think_false, repair_msgs), started, None, stage, cancel_event=cancel_event
        )
        if r_status < 200 or r_status >= 300:
            raise parse_err
        repaired = r_state.get("content") or r_state.get("response") or r_state.get("thinking") or ""
        return extract_json_object(repaired)


def extract_video_keyframes_b64(
    video_path: str | Path,
    duration_sec: float = 0.0,
    ffmpeg_path: str = "ffmpeg",
    timestamps: list[float] | None = None,
    width: int | None = None,
    frame_count: int = 6,
) -> list[str]:
    """Extract JPEG keyframes via FFmpeg and return raw base64 strings."""
    vp = Path(video_path)
    if not vp.is_file():
        return []
    n_frames = max(1, min(20, int(frame_count)))
    if timestamps is None:
        timestamps = compute_frame_timestamps(duration_sec, n_frames)
    eff_width = width if width is not None else (480 if n_frames > 8 else 512)

    out: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mkvauto_frames_") as tmp:
        tmp_dir = Path(tmp)
        for idx, ts in enumerate(timestamps):
            if duration_sec > 0 and ts >= duration_sec:
                continue
            img_path = tmp_dir / f"frame_{idx}.jpg"
            subprocess.run(
                [
                    ffmpeg_path,
                    "-y",
                    "-ss",
                    str(ts),
                    "-i",
                    str(vp),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={eff_width}:-1",
                    "-q:v",
                    "5",
                    str(img_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
                **no_window_kwargs(),
            )
            if img_path.is_file() and img_path.stat().st_size > 0:
                out.append(base64.b64encode(img_path.read_bytes()).decode("ascii"))
    return out


def classify_movie_extra_with_ai(
    video_path: str | Path,
    movie_title: str,
    duration_sec: float = 0.0,
    has_subtitles: bool = False,
    thumbnails: list[str] | None = None,
    provider: str = "ollama",
    ollama_base_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "gemma4:12b",
    ollama_api_key: str = "",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    ffmpeg_path: str = "ffmpeg",
    frame_count: int = 4,
    obfuscate_filename: bool = False,
    log_cb: LogCallback | None = None,
) -> dict[str, Any]:
    """Classify a movie bonus clip into a Plex extras folder and suggest a clean title."""
    vp = Path(video_path)
    n_frames = max(1, min(20, int(frame_count)))
    images_b64: list[str] = []
    for tid in (thumbnails or [])[:n_frames]:
        p = resolve_thumb_path(tid)
        if p:
            images_b64.append(base64.b64encode(p.read_bytes()).decode("ascii"))

    if len(images_b64) < n_frames and vp.is_file():
        if log_cb:
            log_cb(
                f"Extracting {n_frames} frame(s) from extra '{vp.name}' for AI classification...",
                f"ffmpeg extract_video_keyframes_b64 path={vp} frame_count={n_frames} obfuscate={obfuscate_filename}",
                "info",
                "ai",
            )
        fresh = extract_video_keyframes_b64(
            vp,
            duration_sec=duration_sec,
            ffmpeg_path=ffmpeg_path,
            width=480,
            frame_count=n_frames,
        )
        if fresh:
            images_b64 = fresh

    clip_label = (
        "clip.mkv (filename intentionally hidden — classify solely from visual frames and duration)"
        if obfuscate_filename
        else vp.name
    )

    system_prompt = (
        "You classify DVD/Blu-ray bonus features into standard Plex extras folders. "
        "Respond ONLY with a single valid JSON object."
    )
    user_prompt = (
        f"Movie: {movie_title}\n"
        f"Clip filename: {clip_label}\n"
        f"Duration: {round(duration_sec / 60, 2)} minutes ({round(duration_sec)}s)\n"
        f"Has subtitles: {has_subtitles}\n\n"
        f"Allowed folder values: {json.dumps(ALLOWED_EXTRA_FOLDERS)}\n"
        "Look at the attached video frames (especially title cards, cast interviews, studio logos, or unfinished VFX) "
        "and decide:\n"
        "1) Which folder it belongs in.\n"
        "2) A clean descriptive title (without .mkv) if visible or inferable, else keep a clean readable name.\n\n"
        'Return ONLY JSON: {"folder": str, "suggested_title": str, "confidence": "high"|"medium"|"low", "reasoning": str}'
    )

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
                f"Asking Gemini ({gemini_model}) to classify extra '{vp.name}'...",
                f"POST {url} images={len(images_b64)}",
                "info",
                "ai",
            )
        with httpx.Client(timeout=60.0) as client:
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
        raw_text = (
            body.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "{}")
        )
        parsed = extract_json_object(raw_text)
        used_model = gemini_model
    else:
        parsed = call_ollama_chat_json(
            base_url=ollama_base_url,
            model=ollama_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            images_b64=images_b64 or None,
            api_key=ollama_api_key,
            log_cb=log_cb,
            stage="ai",
        )
        used_model = ollama_model

    folder = parsed.get("folder") or "Behind The Scenes"
    if folder not in ALLOWED_EXTRA_FOLDERS:
        folder = next(
            (f for f in ALLOWED_EXTRA_FOLDERS if f.lower() == str(folder).strip().lower()),
            "Behind The Scenes",
        )
    result = {
        "folder": folder,
        "suggested_title": str(parsed.get("suggested_title") or vp.stem).strip(),
        "confidence": parsed.get("confidence", "medium"),
        "reasoning": str(parsed.get("reasoning") or ""),
        "provider": chosen,
        "model": used_model,
    }
    if log_cb:
        log_cb(
            f"AI classified '{vp.name}' -> '{result['folder']}' ('{result['suggested_title']}', {result['confidence']}).",
            f"classify_extra={json.dumps(result)}",
            "success",
            "ai",
        )
    return result
