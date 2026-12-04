// 启动引导、导航切换、14 套主题可视化切换与多语言实时调度

const THEME_CATALOG = [
  {
    groupKey: "theme.group.celestial",
    items: [
      { id: "celestial-aurora", dark: true, canvas: "#081020", surface: "#11223E", accent: "#38E8DF", ok: "#34D399" },
      { id: "celestial-mist", dark: false, canvas: "#F1F7FC", surface: "#FFFFFF", accent: "#0EA5E9", ok: "#0D9488" },
      { id: "glassmorphism", dark: true, canvas: "#101A2E", surface: "#223452", accent: "#60A5FA", ok: "#34D399" },
      { id: "sci-fi-purple", dark: true, canvas: "#0B081A", surface: "#161030", accent: "#C084FC", ok: "#2DD4BF" }
    ]
  },
  {
    groupKey: "theme.group.scifi",
    items: [
      { id: "sci-fi-cyan", dark: true, canvas: "#060D1C", surface: "#0C1930", accent: "#22D3EE", ok: "#34D399" },
      { id: "sci-fi-matrix", dark: true, canvas: "#06110C", surface: "#0C2017", accent: "#34D399", ok: "#34D399" },
      { id: "sci-fi-crimson", dark: true, canvas: "#120910", surface: "#1E101A", accent: "#FB7185", ok: "#34D399" },
      { id: "precision-dark", dark: true, canvas: "#0B101D", surface: "#131C2E", accent: "#38BDF8", ok: "#34D399" }
    ]
  },
  {
    groupKey: "theme.group.light",
    items: [
      { id: "minimalist-light", dark: false, canvas: "#F5F8FC", surface: "#FFFFFF", accent: "#3B82F6", ok: "#0D9488" },
      { id: "bento-grid", dark: false, canvas: "#F5F5F7", surface: "#FFFFFF", accent: "#0071E3", ok: "#0D9488" },
      { id: "nordic-frost", dark: false, canvas: "#ECF4FA", surface: "#F9FCFF", accent: "#0284C7", ok: "#0F766E" },
      { id: "warm-paper", dark: false, canvas: "#F5F0E7", surface: "#FCF9F2", accent: "#2E6F40", ok: "#2E6F40" },
      { id: "blueprint-light", dark: false, canvas: "#ECF4FC", surface: "#F8FBFF", accent: "#2563EB", ok: "#0F766E" },
      { id: "editorial", dark: false, canvas: "#FAF9F6", surface: "#FFFFFF", accent: "#9F1239", ok: "#15803D" }
    ]
  },
  {
    groupKey: "theme.group.dark",
    items: [
      { id: "nord-slate", dark: true, canvas: "#1E2430", surface: "#272F3F", accent: "#88C0D0", ok: "#A3BE8C" },
      { id: "obsidian-amber", dark: true, canvas: "#13110F", surface: "#1D1A16", accent: "#F59E0B", ok: "#34D399" }
    ]
  }
];

const THEME_BY_ID = new Map(THEME_CATALOG.flatMap((g) => g.items).map((it) => [it.id, it]));
const DARK_THEMES = new Set(Array.from(THEME_BY_ID.values()).filter((it) => it.dark).map((it) => it.id));

function syncThemePickerTrigger(themeId) {
  const item = THEME_BY_ID.get(themeId) || THEME_BY_ID.get("celestial-aurora");
  if (!item) return;
  const dots = document.querySelectorAll("#themePickerDots .theme-dot");
  if (dots.length >= 3) {
    dots[0].style.background = item.canvas;
    dots[1].style.background = item.surface;
    dots[2].style.background = item.accent;
  } else if (dots.length === 2) {
    dots[0].style.background = item.canvas;
    dots[1].style.background = item.accent;
  }
  const hiddenSel = document.getElementById("themeSelector");
  if (hiddenSel && hiddenSel.value !== item.id) hiddenSel.value = item.id;
}

function syncLangControls(lang) {
  const activeLang = ["zh-CN", "en-US", "ru-RU"].includes(lang) ? lang : "zh-CN";
  document.querySelectorAll("#langSegmented button[data-set-lang]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.setLang === activeLang);
  });
  const langSel = document.getElementById("langSelector");
  if (langSel && langSel.value !== activeLang) langSel.value = activeLang;
}

function applyLangChoice(lang) {
  const nextLang = ["zh-CN", "en-US", "ru-RU"].includes(lang) ? lang : "zh-CN";
  document.documentElement.dataset.lang = nextLang;
  try { localStorage.setItem("agcUiLang", nextLang); } catch (_e) {}
  syncLangControls(nextLang);
  applyI18n();
  syncWallboardShellControls();
  if (typeof syncSidebarRailControls === "function") syncSidebarRailControls();
  if (typeof hideSidebarFlyout === "function") hideSidebarFlyout(true);
  requestAnimationFrame(() => {
    if (typeof syncNavIndicator === "function") syncNavIndicator(true);
  });
  syncThemePickerTrigger(document.documentElement.dataset.theme || "celestial-aurora");
  renderThemePopover();
  updateTopbar();
  if (typeof syncAiAssistantI18n === "function") syncAiAssistantI18n();
  if (AGCState.page === "wallboard") {
    renderWallboardPage();
    renderWallboardTrendChart();
  } else if (AGCState.page === "agc-control") {
    renderAgcControlPage(true);
    if (AGCState.detailTab === "trend") renderAgcTrendChart();
    else if (AGCState.detailTab === "eval" && typeof renderAgcEvalAndComparePane === "function") renderAgcEvalAndComparePane();
    else if (AGCState.detailTab === "logs") refreshAgcControlLogs();
  } else if (AGCState.page === "overview") {
    renderOverviewPage();
    renderOverviewMiniTrendChart();
  } else if (AGCState.page === "model") {
    renderModelPage();
  } else if (AGCState.page === "measurements") {
    renderMeasurementsPage();
    if (typeof redrawCachedMeasurementTrace === "function") redrawCachedMeasurementTrace();
  } else if (AGCState.page === "commands") {
    renderCommandsPage();
    if (typeof redrawCachedCommandTrace === "function") redrawCachedCommandTrace();
  } else if (AGCState.page === "curves") {
    renderCurvesPage();
  } else if (AGCState.page === "parameters") {
    refreshRuntimeSettingsPage();
  } else if (AGCState.page === "history") {
    refreshRuntimeLogsPage();
  } else if (AGCState.page === "diagram") {
    updateDiagramTelemetryOverlay();
  } else if (AGCState.page === "device-config") {
    renderDeviceConfigsToolbar();
    renderDeviceConfigsTable();
    renderDeviceCurveHeader();
    drawDeviceCurveCanvas();
  }
}

