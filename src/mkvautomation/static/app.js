const state = {
  config: null,
  loadedDrive: null,
  discScan: null,
  discMenuCrawl: null,
  scanFromCache: false,
  menuFromCache: false,
  activeDiscOp: null,
  discStopping: false,
  discLastStoppedOp: null,
  ripStage: null,
  ripCompleteInfo: null,
  discMediaType: "unknown",
  discSelectedMatch: null,
  discTmdbResults: [],
  discMenuParsing: false,
  discTitleEdits: {},
  discTrackEdits: {},
  discOpenTrackDrawers: new Set(),
  assocScreenIdx: null,
  movieAnalysis: null,
  tvAudit: null,
  tvTmdbId: null,
  tvEpisodesBySeason: {},
  tmdbTvResults: [],
  tmdbMovieResults: [],
  currentPlan: null,
  lastApplyResults: null,
  lastPlanScope: null,
  tvBatchRunning: false,
  tvBatchCancelled: false,
  tvPendingBatchMode: null,
  logs: [],
  logIds: new Set(),
  nerdLog: localStorage.getItem("mkvauto_nerd_log") === "1",
  logDockExpanded: false,
  logMaximized: false,
  logHeightPx: Number(localStorage.getItem("mkvauto_log_height")) || 260,
};

const EXTRA_FOLDERS = [
  "Behind The Scenes",
  "Deleted Scenes",
  "Featurettes",
  "Interviews",
  "Scenes",
  "Shorts",
  "Trailers",
  "Other",
];

function fmtDur(sec) {
  const s = Math.round(sec || 0);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  return h > 0
    ? `${h}:${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`
    : `${m}:${String(rem).padStart(2, "0")}`;
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `Request failed (${res.status})`);
  }
  return data;
}

// Collapsible Cards
function setCardCollapsed(cardEl, collapsed) {
  if (!cardEl) return;
  cardEl.classList.toggle("card-collapsed", Boolean(collapsed));
  const wrap = cardEl.querySelector(".card-title-wrap");
  if (wrap) wrap.setAttribute("aria-expanded", String(!collapsed));
  updateCollapseAllButton();
}

function getVisibleCollapsibleCards() {
  const cards = [];
  const activePanel = document.querySelector(".tab-panel.active");
  if (activePanel) {
    activePanel.querySelectorAll(".collapsible-card").forEach((c) => {
      if (!c.closest(".hidden")) cards.push(c);
    });
  }
  const approval = document.getElementById("approvalPanel");
  if (approval && !approval.classList.contains("hidden")) {
    cards.push(approval);
  }
  return cards;
}

function updateCollapseAllButton() {
  const btn = document.getElementById("btnCollapseAllCards");
  if (!btn) return;
  const cards = getVisibleCollapsibleCards();
  const anyExpanded = cards.some((c) => !c.classList.contains("card-collapsed"));
  btn.textContent = anyExpanded ? "Collapse All" : "Expand All";
}

function initCollapsibleCards() {
  document.querySelectorAll(".collapsible-card .card-title-wrap").forEach((wrap) => {
    const toggle = () => {
      const card = wrap.closest(".collapsible-card");
      if (card) setCardCollapsed(card, !card.classList.contains("card-collapsed"));
    };
    wrap.addEventListener("click", toggle);
    wrap.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggle();
      }
    });
  });
  const btnAll = document.getElementById("btnCollapseAllCards");
  if (btnAll) {
    btnAll.addEventListener("click", () => {
      const cards = getVisibleCollapsibleCards();
      const anyExpanded = cards.some((c) => !c.classList.contains("card-collapsed"));
      cards.forEach((c) => setCardCollapsed(c, anyExpanded));
    });
  }
  updateCollapseAllButton();
}

// Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    updateCollapseAllButton();
  });
});

// Live Activity Log
function applyLogHeight() {
  const body = document.getElementById("activityBody");
  const maxBtn = document.getElementById("btnMaxLogDock");
  if (state.logMaximized) {
    body.style.height = "75vh";
    if (maxBtn) maxBtn.textContent = "Restore";
  } else {
    const clamped = Math.max(120, Math.min(Math.round(window.innerHeight * 0.85), state.logHeightPx || 260));
    body.style.height = `${clamped}px`;
    if (maxBtn) maxBtn.textContent = "Maximize";
  }
}

function setLogDockExpanded(expanded) {
  state.logDockExpanded = expanded;
  const dock = document.getElementById("activityDock");
  const btn = document.getElementById("btnToggleLogDock");
  dock.classList.toggle("collapsed", !expanded);
  btn.textContent = expanded ? "Collapse" : "Expand";
  if (expanded) {
    applyLogHeight();
    const body = document.getElementById("activityBody");
    body.scrollTop = body.scrollHeight;
  }
}

function initLogResize() {
  const handle = document.getElementById("activityResizeHandle");
  if (!handle) return;
  let dragging = false;
  let startY = 0;
  let startH = 260;

  handle.addEventListener("pointerdown", (ev) => {
    dragging = true;
    startY = ev.clientY;
    const body = document.getElementById("activityBody");
    if (!state.logDockExpanded) {
      setLogDockExpanded(true);
    }
    state.logMaximized = false;
    startH = body.getBoundingClientRect().height || state.logHeightPx || 260;
    document.body.style.userSelect = "none";
    handle.setPointerCapture(ev.pointerId);
  });

  handle.addEventListener("pointermove", (ev) => {
    if (!dragging) return;
    const delta = startY - ev.clientY;
    const nextH = Math.max(120, Math.min(Math.round(window.innerHeight * 0.85), Math.round(startH + delta)));
    state.logHeightPx = nextH;
    applyLogHeight();
  });

  const endDrag = () => {
    if (!dragging) return;
    dragging = false;
    document.body.style.userSelect = "";
    localStorage.setItem("mkvauto_log_height", String(state.logHeightPx));
  };
  handle.addEventListener("pointerup", endDrag);
  handle.addEventListener("pointercancel", endDrag);
}

function appendLogEntry(entry, autoScroll = true) {
  if (!entry || state.logIds.has(entry.id)) return;
  state.logIds.add(entry.id);
  state.logs.push(entry);
  if (state.logs.length > 2000) {
    const removed = state.logs.shift();
    if (removed) state.logIds.delete(removed.id);
  }
  if (entry.level !== "debug" || state.nerdLog) {
    document.getElementById("logLatestPreview").textContent = entry.human || "";
  }
  renderLogs(autoScroll);
}

function getVisibleLogs() {
  return state.nerdLog ? state.logs : state.logs.filter((e) => e.level !== "debug");
}

function renderLogs(autoScroll = false) {
  const container = document.getElementById("activityEntries");
  const visible = getVisibleLogs();
  if (!visible.length) {
    container.innerHTML = `<div class="muted">No activity yet. Click Analyze, Scan, or Apply to stream live progress.</div>`;
    return;
  }
  container.innerHTML = visible
    .map((e) => {
      const stageTag = state.nerdLog
        ? `<span class="log-stage-tag">[${esc(e.stage || "system")}]</span> `
        : "";
      const nerdHtml = state.nerdLog && e.nerd
        ? `<div class="log-nerd">${esc(e.nerd)}</div>`
        : "";
      return `<div class="log-row ${esc(e.level || "info")}">
        <span class="log-ts">${esc(e.ts || "")}</span>
        <div>
          <div class="log-human">${stageTag}${esc(e.human || "")}</div>
          ${nerdHtml}
        </div>
      </div>`;
    })
    .join("");
  if (autoScroll && state.logDockExpanded) {
    const body = document.getElementById("activityBody");
    body.scrollTop = body.scrollHeight;
  }
}

async function loadLogs() {
  const data = await api("/api/logs?limit=1000");
  (data.items || []).forEach((item) => appendLogEntry(item, false));
}

