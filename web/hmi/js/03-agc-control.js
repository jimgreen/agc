// AGC 控制决策页核心模块：启停、单次计算、开环/闭环、控制参数、储能降额、统计指标、策略表、趋势曲线、控制日志

const TREND_SERIES_META = [
  { key: "load_kw", label: "总负荷", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "renewable_current_kw", label: "总新能源实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "renewable_target_kw", label: "总新能源目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "renewable_max_available_kw", label: "新能源最大可发", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "wind_current_kw", label: "总风电实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "wind_target_kw", label: "总风电目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "pv_current_kw", label: "总光伏实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "pv_target_kw", label: "总光伏目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "storage_current_kw", label: "总储能实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "storage_target_kw", label: "总储能目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "storage_soc", label: "总储能 SOC", group: "系统", scope: "system", axis: "right", unit: "%", isRatio: true },
  { key: "diesel_current_kw", label: "柴发实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "diesel_target_kw", label: "柴发目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "diesel_min_kw", label: "柴发下限", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "acdc_current_kw", label: "ACDC 变流实时", group: "系统", scope: "system", axis: "left", unit: "kW" },
  { key: "acdc_target_kw", label: "ACDC 变流目标", group: "系统", scope: "system", axis: "left", unit: "kW", dashed: true },
  { key: "ac_renewable_current_kw", label: "交流新能源实时", group: "交流", scope: "ac", axis: "left", unit: "kW" },
  { key: "ac_renewable_target_kw", label: "交流新能源目标", group: "交流", scope: "ac", axis: "left", unit: "kW", dashed: true },
  { key: "ac_storage_current_kw", label: "交流储能实时", group: "交流", scope: "ac", axis: "left", unit: "kW" },
  { key: "ac_storage_target_kw", label: "交流储能目标", group: "交流", scope: "ac", axis: "left", unit: "kW", dashed: true },
  { key: "ac_storage_soc", label: "交流储能 SOC", group: "交流", scope: "ac", axis: "right", unit: "%", isRatio: true },
  { key: "ac_load_kw", label: "交流负荷", group: "交流", scope: "ac", axis: "left", unit: "kW" },
  { key: "dc_renewable_current_kw", label: "直流新能源实时", group: "直流", scope: "dc", axis: "left", unit: "kW" },
  { key: "dc_renewable_target_kw", label: "直流新能源目标", group: "直流", scope: "dc", axis: "left", unit: "kW", dashed: true },
  { key: "dc_storage_current_kw", label: "直流储能实时", group: "直流", scope: "dc", axis: "left", unit: "kW" },
  { key: "dc_storage_target_kw", label: "直流储能目标", group: "直流", scope: "dc", axis: "left", unit: "kW", dashed: true },
  { key: "dc_storage_soc", label: "直流储能 SOC", group: "直流", scope: "dc", axis: "right", unit: "%", isRatio: true },
  { key: "dc_load_kw", label: "直流负荷", group: "直流", scope: "dc", axis: "left", unit: "kW" },
  { key: "electrolyzer_current_kw", label: "电制氢实时", group: "氢能", scope: "hydrogen", axis: "left", unit: "kW" },
  { key: "electrolyzer_target_kw", label: "电制氢目标", group: "氢能", scope: "hydrogen", axis: "left", unit: "kW", dashed: true },
  { key: "fuel_cell_current_kw", label: "燃料电池实时", group: "氢能", scope: "hydrogen", axis: "left", unit: "kW" },
  { key: "fuel_cell_target_kw", label: "燃料电池目标", group: "氢能", scope: "hydrogen", axis: "left", unit: "kW", dashed: true },
  { key: "hydrogen_pressure_mpa", label: "储氢罐压力", group: "氢能", scope: "hydrogen", axis: "left", unit: "MPa" },
  { key: "hydrogen_soc", label: "储氢罐 SOC", group: "氢能", scope: "hydrogen", axis: "right", unit: "%", isRatio: true }
];

function seriesColorByKey(seriesKey) {
  const pal = chartThemePalette();
  const idx = TREND_SERIES_META.findIndex((s) => s.key === seriesKey);
  return pal.colors[(idx >= 0 ? idx : 0) % pal.colors.length];
}

const STRATEGY_TAB_CATEGORY_MAP = {
  "all": null,
  "ac-wind": "交流风电",
  "dc-wind": "直流风电",
  "ac-pv": "交流光伏",
  "dc-pv": "直流光伏",
  "ac-grid-storage": "交流跟网储能",
  "dc-grid-storage": "直流跟网储能",
  "ac-balance-storage": "交流平衡储能",
  "dc-balance-storage": "直流平衡储能",
  "diesel": "柴油发电",
  "converter": "交直流变流器",
  "hydrogen": "氢"
};

const PARAM_FIELDS = [
  "interval_seconds",
  "command_valid_minutes",
  "step_coefficient",
  "storage_step_ratio",
  "diesel_step_ratio",
  "converter_ramp_step_ratio",
  "soc_min",
  "soc_max",
  "soc_deadband",
  "storage_soc_correction_step_scale",
  "grid_forming_storage_protection_ratio",
  "diesel_power_protection_ratio",
  "hydrogen_closed_loop_enabled",
  "hydrogen_pressure_deadband_ratio",
  "electrolyzer_power_min_ratio",
  "electrolyzer_power_max_ratio",
  "electrolyzer_power_step_ratio",
  "electrolyzer_storage_soc_start_minimum",
  "fuel_cell_power_min_ratio",
  "fuel_cell_power_max_ratio",
  "fuel_cell_power_step_ratio",
  "fuel_cell_storage_soc_limit",
  "optimization_renewable_curtailment_weight",
  "optimization_diesel_output_weight",
  "optimization_max_iterations",
  "optimization_balance_tolerance_kw",
  "optimization_bound_tolerance_kw",
  "optimization_ftol"
];

let agcPresetsCache = null;
let agcDefaultDeratingCache = null;
let agcReplayStrategy = null;
let agcReplayIslandDiag = null;
let agcReplayComparison = null;
let agcPreviewStrategy = null;
let agcPreviewIslandDiag = null;
let agcPreviewComparison = null;
let agcPendingPreviewParams = null;
let agcPendingPreviewPreset = null;
let agcScenarioCompareData = null;
let agcStrategySortField = "";
let agcStrategySortAsc = false;
let agcLastTargetMap = new Map();
let agcLatestLogsCache = [];
let _agcCycleReqSeq = 0;
let _agcTrendReqSeq = 0;
let _agcLogReqSeq = 0;
let _agcCompareReqSeq = 0;
let _agcLogDebounceTimer = null;

function activeAgcStrategy() {
  return agcPreviewStrategy || agcReplayStrategy || (AGCState.control && AGCState.control.latest) || null;
}

function activeAgcIslandDiag() {
  return agcPreviewIslandDiag || agcReplayIslandDiag || (AGCState.control && AGCState.control.island_diagnostics) || null;
}

function activeAgcEvaluation() {
  const strat = activeAgcStrategy();
  if (strat && strat.evaluation) return strat.evaluation;
  return (AGCState.control && AGCState.control.evaluation) || (AGCState.snapshot && AGCState.snapshot.evaluation) || null;
}

function activeAgcComparison() {
  if (agcPreviewStrategy) return agcPreviewComparison;
  if (agcReplayStrategy) return agcReplayComparison;
  return null;
}

function curtailReasonText(code) {
  const map = {
    none: t("agc.curtailNone"),
    soc_charge_derating: t("agc.curtailSocDerate"),
    diesel_min_guard: t("agc.curtailDgGuard"),
    high_soc_limit: t("agc.curtailHighSoc"),
    ramp_or_converter_limit: t("agc.curtailRamp")
  };
  return map[code] || t("agc.curtailRamp");
}

async function runAgcSandboxPreview(overrideSettings = null, preset = null) {
  try {
    const body = {};
    if (overrideSettings) {
      body.settings = overrideSettings;
      agcPendingPreviewParams = overrideSettings;
    }
    if (preset) {
      body.preset = preset;
      agcPendingPreviewPreset = preset;
    }
    const res = await apiPost("/api/agc/preview", body);
    if (!overrideSettings && res.applied_settings) {
      agcPendingPreviewParams = res.applied_settings;
      agcPendingPreviewPreset = res.applied_preset || "custom";
    }
    agcReplayStrategy = null;
    agcReplayIslandDiag = null;
    agcReplayComparison = null;
    agcPreviewStrategy = res.preview || null;
    agcPreviewIslandDiag = res.island_diagnostics || null;
    agcPreviewComparison = res.comparison || null;
    renderAgcControlPage(true);
    if (AGCState.detailTab === "eval") {
      refreshAgcScenarioCompare(agcPendingPreviewParams);
    }
    showToast(`✦ ${t("agc.preview")} · ${res.preview?.changed_count || 0}`, "info");
  } catch (err) {
    showToast(err.message, "danger");
  }
}

async function loadAgcStrategyCycle(cycleNo) {
  const seq = ++_agcCycleReqSeq;
  try {
    const res = await apiGet(`/api/agc/strategy?cycle=${encodeURIComponent(String(cycleNo))}`);
    if (seq !== _agcCycleReqSeq) return;
    if (!res || !res.strategy) {
      showToast(`#${cycleNo} ${t("empty.noMatch")}`, "warn");
      return;
    }
    agcPreviewStrategy = null;
    agcPreviewIslandDiag = null;
    agcPreviewComparison = null;
    const latestNo = Number(res.strategy.latest_cycle || (AGCState.control && AGCState.control.cycle) || 0);
    if (latestNo > 0 && Number(res.strategy.cycle) >= latestNo) {
      agcReplayStrategy = null;
      agcReplayIslandDiag = null;
      agcReplayComparison = null;
      if (AGCState.control) AGCState.control.latest = res.strategy;
    } else {
      agcReplayStrategy = res.strategy;
      agcReplayIslandDiag = res.island_diagnostics || null;
      agcReplayComparison = res.comparison || null;
    }
    renderAgcControlPage(true);
  } catch (err) {
    if (seq === _agcCycleReqSeq) showToast(err.message, "danger");
  }
}

function exitAgcStrategyReplay() {
  agcReplayStrategy = null;
  agcReplayIslandDiag = null;
  agcReplayComparison = null;
  agcPreviewStrategy = null;
  agcPreviewIslandDiag = null;
  agcPreviewComparison = null;
  agcPendingPreviewParams = null;
  agcPendingPreviewPreset = null;
  renderAgcControlPage(true);
}

async function jumpToAgcStrategyTab(tabKey) {
  if (tabKey && STRATEGY_TAB_CATEGORY_MAP[tabKey] !== undefined) {
    AGCState.strategyTab = tabKey;
    const catSel = document.getElementById("agcStrategyCatSelect");
    if (catSel) catSel.value = tabKey;
    document.querySelectorAll("#agcStrategyTabs button").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.strategyTab === tabKey);
    });
  }
  await switchPage("agc-control");
}