function closeAllPopMenus(exceptId = null) {
  document.querySelectorAll(".pop-menu-panel").forEach((panel) => {
    if (exceptId && panel.id === exceptId) return;
    panel.hidden = true;
  });
  document.querySelectorAll("[data-pop-trigger]").forEach((btn) => {
    const targetId = btn.dataset.popTrigger;
    btn.setAttribute("aria-expanded", exceptId && targetId === exceptId ? "true" : "false");
  });
}

function renderThemePopover() {
  const pop = document.getElementById("themePopover");
  if (!pop) return;
  const active = document.documentElement.dataset.theme || "celestial-aurora";
  pop.innerHTML = THEME_CATALOG.map((grp) => `
    <div class="theme-group">
      <h3 class="theme-group-title">${escapeHtml(t(grp.groupKey))}</h3>
      <div class="theme-swatch-grid">
        ${grp.items.map((it) => `
          <button type="button" class="theme-swatch-card ${it.id === active ? "is-active" : ""}" data-pick-theme="${it.id}">
            <span class="theme-mini-preview" style="background:${it.canvas};">
              <span class="theme-mini-bar" style="background:${it.surface};"></span>
              <span class="theme-mini-row">
                <span class="theme-mini-pill" style="background:${it.surface};"></span>
                <span class="theme-mini-accent" style="background:${it.accent};"></span>
              </span>
            </span>
            <span class="theme-swatch-label">${escapeHtml(t(`theme.${it.id}`))}</span>
            <span class="theme-swatch-check" aria-hidden="true">✓</span>
          </button>
        `).join("")}
      </div>
    </div>
  `).join("");
  pop.querySelectorAll("[data-pick-theme]").forEach((btn) => {
    btn.addEventListener("click", () => {
      applyThemeChoice(btn.dataset.pickTheme, true);
      closeAllPopMenus();
    });
  });
}

function closeThemePopover() {
  closeAllPopMenus();
}

function applyThemeChoice(themeId, persist = true) {
  const theme = THEME_BY_ID.has(themeId) ? themeId : "celestial-aurora";
  document.documentElement.dataset.theme = theme;
  document.documentElement.dataset.colorScheme = DARK_THEMES.has(theme) ? "dark" : "light";
  if (persist) {
    try { localStorage.setItem("agcUiTheme", theme); } catch (_e) {}
  }
  syncThemePickerTrigger(theme);
  renderThemePopover();
  redrawActiveCharts();
  if (typeof syncAiAssistantTheme === "function") syncAiAssistantTheme();
}

function updateTopbar() {
  const snap = AGCState.snapshot;
  const dot = document.getElementById("connectionDot");
  const connText = document.getElementById("connectionText");
  if (!snap) {
    if (dot) dot.className = "state-dot danger";
    if (connText) connText.textContent = t("conn.offline");
    return;
  }
  const agc = snap.agc_status || {};
  const hasErr = Boolean(agc.scada_error);
  if (dot) dot.className = `state-dot ${hasErr ? "danger" : "ok"}`;
  if (connText) connText.textContent = hasErr ? t("conn.offline") : t("conn.online");
  document.getElementById("topbarModelName").textContent = (snap.model && snap.model.name) || "qinling";

  const modeEl = document.getElementById("topbarLoopMode");
  modeEl.textContent = agc.loop_mode === "closed" ? t("mode.closed") : t("mode.open");
  modeEl.className = `badge ${agc.loop_mode === "closed" ? "badge-warn" : "badge-info"}`;

  const autoEl = document.getElementById("topbarAutoState");
  autoEl.textContent = agc.auto_enabled ? t("state.running") : t("state.stopped");
  autoEl.className = `badge ${agc.auto_enabled ? "badge-ok" : "badge-neutral"}`;

  document.getElementById("topbarCycle").textContent = `#${agc.cycle || 0}`;
  document.getElementById("topbarClock").textContent = (snap.clock && snap.clock.time) || "--:--:--";

  const alertBtn = document.getElementById("topbarAlertBadge");
  const alertText = document.getElementById("topbarAlertBadgeText");
  const chanAlarm = agc.channel_alarm || "";
  if (hasErr) {
    alertBtn.hidden = false;
    alertText.textContent = "SCADA 采集异常";
  } else if (chanAlarm) {
    alertBtn.hidden = false;
    alertText.textContent = chanAlarm;
  } else {
    alertBtn.hidden = true;
  }
}

const VALID_NAV_PAGES = new Set([
  "wallboard", "overview", "agc-control", "device-config",
  "diagram", "model", "measurements", "commands", "curves", "history"
]);

let _snapshotOffline = false;

async function refreshSnapshot(forceFull = false) {
  try {
    const prevSnap = AGCState.snapshot;
    const prevAgc = (prevSnap && prevSnap.agc_status) || {};
    const manualDlgOpen = Boolean(document.getElementById("manualCmdDialog")?.open);
    const needFullScada = forceFull || !prevSnap || AGCState.page === "measurements" || AGCState.page === "diagram" || manualDlgOpen;
    const qs = new URLSearchParams();
    if (!needFullScada) {
      qs.set("lite", "1");
      if (prevAgc.cycle !== undefined) qs.set("since_cycle", String(prevAgc.cycle));
      if (prevAgc.strategy_revision !== undefined) qs.set("since_rev", String(prevAgc.strategy_revision));
    }
    const url = qs.toString() ? `/api/snapshot?${qs.toString()}` : "/api/snapshot";
    const nextSnap = await apiGet(url);
    if (nextSnap.strategy_unchanged && prevSnap && prevSnap.latest_strategy) {
      nextSnap.latest_strategy = prevSnap.latest_strategy;
    }
    if (needFullScada === false && prevSnap) {
      if (!nextSnap.devices || !nextSnap.devices.length) nextSnap.devices = prevSnap.devices || [];
      if (nextSnap.measurements && (!nextSnap.measurements.scada || !nextSnap.measurements.scada.length) && prevSnap.measurements) {
        nextSnap.measurements = prevSnap.measurements;
      }
    }
    _snapshotOffline = false;
    AGCState.snapshot = nextSnap;
    if (AGCState.snapshot.runtime_settings) {
      AGCState.runtimeSettings = AGCState.snapshot.runtime_settings;
    }
    updateTopbar();
    if (AGCState.page === "wallboard") renderWallboardPage();
    else if (AGCState.page === "overview") renderOverviewPage();
    else if (AGCState.page === "diagram") updateDiagramTelemetryOverlay();
    else if (AGCState.page === "measurements") {
      renderMeasurementsPage();
      refreshMeasurementTrace();
    }
  } catch (err) {
    // 网络瞬断时保留上一帧快照内容，仅将顶栏连接状态标记为离线，杜绝整页闪空
    _snapshotOffline = true;
    const dot = document.getElementById("connectionDot");
    const connText = document.getElementById("connectionText");
    if (dot) dot.className = "state-dot danger";
    if (connText) connText.textContent = t("conn.offline");
  }
}