// SSE Events
function connectEvents() {
  const es = new EventSource("/api/events");
  let openedOnce = false;
  es.onopen = () => {
    if (openedOnce) {
      refreshDiscStatus().catch(() => {});
    }
    openedOnce = true;
  };
  es.addEventListener("log", (e) => {
    appendLogEntry(JSON.parse(e.data), true);
  });
  es.addEventListener("disc_inserted", (e) => {
    const drv = JSON.parse(e.data);
    state.loadedDrive = drv?.loaded ? drv : null;
    state.discLastStoppedOp = null;
    state.ripStage = null;
    state.ripCompleteInfo = null;
    updateDriveBanner([drv]);
    updateDiscMenuBarVisibility();
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("disc_ejected", () => {
    state.loadedDrive = null;
    state.discScan = null;
    state.discMenuCrawl = null;
    state.scanFromCache = false;
    state.menuFromCache = false;
    state.activeDiscOp = null;
    state.discStopping = false;
    state.discLastStoppedOp = null;
    state.ripStage = null;
    state.ripCompleteInfo = null;
    state.discTitleEdits = {};
    state.discTrackEdits = {};
    state.discOpenTrackDrawers.clear();
    state.assocScreenIdx = null;
    document.getElementById("discTitlesTable").innerHTML = "";
    document.getElementById("discMenuScreensPreview").innerHTML = "";
    document.getElementById("discTmdbBox")?.classList.add("hidden");
    document.getElementById("discRipControls")?.classList.add("hidden");
    document.getElementById("discMeta").textContent =
      "Disc tray opened / empty — insert a disc and close the tray to auto-scan.";
    refreshDiscStatus();
  });
  es.addEventListener("disc_scan_started", (e) => {
    const d = JSON.parse(e.data);
    state.discLastStoppedOp = null;
    state.activeDiscOp = "scan";
    state.discStopping = false;
    setDiscScanningUI(true, d.volume_name || "");
    updateDiscPipeline();
  });
  es.addEventListener("disc_scan_progress", (e) => {
    if (state.discStopping || (state.activeDiscOp && state.activeDiscOp !== "scan")) return;
    const p = JSON.parse(e.data);
    updateDiscScanProgress(p);
  });
  es.addEventListener("disc_scan_complete", (e) => {
    const prevVol = state.discScan?.volume_name || "";
    state.discScan = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    state.discLastStoppedOp = null;
    if (state.discScan?.volume_name && state.discScan.volume_name !== prevVol) {
      state.discTitleEdits = {};
      state.discTrackEdits = {};
      state.discOpenTrackDrawers.clear();
      state.assocScreenIdx = null;
    }
    state.discSelectedMatch = null;
    setDiscScanningUI(false);
    renderDiscScan(state.discScan);
    refreshDiscStatus();
  });
  es.addEventListener("disc_scan_error", (e) => {
    const d = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    setDiscScanningUI(false);
    document.getElementById("discMeta").textContent = `Disc scan error: ${d.error || "Unknown error"}`;
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("disc_menu_started", () => {
    state.discLastStoppedOp = null;
    state.activeDiscOp = "menu_parse";
    state.discStopping = false;
    setDiscMenuParsingUI(true, { pct: 5, message: `Opening ${_discMediaLabel()} menus headlessly (VLC)...` });
    updateDiscPipeline();
  });
  es.addEventListener("disc_menu_progress", (e) => {
    if (state.discStopping || state.activeDiscOp !== "menu_parse") return;
    const p = JSON.parse(e.data);
    setDiscMenuParsingUI(true, p);
  });
  es.addEventListener("disc_menu_complete", (e) => {
    const data = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    state.discLastStoppedOp = null;
    state.menuFromCache = Boolean(data.from_cache);
    if (!data.from_cache) {
      state.discTitleEdits = {};
    }
    setDiscMenuParsingUI(false);
    state.discMenuCrawl = {
      drive_root: data.drive_root || state.loadedDrive?.root_path || "",
      menu_entries: data.menu_entries || [],
      menu_screens: data.menu_screens || [],
    };
    if (data.titles && data.titles.length) {
      state.discScan = data;
      renderDiscScan(state.discScan);
    } else if (state.discScan) {
      state.discScan.menu_entries = data.menu_entries || [];
      state.discScan.menu_screens = data.menu_screens || [];
      renderDiscScan(state.discScan);
    } else {
      renderDiscMenuScreens(state.discMenuCrawl.menu_screens);
    }
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("disc_menu_error", (e) => {
    const d = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    setDiscMenuParsingUI(false);
    updateDiscPipeline();
    updateDiscOpButtons();
    alert(`Disc menu crawl failed: ${d.error || "Unknown error"}`);
  });
  es.addEventListener("disc_op_stopping", (e) => {
    const d = JSON.parse(e.data);
    state.discStopping = true;
    const titleEl = document.getElementById("discActiveOpTitle");
    if (titleEl) titleEl.textContent = `Stopping ${d.operation || "operation"}...`;
    updateDiscOpButtons();
  });
  es.addEventListener("disc_op_cancelled", (e) => {
    const d = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    state.discLastStoppedOp = d.operation || "operation";
    setDiscScanningUI(false);
    setDiscMenuParsingUI(false);
    updateRipProgressUI(null);
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("rip_progress", (e) => {
    if (state.discStopping || (state.activeDiscOp && state.activeDiscOp !== "rip")) return;
    const p = JSON.parse(e.data);
    state.activeDiscOp = "rip";
    state.discLastStoppedOp = null;
    updateRipProgressUI(p);
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("rip_complete", (e) => {
    const d = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    state.discLastStoppedOp = null;
    state.ripStage = "done";
    state.ripCompleteInfo = d;
    updateRipProgressUI({ stage: "done", total_pct: 100, completeData: d });
    updateDiscPipeline();
    updateDiscOpButtons();
  });
  es.addEventListener("rip_error", (e) => {
    const d = JSON.parse(e.data);
    state.activeDiscOp = null;
    state.discStopping = false;
    state.ripStage = null;
    updateRipProgressUI({ error: d.error || "Unknown error" });
    updateDiscPipeline();
    updateDiscOpButtons();
  });
}

window.openFolderInMovies = function (folderPath) {
  document.querySelector('.tab[data-tab="movies"]').click();
  document.getElementById("movieFolderInput").value = folderPath;
  analyzeMovie();
};

window.openFolderInTv = function (folderPath) {
  document.querySelector('.tab[data-tab="tv"]').click();
  const seasonMatch = folderPath.match(/^(.*)[\\/]+Season\s+\d+$/i);
  document.getElementById("tvShowInput").value = seasonMatch ? seasonMatch[1] : folderPath;
  analyzeTv();
};

const FLAG_TOOLTIPS = {
  comm: "Commentary flag (Matroska flag-commentary): marks this audio track as director/cast commentary so Plex labels it separately and does not pick it as main audio.",
  ad: "Audio Description flag (Matroska flag-visual-impaired): marks narration for visually impaired viewers so players keep it separate from normal audio.",
  def: "Default track flag (Matroska flag-default): tells Plex/VLC to automatically select this track first when playback starts.",
  forced: "Forced subtitle flag (Matroska flag-forced): auto-displays subtitles even when subs are off—used for foreign dialogue, alien speech, or on-screen signs.",
  badge_comm: "Detected Commentary audio stream on disc (MakeMKV/IFO flag-commentary).",
  badge_ad: "Detected Audio Description track on disc (IFO visually-impaired flag).",
  badge_forced: "Detected Forced Subtitle stream on disc (IFO/MakeMKV forced flag).",
};

const _PLAY_MAIN_RE = /^(?:play(?:\s+(?:movie|film|feature))?|main\s+feature|start\s+movie|watch\s+movie)$/i;

function isPlayMainLabel(label) {
  return _PLAY_MAIN_RE.test(String(label || "").trim());
}

function isMainFeatureTitle(t) {
  if (!t) return false;
  return t.role_guess === "main_feature" || isPlayMainLabel(t.menu_label);
}

function getEffectiveMainMovieName() {
  const destVal = (document.getElementById("ripDestDir")?.value || "").trim();
  if (destVal) {
    const parts = destVal.replaceAll("/", "\\").split("\\").filter(Boolean);
    const leaf = parts[parts.length - 1] || "";
    if (leaf && !/^season\s+\d+$/i.test(leaf)) {
      return sanitizeWinPathPart(leaf);
    }
  }
  const sel = state.discSelectedMatch;
  if (sel) {
    const raw = sel.title || sel.name || "";
    const yr = sel.year || "";
    if (raw) {
      return sanitizeWinPathPart(yr && !raw.includes(`(${yr})`) ? `${raw} (${yr})` : raw);
    }
  }
  const vol = (state.discScan?.volume_name || state.loadedDrive?.volume_name || "").replaceAll("_", " ").trim();
  return vol ? sanitizeWinPathPart(vol) : "";
}

function updateDriveBanner(drives) {
  const loaded = (drives || []).find((d) => d.loaded);
  state.loadedDrive = loaded || null;
  const dot = document.getElementById("driveDot");
  const txt = document.getElementById("driveText");
  if (loaded) {
    dot.className = "dot online";
    txt.textContent = `${loaded.drive_letter} [${loaded.disc_type}] ${loaded.volume_name || "(No Label)"}`;
  } else {
    dot.className = "dot offline";
    txt.textContent = drives && drives.length ? `${drives[0].drive_letter} Empty` : "No optical drive";
  }
}

function _isMenuCrawlableDiscType(dtype) {
  const up = (dtype || "").toUpperCase();
  return up === "DVD" || up === "BLU-RAY" || up === "BLURAY";
}

function _discMediaLabel() {
  const up = (state.discScan?.disc_type || state.loadedDrive?.disc_type || "").toUpperCase();
  if (up === "BLU-RAY" || up === "BLURAY") return "Blu-ray";
  if (up === "DVD") return "DVD";
  return "Disc";
}

function updateDiscMenuBarVisibility() {
  const menuBar = document.getElementById("discMenuBar");
  if (!menuBar) return;
  const dtype = (state.discScan?.disc_type || state.loadedDrive?.disc_type || "").toUpperCase();
  const hasCrawl = Boolean(state.discMenuCrawl && (state.discMenuCrawl.menu_screens?.length || state.discScan?.menu_screens?.length));
  menuBar.classList.toggle("hidden", !_isMenuCrawlableDiscType(dtype) && !hasCrawl);
  const btn = document.getElementById("btnParseDvdMenus");
  if (btn && !state.discMenuParsing) {
    btn.textContent = `Parse ${_discMediaLabel()} Menus`;
  }
}

function _setPipeStepState(idx, cls, nodeText, subText) {
  const stepEl = document.getElementById(`pipeStep${idx}`);
  const nodeEl = document.getElementById(`pipeNode${idx}`);
  const subEl = document.getElementById(`pipeSub${idx}`);
  if (stepEl) {
    stepEl.className = `pipe-step ${cls}`;
  }
  if (nodeEl) nodeEl.innerHTML = nodeText;
  if (subEl) subEl.textContent = subText;
  const conn = document.getElementById(`pipeConn${idx}`);
  if (conn) conn.classList.toggle("is-done", cls === "is-done" || cls === "is-skipped");
}

function updateDiscPipeline() {
  const op = state.activeDiscOp;
  const stoppedOp = state.discLastStoppedOp;
  const dtype = (state.discScan?.disc_type || state.loadedDrive?.disc_type || "").toUpperCase();
  const screens = state.discScan?.menu_screens || state.discMenuCrawl?.menu_screens || [];
  const videoCount = screens.filter((s) => s.is_video || (s.duration_sec && s.duration_sec > 0)).length;
  const hasMenuCrawl = screens.length > 0 || (state.discMenuCrawl?.menu_entries?.length || 0) > 0;
  const hasScan = Boolean(state.discScan && (state.discScan.titles || []).length);

  // Step 1: Scan Disc & TMDB
  if (op === "scan") {
    _setPipeStepState(1, "is-active", "1", "Reading disc TOC...");
  } else if (stoppedOp === "scan") {
    _setPipeStepState(1, "is-stopped", "!", "Stopped by user");
  } else if (hasScan) {
    const tag = state.scanFromCache ? " (cached)" : "";
    const step1Txt = state.discSelectedMatch
      ? `${state.discScan.titles.length} title(s) · ${state.discSelectedMatch.title || state.discSelectedMatch.name}`
      : `${state.discScan.titles.length} title(s)${tag}`;
    _setPipeStepState(1, "is-done", "&#10003;", step1Txt);
  } else if (state.loadedDrive) {
    _setPipeStepState(1, "is-pending", "1", "Ready to scan");
  } else {
    _setPipeStepState(1, "is-pending", "1", "Insert disc first");
  }

  // Step 2: Parse Disc Menus (DVD & Blu-ray)
  if (op === "menu_parse") {
    _setPipeStepState(2, "is-active", "2", `Crawling ${_discMediaLabel()} menus...`);
  } else if (stoppedOp === "menu_parse") {
    _setPipeStepState(2, "is-stopped", "!", "Stopped by user");
  } else if (hasMenuCrawl) {
    const tag = state.menuFromCache ? " (cached)" : "";
    _setPipeStepState(2, "is-done", "&#10003;", `${videoCount} item(s) mapped${tag}`);
  } else if (dtype && !_isMenuCrawlableDiscType(dtype)) {
    _setPipeStepState(2, "is-skipped", "&mdash;", `Skipped (${dtype})`);
  } else if (state.loadedDrive) {
    _setPipeStepState(2, "is-pending", "2", `Ready for ${_discMediaLabel()} crawl`);
  } else {
    _setPipeStepState(2, "is-pending", "2", "Waiting for disc");
  }

  // Step 3: Configure Titles
  if (hasScan) {
    const selCount = document.querySelectorAll("#discTitlesTable .disc-title-cb:checked").length || state.discScan.titles.length;
    const matchedTxt = `${selCount} title(s) checked`;
    _setPipeStepState(3, op === "rip" || state.ripStage === "done" ? "is-done" : "is-active", op === "rip" || state.ripStage === "done" ? "&#10003;" : "3", matchedTxt);
  } else {
    _setPipeStepState(3, "is-pending", "3", "Names, Folders & Flags");
  }

  // Step 4: Rip & Tag (1 Pass)
  if (op === "rip") {
    const stageTxt = state.ripStage === "tagging"
      ? "Tagging tracks..."
      : state.ripStage === "renaming"
        ? "Renaming MKVs..."
        : "Reading disc (1 pass)...";
    _setPipeStepState(4, "is-active", "4", stageTxt);
  } else if (stoppedOp === "rip") {
    _setPipeStepState(4, "is-stopped", "!", "Rip stopped");
  } else if (state.ripStage === "done" && state.ripCompleteInfo) {
    const cnt = (state.ripCompleteInfo.files || []).length;
    _setPipeStepState(4, "is-done", "&#10003;", `Done (${cnt} MKV${cnt === 1 ? "" : "s"})`);
  } else {
    _setPipeStepState(4, "is-pending", "4", "Single-pass rip & rename");
  }

  // Cache status badges
  const scanBadge = document.getElementById("discScanCacheBadge");
  const forceScanBtn = document.getElementById("btnForceScanDisc");
  if (scanBadge) scanBadge.classList.toggle("hidden", !(hasScan && state.scanFromCache));
  if (forceScanBtn) forceScanBtn.classList.toggle("hidden", !hasScan);

  const menuBadge = document.getElementById("discMenuCacheBadge");
  const reparseBtn = document.getElementById("btnReparseDvdMenus");
  if (menuBadge) menuBadge.classList.toggle("hidden", !(hasMenuCrawl && state.menuFromCache));
  if (reparseBtn) reparseBtn.classList.toggle("hidden", !hasMenuCrawl);

  const headerPill = document.getElementById("discCacheStatusPill");
  if (headerPill) {
    if (hasScan && state.scanFromCache) {
      headerPill.textContent = "Scan Cached";
      headerPill.classList.remove("hidden");
    } else if (hasMenuCrawl && state.menuFromCache) {
      headerPill.textContent = "Menus Cached";
      headerPill.classList.remove("hidden");
    } else {
      headerPill.classList.add("hidden");
    }
  }
}

function updateDiscOpButtons() {
  const op = state.activeDiscOp;
  const busy = Boolean(op);
  const stopTop = document.getElementById("btnStopDiscOp");
  const stopInline = document.getElementById("btnStopDiscOpInline");
  const opBar = document.getElementById("discActiveOpBar");
  const opTitle = document.getElementById("discActiveOpTitle");

  [stopTop, stopInline].forEach((b) => {
    if (!b) return;
    b.classList.toggle("hidden", !busy);
    b.disabled = Boolean(state.discStopping);
    b.textContent = state.discStopping ? "Stopping..." : (b.id === "btnStopDiscOp" ? "■ Stop" : "■ Stop Operation");
  });

  if (opBar) {
    const showDoneRip = !busy && (state.ripStage === "done" || state.ripStage === "error");
    opBar.classList.toggle("hidden", !busy && !showDoneRip);
  }
  if (opTitle && busy) {
    if (state.discStopping) {
      opTitle.textContent = `Stopping ${op}...`;
    } else if (op === "scan") {
      opTitle.textContent = "Step 1 Active: Scanning Optical Disc (MakeMKV)...";
    } else if (op === "menu_parse") {
      opTitle.textContent = `Step 2 Active: Crawling ${_discMediaLabel()} Menus (Headless VLC + AI)...`;
    } else if (op === "rip") {
      opTitle.textContent = "Step 4 Active: Single-Pass Disc Rip, Track Tagging & Rename...";
    }
  } else if (opTitle && state.ripStage === "done") {
    opTitle.textContent = "Step 4 Complete: Ripped, Tagged & Renamed!";
  } else if (opTitle && state.ripStage === "error") {
    opTitle.textContent = "Step 4 Error";
  }

  const scanBtn = document.getElementById("btnScanDisc");
  const quickBtn = document.getElementById("btnQuickScan");
  const forceScanBtn = document.getElementById("btnForceScanDisc");
  const parseBtn = document.getElementById("btnParseDvdMenus");
  const reparseBtn = document.getElementById("btnReparseDvdMenus");
  const ripBtn = document.getElementById("btnRipSelected");

  if (scanBtn) scanBtn.disabled = busy;
  if (quickBtn) quickBtn.disabled = busy;
  if (forceScanBtn) forceScanBtn.disabled = busy;
  if (parseBtn) parseBtn.disabled = busy;
  if (reparseBtn) reparseBtn.disabled = busy;
  if (ripBtn) ripBtn.disabled = busy;
}

async function stopDiscOperation() {
  if (!state.activeDiscOp || state.discStopping) return;
  state.discStopping = true;
  updateDiscOpButtons();
  try {
    const res = await api("/api/disc/stop", { method: "POST" });
    if (!res?.stopping) {
      state.activeDiscOp = null;
      state.discStopping = false;
      setDiscScanningUI(false);
      setDiscMenuParsingUI(false);
      updateDiscPipeline();
      updateDiscOpButtons();
      refreshDiscStatus().catch(() => {});
    } else {
      setTimeout(() => {
        if (state.discStopping) {
          refreshDiscStatus().catch(() => {});
        }
      }, 2500);
    }
  } catch (err) {
    state.discStopping = false;
    updateDiscOpButtons();
    alert(err.message);
  }
}

function updateDiscScanProgress(p) {
  if (!p) return;
  const opBar = document.getElementById("discActiveOpBar");
  const box = document.getElementById("scanProgressBox");
  const fill = document.getElementById("scanProgressFill");
  const txt = document.getElementById("scanProgressText");
  if (!box || !fill || !txt) return;
  if (opBar) opBar.classList.remove("hidden");
  box.classList.remove("hidden");
  const pct = p.pct ?? 0;
  fill.style.width = `${pct}%`;
  const elapsed = p.elapsed_sec != null ? ` (${fmtDur(p.elapsed_sec)} elapsed)` : "";
  txt.textContent = `${p.message || "Scanning disc with MakeMKV..."}${elapsed}`;
}

function setDiscScanningUI(scanning, volumeName = "", scanStatus = null) {
  const btn = document.getElementById("btnScanDisc");
  const box = document.getElementById("scanProgressBox");
  if (btn) btn.textContent = scanning ? "Scanning..." : "Scan Loaded Disc";
  if (scanning) {
    state.activeDiscOp = "scan";
    document.getElementById("discMeta").innerHTML =
      `Scanning disc <strong>${esc(volumeName || "(reading)")}</strong> with MakeMKV (cached automatically once complete)...`;
    if (scanStatus) {
      updateDiscScanProgress(scanStatus);
    } else if (box) {
      box.classList.remove("hidden");
    }
  } else if (box) {
    box.classList.add("hidden");
  }
  updateDiscOpButtons();
}

function updateRipProgressUI(p) {
  const box = document.getElementById("ripProgressBox");
  const substeps = document.getElementById("ripSubsteps");
  const fill = document.getElementById("ripProgressFill");
  const txt = document.getElementById("ripProgressText");
  if (!box || !fill || !txt) return;

  if (!p) {
    box.classList.add("hidden");
    if (substeps) substeps.classList.add("hidden");
    state.ripStage = null;
    updateDiscOpButtons();
    return;
  }

  document.getElementById("discActiveOpBar")?.classList.remove("hidden");
  box.classList.remove("hidden");
  if (substeps) substeps.classList.remove("hidden");

  if (p.error) {
    state.ripStage = "error";
    txt.textContent = `Rip error: ${p.error}`;
    updateDiscOpButtons();
    return;
  }

  if (p.stage === "done" && p.completeData) {
    const d = p.completeData;
    fill.style.width = "100%";
    document.querySelectorAll("#ripSubsteps .rip-chip").forEach((ch) => {
      ch.classList.remove("is-active");
      ch.classList.add("is-done");
    });
    const safeDir = esc(d.dest_dir).replaceAll("\\", "\\\\");
    const actionBtn = d.media_type === "tv"
      ? `<button class="btn btn-sm btn-primary" onclick="openFolderInTv('${safeDir}')">Analyze in TV Shows Tab</button>`
      : `<button class="btn btn-sm btn-primary" onclick="openFolderInMovies('${safeDir}')">Analyze in Movies Tab</button>`;
    const appliedTrackCnt = (d.track_edits_applied || []).filter((x) => x.status === "applied").length;
    const renamedCnt = (d.renamed_files || []).length;
    const extras = [];
    if (appliedTrackCnt > 0) extras.push(`Updated ${appliedTrackCnt} track(s)`);
    if (renamedCnt > 0) extras.push(`Organized ${renamedCnt} file(s)`);
    const extraNote = extras.length ? ` ${extras.join(" &bull; ")}.` : "";
    txt.innerHTML = `Rip complete! Output: <code>${esc(d.dest_dir)}</code> (${(d.files || []).length} file(s)).${extraNote} ${actionBtn}`;
    updateDiscOpButtons();
    return;
  }

  const stage = p.stage || "ripping";
  state.ripStage = stage;
  const subNum = Number(p.substep || (stage === "tagging" ? 2 : stage === "renaming" ? 3 : 1));
  document.querySelectorAll("#ripSubsteps .rip-chip").forEach((ch) => {
    const n = Number(ch.dataset.substep || 0);
    ch.classList.toggle("is-done", n < subNum);
    ch.classList.toggle("is-active", n === subNum);
  });

  const pct = p.total_pct ?? p.current_pct ?? 0;
  const elapsed = p.elapsed_sec != null ? ` · ${fmtDur(p.elapsed_sec)} elapsed` : "";
  const modeTag = p.mode === "single_pass" ? "Single-Pass" : (p.steps > 1 ? `Target ${p.step || 1}/${p.steps}` : "Disc");
  fill.style.width = `${pct}%`;
  txt.textContent = `${modeTag} (${pct}%${elapsed}) — ${p.message || ""}`;
}

function renderDiscMenuScreens(screens) {
  const screensEl = document.getElementById("discMenuScreensPreview");
  if (!screensEl) return;
  screensEl.innerHTML = (screens || [])
    .map((ms, idx) => {
      const isVideo = Boolean(ms.is_video || (ms.duration_sec && ms.duration_sec > 0));
      const imgHtml = ms.thumb_id
        ? `<img src="/api/thumbs/${esc(ms.thumb_id)}" loading="lazy" />`
        : "";
      if (isVideo) {
        const timeText = ms.duration_str || fmtDur(ms.duration_sec);
        let mapBadge = `<span class="badge low">${state.discScan ? "Click to link #ID" : "Scan Step 1 to match #ID"}</span>`;
        if (ms.kind === "commentary" && ms.matched_makemkv_title_id != null) {
          mapBadge = `<span class="badge medium">Audio Track (#${esc(ms.matched_makemkv_title_id)})</span>`;
        } else if (ms.matched_makemkv_title_id != null) {
          const folderBadge = ms.suggested_folder ? ` <span class="badge">${esc(ms.suggested_folder)}</span>` : "";
          mapBadge = `<span class="badge high">MKV #${esc(ms.matched_makemkv_title_id)}</span>${folderBadge}`;
        }
        return `<div class="menu-screen-card is-video" role="button" tabindex="0" onclick="openMenuAssocModal(${idx})" title="Click to view screenshot and link/edit MakeMKV Title ID">
          ${imgHtml}
          <div><strong>${esc(ms.menu_title || "Video")}</strong></div>
          <div class="menu-video-time">&#9654; ${esc(timeText)}</div>
          <div class="menu-video-meta">${mapBadge}</div>
        </div>`;
      }
      return `<div class="menu-screen-card" role="button" tabindex="0" onclick="openMenuAssocModal(${idx})" title="Click to view screenshot or link a MakeMKV Title ID">
        ${imgHtml}
        <div><strong>${esc(ms.menu_title || "Menu")}</strong></div>
        <div class="muted">${esc(ms.menu_type)} &bull; ${ms.item_count} items</div>
      </div>`;
    })
    .join("");
}

async function refreshDiscStatus() {
  const data = await api("/api/disc/status");
  updateDriveBanner(data.drives);
  state.discMenuCrawl = data.last_menu_crawl || null;
  state.scanFromCache = Boolean(data.scan_from_cache);
  state.menuFromCache = Boolean(data.menu_from_cache);
  state.activeDiscOp = data.active_operation || null;
  if (!state.activeDiscOp) {
    state.discStopping = false;
  }

  if (data.scan_in_progress) {
    setDiscScanningUI(true, data.scanning_volume || "", data.scan_status || null);
  } else {
    setDiscScanningUI(false);
  }
  setDiscMenuParsingUI(Boolean(data.menu_parse_in_progress), data.menu_parse_status || null);
  if (data.rip_in_progress && data.rip_status) {
    updateRipProgressUI(data.rip_status);
  }

  updateDiscMenuBarVisibility();
  if (data.last_scan) {
    state.discScan = data.last_scan;
    renderDiscScan(data.last_scan);
  } else if (state.discMenuCrawl?.menu_screens?.length) {
    renderDiscMenuScreens(state.discMenuCrawl.menu_screens);
  }
  updateDiscPipeline();
  updateDiscOpButtons();
}

function sanitizeWinPathPart(str) {
  return String(str || "")
    .replaceAll(": ", "- ")
    .replaceAll(":", "-")
    .replace(/[<>:"/\\|?*]/g, "")
    .replace(/\s{2,}/g, " ")
    .trim();
}

function setDiscMediaType(mtype) {
  state.discMediaType = mtype || "movie";
  document.getElementById("btnDiscTypeMovie")?.classList.toggle("btn-toggle-active", state.discMediaType === "movie");
  document.getElementById("btnDiscTypeTv")?.classList.toggle("btn-toggle-active", state.discMediaType === "tv");
  document.getElementById("btnDiscTypeStaging")?.classList.toggle("btn-toggle-active", state.discMediaType === "staging");
  document.getElementById("discTvSeasonWrap")?.classList.toggle("hidden", state.discMediaType !== "tv");

  if (state.discScan) {
    if (state.discMediaType === "movie" && (state.discScan.tmdb_movie_matches || []).length) {
      renderDiscTmdbMatches(state.discScan.tmdb_movie_matches, "movie", true);
    } else if (state.discMediaType === "tv" && (state.discScan.tmdb_tv_matches || []).length) {
      renderDiscTmdbMatches(state.discScan.tmdb_tv_matches, "tv", true);
    }
  }
  updateDiscDestPath();
}

function updateRowTargetPreview(tr) {
  if (!tr) return;
  const previewEl = tr.querySelector(".disc-target-preview");
  if (!previewEl) return;
  const label = (tr.querySelector(".disc-menu-label-in")?.value || "").trim();
  const folder = (tr.querySelector(".disc-folder-sel")?.value || "").trim();
  const origFname = tr.dataset.discFname || "";
  const isMain = tr.dataset.isMain === "1";

  let targetName = origFname;
  if (label) {
    const clean = label.replace(/\.mkv$/i, "").trim();
    const safe = sanitizeWinPathPart(clean);
    if (safe) targetName = `${safe}.mkv`;
  } else if (isMain && state.discMediaType !== "tv") {
    const fallback = getEffectiveMainMovieName();
    if (fallback) targetName = `${fallback}.mkv`;
  }
  const rel = folder ? `${folder}\\${targetName}` : targetName;
  previewEl.innerHTML = `&rarr; <code>${esc(rel)}</code>`;
}

function syncMainFeatureRowName() {
  if (!state.discScan || state.discMediaType === "tv") return;
  const movieName = getEffectiveMainMovieName();
  document.querySelectorAll("#discTitlesTable tbody tr[data-disc-tid]").forEach((tr) => {
    const tid = Number(tr.dataset.discTid);
    const tObj = (state.discScan.titles || []).find((x) => x.title_id === tid);
    const isMain = tObj ? isMainFeatureTitle(tObj) : tr.dataset.isMain === "1";
    const edit = state.discTitleEdits[tid];
    const inp = tr.querySelector(".disc-menu-label-in");
    if (isMain && inp && movieName && (!edit || !edit.customLabel)) {
      inp.value = movieName;
      const cbEl = tr.querySelector(".disc-title-cb");
      const curChecked = cbEl ? Boolean(cbEl.checked) : undefined;
      state.discTitleEdits[tid] = {
        ...(edit || {}),
        ...(edit?.checked != null ? {} : (curChecked !== undefined ? { checked: curChecked } : {})),
        label: movieName,
        customLabel: false,
      };
    }
    updateRowTargetPreview(tr);
  });
}

function updateDiscDestPath() {
  const destInput = document.getElementById("ripDestDir");
  if (!destInput || !state.config) return;
  const moviesRoot = state.config.movies_dir || "F:\\Movies";
  const tvRoot = state.config.tv_dir || "F:\\TV";
  const stagingRoot = state.config.staging_dir || "F:\\_MKVStaging";

  const sel = state.discSelectedMatch;
  if (state.discMediaType === "movie") {
    const rawTitle = sel?.title || (state.discScan?.volume_name || "DiscMovie").replaceAll("_", " ");
    const yr = sel?.year || "";
    const folder = sanitizeWinPathPart(yr && !rawTitle.includes(`(${yr})`) ? `${rawTitle} (${yr})` : rawTitle);
    destInput.value = `${moviesRoot}\\${folder}`;
  } else if (state.discMediaType === "tv") {
    const rawShow = sel?.name || (state.discScan?.volume_name || "DiscShow").replaceAll("_", " ");
    const sNum = Math.max(0, parseInt(document.getElementById("discTvSeasonNum")?.value || "1", 10) || 0);
    const seasonFolder = `Season ${String(sNum).padStart(2, "0")}`;
    destInput.value = `${tvRoot}\\${sanitizeWinPathPart(rawShow)}\\${seasonFolder}`;
  } else {
    const cleanVol = sanitizeWinPathPart((state.discScan?.volume_name || "DiscRip").replaceAll("_", " "));
    destInput.value = `${stagingRoot}\\${cleanVol}`;
  }
  syncMainFeatureRowName();
  updateDiscPipeline();
}

function renderDiscTmdbMatches(matches, mediaType, configured = true) {
  state.discTmdbResults = matches || [];
  const box = document.getElementById("discTmdbResults");
  if (!box) return;
  if (!configured) {
    box.innerHTML = `<span class="muted">Add a TMDB API key in Settings &amp; History to match disc titles automatically.</span>`;
    return;
  }
  if (!state.discTmdbResults.length) {
    box.innerHTML = `<span class="muted">No TMDB ${mediaType === "tv" ? "TV" : "movie"} matches yet — refine the title or switch Movie/TV above.</span>`;
    return;
  }
  const cards = state.discTmdbResults
    .map((m, i) => {
      const isTv = mediaType === "tv" || Boolean(m.name && !m.title);
      const displayTitle = isTv ? m.name : m.title;
      const yearLabel = isTv ? (m.year_span || m.year || "?") : (m.year || "?");
      const poster = m.poster_url
        ? `<img class="tmdb-poster" src="${esc(m.poster_url)}" alt="${esc(displayTitle)}" loading="lazy" />`
        : `<div class="tmdb-poster-placeholder">No Poster</div>`;
      const badges = [];
      if (isTv) {
        (m.networks || []).slice(0, 2).forEach((n) => badges.push(`<span class="badge medium">${esc(n)}</span>`));
        if (m.number_of_seasons != null) badges.push(`<span class="badge high">${m.number_of_seasons}s · ${m.number_of_episodes ?? "?"} eps</span>`);
      } else {
        if (m.runtime_min != null) {
          const diffCls = m.runtime_diff_sec != null && m.runtime_diff_sec <= 120 ? "high" : "low";
          badges.push(`<span class="badge ${diffCls}">${m.runtime_min} min${m.runtime_diff_sec != null ? ` · diff ${Math.round(m.runtime_diff_sec)}s` : ""}</span>`);
        }
      }
      (m.genres || []).slice(0, 3).forEach((g) => badges.push(`<span class="badge">${esc(g)}</span>`));
      if (m.vote_average) badges.push(`<span class="badge">&#9733; ${esc(m.vote_average)}</span>`);
      return `<div class="tmdb-card">
        ${poster}
        <div>
          <div><strong>${esc(displayTitle)}</strong> <span class="badge">${esc(yearLabel)}</span></div>
          <div class="tmdb-meta-row">${badges.join("")}</div>
          ${m.overview ? `<div class="tmdb-overview">${esc(m.overview)}</div>` : ""}
        </div>
        <button type="button" class="btn btn-sm btn-primary" onclick="selectDiscTmdbByIndex(${i})">Select</button>
      </div>`;
    })
    .join("");
  box.innerHTML = cards;
}

window.selectDiscTmdbByIndex = function (idx) {
  const m = state.discTmdbResults[idx];
  if (!m) return;
  const isTv = Boolean(m.name && !m.title);
  state.discSelectedMatch = {
    id: m.id,
    media_type: isTv ? "tv" : "movie",
    title: m.title || m.name || "",
    name: m.name || m.title || "",
    year: m.year || "",
    year_span: m.year_span || m.year || "",
  };
  setDiscMediaType(isTv ? "tv" : "movie");
  const label = isTv
    ? `${m.name} (${m.year_span || m.year || "?"})`
    : `${m.title} (${m.year || "?"})`;
  document.getElementById("discTmdbSelected").innerHTML =
    `<span class="tmdb-selected-pill"><strong>Matched:</strong> ${esc(label)} <button type="button" class="btn btn-sm" onclick="clearDiscTmdbMatch()">Clear</button></span>`;
  document.getElementById("discTmdbResults").innerHTML = "";
};

window.clearDiscTmdbMatch = function () {
  state.discSelectedMatch = null;
  document.getElementById("discTmdbSelected").innerHTML = "";
  updateDiscDestPath();
};

async function searchDiscTmdb() {
  const q = document.getElementById("discTmdbQuery").value.trim();
  if (!q) return;
  const yearVal = (document.getElementById("discTmdbYear")?.value || "").trim();
  const mode = state.discMediaType === "tv" ? "tv" : "movie";
  const box = document.getElementById("discTmdbResults");
  const btn = document.getElementById("btnDiscTmdbSearch");
  btn.disabled = true;
  btn.textContent = "Searching...";
  box.innerHTML = `<span class="muted">Searching TMDB...</span>`;
  try {
    let url = mode === "tv"
      ? `/api/tmdb/search-tv?query=${encodeURIComponent(q)}&limit=12`
      : `/api/tmdb/search-movie?query=${encodeURIComponent(q)}&limit=12`;
    if (mode === "movie" && state.discScan?.titles?.length) {
      const mainT = state.discScan.titles.find((t) => t.role_guess === "main_feature");
      if (mainT?.duration_sec) url += `&runtime_sec=${encodeURIComponent(mainT.duration_sec)}`;
    }
    if (yearVal && /^\d{4}$/.test(yearVal)) url += `&year=${encodeURIComponent(yearVal)}`;
    const res = await api(url);
    renderDiscTmdbMatches(res.results || [], mode, res.configured !== false);
  } catch (err) {
    box.innerHTML = `<span class="muted" style="color:#fca5a5;">TMDB search failed: ${esc(err.message)}</span>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Search TMDB";
  }
}

function setDiscMenuParsingUI(parsing, status = null) {
  state.discMenuParsing = parsing;
  const btn = document.getElementById("btnParseDvdMenus");
  const opBar = document.getElementById("discActiveOpBar");
  const box = document.getElementById("menuParseProgressBox");
  const fill = document.getElementById("menuParseProgressFill");
  const txt = document.getElementById("menuParseProgressText");
  if (btn) {
    const lbl = _discMediaLabel();
    btn.textContent = parsing ? `Crawling ${lbl} Menus...` : `Parse ${lbl} Menus`;
  }
  if (box && parsing) {
    state.activeDiscOp = "menu_parse";
    if (opBar) opBar.classList.remove("hidden");
    box.classList.remove("hidden");
    if (fill) fill.style.width = `${status?.pct ?? 5}%`;
    if (txt) txt.textContent = `${status?.message || "Crawling menus..."} (${status?.entries_found ?? 0} item(s) mapped)`;
  } else if (box && !parsing) {
    box.classList.add("hidden");
  }
  updateDiscOpButtons();
}

async function parseDvdMenus(force = false) {
  const driveRoot = state.discScan?.drive_root || state.loadedDrive?.root_path || "";
  if (!driveRoot) return alert("Insert a loaded DVD or Blu-ray first.");
  setLogDockExpanded(true);
  state.discLastStoppedOp = null;
  if (force) {
    state.discTitleEdits = {};
  }
  const provider = document.getElementById("discMenuAiProvider")?.value || "ollama";
  setDiscMenuParsingUI(true, { pct: 5, message: `Starting headless VLC ${_discMediaLabel()} menu crawl...`, entries_found: 0 });
  updateDiscPipeline();
  try {
    const res = await api("/api/disc/parse-menus", {
      method: "POST",
      body: JSON.stringify({
        drive_root: driveRoot,
        provider,
        max_screens: 35,
        max_depth: 5,
        force: Boolean(force),
      }),
    });
    if (res.cached) {
      state.activeDiscOp = null;
      state.menuFromCache = true;
      setDiscMenuParsingUI(false);
      await refreshDiscStatus();
    }
  } catch (err) {
    state.activeDiscOp = null;
    setDiscMenuParsingUI(false);
    updateDiscPipeline();
    alert(err.message);
  }
}

async function scanDisc(force = false) {
  setLogDockExpanded(true);
  state.discLastStoppedOp = null;
  try {
    const res = await api("/api/disc/scan", {
      method: "POST",
      body: JSON.stringify({ force: Boolean(force) }),
    });
    if (res.cached) {
      state.activeDiscOp = null;
      state.scanFromCache = true;
      setDiscScanningUI(false);
      await refreshDiscStatus();
    } else if (res.started || res.scan_in_progress) {
      state.activeDiscOp = "scan";
      setDiscScanningUI(true, res.volume_name || "");
      updateDiscPipeline();
    }
  } catch (err) {
    state.activeDiscOp = null;
    setDiscScanningUI(false);
    updateDiscPipeline();
    alert(err.message);
  }
}

const DISC_AUDIO_PRESETS = {
  "": null,
  commentary: { label: "Commentary", name: "Commentary", flag_commentary: true, flag_visual_impaired: false },
  directors_commentary: { label: "Director's Commentary", name: "Director's Commentary", flag_commentary: true, flag_visual_impaired: false },
  cast_commentary: { label: "Cast & Crew Commentary", name: "Cast & Crew Commentary", flag_commentary: true, flag_visual_impaired: false },
  audio_description: { label: "Audio Description", name: "Audio Description", flag_commentary: false, flag_visual_impaired: true },
  main_51: { label: "Main Audio (5.1)", name: "Surround 5.1", flag_commentary: false, flag_visual_impaired: false, flag_default: true },
  main_20: { label: "Main Audio (Stereo)", name: "Stereo", flag_commentary: false, flag_visual_impaired: false },
};

const DISC_SUB_PRESETS = {
  "": null,
  forced: { label: "Forced", name: "Forced", flag_forced: true, flag_default: true },
  eng_forced: { label: "English (Forced)", name: "English (Forced)", flag_forced: true, flag_default: true },
  sdh: { label: "SDH / Hearing Impaired", name: "SDH", flag_forced: false },
  comm_subs: { label: "Commentary Subtitles", name: "Commentary Subtitles", flag_forced: false },
};

function _discTitleTypedStreams(t) {
  let aIdx = 0;
  let sIdx = 0;
  const out = [];
  (t.streams || []).forEach((s) => {
    if (s.stream_type === "audio") {
      aIdx += 1;
      out.push({ stream: s, track_type: "audio", type_index: aIdx, key: `audio:${aIdx}` });
    } else if (s.stream_type === "subtitles") {
      sIdx += 1;
      out.push({ stream: s, track_type: "subtitles", type_index: sIdx, key: `subtitles:${sIdx}` });
    }
  });
  return out;
}

window.toggleDiscTracksDrawer = function (titleId) {
  const tid = Number(titleId);
  if (state.discOpenTrackDrawers.has(tid)) {
    state.discOpenTrackDrawers.delete(tid);
  } else {
    state.discOpenTrackDrawers.add(tid);
  }
  const drawer = document.querySelector(`#discTitlesTable tr.disc-tracks-drawer[data-tracks-for="${tid}"]`);
  const btn = document.querySelector(`#discTitlesTable tr[data-disc-tid="${tid}"] .disc-tracks-toggle-btn`);
  if (drawer) drawer.classList.toggle("hidden", !state.discOpenTrackDrawers.has(tid));
  if (btn) btn.innerHTML = btn.innerHTML.replace(/[▾▴]/, state.discOpenTrackDrawers.has(tid) ? "&#9652;" : "&#9662;");
};

function _refreshDiscTitleTrackBadge(titleId) {
  const tid = Number(titleId);
  const titleObj = (state.discScan?.titles || []).find((x) => x.title_id === tid);
  if (!titleObj) return;
  const typed = _discTitleTypedStreams(titleObj);
  const aCnt = typed.filter((x) => x.track_type === "audio").length;
  const sCnt = typed.filter((x) => x.track_type === "subtitles").length;
  const editCnt = Object.keys(state.discTrackEdits[tid] || {}).length;
  const btn = document.querySelector(`#discTitlesTable tr[data-disc-tid="${tid}"] .disc-tracks-toggle-btn`);
  if (btn) {
    const arrow = state.discOpenTrackDrawers.has(tid) ? "&#9652;" : "&#9662;";
    const editTag = editCnt > 0 ? ` <span class="badge high">${editCnt} edit</span>` : "";
    btn.innerHTML = `Tracks (${aCnt}a/${sCnt}s)${editTag} ${arrow}`;
  }
}

window.onDiscTrackPreset = function (titleId, key, trackType, presetVal) {
  const presets = trackType === "audio" ? DISC_AUDIO_PRESETS : DISC_SUB_PRESETS;
  const p = presets[presetVal];
  const row = document.querySelector(`#discTitlesTable tr.disc-tracks-drawer[data-tracks-for="${titleId}"] tr[data-track-key="${key}"]`);
  if (!row) return;
  if (p) {
    const nameIn = row.querySelector(".disc-track-name-in");
    if (nameIn && p.name != null) nameIn.value = p.name;
    const commCb = row.querySelector(".disc-track-comm-cb");
    const viCb = row.querySelector(".disc-track-vi-cb");
    const forcedCb = row.querySelector(".disc-track-forced-cb");
    const defCb = row.querySelector(".disc-track-def-cb");
    if (commCb && p.flag_commentary !== undefined) commCb.checked = Boolean(p.flag_commentary);
    if (viCb && p.flag_visual_impaired !== undefined) viCb.checked = Boolean(p.flag_visual_impaired);
    if (forcedCb && p.flag_forced !== undefined) forcedCb.checked = Boolean(p.flag_forced);
    if (defCb && p.flag_default !== undefined) defCb.checked = Boolean(p.flag_default);
  }
  window.onDiscTrackEdit(titleId, key, trackType, Number(row.dataset.typeIndex), row.dataset.langCode || "", presetVal);
};

window.onDiscTrackEdit = function (titleId, key, trackType, typeIndex, langCode, presetOverride = null) {
  const tid = Number(titleId);
  const row = document.querySelector(`#discTitlesTable tr.disc-tracks-drawer[data-tracks-for="${tid}"] tr[data-track-key="${key}"]`);
  if (!row) return;
  const nameVal = row.querySelector(".disc-track-name-in")?.value ?? "";
  const presetVal = presetOverride !== null ? presetOverride : (row.querySelector(".disc-track-preset-sel")?.value || "");
  const editObj = {
    track_type: trackType,
    type_index: Number(typeIndex),
    lang_code: langCode || "",
    preset: presetVal,
    name: nameVal,
  };
  if (trackType === "audio") {
    editObj.flag_commentary = Boolean(row.querySelector(".disc-track-comm-cb")?.checked);
    editObj.flag_visual_impaired = Boolean(row.querySelector(".disc-track-vi-cb")?.checked);
    editObj.flag_default = Boolean(row.querySelector(".disc-track-def-cb")?.checked);
  } else {
    editObj.flag_forced = Boolean(row.querySelector(".disc-track-forced-cb")?.checked);
    editObj.flag_default = Boolean(row.querySelector(".disc-track-def-cb")?.checked);
  }
  if (!state.discTrackEdits[tid]) state.discTrackEdits[tid] = {};
  state.discTrackEdits[tid][key] = editObj;
  row.classList.add("disc-track-edited");
  _refreshDiscTitleTrackBadge(tid);
};

window.openMenuAssocModal = function (screenIdx) {
  const scan = state.discScan;
  const screens = scan?.menu_screens || state.discMenuCrawl?.menu_screens || [];
  if (!screens[screenIdx]) return;
  state.assocScreenIdx = screenIdx;
  const ms = screens[screenIdx];

  const imgEl = document.getElementById("menuAssocImg");
  const rawEl = document.getElementById("menuAssocRawLink");
  if (ms.thumb_id) {
    imgEl.src = `/api/thumbs/${encodeURIComponent(ms.thumb_id)}`;
    imgEl.classList.remove("hidden");
    rawEl.href = `/api/thumbs/${encodeURIComponent(ms.thumb_id)}`;
    rawEl.classList.remove("hidden");
  } else {
    imgEl.classList.add("hidden");
    rawEl.classList.add("hidden");
  }

  const durTxt = ms.duration_sec ? `&#9654; ${esc(ms.duration_str || fmtDur(ms.duration_sec))}` : esc(ms.menu_type || "Menu");
  const curMatchTxt = ms.matched_makemkv_title_id != null ? ` &bull; Linked: MKV #${esc(ms.matched_makemkv_title_id)}` : " &bull; Unmatched";
  document.getElementById("menuAssocMeta").innerHTML = `${durTxt}${curMatchTxt}`;

  document.getElementById("menuAssocLabelInput").value = ms.menu_title || "";

  const folderSel = document.getElementById("menuAssocFolderSelect");
  folderSel.innerHTML = [`<option value="">(Main / Unsorted)</option>`]
    .concat(
      EXTRA_FOLDERS.map(
        (f) => `<option value="${esc(f)}" ${f.toLowerCase() === String(ms.suggested_folder || "").toLowerCase() ? "selected" : ""}>${esc(f)}</option>`
      )
    )
    .join("");

  const titles = scan?.titles || [];
  let closestTid = null;
  let closestDiff = Infinity;
  if (ms.duration_sec > 0) {
    titles.forEach((t) => {
      const d = Math.abs((t.duration_sec || 0) - ms.duration_sec);
      if (d < closestDiff) {
        closestDiff = d;
        closestTid = t.title_id;
      }
    });
  }

  const titleSel = document.getElementById("menuAssocTitleSelect");
  const curTid = ms.matched_makemkv_title_id;
  const opts = [
    `<option value="">${titles.length ? "(Unassigned)" : "(Run Step 1 Scan Disc first to link a #ID)"}</option>`,
  ].concat(
    titles.map((t) => {
      const curLbl = t.menu_label ? ` [${t.menu_label}]` : "";
      const nearTag = (t.title_id === closestTid && closestDiff <= 30) ? ` (±${Math.round(closestDiff)}s closest)` : "";
      const selAttr = curTid === t.title_id ? "selected" : "";
      return `<option value="${t.title_id}" ${selAttr}>#${t.title_id} — ${esc(t.duration_str)} — ${esc(t.output_filename)}${esc(curLbl)}${esc(nearTag)}</option>`;
    })
  );
  titleSel.innerHTML = opts.join("");
  if (curTid == null && closestTid != null && closestDiff <= 25) {
    titleSel.value = String(closestTid);
  }
  const saveBtn = document.getElementById("btnSaveMenuAssoc");
  if (saveBtn) saveBtn.disabled = titles.length === 0;

  document.getElementById("menuAssocModal")?.classList.remove("hidden");
};

window.closeMenuAssocModal = function () {
  state.assocScreenIdx = null;
  document.getElementById("menuAssocModal")?.classList.add("hidden");
};

async function saveMenuAssociation() {
  if (state.assocScreenIdx == null) return;
  const idx = state.assocScreenIdx;
  const rawTid = document.getElementById("menuAssocTitleSelect").value;
  const titleId = rawTid === "" ? null : Number(rawTid);
  const menuLabel = document.getElementById("menuAssocLabelInput").value.trim();
  const suggestedFolder = document.getElementById("menuAssocFolderSelect").value;
  const btn = document.getElementById("btnSaveMenuAssoc");
  btn.disabled = true;
  btn.textContent = "Saving...";
  try {
    const updatedScan = await api("/api/disc/associate-menu", {
      method: "POST",
      body: JSON.stringify({
        screen_index: idx,
        title_id: titleId,
        menu_label: menuLabel,
        suggested_folder: suggestedFolder,
      }),
    });
    state.discScan = updatedScan;
    if (titleId != null) {
      delete state.discTitleEdits[titleId];
    }
    window.closeMenuAssocModal();
    renderDiscScan(updatedScan);
    if (titleId != null) {
      const tr = document.querySelector(`#discTitlesTable tr[data-disc-tid="${titleId}"]`);
      if (tr) {
        const cb = tr.querySelector(".disc-title-cb");
        if (cb) cb.checked = true;
        tr.classList.add("row-flash");
        tr.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Apply Association";
  }
}

window.onDiscTitleFieldChange = function (titleId) {
  const tid = Number(titleId);
  const tr = document.querySelector(`#discTitlesTable tbody tr[data-disc-tid="${tid}"]`);
  if (!tr) return;
  const label = tr.querySelector(".disc-menu-label-in")?.value || "";
  const folder = tr.querySelector(".disc-folder-sel")?.value || "";
  const checked = Boolean(tr.querySelector(".disc-title-cb")?.checked);
  const prev = state.discTitleEdits[tid] || {};
  const isMain = tr.dataset.isMain === "1";
  const movieName = getEffectiveMainMovieName();
  const customLabel = isMain
    ? Boolean(label.trim() && label.trim() !== movieName && !isPlayMainLabel(label))
    : Boolean(label.trim());
  state.discTitleEdits[tid] = { ...prev, label, folder, checked, customLabel };
  updateRowTargetPreview(tr);
  updateDiscPipeline();
};

function renderDiscScan(scan) {
  if (!scan) return;
  const cacheTag = state.scanFromCache ? ` <span class="badge high">Cached</span>` : "";
  document.getElementById("discMeta").innerHTML =
    `<strong>${esc(scan.volume_name)}</strong> (${esc(scan.disc_type)}) &mdash; ${scan.titles.length} titles found.${cacheTag}`;

  document.getElementById("discTmdbBox")?.classList.remove("hidden");
  const qEl = document.getElementById("discTmdbQuery");
  if (qEl && !qEl.value.trim() && scan.volume_name) {
    qEl.value = scan.volume_name.replaceAll("_", " ").trim();
  }

  const initType = state.discMediaType !== "unknown"
    ? state.discMediaType
    : (scan.detected_media_type === "tv" ? "tv" : "movie");
  setDiscMediaType(initType);

  if (!state.discSelectedMatch) {
    if (initType === "tv" && (scan.tmdb_tv_matches || []).length) {
      renderDiscTmdbMatches(scan.tmdb_tv_matches, "tv", true);
    } else if ((scan.tmdb_movie_matches || []).length) {
      renderDiscTmdbMatches(scan.tmdb_movie_matches, "movie", true);
    }
  }

  updateDiscMenuBarVisibility();
  const screens = (scan.menu_screens && scan.menu_screens.length)
    ? scan.menu_screens
    : (state.discMenuCrawl?.menu_screens || []);
  renderDiscMenuScreens(screens);

  document.getElementById("discRipControls").classList.remove("hidden");

  const folderOpts = (sel) => [`<option value="">(Main / Unsorted)</option>`]
    .concat(
      EXTRA_FOLDERS.map(
        (f) => `<option value="${esc(f)}" ${f.toLowerCase() === String(sel || "").toLowerCase() ? "selected" : ""}>${esc(f)}</option>`
      )
    )
    .join("");

  const movieMainName = state.discMediaType !== "tv" ? getEffectiveMainMovieName() : "";
  const hasMenuMatches = (scan.titles || []).some((x) => Boolean(x.menu_label));

  const rows = scan.titles
    .map((t) => {
      const isMain = isMainFeatureTitle(t);
      const savedEdit = state.discTitleEdits[t.title_id];
      let effectiveLabel = savedEdit?.label != null ? savedEdit.label : (t.menu_label || "");
      let effectiveFolder = savedEdit?.folder != null ? savedEdit.folder : (t.suggested_folder || "");
      if (isMain && state.discMediaType !== "tv") {
        effectiveFolder = "";
        if (!savedEdit?.customLabel && (!effectiveLabel || isPlayMainLabel(effectiveLabel))) {
          effectiveLabel = movieMainName || effectiveLabel;
        }
      }
      const defaultChecked = hasMenuMatches
        ? (Boolean(t.menu_label) || isMain)
        : (t.role_guess !== "short" || Boolean(t.menu_label));
      const checkedAttr = (savedEdit?.checked != null ? savedEdit.checked : defaultChecked) ? "checked" : "";

      const flags = [];
      t.streams.forEach((s) => {
        if (s.is_commentary) flags.push(`<span class="badge high" data-tooltip="${esc(FLAG_TOOLTIPS.badge_comm)}">Commentary (${esc(s.lang_code)})</span>`);
        if (s.is_visual_impaired) flags.push(`<span class="badge high" data-tooltip="${esc(FLAG_TOOLTIPS.badge_ad)}">Audio Desc (${esc(s.lang_code)})</span>`);
        if (s.is_forced) flags.push(`<span class="badge medium" data-tooltip="${esc(FLAG_TOOLTIPS.badge_forced)}">Forced Sub (${esc(s.lang_code)})</span>`);
      });
      const menuBadgeLabel = t.menu_match_diff_sec != null
        ? `Menu ±${t.menu_match_diff_sec}s`
        : (t.menu_path === "Disc filename" ? "MKV title" : "Menu");
      const menuMatchBadge = t.menu_label
        ? `<div style="margin-top:3px;"><span class="badge ${esc(t.menu_match_confidence || "high")}">${esc(menuBadgeLabel)}</span> <span class="muted">${esc(t.menu_path || "")}</span></div>`
        : "";
      const typedStreams = _discTitleTypedStreams(t);
      const aCnt = typedStreams.filter((x) => x.track_type === "audio").length;
      const sCnt = typedStreams.filter((x) => x.track_type === "subtitles").length;
      const titleEdits = state.discTrackEdits[t.title_id] || {};
      const editCnt = Object.keys(titleEdits).length;
      const isOpen = state.discOpenTrackDrawers.has(t.title_id);
      const arrow = isOpen ? "&#9652;" : "&#9662;";
      const editBadge = editCnt > 0 ? ` <span class="badge high">${editCnt} edit</span>` : "";

      const tracksToggle = typedStreams.length
        ? `<button type="button" class="btn btn-sm disc-tracks-toggle-btn" onclick="toggleDiscTracksDrawer(${t.title_id})" data-tooltip="Configure commentary audio names, audio description, and forced subtitles for this MKV rip" data-tooltip-pos="left">Tracks (${aCnt}a/${sCnt}s)${editBadge} ${arrow}</button>`
        : "";

      const drawerRows = typedStreams
        .map(({ stream: s, track_type: ttype, type_index: tidx, key }) => {
          const saved = titleEdits[key];
          const presetsObj = ttype === "audio" ? DISC_AUDIO_PRESETS : DISC_SUB_PRESETS;
          const presetVal = saved?.preset ?? "";
          const nameVal = saved ? saved.name : (s.suggested_label || s.name || "");
          const isComm = saved ? Boolean(saved.flag_commentary) : Boolean(s.is_commentary);
          const isVi = saved ? Boolean(saved.flag_visual_impaired) : Boolean(s.is_visual_impaired);
          const isForced = saved ? Boolean(saved.flag_forced) : Boolean(s.is_forced);
          const isDef = saved ? Boolean(saved.flag_default) : Boolean(s.is_default);

          const presetOpts = Object.entries(presetsObj)
            .map(([k, v]) => `<option value="${esc(k)}" ${k === presetVal ? "selected" : ""}>${esc(v ? v.label : "(Custom / Keep)")}</option>`)
            .join("");

          const streamLabel = ttype === "audio"
            ? `Audio #${tidx} &middot; ${esc(s.lang_code || "und")} &middot; ${esc(s.codec || "")}${s.channels ? ` ${s.channels}ch` : ""}`
            : `Sub #${tidx} &middot; ${esc(s.lang_code || "und")} &middot; ${esc(s.codec || "")}`;

          const flagChecks = ttype === "audio"
            ? `<label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.comm)}"><input type="checkbox" class="disc-track-comm-cb" ${isComm ? "checked" : ""} onchange="onDiscTrackEdit(${t.title_id}, '${key}', 'audio', ${tidx}, '${esc(s.lang_code)}')" /> Comm</label>
               <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.ad)}"><input type="checkbox" class="disc-track-vi-cb" ${isVi ? "checked" : ""} onchange="onDiscTrackEdit(${t.title_id}, '${key}', 'audio', ${tidx}, '${esc(s.lang_code)}')" /> AD</label>
               <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.def)}" data-tooltip-pos="left"><input type="checkbox" class="disc-track-def-cb" ${isDef ? "checked" : ""} onchange="onDiscTrackEdit(${t.title_id}, '${key}', 'audio', ${tidx}, '${esc(s.lang_code)}')" /> Default</label>`
            : `<label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.forced)}"><input type="checkbox" class="disc-track-forced-cb" ${isForced ? "checked" : ""} onchange="onDiscTrackEdit(${t.title_id}, '${key}', 'subtitles', ${tidx}, '${esc(s.lang_code)}')" /> Forced</label>
               <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.def)}" data-tooltip-pos="left"><input type="checkbox" class="disc-track-def-cb" ${isDef ? "checked" : ""} onchange="onDiscTrackEdit(${t.title_id}, '${key}', 'subtitles', ${tidx}, '${esc(s.lang_code)}')" /> Default</label>`;

          return `<tr class="${saved ? "disc-track-edited" : ""}" data-track-key="${key}" data-type-index="${tidx}" data-lang-code="${esc(s.lang_code || "")}">
            <td><strong>${streamLabel}</strong></td>
            <td><select class="disc-track-preset-sel" onchange="onDiscTrackPreset(${t.title_id}, '${key}', '${ttype}', this.value)">${presetOpts}</select></td>
            <td><input type="text" class="disc-track-name-in" value="${esc(nameVal)}" placeholder="Track name..." oninput="onDiscTrackEdit(${t.title_id}, '${key}', '${ttype}', ${tidx}, '${esc(s.lang_code)}')" /></td>
            <td><div style="display:flex; gap:10px; flex-wrap:wrap;">${flagChecks}</div></td>
          </tr>`;
        })
        .join("");

      let targetPreviewName = t.output_filename;
      if (effectiveLabel) {
        const safe = sanitizeWinPathPart(effectiveLabel.replace(/\.mkv$/i, "").trim());
        if (safe) targetPreviewName = `${safe}.mkv`;
      }
      const targetPreviewRel = effectiveFolder ? `${effectiveFolder}\\${targetPreviewName}` : targetPreviewName;

      const mainRow = `<tr data-disc-tid="${t.title_id}" data-disc-fname="${esc(t.output_filename)}" data-disc-dur="${t.duration_sec}" data-role="${esc(t.role_guess)}" data-is-main="${isMain ? "1" : "0"}">
        <td><input type="checkbox" class="disc-title-cb" value="${t.title_id}" ${checkedAttr} onchange="onDiscTitleFieldChange(${t.title_id})" /></td>
        <td>#${t.title_id}</td>
        <td><span class="badge ${isMain ? "high" : ""}">${esc(t.role_guess)}</span></td>
        <td><code>${esc(t.output_filename)}</code>${menuMatchBadge}</td>
        <td>${esc(t.duration_str)}</td>
        <td>${t.chapters}</td>
        <td>${esc(t.size_str)}</td>
        <td>
          <input type="text" class="disc-menu-label-in" value="${esc(effectiveLabel)}" placeholder="${isMain ? "Movie title (matches folder)..." : "Menu label -> .mkv name..."}" style="min-width:190px; margin-top:0;" oninput="onDiscTitleFieldChange(${t.title_id})" />
          <div class="disc-target-preview">&rarr; <code>${esc(targetPreviewRel)}</code></div>
        </td>
        <td><select class="disc-folder-sel" style="min-width:140px; margin-top:0;" onchange="onDiscTitleFieldChange(${t.title_id})">${folderOpts(effectiveFolder)}</select></td>
        <td><div style="display:flex; flex-wrap:wrap; gap:4px; align-items:center;">${flags.join(" ")}${tracksToggle}</div></td>
      </tr>`;

      const drawerRow = typedStreams.length
        ? `<tr class="disc-tracks-drawer ${isOpen ? "" : "hidden"}" data-tracks-for="${t.title_id}">
            <td colspan="10">
              <table class="disc-tracks-table">
                <thead><tr><th>Stream</th><th>Preset</th><th>MKV Track Name</th><th>Flags</th></tr></thead>
                <tbody>${drawerRows}</tbody>
              </table>
            </td>
          </tr>`
        : "";

      return mainRow + drawerRow;
    })
    .join("");

  document.getElementById("discTitlesTable").innerHTML = `<table>
    <thead><tr><th>Rip</th><th>ID</th><th>Role</th><th>Disc Source</th><th>Duration</th><th>Chapters</th><th>Size</th><th>Output / Menu Item Name (.mkv)</th><th>Plex Folder</th><th>Tracks &amp; Flags</th></tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
  updateDiscPipeline();
  updateDiscOpButtons();
}

async function ripSelected() {
  const checkedCbs = Array.from(document.querySelectorAll(".disc-title-cb:checked"));
  const ids = checkedCbs.map((c) => Number(c.value));
  if (!ids.length) return alert("Select at least one title to rip.");
  const destDir = document.getElementById("ripDestDir").value.trim();
  const useForced = document.getElementById("useForcedProfile").checked;
  const titleMappings = [];
  document.querySelectorAll("#discTitlesTable tbody tr[data-disc-tid]").forEach((tr) => {
    const tid = Number(tr.dataset.discTid);
    const label = tr.querySelector(".disc-menu-label-in")?.value.trim() || "";
    const folder = tr.querySelector(".disc-folder-sel")?.value || "";
    const roleGuess = tr.dataset.role || "extra";
    const isMainFeature = tr.dataset.isMain === "1";
    const editsMap = state.discTrackEdits[tid] || {};
    const trackEdits = Object.values(editsMap);

    const titleObj = (state.discScan?.titles || []).find((x) => x.title_id === tid);
    if (titleObj) {
      _discTitleTypedStreams(titleObj).forEach(({ stream: s, track_type: ttype, type_index: tidx, key }) => {
        if (editsMap[key]) return;
        if (s.is_commentary || s.is_visual_impaired || s.is_forced) {
          trackEdits.push({
            track_type: ttype,
            type_index: tidx,
            lang_code: s.lang_code || "",
            name: s.suggested_label || (s.is_forced ? "Forced" : ""),
            flag_commentary: ttype === "audio" ? Boolean(s.is_commentary) : null,
            flag_visual_impaired: ttype === "audio" ? Boolean(s.is_visual_impaired) : null,
            flag_forced: ttype === "subtitles" ? Boolean(s.is_forced) : null,
          });
        }
      });
    }

    if (ids.includes(tid) || label || folder || trackEdits.length > 0) {
      titleMappings.push({
        title_id: tid,
        output_filename: tr.dataset.discFname || "",
        duration_sec: Number(tr.dataset.discDur || 0),
        role_guess: roleGuess,
        is_main_feature: isMainFeature,
        menu_label: label,
        suggested_folder: folder,
        track_edits: trackEdits,
      });
    }
  });
  setLogDockExpanded(true);
  state.discLastStoppedOp = null;
  state.ripCompleteInfo = null;
  state.ripStage = "ripping";
  state.activeDiscOp = "rip";
  updateRipProgressUI({
    stage: "ripping",
    substep: 1,
    substeps: 3,
    mode: ids.length > 1 ? "single_pass" : "disc",
    total_pct: 0,
    message: "Starting single-pass MakeMKV rip...",
  });
  updateDiscPipeline();
  updateDiscOpButtons();
  try {
    await api("/api/disc/rip", {
      method: "POST",
      body: JSON.stringify({
        disc_index: 0,
        title_ids: ids,
        dest_dir: destDir,
        use_forced_profile: useForced,
        media_type: state.discMediaType || "",
        selected_title: state.discSelectedMatch?.title || state.discSelectedMatch?.name || "",
        selected_year: state.discSelectedMatch?.year || "",
        season_number: state.discMediaType === "tv"
          ? (parseInt(document.getElementById("discTvSeasonNum")?.value || "1", 10) || 1)
          : null,
        title_mappings: titleMappings,
      }),
    });
  } catch (err) {
    state.activeDiscOp = null;
    updateRipProgressUI({ error: err.message });
    updateDiscPipeline();
    updateDiscOpButtons();
    alert(err.message);
  }
}

// Movies
async function loadMovieList() {
  const data = await api("/api/movies/list");
  const sel = document.getElementById("movieSelect");
  sel.innerHTML = `<option value="">-- Select a movie from ${esc(data.root)} --</option>` +
    data.folders.map((f) => `<option value="${esc(f.path)}">${esc(f.name)}</option>`).join("");
  sel.onchange = () => {
    if (sel.value) document.getElementById("movieFolderInput").value = sel.value;
  };
}

async function analyzeMovie() {
  const folder = document.getElementById("movieFolderInput").value.trim() || document.getElementById("movieSelect").value;
  if (!folder) return alert("Choose or enter a movie folder path.");
  setLogDockExpanded(true);
  const btn = document.getElementById("btnAnalyzeMovie");
  btn.disabled = true;
  btn.textContent = "Analyzing...";
  try {
    const a = await api("/api/movies/analyze", {
      method: "POST",
      body: JSON.stringify({ folder_path: folder, generate_thumbs: true }),
    });
    state.movieAnalysis = a;
    renderMovieAnalysis(a);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Analyze Movie";
  }
}

function renderMovieAnalysis(a) {
  document.getElementById("movieAnalysisArea").classList.remove("hidden");
  document.getElementById("movieCanonicalTitle").value = a.canonical_title;
  document.getElementById("movieTargetFilename").value = a.sanitized_filename;
  document.getElementById("tmdbMovieQuery").value = a.canonical_title;

  const trackCount = (a.main_file?.tracks || []).filter((t) => t.track_type !== "video").length;
  const movieSelectSum = document.getElementById("movieSelectCardSummary");
  if (movieSelectSum) movieSelectSum.textContent = a.folder_name || "";
  const movieMainSum = document.getElementById("movieMainCardSummary");
  if (movieMainSum) movieMainSum.textContent = `${a.canonical_title} • ${trackCount} track(s)`;
  const movieExtrasSum = document.getElementById("movieExtrasCardSummary");
  if (movieExtrasSum) movieExtrasSum.textContent = `${(a.extra_files || []).length} extra clip(s)`;
  setCardCollapsed(document.getElementById("cardMovieMain"), false);
  setCardCollapsed(document.getElementById("cardMovieExtras"), false);

  if (a.main_file) {
    document.getElementById("movieMainMeta").innerHTML =
      `Current file: <code>${esc(a.main_file.filename)}</code> (${fmtDur(a.main_file.duration_sec)}) &bull; ` +
      `Current container title: <code>${esc(a.main_file.container_title || "(empty)")}</code>`;
  } else {
    document.getElementById("movieMainMeta").textContent = "No main MKV found.";
  }

  renderTmdbMovieMatches(a.tmdb_matches || []);

  // Tracks table
  const sugByTrack = new Map((a.track_suggestions || []).map((s) => [s.track_number, s]));
  const tracks = (a.main_file?.tracks || []).filter((t) => t.track_type !== "video");
  const rows = tracks
    .map((t) => {
      const sug = sugByTrack.get(t.number);
      const checked = sug?.auto_enable ? "checked" : "";
      const suggestedName = sug?.suggested_name ?? t.track_name ?? "";
      const forcedVal = sug?.suggested_forced ?? t.forced_track;
      const commVal = sug?.suggested_commentary ?? Boolean(t.flag_commentary);
      const viVal = sug?.suggested_visual_impaired ?? Boolean(t.flag_visual_impaired);
      const vlcBtn = t.track_type === "audio"
        ? `<button class="btn btn-sm" data-tooltip="Open VLC at 5:00 with this audio track selected to verify commentary" data-tooltip-pos="left" onclick="previewVlc('${esc(a.main_file.path).replaceAll("\\", "\\\\")}', 300, ${t.type_index - 1}, null)">VLC</button>`
        : `<button class="btn btn-sm" data-tooltip="Open VLC at 1:00 with this subtitle track selected to check if forced" data-tooltip-pos="left" onclick="previewVlc('${esc(a.main_file.path).replaceAll("\\", "\\\\")}', 60, null, ${t.type_index - 1})">VLC</button>`;
      return `<tr data-track-number="${t.number}" data-track-type="${t.track_type}">
        <td><input type="checkbox" class="track-apply-cb" ${checked} /></td>
        <td>#${t.number} (${esc(t.track_type)})</td>
        <td>${esc(t.language)}</td>
        <td>${esc(t.codec)}${t.audio_channels ? ` ${t.audio_channels}ch` : ""}${t.frame_count != null ? ` (${t.frame_count} frames)` : ""}</td>
        <td><input type="text" class="track-name-input" value="${esc(suggestedName)}" /></td>
        <td>
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.comm)}"><input type="checkbox" class="track-comm-cb" ${commVal ? "checked" : ""} /> Comm</label>
            <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.ad)}"><input type="checkbox" class="track-vi-cb" ${viVal ? "checked" : ""} /> AD</label>
            <label class="checkbox-inline" data-tooltip="${esc(FLAG_TOOLTIPS.forced)}" data-tooltip-pos="left"><input type="checkbox" class="track-forced-cb" ${forcedVal ? "checked" : ""} /> Forced</label>
          </div>
        </td>
        <td>${sug ? `<span class="badge ${sug.confidence}">${esc(sug.reason)}</span>` : '<span class="muted">No issues</span>'}</td>
        <td>${vlcBtn}</td>
      </tr>`;
    })
    .join("");
  document.getElementById("movieTracksTable").innerHTML = `<table>
    <thead><tr><th>Edit</th><th>Track</th><th>Lang</th><th>Codec / Frames</th><th>Name</th><th>Flags</th><th>Heuristic Note</th><th>Preview</th></tr></thead>
    <tbody>${rows}</tbody>
  </table>`;

  // Extras groups
  const groupsHtml = (a.extra_groups || [])
    .map((g) => {
      const folderOpts = EXTRA_FOLDERS.map(
        (f) => `<option value="${esc(f)}" ${f.toLowerCase() === (g.suggested_folder || "").toLowerCase() ? "selected" : ""}>${esc(f)}</option>`
      ).join("");
      const itemsHtml = g.files
        .map((ex) => {
          const itemOpts = EXTRA_FOLDERS.map(
            (f) => `<option value="${esc(f)}" ${f.toLowerCase() === (ex.suggested_folder || "").toLowerCase() ? "selected" : ""}>${esc(f)}</option>`
          ).join("");
          const thumbs = (ex.thumbnails || []).map((tid) => `<img src="/api/thumbs/${esc(tid)}" loading="lazy" />`).join("");
          return `<div class="extra-item" data-extra-path="${esc(ex.path)}" data-dur="${ex.duration_sec}" data-subs="${ex.has_subtitles ? 1 : 0}" data-thumbs='${esc(JSON.stringify(ex.thumbnails || []))}'>
            <div class="thumbs-row">${thumbs || '<span class="muted">No thumbs</span>'}</div>
            <div>
              <div><strong>${esc(ex.rel_path)}</strong> (${fmtDur(ex.duration_sec)}) ${ex.has_subtitles ? '<span class="badge">Subs</span>' : ''} ${ex.suggested_title ? '<span class="badge high">Menu Matched</span>' : ''} <span class="extra-ai-note muted"></span></div>
              <div class="extra-fields">
                <div class="extra-fields-row">
                  <select class="extra-folder-select" data-group="${esc(g.group_prefix)}">${itemOpts}</select>
                  <input type="text" class="extra-filename-input" value="${esc(ex.suggested_filename || ex.filename)}" placeholder="Target filename..." />
                </div>
                <div class="tv-edit-row">
                  <span>Title</span>
                  <input type="text" class="extra-title-input" value="${esc(ex.suggested_title || ex.container_title || '')}" placeholder="MKV container title..." />
                </div>
              </div>
            </div>
            <div>
              <label class="checkbox-inline" data-tooltip="Include this extra in the Proposed Changes plan"><input type="checkbox" class="extra-enable-cb" ${ex.current_folder === "" ? "checked" : ""} /> Apply</label>
              <label class="checkbox-inline" style="margin-top:4px;" data-tooltip="Include this extra when clicking Classify Selected with AI"><input type="checkbox" class="extra-ai-select-cb" checked /> AI</label>
              <div class="actions" style="margin-top:6px;">
                <button class="btn btn-sm" data-tooltip="Preview this extra clip in VLC" data-tooltip-pos="left" onclick="previewVlc('${esc(ex.path).replaceAll("\\", "\\\\")}', 2, null, null)">VLC</button>
                <button class="btn btn-sm btn-primary" data-tooltip="Ask selected AI (Local LLM or Gemini) to classify this extra clip" data-tooltip-pos="left" onclick="classifyExtraRow(this)">Ask AI</button>
              </div>
            </div>
          </div>`;
        })
        .join("");

      return `<div class="extra-group">
        <div class="extra-group-header">
          <strong>Titleset Group: ${esc(g.group_prefix)} (${g.files.length} clips)</strong>
          <div class="row-form">
            <span class="muted">Assign whole group:</span>
            <select class="group-folder-select" onchange="assignExtraGroup('${esc(g.group_prefix)}', this.value)">${folderOpts}</select>
          </div>
        </div>
        ${itemsHtml}
      </div>`;
    })
    .join("");
  document.getElementById("movieExtrasArea").innerHTML = groupsHtml || '<p class="muted">No extras found in this folder.</p>';
}

window.classifyExtraRow = async function (btn) {
  setLogDockExpanded(true);
  const item = btn.closest(".extra-item");
  const path = item.dataset.extraPath;
  const dur = Number(item.dataset.dur || 0);
  const hasSubs = item.dataset.subs === "1";
  let thumbs = [];
  try { thumbs = JSON.parse(item.dataset.thumbs || "[]"); } catch {}
  const provider = document.getElementById("movieAiProviderSelect").value;
  const frameCount = Math.max(1, Math.min(20, parseInt(document.getElementById("movieAiFrameCount")?.value || "4", 10) || 4));
  const obfuscateFilename = Boolean(document.getElementById("movieAiObfuscate")?.checked);
  const movieTitle = document.getElementById("movieCanonicalTitle").value.trim() || state.movieAnalysis?.canonical_title || "Movie";
  btn.disabled = true;
  btn.textContent = "AI...";
  try {
    const res = await api("/api/movies/classify-extra-ai", {
      method: "POST",
      body: JSON.stringify({
        video_path: path,
        movie_title: movieTitle,
        duration_sec: dur,
        has_subtitles: hasSubs,
        thumbnails: thumbs,
        provider,
        frame_count: frameCount,
        obfuscate_filename: obfuscateFilename,
      }),
    });
    if (res.folder) item.querySelector(".extra-folder-select").value = res.folder;
    if (res.suggested_title) {
      item.querySelector(".extra-title-input").value = res.suggested_title;
      const safe = res.suggested_title.replaceAll(": ", "- ").replaceAll(":", "-").replace(/[<>:"/\\|?*]/g, "").trim();
      if (safe) item.querySelector(".extra-filename-input").value = `${safe}.mkv`;
    }
    item.querySelector(".extra-enable-cb").checked = true;
    const note = item.querySelector(".extra-ai-note");
    if (note) note.textContent = `AI (${res.model}): ${res.folder} — ${res.reasoning || res.confidence}`;
    btn.textContent = res.confidence || "Done";
  } catch (err) {
    alert(err.message);
    btn.textContent = "Ask AI";
  } finally {
    btn.disabled = false;
  }
};

window.assignExtraGroup = function (prefix, folder) {
  document.querySelectorAll(`.extra-folder-select[data-group="${prefix}"]`).forEach((sel) => {
    sel.value = folder;
    const item = sel.closest(".extra-item");
    const cb = item?.querySelector(".extra-enable-cb");
    if (cb) cb.checked = true;
  });
};

function renderTmdbMovieMatches(matches, configured = true) {
  state.tmdbMovieResults = matches || [];
  const el = document.getElementById("tmdbMovieResults");
  if (!configured) {
    el.innerHTML = `<span class="muted">No TMDB API key configured — add one in Settings &amp; History.</span>`;
    return;
  }
  if (!state.tmdbMovieResults.length) {
    el.innerHTML = `<span class="muted">No TMDB matches found (try adjusting title or Year filter).</span>`;
    return;
  }
  const header = `<div class="muted" style="font-size:0.78rem;">Showing ${state.tmdbMovieResults.length} TMDB match(es)</div>`;
  const cards = state.tmdbMovieResults
    .map((m, i) => {
      const poster = m.poster_url
        ? `<img class="tmdb-poster" src="${esc(m.poster_url)}" alt="${esc(m.title)}" loading="lazy" />`
        : `<div class="tmdb-poster-placeholder">No Poster</div>`;
      const orig = m.original_title && m.original_title !== m.title
        ? ` <span class="muted">(${esc(m.original_title)})</span>`
        : "";
      const diffCls = m.runtime_diff_sec != null && m.runtime_diff_sec <= 120 ? "high" : "low";
      const runtimeBadge = m.runtime_min != null
        ? `<span class="badge ${diffCls}">${m.runtime_min} min${m.runtime_diff_sec != null ? ` · diff ${Math.round(m.runtime_diff_sec)}s` : ""}</span>`
        : "";
      const genreBadges = (m.genres || []).slice(0, 3).map((g) => `<span class="badge">${esc(g)}</span>`).join("");
      const ratingBadge = m.vote_average != null && m.vote_average > 0
        ? `<span class="badge">&#9733; ${esc(m.vote_average)}</span>`
        : "";
      const langBadge = m.original_language
        ? `<span class="badge">${esc(String(m.original_language).toUpperCase())}</span>`
        : "";
      const tmdbLink = m.tmdb_url
        ? ` <a class="tmdb-link" href="${esc(m.tmdb_url)}" target="_blank" rel="noopener">TMDB #${esc(m.id)} &#8599;</a>`
        : "";
      const desc = m.tagline || m.overview || "";
      return `<div class="tmdb-card">
        ${poster}
        <div>
          <div><strong>${esc(m.title)}</strong> (${esc(m.year || "?")})${orig}${tmdbLink}</div>
          <div class="tmdb-meta-row">${runtimeBadge}${genreBadges}${ratingBadge}${langBadge}</div>
          ${desc ? `<div class="tmdb-overview">${esc(desc)}</div>` : ""}
        </div>
        <button type="button" class="btn btn-sm btn-primary" data-tooltip="Apply Plex movie title &amp; (Year) to canonical title and target filename" data-tooltip-pos="left" onclick="applyTmdbMovieByIndex(${i})">Use Title</button>
      </div>`;
    })
    .join("");
  el.innerHTML = header + cards;
}

window.applyTmdbMovieByIndex = function (idx) {
  const m = state.tmdbMovieResults[idx];
  if (!m) return;
  window.applyTmdbMovieTitle(m.title || "", m.year || "");
};

window.applyTmdbMovieTitle = function (title, year = "") {
  document.getElementById("movieCanonicalTitle").value = title;
  let fnameBase = title;
  if (year && /^\d{4}$/.test(year) && !fnameBase.includes(`(${year})`)) {
    fnameBase = `${fnameBase} (${year})`;
  }
  const curTarget = document.getElementById("movieTargetFilename").value || state.movieAnalysis?.folder_name || "";
  const edMatch = curTarget.match(/\{edition\s*-\s*([^}]+)\}/i);
  if (edMatch) {
    fnameBase = `${fnameBase} {edition-${edMatch[1].trim()}}`;
  }
  const safe = fnameBase.replaceAll(": ", "- ").replaceAll(":", "-").replace(/[<>:"/\\|?*]/g, "").replace(/\s{2,}/g, " ").trim();
  document.getElementById("movieTargetFilename").value = `${safe}.mkv`;
};

async function previewMoviePlan() {
  if (!state.movieAnalysis) return;
  const btns = [
    document.getElementById("btnPreviewMoviePlan"),
    document.getElementById("btnPreviewMoviePlanBottom"),
  ].filter(Boolean);
  const origLabels = btns.map((b) => b.textContent);
  btns.forEach((b) => { b.disabled = true; b.textContent = "Building Step 3..."; });
  try {
    const trackOverrides = [];
    document.querySelectorAll("#movieTracksTable tbody tr").forEach((tr) => {
      const enabled = tr.querySelector(".track-apply-cb").checked;
      if (!enabled) return;
      trackOverrides.push({
        track_number: Number(tr.dataset.trackNumber),
        track_type: tr.dataset.trackType,
        name: tr.querySelector(".track-name-input").value,
        flag_commentary: tr.querySelector(".track-comm-cb").checked,
        flag_visual_impaired: tr.querySelector(".track-vi-cb").checked,
        flag_forced: tr.querySelector(".track-forced-cb").checked,
        enabled: true,
      });
    });

    const extraAssignments = [];
    document.querySelectorAll(".extra-item").forEach((item) => {
      extraAssignments.push({
        path: item.dataset.extraPath,
        folder: item.querySelector(".extra-folder-select").value,
        new_filename: item.querySelector(".extra-filename-input").value.trim(),
        container_title: item.querySelector(".extra-title-input").value.trim() || null,
        enabled: item.querySelector(".extra-enable-cb").checked,
      });
    });

    state.lastPlanScope = "movie";
    const plan = await api("/api/movies/plan", {
      method: "POST",
      body: JSON.stringify({
        folder_path: state.movieAnalysis.folder_path,
        canonical_title: document.getElementById("movieCanonicalTitle").value.trim(),
        target_filename: document.getElementById("movieTargetFilename").value.trim(),
        track_overrides: trackOverrides,
        extra_assignments: extraAssignments,
      }),
    });
    showApprovalPlan(plan);
  } catch (err) {
    alert(`Failed to build plan: ${err.message}`);
  } finally {
    btns.forEach((b, i) => { b.disabled = false; b.textContent = origLabels[i]; });
  }
}

async function auditMovieLibrary() {
  setLogDockExpanded(true);
  state.lastPlanScope = "audit";
  const btn = document.getElementById("btnAuditLibrary");
  btn.disabled = true;
  btn.textContent = "Auditing F:\\Movies...";
  try {
    const plan = await api("/api/movies/audit", {
      method: "POST",
      body: JSON.stringify({ limit: 100 }),
    });
    showApprovalPlan(plan);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Audit F:\\Movies (Read-Only)";
  }
}

// TV Shows
async function loadTvSeasons(showDir) {
  const sel = document.getElementById("tvSeasonSelect");
  if (!showDir) {
    sel.innerHTML = `<option value="">All Seasons (entire show)</option>`;
    return;
  }
  try {
    const data = await api(`/api/tv/seasons?show_dir=${encodeURIComponent(showDir)}`);
    sel.innerHTML = `<option value="">All Seasons (entire show)</option>` +
      (data.folders || [])
        .map((f) => `<option value="${esc(f.name)}" data-season-num="${f.season_number ?? ""}">${esc(f.name)} (${f.mkv_count} files)</option>`)
        .join("");
  } catch {
    sel.innerHTML = `<option value="">All Seasons (entire show)</option>`;
  }
}

function getSelectedTvSeasonInfo() {
  const sel = document.getElementById("tvSeasonSelect");
  const folder = sel.value || null;
  const opt = sel.options[sel.selectedIndex];
  const sNumRaw = opt?.dataset?.seasonNum;
  if (sNumRaw !== undefined && sNumRaw !== "") {
    const n = parseInt(sNumRaw, 10);
    if (!Number.isNaN(n)) return { seasonFolder: folder, seasons: [n] };
  }
  const seasons = Array.from(sel.options)
    .map((o) => parseInt(o.dataset?.seasonNum ?? "", 10))
    .filter((n) => !Number.isNaN(n));
  return { seasonFolder: folder, seasons };
}

async function loadTvList() {
  const data = await api("/api/tv/list");
  const sel = document.getElementById("tvShowSelect");
  sel.innerHTML = `<option value="">-- Select a TV show from ${esc(data.root)} --</option>` +
    data.shows.map((s) => `<option value="${esc(s.path)}">${esc(s.name)}</option>`).join("");
  sel.onchange = () => {
    if (sel.value) {
      document.getElementById("tvShowInput").value = sel.value;
      const name = sel.options[sel.selectedIndex].textContent;
      document.getElementById("tmdbTvQuery").value = name;
      loadTvSeasons(sel.value);
    }
  };
  document.getElementById("tvShowInput").onchange = (e) => loadTvSeasons(e.target.value.trim());
}

async function analyzeTv() {
  const showDir = document.getElementById("tvShowInput").value.trim() || document.getElementById("tvShowSelect").value;
  if (!showDir) return alert("Select or enter a TV show path.");
  setLogDockExpanded(true);
  const { seasonFolder, seasons } = getSelectedTvSeasonInfo();
  const btn = document.getElementById("btnAnalyzeTv");
  btn.disabled = true;
  btn.textContent = "Analyzing...";
  try {
    const audit = await api("/api/tv/analyze", {
      method: "POST",
      body: JSON.stringify({
        show_dir: showDir,
        tmdb_id: state.tvTmdbId,
        seasons,
        season_folder: seasonFolder,
        generate_thumbs: false,
      }),
    });
    state.tvAudit = audit;
    if (state.tvTmdbId && seasons.length) {
      state.tvEpisodesBySeason = {};
      for (const s of seasons) {
        const res = await api(`/api/tmdb/tv-season?tv_id=${state.tvTmdbId}&season=${s}`);
        state.tvEpisodesBySeason[s] = res.episodes || [];
      }
    }
    renderTvAudit(audit);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Analyze Show";
  }
}

function highlightTvDuplicates() {
  const tbody = document.querySelector("#tvEpisodesTable tbody");
  const noticeEl = document.getElementById("tvDuplicateNotice");
  if (!tbody) {
    if (noticeEl) noticeEl.innerHTML = "";
    return 0;
  }
  const byTarget = new Map();
  const rows = Array.from(tbody.querySelectorAll("tr"));
  rows.forEach((tr) => {
    tr.classList.remove("tv-dup-row");
    const dupSlot = tr.querySelector(".tv-dup-slot");
    if (dupSlot) dupSlot.innerHTML = "";

    const fname = (tr.querySelector(".tv-fname-in")?.value || "").trim().toLowerCase();
    if (!fname) return;
    const sRaw = (tr.querySelector(".tv-season-in")?.value || "").trim();
    const sNum = sRaw === "" ? NaN : parseInt(sRaw, 10);
    const folderKey = !Number.isNaN(sNum)
      ? (sNum === 0 ? "season 00" : `season ${String(sNum).padStart(2, "0")}`)
      : (tr.dataset.relDir || "__root__").toLowerCase();
    const key = `${folderKey}/${fname}`;
    if (!byTarget.has(key)) byTarget.set(key, []);
    byTarget.get(key).push({ tr, fname });
  });

  let dupGroups = 0;
  let dupRows = 0;
  byTarget.forEach((group) => {
    if (group.length > 1) {
      dupGroups += 1;
      dupRows += group.length;
      group.forEach(({ tr, fname }) => {
        tr.classList.add("tv-dup-row");
        const dupSlot = tr.querySelector(".tv-dup-slot");
        if (dupSlot) {
          dupSlot.innerHTML = `<span class="badge danger">DUPLICATE TARGET</span> <span class="muted">${group.length} files &rarr; <code>${esc(fname)}</code></span>`;
        }
      });
    }
  });

  if (noticeEl) {
    noticeEl.innerHTML = dupGroups > 0
      ? `<span class="badge medium">${dupGroups} duplicate collision(s) (${dupRows} files) &mdash; edit above, or Step 3 will auto-number (2), (3)...</span>`
      : `<span class="muted">No duplicate target filenames detected.</span>`;
  }
  return dupRows;
}

function getCheckedTvRows() {
  return Array.from(document.querySelectorAll("#tvEpisodesTable tbody tr")).filter(
    (tr) => tr.querySelector(".tv-ai-cb")?.checked
  );
}

function updateTvBatchSelectionUI() {
  const n = getCheckedTvRows().length;
  const pill = document.getElementById("tvSelectedCountPill");
  if (pill) {
    pill.textContent = `${n} file${n === 1 ? "" : "s"} selected`;
    pill.className = `badge ${n > 0 ? "medium" : "low"}`;
  }
  const btnTc = document.getElementById("btnTvTitleCardBatch");
  if (btnTc) {
    btnTc.disabled = n === 0 || state.tvBatchRunning;
    btnTc.textContent = n > 0
      ? `Scan Title Cards · 0–2m (${n} file${n === 1 ? "" : "s"})`
      : "Scan Title Cards · 0–2m (0 selected)";
  }
  const btnAi = document.getElementById("btnGeminiBatch");
  if (btnAi) {
    btnAi.disabled = n === 0 || state.tvBatchRunning;
    btnAi.textContent = n > 0
      ? `Identify Selected with AI (${n} file${n === 1 ? "" : "s"})`
      : "Identify Selected with AI (0 selected)";
  }
  const confirmBar = document.getElementById("tvBatchConfirmBar");
  if (confirmBar && !state.tvBatchRunning) {
    confirmBar.classList.add("hidden");
    state.tvPendingBatchMode = null;
  }
}

function renderTvAudit(audit) {
  document.getElementById("tvAnalysisArea").classList.remove("hidden");
  setCardCollapsed(document.getElementById("cardTvEditor"), false);
  const s = audit.summary || {};
  document.getElementById("tvSummaryPills").innerHTML =
    `<span class="badge high">Clean: ${s.clean || 0}</span>` +
    `<span class="badge medium">Needs Metadata Fix: ${s.needs_metadata_fix || 0}</span>` +
    `<span class="badge danger">Unnamed: ${s.unnamed || 0}</span>` +
    `<span class="badge">Shorts/Extras: ${s.extra_or_short || 0}</span>` +
    `<span class="badge">Play All: ${s.play_all || 0}</span>`;

  const showClean = Boolean(document.getElementById("tvShowCleanCb")?.checked);
  const visibleEps = audit.episodes
    .filter((ep) => showClean || ep.status !== "clean")
    .slice(0, 200);

  const tvSelSum = document.getElementById("tvSelectCardSummary");
  if (tvSelSum) tvSelSum.textContent = `${audit.show_name} (${audit.episodes.length} files)`;
  const tvEditSum = document.getElementById("tvAuditCardSummary");
  if (tvEditSum) tvEditSum.textContent = `${visibleEps.length} shown • ${s.needs_metadata_fix || 0} fix • ${s.unnamed || 0} unnamed`;

  const rows = visibleEps
    .map((ep) => {
      const badgeCls = ep.status === "clean" ? "high" : (ep.status === "needs_metadata_fix" ? "medium" : "danger");
      const defaultChecked = ep.status === "unnamed" ? "checked" : "";
      const relParts = String(ep.rel_path || "").split(/[\\/]/);
      const relDir = relParts.length > 1 ? relParts.slice(0, -1).join("/") : "__root__";
      return `<tr data-tv-path="${esc(ep.path)}" data-dur="${ep.duration_sec}" data-status="${esc(ep.status)}" data-rel-dir="${esc(relDir)}">
      <td><input type="checkbox" class="tv-ai-cb" ${defaultChecked} data-tooltip="Include this file when clicking Identify Selected with AI" /></td>
      <td class="tv-source-cell">
        <div><span class="badge ${badgeCls}">${esc(ep.status)}</span></div>
        <div style="margin-top:4px;"><code>${esc(ep.rel_path)}</code></div>
        <div class="muted">${fmtDur(ep.duration_sec)} &bull; ${esc(ep.reason)}</div>
        <div class="tv-dup-slot"></div>
        <div class="tv-tc-slot"></div>
      </td>
      <td>
        <div class="tv-se-pair">
          <input type="number" class="tv-season-in" value="${ep.suggested_season ?? ""}" placeholder="S" title="Season" />
          <input type="number" class="tv-ep-in" value="${ep.suggested_episode ?? ""}" placeholder="E" title="Episode" />
        </div>
      </td>
      <td class="tv-edit-cell">
        <div class="tv-edit-stack">
          <div class="tv-edit-row">
            <span>File</span>
            <input type="text" class="tv-fname-in" value="${esc(ep.suggested_filename || "")}" placeholder="Show - S01E01 - Title.mkv" />
          </div>
          <div class="tv-edit-row">
            <span>Title</span>
            <input type="text" class="tv-ctitle-in" value="${esc(ep.suggested_container_title || "")}" placeholder="MKV container title" />
          </div>
        </div>
      </td>
      <td class="actions tv-actions-cell">
        <button class="btn btn-sm" data-tooltip="Launch VLC 3 minutes into this file to identify the episode manually" data-tooltip-pos="left" onclick="previewVlc('${esc(ep.path).replaceAll("\\", "\\\\")}', 180, null, null)">VLC</button>
        <button class="btn btn-sm tv-row-tc-btn" data-tooltip="Scan first 2 minutes of ONLY this file for an episode title card" data-tooltip-pos="left" onclick="identifyTvRow(this, true)">Title Card</button>
        <button class="btn btn-sm btn-primary tv-row-ai-btn" data-tooltip="Extract configured frames and ask selected AI to identify this episode" data-tooltip-pos="left" onclick="identifyTvRow(this, false)">Identify</button>
      </td>
    </tr>`;
    })
    .join("");

  document.getElementById("tvEpisodesTable").innerHTML = rows
    ? `<table><thead><tr><th><input type="checkbox" id="tvSelectAllCb" data-tooltip="Select or deselect all visible files for AI identification" /></th><th>Source File</th><th>S / E</th><th>Target Filename &amp; Container Title (Editable)</th><th>Actions</th></tr></thead><tbody>${rows}</tbody></table>`
    : `<p class="muted">All episodes in this scope look clean! (Check "Show clean" above if you want to inspect or re-verify clean files.)</p>`;

  const selAll = document.getElementById("tvSelectAllCb");
  if (selAll) {
    selAll.onchange = () => {
      document.querySelectorAll("#tvEpisodesTable .tv-ai-cb").forEach((cb) => {
        cb.checked = selAll.checked;
      });
      updateTvBatchSelectionUI();
    };
  }
  document.querySelectorAll("#tvEpisodesTable .tv-ai-cb").forEach((cb) => {
    cb.addEventListener("change", updateTvBatchSelectionUI);
  });
  document.querySelectorAll("#tvEpisodesTable .tv-season-in, #tvEpisodesTable .tv-fname-in").forEach((el) => {
    el.addEventListener("input", highlightTvDuplicates);
  });
  highlightTvDuplicates();
  updateTvBatchSelectionUI();
}

window.identifyTvRow = async function (btn, forceTitleCardOnly = false) {
  setLogDockExpanded(true);
  const tr = btn.closest("tr");
  const path = tr.dataset.tvPath;
  const dur = Number(tr.dataset.dur || 0);
  const seasonHint = Number(tr.querySelector(".tv-season-in").value || 0);
  let candidates = [];
  if (seasonHint && state.tvEpisodesBySeason[seasonHint]) {
    candidates = state.tvEpisodesBySeason[seasonHint];
  } else {
    candidates = Object.values(state.tvEpisodesBySeason).flat();
  }
  const provider = document.getElementById("tvAiProviderSelect").value;
  const frameCount = Math.max(1, Math.min(20, parseInt(document.getElementById("tvAiFrameCount")?.value || "6", 10) || 6));
  const obfuscateFilename = Boolean(document.getElementById("tvAiObfuscate")?.checked);
  const tryTitleCardFirst = forceTitleCardOnly || Boolean(document.getElementById("tvTryTitleCardFirst")?.checked);

  const origLabel = btn.textContent;
  btn.disabled = true;
  btn.textContent = tryTitleCardFirst ? "Scanning..." : "AI...";
  tr.classList.add("tv-row-scanning");
  try {
    const res = tryTitleCardFirst
      ? await api("/api/tv/scan-title-card", {
          method: "POST",
          body: JSON.stringify({
            video_path: path,
            show_name: state.tvAudit.show_name,
            duration_sec: dur,
            candidate_episodes: candidates,
            provider,
            obfuscate_filename: obfuscateFilename,
            fallback_to_general: !forceTitleCardOnly,
            frame_count: frameCount,
          }),
        })
      : await api("/api/tv/identify-ai", {
          method: "POST",
          body: JSON.stringify({
            video_path: path,
            show_name: state.tvAudit.show_name,
            duration_sec: dur,
            candidate_episodes: candidates,
            provider,
            frame_count: frameCount,
            obfuscate_filename: obfuscateFilename,
          }),
        });

    if (res.season != null) tr.querySelector(".tv-season-in").value = res.season;
    if (res.episode != null) tr.querySelector(".tv-ep-in").value = res.episode;
    if (res.season != null && res.episode != null) {
      const code = `S${String(res.season).padStart(2, "0")}E${String(res.episode).padStart(2, "0")}`;
      const fullTitle = res.episode_title
        ? `${state.tvAudit.show_name} - ${code} - ${res.episode_title}`
        : `${state.tvAudit.show_name} - ${code}`;
      const safe = fullTitle.replaceAll(": ", "- ").replaceAll(":", "-").replace(/[<>:"/\\|?*]/g, "");
      tr.querySelector(".tv-fname-in").value = `${safe}.mkv`;
      tr.querySelector(".tv-ctitle-in").value = fullTitle;
      tr.dataset.gemini = "1";
      highlightTvDuplicates();
    }
    const slot = tr.querySelector(".tv-tc-slot");
    if (slot) {
      if (res.title_card_thumb || res.title_card_text) {
        const imgHtml = res.title_card_thumb
          ? `<img src="/api/thumbs/${esc(res.title_card_thumb)}" alt="Title Card" />`
          : "";
        const tsStr = res.timestamp_sec != null ? ` @ ${fmtDur(res.timestamp_sec)}` : "";
        slot.innerHTML = `<div class="tv-tc-preview">${imgHtml}<div><span class="badge high">Title Card${esc(tsStr)}</span><div class="muted">${esc(res.title_card_text || "")}</div></div></div>`;
      } else if (forceTitleCardOnly && res.found_title_card === false) {
        slot.innerHTML = `<div class="muted" style="margin-top:4px;">No title card found in first 2 min.</div>`;
      }
    }
    if (forceTitleCardOnly) {
      btn.textContent = res.found_title_card ? "Found ✓" : "No card";
    } else {
      btn.textContent = res.confidence || "Done";
    }
  } catch (err) {
    alert(err.message);
    btn.textContent = origLabel;
  } finally {
    btn.disabled = false;
    tr.classList.remove("tv-row-scanning");
  }
};

function requestTvBatch(mode) {
  if (state.tvBatchRunning) return;
  const checkedRows = getCheckedTvRows();
  if (!checkedRows.length) return alert("Check at least one file in the table first.");
  if (checkedRows.length === 1) {
    runTvBatch(mode);
    return;
  }
  const provSel = document.getElementById("tvAiProviderSelect");
  const provLabel = provSel?.options[provSel.selectedIndex]?.textContent || "AI";
  const frameCount = Math.max(1, Math.min(20, parseInt(document.getElementById("tvAiFrameCount")?.value || "6", 10) || 6));
  const tryTc = Boolean(document.getElementById("tvTryTitleCardFirst")?.checked);
  const msg = mode === "title_card"
    ? `<strong>Heavy batch job:</strong> Scan 0–2m title cards on <strong>${checkedRows.length} video files</strong> using <strong>${esc(provLabel)}</strong>? This extracts ~40 intro frames per file via FFmpeg and runs AI vision OCR sequentially.`
    : `<strong>Heavy batch job:</strong> Identify <strong>${checkedRows.length} video files</strong> using <strong>${esc(provLabel)}</strong> (${frameCount} keyframes each${tryTc ? " + 0–2m title-card scan first" : ""})?`;
  document.getElementById("tvBatchConfirmText").innerHTML = msg;
  state.tvPendingBatchMode = mode;
  document.getElementById("tvBatchConfirmBar").classList.remove("hidden");
}

async function runTvBatch(mode) {
  const checkedRows = getCheckedTvRows();
  if (!checkedRows.length) return;
  document.getElementById("tvBatchConfirmBar").classList.add("hidden");
  state.tvPendingBatchMode = null;
  state.tvBatchRunning = true;
  state.tvBatchCancelled = false;
  updateTvBatchSelectionUI();

  const progressBox = document.getElementById("tvBatchProgressBox");
  const progressText = document.getElementById("tvBatchProgressText");
  const progressFill = document.getElementById("tvBatchProgressFill");
  const cancelBtn = document.getElementById("btnCancelTvBatch");
  progressBox.classList.remove("hidden");
  if (cancelBtn) {
    cancelBtn.disabled = false;
    cancelBtn.textContent = "Stop Batch";
  }

  const total = checkedRows.length;
  const jobLabel = mode === "title_card" ? "Scanning Title Cards (0–2m)" : "Identifying Episodes (AI)";
  let processed = 0;

  try {
    for (let i = 0; i < total; i += 1) {
      if (state.tvBatchCancelled) break;
      const tr = checkedRows[i];
      const fileLabel = tr.querySelector("code")?.textContent || "video";
      progressFill.style.width = `${Math.round((i / total) * 100)}%`;
      progressText.textContent = `${jobLabel}: ${i + 1} / ${total} — ${fileLabel} (FFmpeg + AI)...`;

      const b = tr.querySelector(mode === "title_card" ? ".tv-row-tc-btn" : ".tv-row-ai-btn");
      if (b) {
        await window.identifyTvRow(b, mode === "title_card");
      }
      processed += 1;
      progressFill.style.width = `${Math.round((processed / total) * 100)}%`;
    }
    progressText.textContent = state.tvBatchCancelled
      ? `Batch stopped after ${processed} / ${total} file(s).`
      : `Batch complete: processed ${processed} / ${total} file(s).`;
  } finally {
    state.tvBatchRunning = false;
    updateTvBatchSelectionUI();
  }
}

async function previewTvPlan() {
  if (!state.tvAudit) return;
  const btns = [
    document.getElementById("btnPreviewTvPlan"),
    document.getElementById("btnPreviewTvPlanBottom"),
  ].filter(Boolean);
  const origLabels = btns.map((b) => b.textContent);
  btns.forEach((b) => { b.disabled = true; b.textContent = "Building Step 3..."; });
  try {
    const overrides = [];
    document.querySelectorAll("#tvEpisodesTable tbody tr").forEach((tr) => {
      const fname = tr.querySelector(".tv-fname-in").value.trim();
      const ctitle = tr.querySelector(".tv-ctitle-in").value.trim();
      const s = parseInt(tr.querySelector(".tv-season-in").value, 10);
      if (fname && ctitle) {
        overrides.push({
          path: tr.dataset.tvPath,
          season: Number.isNaN(s) ? null : s,
          suggested_filename: fname,
          suggested_container_title: ctitle,
          enabled: true,
          source: tr.dataset.gemini ? "gemini" : "tv_audit",
        });
      }
    });
    const { seasonFolder, seasons } = getSelectedTvSeasonInfo();
    state.lastPlanScope = "tv";
    const plan = await api("/api/tv/plan", {
      method: "POST",
      body: JSON.stringify({
        show_dir: state.tvAudit.show_dir,
        canonical_show_name: state.tvAudit.show_name,
        tmdb_id: state.tvTmdbId,
        seasons,
        season_folder: seasonFolder,
        episode_overrides: overrides,
      }),
    });
    showApprovalPlan(plan);
  } catch (err) {
    alert(`Failed to build Step 3 plan: ${err.message}`);
  } finally {
    btns.forEach((b, i) => { b.disabled = false; b.textContent = origLabels[i]; });
  }
}

// Approval Panel (Step 3)
function formatCategoryLabel(cat) {
  switch (cat) {
    case "rename_and_retitle": return "Rename + Title";
    case "move_extra": return "Extra Move + Title";
    case "set_container_title": return "Title Only";
    case "rename_file": return "Rename Only";
    case "set_track_meta": return "Track Flags";
    default: return cat || "";
  }
}

function renderDiffCell(c) {
  const bStr = String(c.before || "");
  const aStr = String(c.after || "");
  if (bStr.includes(" | ") || aStr.includes(" | ")) {
    const bParts = bStr ? bStr.split(" | ") : [];
    const aParts = aStr ? aStr.split(" | ") : [];
    const count = Math.max(bParts.length, aParts.length);
    const lines = [];
    for (let i = 0; i < count; i += 1) {
      const bItem = bParts[i] || "";
      const aItem = aParts[i] || "";
      const colonIdx = (aItem || bItem).indexOf(":");
      let label = "";
      let bVal = bItem;
      let aVal = aItem;
      if (colonIdx > 0 && colonIdx <= 8) {
        label = (aItem || bItem).slice(0, colonIdx);
        bVal = bItem.startsWith(`${label}:`) ? bItem.slice(colonIdx + 1).trim() : bItem;
        aVal = aItem.startsWith(`${label}:`) ? aItem.slice(colonIdx + 1).trim() : aItem;
      }
      lines.push(
        `<div class="diff-line">` +
        (label ? `<span class="diff-label">${esc(label)}</span>` : "") +
        `<code class="diff-old">${esc(bVal)}</code> &rarr; <code class="diff-new">${esc(aVal)}</code>` +
        `</div>`
      );
    }
    return `<div class="diff-stack">${lines.join("")}</div>`;
  }
  return `<div class="diff-line"><code class="diff-old">${esc(bStr)}</code> &rarr; <code class="diff-new">${esc(aStr)}</code></div>`;
}

function updateApprovalSummary() {
  const plan = state.currentPlan;
  if (!plan) return;
  const changes = plan.changes || [];
  const approved = changes.filter((c) => c.enabled).length;
  const skipped = changes.length - approved;
  const autoNum = changes.filter((c) => c.auto_numbered).length;
  const unresolvedDups = changes.filter((c) => c.is_duplicate && !c.auto_numbered).length;

  const headerSum = document.getElementById("approvalHeaderSummary");
  if (headerSum) {
    const bits = [`${approved} approved`, `${skipped} skipped`];
    if (autoNum) bits.push(`${autoNum} auto-numbered`);
    if (unresolvedDups) bits.push(`${unresolvedDups} duplicate(s)`);
    headerSum.textContent = bits.join(" • ");
  }

  const banner = document.getElementById("approvalSummaryBanner");
  if (banner) {
    const appliedHtml = state.lastApplyResults
      ? `<span class="approval-stat"><span class="badge high">Applied: ${state.lastApplyResults.applied_count}</span></span>` +
        (state.lastApplyResults.error_count ? `<span class="approval-stat"><span class="badge danger">Errors: ${state.lastApplyResults.error_count}</span></span>` : "")
      : "";
    const autoNumHtml = autoNum > 0
      ? `<span class="approval-stat"><span class="badge medium">Auto-Numbered (No Collision): ${autoNum}</span></span>`
      : "";
    const dupHtml = unresolvedDups > 0
      ? `<span class="approval-stat"><span class="badge danger">Duplicates / Collisions: ${unresolvedDups}</span></span>`
      : "";
    banner.innerHTML =
      `<span class="approval-stat"><span class="badge high">Approved (Will Apply): ${approved}</span></span>` +
      `<span class="approval-stat"><span class="badge low">Skipped (Unchecked): ${skipped}</span></span>` +
      autoNumHtml +
      dupHtml +
      appliedHtml;
  }

  const btn = document.getElementById("btnApplyPlan");
  if (btn && !btn.dataset.applying) {
    btn.disabled = approved === 0;
    btn.textContent = approved > 0
      ? `Apply ${approved} Approved Change${approved === 1 ? "" : "s"}`
      : "No Changes Approved";
  }
}

function showApprovalPlan(plan) {
  state.currentPlan = plan;
  state.lastApplyResults = null;
  const panel = document.getElementById("approvalPanel");
  panel.classList.remove("hidden");
  setCardCollapsed(panel, false);
  document.getElementById("planApplyResult").classList.add("hidden");
  document.getElementById("planTitle").textContent = `${plan.title || "Proposed Changes"} (${plan.changes.length} items)`;

  const rows = plan.changes
    .map((c, i) => {
      const dupRowCls = c.auto_numbered ? "plan-autonum-row" : (c.is_duplicate ? "plan-dup-row" : "");
      const classes = [dupRowCls, !c.enabled ? "plan-row-skipped" : ""].filter(Boolean).join(" ");
      const stateBadge = c.enabled
        ? `<span class="plan-row-state badge high">WILL APPLY</span>`
        : `<span class="plan-row-state badge low">SKIPPED</span>`;
      const dupBadges = c.auto_numbered
        ? `<div style="margin-top:4px;"><span class="badge medium">AUTO-NUMBERED</span></div>`
        : (c.is_duplicate
          ? `<div style="margin-top:4px;"><span class="badge danger">DUPLICATE</span>${c.will_overwrite_existing ? ' <span class="badge medium">EXISTS ON DISK</span>' : ""}</div>`
          : "");
      const dupNote = c.duplicate_reason
        ? `<div class="dup-note" style="color:${c.auto_numbered ? "#fcd34d" : "#fca5a5"};">${c.auto_numbered ? "&#8505;" : "&#9888;"} ${esc(c.duplicate_reason)}</div>`
        : "";
      return `<tr data-change-idx="${i}" data-change-id="${esc(c.id)}" class="${classes}">
        <td>
          <div style="display:flex; align-items:center; gap:8px;">
            <input type="checkbox" class="plan-cb" data-idx="${i}" ${c.enabled ? "checked" : ""} />
            ${stateBadge}
          </div>
        </td>
        <td><span class="badge">${esc(formatCategoryLabel(c.category))}</span>${dupBadges}</td>
        <td>${esc(c.description)}<div class="muted"><code>${esc(c.target_path)}</code></div>${dupNote}</td>
        <td>${renderDiffCell(c)}</td>
        <td><span class="badge ${c.confidence}">${esc(c.confidence)}</span></td>
      </tr>`;
    })
    .join("");
  document.getElementById("planChangesTable").innerHTML = rows
    ? `<table><thead><tr><th>Approve / Status</th><th>Type</th><th>Target</th><th>Before &rarr; After (Unified)</th><th>Confidence</th></tr></thead><tbody>${rows}</tbody></table>`
    : `<p class="muted">No changes needed.</p>`;

  document.querySelectorAll("#planChangesTable .plan-cb").forEach((cb) => {
    cb.addEventListener("change", () => {
      const idx = Number(cb.dataset.idx);
      const ch = state.currentPlan.changes[idx];
      ch.enabled = cb.checked;
      const tr = cb.closest("tr");
      if (tr) {
        tr.classList.toggle("plan-row-skipped", !cb.checked);
        const st = tr.querySelector(".plan-row-state");
        if (st && !state.lastApplyResults) {
          st.className = `plan-row-state badge ${cb.checked ? "high" : "low"}`;
          st.textContent = cb.checked ? "WILL APPLY" : "SKIPPED";
        }
      }
      updateApprovalSummary();
    });
  });

  updateApprovalSummary();
  requestAnimationFrame(() => {
    requestAnimationFrame(() => {
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
      panel.classList.remove("panel-focus-flash");
      void panel.offsetWidth;
      panel.classList.add("panel-focus-flash");
    });
  });
}

async function applyCurrentPlan() {
  if (!state.currentPlan) return;
  document.querySelectorAll(".plan-cb").forEach((cb) => {
    state.currentPlan.changes[Number(cb.dataset.idx)].enabled = cb.checked;
  });
  const count = state.currentPlan.changes.filter((c) => c.enabled).length;
  if (!count) return alert("No changes are checked.");
  setLogDockExpanded(true);
  const btn = document.getElementById("btnApplyPlan");
  btn.dataset.applying = "1";
  btn.disabled = true;
  btn.textContent = "Applying...";
  try {
    const res = await api("/api/plan/apply", {
      method: "POST",
      body: JSON.stringify(state.currentPlan),
    });
    state.lastApplyResults = res;

    const byId = new Map((res.results || []).map((r) => [r.change_id, r]));
    document.querySelectorAll("#planChangesTable tbody tr").forEach((tr) => {
      const r = byId.get(tr.dataset.changeId);
      const st = tr.querySelector(".plan-row-state");
      if (!r || !st) return;
      tr.classList.remove("plan-row-skipped", "plan-row-applied", "plan-row-error");
      if (r.status === "applied") {
        tr.classList.add("plan-row-applied");
        st.className = "plan-row-state badge high";
        st.textContent = "APPLIED ✓";
      } else if (r.status === "skipped") {
        tr.classList.add("plan-row-skipped");
        st.className = "plan-row-state badge low";
        st.textContent = "SKIPPED";
      } else {
        tr.classList.add("plan-row-error");
        st.className = "plan-row-state badge danger";
        st.textContent = "ERROR";
        st.title = r.message || "Error";
      }
    });

    const box = document.getElementById("planApplyResult");
    box.classList.remove("hidden");
    const refreshBtnHtml = state.lastPlanScope
      ? ` <button class="btn btn-sm btn-primary" id="btnRefreshAfterApply" style="margin-left:10px;">Re-Analyze to Refresh</button>`
      : "";
    box.innerHTML = `<div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">` +
      `<div><strong>Done:</strong> ${res.applied_count} applied, ${res.skipped_count} skipped, ${res.error_count} errors.</div>` +
      refreshBtnHtml + `</div>` +
      (res.error_count ? `<ul>${res.results.filter((r) => r.status === "error").map((r) => `<li>${esc(r.target_path)}: ${esc(r.message)}</li>`).join("")}</ul>` : "");

    const refBtn = document.getElementById("btnRefreshAfterApply");
    if (refBtn) {
      refBtn.onclick = () => {
        if (state.lastPlanScope === "movie") analyzeMovie();
        else if (state.lastPlanScope === "tv") analyzeTv();
        else if (state.lastPlanScope === "audit") auditMovieLibrary();
      };
    }
    loadHistory();
  } catch (err) {
    alert(err.message);
  } finally {
    delete btn.dataset.applying;
    updateApprovalSummary();
  }
}

window.previewVlc = async function (filePath, startSec, audioIdx, subIdx) {
  try {
    await api("/api/vlc/preview", {
      method: "POST",
      body: JSON.stringify({
        file_path: filePath,
        start_time_sec: startSec,
        audio_track_0based: audioIdx,
        sub_track_0based: subIdx,
      }),
    });
  } catch (err) {
    alert(err.message);
  }
};

// Settings & History
function syncProviderSelects(provider) {
  const p = provider || "ollama";
  ["tvAiProviderSelect", "movieAiProviderSelect", "discMenuAiProvider"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = p;
  });
}

const SECRET_KEY_FIELDS = ["tmdb_api_key", "ollama_api_key", "gemini_api_key"];

function renderConfigForm(cfg) {
  state.config = cfg;
  syncProviderSelects(cfg.ai_provider);
  const fields = [
    ["movies_dir", "Movies Directory", "text"],
    ["tv_dir", "TV Directory", "text"],
    ["staging_dir", "Staging Directory (Disc Rips)", "text"],
    ["public_url", "Web UI Public URL (Auto-open target)", "text"],
    ["tmdb_api_key", "TMDB API Key", "password"],
    ["ollama_base_url", "Local LLM (Ollama) URL", "text"],
    ["ollama_model", "Local LLM Model (e.g. gemma4:12b)", "text"],
    ["ollama_api_key", "Ollama API Key (optional)", "password"],
    ["gemini_api_key", "Gemini Cloud API Key", "password"],
    ["gemini_model", "Gemini Cloud Model", "text"],
    ["makemkvcon_path", "MakeMKV CLI Path", "text"],
    ["vlc_path", "VLC Path", "text"],
  ];
  const vaultHtml = `<div class="vault-banner">
    <div><strong>API Key Vault:</strong> <span class="badge high">${esc(cfg.secret_storage_backend || "OS Vault")}</span> &mdash; Keys are encrypted at rest and never written to <code>config.json</code> or returned over HTTP.</div>
    <div class="muted">Non-secret settings file: <code>${esc(cfg.config_path || "config.json")}</code></div>
  </div>`;

  document.getElementById("settingsForm").innerHTML =
    vaultHtml +
    `<label>Default AI Provider
      <select id="cfg_ai_provider">
        <option value="ollama" ${cfg.ai_provider === "ollama" ? "selected" : ""}>Local LLM (Ollama)</option>
        <option value="gemini" ${cfg.ai_provider === "gemini" ? "selected" : ""}>Gemini Cloud</option>
      </select>
    </label>` +
    fields
      .map(([k, label, type]) => {
        if (SECRET_KEY_FIELDS.includes(k)) {
          const isSet = Boolean(cfg[`${k}_configured`]);
          const hint = cfg[`${k}_hint`] || "";
          const badge = isSet
            ? `<span class="badge high">Saved (${esc(hint || "••••")})</span>`
            : `<span class="badge low">Not set</span>`;
          const placeholder = isSet
            ? "Leave blank to keep saved key, or paste new key..."
            : "Paste API key...";
          const clearBtn = isSet
            ? `<button type="button" class="btn btn-sm" onclick="clearSecretKey('${k}')">Clear</button>`
            : "";
          return `<div class="field-block" style="margin-bottom:10px;">
            <div class="secret-label-row"><label for="cfg_${k}" style="margin-bottom:0;">${esc(label)}</label>${badge}</div>
            <div class="row-form" style="margin-top:4px;">
              <input type="password" id="cfg_${k}" value="" autocomplete="off" placeholder="${esc(placeholder)}" style="margin-top:0;" />
              ${clearBtn}
            </div>
          </div>`;
        }
        const listAttr = k === "ollama_model" ? ' list="ollamaModelsList"' : "";
        return `<label>${esc(label)}<input type="${type}" id="cfg_${k}" value="${esc(cfg[k] ?? "")}"${listAttr} /></label>`;
      })
      .join("") +
    `<div>
      <label class="checkbox-inline"><input type="checkbox" id="cfg_auto_open_browser_on_disc" ${cfg.auto_open_browser_on_disc ? "checked" : ""} /> Auto-open browser on disc insert</label>
      <label class="checkbox-inline" style="margin-top:8px;"><input type="checkbox" id="cfg_auto_scan_on_disc" ${cfg.auto_scan_on_disc ? "checked" : ""} /> Auto-scan disc on insert</label>
    </div>`;
}

async function loadConfig() {
  const cfg = await api("/api/config");
  renderConfigForm(cfg);
}

function collectNonSecretConfig() {
  const payload = {
    ai_provider: document.getElementById("cfg_ai_provider").value,
    auto_open_browser_on_disc: document.getElementById("cfg_auto_open_browser_on_disc").checked,
    auto_scan_on_disc: document.getElementById("cfg_auto_scan_on_disc").checked,
  };
  [
    "movies_dir", "tv_dir", "staging_dir", "public_url",
    "ollama_base_url", "ollama_model",
    "gemini_model", "makemkvcon_path", "vlc_path",
  ].forEach((k) => {
    payload[k] = document.getElementById(`cfg_${k}`).value.trim();
  });
  return payload;
}

window.clearSecretKey = async function (fieldName) {
  const payload = {
    ...collectNonSecretConfig(),
    [`clear_${fieldName}`]: true,
  };
  const saved = await api("/api/config", { method: "PUT", body: JSON.stringify(payload) });
  renderConfigForm(saved);
  document.getElementById("aiTestStatus").textContent = `Cleared '${fieldName}' from OS key vault.`;
};

async function saveConfig() {
  const updated = collectNonSecretConfig();
  SECRET_KEY_FIELDS.forEach((k) => {
    const val = document.getElementById(`cfg_${k}`).value.trim();
    if (val) updated[k] = val;
  });
  const saved = await api("/api/config", { method: "PUT", body: JSON.stringify(updated) });
  renderConfigForm(saved);
  document.getElementById("aiTestStatus").textContent = "Settings saved (keys encrypted in OS vault).";
}

async function loadHistory() {
  const data = await api("/api/history?limit=50");
  const rows = (data.items || [])
    .map((h) => `<tr>
      <td>${esc((h.timestamp || "").replace("T", " ").slice(0, 19))}</td>
      <td><span class="badge">${esc(h.category)}</span></td>
      <td><code>${esc(h.target_path)}</code></td>
      <td><code>${esc(h.before)}</code> &rarr; <code>${esc(h.after)}</code></td>
      <td><span class="badge ${h.status === 'applied' ? 'high' : 'danger'}">${esc(h.status)}</span></td>
    </tr>`)
    .join("");
  document.getElementById("historyTable").innerHTML = rows
    ? `<table><thead><tr><th>Time</th><th>Category</th><th>File</th><th>Change</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table>`
    : `<p class="muted">No applied changes recorded yet.</p>`;
}

// Wire buttons
document.getElementById("btnQuickScan").onclick = () => scanDisc(false);
document.getElementById("btnScanDisc").onclick = () => scanDisc(false);
document.getElementById("btnForceScanDisc").onclick = () => scanDisc(true);
document.getElementById("btnStopDiscOp").onclick = stopDiscOperation;
document.getElementById("btnStopDiscOpInline").onclick = stopDiscOperation;
document.getElementById("btnDiscTypeMovie").onclick = () => setDiscMediaType("movie");
document.getElementById("btnDiscTypeTv").onclick = () => setDiscMediaType("tv");
document.getElementById("btnDiscTypeStaging").onclick = () => setDiscMediaType("staging");
document.getElementById("discTvSeasonNum").onchange = updateDiscDestPath;
document.getElementById("ripDestDir").oninput = () => {
  syncMainFeatureRowName();
  updateDiscPipeline();
};
document.getElementById("btnDiscTmdbSearch").onclick = searchDiscTmdb;
document.getElementById("discTmdbQuery").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchDiscTmdb(); }
});
document.getElementById("discTmdbYear").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchDiscTmdb(); }
});
document.getElementById("btnParseDvdMenus").onclick = () => parseDvdMenus(false);
document.getElementById("btnReparseDvdMenus").onclick = () => parseDvdMenus(true);
document.getElementById("btnRipSelected").onclick = ripSelected;
document.getElementById("btnAnalyzeMovie").onclick = analyzeMovie;
document.getElementById("btnPreviewMoviePlan").onclick = previewMoviePlan;
document.getElementById("btnPreviewMoviePlanBottom").onclick = previewMoviePlan;
document.getElementById("btnAuditLibrary").onclick = auditMovieLibrary;
async function searchTmdbMovie() {
  const q = document.getElementById("tmdbMovieQuery").value.trim();
  if (!q) return;
  const yearVal = (document.getElementById("tmdbMovieYear")?.value || "").trim();
  const dur = state.movieAnalysis?.main_file?.duration_sec;
  const box = document.getElementById("tmdbMovieResults");
  const btn = document.getElementById("btnTmdbMovieSearch");
  btn.disabled = true;
  btn.textContent = "Searching...";
  box.innerHTML = `<span class="muted">Searching TMDB...</span>`;
  try {
    let url = `/api/tmdb/search-movie?query=${encodeURIComponent(q)}&limit=12`;
    if (dur) url += `&runtime_sec=${encodeURIComponent(dur)}`;
    if (yearVal && /^\d{4}$/.test(yearVal)) url += `&year=${encodeURIComponent(yearVal)}`;
    const res = await api(url);
    renderTmdbMovieMatches(res.results || [], res.configured !== false);
  } catch (err) {
    box.innerHTML = `<span class="muted" style="color:#fca5a5;">TMDB search failed: ${esc(err.message)}</span>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Search";
  }
}

function renderTmdbTvMatches(matches, configured = true) {
  state.tmdbTvResults = matches || [];
  const box = document.getElementById("tmdbTvResults");
  if (!configured) {
    box.innerHTML = `<span class="muted">No TMDB API key configured — add one in Settings &amp; History.</span>`;
    return;
  }
  if (!state.tmdbTvResults.length) {
    box.innerHTML = `<span class="muted">No TMDB TV matches found (try adjusting title or Year filter).</span>`;
    return;
  }
  const header = `<div class="muted" style="font-size:0.78rem;">Showing ${state.tmdbTvResults.length} TMDB series match(es) &mdash; verify air years, network, and episode count before selecting</div>`;
  const cards = state.tmdbTvResults
    .map((s, i) => {
      const poster = s.poster_url
        ? `<img class="tmdb-poster" src="${esc(s.poster_url)}" alt="${esc(s.name)}" loading="lazy" />`
        : `<div class="tmdb-poster-placeholder">No Poster</div>`;
      const yearsLabel = s.year_span || s.year || "?";
      const orig = s.original_name && s.original_name !== s.name
        ? ` <span class="muted">(${esc(s.original_name)})</span>`
        : "";
      const netBadges = (s.networks || []).slice(0, 2).map((n) => `<span class="badge medium">${esc(n)}</span>`).join("");
      const genreBadges = (s.genres || []).slice(0, 3).map((g) => `<span class="badge">${esc(g)}</span>`).join("");
      const countParts = [];
      if (s.number_of_seasons != null) countParts.push(`${s.number_of_seasons}s`);
      if (s.number_of_episodes != null) countParts.push(`${s.number_of_episodes} eps`);
      const countBadge = countParts.length ? `<span class="badge high">${esc(countParts.join(" · "))}</span>` : "";
      const statusBadge = s.status ? `<span class="badge">${esc(s.status)}</span>` : "";
      const ratingBadge = s.vote_average != null && s.vote_average > 0
        ? `<span class="badge">&#9733; ${esc(s.vote_average)}</span>`
        : "";
      const countryBadge = (s.origin_country || []).length
        ? `<span class="badge">${esc(s.origin_country.join(","))}</span>`
        : "";
      const tmdbLink = s.tmdb_url
        ? ` <a class="tmdb-link" href="${esc(s.tmdb_url)}" target="_blank" rel="noopener">TMDB #${esc(s.id)} &#8599;</a>`
        : "";
      return `<div class="tmdb-card">
        ${poster}
        <div>
          <div><strong>${esc(s.name)}</strong> <span class="badge">${esc(yearsLabel)}</span>${orig}${tmdbLink}</div>
          <div class="tmdb-meta-row">${netBadges}${genreBadges}${countBadge}${statusBadge}${ratingBadge}${countryBadge}</div>
          ${s.overview ? `<div class="tmdb-overview">${esc(s.overview)}</div>` : `<div class="tmdb-overview">(No overview on TMDB)</div>`}
        </div>
        <button type="button" class="btn btn-sm btn-primary" onclick="selectTmdbTvByIndex(${i})">Select</button>
      </div>`;
    })
    .join("");
  box.innerHTML = header + cards;
}

async function searchTmdbTv() {
  const q = document.getElementById("tmdbTvQuery").value.trim();
  if (!q) return;
  const yearVal = (document.getElementById("tmdbTvYear")?.value || "").trim();
  const box = document.getElementById("tmdbTvResults");
  const btn = document.getElementById("btnTmdbTvSearch");
  btn.disabled = true;
  btn.textContent = "Searching...";
  box.innerHTML = `<span class="muted">Searching TMDB...</span>`;
  try {
    let url = `/api/tmdb/search-tv?query=${encodeURIComponent(q)}&limit=12`;
    if (yearVal && /^\d{4}$/.test(yearVal)) url += `&year=${encodeURIComponent(yearVal)}`;
    const res = await api(url);
    renderTmdbTvMatches(res.results || [], res.configured !== false);
  } catch (err) {
    box.innerHTML = `<span class="muted" style="color:#fca5a5;">TMDB search failed: ${esc(err.message)}</span>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Match TMDB Show";
  }
}

window.selectTmdbTvByIndex = function (idx) {
  const s = state.tmdbTvResults[idx];
  if (!s) return;
  state.tvTmdbId = s.id;
  const metaParts = [s.year_span || s.year || ""];
  if ((s.networks || []).length) metaParts.push(s.networks[0]);
  if (s.number_of_seasons != null && s.number_of_episodes != null) {
    metaParts.push(`${s.number_of_seasons}s/${s.number_of_episodes} eps`);
  }
  const detail = metaParts.filter(Boolean).join(" · ");
  document.getElementById("tmdbTvSelected").innerHTML =
    `<span class="tmdb-selected-pill"><strong>Matched:</strong> ${esc(s.name)} ${detail ? `(${esc(detail)})` : ""} [#${esc(s.id)}] <button type="button" class="btn btn-sm" onclick="clearSelectedTmdbTv()">Clear</button></span>`;
  document.getElementById("tmdbTvResults").innerHTML = "";
};

window.clearSelectedTmdbTv = function () {
  state.tvTmdbId = null;
  document.getElementById("tmdbTvSelected").innerHTML = "";
};

window.selectTmdbTv = function (id, name) {
  state.tvTmdbId = id;
  document.getElementById("tmdbTvSelected").textContent = `Selected: ${name} (#${id})`;
  document.getElementById("tmdbTvResults").innerHTML = "";
};

document.getElementById("btnTmdbMovieSearch").onclick = searchTmdbMovie;
document.getElementById("tmdbMovieQuery").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchTmdbMovie(); }
});
document.getElementById("tmdbMovieYear")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchTmdbMovie(); }
});
document.getElementById("btnAnalyzeTv").onclick = analyzeTv;
document.getElementById("btnPreviewTvPlan").onclick = previewTvPlan;
document.getElementById("btnPreviewTvPlanBottom").onclick = previewTvPlan;
document.getElementById("btnTmdbTvSearch").onclick = searchTmdbTv;
document.getElementById("tmdbTvQuery").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchTmdbTv(); }
});
document.getElementById("tmdbTvYear")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchTmdbTv(); }
});
document.getElementById("tvShowCleanCb").onchange = () => {
  if (state.tvAudit) renderTvAudit(state.tvAudit);
};
document.getElementById("btnTvSelectUnnamed").onclick = () => {
  document.querySelectorAll("#tvEpisodesTable tbody tr").forEach((tr) => {
    const cb = tr.querySelector(".tv-ai-cb");
    if (cb) cb.checked = tr.dataset.status === "unnamed";
  });
  updateTvBatchSelectionUI();
};
document.getElementById("btnTvClearSel").onclick = () => {
  document.querySelectorAll("#tvEpisodesTable .tv-ai-cb").forEach((cb) => {
    cb.checked = false;
  });
  updateTvBatchSelectionUI();
};
document.getElementById("btnTvTitleCardBatch").onclick = () => requestTvBatch("title_card");
document.getElementById("btnGeminiBatch").onclick = () => requestTvBatch("full_ai");
document.getElementById("btnConfirmTvBatch").onclick = () => {
  if (state.tvPendingBatchMode) runTvBatch(state.tvPendingBatchMode);
};
document.getElementById("btnCancelConfirmTvBatch").onclick = () => {
  state.tvPendingBatchMode = null;
  document.getElementById("tvBatchConfirmBar").classList.add("hidden");
};
document.getElementById("btnCancelTvBatch").onclick = () => {
  state.tvBatchCancelled = true;
  const btn = document.getElementById("btnCancelTvBatch");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Stopping...";
  }
  const txt = document.getElementById("tvBatchProgressText");
  if (txt) txt.textContent = "Stopping after current file finishes...";
};
document.getElementById("btnToggleAllChanges").onclick = () => {
  const cbs = Array.from(document.querySelectorAll(".plan-cb"));
  const anyUnchecked = cbs.some((c) => !c.checked);
  cbs.forEach((c) => {
    c.checked = anyUnchecked;
    c.dispatchEvent(new Event("change"));
  });
};
document.getElementById("btnClosePlan").onclick = () => {
  document.getElementById("approvalPanel").classList.add("hidden");
  updateCollapseAllButton();
};
document.getElementById("btnApplyPlan").onclick = applyCurrentPlan;
document.getElementById("btnClassifyExtrasAi").onclick = async () => {
  const checkedItems = Array.from(document.querySelectorAll("#movieExtrasArea .extra-item")).filter(
    (item) => item.querySelector(".extra-ai-select-cb")?.checked
  );
  if (!checkedItems.length) return alert("Check at least one extra clip's AI box first.");
  for (const item of checkedItems) {
    const b = item.querySelector('button[onclick^="classifyExtraRow"]');
    if (b) await window.classifyExtraRow(b);
  }
};
document.getElementById("btnFetchOllamaModels").onclick = async () => {
  const url = document.getElementById("cfg_ollama_base_url").value.trim();
  const statusEl = document.getElementById("aiTestStatus");
  statusEl.textContent = "Fetching models from Ollama...";
  try {
    const res = await api(`/api/ai/ollama-models?base_url=${encodeURIComponent(url)}`);
    const list = document.getElementById("ollamaModelsList");
    list.innerHTML = (res.models || []).map((m) => `<option value="${esc(m.name)}"></option>`).join("");
    statusEl.textContent = `Found ${(res.models || []).length} Ollama model(s): ${(res.models || []).map((m) => m.name).join(", ")}`;
  } catch (err) {
    statusEl.textContent = `Ollama model lookup failed: ${err.message}`;
  }
};
document.getElementById("btnTestOllama").onclick = async () => {
  const url = document.getElementById("cfg_ollama_base_url").value.trim();
  const model = document.getElementById("cfg_ollama_model").value.trim();
  const statusEl = document.getElementById("aiTestStatus");
  statusEl.textContent = `Testing Ollama (${model})...`;
  try {
    const res = await api("/api/ai/test", {
      method: "POST",
      body: JSON.stringify({ provider: "ollama", ollama_base_url: url, ollama_model: model }),
    });
    statusEl.textContent = res.message;
  } catch (err) {
    statusEl.textContent = `Test failed: ${err.message}`;
  }
};
document.getElementById("btnSaveConfig").onclick = saveConfig;
document.getElementById("btnRefreshHistory").onclick = loadHistory;