function renderAgcIslandBadge() {
  const badge = document.getElementById("agcIslandDiagBadge");
  if (!badge) return;
  const diag = activeAgcIslandDiag();
  if (!diag || diag.status === "idle") {
    badge.className = "badge badge-neutral";
    badge.textContent = "--";
    badge.title = "";
    return;
  }
  const clsMap = { ok: "badge-ok", warn: "badge-warn", danger: "badge-danger" };
  badge.className = `badge ${clsMap[diag.status] || "badge-neutral"}`;
  badge.textContent = diag.summary || "--";
  const detailLines = (diag.islands || []).map(
    (isl) => `${isl.id}: ${isl.status} | ${isl.device_count}台 | 残差 ${fmtNum(isl.max_balance_delta_kw, 2)} kW${isl.message ? ` (${isl.message})` : ""}`
  );
  if (diag.solve_ms) detailLines.push(`求解耗时 ${diag.solve_ms} ms`);
  badge.title = detailLines.join("\n");
}

function renderAgcEvalGradeBadge() {
  const badge = document.getElementById("agcEvalGradeBadge");
  const utilEl = document.getElementById("agcQuickUtil");
  const fuelEl = document.getElementById("agcQuickFuelSave");
  const ev = activeAgcEvaluation();
  if (!ev || !ev.ready) {
    if (badge) {
      badge.className = "badge badge-neutral mono is-clickable";
      badge.textContent = "--";
      badge.title = "";
    }
    if (utilEl) utilEl.textContent = "--";
    if (fuelEl) fuelEl.textContent = "--";
    return;
  }
  if (badge) {
    const clsMap = { ok: "badge-ok", warn: "badge-warn", danger: "badge-danger" };
    badge.className = `badge ${clsMap[ev.status] || "badge-info"} mono is-clickable`;
    badge.textContent = `${ev.grade} · ${fmtNum(ev.score, 1)}`;
    badge.title = `${t("agc.evalTitle")}: ${ev.grade} (${fmtNum(ev.score, 1)}/100) · ${t("agc.tabEval")}`;
  }
  if (utilEl) utilEl.textContent = fmtNum(ev.renewable?.tgt_utilization_pct, 1);
  if (fuelEl) fuelEl.textContent = fmtNum(ev.diesel_carbon?.fuel_saved_lph, 1);
}

function renderAgcCycleReplayNav() {
  const strat = activeAgcStrategy();
  const prevBtn = document.getElementById("agcCyclePrevBtn");
  const nextBtn = document.getElementById("agcCycleNextBtn");
  const tagEl = document.getElementById("agcCycleReplayTag");
  const latestBtn = document.getElementById("agcCycleLatestBtn");
  const banner = document.getElementById("agcModeBanner");
  const bannerTxt = document.getElementById("agcModeBannerText");
  const stripEl = document.getElementById("agcCompareDeltaStrip");
  const applyBtn = document.getElementById("agcApplyPreviewBtn");
  const tweakBtn = document.getElementById("agcTweakPreviewBtn");
  const isPreview = Boolean(agcPreviewStrategy);
  const isReplay = Boolean(agcReplayStrategy);
  const comp = activeAgcComparison();

  if (!strat) {
    if (tagEl) { tagEl.textContent = "#0"; tagEl.style.color = ""; }
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    if (latestBtn) latestBtn.hidden = true;
    if (banner) banner.hidden = true;
    return;
  }
  if (tagEl) {
    tagEl.textContent = isPreview ? `✦${t("st.preview")}` : (isReplay ? `↺#${strat.cycle}` : `#${strat.cycle}`);
    tagEl.style.color = isPreview || isReplay ? "var(--warn)" : "var(--accent)";
    tagEl.title = (strat.recorded_at || "").replace("T", " ");
  }
  if (prevBtn) prevBtn.disabled = !strat.prev_cycle;
  if (nextBtn) nextBtn.disabled = !strat.next_cycle;
  if (latestBtn) latestBtn.hidden = !(isReplay || isPreview);
  if (applyBtn) applyBtn.hidden = !isPreview;
  if (tweakBtn) tweakBtn.hidden = !isPreview;

  if (banner && bannerTxt) {
    if (isPreview || isReplay) {
      banner.hidden = false;
      banner.className = isPreview ? "mode-banner is-preview" : "mode-banner";
      bannerTxt.textContent = isPreview
        ? `✦ ${t("agc.preview")} (${strat.changed_count || 0})`
        : `↺ #${strat.cycle} (${(strat.recorded_at || "").replace("T", " ").slice(11, 19)})`;
      if (stripEl) {
        if (comp && comp.deltas) {
          const d = comp.deltas;
          const chip = (lbl, valTxt, good) => {
            const cls = good === null ? "" : (good ? "is-pos" : "is-neg");
            return `<span class="cmp-chip ${cls}">${escapeHtml(lbl)} <strong>${escapeHtml(valTxt)}</strong></span>`;
          };
          const uGood = Math.abs(d.utilization_pct) < 0.05 ? null : d.utilization_pct > 0;
          const cGood = Math.abs(d.curtail_kw) < 0.05 ? null : d.curtail_kw < 0;
          const dgGood = Math.abs(d.diesel_target_kw) < 0.05 ? null : d.diesel_target_kw < 0;
          const sGood = Math.abs(d.score) < 0.05 ? null : d.score > 0;
          stripEl.innerHTML = [
            `vs #${comp.baseline_cycle || 0}:`,
            chip(t("agc.evalScore"), fmtSigned(d.score, 1), sGood),
            chip(t("agc.evalUtil"), fmtSigned(d.utilization_pct, 1, "%"), uGood),
            chip(t("overview.curtail"), fmtSigned(d.curtail_kw, 1, "kW"), cGood),
            chip(t("cat.diesel"), fmtSigned(d.diesel_target_kw, 1, "kW"), dgGood)
          ].join(" ");
        } else {
          stripEl.innerHTML = "";
        }
      }
    } else {
      banner.hidden = true;
      if (stripEl) stripEl.innerHTML = "";
    }
  }
}

async function refreshAgcControlData() {
  const data = await apiGet("/api/agc/control");
  AGCState.control = data;
  renderAgcControlPage();
}

async function refreshAgcTrendData() {
  const seq = ++_agcTrendReqSeq;
  const qs = new URLSearchParams({
    window: String(AGCState.trendWindow),
    limit: "600"
  });
  if (AGCState.trendEndMs) qs.set("end_epoch_ms", String(AGCState.trendEndMs));
  const data = await apiGet(`/api/agc/trend?${qs.toString()}`);
  if (seq !== _agcTrendReqSeq) return;
  AGCState.trendData = data;
  renderAgcTrendChart();
}

async function refreshAgcControlLogs() {
  const seq = ++_agcLogReqSeq;
  const kw = document.getElementById("agcLogKeyword")?.value || "";
  const level = document.getElementById("agcLogLevel")?.value || "all";
  const pageSize = AGCState.runtimeSettings?.web?.runtime_log_page_size || 20;
  const qs = new URLSearchParams({
    page: String(AGCState.controlLogPage),
    page_size: String(pageSize),
    level,
    keyword: kw
  });
  const data = await apiGet(`/api/agc/logs?${qs.toString()}`);
  if (seq !== _agcLogReqSeq) return;
  agcLatestLogsCache = data.items || [];
  renderAgcControlLogTable(data);
}

async function refreshAgcScenarioCompare(customSettings = null) {
  const seq = ++_agcCompareReqSeq;
  try {
    const body = customSettings ? { settings: customSettings } : (agcPendingPreviewParams ? { settings: agcPendingPreviewParams } : {});
    const data = await apiPost("/api/agc/compare", body);
    if (seq !== _agcCompareReqSeq) return;
    agcScenarioCompareData = data;
    renderAgcEvalAndComparePane();
  } catch (err) {
    if (seq === _agcCompareReqSeq) showToast(err.message, "danger");
  }
}

function renderAgcControlPage(forceTableRebuild = false) {
  const c = AGCState.control;
  if (!c) return;

  const badge = document.getElementById("agcStateBadge");
  badge.className = `badge ${c.auto_enabled ? "badge-ok" : "badge-neutral"}`;
  badge.textContent = c.auto_enabled ? t("state.running") : t("state.stopped");

  const ackBadge = document.getElementById("agcPendingAckBadge");
  if (ackBadge) {
    const pendingCnt = Number(c.pending_ack_count || 0);
    ackBadge.hidden = pendingCnt <= 0;
    ackBadge.textContent = `◷ ${pendingCnt}`;
  }

  const toggleBtn = document.getElementById("agcAutoToggleBtn");
  const toggleLbl = document.getElementById("agcAutoToggleLabel");
  const toggleIco = document.getElementById("agcAutoToggleIco");
  if (toggleLbl) {
    toggleLbl.dataset.i18n = c.auto_enabled ? "agc.stopAuto" : "agc.startAuto";
    toggleLbl.textContent = c.auto_enabled ? t("agc.stopAuto") : t("agc.startAuto");
  } else if (toggleBtn) {
    toggleBtn.textContent = c.auto_enabled ? t("agc.stopAuto") : t("agc.startAuto");
  }
  if (toggleIco) {
    toggleIco.innerHTML = c.auto_enabled
      ? '<rect x="6" y="6" width="12" height="12" rx="2.5"/>'
      : '<polygon points="6 4 20 12 6 20 6 4"/>';
  }
  if (toggleBtn) {
    toggleBtn.className = `btn ${c.auto_enabled ? "btn-danger" : "btn-primary"}`;
  }

  document.querySelectorAll("#agcLoopModeGroup button").forEach((btn) => {
    const active = btn.dataset.loopMode === c.loop_mode;
    btn.classList.toggle("is-active", active);
  });

  const env = c.environment || {};
  document.getElementById("agcEnvWind").textContent = fmtNum(env.wind_speed, 2);
  document.getElementById("agcEnvSolar").textContent = fmtNum(env.solar_irradiance, 1);
  document.getElementById("agcLastCalc").textContent = (c.last_calculated_at || "--").replace("T", " ");
  const activeStrat = activeAgcStrategy();
  document.getElementById("agcStatusLine").textContent = (activeStrat && (agcPreviewStrategy || agcReplayStrategy) ? activeStrat.summary_text : c.status_text) || "--";

  renderAgcEvalGradeBadge();
  renderAgcIslandBadge();
  renderAgcCycleReplayNav();
  renderAgcMetricsTable();
  renderAgcStrategyTable(forceTableRebuild);
  if (AGCState.detailTab === "eval") {
    renderAgcEvalAndComparePane();
  }
}