async function switchPage(pageName, { syncHash = true } = {}) {
  const targetPage = VALID_NAV_PAGES.has(pageName) ? pageName : "wallboard";
  AGCState.page = targetPage;
  if (syncHash) {
    try {
      const targetHash = `#${targetPage}`;
      if (window.location.hash !== targetHash) {
        window.history.replaceState(null, "", targetHash);
      }
    } catch (_e) {}
  }
  document.querySelectorAll(".page-nav button[data-nav-page]").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.navPage === targetPage);
  });
  document.querySelectorAll(".page-section").forEach((sec) => {
    sec.classList.toggle("is-active", sec.dataset.page === targetPage);
  });
  if (typeof syncActiveNavGroupState === "function") {
    syncActiveNavGroupState(true);
  }
  if (typeof syncNavIndicator === "function") {
    syncNavIndicator(false);
  }
  if (typeof syncWallboardShellControls === "function") {
    syncWallboardShellControls();
  }

  try {
    if (targetPage === "wallboard") {
      renderWallboardPage();
      await refreshWallboardExtraData();
    } else if (targetPage === "overview") {
      renderOverviewPage();
      await refreshOverviewTrendData();
    } else if (targetPage === "agc-control") {
      await refreshAgcControlData();
      if (AGCState.detailTab === "trend") await refreshAgcTrendData();
      else if (AGCState.detailTab === "eval" && typeof refreshAgcScenarioCompare === "function") await refreshAgcScenarioCompare();
      else await refreshAgcControlLogs();
    } else if (targetPage === "device-config") {
      await refreshDeviceConfigsPage(true);
    } else if (targetPage === "diagram") {
      await refreshSnapshot(true);
      await ensureDiagramLoaded();
    } else if (targetPage === "model") {
      await renderModelPage();
    } else if (targetPage === "measurements") {
      await refreshSnapshot(true);
    } else if (targetPage === "commands") {
      await refreshCommandsPage();
    } else if (targetPage === "curves") {
      await refreshCurvesPage();
    } else if (targetPage === "parameters") {
      await refreshRuntimeSettingsPage();
    } else if (targetPage === "history") {
      await refreshRuntimeLogsPage();
    }
  } catch (err) {
    showToast(err.message, "danger");
  }
}

function redrawActiveCharts() {
  if (AGCState.page === "wallboard") {
    renderWallboardPage();
    renderWallboardTrendChart();
  } else if (AGCState.page === "overview") {
    renderOverviewMiniTrendChart();
  } else if (AGCState.page === "agc-control") {
    renderAgcMetricsTable();
    if (AGCState.detailTab === "trend") renderAgcTrendChart();
    else if (AGCState.detailTab === "eval" && typeof renderAgcEvalAndComparePane === "function") renderAgcEvalAndComparePane();
  } else if (AGCState.page === "measurements") {
    if (typeof redrawCachedMeasurementTrace === "function") redrawCachedMeasurementTrace();
  } else if (AGCState.page === "commands") {
    if (typeof redrawCachedCommandTrace === "function") redrawCachedCommandTrace();
  } else if (AGCState.page === "curves") {
    renderCurvesPage();
  } else if (AGCState.page === "diagram") {
    updateDiagramTelemetryOverlay();
  } else if (AGCState.page === "device-config") {
    drawDeviceCurveCanvas();
  }
}

const SIDEBAR_DEFAULT_W = 208;
const SIDEBAR_MIN_W = 172;
const SIDEBAR_MAX_W = 320;

let _sidebarHideTimer = null;
let _sidebarCooldownUntil = 0;
let _navIndicatorReady = false;
let _flyoutCloseTimer = null;
let _activeFlyoutGroup = null;
let _navDragSuppressClick = false;

function getSidebarMode() {
  return document.documentElement.dataset.sidebarMode === "embed" ? "embed" : "float";
}

function isSidebarRail() {
  return document.documentElement.dataset.sidebarRail === "true";
}

function getSidebarCurrentWidth() {
  if (isSidebarRail()) return 56;
  const raw = parseFloat(document.documentElement.style.getPropertyValue("--sidebar-w")) || SIDEBAR_DEFAULT_W;
  return Math.max(SIDEBAR_MIN_W, Math.min(SIDEBAR_MAX_W, Math.round(raw)));
}

function syncSidebarModeControls() {
  const mode = getSidebarMode();
  document.querySelectorAll("#sidebarModeGroup button").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.setSidebarMode === mode);
  });
}

function syncSidebarRailControls() {
  const rail = isSidebarRail();
  const btn = document.getElementById("sidebarRailToggle");
  const lbl = document.getElementById("sidebarRailLabel");
  const ico = document.getElementById("sidebarRailIco");
  const key = rail ? "nav.expandRail" : "nav.collapseRail";
  if (lbl) {
    lbl.dataset.i18n = key;
    lbl.textContent = t(key);
  }
  if (btn) {
    btn.dataset.i18nTitle = key;
    btn.title = t(key);
    btn.setAttribute("aria-expanded", rail ? "false" : "true");
  }
  if (ico) {
    ico.innerHTML = rail
      ? '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16M13 9l3 3-3 3"/>'
      : '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16M15 9l-3 3 3 3"/>';
  }
}

