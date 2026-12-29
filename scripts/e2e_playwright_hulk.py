"""Playwright end-to-end verification test for The Incredible Hulk (2008) 8-item direct rip.

Hard 45-minute timeout (2700s). Forces a fresh 4+-level-deep DVD menu crawl via UI
("#btnReparseDvdMenus"), verifies all bonus features (Deleted Scenes + Play All) + Play
are discovered and mapped to MakeMKV titles, selects The Incredible Hulk (2008), rips
straight to MKVAUTO_HULK_DEST_DIR (or ./tmp/e2e/The Incredible Hulk (2008)), and verifies
the output folder matches the exact web UI selection.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_URL = "http://127.0.0.1:3100/"
DEST_DIR = Path(os.environ.get("MKVAUTO_HULK_DEST_DIR", "tmp/e2e/The Incredible Hulk (2008)"))
MAX_TOTAL_SEC = 2700  # 45 minutes hard timeout

EXPECTED_ITEMS = [
    ("The Incredible Hulk (2008)", r"incredible\s*hulk\s*\(2008\)"),
    ("DELETED SCENES - PLAY ALL", r"play\s*all"),
    ("BRUCE IN BRAZIL", r"bruce\s+in\s+brazil"),
    ("BRUCE MEDITATES", r"bruce\s+meditates"),
    ("SEARCHING FOR THE FLOWER", r"searching.*flower"),
    ("BUILDING THE LAB", r"building.*lab"),
    ("AFTER THE BOTTLING FACTORY - GENERAL GRELLER", r"bottling\s+factory.*greller"),
    ("ROSS AND BLONSKY CONSPIRE (EXTENDED)", r"ross.*blonsky.*conspire"),
]


def _elapsed_str(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}m{s:02d}s"


def _remaining(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("E2E test exceeded 45-minute (2700s) hard timeout.")
    return rem


def main() -> int:
    t_start = time.monotonic()
    deadline = t_start + MAX_TOTAL_SEC
    timings: dict[str, float] = {}

    if DEST_DIR.exists():
        existing_mkvs = list(DEST_DIR.rglob("*.mkv"))
        if existing_mkvs:
            print(
                f"WARNING: {DEST_DIR} already has {len(existing_mkvs)} MKV(s) before test start: "
                + ", ".join(p.name for p in existing_mkvs),
                flush=True,
            )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("dialog", lambda d: (print(f"[BROWSER DIALOG] {d.message}", flush=True), d.accept()))

        print(f"[0m00s] Opening {BASE_URL} ...", flush=True)
        page.goto(BASE_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#discPipeline", timeout=15000)
        page.wait_for_function(
            "() => (document.getElementById('driveText')?.textContent || '').includes('HULK')",
            timeout=20000,
        )
        print(f"[{_elapsed_str(time.monotonic() - t_start)}] Drive banner shows HULK.", flush=True)

        # Phase 1: Force a fresh Step 1 DVD Menu Crawl (tests 4+-level-deep & 2D crawl live)
        t1 = time.monotonic()
        page.wait_for_selector("#discMenuBar:not(.hidden)", timeout=15000)
        menu_busy = page.locator("#btnParseDvdMenus").is_disabled()
        if not menu_busy:
            reparse_visible = page.locator("#btnReparseDvdMenus").is_visible()
            btn_sel = "#btnReparseDvdMenus" if reparse_visible else "#btnParseDvdMenus"
            print(f"[{_elapsed_str(time.monotonic() - t_start)}] Clicking {btn_sel} (fresh deep crawl)...", flush=True)
            page.click(btn_sel)
        else:
            print(f"[{_elapsed_str(time.monotonic() - t_start)}] Step 1 menu crawl already running; waiting...", flush=True)

        last_note = ""
        last_hb = time.monotonic()
        while True:
            _remaining(deadline)
            menu_busy = page.locator("#btnParseDvdMenus").is_disabled()
            video_cards = page.locator("#discMenuScreensPreview .menu-screen-card.is-video").count()
            txt = (page.locator("#menuParseProgressText").text_content() or "").strip()
            now = time.monotonic()
            if txt and (txt != last_note or (now - last_hb) >= 20.0):
                last_note = txt
                last_hb = now
                print(f"[{_elapsed_str(now - t_start)}] Step 1 ({video_cards} vid cards): {txt}", flush=True)
            if not menu_busy:
                break
            time.sleep(3.0)

        video_cards = page.locator("#discMenuScreensPreview .menu-screen-card.is-video").count()
        timings["step1_menus_sec"] = round(time.monotonic() - t1, 1)
        print(
            f"[{_elapsed_str(time.monotonic() - t_start)}] Step 1 complete in {timings['step1_menus_sec']}s ({video_cards} video menu cards).",
            flush=True,
        )
        if video_cards < 8:
            raise AssertionError(f"Expected >= 8 video menu cards from Hulk bonus features crawl, found {video_cards}.")

        # Phase 2: Ensure Step 2 MakeMKV Scan is complete (all 9 titles)
        t2 = time.monotonic()
        row_count = page.locator("#discTitlesTable tbody tr[data-disc-tid]").count()
        scan_busy = page.locator("#btnScanDisc").is_disabled()
        if row_count == 0:
            if not scan_busy:
                print(f"[{_elapsed_str(time.monotonic() - t_start)}] Clicking Step 2: Scan Loaded Disc...", flush=True)
                page.click("#btnScanDisc")
            else:
                print(f"[{_elapsed_str(time.monotonic() - t_start)}] Step 2 scan already running; waiting...", flush=True)
            last_scan_note = ""
            while True:
                _remaining(deadline)
                row_count = page.locator("#discTitlesTable tbody tr[data-disc-tid]").count()
                scan_busy = page.locator("#btnScanDisc").is_disabled()
                txt = (page.locator("#scanProgressText").text_content() or "").strip()
                if txt and txt != last_scan_note:
                    last_scan_note = txt
                    print(f"[{_elapsed_str(time.monotonic() - t_start)}] Step 2: {txt}", flush=True)
                if row_count > 0 and not scan_busy:
                    break
                meta_txt = (page.locator("#discMeta").text_content() or "").strip()
                if "Disc scan error:" in meta_txt:
                    raise RuntimeError(f"Step 2 scan failed: {meta_txt}")
                time.sleep(3.0)
        timings["step2_scan_sec"] = round(time.monotonic() - t2, 1)
        print(
            f"[{_elapsed_str(time.monotonic() - t_start)}] Step 2 complete in {timings['step2_scan_sec']}s ({row_count} titles).",
            flush=True,
        )

        # Phase 3: Step 3 - Select Movie -> The Incredible Hulk (2008) on TMDB & verify 8 mapped items
        t3 = time.monotonic()
        page.click("#btnDiscTypeMovie")
        sel_text = (page.locator("#discTmdbSelected").text_content() or "").strip()
        if "incredible hulk" not in sel_text.lower() or "2008" not in sel_text:
            page.fill("#discTmdbQuery", "The Incredible Hulk")
            page.fill("#discTmdbYear", "2008")
            page.click("#btnDiscTmdbSearch")
            page.wait_for_selector("#discTmdbResults .tmdb-card", timeout=20000)
            cards = page.locator("#discTmdbResults .tmdb-card")
            chosen = False
            for i in range(cards.count()):
                card_txt = (cards.nth(i).text_content() or "")
                if "incredible hulk" in card_txt.lower() and "2008" in card_txt:
                    cards.nth(i).locator("button").click()
                    chosen = True
                    break
            if not chosen and cards.count() > 0:
                cards.nth(0).locator("button").click()

        dest_val = page.input_value("#ripDestDir").strip()
        print(f"[{_elapsed_str(time.monotonic() - t_start)}] Destination folder: {dest_val}", flush=True)
        if Path(dest_val) != DEST_DIR:
            raise AssertionError(f"Expected destination '{DEST_DIR}', got '{dest_val}'")

        # Inspect all rows & record exact web UI selected relative paths
        rows = page.locator("#discTitlesTable tbody tr[data-disc-tid]")
        checked_labels: list[str] = []
        web_expected_rel_paths: set[str] = set()
        print("Disc Title Selection Table:", flush=True)
        for i in range(rows.count()):
            tr = rows.nth(i)
            tid = tr.get_attribute("data-disc-tid")
            role = tr.get_attribute("data-role")
            dur = (tr.locator("td").nth(4).text_content() or "").strip()
            is_checked = tr.locator(".disc-title-cb").is_checked()
            lbl = (tr.locator(".disc-menu-label-in").input_value() or "").strip()
            folder = (tr.locator(".disc-folder-sel").input_value() or "").strip()
            target_code = (tr.locator(".disc-target-preview code").text_content() or "").strip().replace("/", "\\")
            print(
                f"  #{tid} [{'X' if is_checked else ' '}] role={role} dur={dur} "
                f"label={lbl!r} folder={folder!r} -> {target_code}",
                flush=True,
            )
            if is_checked:
                checked_labels.append(lbl)
                if not target_code:
                    raise AssertionError(f"Checked title #{tid} has empty target preview path.")
                web_expected_rel_paths.add(target_code.lower())

        if len(checked_labels) != 8:
            raise AssertionError(
                f"Expected exactly 8 checked items to rip, found {len(checked_labels)}: {checked_labels}"
            )
        for exp_name, pat in EXPECTED_ITEMS:
            if not any(re.search(pat, lbl, re.IGNORECASE) for lbl in checked_labels):
                raise AssertionError(
                    f"Expected item matching '{exp_name}' ({pat}) not found in checked labels: {checked_labels}"
                )

        timings["step3_config_sec"] = round(time.monotonic() - t3, 1)
        print(
            f"[{_elapsed_str(time.monotonic() - t_start)}] Step 3 verified all 8 items checked in {timings['step3_config_sec']}s.",
            flush=True,
        )

        # Phase 4: Step 4 - Direct Single-Scan Rip
        t4 = time.monotonic()
        print(f"[{_elapsed_str(time.monotonic() - t_start)}] Clicking Step 4: Rip Selected Titles...", flush=True)
        page.click("#btnRipSelected")

        last_rip_log = ""
        last_heartbeat = time.monotonic()
        while True:
            _remaining(deadline)
            rip_txt = (page.locator("#ripProgressText").text_content() or "").strip()
            now = time.monotonic()
            if rip_txt and (rip_txt != last_rip_log or (now - last_heartbeat) >= 20.0):
                last_rip_log = rip_txt
                last_heartbeat = now
                print(f"[{_elapsed_str(now - t_start)}] Step 4: {rip_txt}", flush=True)
            if "Rip complete!" in rip_txt:
                break
            if "Rip error:" in rip_txt:
                raise RuntimeError(f"Step 4 rip failed: {rip_txt}")
            if "Stopped" in (page.locator("#pipeSub4").text_content() or ""):
                raise RuntimeError("Step 4 rip was unexpectedly stopped.")
            time.sleep(3.0)
        timings["step4_rip_sec"] = round(time.monotonic() - t4, 1)
        browser.close()

    # Phase 5: Verify destination directory matches the exact web UI selection
    if not DEST_DIR.is_dir():
        raise AssertionError(f"Destination directory does not exist: {DEST_DIR}")
    temp_dirs = list(DEST_DIR.glob("_mkvauto_rip_*"))
    if temp_dirs:
        raise AssertionError(f"Unexpected temporary rip directory leftover: {temp_dirs}")

    mkvs = sorted(DEST_DIR.rglob("*.mkv"))
    actual_rel_paths = {str(m.relative_to(DEST_DIR)).replace("/", "\\").lower() for m in mkvs}
    print(f"\nFinal files in '{DEST_DIR}' ({len(mkvs)} total):", flush=True)
    for m in mkvs:
        rel = m.relative_to(DEST_DIR)
        sz_mb = round(m.stat().st_size / (1024 * 1024), 2)
        print(f"  - {rel} ({sz_mb} MB)", flush=True)
        if m.stat().st_size < 100_000:
            raise AssertionError(f"Ripped MKV looks too small/corrupt ({m.stat().st_size} bytes): {m}")

    if actual_rel_paths != web_expected_rel_paths:
        raise AssertionError(
            f"Disk files mismatch web selection!\n"
            f"  Web UI expected: {sorted(web_expected_rel_paths)}\n"
            f"  Disk actual:     {sorted(actual_rel_paths)}"
        )

    total_sec = round(time.monotonic() - t_start, 1)
    print(
        f"\nSUCCESS in {_elapsed_str(total_sec)} ({total_sec}s)! Timings: {timings}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nE2E FAILED: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