function getMetricRowsForScope(tab, m) {
  const mk = (label, curVal, tgtVal, { curKey = "", tgtKey = "", isPct = false } = {}) => {
    const hasCur = curVal !== null && curVal !== undefined && !Number.isNaN(Number(curVal));
    const hasTgt = tgtVal !== null && tgtVal !== undefined && !Number.isNaN(Number(tgtVal));
    const deltaNum = (!isPct && hasCur && hasTgt) ? (Number(tgtVal) - Number(curVal)) : null;
    return {
      label,
      cur: isPct ? fmtRatioPct(curVal) : fmtNum(curVal, 2),
      tgt: hasTgt ? (isPct ? fmtRatioPct(tgtVal) : fmtNum(tgtVal, 2)) : "--",
      deltaNum,
      curKey,
      tgtKey
    };
  };

  if (tab === "ac") {
    return [
      mk(`${t("overview.renewable")} (kW)`, m.acRenewableCurrentKw, m.acRenewableTargetKw, { curKey: "ac_renewable_current_kw", tgtKey: "ac_renewable_target_kw" }),
      mk(`${t("lbl.maxAvail")} (kW)`, m.acRenewableMaxAvailableKw, null),
      mk(`${t("devcfg.grpWind")} (kW)`, m.acWindCurrentKw, m.acWindTargetKw),
      mk(`${t("devcfg.grpPv")} (kW)`, m.acPvCurrentKw, m.acPvTargetKw),
      mk(`${t("overview.storage")} (kW)`, m.acStorageCurrentKw, m.acStorageTargetKw, { curKey: "ac_storage_current_kw", tgtKey: "ac_storage_target_kw" }),
      mk("SOC (%)", m.acStorageSoc, null, { curKey: "ac_storage_soc", isPct: true }),
      mk(`${t("cat.acGridStorage")} (kW)`, m.acGridFollowingStorageCurrentKw, m.acGridFollowingStorageTargetKw),
      mk(`${t("cat.acBalStorage")} (kW)`, m.acGridFormingStorageCurrentKw, m.acGridFormingStorageTargetKw),
      mk(`${t("cat.diesel")} (kW)`, m.acDieselCurrentKw ?? m.dieselCurrentKw, m.acDieselTargetKw ?? m.dieselTargetKw, { curKey: "diesel_current_kw", tgtKey: "diesel_target_kw" }),
      mk(`${t("cat.diesel")} Min (kW)`, m.acDieselMinKw ?? m.dieselMinKw, null, { curKey: "diesel_min_kw" }),
      mk(`${t("overview.load")} (kW)`, m.acLoadKw, null, { curKey: "ac_load_kw" })
    ];
  }
  if (tab === "dc") {
    return [
      mk(`${t("overview.renewable")} (kW)`, m.dcRenewableCurrentKw, m.dcRenewableTargetKw, { curKey: "dc_renewable_current_kw", tgtKey: "dc_renewable_target_kw" }),
      mk(`${t("lbl.maxAvail")} (kW)`, m.dcRenewableMaxAvailableKw, null),
      mk(`${t("devcfg.grpWind")} (kW)`, m.dcWindCurrentKw, m.dcWindTargetKw),
      mk(`${t("devcfg.grpPv")} (kW)`, m.dcPvCurrentKw, m.dcPvTargetKw),
      mk(`${t("overview.storage")} (kW)`, m.dcStorageCurrentKw, m.dcStorageTargetKw, { curKey: "dc_storage_current_kw", tgtKey: "dc_storage_target_kw" }),
      mk("SOC (%)", m.dcStorageSoc, null, { curKey: "dc_storage_soc", isPct: true }),
      mk(`${t("cat.dcGridStorage")} (kW)`, m.dcGridFollowingStorageCurrentKw, m.dcGridFollowingStorageTargetKw),
      mk(`${t("cat.dcBalStorage")} (kW)`, m.dcGridFormingStorageCurrentKw, m.dcGridFormingStorageTargetKw),
      mk(`${t("overview.load")} (kW)`, m.dcLoadKw, null, { curKey: "dc_load_kw" })
    ];
  }
  if (tab === "hydrogen") {
    return [
      mk(`${t("cat.electrolyzer")} (kW)`, m.electrolyzerCurrentKw, m.electrolyzerTargetKw, { curKey: "electrolyzer_current_kw", tgtKey: "electrolyzer_target_kw" }),
      mk(`H₂ ↑ (Nm³/h)`, m.electrolyzerFlowCurrentNm3h, m.electrolyzerFlowTargetNm3h),
      mk(`${t("cat.fuelCell")} (kW)`, m.fuelCellCurrentKw, m.fuelCellTargetKw, { curKey: "fuel_cell_current_kw", tgtKey: "fuel_cell_target_kw" }),
      mk(`H₂ ↓ (Nm³/h)`, m.fuelCellFlowCurrentNm3h, m.fuelCellFlowTargetNm3h),
      mk(`${t("wb.guardH2")} (MPa)`, m.hydrogenStoragePressureMpa, null, { curKey: "hydrogen_pressure_mpa" }),
      mk(`${t("cat.hydroTank")} SOC (%)`, m.hydrogenStorageSoc, null, { curKey: "hydrogen_soc", isPct: true }),
      mk(`H₂ Net (Nm³/h)`, m.hydrogenStorageFlowNm3h, null)
    ];
  }
  const renCur = Number(m.acRenewableCurrentKw || 0) + Number(m.dcRenewableCurrentKw || 0);
  const renTgt = Number(m.acRenewableTargetKw || 0) + Number(m.dcRenewableTargetKw || 0);
  const renMax = Number(m.acRenewableMaxAvailableKw || 0) + Number(m.dcRenewableMaxAvailableKw || 0);
  const windCur = Number(m.acWindCurrentKw || 0) + Number(m.dcWindCurrentKw || 0);
  const windTgt = Number(m.acWindTargetKw || 0) + Number(m.dcWindTargetKw || 0);
  const pvCur = Number(m.acPvCurrentKw || 0) + Number(m.dcPvCurrentKw || 0);
  const pvTgt = Number(m.acPvTargetKw || 0) + Number(m.dcPvTargetKw || 0);
  const stCur = Number(m.acStorageCurrentKw || 0) + Number(m.dcStorageCurrentKw || 0);
  const stTgt = Number(m.acStorageTargetKw || 0) + Number(m.dcStorageTargetKw || 0);
  return [
    mk(`${t("overview.load")} (kW)`, m.loadKw, null, { curKey: "load_kw" }),
    mk(`${t("overview.renewable")} (kW)`, renCur, renTgt, { curKey: "renewable_current_kw", tgtKey: "renewable_target_kw" }),
    mk(`${t("lbl.maxAvail")} (kW)`, renMax, null, { curKey: "renewable_max_available_kw" }),
    mk(`${t("devcfg.grpWind")} (kW)`, windCur, windTgt, { curKey: "wind_current_kw", tgtKey: "wind_target_kw" }),
    mk(`${t("devcfg.grpPv")} (kW)`, pvCur, pvTgt, { curKey: "pv_current_kw", tgtKey: "pv_target_kw" }),
    mk(`${t("overview.storage")} (kW)`, stCur, stTgt, { curKey: "storage_current_kw", tgtKey: "storage_target_kw" }),
    mk(`${t("overview.totalSoc")} (%)`, m.totalStorageSoc ?? m.storageSoc, null, { curKey: "storage_soc", isPct: true }),
    mk(`${t("cat.diesel")} (kW)`, m.totalDieselCurrentKw ?? m.dieselCurrentKw, m.totalDieselTargetKw ?? m.dieselTargetKw, { curKey: "diesel_current_kw", tgtKey: "diesel_target_kw" }),
    mk(`${t("cat.diesel")} Min (kW)`, m.totalDieselMinKw ?? m.dieselMinKw, null, { curKey: "diesel_min_kw" }),
    mk(`${t("cat.converter")} (kW)`, m.acdcCurrentKw, m.acdcTargetKw, { curKey: "acdc_current_kw", tgtKey: "acdc_target_kw" }),
    mk(`${t("overview.curtail")} (kW)`, m.curtailKw, null)
  ];
}

function updateMetricTabBadges() {
  const totalBadge = document.getElementById("agcSelectedSeriesBadge");
  if (totalBadge) totalBadge.textContent = String(AGCState.selectedSeries.size);
  ["system", "ac", "dc", "hydrogen"].forEach((sc) => {
    const el = document.querySelector(`[data-tab-count="${sc}"]`);
    if (!el) return;
    const rows = getMetricRowsForScope(sc, {});
    const keys = new Set();
    rows.forEach((r) => {
      if (r.curKey && AGCState.selectedSeries.has(r.curKey)) keys.add(r.curKey);
      if (r.tgtKey && AGCState.selectedSeries.has(r.tgtKey)) keys.add(r.tgtKey);
    });
    el.textContent = keys.size ? `(${keys.size})` : "";
  });
}