function setSidebarRail(rail, persist = true) {
  const flag = Boolean(rail);
  const changed = isSidebarRail() !== flag;
  document.documentElement.dataset.sidebarRail = flag ? "true" : "false";
  if (!flag) hideSidebarFlyout(true);
  if (persist) {
    try { localStorage.setItem("agcSidebarRail", flag ? "1" : "0"); } catch (_e) {}
  }
  syncSidebarRailControls();
  requestAnimationFrame(() => syncNavIndicator(false));
  if (changed) {
    setTimeout(() => {
      syncNavIndicator(false);
      window.dispatchEvent(new Event("resize"));
      redrawActiveCharts();
    }, 215);
  }
}

function syncActiveNavGroupState(autoExpandActive = false) {
  document.querySelectorAll(".nav-acc-group").forEach((grp) => {
    const hasActive = Boolean(grp.querySelector(".nav-item-btn.is-active"));
    grp.classList.toggle("has-active-child", hasActive);
    if (hasActive && autoExpandActive && !grp.classList.contains("is-open")) {
      grp.classList.add("is-open");
      grp.querySelector(".nav-acc-head")?.setAttribute("aria-expanded", "true");
      persistAccordionState();
    }
  });
}

function syncNavIndicator(instant = false) {
  const navEl = document.getElementById("primaryPageNav");
  const indEl = document.getElementById("navSlidingIndicator");
  if (!navEl || !indEl) return;
  if (document.documentElement.dataset.sidebarOpen !== "true") return;

  const activeBtn = navEl.querySelector(".nav-item-btn.is-active");
  if (!activeBtn) {
    indEl.classList.remove("is-ready");
    return;
  }
  const grp = activeBtn.closest(".nav-acc-group");
  const useGroupHead = isSidebarRail() || (grp && !grp.classList.contains("is-open"));
  const targetEl = (useGroupHead && grp ? grp.querySelector(".nav-acc-head") : activeBtn) || activeBtn;

  const navRect = navEl.getBoundingClientRect();
  const itemRect = targetEl.getBoundingClientRect();
  if (navRect.height <= 0 || itemRect.height <= 0) return;

  const y = itemRect.top - navRect.top + navEl.scrollTop;
  const forceInstant = instant || !_navIndicatorReady;
  if (forceInstant) indEl.style.transition = "none";
  indEl.style.transform = `translate3d(0, ${Math.round(y)}px, 0)`;
  indEl.style.height = `${Math.round(itemRect.height)}px`;
  indEl.classList.add("is-ready");
  _navIndicatorReady = true;
  if (forceInstant) {
    indEl.getBoundingClientRect();
    indEl.style.transition = "";
  }
}

function persistAccordionState() {
  try {
    const state = {};
    document.querySelectorAll(".nav-acc-group[data-acc-group]").forEach((grp) => {
      state[grp.dataset.accGroup] = grp.classList.contains("is-open");
    });
    localStorage.setItem("agcSidebarAccState", JSON.stringify(state));
  } catch (_e) {}
}

function restoreAccordionAndOrder() {
  // 恢复导航项自定义排序
  try {
    const rawOrder = localStorage.getItem("agcSidebarOrder");
    if (rawOrder) {
      const orderMap = JSON.parse(rawOrder);
      if (orderMap && typeof orderMap === "object") {
        Object.entries(orderMap).forEach(([grpKey, pageIds]) => {
          if (!Array.isArray(pageIds)) return;
          const container = document.querySelector(`.acc-inner[data-sort-group="${grpKey}"]`);
          if (!container) return;
          pageIds.forEach((pid) => {
            const btn = container.querySelector(`.nav-item-btn[data-nav-page="${pid}"]`);
            if (btn) container.appendChild(btn);
          });
        });
      }
    }
  } catch (_e) {}

  // 恢复手风琴分组展开态（当前激活页面所属分组强制展开）
  try {
    const rawAcc = localStorage.getItem("agcSidebarAccState");
    if (rawAcc) {
      const accMap = JSON.parse(rawAcc);
      if (accMap && typeof accMap === "object") {
        document.querySelectorAll(".nav-acc-group[data-acc-group]").forEach((grp) => {
          const k = grp.dataset.accGroup;
          if (Object.prototype.hasOwnProperty.call(accMap, k)) {
            const open = Boolean(accMap[k]);
            grp.classList.toggle("is-open", open);
            grp.querySelector(".nav-acc-head")?.setAttribute("aria-expanded", open ? "true" : "false");
          }
        });
      }
    }
  } catch (_e) {}
  syncActiveNavGroupState(true);
}

function persistSidebarOrder() {
  try {
    const orderMap = {};
    document.querySelectorAll(".acc-inner[data-sort-group]").forEach((box) => {
      const key = box.dataset.sortGroup;
      orderMap[key] = Array.from(box.querySelectorAll(".nav-item-btn[data-nav-page]")).map((b) => b.dataset.navPage);
    });
    localStorage.setItem("agcSidebarOrder", JSON.stringify(orderMap));
  } catch (_e) {}
}

// ④ 折叠图标轨态脱离文档流浮出式菜单（Flyout Popover + 150ms 延迟关闭容错）
function hideSidebarFlyout(immediate = false) {
  if (_flyoutCloseTimer) {
    clearTimeout(_flyoutCloseTimer);
    _flyoutCloseTimer = null;
  }
  const flyoutEl = document.getElementById("sidebarFlyout");
  if (!flyoutEl) return;
  if (immediate) {
    flyoutEl.hidden = true;
    _activeFlyoutGroup = null;
    return;
  }
  _flyoutCloseTimer = setTimeout(() => {
    _flyoutCloseTimer = null;
    flyoutEl.hidden = true;
    _activeFlyoutGroup = null;
  }, 150);
}