document.getElementById("btnToggleLogDock").onclick = () => setLogDockExpanded(!state.logDockExpanded);
document.getElementById("activityTitleToggle").onclick = () => setLogDockExpanded(!state.logDockExpanded);
document.getElementById("btnMaxLogDock").onclick = () => {
  state.logMaximized = !state.logMaximized;
  if (!state.logDockExpanded) {
    setLogDockExpanded(true);
  } else {
    applyLogHeight();
  }
};
function syncNerdLogButton() {
  const btn = document.getElementById("btnNerdLog");
  if (!btn) return;
  btn.setAttribute("aria-pressed", String(state.nerdLog));
  btn.classList.toggle("btn-toggle-active", state.nerdLog);
}

document.getElementById("btnNerdLog").onclick = () => {
  state.nerdLog = !state.nerdLog;
  localStorage.setItem("mkvauto_nerd_log", state.nerdLog ? "1" : "0");
  syncNerdLogButton();
  renderLogs(true);
};
document.getElementById("btnCopyLogs").onclick = async () => {
  const btn = document.getElementById("btnCopyLogs");
  const lines = getVisibleLogs().map((e) => {
    const head = `${e.ts || ""} [${(e.level || "info").toUpperCase()}] [${e.stage || "system"}] ${e.human || ""}`;
    return state.nerdLog && e.nerd ? `${head}\n    ${e.nerd}` : head;
  });
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    btn.textContent = "Copied";
    setTimeout(() => { btn.textContent = "Copy"; }, 1200);
  } catch (_) {
    btn.textContent = "Failed";
    setTimeout(() => { btn.textContent = "Copy"; }, 1200);
  }
};
document.getElementById("btnClearLogs").onclick = async () => {
  await api("/api/logs", { method: "DELETE" });
  state.logs = [];
  state.logIds.clear();
  document.getElementById("logLatestPreview").textContent = "Cleared.";
  renderLogs(false);
};

document.getElementById("btnCloseMenuAssoc").onclick = () => window.closeMenuAssocModal();
document.getElementById("btnCancelMenuAssoc").onclick = () => window.closeMenuAssocModal();
document.getElementById("btnSaveMenuAssoc").onclick = () => saveMenuAssociation();
document.getElementById("menuAssocModal").onclick = (e) => {
  if (e.target?.id === "menuAssocModal") window.closeMenuAssocModal();
};
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.getElementById("menuAssocModal")?.classList.contains("hidden")) {
    window.closeMenuAssocModal();
  }
});

// Init
initCollapsibleCards();
initLogResize();
applyLogHeight();
syncNerdLogButton();
(async () => {
  await loadConfig();
  await Promise.all([refreshDiscStatus(), loadMovieList(), loadTvList(), loadHistory(), loadLogs()]);
  connectEvents();
})();