function renderAgcMetricsTable() {
  const wrap = document.getElementById("agcMetricTableWrap");
  if (!wrap) return;
  const strat = activeAgcStrategy();
  const m = (strat && strat.metrics) || {};
  const rows = getMetricRowsForScope(AGCState.metricTab, m);
  updateMetricTabBadges();

  const renderMetricValCell = (valText, seriesKey, isDashed) => {
    if (!seriesKey) return `<span class="mono">${escapeHtml(valText)}</span>`;
    const isSelected = AGCState.selectedSeries.has(seriesKey);
    const isHidden = isSelected && AGCState.hiddenSeries.has(seriesKey);
    const color = seriesColorByKey(seriesKey);
    const stateCls = !isSelected ? "is-unselected" : (isHidden ? "is-hidden" : "is-visible");
    const tip = !isSelected
      ? "点击加入并显示该曲线"
      : (isHidden ? "已隐藏，点击重新显示该曲线" : "点击隐藏该曲线（不删除）");
    return `
      <span class="metric-val-cell">
        <span class="mono">${escapeHtml(valText)}</span>
        <button type="button" class="metric-swatch-btn ${stateCls}" data-toggle-series="${seriesKey}" title="${tip}" aria-label="${tip}">
          <span class="metric-line-swatch ${isDashed ? "is-dashed" : ""}" style="color:${color}"></span>
        </button>
      </span>`;
  };

  wrap.innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th class="col-check"></th>
          <th>${t("agc.metricsTitle")}</th>
          <th class="num">${t("lbl.current")}</th>
          <th class="num">${t("lbl.target")}</th>
          <th class="num">${t("lbl.delta")}</th>
        </tr>
      </thead>
      <tbody>
        ${rows.map((r) => {
          const rowKeys = [r.curKey, r.tgtKey].filter(Boolean);
          const anySelected = rowKeys.some((k) => AGCState.selectedSeries.has(k));
          const allSelected = rowKeys.length > 0 && rowKeys.every((k) => AGCState.selectedSeries.has(k));
          const checkCell = rowKeys.length
            ? `<input type="checkbox" data-row-keys="${rowKeys.join(",")}" ${allSelected ? "checked" : ""} />`
            : "";
          const hasDelta = r.deltaNum !== null && r.deltaNum !== undefined && Number.isFinite(r.deltaNum);
          const dAbs = hasDelta ? Math.abs(r.deltaNum) : 0;
          const dCls = hasDelta && dAbs >= 0.05 ? (r.deltaNum > 0 ? "val-pos" : "val-neg") : "muted";
          const dTxt = hasDelta ? fmtSigned(r.deltaNum, 2) : "—";
          return `
            <tr class="${anySelected ? "is-selected" : ""}">
              <td class="col-check">${checkCell}</td>
              <td>${escapeHtml(r.label)}</td>
              <td class="num">${renderMetricValCell(r.cur, r.curKey, false)}</td>
              <td class="num">${renderMetricValCell(r.tgt, r.tgtKey, true)}</td>
              <td class="num mono ${dCls}">${dTxt}</td>
            </tr>`;
        }).join("")}
      </tbody>
    </table>`;

  wrap.querySelectorAll("input[data-row-keys]").forEach((cb) => {
    const keys = (cb.dataset.rowKeys || "").split(",").filter(Boolean);
    const selectedCount = keys.filter((k) => AGCState.selectedSeries.has(k)).length;
    if (selectedCount > 0 && selectedCount < keys.length) {
      cb.indeterminate = true;
    }
    cb.addEventListener("change", () => {
      if (cb.checked) {
        keys.forEach((k) => {
          AGCState.selectedSeries.add(k);
          AGCState.hiddenSeries.delete(k);
        });
      } else {
        keys.forEach((k) => {
          AGCState.selectedSeries.delete(k);
          AGCState.hiddenSeries.delete(k);
        });
      }
      renderAgcMetricsTable();
      renderAgcTrendChart();
    });
  });

  wrap.querySelectorAll("button[data-toggle-series]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const k = btn.dataset.toggleSeries;
      if (!k) return;
      if (!AGCState.selectedSeries.has(k)) {
        AGCState.selectedSeries.add(k);
        AGCState.hiddenSeries.delete(k);
      } else if (AGCState.hiddenSeries.has(k)) {
        AGCState.hiddenSeries.delete(k);
      } else {
        AGCState.hiddenSeries.add(k);
      }
      renderAgcMetricsTable();
      renderAgcTrendChart();
    });
  });
}

function _renderEnvelopeTargetCell(r, flashCls) {
  const tgtTxt = fmtNum(r.target_kw, 2);
  const lo = r.env_min_kw !== null && r.env_min_kw !== undefined ? Number(r.env_min_kw) : 0;
  const hi = r.env_max_kw !== null && r.env_max_kw !== undefined ? Number(r.env_max_kw) : Number(r.available_kw);
  if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi - lo <= 0.01 || r.target_kw === null || r.target_kw === undefined) {
    return `<td class="num ${flashCls}">${tgtTxt}</td>`;
  }
  const span = hi - lo;
  const clamp01 = (x) => Math.max(0, Math.min(1, x));
  const curPos = clamp01(((Number(r.current_kw ?? lo)) - lo) / span) * 100;
  const tgtPos = clamp01((Number(r.target_kw) - lo) / span) * 100;
  const zeroPos = lo < -0.01 && hi > 0.01 ? clamp01((0 - lo) / span) * 100 : null;
  const barStart = zeroPos !== null ? Math.min(zeroPos, curPos) : 0;
  const barWidth = zeroPos !== null ? Math.abs(curPos - zeroPos) : curPos;
  const tip = `有效包络 [${fmtNum(lo, 1)}, ${fmtNum(hi, 1)}] kW`;
  return `
    <td class="num ${flashCls}" title="${tip}">
      <span class="env-bar-cell">
        <span class="env-bar-track" aria-hidden="true">
          ${zeroPos !== null ? `<span class="env-bar-zero" style="left:${zeroPos.toFixed(1)}%"></span>` : ""}
          <span class="env-bar-fill" style="left:${barStart.toFixed(1)}%;width:${Math.max(2, barWidth).toFixed(1)}%"></span>
          <span class="env-bar-tgt" style="left:calc(${tgtPos.toFixed(1)}% - 1px)"></span>
        </span>
        <span>${tgtTxt}</span>
      </span>
    </td>`;
}

function _renderSocMiniCell(socVal) {
  if (socVal === null || socVal === undefined || Number.isNaN(Number(socVal))) {
    return `<td class="num">--</td>`;
  }
  const n = Number(socVal);
  const pct = Math.max(0, Math.min(100, Math.abs(n) <= 1.5 ? n * 100 : n));
  const lvl = pct < 20 || pct > 90 ? "is-danger" : (pct < 28 || pct > 85 ? "is-warn" : "");
  return `
    <td class="num">
      <span class="soc-mini-wrap">
        <span class="soc-mini-bar" aria-hidden="true"><span class="soc-mini-fill ${lvl}" style="width:${pct.toFixed(0)}%"></span></span>
        <span>${pct.toFixed(1)}%</span>
      </span>
    </td>`;
}

function renderAgcStrategyTable(forceRebuild = false) {
  const wrap = document.getElementById("agcStrategyTableWrap");
  if (!wrap) return;
  // 防焦点打断：用户正点开行内下拉框切换控制状态时，跳过定时轮询重绘
  if (!forceRebuild && document.activeElement && wrap.contains(document.activeElement)) {
    return;
  }
  const strat = activeAgcStrategy();
  const isReadOnlyMode = Boolean(agcReplayStrategy || agcPreviewStrategy);
  const allRows = (strat && strat.command_rows) || [];
  const catMatch = STRATEGY_TAB_CATEGORY_MAP[AGCState.strategyTab];
  const changedOnly = document.getElementById("agcChangedOnlyCheck")?.checked;

  const filtered = allRows.filter((r) => {
    if (changedOnly && !r.changed) return false;
    if (!catMatch) return true;
    const cat = String(r.category || "");
    if (AGCState.strategyTab === "hydrogen") return cat.includes("氢") || cat.includes("燃");
    return cat === catMatch;
  });

  if (agcStrategySortField) {
    const fld = agcStrategySortField;
    const dir = agcStrategySortAsc ? 1 : -1;
    filtered.sort((a, b) => {
      const val = (x) => {
        if (fld === "abs_delta") return Math.abs(Number(x.delta_kw ?? 0));
        return Number(x[fld] ?? -1e9);
      };
      return (val(a) - val(b)) * dir;
    });
  }

  document.getElementById("agcStrategySummary").textContent = `${filtered.length} / ${allRows.length}`;
  if (!filtered.length) {
    if (!allRows.length) {
      renderEmptyTable(wrap, {
        text: t("empty.noStrategy"),
        actionLabel: `⚡ ${t("agc.calcOnce")}`,
        onAction: () => document.getElementById("agcCalcOnceBtn")?.click()
      });
    } else {
      renderEmptyTable(wrap, {
        text: changedOnly && AGCState.strategyTab === "all" ? t("empty.noChanged") : t("empty.noMatch"),
        actionLabel: t("empty.resetFilter"),
        onAction: () => {
          AGCState.strategyTab = "all";
          const cs = document.getElementById("agcStrategyCatSelect");
          if (cs) cs.value = "all";
          const chk = document.getElementById("agcChangedOnlyCheck");
          if (chk) chk.checked = false;
          renderAgcStrategyTable(true);
        }
      });
    }
    return;
  }
  const sortTh = (field, label) => {
    const active = agcStrategySortField === field;
    const arrow = active ? (agcStrategySortAsc ? "▲" : "▼") : "";
    return `<th class="num is-sortable ${active ? "is-sorted" : ""}" data-strat-sort="${field}">${label}${arrow ? `<span class="sort-arrow">${arrow}</span>` : ""}</th>`;
  };
  const comp = activeAgcComparison();
  const baseTargetMap = (comp && comp.baseline_targets) || null;
  const hasBaseCol = Boolean(baseTargetMap);
  const nextTargetMap = new Map();
  wrap.innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th>${t("col.category")}</th>
          <th>${t("col.device")}</th>
          <th style="width:96px;">${t("devcfg.ctrlState")}</th>
          <th>${t("topbar.mode")}</th>
          ${sortTh("current_kw", `${t("lbl.current")} (kW)`)}
          <th class="num">${t("lbl.maxAvail")} (kW)</th>
          ${hasBaseCol ? `<th class="num">${t("lbl.baseTarget")}</th>` : ""}
          ${sortTh("target_kw", `${t("lbl.target")} (kW)`)}
          ${hasBaseCol ? `<th class="num">${t("lbl.vsBase")}</th>` : ""}
          ${sortTh("abs_delta", "ΔP (kW)")}
          ${sortTh("soc", "SOC (%)")}
          <th>${t("wb.colAck")}</th>
          <th>${t("overview.decisionSummary")}</th>
        </tr>
      </thead>
      <tbody>
        ${filtered.map((r) => {
          const deltaCls = r.changed ? (Number(r.delta_kw) >= 0 ? "val-pos" : "val-neg") : "";
          const st = cmdStatusMeta(r.dispatch_status);
          const dcState = String(r.device_control_state || "closed").toLowerCase();
          const stCls = dcState === "track" ? "state-track" : (dcState === "open" ? "state-open" : "state-closed");
          const setType = r.set_type || (r.dev_type === "DCACConverter" ? "p_ac_set" : "p_set");
          const rowKey = `${r.dev_type}::${r.dev_name}::${setType}`;
          const prevTgt = agcLastTargetMap.get(rowKey);
          const curTgt = Number(r.target_kw ?? 0);
          nextTargetMap.set(rowKey, curTgt);
          const flashCls = prevTgt !== undefined && Math.abs(curTgt - prevTgt) > 0.05 ? "cell-flash" : "";
          const tagsHtml = Array.isArray(r.limit_tags) && r.limit_tags.length
            ? r.limit_tags.map((tg) => `<span class="limit-chip">⚡ ${escapeHtml(tg)}</span>`).join("")
            : "";
          let baseCellsBefore = "";
          let baseCellsAfter = "";
          if (hasBaseCol) {
            const bRec = baseTargetMap[rowKey];
            const bTgt = bRec && bRec.target_kw !== null && bRec.target_kw !== undefined ? Number(bRec.target_kw) : null;
            const vsDiff = (bTgt !== null && r.target_kw !== null && r.target_kw !== undefined) ? (Number(r.target_kw) - bTgt) : null;
            const vsCls = vsDiff !== null && Math.abs(vsDiff) >= 0.05 ? (vsDiff > 0 ? "val-pos" : "val-neg") : "muted";
            baseCellsBefore = `<td class="num muted">${bTgt !== null ? fmtNum(bTgt, 2) : "—"}</td>`;
            baseCellsAfter = `<td class="num mono ${vsCls}">${vsDiff !== null ? fmtSigned(vsDiff, 2) : "—"}</td>`;
          }
          return `
            <tr class="${r.changed ? "is-selected" : ""}">
              <td>${escapeHtml(r.category)}</td>
              <td>
                <button type="button" class="link-dev-btn" data-jump-dev-type="${escapeHtml(r.dev_type)}" data-jump-dev-name="${escapeHtml(r.dev_name)}" data-jump-set-type="${escapeHtml(setType)}">
                  ${escapeHtml(r.dev_name)}
                </button>
              </td>
              <td class="cell-edit">
                <select class="grid-control ${stCls}" data-inline-dev-type="${escapeHtml(r.dev_type)}" data-inline-dev-name="${escapeHtml(r.dev_name)}" data-inline-set-type="${escapeHtml(setType)}" ${isReadOnlyMode ? "disabled" : ""}>
                  <option value="closed" ${dcState === "closed" ? "selected" : ""}>◉ ${t("devcfg.stateClosed")}</option>
                  <option value="track" ${dcState === "track" ? "selected" : ""}>∿ ${t("devcfg.stateTrack")}</option>
                  <option value="open" ${dcState === "open" ? "selected" : ""}>○ ${t("devcfg.stateOpen")}</option>
                </select>
              </td>
              <td class="mono">${escapeHtml(r.control_mode || "--")}</td>
              <td class="num">${fmtNum(r.current_kw, 2)}</td>
              <td class="num">${fmtNum(r.available_kw, 2)}</td>
              ${baseCellsBefore}
              ${_renderEnvelopeTargetCell(r, flashCls)}
              ${baseCellsAfter}
              <td class="num ${deltaCls}">${r.delta_kw !== null && r.delta_kw !== undefined ? fmtSigned(r.delta_kw, 2) : "--"}</td>
              ${_renderSocMiniCell(r.soc)}
              <td><span class="badge ${st.cls}" title="${escapeHtml(r.dispatch_message || "")}">${escapeHtml(st.label)}</span></td>
              <td class="ellipsis" title="${escapeHtml(r.status_label)}">${tagsHtml}${escapeHtml(r.status_label)}</td>
            </tr>`;
        }).join("")}
      </tbody>
    </table>`;
  agcLastTargetMap = nextTargetMap;

  wrap.querySelectorAll("th[data-strat-sort]").forEach((th) => {
    th.addEventListener("click", () => {
      const f = th.dataset.stratSort;
      if (agcStrategySortField === f) {
        if (agcStrategySortAsc) agcStrategySortField = "";
        else agcStrategySortAsc = true;
      } else {
        agcStrategySortField = f;
        agcStrategySortAsc = false;
      }
      renderAgcStrategyTable(true);
    });
  });

  // 点击设备名称直达设备配置并定位展开其 96 点预设曲线
  wrap.querySelectorAll("button[data-jump-dev-name]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (typeof openDeviceConfigForTarget === "function") {
        openDeviceConfigForTarget(
          btn.dataset.jumpDevType,
          btn.dataset.jumpDevName,
          btn.dataset.jumpSetType
        );
      }
    });
  });

  // 策略表内原地快速切换单台设备控制状态（保留该设备已有的上下限/步长/死区，仅变更状态并立即落盘）
  wrap.querySelectorAll("select[data-inline-dev-name]").forEach((sel) => {
    sel.addEventListener("change", async () => {
      const dt = sel.dataset.inlineDevType;
      const dn = sel.dataset.inlineDevName;
      const st = sel.dataset.inlineSetType || "p_set";
      const nextState = sel.value;
      sel.disabled = true;
      try {
        // 先读取已有配置避免覆盖用户设过的上下限/步长/死区
        const cfgs = await apiGet("/api/device-configs");
        const existing = (cfgs.items || []).find(
          (it) => it.dev_type === dt && it.dev_name === dn && it.set_type === st
        );
        await apiPost("/api/device-configs", {
          items: [
            {
              dev_type: dt,
              dev_name: dn,
              set_type: st,
              control_state: nextState,
              p_min: existing ? existing.p_min : null,
              p_max: existing ? existing.p_max : null,
              control_step: existing ? existing.control_step : null,
              control_deadband: existing ? existing.control_deadband : 0,
              curve_interp: existing ? existing.curve_interp : "step"
            }
          ]
        });
        sel.classList.remove("state-closed", "state-track", "state-open");
        sel.classList.add(nextState === "track" ? "state-track" : (nextState === "open" ? "state-open" : "state-closed"));
        const liveRows = AGCState.control?.latest?.command_rows;
        if (Array.isArray(liveRows)) {
          const hitRow = liveRows.find((it) => it.dev_type === dt && it.dev_name === dn);
          if (hitRow) hitRow.device_control_state = nextState;
        }
        const stateLbl = devCfgControlStateMeta(nextState).label;
        showToast(`${dn} → ${stateLbl}`, "ok");
      } catch (err) {
        showToast(err.message, "danger");
      } finally {
        sel.disabled = false;
      }
    });
  });
}