function openSidebarFlyout(grpEl, triggerEl) {
  if (!isSidebarRail() || !grpEl || !triggerEl) return;
  const flyoutEl = document.getElementById("sidebarFlyout");
  if (!flyoutEl) return;
  if (_flyoutCloseTimer) {
    clearTimeout(_flyoutCloseTimer);
    _flyoutCloseTimer = null;
  }
  if (_sidebarHideTimer) {
    clearTimeout(_sidebarHideTimer);
    _sidebarHideTimer = null;
  }

  const grpKey = grpEl.dataset.accGroup || "";
  _activeFlyoutGroup = grpKey;
  const titleTxt = grpEl.querySelector(".nav-grp-label")?.textContent || "";
  const items = Array.from(grpEl.querySelectorAll(".nav-item-btn[data-nav-page]"));

  flyoutEl.innerHTML = `
    <div class="flyout-head">${escapeHtml(titleTxt)}</div>
    ${items.map((btn) => {
      const pageId = btn.dataset.navPage || "";
      const labelTxt = btn.querySelector(".nav-label")?.textContent || pageId;
      const icoHtml = btn.querySelector(".nav-icon-slot")?.innerHTML || "";
      const activeCls = btn.classList.contains("is-active") ? "is-active" : "";
      return `<button type="button" class="flyout-item ${activeCls}" role="menuitem" data-flyout-page="${escapeHtml(pageId)}">
        <span class="nav-icon-slot">${icoHtml}</span>
        <span class="nav-label">${escapeHtml(labelTxt)}</span>
      </button>`;
    }).join("")}
  `;

  flyoutEl.querySelectorAll("[data-flyout-page]").forEach((fBtn) => {
    fBtn.addEventListener("click", () => {
      const targetPage = fBtn.dataset.flyoutPage;
      hideSidebarFlyout(true);
      if (targetPage) switchPage(targetPage);
      if (getSidebarMode() === "float") {
        scheduleCloseFloatingSidebar(100);
      }
    });
  });

  flyoutEl.hidden = false;
  const rect = triggerEl.getBoundingClientRect();
  const fh = flyoutEl.offsetHeight || 140;
  const fw = flyoutEl.offsetWidth || 192;
  const top = Math.min(window.innerHeight - fh - 8, Math.max(46, Math.round(rect.top)));
  const left = Math.min(window.innerWidth - fw - 8, Math.round(rect.right + 6));
  flyoutEl.style.top = `${top}px`;
  flyoutEl.style.left = `${left}px`;
}

function setSidebarOpen(open, { manual = false, persistEmbed = true } = {}) {
  if (_sidebarHideTimer) {
    clearTimeout(_sidebarHideTimer);
    _sidebarHideTimer = null;
  }
  const flag = Boolean(open);
  const mode = getSidebarMode();
  if (!flag) {
    hideSidebarFlyout(true);
    if (manual) _sidebarCooldownUntil = Date.now() + 450;
  }
  const changed = (document.documentElement.dataset.sidebarOpen === "true") !== flag;
  document.documentElement.dataset.sidebarOpen = flag ? "true" : "false";
  if (mode === "embed" && persistEmbed) {
    try { localStorage.setItem("agcSidebarEmbedHidden", flag ? "0" : "1"); } catch (_e) {}
  }
  if (flag) {
    requestAnimationFrame(() => syncNavIndicator(true));
  }
  if (changed && mode === "embed") {
    setTimeout(() => {
      syncNavIndicator(false);
      window.dispatchEvent(new Event("resize"));
      redrawActiveCharts();
    }, 215);
  }
}

function setSidebarMode(mode, persist = true) {
  const target = mode === "embed" ? "embed" : "float";
  const prev = getSidebarMode();
  document.documentElement.dataset.sidebarMode = target;
  if (persist) {
    try { localStorage.setItem("agcSidebarMode", target); } catch (_e) {}
  }
  syncSidebarModeControls();
  if (target === "embed") {
    setSidebarOpen(true, { persistEmbed: persist });
  } else if (prev === "embed") {
    setTimeout(() => {
      window.dispatchEvent(new Event("resize"));
      redrawActiveCharts();
    }, 215);
  }
}

function openFloatingSidebar() {
  if (Date.now() < _sidebarCooldownUntil) return;
  setSidebarOpen(true, { persistEmbed: false });
}

function closeFloatingSidebar(manual = false) {
  setSidebarOpen(false, { manual, persistEmbed: true });
}

function scheduleCloseFloatingSidebar(delayMs = 150) {
  if (getSidebarMode() !== "float") return;
  if (document.body.classList.contains("is-resizing-col")) return;
  if (_sidebarHideTimer) clearTimeout(_sidebarHideTimer);
  _sidebarHideTimer = setTimeout(() => {
    _sidebarHideTimer = null;
    const flyoutEl = document.getElementById("sidebarFlyout");
    if (flyoutEl && !flyoutEl.hidden && flyoutEl.matches(":hover")) return;
    if (getSidebarMode() === "float" && !document.body.classList.contains("is-resizing-col")) {
      hideSidebarFlyout(true);
      document.documentElement.dataset.sidebarOpen = "false";
    }
  }, delayMs);
}

