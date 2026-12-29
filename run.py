"""Entrypoint for MKVAutomation web server, disc watcher, and system tray icon."""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

if not getattr(sys, "frozen", False):
    SRC_DIR = Path(__file__).resolve().parent / "src"
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))

import uvicorn  # noqa: E402

from mkvautomation.config import get_data_dir, load_config  # noqa: E402


def _ensure_stdio_for_pythonw() -> None:
    """Redirect None stdout/stderr under pythonw.exe / windowed EXE so Uvicorn logging does not crash."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = get_data_dir() / ".cache"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = (log_dir / "mkvautomation.log").open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


def main() -> None:
    _ensure_stdio_for_pythonw()
    parser = argparse.ArgumentParser(description="Run MKVAutomation local web UI and disc watcher.")
    parser.add_argument("--host", default=None, help="Bind host (overrides config, default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (overrides config, default 3100)")
    parser.add_argument("--open", action="store_true", help="Open browser on startup")
    parser.add_argument("--no-watcher", action="store_true", help="Disable optical disc watcher")
    parser.add_argument("--no-tray", action="store_true", help="Run headless without Windows tray icon")
    parser.add_argument("--menu-crawl-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--job", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--events", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--result", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.menu_crawl_worker:
        from mkvautomation.bluray import run_menu_crawl_worker

        rc = run_menu_crawl_worker(args.job or "", args.events or "", args.result or "")
        raise SystemExit(rc)

    cfg = load_config()
    host = args.host or cfg.host
    port = args.port or cfg.port
    public_url = cfg.public_url or f"http://127.0.0.1:{port}"

    if not args.no_tray:
        from mkvautomation.tray import acquire_single_instance_mutex, run_with_tray

        mutex = acquire_single_instance_mutex()
        if mutex is None:
            # Already running in tray — open existing Web UI and exit cleanly
            webbrowser.open(public_url)
            return

        if args.open:
            def _open_later() -> None:
                time.sleep(1.2)
                webbrowser.open(public_url)

            threading.Thread(target=_open_later, daemon=True).start()

        from mkvautomation.app import create_app

        app = create_app(enable_watcher=not args.no_watcher)
        run_with_tray(app, host=host, port=port, public_url=public_url)
        return

    if args.open:
        def _open_later_headless() -> None:
            time.sleep(1.2)
            webbrowser.open(public_url)

        threading.Thread(target=_open_later_headless, daemon=True).start()

    from mkvautomation.app import create_app

    app = create_app(enable_watcher=not args.no_watcher)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