function renderAgcTrendChart() {
  const canvas = document.getElementById("agcTrendCanvas");
  const legendEl = document.getElementById("agcTrendLegend");
  if (!canvas) return;
  const pts = (AGCState.trendData && AGCState.trendData.points) || [];
  const labels = formatTrendAxisLabels(pts, AGCState.trendWindow);

  const activeSeries = [];
  TREND_SERIES_META.forEach((meta) => {
    if (!AGCState.selectedSeries.has(meta.key)) return;
    const color = seriesColorByKey(meta.key);
    const values = pts.map((p) => {
      const v = p[meta.key];
      if (v === null || v === undefined) return null;
      return meta.isRatio && Number(v) <= 1.5 ? Number(v) * 100 : Number(v);
    });
    activeSeries.push({
      key: meta.key,
      label: meta.label,
      values,
      axis: meta.axis,
      unit: meta.unit,
      dashed: Boolean(meta.dashed),
      color
    });
  });

  if (legendEl) {
    legendEl.innerHTML = activeSeries
      .map((s) => {
        const isHidden = AGCState.hiddenSeries.has(s.key);
        const tip = isHidden ? "已隐藏，点击重新显示该曲线" : "点击隐藏该曲线（不删除）";
        return `<button type="button" class="legend-pill is-clickable ${isHidden ? "is-hidden" : ""}" data-legend-toggle="${s.key}" title="${tip}"><span class="metric-line-swatch ${s.dashed ? "is-dashed" : ""}" style="color:${s.color}"></span>${escapeHtml(s.label)}</button>`;
      })
      .join("");
    legendEl.querySelectorAll("[data-legend-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const k = btn.dataset.legendToggle;
        if (!k) return;
        if (AGCState.hiddenSeries.has(k)) AGCState.hiddenSeries.delete(k);
        else AGCState.hiddenSeries.add(k);
        renderAgcMetricsTable();
        renderAgcTrendChart();
      });
    });
  }

  const visibleSeries = activeSeries.filter((s) => !AGCState.hiddenSeries.has(s.key));
  const totalPts = Number(AGCState.trendData?.total || 0);
  let emptyText = t("empty.noTrend");
  let emptyAction = null;
  if (!activeSeries.length) {
    emptyText = t("empty.noMatch");
    emptyAction = {
      label: t("action.default"),
      onClick: () => document.getElementById("agcSeriesSelectDefault")?.click()
    };
  } else if (!visibleSeries.length) {
    emptyText = t("empty.noMatch");
    emptyAction = {
      label: t("action.selectAll"),
      onClick: () => {
        AGCState.hiddenSeries.clear();
        renderAgcMetricsTable();
        renderAgcTrendChart();
      }
    };
  } else if (!pts.length && totalPts > 0) {
    emptyText = t("empty.outOfWindow");
    emptyAction = {
      label: t("agc.latestCycle"),
      onClick: () => document.getElementById("agcTrendNowBtn")?.click()
    };
  } else if (!pts.length) {
    emptyText = t("empty.noTrend");
    emptyAction = {
      label: `⚡ ${t("agc.calcOnce")}`,
      onClick: () => document.getElementById("agcCalcOnceBtn")?.click()
    };
  }

  const onlyPressure = visibleSeries.length === 1 && visibleSeries[0].unit === "MPa";
  drawLineChart(canvas, {
    labels,
    series: visibleSeries,
    leftUnit: onlyPressure ? "MPa" : "kW",
    rightUnit: "%",
    emptyText,
    emptyAction
  });
}