function bindSidebarAdvancedInteractions() {
  restoreAccordionAndOrder();
  syncSidebarModeControls();
  syncSidebarRailControls();

  const navEl = document.getElementById("primaryPageNav");
  const sidebarEl = document.getElementById("appSidebar");
  const flyoutEl = document.getElementById("sidebarFlyout");
  const resizerEl = document.getElementById("sidebarResizer");

  // 折叠图标轨切换按钮
  document.getElementById("sidebarRailToggle")?.addEventListener("click", () => {
    setSidebarRail(!isSidebarRail(), true);
  });

  // ③ 手风琴分组展开/收起 + ④ 图标轨悬停/点击浮出菜单
  document.querySelectorAll(".nav-acc-group").forEach((grp) => {
    const headBtn = grp.querySelector(".nav-acc-head");
    const childrenWrap = grp.querySelector(".acc-children");
    if (!headBtn) return;

    headBtn.addEventListener("click", () => {
      if (isSidebarRail()) {
        openSidebarFlyout(grp, headBtn);
        return;
      }
      const nextOpen = !grp.classList.contains("is-open");
      grp.classList.toggle("is-open", nextOpen);
      headBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      persistAccordionState();
      requestAnimationFrame(() => syncNavIndicator(false));
    });

    headBtn.addEventListener("mouseenter", () => {
      if (isSidebarRail()) {
        openSidebarFlyout(grp, headBtn);
      }
    });
    headBtn.addEventListener("mouseleave", () => {
      if (isSidebarRail()) {
        hideSidebarFlyout(false);
      }
    });

    childrenWrap?.addEventListener("transitionend", (ev) => {
      if (ev.propertyName === "grid-template-rows") {
        syncNavIndicator(false);
      }
    });
  });

  flyoutEl?.addEventListener("mouseenter", () => {
    if (_flyoutCloseTimer) {
      clearTimeout(_flyoutCloseTimer);
      _flyoutCloseTimer = null;
    }
    if (_sidebarHideTimer) {
      clearTimeout(_sidebarHideTimer);
      _sidebarHideTimer = null;
    }
  });
  flyoutEl?.addEventListener("mouseleave", () => {
    hideSidebarFlyout(false);
    if (getSidebarMode() === "float") {
      scheduleCloseFloatingSidebar(150);
    }
  });

  // ① ResizeObserver + 滚动监听自动校准滑动指示器
  navEl?.addEventListener("scroll", () => syncNavIndicator(true), { passive: true });
  if (typeof ResizeObserver === "function" && navEl) {
    const ro = new ResizeObserver(() => syncNavIndicator(true));
    ro.observe(navEl);
  }

  // ⑤ 右缘拖拽调整宽度（Pointer Capture + 双击恢复默认 208px）
  if (resizerEl) {
    resizerEl.addEventListener("dblclick", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      document.documentElement.style.setProperty("--sidebar-w", `${SIDEBAR_DEFAULT_W}px`);
      try { localStorage.setItem("agcSidebarWidth", String(SIDEBAR_DEFAULT_W)); } catch (_e) {}
      syncNavIndicator(true);
      window.dispatchEvent(new Event("resize"));
      redrawActiveCharts();
    });

    resizerEl.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0 || isSidebarRail()) return;
      ev.preventDefault();
      ev.stopPropagation();
      resizerEl.setPointerCapture(ev.pointerId);
      resizerEl.classList.add("is-dragging");
      document.body.classList.add("is-resizing-col");
      const startX = ev.clientX;
      const startW = getSidebarCurrentWidth();

      const onMove = (mEv) => {
        const nextW = Math.max(SIDEBAR_MIN_W, Math.min(SIDEBAR_MAX_W, Math.round(startW + (mEv.clientX - startX))));
        document.documentElement.style.setProperty("--sidebar-w", `${nextW}px`);
      };
      const onEnd = () => {
        resizerEl.removeEventListener("pointermove", onMove);
        resizerEl.removeEventListener("pointerup", onEnd);
        resizerEl.removeEventListener("pointercancel", onEnd);
        resizerEl.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-col");
        const finalW = getSidebarCurrentWidth();
        try { localStorage.setItem("agcSidebarWidth", String(finalW)); } catch (_e) {}
        syncNavIndicator(true);
        window.dispatchEvent(new Event("resize"));
        redrawActiveCharts();
      };
      resizerEl.addEventListener("pointermove", onMove);
      resizerEl.addEventListener("pointerup", onEnd);
      resizerEl.addEventListener("pointercancel", onEnd);
    });
  }

  // ⑥ 组内拖拽排序（显式握把或 5px 防误触阈值 + 插入指示线 + Alt+↑/↓ 键盘微调）
  const clearDropHints = () => {
    document.querySelectorAll(".nav-item-btn.drop-before, .nav-item-btn.drop-after").forEach((el) => {
      el.classList.remove("drop-before", "drop-after");
    });
  };

  document.querySelectorAll(".nav-item-btn[data-nav-page]").forEach((itemBtn) => {
    // 键盘 Alt + ↑ / ↓ 微调排序
    itemBtn.addEventListener("keydown", (ev) => {
      if (!ev.altKey || (ev.key !== "ArrowUp" && ev.key !== "ArrowDown")) return;
      const box = itemBtn.parentElement;
      if (!box) return;
      ev.preventDefault();
      if (ev.key === "ArrowUp" && itemBtn.previousElementSibling) {
        box.insertBefore(itemBtn, itemBtn.previousElementSibling);
      } else if (ev.key === "ArrowDown" && itemBtn.nextElementSibling) {
        box.insertBefore(itemBtn.nextElementSibling, itemBtn);
      } else {
        return;
      }
      itemBtn.focus();
      persistSidebarOrder();
      syncNavIndicator(false);
    });

    // Pointer 拖拽排序（点击握把或按住移动超过 5px 启动）
    itemBtn.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0 || isSidebarRail()) return;
      const fromHandle = Boolean(ev.target.closest(".nav-drag-handle"));
      if (!fromHandle) return;
      ev.preventDefault();
      ev.stopPropagation();

      const box = itemBtn.closest(".acc-inner[data-sort-group]");
      if (!box) return;
      itemBtn.setPointerCapture(ev.pointerId);
      const startY = ev.clientY;
      let dragging = false;
      let dropTarget = null;
      let dropPos = "after";

      const onMove = (mEv) => {
        if (!dragging && Math.abs(mEv.clientY - startY) >= 4) {
          dragging = true;
          _navDragSuppressClick = true;
          itemBtn.classList.add("is-dragging");
        }
        if (!dragging) return;
        clearDropHints();
        dropTarget = null;
        const siblings = Array.from(box.querySelectorAll(".nav-item-btn[data-nav-page]")).filter((b) => b !== itemBtn);
        for (const sib of siblings) {
          const r = sib.getBoundingClientRect();
          if (mEv.clientY >= r.top - 4 && mEv.clientY <= r.bottom + 4) {
            dropTarget = sib;
            dropPos = mEv.clientY < r.top + r.height / 2 ? "before" : "after";
            sib.classList.add(dropPos === "before" ? "drop-before" : "drop-after");
            break;
          }
        }
      };

      const onEnd = () => {
        itemBtn.removeEventListener("pointermove", onMove);
        itemBtn.removeEventListener("pointerup", onEnd);
        itemBtn.removeEventListener("pointercancel", onEnd);
        itemBtn.classList.remove("is-dragging");
        clearDropHints();
        if (dragging && dropTarget && dropTarget.parentElement === box) {
          if (dropPos === "before") {
            box.insertBefore(itemBtn, dropTarget);
          } else {
            box.insertBefore(itemBtn, dropTarget.nextElementSibling);
          }
          persistSidebarOrder();
          requestAnimationFrame(() => syncNavIndicator(false));
        }
        if (dragging) {
          setTimeout(() => { _navDragSuppressClick = false; }, 60);
        }
      };

      itemBtn.addEventListener("pointermove", onMove);
      itemBtn.addEventListener("pointerup", onEnd);
      itemBtn.addEventListener("pointercancel", onEnd);
    });
  });

  requestAnimationFrame(() => syncNavIndicator(true));
}

