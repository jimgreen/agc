// 全局状态、HTTP 工具、高危确认、分级提示与全主题自适应 Canvas 2D 图表引擎
const AGCState = {
  page: "wallboard",
  snapshot: null,
  modelData: null,
  control: null,
  commands: null,
  trendData: null,
  runtimeSettings: null,
  metricTab: "system",
  strategyTab: "all",
  detailTab: "trend",
  trendWindow: 60,
  trendEndMs: null,
  selectedSeries: new Set([
    "load_kw",
    "renewable_current_kw",
    "renewable_target_kw",
    "storage_current_kw",
    "storage_target_kw",
    "storage_soc",
    "diesel_current_kw",
    "diesel_target_kw"
  ]),
  hiddenSeries: new Set(),
  controlLogPage: 1,
  runtimeLogPage: 1,
  modelFilterBlock: "ALL",
  measFilterBlock: "ALL",
  selectedMeas: null,
  cmdFilterBlock: "ALL",
  cmdKind: "yt",
  selectedCmd: null,
  curveField: "load_kw",
  curveWindow: 60,
  curveEndMs: null,
  diagramLoaded: false,
  diagramScale: 1,
  diagramTx: 20,
  diagramTy: 20,
  diagramSelectedDev: null
};

async function apiGet(url) {
  const resp = await fetch(url, { headers: { Accept: "application/json" } });
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_e) {
    data = {};
  }
  if (!resp.ok) throw new Error(data.error || data.message || `HTTP ${resp.status}`);
  return data;
}

async function apiPost(url, body = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body)
  });
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_e) {
    data = {};
  }
  if (!resp.ok) throw new Error(data.error || data.message || `HTTP ${resp.status}`);
  return data;
}

function fmtNum(v, digits = 2, fallback = "--") {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return fallback;
  const n = Number(v);
  if (!Number.isFinite(n)) return fallback;
  return n.toFixed(digits);
}

function fmtRatioPct(v, digits = 1) {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "--";
  const num = Number(v);
  if (!Number.isFinite(num)) return "--";
  const pct = num > 1.05 ? num : num * 100;
  return `${pct.toFixed(digits)}%`;
}

function fmtPct(v, digits = 1) {
  return fmtRatioPct(v, digits);
}