function renderAgcEvalAndComparePane() {
  const evalBox = document.getElementById("agcEvalSummaryBox");
  const matWrap = document.getElementById("agcScenarioMatrixWrap");
  const spreadWrap = document.getElementById("agcDeviceSpreadWrap");
  const sampleTag = document.getElementById("agcCompareSampleTag");
  if (!evalBox || !matWrap || !spreadWrap) return;

  const ev = activeAgcEvaluation();
  if (!ev || !ev.ready) {
    renderEmptyTable(evalBox, {
      text: t("empty.noStrategy"),
      actionLabel: `⚡ ${t("agc.calcOnce")}`,
      onAction: () => document.getElementById("agcCalcOnceBtn")?.click()
    });
  } else {
    const r = ev.renewable || {};
    const dc = ev.diesel_carbon || {};
    const sf = ev.safety || {};
    const sl = ev.solver || {};
    const gradeCls = ev.status === "ok" ? "badge-ok" : (ev.status === "warn" ? "badge-warn" : "badge-danger");
    const h2PressTxt = sf.hydrogen_pressure_mpa !== null && sf.hydrogen_pressure_mpa !== undefined
      ? `${fmtNum(sf.hydrogen_pressure_mpa, 2)} [${fmtNum(sf.hydrogen_low_guard_mpa, 1)}~${fmtNum(sf.hydrogen_high_guard_mpa, 1)}] MPa`
      : "—";
    const utilGainCls = Number(r.utilization_gain_pct || 0) > 0.05 ? "val-pos" : (Number(r.utilization_gain_pct || 0) < -0.05 ? "val-neg" : "muted");
    const dgDeltaCls = Number(dc.diesel_delta_kw || 0) < -0.05 ? "val-pos" : (Number(dc.diesel_delta_kw || 0) > 0.05 ? "val-warn" : "muted");
    const balCls = Number(sl.max_balance_delta_kw || 0) <= 0.1 ? "val-pos" : (Number(sl.max_balance_delta_kw || 0) <= 0.5 ? "val-warn" : "val-neg");

    evalBox.innerHTML = `
      <div class="eval-head-strip">
        <span class="eval-title-lbl">${escapeHtml(t("agc.evalTitle"))}</span>
        <span class="badge ${gradeCls} mono">${escapeHtml(ev.grade)} · ${fmtNum(ev.score, 1)} / 100</span>
      </div>
      <table class="data-table eval-kv-table">
        <tbody>
          <tr>
            <td>${escapeHtml(t("agc.evalUtil"))}</td>
            <td class="num mono">
              <span>${fmtNum(r.cur_utilization_pct, 1)}% → <strong>${fmtNum(r.tgt_utilization_pct, 1)}%</strong></span>
              <span class="${utilGainCls}">(${fmtSigned(r.utilization_gain_pct, 1, "%")})</span>
            </td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalGreenShare"))}</td>
            <td class="num mono">${fmtNum(r.cur_green_share_pct, 1)}% → <strong>${fmtNum(r.tgt_green_share_pct, 1)}%</strong></td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalCurtail"))}</td>
            <td class="num mono">
              <strong class="${Number(r.curtail_kw || 0) > 0.5 ? "val-warn" : "val-pos"}">${fmtNum(r.curtail_kw, 2)} kW</strong>
              <span class="muted">· ${escapeHtml(curtailReasonText(r.curtail_reason))}</span>
            </td>
          </tr>
          <tr>
            <td>${escapeHtml(t("cat.diesel"))} / ${escapeHtml(t("agc.evalDgMargin"))}</td>
            <td class="num mono">
              <span>${fmtNum(dc.diesel_current_kw, 1)} → <strong>${fmtNum(dc.diesel_target_kw, 1)} kW</strong></span>
              <span class="${dgDeltaCls}">(${fmtSigned(dc.diesel_delta_kw, 1)})</span>
              <span class="muted">· +${fmtNum(dc.diesel_margin_kw, 1)}</span>
            </td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalFuelSave"))} / CO₂</td>
            <td class="num mono"><strong class="val-pos">${fmtNum(dc.fuel_saved_lph, 1)} L/h</strong> · ${fmtNum(dc.co2_avoided_kgph, 1)} kg/h</td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalSocBand"))} / ${escapeHtml(t("agc.evalDerate"))}</td>
            <td class="num mono">${sf.storage_soc_pct !== null && sf.storage_soc_pct !== undefined ? `${fmtNum(sf.storage_soc_pct, 1)}%` : "--"} [${fmtNum(sf.soc_min_pct, 0)}~${fmtNum(sf.soc_max_pct, 0)}%] · ${fmtNum(sf.charge_derating_pct, 0)}/${fmtNum(sf.discharge_derating_pct, 0)}%</td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalH2Guard"))}</td>
            <td class="num mono">${h2PressTxt}</td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalBalance"))} / ${escapeHtml(t("agc.evalActCount"))}</td>
            <td class="num mono"><strong class="${balCls}">${fmtNum(sl.max_balance_delta_kw, 3)} kW</strong> · ${sl.changed_device_count}/${sl.total_device_count} (${sl.deadband_hold_count} hold)</td>
          </tr>
          <tr>
            <td>${escapeHtml(t("agc.evalSolveMs"))}</td>
            <td class="num mono">${fmtNum(sl.total_ms, 1)} ms <span class="muted">(T:${fmtNum(sl.topology_ms, 1)} B:${fmtNum(sl.build_ms, 1)} S:${fmtNum(sl.solve_ms, 1)})</span></td>
          </tr>
        </tbody>
      </table>`;
  }

  const cmpData = agcScenarioCompareData;
  if (!cmpData || !Array.isArray(cmpData.scenarios) || !cmpData.scenarios.length) {
    renderEmptyTable(matWrap, {
      text: "—",
      actionLabel: t("agc.cmpRunBtn"),
      onAction: () => refreshAgcScenarioCompare()
    });
    spreadWrap.innerHTML = "";
    return;
  }

  if (sampleTag) {
    sampleTag.textContent = String(cmpData.sampled_at || "").replace("T", " ").slice(11, 19);
  }

  const scenNameMap = {
    current: t("agc.cmpScenCurrent"),
    standard: t("agc.cmpScenStandard"),
    aggressive_renewable: t("agc.cmpScenAggressive"),
    conservative_protection: t("agc.cmpScenConservative")
  };
  const scens = cmpData.scenarios;
  const bestScore = Math.max(...scens.map((s) => Number(s.evaluation?.score || 0)));

  matWrap.innerHTML = `
    <div class="eval-head-strip">
      <span class="eval-title-lbl">${escapeHtml(t("agc.cmpTitle"))}</span>
    </div>
    <table class="data-table">
      <thead>
        <tr>
          <th>${escapeHtml(t("agc.preset"))}</th>
          <th class="num">${escapeHtml(t("agc.evalScore"))}</th>
          <th class="num">${escapeHtml(t("overview.renewable"))} (kW)</th>
          <th class="num">${escapeHtml(t("agc.evalUtil"))}</th>
          <th class="num">${escapeHtml(t("overview.curtail"))}</th>
          <th class="num">${escapeHtml(t("cat.diesel"))} (kW)</th>
          <th class="num">${escapeHtml(t("overview.storage"))} (kW)</th>
          <th class="num">${escapeHtml(t("agc.evalFuelSave"))}</th>
          <th></th>
        </tr>
      </thead>
      <tbody>
        ${scens.map((sc) => {
          const sev = sc.evaluation || {};
          const sr = sev.renewable || {};
          const sdc = sev.diesel_carbon || {};
          const ssf = sev.safety || {};
          const isBest = Number(sev.score || 0) >= bestScore - 0.05;
          const isCur = sc.key === "current";
          const actBtn = isCur
            ? `<span class="badge badge-neutral">${escapeHtml(t("agc.cmpActiveTag"))}</span>`
            : `<button type="button" class="btn btn-xs btn-primary" data-adopt-preset="${escapeHtml(sc.preset)}">${escapeHtml(t("agc.cmpApplyPreset"))}</button>`;
          return `
            <tr class="${isBest ? "is-selected" : ""}">
              <td><strong>${escapeHtml(scenNameMap[sc.key] || sc.preset)}</strong></td>
              <td class="num mono"><strong>${escapeHtml(sev.grade || "--")} · ${fmtNum(sev.score, 1)}</strong></td>
              <td class="num">${fmtNum(sr.target_kw, 1)}</td>
              <td class="num">${fmtNum(sr.tgt_utilization_pct, 1)}%</td>
              <td class="num ${Number(sr.curtail_kw || 0) > 0.5 ? "val-warn" : ""}">${fmtNum(sr.curtail_kw, 1)}</td>
              <td class="num">${fmtNum(sdc.diesel_target_kw, 1)}</td>
              <td class="num">${fmtNum(ssf.storage_target_kw, 1)}</td>
              <td class="num val-pos">${fmtNum(sdc.fuel_saved_lph, 1)} L/h</td>
              <td class="num">${actBtn}</td>
            </tr>`;
        }).join("")}
      </tbody>
    </table>`;

  matWrap.querySelectorAll("button[data-adopt-preset]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const preset = btn.dataset.adoptPreset;
      if (!preset) return;
      btn.disabled = true;
      try {
        const res = await apiPost("/api/agc/control", { action: "apply_preset", preset });
        agcPreviewStrategy = null;
        agcPreviewComparison = null;
        agcPendingPreviewParams = null;
        AGCState.control = res.control;
        const calcRes = await apiPost("/api/agc/control", { action: "calculate_once" });
        AGCState.control = calcRes.control;
        renderAgcControlPage(true);
        await Promise.all([refreshAgcScenarioCompare(), refreshAgcTrendData(), refreshSnapshot()]);
        showToast(`✓ ${scenNameMap[preset] || preset} (#${calcRes.control.cycle})`, "ok");
      } catch (err) {
        showToast(err.message, "danger");
      } finally {
        btn.disabled = false;
      }
    });
  });

  const devRows = (cmpData.device_matrix || []).slice(0, 30);
  if (!devRows.length) {
    spreadWrap.innerHTML = "";
  } else {
    spreadWrap.innerHTML = `
      <div class="eval-head-strip">
        <span class="eval-title-lbl">${escapeHtml(t("agc.cmpDevDiffTitle"))}</span>
      </div>
      <table class="data-table">
        <thead>
          <tr>
            <th>${escapeHtml(t("col.device"))}</th>
            <th class="num">${escapeHtml(t("lbl.current"))}</th>
            <th class="num">${escapeHtml(scenNameMap.current)}</th>
            <th class="num">${escapeHtml(scenNameMap.standard)}</th>
            <th class="num">${escapeHtml(scenNameMap.aggressive_renewable)}</th>
            <th class="num">${escapeHtml(scenNameMap.conservative_protection)}</th>
            <th class="num">${escapeHtml(t("agc.cmpSpread"))}</th>
          </tr>
        </thead>
        <tbody>
          ${devRows.map((dr) => {
            const tgts = dr.targets || {};
            const sp = Number(dr.spread_kw || 0);
            return `
              <tr class="${sp >= 0.5 ? "is-selected" : ""}">
                <td>${escapeHtml(dr.dev_name)}</td>
                <td class="num muted">${fmtNum(dr.current_kw, 1)}</td>
                <td class="num">${fmtNum(tgts.current, 1)}</td>
                <td class="num">${fmtNum(tgts.standard, 1)}</td>
                <td class="num">${fmtNum(tgts.aggressive_renewable, 1)}</td>
                <td class="num">${fmtNum(tgts.conservative_protection, 1)}</td>
                <td class="num mono ${sp >= 0.5 ? "val-warn" : "muted"}">${fmtNum(sp, 1)}</td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;
  }
}

function renderAgcControlLogTable(data) {
  const wrap = document.getElementById("agcLogTableWrap");
  const pager = document.getElementById("agcLogPager");
  if (!wrap) return;
  const items = data.items || [];
  if (!items.length) {
    const kwEl = document.getElementById("agcLogKeyword");
    const lvEl = document.getElementById("agcLogLevel");
    const hasFilter = Boolean((kwEl && kwEl.value.trim()) || (lvEl && lvEl.value !== "all"));
    renderEmptyTable(wrap, {
      text: hasFilter ? t("empty.noMatch") : t("empty.noLogs"),
      actionLabel: hasFilter ? t("empty.resetFilter") : "",
      onAction: hasFilter ? () => {
        if (kwEl) kwEl.value = "";
        if (lvEl) lvEl.value = "all";
        AGCState.controlLogPage = 1;
        refreshAgcControlLogs();
      } : null
    });
  } else {
    wrap.innerHTML = `
      <table class="data-table">
        <thead><tr><th>时间</th><th>级别</th><th>主题</th><th>摘要</th></tr></thead>
        <tbody>
          ${items.map((it) => {
            const cls = it.level === "error" ? "badge-danger" : it.level === "warn" ? "badge-warn" : "badge-info";
            const cyc = Number(it.cycle || 0);
            const clickable = cyc > 0;
            return `
              <tr class="${clickable ? "is-clickable-row" : ""}" ${clickable ? `data-replay-cycle="${cyc}"` : ""} title="${escapeHtml(it.detail || it.summary)}">
                <td class="mono">${escapeHtml((it.logged_at || "").replace("T", " "))}</td>
                <td><span class="badge ${cls}">${escapeHtml(String(it.level || "info").toUpperCase())}</span></td>
                <td>${escapeHtml(it.subject)}</td>
                <td>${escapeHtml(it.summary)}</td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;
    wrap.querySelectorAll("tr[data-replay-cycle]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const cyc = Number(tr.dataset.replayCycle || 0);
        if (cyc > 0) loadAgcStrategyCycle(cyc);
      });
    });
  }
  if (pager) {
    pager.innerHTML = `
      <span>共 ${data.total} 条 · 第 ${data.page}/${data.pages} 页</span>
      <div class="inline-btn-group">
        <button type="button" class="btn btn-xs" id="agcLogPrev" ${data.page <= 1 ? "disabled" : ""}>上一页</button>
        <button type="button" class="btn btn-xs" id="agcLogNext" ${data.page >= data.pages ? "disabled" : ""}>下一页</button>
      </div>`;
    document.getElementById("agcLogPrev")?.addEventListener("click", () => {
      AGCState.controlLogPage = Math.max(1, AGCState.controlLogPage - 1);
      refreshAgcControlLogs();
    });
    document.getElementById("agcLogNext")?.addEventListener("click", () => {
      AGCState.controlLogPage = Math.min(data.pages, AGCState.controlLogPage + 1);
      refreshAgcControlLogs();
    });
  }
}