function bindGlobalShellEvents() {
  bindSidebarAdvancedInteractions();

  // 顶栏左侧显隐切换按钮（悬浮/内嵌双模式通用）
  document.getElementById("topbarSidebarBtn")?.addEventListener("click", () => {
    const isOpen = document.documentElement.dataset.sidebarOpen === "true";
    setSidebarOpen(!isOpen, { manual: isOpen, persistEmbed: true });
  });

  // 左栏底部分段模式切换（悬浮 / 内嵌）
  document.querySelectorAll("#sidebarModeGroup button").forEach((btn) => {
    btn.addEventListener("click", () => {
      setSidebarMode(btn.dataset.setSidebarMode, true);
    });
  });

  // 导航切换（悬浮模式下选中后自动收起；内嵌模式下保持常驻）
  document.querySelectorAll(".page-nav button[data-nav-page]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (_navDragSuppressClick) return;
      switchPage(btn.dataset.navPage);
      if (getSidebarMode() === "float") {
        scheduleCloseFloatingSidebar(100);
      }
    });
  });

  // 左边缘感应与离开自动隐藏（动态适配拖拽调宽与图标轨浮出层）
  const sidebarEl = document.getElementById("appSidebar");
  const edgeTriggerEl = document.getElementById("sidebarEdgeTrigger");
  edgeTriggerEl?.addEventListener("mouseenter", () => {
    if (getSidebarMode() === "float") openFloatingSidebar();
  });
  edgeTriggerEl?.addEventListener("click", () => {
    setSidebarOpen(true, { persistEmbed: true });
  });
  sidebarEl?.addEventListener("mouseenter", () => {
    if (_sidebarHideTimer) {
      clearTimeout(_sidebarHideTimer);
      _sidebarHideTimer = null;
    }
  });
  sidebarEl?.addEventListener("mouseleave", (ev) => {
    if (getSidebarMode() !== "float") return;
    if (ev.clientX <= 4) return;
    if (ev.relatedTarget && ev.relatedTarget.closest?.("#sidebarFlyout")) return;
    scheduleCloseFloatingSidebar(160);
  });
  document.addEventListener("mousemove", (ev) => {
    if (getSidebarMode() !== "float") return;
    if (document.body.classList.contains("is-resizing-col")) return;
    const isOpen = document.documentElement.dataset.sidebarOpen === "true";
    if (!isOpen) {
      if (ev.clientX <= 14 && ev.clientY >= 40 && !document.querySelector("dialog[open]")) {
        openFloatingSidebar();
      }
    } else {
      const flyoutEl = document.getElementById("sidebarFlyout");
      if (flyoutEl && !flyoutEl.hidden && ev.target?.closest?.("#sidebarFlyout")) return;
      const limitX = getSidebarCurrentWidth() + 18;
      if (ev.clientX > limitX) {
        scheduleCloseFloatingSidebar(150);
      }
    }
  }, { passive: true });

  // 主页快捷按钮与底部三标签分页切换（决策摘要 / 变动指令 / 实时协同趋势）
  document.getElementById("ovGoAgcBtn")?.addEventListener("click", () => switchPage("agc-control"));
  document.querySelectorAll("#ovBottomTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.ovTab || "summary";
      document.querySelectorAll("#ovBottomTabs button").forEach((b) => {
        b.classList.toggle("is-active", b === btn);
      });
      const sumPane = document.getElementById("ovPaneSummary");
      const cmdPane = document.getElementById("ovPaneCommands");
      const trendPane = document.getElementById("ovPaneTrend");
      const trendTools = document.getElementById("ovTrendHeadTools");
      if (sumPane) sumPane.hidden = tab !== "summary";
      if (cmdPane) cmdPane.hidden = tab !== "commands";
      if (trendPane) trendPane.hidden = tab !== "trend";
      if (trendTools) trendTools.hidden = tab !== "trend";
      if (tab === "trend" && typeof renderOverviewMiniTrendChart === "function") {
        renderOverviewMiniTrendChart();
        requestAnimationFrame(() => renderOverviewMiniTrendChart());
      } else if (typeof renderOverviewPage === "function") {
        renderOverviewPage();
      }
    });
  });
  document.getElementById("ovQuickCalcBtn")?.addEventListener("click", async () => {
    try {
      const res = await apiPost("/api/agc/control", { action: "calculate_once" });
      AGCState.control = res.control;
      await Promise.all([refreshSnapshot(), refreshOverviewTrendData()]);
      showToast(`单次策略计算完成（周期 #${res.control.cycle}）`, "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("topbarAlertBadge")?.addEventListener("click", () => {
    const alertChk = document.getElementById("runtimeLogAlertOnly");
    if (alertChk) alertChk.checked = true;
    switchPage("history");
  });

  // 顶栏状态胶囊段点击直达 AGC 控制页
  document.querySelectorAll("[data-topbar-jump]").forEach((seg) => {
    seg.addEventListener("click", () => {
      const target = seg.dataset.topbarJump;
      if (target) switchPage(target);
    });
  });

  // 顶栏一键紧急停控（高危确认 -> 停自动 + 强制退开环）
  document.getElementById("topbarEmergencyStopBtn")?.addEventListener("click", async () => {
    const ok = await confirmDanger({
      title: t("topbar.estopConfirmTitle"),
      target: "AGC 自动控制 + 闭环四遥下发",
      message: t("topbar.estopConfirmMsg"),
      confirmText: t("topbar.estop")
    });
    if (!ok) return;
    try {
      const res = await apiPost("/api/agc/emergency-stop", { reason: "顶栏紧急停控按钮触发" });
      AGCState.control = res.control;
      await refreshSnapshot();
      if (AGCState.page === "agc-control") renderAgcControlPage();
      showToast("已执行紧急停控：自动控制已停止并退回开环", "warn");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  // 顶栏系统设置弹窗
  document.getElementById("openSystemSettingsBtn")?.addEventListener("click", async () => {
    try {
      await refreshRuntimeSettingsPage();
      document.getElementById("systemSettingsDialog")?.showModal();
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  // 侧栏手动立即收起按钮（悬浮/内嵌两种模式下均可一键隐藏）
  document.getElementById("appSidebarToggle")?.addEventListener("click", () => {
    closeFloatingSidebar(true);
  });

  // 顶栏三合一偏好菜单（语言 + 16套风格 + 系统参数）与全站通用收纳弹出层
  const initTheme = document.documentElement.dataset.theme || "celestial-aurora";
  const initLang = document.documentElement.dataset.lang || "zh-CN";
  syncThemePickerTrigger(initTheme);
  syncLangControls(initLang);
  renderThemePopover();

  document.querySelectorAll("[data-pop-trigger]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const targetId = btn.dataset.popTrigger;
      const panel = targetId ? document.getElementById(targetId) : null;
      if (!panel) return;
      const willOpen = panel.hidden;
      closeAllPopMenus(willOpen ? targetId : null);
      if (willOpen && targetId === "prefsPopover") {
        syncLangControls(document.documentElement.dataset.lang || "zh-CN");
        renderThemePopover();
      }
      panel.hidden = !willOpen;
    });
  });

  document.querySelectorAll(".pop-menu-panel").forEach((panel) => {
    panel.addEventListener("click", (ev) => {
      const closeTarget = ev.target.closest("[data-pop-close]");
      if (closeTarget && !closeTarget.disabled) {
        setTimeout(() => closeAllPopMenus(), 0);
      }
    });
  });

  document.addEventListener("click", (ev) => {
    if (ev.target.closest(".pop-menu-wrap")) return;
    closeAllPopMenus();
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closeAllPopMenus();
      hideSidebarFlyout(true);
    }
  });

  const themeSel = document.getElementById("themeSelector");
  if (themeSel) {
    themeSel.value = initTheme;
    themeSel.addEventListener("change", () => applyThemeChoice(themeSel.value, true));
  }

  document.querySelectorAll("#langSegmented button[data-set-lang]").forEach((btn) => {
    btn.addEventListener("click", () => applyLangChoice(btn.dataset.setLang));
  });

  const langSel = document.getElementById("langSelector");
  if (langSel) {
    langSel.value = initLang;
    langSel.addEventListener("change", () => applyLangChoice(langSel.value));
  }

  // 通用关闭弹窗按钮
  document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.closeDialog)?.close();
    });
  });

  let _resizeRafId = 0;
  window.addEventListener("resize", () => {
    if (_resizeRafId) return;
    _resizeRafId = requestAnimationFrame(() => {
      _resizeRafId = 0;
      redrawActiveCharts();
    });
  });

  window.addEventListener("hashchange", () => {
    const rawHash = (window.location.hash || "").replace(/^#/, "").trim();
    if (rawHash && VALID_NAV_PAGES.has(rawHash) && rawHash !== AGCState.page) {
      switchPage(rawHash, { syncHash: false });
    }
  });
}