function fmtSigned(v, digits = 2, unit = "", zeroTol = 0.005) {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "--";
  const n = Number(v);
  if (!Number.isFinite(n)) return "--";
  const clean = Math.abs(n) < zeroTol ? 0 : n;
  const sign = clean > zeroTol ? "+" : "";
  return `${sign}${clean.toFixed(digits)}${unit ? ` ${unit}` : ""}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function cmdStatusMeta(status) {
  const s = String(status || "idle").trim().toLowerCase();
  const map = {
    pending: { cls: "badge-warn is-pending", sym: "◷", key: "st.pending" },
    dispatched: { cls: "badge-ok", sym: "✓", key: "st.dispatched" },
    failed: { cls: "badge-danger", sym: "✕", key: "st.failed" },
    timeout: { cls: "badge-danger", sym: "◴", key: "st.timeout" },
    disabled: { cls: "badge-danger", sym: "⊘", key: "st.disabled" },
    unconfigured: { cls: "badge-danger", sym: "⊘", key: "st.unconfigured" },
    blocked: { cls: "badge-danger", sym: "⊘", key: "st.blocked" },
    superseded: { cls: "badge-neutral", sym: "↻", key: "st.superseded" },
    device_open: { cls: "badge-neutral", sym: "○", key: "st.device_open" },
    open_loop_only: { cls: "badge-info", sym: "◌", key: "st.open_loop_only" },
    preview: { cls: "badge-info", sym: "✦", key: "st.preview" },
    unchanged: { cls: "badge-neutral", sym: "—", key: "st.unchanged" },
    calculated: { cls: "badge-info", sym: "◈", key: "st.calculated" },
    idle: { cls: "badge-neutral", sym: "·", key: "st.idle" }
  };
  const hit = map[s];
  if (!hit) return { cls: "badge-neutral", label: status || "--" };
  return { cls: hit.cls, label: `${hit.sym} ${t(hit.key)}` };
}

function cmdOriginLabel(origin) {
  const o = String(origin || "").trim().toLowerCase();
  if (o === "automatic") return t("cmd.auto");
  if (o === "manual") return t("cmd.manual");
  return origin || "--";
}

function showToast(msg, level = "info") {
  const container = document.getElementById("toastContainer");
  if (!container) return;
  const item = document.createElement("div");
  item.className = `toast-item ${level}`;
  item.textContent = msg;
  container.appendChild(item);
  setTimeout(() => item.remove(), 4500);
}

function confirmDanger({ title, target, message, confirmText }) {
  return new Promise((resolve) => {
    const dlg = document.getElementById("dangerConfirmDialog");
    const titleEl = document.getElementById("dangerTitle");
    const targetEl = document.getElementById("dangerTarget");
    const msgEl = document.getElementById("dangerMessage");
    const cancelBtn = document.getElementById("dangerCancelBtn");
    const okBtn = document.getElementById("dangerOkBtn");

    titleEl.textContent = title || t("danger.badge");
    targetEl.textContent = target || "";
    targetEl.hidden = !target;
    msgEl.textContent = message || "";
    okBtn.textContent = confirmText || t("action.confirm");

    const cleanup = (res) => {
      okBtn.onclick = null;
      cancelBtn.onclick = null;
      dlg.oncancel = null;
      if (dlg.open) dlg.close();
      resolve(res);
    };
    okBtn.onclick = () => cleanup(true);
    cancelBtn.onclick = () => cleanup(false);
    dlg.oncancel = (ev) => {
      ev.preventDefault();
      cleanup(false);
    };
    dlg.showModal();
    cancelBtn.focus();
  });
}

function downloadCsv(filename, headers, rows) {
  const esc = (v) => {
    const s = String(v ?? "");
    return /[",\n]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
  };
  const lines = [headers.map(esc).join(","), ...rows.map((r) => r.map(esc).join(","))];
  const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}

// 统一轻量空态渲染辅助（保持真实空态不造数，仅提供精炼短词与一键快捷入口）
function renderEmptyTable(wrap, { text = "—", actionLabel = "", onAction = null } = {}) {
  if (!wrap) return;
  const actBtn = actionLabel && typeof onAction === "function"
    ? `<button type="button" class="btn btn-xs btn-empty-act" data-empty-act="1">${escapeHtml(actionLabel)}</button>`
    : "";
  wrap.innerHTML = `<table class="data-table"><tbody><tr><td class="empty-cell"><span class="empty-inline"><span class="empty-dot" aria-hidden="true"></span><span>${escapeHtml(text)}</span>${actBtn}</span></td></tr></tbody></table>`;
  if (actBtn) {
    wrap.querySelector("[data-empty-act]")?.addEventListener("click", onAction);
  }
}

function syncChartEmptyOverlay(canvas, emptyText, emptyAction) {
  const host = canvas && canvas.parentElement;
  if (!host) return;
  let ov = host.querySelector(".chart-empty-overlay");
  if (!emptyText && !emptyAction) {
    if (ov) ov.hidden = true;
    return;
  }
  if (!ov) {
    ov = document.createElement("div");
    ov.className = "chart-empty-overlay";
    host.appendChild(ov);
  }
  const actHtml = emptyAction && emptyAction.label && typeof emptyAction.onClick === "function"
    ? `<button type="button" class="btn btn-xs btn-empty-act" data-chart-empty-act="1">${escapeHtml(emptyAction.label)}</button>`
    : "";
  ov.innerHTML = `<span class="empty-inline"><span class="empty-dot" aria-hidden="true"></span><span>${escapeHtml(emptyText || "—")}</span>${actHtml}</span>`;
  ov.hidden = false;
  if (actHtml) {
    ov.querySelector("[data-chart-empty-act]")?.addEventListener("click", emptyAction.onClick);
  }
}

// =========================================================================
// 全主题自适应 Canvas 2D 多曲线/双轴折线图绘制引擎（严禁纯白描边糊字）
// =========================================================================
let _cachedPaletteKey = "";
let _cachedPaletteObj = null;

function chartThemePalette() {
  const dark = document.documentElement.dataset.colorScheme === "dark";
  const theme = document.documentElement.dataset.theme || "minimalist-light";
  const cacheKey = `${theme}::${dark ? "1" : "0"}`;
  if (_cachedPaletteKey === cacheKey && _cachedPaletteObj) {
    return _cachedPaletteObj;
  }
  const cs = getComputedStyle(document.documentElement);
  const accent = cs.getPropertyValue("--accent").trim() || (dark ? "#38BDF8" : "#2563EB");
  const ok = cs.getPropertyValue("--ok").trim() || (dark ? "#34D399" : "#0D9488");
  const warn = cs.getPropertyValue("--warn").trim() || (dark ? "#FBBF24" : "#D97706");
  const danger = cs.getPropertyValue("--danger").trim() || (dark ? "#FB7185" : "#DC2626");
  const surface = cs.getPropertyValue("--bg-surface").trim() || (dark ? "#111827" : "#FFFFFF");
  const darkLabelMap = {
    "celestial-aurora": "rgba(10, 20, 38, 0.90)",
    "sci-fi-cyan": "rgba(6, 15, 30, 0.92)",
    "sci-fi-purple": "rgba(16, 10, 32, 0.92)",
    "sci-fi-matrix": "rgba(6, 20, 13, 0.92)",
    "sci-fi-crimson": "rgba(24, 10, 16, 0.92)",
    "obsidian-amber": "rgba(24, 21, 17, 0.92)",
    "nord-slate": "rgba(33, 39, 52, 0.92)",
    "glassmorphism": "rgba(13, 21, 38, 0.92)"
  };
  const labelBg = dark
    ? (darkLabelMap[theme] || "rgba(15, 23, 42, 0.92)")
    : (theme === "warm-paper" ? "rgba(252, 249, 242, 0.94)" : "rgba(250, 253, 255, 0.93)");
  _cachedPaletteKey = cacheKey;
  _cachedPaletteObj = {
    dark,
    theme,
    bg: surface,
    accent,
    ok,
    warn,
    danger,
    grid: dark ? "rgba(255,255,255,0.08)" : "rgba(15,23,42,0.08)",
    axis: dark ? "rgba(255,255,255,0.20)" : "rgba(15,23,42,0.18)",
    text: cs.getPropertyValue("--text-secondary").trim() || (dark ? "#94A3B8" : "#64748B"),
    textPrimary: cs.getPropertyValue("--text-primary").trim() || (dark ? "#F8FAFC" : "#0F172A"),
    labelBg,
    labelBorder: cs.getPropertyValue("--border-color").trim() || (dark ? "rgba(255,255,255,0.15)" : "#CBD5E1"),
    crosshair: accent,
    colors: dark
      ? [accent, warn, ok, danger, "#A78BFA", "#22D3EE", "#FB923C", "#94A3B8"]
      : [accent, warn, ok, danger, "#7C3AED", "#0284C7", "#EA580C", "#64748B"]
  };
  return _cachedPaletteObj;
}

function drawRoundedRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function formatTrendAxisLabels(points, windowMinutes = 60) {
  const showDate = Number(windowMinutes || 60) >= 720;
  return (points || []).map((p) => {
    const raw = String(p.recorded_at || p.sample_timestamp || p.issued_at || "");
    if (showDate && raw.length >= 16 && raw.includes("T")) {
      return `${raw.slice(5, 10)} ${raw.slice(11, 16)}`;
    }
    return p.time_label || p.label || (raw.includes("T") ? raw.slice(11, 19) : raw.slice(-8));
  });
}

function drawLineChart(canvas, { labels = [], series = [], leftUnit = "kW", rightUnit = "%", emptyText = "—", emptyAction = null, disableHover = false }) {
  if (!canvas) return;
  const host = canvas.parentElement || canvas;
  const rect = host.getBoundingClientRect();
  const width = Math.max(260, Math.floor(rect.width || 600));
  const height = Math.max(120, Math.floor(rect.height || 220));
  const dpr = Math.min(window.devicePixelRatio || 1, 2);

  if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const pal = chartThemePalette();
  ctx.clearRect(0, 0, width, height);

  const hasRight = series.some((s) => s.axis === "right");
  const padL = 58;
  const padR = hasRight ? 54 : 18;
  const padT = 16;
  const padB = 28;
  const plotW = Math.max(40, width - padL - padR);
  const plotH = Math.max(40, height - padT - padB);

  const hasAnyFiniteValue = labels.length > 0 && series.some((s) =>
    Array.isArray(s.values) && s.values.some((v) => v !== null && v !== undefined && Number.isFinite(Number(v)))
  );
  if (!hasAnyFiniteValue) {
    canvas._chartRenderMeta = { labels: [], series: [], padL, padT, plotW, plotH, mapX: () => padL, mapY: () => padT, pal, leftUnit, rightUnit, emptyText, emptyAction };
    syncChartEmptyOverlay(canvas, emptyText || "—", emptyAction);
    return;
  }
  syncChartEmptyOverlay(canvas, "", null);

  function calcBounds(list) {
    let min = Infinity;
    let max = -Infinity;
    list.forEach((s) => {
      (s.values || []).forEach((v) => {
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          const n = Number(v);
          if (n < min) min = n;
          if (n > max) max = n;
        }
      });
    });
    if (!Number.isFinite(min)) return { min: 0, max: 100 };
    if (Math.abs(max - min) < 1e-6) return { min: min - 1, max: max + 1 };
    const margin = (max - min) * 0.1;
    return { min: min - margin, max: max + margin };
  }

  const leftSeries = series.filter((s) => s.axis !== "right");
  const rightSeries = series.filter((s) => s.axis === "right");
  const lBounds = leftSeries.length ? calcBounds(leftSeries) : { min: 0, max: 100 };
  const rBounds = rightSeries.length ? { min: 0, max: 100 } : null;

  // 水平虚线网格 + 坐标轴刻度
  ctx.font = "11.5px 'JetBrains Mono', Consolas, monospace";
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const ratio = i / ticks;
    const y = padT + plotH * (1 - ratio);
    ctx.save();
    ctx.strokeStyle = pal.grid;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + plotW, y);
    ctx.stroke();
    ctx.restore();

    const lv = lBounds.min + (lBounds.max - lBounds.min) * ratio;
    ctx.fillStyle = pal.text;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText(lv.toFixed(Math.abs(lv) >= 100 ? 0 : 1), padL - 6, y);

    if (hasRight && rBounds) {
      const rv = rBounds.min + (rBounds.max - rBounds.min) * ratio;
      ctx.textAlign = "left";
      ctx.fillText(`${rv.toFixed(0)}%`, padL + plotW + 6, y);
    }
  }

  // 坐标轴线与单位
  ctx.strokeStyle = pal.axis;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(padL, padT);
  ctx.lineTo(padL, padT + plotH);
  ctx.lineTo(padL + plotW, padT + plotH);
  ctx.stroke();

  ctx.fillStyle = pal.text;
  ctx.textAlign = "left";
  ctx.textBaseline = "top";
  ctx.fillText(leftUnit, 4, 2);
  if (hasRight) {
    ctx.textAlign = "right";
    ctx.fillText(rightUnit, width - 4, 2);
  }

  // X 轴时间刻度（首尾边界防溢出裁切）
  const xStep = Math.max(1, Math.floor(labels.length / 6));
  ctx.textBaseline = "top";
  for (let i = 0; i < labels.length; i += xStep) {
    const x = labels.length === 1 ? padL + plotW / 2 : padL + (i / (labels.length - 1)) * plotW;
    const lblText = String(labels[i] || "");
    const halfW = ctx.measureText(lblText).width / 2;
    if (x + halfW > width - 4) {
      ctx.textAlign = "right";
      ctx.fillText(lblText, width - 4, padT + plotH + 6);
    } else if (x - halfW < 4) {
      ctx.textAlign = "left";
      ctx.fillText(lblText, 4, padT + plotH + 6);
    } else {
      ctx.textAlign = "center";
      ctx.fillText(lblText, x, padT + plotH + 6);
    }
  }

  // 绘制曲线（单序列实线启用克制的 12% -> 0% 渐变面积填充）
  const mapX = (idx) => (labels.length === 1 ? padL + plotW / 2 : padL + (idx / (labels.length - 1)) * plotW);
  const mapY = (val, axis) => {
    const b = axis === "right" && rBounds ? rBounds : lBounds;
    const norm = (val - b.min) / (b.max - b.min || 1);
    return padT + plotH * (1 - norm);
  };
  const useSoftArea = series.length === 1 && !series[0].dashed && labels.length >= 2;

  series.forEach((s, sIdx) => {
    const color = s.color || pal.colors[sIdx % pal.colors.length];
    ctx.save();
    if (useSoftArea) {
      const ptsCoord = [];
      (s.values || []).forEach((v, i) => {
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          ptsCoord.push([mapX(i), mapY(Number(v), s.axis)]);
        }
      });
      if (ptsCoord.length >= 2) {
        const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
        grad.addColorStop(0, pal.dark ? "rgba(56, 189, 248, 0.14)" : "rgba(37, 99, 235, 0.11)");
        grad.addColorStop(1, "rgba(56, 189, 248, 0.0)");
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.moveTo(ptsCoord[0][0], padT + plotH);
        ptsCoord.forEach(([px, py]) => ctx.lineTo(px, py));
        ctx.lineTo(ptsCoord[ptsCoord.length - 1][0], padT + plotH);
        ctx.closePath();
        ctx.fill();
      }
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = s.dashed ? 1.5 : 2;
    if (s.dashed) ctx.setLineDash([5, 4]);
    ctx.beginPath();
    let started = false;
    (s.values || []).forEach((v, i) => {
      if (v === null || v === undefined || !Number.isFinite(Number(v))) {
        started = false;
        return;
      }
      const x = mapX(i);
      const y = mapY(Number(v), s.axis);
      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
    });
    ctx.stroke();
    // 点数较少时显式绘制圆点，避免仅 1 个周期点时折线不可见
    if (labels.length <= 2) {
      ctx.setLineDash([]);
      ctx.fillStyle = color;
      (s.values || []).forEach((v, i) => {
        if (v === null || v === undefined || !Number.isFinite(Number(v))) return;
        const x = mapX(i);
        const y = mapY(Number(v), s.axis);
        ctx.beginPath();
        ctx.arc(x, y, 4, 0, Math.PI * 2);
        ctx.fill();
      });
    }
    ctx.restore();
  });

  // 鼠标悬停十字准星与半透明圆角胶囊 Tooltip（按下标去抖避免每像素全图重绘）
  canvas._chartRenderMeta = { labels, series, padL, padT, plotW, plotH, mapX, mapY, pal, leftUnit, rightUnit, emptyText, emptyAction, disableHover };
  if (!canvas._resizeObserved && typeof ResizeObserver !== "undefined") {
    canvas._resizeObserved = true;
    let rafId = 0;
    const ro = new ResizeObserver(() => {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        const m = canvas._chartRenderMeta;
        if (m && host.clientWidth > 0 && host.clientHeight > 0) {
          drawLineChart(canvas, { labels: m.labels, series: m.series, leftUnit: m.leftUnit, rightUnit: m.rightUnit, emptyText: m.emptyText, emptyAction: m.emptyAction, disableHover: m.disableHover });
        }
      });
    });
    ro.observe(host);
  }
  if (!disableHover && !canvas._hoverBound) {
    canvas._hoverBound = true;
    canvas.addEventListener("mousemove", (ev) => {
      const meta = canvas._chartRenderMeta;
      if (!meta || meta.disableHover || !meta.labels.length) return;
      const r = canvas.getBoundingClientRect();
      const mx = ev.clientX - r.left;
      if (mx < meta.padL || mx > meta.padL + meta.plotW) {
        if (canvas._lastHoverIdx !== -1) {
          canvas._lastHoverIdx = -1;
          drawLineChart(canvas, { labels: meta.labels, series: meta.series, leftUnit: meta.leftUnit, rightUnit: meta.rightUnit, emptyText: meta.emptyText, emptyAction: meta.emptyAction, disableHover: meta.disableHover });
        }
        return;
      }
      const ratio = (mx - meta.padL) / (meta.plotW || 1);
      const idx = Math.max(0, Math.min(meta.labels.length - 1, Math.round(ratio * (meta.labels.length - 1))));
      if (canvas._lastHoverIdx === idx) return;
      canvas._lastHoverIdx = idx;
      drawLineChart(canvas, { labels: meta.labels, series: meta.series, leftUnit: meta.leftUnit, rightUnit: meta.rightUnit, emptyText: meta.emptyText, emptyAction: meta.emptyAction, disableHover: meta.disableHover });
      drawChartHover(canvas, idx);
    });
    canvas.addEventListener("mouseleave", () => {
      canvas._lastHoverIdx = -1;
      const meta = canvas._chartRenderMeta;
      if (meta && !meta.disableHover && meta.labels.length) {
        drawLineChart(canvas, { labels: meta.labels, series: meta.series, leftUnit: meta.leftUnit, rightUnit: meta.rightUnit, emptyText: meta.emptyText, emptyAction: meta.emptyAction, disableHover: meta.disableHover });
      }
    });
  }
}

/**
 * 按画布实际字体宽度裁剪文本，仅在超出可用宽度时于末尾附加省略号。
 */
function truncateCanvasText(ctx, text, maxW) {
  const str = String(text ?? "");
  if (!str || maxW <= 0) return "";
  if (ctx.measureText(str).width <= maxW) return str;
  const ellipsis = "…";
  const ellW = ctx.measureText(ellipsis).width;
  if (ellW > maxW) return "";
  let lo = 0;
  let hi = str.length;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (ctx.measureText(str.slice(0, mid)).width + ellW <= maxW) {
      lo = mid;
    } else {
      hi = mid - 1;
    }
  }
  return lo > 0 ? `${str.slice(0, lo)}${ellipsis}` : ellipsis;
}

function drawChartHover(canvas, idx) {
  const meta = canvas._chartRenderMeta;
  if (!meta) return;
  const ctx = canvas.getContext("2d");
  const { labels, series, padL, padT, plotW, plotH, mapX, mapY, pal } = meta;
  const x = mapX(idx);

  ctx.save();
  ctx.strokeStyle = pal.crosshair;
  ctx.lineWidth = 1;
  ctx.setLineDash([4, 3]);
  ctx.beginPath();
  ctx.moveTo(x, padT);
  ctx.lineTo(x, padT + plotH);
  ctx.stroke();
  ctx.restore();

  const titleText = String(labels[idx] ?? "");
  const rows = [];
  series.forEach((s, i) => {
    const val = s.values[idx];
    if (val !== null && val !== undefined && Number.isFinite(Number(val))) {
      const color = s.color || pal.colors[i % pal.colors.length];
      const y = mapY(Number(val), s.axis);
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, 3.5, 0, Math.PI * 2);
      ctx.fill();
      rows.push({
        label: String(s.label ?? ""),
        val: `${Number(val).toFixed(2)} ${s.unit || ""}`.trim(),
        color,
      });
    }
  });

  ctx.save();
  ctx.font = "12px 'JetBrains Mono', Consolas, monospace";
  const titleW = ctx.measureText(titleText).width + 18;
  const measuredRows = rows.map((row) => {
    const labelW = ctx.measureText(row.label).width;
    const valW = ctx.measureText(row.val).width;
    // 左边距+色点占 20px，名称与数值安全间距 14px，右侧留白 9px
    const rowNaturalW = 20 + labelW + 14 + valW + 9;
    return { ...row, labelW, valW, rowNaturalW };
  });
  const naturalW = Math.ceil(Math.max(titleW, ...measuredRows.map((r) => r.rowNaturalW)));
  const maxBoxW = Math.max(140, Math.floor(plotW - 12));
  const boxW = Math.min(maxBoxW, Math.max(142, naturalW));
  const boxH = 16 + (1 + measuredRows.length) * 18;

  // 水平智能翻转并严格钳位在绘图区安全边界内
  const rawBx = x + 12 + boxW > padL + plotW - 4 ? x - boxW - 12 : x + 12;
  const minBx = padL + 4;
  const maxBx = Math.max(minBx, padL + plotW - boxW - 4);
  const bx = Math.max(minBx, Math.min(maxBx, rawBx));

  // 纵向防底部越界
  const minBy = padT + 4;
  const maxBy = Math.max(minBy, padT + plotH - boxH - 4);
  const by = Math.max(minBy, Math.min(maxBy, padT + 8));

  drawRoundedRect(ctx, bx, by, boxW, boxH, 9);
  ctx.fillStyle = pal.labelBg;
  ctx.fill();
  ctx.strokeStyle = pal.labelBorder;
  ctx.lineWidth = 1;
  ctx.stroke();

  ctx.textBaseline = "top";
  // 标题行
  ctx.fillStyle = pal.textPrimary;
  ctx.textAlign = "left";
  ctx.fillText(truncateCanvasText(ctx, titleText, boxW - 18), bx + 9, by + 8);

  // 数据行：右侧数值 100% 完整绘制，左侧名称仅超宽时省略
  measuredRows.forEach((row, i) => {
    const ly = by + 8 + (i + 1) * 18;
    ctx.fillStyle = row.color;
    ctx.fillRect(bx + 9, ly + 4, 6, 6);
    ctx.fillStyle = pal.textPrimary;
    ctx.textAlign = "right";
    ctx.fillText(row.val, bx + boxW - 9, ly);

    const availLabelW = boxW - 20 - 12 - row.valW - 10;
    ctx.fillStyle = pal.text;
    ctx.textAlign = "left";
    ctx.fillText(truncateCanvasText(ctx, row.label, availLabelW), bx + 20, ly);
  });
  ctx.restore();
}

// =========================================================================
// 通用可拖拽折叠分栏引擎（支持拖拽缩放、同组联动对齐、一键折叠/恢复、双击复原与本地持久化）
// =========================================================================
function initAllSplitters() {
  const splitters = document.querySelectorAll(".splitter[data-split-id]");
  const syncGroups = new Map();

  splitters.forEach((bar) => {
    if (bar._splitReady) return;
    bar._splitReady = true;

    const id = bar.dataset.splitId;
    const syncGroup = String(bar.dataset.syncGroup || "").trim();
    const axis = bar.dataset.axis === "y" ? "y" : "x";
    const targetSide = bar.dataset.target === "next" ? "next" : "prev";
    const collapseSide = bar.dataset.collapse === "next" ? "next" : "prev";
    const defaultRaw = String(bar.dataset.default || "260").trim();
    const minPx = Math.max(80, Number(bar.dataset.min || 140));
    const storageKey = syncGroup ? `agcSplitGroup:${syncGroup}` : `agcSplit:${id}`;

    const prevPane = bar.previousElementSibling;
    const nextPane = bar.nextElementSibling;
    const container = bar.parentElement;
    if (!prevPane || !nextPane || !container) return;

    const controlledPane = targetSide === "next" ? nextPane : prevPane;
    const flexPane = targetSide === "next" ? prevPane : nextPane;
    const collapsiblePane = collapseSide === "next" ? nextPane : prevPane;

    // 创建居中一键折叠/展开按钮
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "splitter-toggle";
    btn.setAttribute("aria-label", "折叠或展开分区");
    bar.appendChild(btn);

    let savedState = { size: defaultRaw, collapsed: false };
    try {
      const raw = localStorage.getItem(storageKey);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") {
          savedState = {
            size: parsed.size || defaultRaw,
            collapsed: Boolean(parsed.collapsed)
          };
        }
      }
    } catch (_e) {}

    function persist() {
      try {
        localStorage.setItem(storageKey, JSON.stringify(savedState));
      } catch (_e) {}
    }

    function updateToggleIcon() {
      const c = savedState.collapsed;
      if (axis === "x") {
        btn.textContent = collapseSide === "prev" ? (c ? "›" : "‹") : (c ? "‹" : "›");
      } else {
        btn.textContent = collapseSide === "prev" ? (c ? "⌄" : "⌃") : (c ? "⌃" : "⌄");
      }
      btn.title = c ? "展开分区" : "折叠分区";
      bar.classList.toggle("is-collapsed-host", c);
    }

    function applySize(sizeSpec) {
      const s = String(sizeSpec || defaultRaw).trim();
      if (s.endsWith("%")) {
        controlledPane.style.flex = `0 0 ${s}`;
      } else {
        const px = Math.max(minPx, parseFloat(s) || 240);
        controlledPane.style.flex = `0 0 ${Math.round(px)}px`;
      }
      flexPane.style.flex = "1 1 0";
    }

    function applyState(triggerRedraw = true) {
      if (savedState.collapsed) {
        collapsiblePane.classList.add("is-collapsed");
        const other = collapsiblePane === prevPane ? nextPane : prevPane;
        other.style.flex = "1 1 0";
      } else {
        collapsiblePane.classList.remove("is-collapsed");
        applySize(savedState.size);
      }
      updateToggleIcon();
      if (triggerRedraw && typeof redrawActiveCharts === "function") {
        requestAnimationFrame(() => redrawActiveCharts());
      }
    }

    const controller = {
      id,
      receiveSync(nextState) {
        savedState = {
          size: nextState.size || defaultRaw,
          collapsed: Boolean(nextState.collapsed)
        };
        applyState(false);
      }
    };

    if (syncGroup) {
      if (!syncGroups.has(syncGroup)) syncGroups.set(syncGroup, []);
      syncGroups.get(syncGroup).push(controller);
    }

    function broadcastSync() {
      if (!syncGroup) return;
      const peers = syncGroups.get(syncGroup) || [];
      peers.forEach((peer) => {
        if (peer !== controller) peer.receiveSync(savedState);
      });
    }

    // 按钮点击：一键折叠 / 恢复原尺寸
    btn.addEventListener("mousedown", (ev) => ev.stopPropagation());
    btn.addEventListener("dblclick", (ev) => ev.stopPropagation());
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      savedState.collapsed = !savedState.collapsed;
      persist();
      applyState(true);
      broadcastSync();
    });

    // 双击分割条：恢复默认尺寸并展开
    bar.addEventListener("dblclick", () => {
      savedState = { size: defaultRaw, collapsed: false };
      persist();
      applyState(true);
      broadcastSync();
    });

    // 鼠标拖拽实时缩放
    bar.addEventListener("mousedown", (ev) => {
      if (ev.target.closest(".splitter-toggle")) return;
      ev.preventDefault();
      if (savedState.collapsed) {
        savedState.collapsed = false;
        collapsiblePane.classList.remove("is-collapsed");
      }
      const rect = container.getBoundingClientRect();
      const total = axis === "x" ? rect.width : rect.height;
      const barSize = axis === "x" ? bar.offsetWidth : bar.offsetHeight;
      const maxPx = Math.max(minPx + 20, total - barSize - minPx);

      bar.classList.add("is-dragging");
      document.body.classList.add(axis === "x" ? "is-resizing-x" : "is-resizing-y");

      const onMove = (moveEv) => {
        const curPos = axis === "x" ? moveEv.clientX - rect.left : moveEv.clientY - rect.top;
        let nextPx = targetSide === "prev" ? curPos - barSize / 2 : total - curPos - barSize / 2;
        nextPx = Math.max(minPx, Math.min(maxPx, nextPx));
        savedState.size = `${Math.round(nextPx)}px`;
        applySize(savedState.size);
        broadcastSync();
      };

      const onUp = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
        bar.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-x", "is-resizing-y");
        updateToggleIcon();
        broadcastSync();
        persist();
        if (typeof redrawActiveCharts === "function") {
          requestAnimationFrame(() => redrawActiveCharts());
        }
      };

      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });

    applyState(false);
  });
}