// =========================================================================
// 控制参数弹窗 & 储能 SOC 降额曲线弹窗
// =========================================================================
function fillAgcParamsForm(settingsObj, presetName) {
  const presetSel = document.getElementById("agcPresetSelect");
  if (presetSel) presetSel.value = presetName || "custom";
  PARAM_FIELDS.forEach((field) => {
    const el = document.getElementById(`p_${field}`);
    if (!el || settingsObj[field] === undefined) return;
    if (el.type === "checkbox") {
      el.checked = Boolean(settingsObj[field]);
    } else if (el.dataset.percent === "1") {
      el.value = (Number(settingsObj[field]) * 100).toFixed(2).replace(/\.?0+$/, "");
    } else {
      el.value = String(settingsObj[field]);
    }
  });
}

function collectAgcParamsForm() {
  const out = {};
  PARAM_FIELDS.forEach((field) => {
    const el = document.getElementById(`p_${field}`);
    if (!el) return;
    if (el.type === "checkbox") {
      out[field] = Boolean(el.checked);
    } else {
      const raw = String(el.value ?? "").trim();
      const num = Number(raw);
      if (raw === "" || !Number.isFinite(num)) {
        throw new Error(`${field}: ${t("devcfg.errInvalid")}`);
      }
      out[field] = el.dataset.percent === "1" ? num / 100.0 : num;
    }
  });
  return out;
}

function _bindDeratingBodyEvents(body, tbodyId) {
  const updateDelState = () => {
    const trs = body.querySelectorAll("tr");
    const disableDel = trs.length <= 2;
    trs.forEach((tr) => {
      const btn = tr.querySelector("[data-del-derate]");
      if (btn) btn.disabled = disableDel;
    });
  };
  body.querySelectorAll("input[type='number']").forEach((inp) => {
    inp.addEventListener("input", () => {
      const raw = inp.value.trim();
      const v = Number(raw);
      const bad = raw === "" || !Number.isFinite(v) || v < 0 || v > 100;
      inp.closest("td")?.classList.toggle("is-invalid", bad);
    });
  });
  body.querySelectorAll("[data-del-derate]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (body.querySelectorAll("tr").length <= 2) return;
      btn.closest("tr")?.remove();
      updateDelState();
    });
  });
  updateDelState();
}

function renderDeratingRows(tbodyId, curve) {
  const body = document.getElementById(tbodyId);
  if (!body) return;
  const pts = Array.isArray(curve) && curve.length ? curve : [{ soc: 0, power_ratio: 1 }, { soc: 1, power_ratio: 1 }];
  body.innerHTML = pts.map((pt, idx) => {
    const soc = Number(pt.soc ?? pt[0]) * 100;
    const ratio = Number(pt.power_ratio ?? pt[1]) * 100;
    return `
      <tr>
        <td class="cell-edit num"><input type="number" class="grid-control num" data-derate-soc="${idx}" min="0" max="100" step="any" value="${Number(soc.toFixed(1))}" /></td>
        <td class="cell-edit num"><input type="number" class="grid-control num" data-derate-ratio="${idx}" min="0" max="100" step="any" value="${Number(ratio.toFixed(1))}" /></td>
        <td class="cell-row-del"><button type="button" class="row-del-btn" data-del-derate="1" title="${escapeHtml(t("action.clear"))}">×</button></td>
      </tr>`;
  }).join("");
  _bindDeratingBodyEvents(body, tbodyId);
}

function collectDeratingRows(tbodyId) {
  const body = document.getElementById(tbodyId);
  if (!body) return [];
  const rows = [];
  let hasInvalid = false;
  body.querySelectorAll("tr").forEach((tr) => {
    const sInp = tr.querySelector("[data-derate-soc]");
    const rInp = tr.querySelector("[data-derate-ratio]");
    const sRaw = sInp ? sInp.value.trim() : "";
    const rRaw = rInp ? rInp.value.trim() : "";
    const socPct = Number(sRaw);
    const ratioPct = Number(rRaw);
    const badS = sRaw === "" || !Number.isFinite(socPct) || socPct < 0 || socPct > 100;
    const badR = rRaw === "" || !Number.isFinite(ratioPct) || ratioPct < 0 || ratioPct > 100;
    sInp?.closest("td")?.classList.toggle("is-invalid", badS);
    rInp?.closest("td")?.classList.toggle("is-invalid", badR);
    if (badS || badR) {
      hasInvalid = true;
      return;
    }
    rows.push({ soc: socPct / 100, power_ratio: ratioPct / 100 });
  });
  if (hasInvalid || rows.length < 2) {
    throw new Error(t("devcfg.errInvalid"));
  }
  rows.sort((a, b) => a.soc - b.soc);
  return rows;
}

function openDeratingDialog() {
  const s = (AGCState.control && AGCState.control.settings) || {};
  renderDeratingRows("chargeDeratingBody", s.storage_charge_derating_curve || []);
  renderDeratingRows("dischargeDeratingBody", s.storage_discharge_derating_curve || []);
  document.getElementById("deratingDialog")?.showModal();
}