let _wbExtraTickCounter = 0;
let _pollingBusy = false;
let _lastAgcTrendRevKey = "";

async function pollingTick() {
  if (document.hidden || _pollingBusy) return;
  _pollingBusy = true;
  try {
    await refreshSnapshot();
    if (AGCState.page === "wallboard") {
      _wbExtraTickCounter = (_wbExtraTickCounter + 1) % 3;
      if (_wbExtraTickCounter === 0) {
        await refreshWallboardExtraData();
      }
    } else if (AGCState.page === "overview") {
      _wbExtraTickCounter = (_wbExtraTickCounter + 1) % 3;
      if (_wbExtraTickCounter === 0) {
        await refreshOverviewTrendData();
      }
    } else if (AGCState.page === "agc-control") {
      await refreshAgcControlData();
      const agcSt = (AGCState.snapshot && AGCState.snapshot.agc_status) || {};
      const revKey = `${AGCState.control?.cycle || agcSt.cycle || 0}:${agcSt.strategy_revision || 0}`;
      if (AGCState.detailTab === "trend" && !AGCState.trendEndMs) {
        if (revKey !== _lastAgcTrendRevKey || !AGCState.trendData) {
          _lastAgcTrendRevKey = revKey;
          await refreshAgcTrendData();
        }
      }
    } else if (AGCState.page === "commands") {
      await refreshCommandsPage();
    } else if (AGCState.page === "device-config") {
      await refreshDeviceConfigsLiveOnly();
    }
  } finally {
    _pollingBusy = false;
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  applyI18n();
  initAllSplitters();
  bindGlobalShellEvents();
  bindDiagramInteractions();
  bindAgcControlEvents();
  bindDeviceConfigEvents();
  bindMonitorPageEvents();
  bindWallboardEvents();
  if (typeof bindAiAssistantEvents === "function") bindAiAssistantEvents();

  const urlParams = new URLSearchParams(window.location.search);
  const pathName = window.location.pathname;
  const autoImmersive = pathName === "/screen" || pathName === "/wallboard" || urlParams.get("screen") === "1";
  if (autoImmersive) {
    document.documentElement.dataset.wallboardImmersive = "true";
    syncWallboardShellControls();
  }

  const initHashPage = (window.location.hash || "").replace(/^#/, "").trim();
  const startPage = !autoImmersive && VALID_NAV_PAGES.has(initHashPage) ? initHashPage : "wallboard";

  await Promise.all([refreshSnapshot(true), refreshAgcControlData(), refreshWallboardExtraData(), refreshOverviewTrendData()]);
  renderWallboardPage();
  renderWallboardTrendChart();
  renderOverviewPage();
  renderOverviewMiniTrendChart();
  if (startPage !== "wallboard") {
    await switchPage(startPage, { syncHash: true });
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollingTick();
    }
  });

  const scheduleNext = () => {
    const baseSec = Math.max(0.8, Number(AGCState.runtimeSettings?.web?.frontend_refresh_seconds || 1.5));
    const sec = document.hidden ? Math.max(6.0, baseSec * 4) : baseSec;
    setTimeout(async () => {
      try { await pollingTick(); } catch (_e) {}
      scheduleNext();
    }, sec * 1000);
  };
  scheduleNext();
});