function bindAgcControlEvents() {
  document.getElementById("agcCalcOnceBtn")?.addEventListener("click", async () => {
    try {
      const res = await apiPost("/api/agc/control", { action: "calculate_once" });
      exitAgcStrategyReplay();
      AGCState.control = res.control;
      renderAgcControlPage(true);
      const tasks = [refreshAgcTrendData(), refreshAgcControlLogs(), refreshSnapshot()];
      if (AGCState.detailTab === "eval") tasks.push(refreshAgcScenarioCompare());
      await Promise.all(tasks);
      showToast(`⚡ #${res.control.cycle}`, "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("agcPreviewBtn")?.addEventListener("click", () => {
    runAgcSandboxPreview();
  });

  document.getElementById("agcEvalGradeBadge")?.addEventListener("click", () => {
    const evalTabBtn = document.querySelector('#agcDetailTabs button[data-detail-tab="eval"]');
    evalTabBtn?.click();
  });

  document.getElementById("agcApplyPreviewBtn")?.addEventListener("click", async () => {
    if (!agcPendingPreviewParams) return;
    try {
      const preset = agcPendingPreviewPreset || "custom";
      const saved = await apiPost("/api/agc/control", {
        action: "save_settings",
        settings: agcPendingPreviewParams,
        preset
      });
      exitAgcStrategyReplay();
      AGCState.control = saved.control;
      const calc = await apiPost("/api/agc/control", { action: "calculate_once" });
      AGCState.control = calc.control;
      renderAgcControlPage(true);
      await Promise.all([refreshAgcTrendData(), refreshAgcControlLogs(), refreshSnapshot()]);
      showToast(`✓ #${calc.control.cycle}`, "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("agcTweakPreviewBtn")?.addEventListener("click", () => {
    document.getElementById("openAgcParamsBtn")?.click();
  });

  document.getElementById("agcCompareRefreshBtn")?.addEventListener("click", () => {
    refreshAgcScenarioCompare();
  });

  document.getElementById("agcExitSpecialModeBtn")?.addEventListener("click", exitAgcStrategyReplay);

  document.getElementById("agcAutoToggleBtn")?.addEventListener("click", async () => {
    const running = Boolean(AGCState.control && AGCState.control.auto_enabled);
    try {
      const res = await apiPost("/api/agc/control", { action: running ? "stop" : "start" });
      AGCState.control = res.control;
      renderAgcControlPage();
      await Promise.all([refreshAgcTrendData(), refreshAgcControlLogs(), refreshSnapshot()]);
      showToast(running ? "已停止实时自动控制" : "已启动实时自动控制", running ? "warn" : "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.querySelectorAll("#agcLoopModeGroup button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetMode = btn.dataset.loopMode;
      if (AGCState.control && AGCState.control.loop_mode === targetMode) return;
      if (targetMode === "closed") {
        const ok = await confirmDanger({
          title: "确认切换为闭环控制？",
          target: "AGC 闭环四遥下发",
          message: "切换至闭环控制后，AGC 计算产生的变动目标将自动通过 SCADA 四遥接口下发至现场/仿真设备。请确认参数与数据质量无误。",
          confirmText: "确认切至闭环"
        });
        if (!ok) return;
      }
      try {
        const res = await apiPost("/api/agc/control", { action: "set_mode", loop_mode: targetMode });
        AGCState.control = res.control;
        renderAgcControlPage();
        await refreshSnapshot();
        showToast(targetMode === "closed" ? "已切换至闭环控制" : "已切换至开环控制", targetMode === "closed" ? "warn" : "ok");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
  });

  document.querySelectorAll("#agcMetricTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#agcMetricTabs button").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      AGCState.metricTab = btn.dataset.metricTab;
      renderAgcMetricsTable();
    });
  });

  document.getElementById("agcStrategyCatSelect")?.addEventListener("change", (ev) => {
    AGCState.strategyTab = ev.target.value || "all";
    renderAgcStrategyTable();
  });

  document.querySelectorAll("#agcStrategyTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#agcStrategyTabs button").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      AGCState.strategyTab = btn.dataset.strategyTab;
      renderAgcStrategyTable();
    });
  });

  document.getElementById("agcChangedOnlyCheck")?.addEventListener("change", renderAgcStrategyTable);

  document.querySelectorAll("#agcDetailTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#agcDetailTabs button").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      AGCState.detailTab = btn.dataset.detailTab;
      const tab = AGCState.detailTab;
      document.getElementById("agcDetailPaneTrend").hidden = tab !== "trend";
      document.getElementById("agcTrendToolbar").hidden = tab !== "trend";
      const evalPane = document.getElementById("agcDetailPaneEval");
      const evalBar = document.getElementById("agcEvalToolbar");
      if (evalPane) evalPane.hidden = tab !== "eval";
      if (evalBar) evalBar.hidden = tab !== "eval";
      document.getElementById("agcDetailPaneLogs").hidden = tab !== "logs";
      document.getElementById("agcLogToolbar").hidden = tab !== "logs";
      if (tab === "trend") renderAgcTrendChart();
      else if (tab === "eval") {
        renderAgcEvalAndComparePane();
        refreshAgcScenarioCompare();
      } else refreshAgcControlLogs();
    });
  });

  // 趋势窗口与翻页
  document.getElementById("agcTrendWindow")?.addEventListener("change", (ev) => {
    AGCState.trendWindow = Number(ev.target.value) || 60;
    AGCState.trendEndMs = null;
    refreshAgcTrendData();
  });
  document.getElementById("agcTrendPrevBtn")?.addEventListener("click", () => {
    const td = AGCState.trendData;
    if (!td || !td.end_epoch_ms) return;
    AGCState.trendEndMs = td.end_epoch_ms - AGCState.trendWindow * 60 * 1000;
    refreshAgcTrendData();
  });
  document.getElementById("agcTrendNowBtn")?.addEventListener("click", () => {
    AGCState.trendEndMs = null;
    refreshAgcTrendData();
  });
  document.getElementById("agcTrendNextBtn")?.addEventListener("click", () => {
    const td = AGCState.trendData;
    if (!td || !td.end_epoch_ms) return;
    const next = td.end_epoch_ms + AGCState.trendWindow * 60 * 1000;
    AGCState.trendEndMs = td.max_epoch_ms && next >= td.max_epoch_ms ? null : next;
    refreshAgcTrendData();
  });

  // 统计指标表顶部曲线联动快捷按钮（默认 / 全选当前分组 / 清空）
  document.getElementById("agcSeriesSelectDefault")?.addEventListener("click", () => {
    AGCState.selectedSeries = new Set([
      "load_kw",
      "renewable_current_kw",
      "renewable_target_kw",
      "storage_current_kw",
      "storage_target_kw",
      "storage_soc",
      "diesel_current_kw",
      "diesel_target_kw"
    ]);
    AGCState.hiddenSeries.clear();
    renderAgcMetricsTable();
    renderAgcTrendChart();
  });
  document.getElementById("agcSeriesSelectAll")?.addEventListener("click", () => {
    const rows = getMetricRowsForScope(AGCState.metricTab, {});
    rows.forEach((r) => {
      if (r.curKey) {
        AGCState.selectedSeries.add(r.curKey);
        AGCState.hiddenSeries.delete(r.curKey);
      }
      if (r.tgtKey) {
        AGCState.selectedSeries.add(r.tgtKey);
        AGCState.hiddenSeries.delete(r.tgtKey);
      }
    });
    renderAgcMetricsTable();
    renderAgcTrendChart();
  });
  document.getElementById("agcSeriesClearAll")?.addEventListener("click", () => {
    AGCState.selectedSeries.clear();
    AGCState.hiddenSeries.clear();
    renderAgcMetricsTable();
    renderAgcTrendChart();
  });

  // 控制日志筛选（防抖）、全量筛选导出与清空
  document.getElementById("agcLogKeyword")?.addEventListener("input", () => {
    if (_agcLogDebounceTimer) clearTimeout(_agcLogDebounceTimer);
    _agcLogDebounceTimer = setTimeout(() => {
      AGCState.controlLogPage = 1;
      refreshAgcControlLogs();
    }, 220);
  });
  document.getElementById("agcLogLevel")?.addEventListener("change", () => {
    AGCState.controlLogPage = 1;
    refreshAgcControlLogs();
  });
  document.getElementById("agcLogExportCsvBtn")?.addEventListener("click", async () => {
    try {
      const kw = document.getElementById("agcLogKeyword")?.value || "";
      const level = document.getElementById("agcLogLevel")?.value || "all";
      const qs = new URLSearchParams({ page: "1", page_size: "1000", level, keyword: kw });
      const full = await apiGet(`/api/agc/logs?${qs.toString()}`);
      const rows = (full.items || agcLatestLogsCache).map((it) => [it.logged_at, it.level, it.event_type, it.cycle, it.subject, it.summary]);
      downloadCsv("agc_control_logs.csv", ["logged_at", "level", "event_type", "cycle", "subject", "summary"], rows);
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("agcLogClearBtn")?.addEventListener("click", async () => {
    const ok = await confirmDanger({
      title: "确认清空 AGC 控制决策日志？",
      target: "agc_control_logs",
      message: "清空后历史决策日志将不可恢复。",
      confirmText: "确认清空"
    });
    if (!ok) return;
    try {
      await apiPost("/api/agc/logs/clear");
      AGCState.controlLogPage = 1;
      await refreshAgcControlLogs();
      showToast("✓", "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  // 控制参数弹窗（若处于沙盒预演态，优先回填刚调好的待试参数以便继续微调）
  document.getElementById("openAgcParamsBtn")?.addEventListener("click", async () => {
    try {
      if (!agcPresetsCache) {
        const p = await apiGet("/api/agc/presets");
        agcPresetsCache = p.presets || {};
        agcDefaultDeratingCache = p.default_derating || null;
      }
      const sourceSettings = agcPendingPreviewParams || (AGCState.control && AGCState.control.settings) || {};
      const sourcePreset = agcPendingPreviewPreset || AGCState.control?.preset;
      fillAgcParamsForm(sourceSettings, sourcePreset);
      document.getElementById("agcParamsMessage").textContent = "";
      document.getElementById("agcParamsDialog")?.showModal();
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("agcPresetSelect")?.addEventListener("change", (ev) => {
    const name = ev.target.value;
    if (agcPresetsCache && agcPresetsCache[name]) {
      const merged = { ...(AGCState.control?.settings || {}), ...agcPresetsCache[name] };
      fillAgcParamsForm(merged, name);
    }
  });

  document.querySelectorAll("#agcParamTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#agcParamTabs button").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      const target = btn.dataset.paramTab;
      document.querySelectorAll("[data-param-pane]").forEach((p) => {
        p.hidden = p.dataset.paramPane !== target;
      });
    });
  });

  document.getElementById("previewAgcParamsBtn")?.addEventListener("click", async () => {
    try {
      const params = collectAgcParamsForm();
      const preset = document.getElementById("agcPresetSelect")?.value || "custom";
      document.getElementById("agcParamsDialog")?.close();
      await runAgcSandboxPreview(params, preset);
    } catch (err) {
      document.getElementById("agcParamsMessage").textContent = err.message;
    }
  });

  document.getElementById("saveAgcParamsBtn")?.addEventListener("click", async () => {
    try {
      const params = collectAgcParamsForm();
      const preset = document.getElementById("agcPresetSelect")?.value || "custom";
      const res = await apiPost("/api/agc/control", { action: "save_settings", settings: params, preset });
      exitAgcStrategyReplay();
      AGCState.control = res.control;
      document.getElementById("agcParamsDialog")?.close();
      renderAgcControlPage(true);
      if (AGCState.detailTab === "eval") refreshAgcScenarioCompare();
      showToast("✓ agc.db", "ok");
    } catch (err) {
      document.getElementById("agcParamsMessage").textContent = err.message;
    }
  });

  // 储能降额曲线弹窗
  document.getElementById("openDeratingQuickBtn")?.addEventListener("click", openDeratingDialog);
  document.getElementById("openDeratingFromParamsBtn")?.addEventListener("click", openDeratingDialog);
  document.querySelectorAll("[data-add-derate]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tbodyId = btn.dataset.addDerate;
      const body = document.getElementById(tbodyId);
      if (!body) return;
      const existing = [];
      body.querySelectorAll("tr").forEach((tr) => {
        const s = Number(tr.querySelector("[data-derate-soc]")?.value ?? 50);
        const r = Number(tr.querySelector("[data-derate-ratio]")?.value ?? 100);
        if (Number.isFinite(s) && Number.isFinite(r)) existing.push({ soc: s / 100, power_ratio: r / 100 });
      });
      existing.sort((a, b) => a.soc - b.soc);
      let nextSoc = 0.5;
      let nextRatio = 0.8;
      if (existing.length >= 2) {
        // 自动在跨度最大的相邻折点中间插入新折点
        let maxGap = -1;
        let insertIdx = existing.length - 1;
        for (let i = 0; i < existing.length - 1; i++) {
          const gap = existing[i + 1].soc - existing[i].soc;
          if (gap > maxGap) {
            maxGap = gap;
            insertIdx = i;
          }
        }
        nextSoc = (existing[insertIdx].soc + existing[insertIdx + 1].soc) / 2;
        nextRatio = (existing[insertIdx].power_ratio + existing[insertIdx + 1].power_ratio) / 2;
      }
      existing.push({ soc: Math.max(0, Math.min(1, nextSoc)), power_ratio: Math.max(0, Math.min(1, nextRatio)) });
      existing.sort((a, b) => a.soc - b.soc);
      renderDeratingRows(tbodyId, existing);
    });
  });

  document.getElementById("saveDeratingBtn")?.addEventListener("click", async () => {
    try {
      const charge = collectDeratingRows("chargeDeratingBody");
      const discharge = collectDeratingRows("dischargeDeratingBody");
      const res = await apiPost("/api/agc/control", {
        action: "save_settings",
        settings: {
          storage_charge_derating_curve: charge,
          storage_discharge_derating_curve: discharge
        },
        preset: "custom"
      });
      AGCState.control = res.control;
      document.getElementById("deratingDialog")?.close();
      showToast("储能 SOC 降额曲线已保存", "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  document.getElementById("resetDeratingBtn")?.addEventListener("click", async () => {
    const ok = await confirmDanger({
      title: "确认恢复默认储能降额曲线？",
      target: "storage_charge/discharge_derating_curve",
      message: "仅恢复充放电分段降额点为默认值，保留其余控制参数不变。"
    });
    if (!ok) return;
    try {
      if (!agcDefaultDeratingCache) {
        const p = await apiGet("/api/agc/presets");
        agcPresetsCache = p.presets || agcPresetsCache;
        agcDefaultDeratingCache = p.default_derating || {};
      }
      const defChg = agcDefaultDeratingCache?.storage_charge_derating_curve || [{ soc: 0, power_ratio: 1 }, { soc: 1, power_ratio: 1 }];
      const defDis = agcDefaultDeratingCache?.storage_discharge_derating_curve || [{ soc: 0, power_ratio: 1 }, { soc: 1, power_ratio: 1 }];
      const res = await apiPost("/api/agc/control", {
        action: "save_settings",
        settings: {
          storage_charge_derating_curve: defChg,
          storage_discharge_derating_curve: defDis
        },
        preset: AGCState.control?.preset || "custom"
      });
      AGCState.control = res.control;
      openDeratingDialog();
      showToast("✓", "ok");
    } catch (err) {
      showToast(err.message, "danger");
    }
  });

  // 历史周期翻页按钮
  document.getElementById("agcCyclePrevBtn")?.addEventListener("click", () => {
    const strat = activeAgcStrategy();
    if (strat && strat.prev_cycle) loadAgcStrategyCycle(strat.prev_cycle);
  });
  document.getElementById("agcCycleNextBtn")?.addEventListener("click", () => {
    const strat = activeAgcStrategy();
    if (strat && strat.next_cycle) loadAgcStrategyCycle(strat.next_cycle);
  });
  document.getElementById("agcCycleLatestBtn")?.addEventListener("click", exitAgcStrategyReplay);
}
