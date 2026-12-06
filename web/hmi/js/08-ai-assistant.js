// 秦岭微电网 AGC DeepSeek + Agent Harness 全功能 AI 助手窗口
// 能力：8 向自由缩放 / 全 16 套主画面主题跟随 / 左侧历史浏览筛选删除 / 独立结果页与分屏 / 排队与运行中热插入(Steer) / 50+人独立会话隔离

const AIAssistantState = {
  open: false,
  expanded: false,
  busy: false,
  activeTaskId: "",
  activeTab: "log", // "log" | "result" | "split"
  sessionId: (() => {
    try {
      const k = localStorage.getItem("agcAiSessionId");
      if (k) return k;
      const nid = `u_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
      localStorage.setItem("agcAiSessionId", nid);
      return nid;
    } catch (_e) {
      return `u_${Date.now().toString(36)}`;
    }
  })(),
  config: null,
  presets: [],
  history: [], // 后端持久化并按 session_id 隔离的历史任务数组（倒序：最新在前）
  selectedTaskId: "",
  resultShowSource: false,
  queue: [], // [{ id, text, createdAt }]
  queueCollapsed: false,
  sbOpen: (() => {
    try {
      const v = localStorage.getItem("agcAiSbOpen");
      return v === null ? true : v === "1";
    } catch (_e) {
      return true;
    }
  })(),
  sbMode: (() => {
    try {
      return localStorage.getItem("agcAiSbMode") === "floating" ? "floating" : "docked";
    } catch (_e) {
      return "docked";
    }
  })(),
  sbWidth: (() => {
    try {
      const w = parseInt(localStorage.getItem("agcAiSbW") || "224", 10);
      return Number.isFinite(w) && w >= 176 && w <= 360 ? w : 224;
    } catch (_e) {
      return 224;
    }
  })(),
  abortCtrl: null,
  activeTurn: null,
  hasMessages: false,
  ctxTargetTask: null,
  inputHistIndex: -1,
  inputHistDraft: "",
  inputHistSnap: []
};

const AI_PRESET_ICONS = {
  shield: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
  layers: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
  zap: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
  wind: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M9.59 4.59A2 2 0 1 1 11 8H2m10.59 11.41A2 2 0 1 0 14 16H2m15.73-8.27A2.5 2.5 0 1 1 19.5 12H2"/></svg>',
  activity: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>',
  sliders: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>'
};

// =========================================================================
// 1. 通用工具：复制、时间格式化、内嵌 HTML 提取、Markdown 渲染与主题桥接
// =========================================================================
async function aiCopyText(text, btnEl = null) {
  const str = String(text ?? "");
  if (!str) return false;
  let ok = false;
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(str);
      ok = true;
    }
  } catch (_e) {}
  if (!ok) {
    let ta = null;
    const onCopy = (event) => {
      if (event.clipboardData) {
        event.clipboardData.setData("text/plain", str);
        event.preventDefault();
        ok = true;
      }
    };
    try {
      const openDialogs = document.querySelectorAll("dialog[open]");
      const host = openDialogs.length ? openDialogs[openDialogs.length - 1] : document.body;
      ta = document.createElement("textarea");
      ta.value = str;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "0";
      ta.style.left = "-9999px";
      ta.style.opacity = "0";
      ta.style.pointerEvents = "none";
      host.appendChild(ta);
      ta.focus({ preventScroll: true });
      ta.select();
      ta.setSelectionRange(0, str.length);
      document.addEventListener("copy", onCopy);
      ok = document.execCommand("copy") || ok;
    } catch (_e) {
    } finally {
      document.removeEventListener("copy", onCopy);
      if (ta) ta.remove();
    }
  }
  if (ok && btnEl) {
    const old = btnEl.dataset.oldLabel || btnEl.textContent;
    btnEl.dataset.oldLabel = old;
    btnEl.textContent = `✓ ${t("ai.resCopied")}`;
    clearTimeout(btnEl._copyTmr);
    btnEl._copyTmr = setTimeout(() => {
      btnEl.textContent = btnEl.dataset.oldLabel || t("ai.resCopy");
    }, 1400);
  }
  return ok;
}

function aiFmtTime(ms) {
  if (!ms) return "—";
  const d = new Date(Number(ms));
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function aiStripBrief(str) {
  return String(str || "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/[#>*_`~|\-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function aiHighlightKw(text, kw) {
  const raw = String(text || "");
  if (!kw) return escapeHtml(raw);
  try {
    const re = new RegExp(`(${kw.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi");
    return raw
      .split(re)
      .map((part, idx) => (idx % 2 === 1 ? `<mark class="ai-sb-hl">${escapeHtml(part)}</mark>` : escapeHtml(part)))
      .join("");
  } catch (_e) {
    return escapeHtml(raw);
  }
}

function extractAiEmbeddedHtml(rawText) {
  const src = String(rawText || "").replace(/\r\n?/g, "\n");
  if (!src.includes("```")) return null;
  const re = /```(?:html|htm)?\s*\n([\s\S]*?)```/gi;
  let m;
  while ((m = re.exec(src)) !== null) {
    const body = (m[1] || "").trim();
    if (/(?:<!doctype\s+html|<html[\s>])/i.test(body) && /<\/html>/i.test(body)) {
      const titleM = body.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
      return {
        html: body,
        title: (titleM && titleM[1] ? titleM[1].trim() : "") || "HTML Report",
        filename: "agc-ai-report.html"
      };
    }
  }
  return null;
}

function buildAiHostThemePayload() {
  const cs = getComputedStyle(document.documentElement);
  const g = (k, fb = "") => (cs.getPropertyValue(k) || "").trim() || fb;
  const isLight = document.documentElement.dataset.colorScheme === "light";
  const theme = document.documentElement.dataset.theme || "celestial-aurora";
  const bgCanvas = g("--bg-canvas", isLight ? "#F5F8FC" : "#081020");
  const bgSurface = g("--bg-surface", isLight ? "#FFFFFF" : "#111827");
  const bgSubtle = g("--bg-subtle", isLight ? "#EEF3F9" : "#1E293B");
  const textPrimary = g("--text-primary", isLight ? "#0F172A" : "#F8FAFC");
  const textSecondary = g("--text-secondary", isLight ? "#475569" : "#94A3B8");
  const accent = g("--accent", "#38BDF8");
  const ok = g("--ok", "#34D399");
  const warn = g("--warn", "#FBBF24");
  const danger = g("--danger", "#FB7185");
  const borderCol = g("--border-color", isLight ? "#CBD5E1" : "rgba(255,255,255,0.12)");
  const cssText = `
    :root, html, html[data-theme] {
      color-scheme: ${isLight ? "light" : "dark"} !important;
      --bg-canvas: ${bgCanvas} !important;
      --bg-surface: ${bgSurface} !important;
      --bg-subtle: ${bgSubtle} !important;
      --text-primary: ${textPrimary} !important;
      --text-secondary: ${textSecondary} !important;
      --accent: ${accent} !important;
      --ok: ${ok} !important;
      --warn: ${warn} !important;
      --danger: ${danger} !important;
      --border-color: ${borderCol} !important;
    }
    html, body { background: ${bgCanvas} !important; color: ${textPrimary} !important; }
  `;
  return { type: "ql-theme-sync", theme, isLight, cssText };
}

function injectThemeIntoAiHtml(rawHtml) {
  const payload = buildAiHostThemePayload();
  const styleTag = `<style data-ql-host-theme="1">${payload.cssText}</style>`;
  const bridge = `<script>(function(){window.addEventListener("message",function(e){var d=e.data;if(!d||d.type!=="ql-theme-sync")return;document.documentElement.setAttribute("data-theme",d.theme);var st=document.querySelector('style[data-ql-host-theme]');if(!st){st=document.createElement("style");st.setAttribute("data-ql-host-theme","1");(document.head||document.documentElement).appendChild(st);}st.textContent=d.cssText;});})();</script>`;
  const s = String(rawHtml || "");
  return /<\/head>/i.test(s) ? s.replace(/<\/head>/i, `${styleTag}\n${bridge}\n</head>`) : `${styleTag}\n${bridge}\n${s}`;
}

function syncAiAssistantTheme() {
  const iframe = document.querySelector("#aiResultViewport iframe.ai-result-iframe");
  if (iframe && iframe.contentWindow) {
    try {
      iframe.contentWindow.postMessage(buildAiHostThemePayload(), "*");
    } catch (_e) {}
  }
}

function renderAiMarkdown(src) {
  const raw = String(src || "").replace(/\r\n/g, "\n");
  if (!raw.trim()) return "";

  const copyLbl = escapeHtml(t("ai.resCopy"));
  const codeBlocks = [];
  const text = raw.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_m, _lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(
      `<div class="ai-pre-wrap"><button type="button" class="ai-code-copy-btn">${copyLbl}</button><pre class="ai-code-block"><code>${escapeHtml(code.replace(/\n$/, ""))}</code></pre></div>`
    );
    return `\u0000CODEBLOCK_${idx}\u0000`;
  });

  const inlineFmt = (line) => {
    let s = escapeHtml(line);
    s = s.replace(/`([^`]+)`/g, '<code class="ai-inline-code">$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    return s;
  };

  const lines = text.split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (/^\u0000CODEBLOCK_(\d+)\u0000$/.test(trimmed)) {
      out.push(codeBlocks[Number(trimmed.match(/\d+/)[0])] || "");
      i += 1;
      continue;
    }
    if (!trimmed) { i += 1; continue; }
    if (/^[-*_]{3,}$/.test(trimmed)) { out.push("<hr/>"); i += 1; continue; }

    if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const parseRow = (ln) => ln.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
      const headers = parseRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().includes("|") && !lines[i].trim().startsWith("#")) {
        rows.push(parseRow(lines[i]));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${inlineFmt(h)}</th>`).join("");
      const tbHtml = rows.map((r) => `<tr>${headers.map((_h, idx) => `<td>${inlineFmt(r[idx] ?? "")}</td>`).join("")}</tr>`).join("");
      out.push(`<div class="ai-md-table-wrap"><table class="data-table ai-md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`);
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const lvl = Math.min(4, hMatch[1].length + 1);
      out.push(`<h${lvl} class="ai-md-h">${inlineFmt(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    if (trimmed.startsWith("> ")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith("> ")) {
        qLines.push(inlineFmt(lines[i].trim().slice(2)));
        i += 1;
      }
      out.push(`<blockquote class="ai-md-quote">${qLines.join("<br/>")}</blockquote>`);
      continue;
    }

    if (/^[-*•]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFmt(lines[i].trim().replace(/^[-*•]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ul class="ai-md-list">${items.join("")}</ul>`);
      continue;
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFmt(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ol class="ai-md-list">${items.join("")}</ol>`);
      continue;
    }

    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s+|[-*•]\s+|\d+\.\s+|>\s+|[-*_]{3,}$|\u0000CODEBLOCK_)/.test(lines[i].trim()) &&
      !(lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      pLines.push(inlineFmt(lines[i].trim()));
      i += 1;
    }
    out.push(`<p class="ai-md-p">${pLines.join("<br/>")}</p>`);
  }
  return out.join("");
}

// =========================================================================
// 2. 顶栏状态条、配置与快捷任务条
// =========================================================================
function updateAiContextStrip() {
  const snap = AGCState.snapshot || {};
  const st = snap.agc_status || {};
  const ev = snap.evaluation || {};
  const latest = snap.latest_strategy || {};

  const modeEl = document.getElementById("aiCtxMode");
  const cycEl = document.getElementById("aiCtxCycle");
  const evalEl = document.getElementById("aiCtxEval");
  const sessEl = document.getElementById("aiSessionPill");
  if (modeEl) {
    const lm = st.loop_mode === "closed" ? t("mode.closed") : t("mode.open");
    const autoTxt = st.auto_enabled ? t("state.running") : t("state.stopped");
    modeEl.textContent = `${lm} · ${autoTxt}`;
  }
  if (cycEl) cycEl.textContent = `#${latest.cycle ?? st.cycle ?? 0}`;
  if (evalEl) evalEl.textContent = ev.grade ? `${ev.grade} (${fmtNum(ev.score, 1)})` : "—";
  if (sessEl) sessEl.textContent = `ID: ${AIAssistantState.sessionId.slice(-8)}`;
}

function renderAiConfigUi(cfg) {
  if (!cfg) return;
  AIAssistantState.config = cfg;
  const isDeepSeek = cfg.mode === "deepseek";
  const badge = document.getElementById("aiModeBadge");
  const pill = document.getElementById("aiModelPill");
  const topDot = document.getElementById("topbarAiDot");
  const toolsEl = document.getElementById("aiCtxTools");

  if (badge) {
    badge.textContent = isDeepSeek ? t("ai.modeDeepSeek") : t("ai.modeOffline");
    badge.className = `badge ${isDeepSeek ? "badge-ok" : "badge-info"}`;
  }
  if (pill) pill.textContent = isDeepSeek ? cfg.model : "local-harness";
  if (topDot) topDot.classList.toggle("is-live", isDeepSeek);
  if (toolsEl && cfg.tool_count) toolsEl.textContent = `${cfg.tool_count} MCP`;

  const baseEl = document.getElementById("aiCfgBaseUrl");
  const modSel = document.getElementById("aiCfgModelSel");
  const customWrap = document.getElementById("aiCfgCustomModelWrap");
  const customInp = document.getElementById("aiCfgCustomModel");
  const keyState = document.getElementById("aiCfgKeyState");
  const keyInp = document.getElementById("aiCfgApiKey");
  const stepsEl = document.getElementById("aiCfgMaxSteps");
  const tempEl = document.getElementById("aiCfgTemp");

  if (baseEl) baseEl.value = cfg.base_url || "https://api.deepseek.com";
  if (modSel) {
    if (["deepseek-chat", "deepseek-reasoner"].includes(cfg.model)) {
      modSel.value = cfg.model;
      if (customWrap) customWrap.hidden = true;
    } else {
      modSel.value = "__custom__";
      if (customWrap) customWrap.hidden = false;
      if (customInp) customInp.value = cfg.model || "";
    }
  }
  if (keyState) {
    const srcLabel =
      cfg.api_key_source === "saved"
        ? `${t("ai.cfgKeySaved")} (${cfg.api_key_masked})`
        : cfg.api_key_source === "env"
          ? `${t("ai.cfgKeyEnv")} (${cfg.api_key_masked})`
          : t("ai.cfgKeyNone");
    keyState.textContent = srcLabel;
    keyState.className = `ai-cfg-key-state ${cfg.has_api_key ? "is-set" : ""}`;
  }
  if (keyInp) keyInp.value = "";
  if (stepsEl) stepsEl.value = String(cfg.max_steps || 8);
  if (tempEl) tempEl.value = Number(cfg.temperature ?? 0.2).toFixed(1);
}

async function refreshAiConfigAndPresets() {
  try {
    const [cfgRes, preRes] = await Promise.all([
      apiGet("/api/ai/config"),
      apiGet(`/api/ai/presets?lang=${encodeURIComponent(currentLang())}`)
    ]);
    if (cfgRes && cfgRes.config) renderAiConfigUi(cfgRes.config);
    if (preRes && Array.isArray(preRes.presets)) {
      AIAssistantState.presets = preRes.presets;
      renderAiPresetBar();
    }
  } catch (_e) {}
}

function renderAiPresetBar() {
  const bar = document.getElementById("aiPresetBar");
  if (!bar) return;
  bar.innerHTML = AIAssistantState.presets
    .map(
      (p) =>
        `<button type="button" class="ai-preset-chip" data-ai-preset="${escapeHtml(p.id)}" title="${escapeHtml(p.prompt)}">${AI_PRESET_ICONS[p.icon] || ""}<span>${escapeHtml(p.title)}</span></button>`
    )
    .join("");
  bar.querySelectorAll("[data-ai-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hit = AIAssistantState.presets.find((x) => x.id === btn.dataset.aiPreset);
      if (hit) handleSubmitPrompt(hit.prompt);
    });
  });
}

// =========================================================================
// 3. 窗口 8 向自由调节大小、顶栏拖拽、最大化与复位
// =========================================================================
function saveAiPanelRect() {
  const panel = document.getElementById("aiAssistantPanel");
  if (!panel || AIAssistantState.expanded) return;
  const r = panel.getBoundingClientRect();
  if (r.width < 300 || r.height < 300) return;
  try {
    localStorage.setItem(
      "agcAiPanelRect",
      JSON.stringify({ left: Math.round(r.left), top: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height) })
    );
  } catch (_e) {}
}

function restoreAiPanelRect() {
  const panel = document.getElementById("aiAssistantPanel");
  if (!panel) return;
  try {
    const raw = localStorage.getItem("agcAiPanelRect");
    if (!raw) return;
    const r = JSON.parse(raw);
    const maxW = Math.max(420, window.innerWidth - 20);
    const maxH = Math.max(420, window.innerHeight - 60);
    const w = Math.max(420, Math.min(maxW, Number(r.width) || 760));
    const h = Math.max(420, Math.min(maxH, Number(r.height) || 640));
    const l = Math.max(8, Math.min(window.innerWidth - w - 8, Number(r.left) || 40));
    const tp = Math.max(44, Math.min(window.innerHeight - h - 8, Number(r.top) || 56));
    panel.style.right = "auto";
    panel.style.bottom = "auto";
    panel.style.left = `${l}px`;
    panel.style.top = `${tp}px`;
    panel.style.width = `${w}px`;
    panel.style.height = `${h}px`;
  } catch (_e) {}
}

function resetAiPanelRect() {
  const panel = document.getElementById("aiAssistantPanel");
  if (!panel) return;
  AIAssistantState.expanded = false;
  panel.classList.remove("is-expanded");
  panel.style.left = "";
  panel.style.top = "";
  panel.style.right = "";
  panel.style.bottom = "";
  panel.style.width = "";
  panel.style.height = "";
  try { localStorage.removeItem("agcAiPanelRect"); } catch (_e) {}
  syncAiSplitCapability();
}

function initAiWindowMoveAndResize() {
  const panel = document.getElementById("aiAssistantPanel");
  const handle = document.getElementById("aiDragHeader");
  if (!panel || !handle) return;

  // 顶栏拖拽移动 + 双击复位
  let mode = null; // "move" | "n" | "s" | "e" | "w" | "nw" | "ne" | "sw" | "se"
  let sx = 0, sy = 0, sl = 0, st = 0, sw = 0, sh = 0;

  const startOp = (nextMode, ev) => {
    if (AIAssistantState.expanded) return;
    mode = nextMode;
    const rect = panel.getBoundingClientRect();
    sx = ev.clientX;
    sy = ev.clientY;
    sl = rect.left;
    st = rect.top;
    sw = rect.width;
    sh = rect.height;
    panel.style.right = "auto";
    panel.style.bottom = "auto";
    panel.style.left = `${sl}px`;
    panel.style.top = `${st}px`;
    panel.style.width = `${sw}px`;
    panel.style.height = `${sh}px`;
    document.body.classList.add("is-ai-resizing");
    ev.preventDefault();
  };

  handle.addEventListener("mousedown", (ev) => {
    if (ev.target.closest("button")) return;
    startOp("move", ev);
  });
  handle.addEventListener("dblclick", (ev) => {
    if (ev.target.closest("button")) return;
    resetAiPanelRect();
  });

  panel.querySelectorAll("[data-ai-rsz]").forEach((el) => {
    el.addEventListener("mousedown", (ev) => startOp(el.dataset.aiRsz, ev));
  });

  window.addEventListener("mousemove", (ev) => {
    if (!mode) return;
    const dx = ev.clientX - sx;
    const dy = ev.clientY - sy;
    const minW = 420, minH = 420;
    const maxW = window.innerWidth - 16;
    const maxH = window.innerHeight - 52;

    if (mode === "move") {
      const nl = Math.max(8, Math.min(window.innerWidth - sw - 8, sl + dx));
      const nt = Math.max(44, Math.min(window.innerHeight - 80, st + dy));
      panel.style.left = `${nl}px`;
      panel.style.top = `${nt}px`;
      return;
    }

    let nl = sl, nt = st, nw = sw, nh = sh;
    if (mode.includes("e")) nw = Math.max(minW, Math.min(maxW, sw + dx));
    if (mode.includes("s")) nh = Math.max(minH, Math.min(maxH, sh + dy));
    if (mode.includes("w")) {
      nw = Math.max(minW, Math.min(sw + sl - 8, sw - dx));
      nl = sl + (sw - nw);
    }
    if (mode.includes("n")) {
      nh = Math.max(minH, Math.min(sh + st - 44, sh - dy));
      nt = st + (sh - nh);
    }
    panel.style.left = `${Math.round(nl)}px`;
    panel.style.top = `${Math.round(nt)}px`;
    panel.style.width = `${Math.round(nw)}px`;
    panel.style.height = `${Math.round(nh)}px`;
    syncAiSplitCapability();
    syncAiSbIndicator(true);
  });

  window.addEventListener("mouseup", () => {
    if (!mode) return;
    mode = null;
    document.body.classList.remove("is-ai-resizing");
    saveAiPanelRect();
    syncAiSplitCapability();
    syncAiSbIndicator(true);
  });
}

// =========================================================================
// 4. 左侧历史指令栏：筛选 / 高亮 / 滑动指示器 / 右键菜单 / 定点删除
// =========================================================================
function isAiSbFloatingEffective() {
  const panel = document.getElementById("aiAssistantPanel");
  const w = panel ? panel.getBoundingClientRect().width : 760;
  return AIAssistantState.sbMode === "floating" || w < 640;
}

function applyAiSbLayout() {
  const panel = document.getElementById("aiAssistantPanel");
  const shell = document.getElementById("aiBodyShell");
  const toggleBtn = document.getElementById("aiSbToggleBtn");
  const modeBtn = document.getElementById("aiSbModeBtn");
  if (!shell || !panel) return;
  panel.style.setProperty("--ai-sb-w", `${AIAssistantState.sbWidth}px`);
  const floating = isAiSbFloatingEffective();
  shell.classList.toggle("is-sb-hidden", !AIAssistantState.sbOpen);
  shell.classList.toggle("is-sb-floating", floating);
  toggleBtn?.classList.toggle("is-active", AIAssistantState.sbOpen);
  if (modeBtn) {
    const docked = AIAssistantState.sbMode === "docked";
    modeBtn.classList.toggle("is-active", docked);
    modeBtn.title = docked ? t("ai.sbModeFloat") : t("ai.sbModeDock");
  }
  if (AIAssistantState.sbOpen) requestAnimationFrame(() => syncAiSbIndicator(true));
}

function syncAiSbIndicator(instant = false) {
  const listEl = document.getElementById("aiSbList");
  const ind = document.getElementById("aiSbIndicator");
  if (!listEl || !ind) return;
  const active = listEl.querySelector(".ai-sb-item.is-selected");
  if (!active) {
    ind.classList.remove("is-ready");
    ind.style.opacity = "0";
    return;
  }
  const lr = listEl.getBoundingClientRect();
  const ir = active.getBoundingClientRect();
  const y = ir.top - lr.top + listEl.scrollTop + 5;
  const h = Math.max(14, ir.height - 10);
  if (instant) ind.style.transition = "none";
  ind.style.transform = `translate3d(0, ${Math.round(y)}px, 0)`;
  ind.style.height = `${Math.round(h)}px`;
  ind.style.opacity = "1";
  ind.classList.add("is-ready");
  if (instant) {
    ind.getBoundingClientRect();
    ind.style.transition = "";
  }
}

function getAiTimeBounds(mode) {
  const now = Date.now();
  if (!mode || mode === "all") return 0;
  if (mode === "today") {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    return d.getTime();
  }
  if (mode === "24h") return now - 24 * 3600 * 1000;
  if (mode === "7d") return now - 7 * 24 * 3600 * 1000;
  if (mode === "30d") return now - 30 * 24 * 3600 * 1000;
  return 0;
}

function getFilteredAiHistory() {
  const kw = (document.getElementById("aiSbSearch")?.value || "").trim().toLowerCase();
  const timeMode = document.getElementById("aiSbTimeFilter")?.value || "all";
  const stMode = document.getElementById("aiSbStatusFilter")?.value || "all";
  const minTs = getAiTimeBounds(timeMode);
  const all = AIAssistantState.history || [];
  const items = all.filter((it) => {
    if (minTs > 0 && Number(it.created_at || 0) < minTs) return false;
    if (stMode !== "all" && String(it.status || "done") !== stMode) return false;
    if (kw) {
      const stTxt = (it.steers || []).map((s) => s.text || "").join(" ");
      const hay = `${it.prompt || ""} ${stTxt} ${it.reply || ""}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
  return { items, total: all.length, kw };
}

function upsertLocalHistoryRecord(rec) {
  if (!rec || !rec.task_id) return;
  const idx = AIAssistantState.history.findIndex((x) => x.task_id === rec.task_id);
  if (idx >= 0) AIAssistantState.history[idx] = rec;
  else AIAssistantState.history.unshift(rec);
  renderAiHistorySidebar(false);
}

async function refreshAiHistoryFromServer() {
  try {
    const res = await apiGet(`/api/ai/history?session_id=${encodeURIComponent(AIAssistantState.sessionId)}&limit=150`);
    if (res && Array.isArray(res.items)) {
      AIAssistantState.history = res.items;
      renderAiHistorySidebar(true);
      if (!AIAssistantState.selectedTaskId && res.items.length > 0) {
        const firstDone = res.items.find((x) => x.status === "done") || res.items[0];
        if (firstDone) {
          AIAssistantState.selectedTaskId = firstDone.task_id;
          renderAiResultPane(firstDone);
          renderAiHistorySidebar(true);
        }
      }
    }
  } catch (_e) {}
}

function closeAiCtxMenu() {
  const m = document.getElementById("aiSbCtxMenu");
  if (m) m.hidden = true;
  AIAssistantState.ctxTargetTask = null;
}

function openAiCtxMenu(ev, taskItem = null) {
  ev.preventDefault();
  ev.stopPropagation();
  const menu = document.getElementById("aiSbCtxMenu");
  if (!menu) return;
  AIAssistantState.ctxTargetTask = taskItem;
  const reuseBtn = document.getElementById("aiCtxReuse");
  const delOneBtn = document.getElementById("aiCtxDelOne");
  const delFiltBtn = document.getElementById("aiCtxDelFiltered");
  const delFiltTxt = document.getElementById("aiCtxDelFilteredTxt");

  if (reuseBtn) reuseBtn.hidden = !(taskItem && taskItem.prompt);
  if (delOneBtn) delOneBtn.hidden = !(taskItem && taskItem.status !== "working");
  const { items, total } = getFilteredAiHistory();
  const deletableFilt = items.filter((x) => x.status !== "working");
  const showFilt = deletableFilt.length > 0 && items.length < total;
  if (delFiltBtn) delFiltBtn.hidden = !showFilt;
  if (showFilt && delFiltTxt) delFiltTxt.textContent = `${t("ai.ctxDeleteFiltered")} (${deletableFilt.length})`;

  menu.hidden = false;
  const mw = menu.offsetWidth || 160;
  const mh = menu.offsetHeight || 110;
  menu.style.left = `${Math.max(8, Math.min(window.innerWidth - mw - 8, ev.clientX))}px`;
  menu.style.top = `${Math.max(8, Math.min(window.innerHeight - mh - 8, ev.clientY))}px`;
}

async function deleteAiHistoryTasks(taskIds) {
  const ids = (taskIds || []).filter((id) => id && id !== AIAssistantState.activeTaskId);
  if (!ids.length) return;
  try {
    await apiPost("/api/ai/history/delete", { session_id: AIAssistantState.sessionId, task_ids: ids });
    const idSet = new Set(ids);
    AIAssistantState.history = AIAssistantState.history.filter((x) => !idSet.has(x.task_id));
    if (idSet.has(AIAssistantState.selectedTaskId)) {
      const next = AIAssistantState.history[0] || null;
      AIAssistantState.selectedTaskId = next ? next.task_id : "";
      renderAiResultPane(next);
    }
    renderAiHistorySidebar(true);
    updateAiTabBadges();
  } catch (err) {
    showToast(String(err.message || err), "error");
  }
}

async function clearAiAllHistory() {
  try {
    await apiPost("/api/ai/history/clear", { session_id: AIAssistantState.sessionId });
    await apiPost("/api/ai/sessions/reset", { session_id: AIAssistantState.sessionId }).catch(() => {});
    AIAssistantState.history = AIAssistantState.history.filter((x) => x.status === "working");
    AIAssistantState.selectedTaskId = "";
    AIAssistantState.hasMessages = false;
    renderAiWelcomeIfEmpty();
    renderAiResultPane(null);
    renderAiHistorySidebar(true);
    updateAiTabBadges();
    showToast(t("ai.clearDone"), "info");
  } catch (err) {
    showToast(String(err.message || err), "error");
  }
}

function renderAiHistorySidebar(instant = false) {
  const listEl = document.getElementById("aiSbList");
  const countEl = document.getElementById("aiSbCount");
  const resetBtn = document.getElementById("aiSbResetFilterBtn");
  if (!listEl) return;

  const { items, total, kw } = getFilteredAiHistory();
  if (countEl) countEl.textContent = items.length === total ? String(total) : `${items.length}/${total}`;
  if (resetBtn) {
    const hasFilter = Boolean(
      kw ||
        (document.getElementById("aiSbTimeFilter")?.value || "all") !== "all" ||
        (document.getElementById("aiSbStatusFilter")?.value || "all") !== "all"
    );
    resetBtn.hidden = !hasFilter;
  }

  let ind = document.getElementById("aiSbIndicator");
  listEl.innerHTML = "";
  if (!ind) {
    ind = document.createElement("div");
    ind.id = "aiSbIndicator";
    ind.className = "ai-sb-indicator";
  }
  listEl.appendChild(ind);

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "ai-sb-empty";
    empty.textContent = t("ai.sbEmpty");
    listEl.appendChild(empty);
    syncAiSbIndicator(true);
    updateAiResultNavButtons();
    return;
  }

  const frag = document.createDocumentFragment();
  items.forEach((it) => {
    const card = document.createElement("div");
    const isSel = AIAssistantState.selectedTaskId === it.task_id;
    card.className = `ai-sb-item${isSel ? " is-selected" : ""}`;
    card.dataset.taskId = it.task_id;

    const embed = extractAiEmbeddedHtml(it.reply || "");
    let bCls = "ai-sb-badge";
    let bTxt = embed ? "HTML" : "MD";
    if (it.status === "working") {
      bCls += " is-work";
      bTxt = t("ai.statusWorking");
    } else if (it.status === "error") {
      bCls += " is-err";
      bTxt = t("ai.statusError");
    } else if (it.status === "cancelled") {
      bCls += " is-err";
      bTxt = t("ai.statusCancelled");
    } else if (embed) {
      bCls += " is-html";
    } else {
      bCls += " is-ok";
    }

    const steers = Array.isArray(it.steers) ? it.steers : [];
    const steersHtml = steers.length
      ? `<div class="ai-sb-item-steers">${steers.map((s) => `<div class="ai-sb-item-steer" title="${escapeHtml(s.text)}">↳ ${aiHighlightKw(s.text, kw)}</div>`).join("")}</div>`
      : "";
    const delHtml =
      it.status === "working"
        ? ""
        : `<button type="button" class="ai-sb-item-del" title="${escapeHtml(t("ai.sbDelete"))}">×</button>`;

    card.innerHTML = `
      <div class="ai-sb-item-head">
        <div class="ai-sb-item-q">${aiHighlightKw(it.prompt || "—", kw)}</div>
        ${delHtml}
      </div>
      ${steersHtml}
      <div class="ai-sb-item-ans">${aiHighlightKw(aiStripBrief(it.reply || it.error || "—"), kw)}</div>
      <div class="ai-sb-item-meta">
        <span>${escapeHtml(aiFmtTime(it.created_at))}</span>
        <span class="inline-btn-group">
          ${steers.length ? `<span class="ai-sb-badge is-html">+${steers.length}</span>` : ""}
          <span class="${bCls}">${escapeHtml(bTxt)}</span>
        </span>
      </div>`;

    card.querySelector(".ai-sb-item-del")?.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const ok = await confirmDanger({
        title: t("ai.sbDelete"),
        target: (it.prompt || "").slice(0, 48),
        message: t("ai.confirmDeleteOne"),
        confirmText: t("action.confirm")
      });
      if (ok) await deleteAiHistoryTasks([it.task_id]);
    });

    card.addEventListener("click", () => openAiHistoryItem(it));
    card.addEventListener("contextmenu", (ev) => openAiCtxMenu(ev, it));
    frag.appendChild(card);
  });
  listEl.appendChild(frag);
  updateAiResultNavButtons();
  requestAnimationFrame(() => syncAiSbIndicator(instant));
}

function openAiHistoryItem(it) {
  if (!it) return;
  AIAssistantState.selectedTaskId = it.task_id;
  AIAssistantState.resultShowSource = false;
  renderAiResultPane(it);
  renderAiHistorySidebar(false);
  if (AIAssistantState.activeTab !== "split") {
    switchAiTab("result");
  }
  if (isAiSbFloatingEffective()) {
    AIAssistantState.sbOpen = false;
    applyAiSbLayout();
  }
}

// =========================================================================
// 5. 独立结果直览页 & 日志 / 结果 / 分屏三视图切换
// =========================================================================
function canAiSplit() {
  const panel = document.getElementById("aiAssistantPanel");
  return Boolean(panel && panel.getBoundingClientRect().width >= 740);
}

function syncAiSplitCapability() {
  const splitBtn = document.getElementById("aiTabSplit");
  const ok = canAiSplit();
  if (splitBtn) splitBtn.hidden = !ok;
  if (!ok && AIAssistantState.activeTab === "split") {
    switchAiTab("result");
  }
}

function switchAiTab(tab) {
  const next = tab === "split" ? (canAiSplit() ? "split" : "result") : tab === "result" ? "result" : "log";
  AIAssistantState.activeTab = next;
  const isLog = next === "log";
  const isRes = next === "result";
  const isSplit = next === "split";

  document.getElementById("aiStageBody")?.classList.toggle("is-split", isSplit);
  document.getElementById("aiTabLog")?.classList.toggle("is-active", isLog);
  document.getElementById("aiTabResult")?.classList.toggle("is-active", isRes);
  document.getElementById("aiTabSplit")?.classList.toggle("is-active", isSplit);
  document.getElementById("aiPaneLog")?.classList.toggle("is-active", isLog || isSplit);
  document.getElementById("aiPaneResult")?.classList.toggle("is-active", isRes || isSplit);
  syncAiResultToolbarVisibility();
  if (isLog || isSplit) scrollAiToBottom();
}

function syncAiResultToolbarVisibility() {
  const tools = document.getElementById("aiResultTools");
  if (!tools) return;
  const visible = (AIAssistantState.activeTab === "result" || AIAssistantState.activeTab === "split") && Boolean(getSelectedAiRecord());
  tools.hidden = !visible;
  updateAiResultNavButtons();
}

function getSelectedAiRecord() {
  return AIAssistantState.history.find((x) => x.task_id === AIAssistantState.selectedTaskId) || null;
}

function updateAiResultNavButtons() {
  const prevBtn = document.getElementById("aiResPrevBtn");
  const nextBtn = document.getElementById("aiResNextBtn");
  if (!prevBtn || !nextBtn) return;
  const { items } = getFilteredAiHistory();
  const idx = items.findIndex((x) => x.task_id === AIAssistantState.selectedTaskId);
  prevBtn.disabled = items.length <= 1 || idx <= 0;
  nextBtn.disabled = items.length <= 1 || idx < 0 || idx >= items.length - 1;
}

function stepAiResult(delta) {
  const { items } = getFilteredAiHistory();
  if (!items.length) return;
  let idx = items.findIndex((x) => x.task_id === AIAssistantState.selectedTaskId);
  idx = idx < 0 ? 0 : idx + delta;
  if (idx < 0 || idx >= items.length) return;
  openAiHistoryItem(items[idx]);
}

function updateAiTabBadges() {
  const badgeLog = document.getElementById("aiBadgeLog");
  const badgeRes = document.getElementById("aiBadgeResult");
  if (badgeLog) {
    if (AIAssistantState.busy && AIAssistantState.activeTurn) {
      const pct = AIAssistantState.activeTurn.percent || 10;
      const sc = AIAssistantState.activeTurn.steers.length;
      badgeLog.textContent = sc > 0 ? `${pct}% · +${sc}` : `${pct}%`;
      badgeLog.hidden = false;
    } else {
      badgeLog.hidden = true;
    }
  }
  const sel = getSelectedAiRecord();
  if (badgeRes) {
    if (sel && (sel.reply || sel.error)) {
      badgeRes.textContent = extractAiEmbeddedHtml(sel.reply || "") ? "HTML" : "MD";
      badgeRes.hidden = false;
    } else {
      badgeRes.hidden = true;
    }
  }
}

function renderAiResultPane(rec) {
  const vp = document.getElementById("aiResultViewport");
  const titleTag = document.getElementById("aiResTitleTag");
  const modeBtn = document.getElementById("aiResModeBtn");
  if (!vp) return;

  if (!rec) {
    vp.innerHTML = `<div class="ai-result-empty">${escapeHtml(t("ai.resEmpty"))}</div>`;
    if (titleTag) titleTag.textContent = "—";
    if (modeBtn) modeBtn.hidden = true;
    syncAiResultToolbarVisibility();
    return;
  }

  const embed = extractAiEmbeddedHtml(rec.reply || "");
  if (titleTag) {
    titleTag.textContent = embed ? embed.title : (rec.prompt || "—");
    titleTag.title = rec.prompt || "";
  }
  if (modeBtn) {
    modeBtn.hidden = !embed;
    modeBtn.textContent = AIAssistantState.resultShowSource ? t("ai.resRender") : t("ai.resSource");
  }
  syncAiResultToolbarVisibility();
  updateAiTabBadges();

  if (embed && !AIAssistantState.resultShowSource) {
    vp.innerHTML = "";
    const iframe = document.createElement("iframe");
    iframe.className = "ai-result-iframe";
    iframe.setAttribute("sandbox", "allow-scripts allow-modals");
    iframe.addEventListener("load", syncAiAssistantTheme);
    iframe.srcdoc = injectThemeIntoAiHtml(embed.html);
    vp.appendChild(iframe);
    return;
  }

  const steers = Array.isArray(rec.steers) ? rec.steers : [];
  const tools = Array.isArray(rec.tools) ? rec.tools : [];
  const steersBlock = steers.length
    ? `<div class="ai-steer-group">${steers.map((s) => `<div class="ai-steer-row"><span>↳ ${escapeHtml(s.text)}</span><span class="ai-steer-pill">${escapeHtml(t("ai.steerDone"))}</span></div>`).join("")}</div>`
    : "";
  const toolsSummary = tools.length
    ? `<div class="ai-tool-list">${tools.map((tl) => `<div class="ai-tool-card ${tl.ok ? "is-ok" : "is-err"}"><div class="ai-tool-sum"><span class="ai-tool-dot"></span><span class="ai-tool-name mono">${escapeHtml(tl.name)}</span><span class="ai-tool-brief">${escapeHtml(tl.brief || "")}</span><span class="ai-tool-meta mono">${tl.ok ? "✓" : "✕"} ${fmtNum(tl.elapsed_ms, 0)}ms</span></div></div>`).join("")}</div>`
    : "";

  vp.innerHTML = `
    <div class="ai-result-doc">
      <div class="ai-result-meta-bar">
        <strong>${escapeHtml(rec.prompt || "—")}</strong>
        <span class="mono">${escapeHtml(aiFmtTime(rec.created_at))} · ${escapeHtml(rec.model || "")} · ${fmtNum(rec.elapsed_ms, 0)}ms</span>
      </div>
      ${steersBlock}
      ${toolsSummary}
      <div class="ai-result-card ai-md-body">${renderAiMarkdown(rec.reply || rec.error || "—")}</div>
    </div>`;
}

// =========================================================================
// 6. 等候指令序列：排队 / 拖拽重排 / 上下移 / 撤回编辑 / 删除 / 热插入 Steer
// =========================================================================
function renderAiQueue() {
  const panel = document.getElementById("aiQueuePanel");
  const cntEl = document.getElementById("aiQueueCount");
  const listEl = document.getElementById("aiQueueList");
  if (!panel || !cntEl || !listEl) return;

  const items = AIAssistantState.queue;
  cntEl.textContent = String(items.length);
  panel.hidden = items.length === 0;
  panel.classList.toggle("is-collapsed", AIAssistantState.queueCollapsed);
  listEl.innerHTML = "";
  if (!items.length) return;

  let dragIdx = -1;
  items.forEach((item, idx) => {
    const row = document.createElement("div");
    row.className = "ai-queue-item";
    if (items.length > 1) {
      row.draggable = true;
      row.addEventListener("dragstart", (ev) => {
        dragIdx = idx;
        row.classList.add("is-dragging");
        if (ev.dataTransfer) ev.dataTransfer.effectAllowed = "move";
      });
      row.addEventListener("dragend", () => {
        dragIdx = -1;
        row.classList.remove("is-dragging");
        listEl.querySelectorAll(".ai-queue-item").forEach((el) => el.classList.remove("drag-over-top", "drag-over-bottom"));
      });
      row.addEventListener("dragover", (ev) => {
        if (dragIdx === -1 || dragIdx === idx) return;
        ev.preventDefault();
        const r = row.getBoundingClientRect();
        const above = ev.clientY - r.top < r.height / 2;
        row.classList.toggle("drag-over-top", above);
        row.classList.toggle("drag-over-bottom", !above);
      });
      row.addEventListener("dragleave", () => row.classList.remove("drag-over-top", "drag-over-bottom"));
      row.addEventListener("drop", (ev) => {
        if (dragIdx === -1 || dragIdx === idx) return;
        ev.preventDefault();
        const r = row.getBoundingClientRect();
        const above = ev.clientY - r.top < r.height / 2;
        let to = above ? idx : idx + 1;
        if (dragIdx < to) to -= 1;
        moveAiQueueItem(dragIdx, to);
      });
    }

    row.innerHTML = `
      <div class="ai-queue-main">
        <span class="ai-queue-idx">${idx + 1}</span>
        <span class="ai-queue-txt" title="${escapeHtml(item.text)}">${escapeHtml(item.text)}</span>
      </div>
      <div class="ai-queue-acts"></div>`;

    const acts = row.querySelector(".ai-queue-acts");
    if (items.length > 1) {
      const bUp = document.createElement("button");
      bUp.type = "button";
      bUp.className = "ai-q-btn";
      bUp.disabled = idx === 0;
      bUp.title = t("ai.queueUp");
      bUp.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="18 15 12 9 6 15"/></svg>';
      bUp.addEventListener("click", () => moveAiQueueItem(idx, idx - 1));
      acts.appendChild(bUp);

      const bDn = document.createElement("button");
      bDn.type = "button";
      bDn.className = "ai-q-btn";
      bDn.disabled = idx === items.length - 1;
      bDn.title = t("ai.queueDown");
      bDn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>';
      bDn.addEventListener("click", () => moveAiQueueItem(idx, idx + 1));
      acts.appendChild(bDn);
    }

    // 显式「↳ 插入当前」热注入按钮
    const bInj = document.createElement("button");
    bInj.type = "button";
    bInj.className = "ai-q-btn is-inject";
    bInj.title = t("ai.queueInjectTip");
    bInj.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><polyline points="15 10 20 15 15 20"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/></svg><span>${escapeHtml(t("ai.queueInject"))}</span>`;
    bInj.addEventListener("click", () => injectAiQueueItem(item.id));
    acts.appendChild(bInj);

    // 撤回到输入框编辑
    const bEdit = document.createElement("button");
    bEdit.type = "button";
    bEdit.className = "ai-q-btn";
    bEdit.title = t("ai.queueEdit");
    bEdit.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>';
    bEdit.addEventListener("click", () => recallAiQueueItem(item.id));
    acts.appendChild(bEdit);

    // 删除该排队指令
    const bDel = document.createElement("button");
    bDel.type = "button";
    bDel.className = "ai-q-btn is-del";
    bDel.title = t("ai.queueDel");
    bDel.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>';
    bDel.addEventListener("click", () => removeAiQueueItem(item.id));
    acts.appendChild(bDel);

    listEl.appendChild(row);
  });
}

function enqueueAiPrompt(text) {
  AIAssistantState.queue.push({
    id: `q_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    text,
    createdAt: Date.now()
  });
  AIAssistantState.queueCollapsed = false;
  renderAiQueue();
}

function moveAiQueueItem(fromIdx, toIdx) {
  const q = AIAssistantState.queue;
  if (fromIdx < 0 || fromIdx >= q.length || toIdx < 0 || toIdx >= q.length || fromIdx === toIdx) return;
  const [moved] = q.splice(fromIdx, 1);
  q.splice(toIdx, 0, moved);
  renderAiQueue();
}

function removeAiQueueItem(qid) {
  const idx = AIAssistantState.queue.findIndex((x) => x.id === qid);
  if (idx >= 0) {
    AIAssistantState.queue.splice(idx, 1);
    renderAiQueue();
  }
}

function recallAiQueueItem(qid) {
  const idx = AIAssistantState.queue.findIndex((x) => x.id === qid);
  if (idx < 0) return;
  const [item] = AIAssistantState.queue.splice(idx, 1);
  renderAiQueue();
  const inp = document.getElementById("aiInput");
  if (inp) {
    const cur = inp.value.trim();
    inp.value = cur ? `${item.text}\n${cur}` : item.text;
    inp.focus();
  }
}

async function injectAiQueueItem(qid) {
  const idx = AIAssistantState.queue.findIndex((x) => x.id === qid);
  if (idx < 0) return;
  const [item] = AIAssistantState.queue.splice(idx, 1);
  renderAiQueue();

  if (!AIAssistantState.busy || !AIAssistantState.activeTaskId) {
    await runAiPromptNow(item.text);
    return;
  }

  const turn = AIAssistantState.activeTurn;
  const steerObj = { text: item.text, status: "sending" };
  if (turn) {
    turn.steers.push(steerObj);
    renderTurnStepBox(turn);
  }

  try {
    const res = await apiPost("/api/ai/steer", {
      session_id: AIAssistantState.sessionId,
      task_id: AIAssistantState.activeTaskId,
      text: item.text
    });
    if (res && res.injected) {
      steerObj.status = "injected";
      if (turn) renderTurnStepBox(turn);
      updateAiTabBadges();
      return;
    }
    // 若当前任务恰好已结束，撤销挂条并直接作为新任务发出
    if (turn) {
      const si = turn.steers.indexOf(steerObj);
      if (si >= 0) turn.steers.splice(si, 1);
      renderTurnStepBox(turn);
    }
    await handleSubmitPrompt(item.text);
  } catch (err) {
    showToast(String(err.message || err), "error");
  }
}

function flushNextAiQueueItem() {
  if (AIAssistantState.busy || !AIAssistantState.queue.length) return;
  setTimeout(() => {
    if (AIAssistantState.busy || !AIAssistantState.queue.length) return;
    const next = AIAssistantState.queue.shift();
    renderAiQueue();
    if (next) runAiPromptNow(next.text);
  }, 140);
}

// =========================================================================
// 7. 对话日志流、结构化步骤卡片、高危审批卡与 SSE 消费
// =========================================================================
function renderAiWelcomeIfEmpty() {
  const box = document.getElementById("aiMessages");
  if (!box || AIAssistantState.hasMessages) return;
  box.innerHTML = `
    <div class="ai-welcome">
      <div class="ai-welcome-head">
        <svg class="ai-brand-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 2l2.4 6.6L21 11l-6.6 2.4L12 20l-2.4-6.6L3 11l6.6-2.4L12 2z"/></svg>
        <strong>${escapeHtml(t("ai.welcomeTitle"))}</strong>
      </div>
      <p>${escapeHtml(t("ai.welcomeSub"))}</p>
    </div>`;
}

function scrollAiToBottom(smooth = false) {
  const box = document.getElementById("aiMessages");
  if (!box) return;
  if (smooth && box.scrollTo) box.scrollTo({ top: box.scrollHeight, behavior: "smooth" });
  else box.scrollTop = box.scrollHeight;
  updateAiScrollBottomBtn();
}

function updateAiScrollBottomBtn() {
  const box = document.getElementById("aiMessages");
  const btn = document.getElementById("aiScrollBottomBtn");
  if (!box || !btn) return;
  btn.hidden = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
}

function setAiBusy(busy) {
  AIAssistantState.busy = busy;
  const stopBtn = document.getElementById("aiStopBtn");
  if (stopBtn) stopBtn.hidden = !busy;
  updateAiTabBadges();
}

function appendUserBubble(text) {
  const box = document.getElementById("aiMessages");
  if (!box) return;
  if (!AIAssistantState.hasMessages) {
    box.innerHTML = "";
    AIAssistantState.hasMessages = true;
  }
  const el = document.createElement("div");
  el.className = "ai-msg is-user";
  el.innerHTML = `
    <div class="ai-msg-meta"><span>${escapeHtml(aiFmtTime(Date.now()))}</span></div>
    <div class="ai-bubble">${escapeHtml(text).replace(/\n/g, "<br/>")}</div>`;
  box.appendChild(el);
  scrollAiToBottom();
}

function createAssistantTurnCard(promptText) {
  const box = document.getElementById("aiMessages");
  if (!AIAssistantState.hasMessages && box) {
    box.innerHTML = "";
    AIAssistantState.hasMessages = true;
  }
  const wrap = document.createElement("div");
  wrap.className = "ai-msg is-assistant";
  wrap.innerHTML = `
    <div class="ai-msg-meta"><span class="ai-turn-clock">${escapeHtml(aiFmtTime(Date.now()))}</span><span class="ai-turn-model"></span></div>
    <div class="ai-bubble">
      <div class="ai-step-box">
        <div class="ai-step-head">
          <span class="ai-step-head-left"><span class="ai-spinner"></span><span class="ai-step-head-title"></span></span>
          <span class="ai-step-head-right mono">−</span>
        </div>
        <div class="ai-step-bar"><div class="ai-step-bar-fill" style="width:8%"></div></div>
        <div class="ai-step-list"></div>
      </div>
      <details class="ai-reasoning-box" hidden>
        <summary>${escapeHtml(t("ai.thinking"))}</summary>
        <div class="ai-reasoning-body mono"></div>
      </details>
      <div class="ai-tool-list"></div>
      <div class="ai-approval-slot"></div>
      <div class="ai-md-body"></div>
      <div class="ai-msg-foot" hidden>
        <div class="ai-quick-jumps"></div>
        <div class="ai-msg-actions"></div>
      </div>
    </div>`;
  box?.appendChild(wrap);
  scrollAiToBottom();

  const stepBox = wrap.querySelector(".ai-step-box");
  const stepHead = wrap.querySelector(".ai-step-head");
  const turn = {
    el: wrap,
    promptText,
    taskId: "",
    status: "working",
    percent: 8,
    logs: [],
    steers: [],
    collapsed: false,
    stepBox,
    stepHeadLeft: wrap.querySelector(".ai-step-head-left"),
    stepHeadRight: wrap.querySelector(".ai-step-head-right"),
    stepBar: wrap.querySelector(".ai-step-bar"),
    stepBarFill: wrap.querySelector(".ai-step-bar-fill"),
    stepList: wrap.querySelector(".ai-step-list"),
    modelEl: wrap.querySelector(".ai-turn-model"),
    reasoningBox: wrap.querySelector(".ai-reasoning-box"),
    reasoningBody: wrap.querySelector(".ai-reasoning-body"),
    toolList: wrap.querySelector(".ai-tool-list"),
    approvalSlot: wrap.querySelector(".ai-approval-slot"),
    mdBody: wrap.querySelector(".ai-md-body"),
    footRow: wrap.querySelector(".ai-msg-foot"),
    jumpsRow: wrap.querySelector(".ai-quick-jumps"),
    actionsRow: wrap.querySelector(".ai-msg-actions"),
    toolCards: new Map(),
    rawText: "",
    rawReasoning: "",
    usedTools: new Set(),
    finalRecord: null
  };

  stepHead?.addEventListener("click", () => {
    turn.collapsed = !turn.collapsed;
    stepBox.classList.toggle("is-collapsed", turn.collapsed);
    turn.stepHeadRight.textContent = turn.collapsed ? "+" : "−";
  });

  renderTurnStepBox(turn);
  return turn;
}

function renderTurnStepBox(turn) {
  if (!turn || !turn.stepBox) return;
  turn.stepBox.classList.toggle("is-collapsed", turn.collapsed);
  turn.stepHeadRight.textContent = turn.collapsed ? "+" : "−";
  turn.stepBar.hidden = turn.status !== "working";
  turn.stepBarFill.style.width = `${turn.percent}%`;

  const lastLog = turn.logs.length ? turn.logs[turn.logs.length - 1].text : "";
  const titleStr =
    turn.status === "working"
      ? lastLog || `${t("ai.statusWorking")} · ${turn.percent}%`
      : turn.status === "done"
        ? `${t("ai.statusDone")} · ${turn.logs.length}`
        : turn.status === "cancelled"
          ? t("ai.statusCancelled")
          : t("ai.statusError");
  const iconHtml =
    turn.status === "working"
      ? '<span class="ai-spinner"></span>'
      : `<span class="ai-tool-dot" style="background:${turn.status === "done" ? "var(--ok)" : "var(--danger)"}"></span>`;
  turn.stepHeadLeft.innerHTML = `${iconHtml}<span class="ai-step-head-title">${escapeHtml(titleStr)}</span>`;

  const rowsHtml = turn.logs
    .map((lg, idx) => {
      const isLast = idx === turn.logs.length - 1;
      const cls = isLast && turn.status === "working" ? "is-active" : isLast && turn.status !== "done" ? "is-err" : "is-done";
      const sym = cls === "is-done" ? "✓" : cls === "is-err" ? "✕" : "●";
      return `<div class="ai-step-row ${cls}"><span class="ai-step-row-left"><span>${sym}</span><span class="ai-step-lbl" title="${escapeHtml(lg.text)}">${escapeHtml(lg.text)}</span></span><span class="ai-step-time">${escapeHtml(lg.time || "")}</span></div>`;
    })
    .join("");

  const steersHtml = turn.steers.length
    ? `<div class="ai-steer-group">${turn.steers
        .map((st) => {
          const pillCls = st.status === "sending" ? "is-sending" : "";
          const pillTxt = st.status === "done" ? t("ai.steerDone") : st.status === "sending" ? t("ai.steerSending") : t("ai.steerInjected");
          return `<div class="ai-steer-row"><span class="ai-step-lbl" title="${escapeHtml(st.text)}">↳ ${escapeHtml(st.text)}</span><span class="ai-steer-pill ${pillCls}">${escapeHtml(pillTxt)}</span></div>`;
        })
        .join("")}</div>`
    : "";

  turn.stepList.innerHTML = rowsHtml + steersHtml;
}

function finalizeTurnFooter(turn) {
  const jumps = [];
  const used = turn.usedTools;
  const txt = turn.rawText || "";
  if (used.has("agc_sim_compare_scenarios") || used.has("agc_sim_preview_strategy") || used.has("agc_monitor_get_agc_status") || /方案|预演|AGC 控制/.test(txt)) {
    jumps.push({ page: "agc-control", label: t("ai.jumpAgc") });
  }
  if (used.has("agc_dev_list_configs") || used.has("agc_dev_manage_curve") || /设备配置|96 点/.test(txt)) {
    jumps.push({ page: "device-config", label: t("ai.jumpDev") });
  }
  if (used.has("agc_monitor_query_measurements") || /实时量测|坏数据/.test(txt)) {
    jumps.push({ page: "measurements", label: t("ai.jumpMeas") });
  }
  if (used.has("agc_cmd_list_commands") || used.has("agc_cmd_execute_manual") || /指令|回执/.test(txt)) {
    jumps.push({ page: "commands", label: t("ai.jumpCmd") });
  }

  turn.jumpsRow.innerHTML = jumps
    .slice(0, 3)
    .map((p) => `<button type="button" class="btn btn-xs" data-ai-jump="${p.page}">${escapeHtml(p.label)} →</button>`)
    .join("");
  turn.jumpsRow.querySelectorAll("[data-ai-jump]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (typeof switchPage === "function") switchPage(btn.dataset.aiJump, { syncHash: true });
    });
  });

  turn.actionsRow.innerHTML = "";
  if (turn.rawText) {
    const bView = document.createElement("button");
    bView.type = "button";
    bView.className = "btn btn-xs btn-primary";
    bView.textContent = t("ai.viewResult");
    bView.addEventListener("click", () => {
      if (turn.finalRecord) openAiHistoryItem(turn.finalRecord);
    });
    turn.actionsRow.appendChild(bView);

    const bCopy = document.createElement("button");
    bCopy.type = "button";
    bCopy.className = "btn btn-xs";
    bCopy.textContent = t("ai.resCopy");
    bCopy.addEventListener("click", () => aiCopyText(turn.rawText, bCopy));
    turn.actionsRow.appendChild(bCopy);
  }
  if (turn.status === "error" || turn.status === "cancelled") {
    const bRetry = document.createElement("button");
    bRetry.type = "button";
    bRetry.className = "btn btn-xs";
    bRetry.textContent = t("ai.retry");
    bRetry.addEventListener("click", () => handleSubmitPrompt(turn.promptText));
    turn.actionsRow.appendChild(bRetry);
  }
  turn.footRow.hidden = false;
}

async function triggerHmiRefreshAfterMutation() {
  try {
    if (typeof refreshSnapshot === "function") await refreshSnapshot(false);
    if (typeof refreshAgcControlData === "function") await refreshAgcControlData();
    if (AGCState.page === "wallboard" && typeof renderWallboardPage === "function") {
      renderWallboardPage();
      if (typeof renderWallboardTrendChart === "function") renderWallboardTrendChart();
    } else if (AGCState.page === "overview" && typeof renderOverviewPage === "function") {
      renderOverviewPage();
    } else if (AGCState.page === "device-config" && typeof refreshDeviceConfigs === "function") {
      await refreshDeviceConfigs();
    } else if (AGCState.page === "commands" && typeof refreshCommandsPage === "function") {
      await refreshCommandsPage();
    }
    updateAiContextStrip();
    showToast(t("ai.refreshed"), "ok");
  } catch (_e) {}
}

function renderApprovalCard(turn, ev) {
  const card = document.createElement("div");
  card.className = "ai-approval-card";
  card.innerHTML = `
    <div class="ai-approval-head">
      <span class="badge badge-danger">${escapeHtml(t("ai.approvalBadge"))}</span>
      <strong class="mono">${escapeHtml(ev.tool || "")}</strong>
    </div>
    <div class="ai-approval-action">${escapeHtml(ev.action || ev.title || "")}</div>
    <div class="ai-approval-impact">${escapeHtml(ev.impact || "")}</div>
    <pre class="ai-approval-args mono">${escapeHtml(JSON.stringify(ev.arguments || {}, null, 2))}</pre>
    <div class="ai-approval-foot">
      <button type="button" class="btn btn-xs" data-ap-act="reject">${escapeHtml(t("ai.approvalReject"))}</button>
      <button type="button" class="btn btn-xs btn-danger" data-ap-act="approve">${escapeHtml(t("ai.approvalApprove"))}</button>
    </div>`;

  const finalize = (approved) => {
    card.classList.add(approved ? "is-approved" : "is-rejected");
    const foot = card.querySelector(".ai-approval-foot");
    if (foot) {
      foot.innerHTML = `<span class="badge ${approved ? "badge-ok" : "badge-neutral"}">${escapeHtml(approved ? t("ai.approvalApproved") : t("ai.approvalRejected"))}</span>`;
    }
  };

  card.querySelector('[data-ap-act="reject"]')?.addEventListener("click", async () => {
    if (AIAssistantState.busy) return;
    finalize(false);
    await consumeAiSseStream("/api/ai/approve", { approval_id: ev.approval_id, approved: false, session_id: AIAssistantState.sessionId }, turn);
  });

  card.querySelector('[data-ap-act="approve"]')?.addEventListener("click", async () => {
    if (AIAssistantState.busy) return;
    const confirmed = await confirmDanger({
      title: t("ai.approvalConfirmTitle"),
      target: `${ev.tool} · ${ev.action || ""}`,
      message: ev.impact || "",
      confirmText: t("ai.approvalApprove")
    });
    if (!confirmed) return;
    finalize(true);
    await consumeAiSseStream("/api/ai/approve", { approval_id: ev.approval_id, approved: true, session_id: AIAssistantState.sessionId }, turn);
  });

  turn.approvalSlot.appendChild(card);
  scrollAiToBottom();
}

function handleAiStreamEvent(ev, turn) {
  if (!ev || typeof ev !== "object") return;
  const type = ev.type;
  const nowClock = new Date().toTimeString().slice(0, 8);

  if (type === "meta") {
    if (ev.task_id) {
      turn.taskId = ev.task_id;
      AIAssistantState.activeTaskId = ev.task_id;
      upsertLocalHistoryRecord({
        task_id: ev.task_id,
        session_id: AIAssistantState.sessionId,
        prompt: turn.promptText,
        steers: [],
        status: "working",
        model: ev.model || "",
        reply: "",
        created_at: ev.created_at || Date.now()
      });
    }
    if (ev.model && turn.modelEl) turn.modelEl.textContent = ev.model;
    return;
  }

  if (type === "status") {
    turn.percent = Math.max(turn.percent, Number(ev.percent) || turn.percent + 8);
    turn.logs.push({ time: nowClock, text: ev.text || "" });
    renderTurnStepBox(turn);
    updateAiTabBadges();
    scrollAiToBottom();
    return;
  }

  if (type === "steer_applied") {
    const hit = turn.steers.find((s) => s.text === ev.text);
    if (hit) hit.status = "injected";
    else turn.steers.push({ text: ev.text || "", status: "injected" });
    turn.logs.push({ time: nowClock, text: `↳ ${ev.text || ""}` });
    renderTurnStepBox(turn);
    updateAiTabBadges();
    scrollAiToBottom();
    return;
  }

  if (type === "reasoning") {
    turn.rawReasoning += String(ev.text || "");
    turn.reasoningBox.hidden = false;
    turn.reasoningBody.textContent = turn.rawReasoning;
    scrollAiToBottom();
    return;
  }

  if (type === "tool_start") {
    const cid = ev.call_id || `${ev.name}_${Date.now()}`;
    turn.usedTools.add(ev.name);
    turn.percent = Math.min(92, turn.percent + 8);
    turn.logs.push({ time: nowClock, text: `${ev.title || ev.name}` });
    renderTurnStepBox(turn);
    let item = turn.toolCards.get(cid);
    if (!item) {
      item = document.createElement("details");
      item.className = "ai-tool-card is-running";
      item.innerHTML = `
        <summary class="ai-tool-sum">
          <span class="ai-tool-dot"></span>
          <span class="ai-tool-name mono">${escapeHtml(ev.name || "")}</span>
          <span class="ai-tool-brief">${escapeHtml(ev.title || t("ai.toolRunning"))}</span>
          <span class="ai-tool-meta mono">${escapeHtml(t("ai.toolRunning"))}</span>
        </summary>
        <div class="ai-tool-detail">
          <div class="ai-tool-sec-lbl">${escapeHtml(t("ai.toolArgs"))}</div>
          <pre class="mono">${escapeHtml(JSON.stringify(ev.arguments || {}, null, 2))}</pre>
          <div class="ai-tool-out-slot"></div>
        </div>`;
      turn.toolList.appendChild(item);
      turn.toolCards.set(cid, item);
    }
    scrollAiToBottom();
    return;
  }

  if (type === "tool_result") {
    const cid = ev.call_id;
    let item = turn.toolCards.get(cid);
    if (!item) {
      item = document.createElement("details");
      item.className = "ai-tool-card";
      item.innerHTML = `<summary class="ai-tool-sum"><span class="ai-tool-dot"></span><span class="ai-tool-name mono">${escapeHtml(ev.name || "")}</span><span class="ai-tool-brief"></span><span class="ai-tool-meta mono"></span></summary><div class="ai-tool-detail"><div class="ai-tool-out-slot"></div></div>`;
      turn.toolList.appendChild(item);
      turn.toolCards.set(cid, item);
    }
    item.classList.remove("is-running");
    item.classList.add(ev.ok ? "is-ok" : "is-err");
    const briefEl = item.querySelector(".ai-tool-brief");
    const metaEl = item.querySelector(".ai-tool-meta");
    const outSlot = item.querySelector(".ai-tool-out-slot");
    if (briefEl) briefEl.textContent = ev.brief || (ev.ok ? t("ai.toolOk") : t("ai.toolErr"));
    if (metaEl) metaEl.textContent = `${ev.ok ? "✓" : "✕"} ${fmtNum(ev.elapsed_ms, 0)}ms`;
    if (outSlot) {
      outSlot.innerHTML = `<div class="ai-tool-sec-lbl">${escapeHtml(t("ai.toolOut"))}</div><pre class="mono">${escapeHtml(JSON.stringify(ev.data || {}, null, 2).slice(0, 2600))}</pre>`;
    }
    scrollAiToBottom();
    return;
  }

  if (type === "approval_required") {
    renderApprovalCard(turn, ev);
    return;
  }

  if (type === "ui_refresh") {
    triggerHmiRefreshAfterMutation();
    return;
  }

  if (type === "delta") {
    turn.rawText += String(ev.text || "");
    turn.mdBody.innerHTML = renderAiMarkdown(turn.rawText);
    scrollAiToBottom();
    return;
  }

  if (type === "cancelled") {
    turn.status = "cancelled";
    turn.collapsed = true;
    renderTurnStepBox(turn);
    return;
  }

  if (type === "error") {
    turn.status = "error";
    turn.collapsed = true;
    renderTurnStepBox(turn);
    const errDiv = document.createElement("div");
    errDiv.className = "ai-err-banner";
    errDiv.textContent = ev.message || "AI 请求失败";
    turn.mdBody.appendChild(errDiv);
    if (ev.task_record) {
      turn.finalRecord = ev.task_record;
      upsertLocalHistoryRecord(ev.task_record);
    }
    finalizeTurnFooter(turn);
    scrollAiToBottom();
    return;
  }

  if (type === "done") {
    if (ev.awaiting_approval) {
      if (ev.task_record) upsertLocalHistoryRecord(ev.task_record);
      return;
    }
    turn.status = ev.cancelled ? "cancelled" : (turn.status === "error" ? "error" : "done");
    turn.percent = 100;
    turn.collapsed = true;
    turn.steers.forEach((s) => { s.status = turn.status === "done" ? "done" : "cancelled"; });
    renderTurnStepBox(turn);

    const rec = ev.task_record || {
      task_id: turn.taskId || `t_${Date.now()}`,
      session_id: AIAssistantState.sessionId,
      prompt: turn.promptText,
      steers: turn.steers,
      status: turn.status,
      model: turn.modelEl?.textContent || "",
      reply: turn.rawText,
      created_at: Date.now()
    };
    turn.finalRecord = rec;
    upsertLocalHistoryRecord(rec);
    finalizeTurnFooter(turn);

    // 完成后自动将最新结果载入独立「结果」页，分屏下同步展示，单页下可一键切看或有 HTML 时自动切看
    AIAssistantState.selectedTaskId = rec.task_id;
    AIAssistantState.resultShowSource = false;
    renderAiResultPane(rec);
    renderAiHistorySidebar(false);
    if (turn.status === "done" && extractAiEmbeddedHtml(rec.reply || "") && AIAssistantState.activeTab === "log") {
      switchAiTab("result");
    }
    scrollAiToBottom();
  }
}

async function consumeAiSseStream(url, body, turn) {
  AIAssistantState.activeTurn = turn;
  setAiBusy(true);
  const ctrl = new AbortController();
  AIAssistantState.abortCtrl = ctrl;
  try {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body),
      signal: ctrl.signal
    });
    if (!resp.ok || !resp.body) {
      const txt = await resp.text().catch(() => "");
      handleAiStreamEvent({ type: "error", message: txt || `HTTP ${resp.status}` }, turn);
      return;
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (const block of parts) {
        const line = block.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        try {
          handleAiStreamEvent(JSON.parse(line.slice(5).trim()), turn);
        } catch (_e) {}
      }
    }
    if (buf.trim().startsWith("data:")) {
      try {
        handleAiStreamEvent(JSON.parse(buf.trim().slice(5).trim()), turn);
      } catch (_e) {}
    }
  } catch (err) {
    if (err && err.name === "AbortError") {
      handleAiStreamEvent({ type: "cancelled" }, turn);
    } else {
      handleAiStreamEvent({ type: "error", message: String(err?.message || err) }, turn);
    }
  } finally {
    AIAssistantState.abortCtrl = null;
    AIAssistantState.activeTaskId = "";
    AIAssistantState.activeTurn = null;
    setAiBusy(false);
    flushNextAiQueueItem();
  }
}

async function runAiPromptNow(msg) {
  if (AIAssistantState.activeTab === "result") switchAiTab("log");
  appendUserBubble(msg);
  const turn = createAssistantTurnCard(msg);
  await consumeAiSseStream(
    "/api/ai/chat",
    {
      session_id: AIAssistantState.sessionId,
      message: msg,
      page: AGCState.page || "wallboard",
      lang: currentLang()
    },
    turn
  );
}

async function handleSubmitPrompt(rawText) {
  const msg = String(rawText || "").trim();
  if (!msg) return;
  const inp = document.getElementById("aiInput");
  if (inp && rawText === inp.value) {
    inp.value = "";
    AIAssistantState.inputHistIndex = -1;
  }
  // 正在执行任务时，新指令自动进入等候序列托盘，支持多条排队、上下移、编辑、删除与热插入！
  if (AIAssistantState.busy) {
    enqueueAiPrompt(msg);
    return;
  }
  await runAiPromptNow(msg);
}

async function cancelCurrentAiTask() {
  if (!AIAssistantState.busy) return;
  try {
    await apiPost("/api/ai/cancel", {
      session_id: AIAssistantState.sessionId,
      task_id: AIAssistantState.activeTaskId
    });
  } catch (_e) {}
  if (AIAssistantState.abortCtrl) AIAssistantState.abortCtrl.abort();
}

// =========================================================================
// 8. 开关弹窗、三语刷新与全部事件绑定
// =========================================================================
function toggleAiAssistant(forceOpen = null) {
  const panel = document.getElementById("aiAssistantPanel");
  const btn = document.getElementById("topbarAiAssistantBtn");
  if (!panel) return;
  const next = forceOpen === null ? !AIAssistantState.open : Boolean(forceOpen);
  AIAssistantState.open = next;
  panel.hidden = !next;
  btn?.classList.toggle("is-active", next);
  if (next) {
    restoreAiPanelRect();
    applyAiSbLayout();
    syncAiSplitCapability();
    updateAiContextStrip();
    refreshAiConfigAndPresets();
    refreshAiHistoryFromServer();
    renderAiWelcomeIfEmpty();
    requestAnimationFrame(() => document.getElementById("aiInput")?.focus());
  }
}

function syncAiAssistantI18n() {
  if (AIAssistantState.config) renderAiConfigUi(AIAssistantState.config);
  updateAiContextStrip();
  applyAiSbLayout();
  renderAiHistorySidebar(true);
  renderAiQueue();
  if (!AIAssistantState.hasMessages) renderAiWelcomeIfEmpty();
  const sel = getSelectedAiRecord();
  if (sel) renderAiResultPane(sel);
  apiGet(`/api/ai/presets?lang=${encodeURIComponent(currentLang())}`)
    .then((res) => {
      if (res && Array.isArray(res.presets)) {
        AIAssistantState.presets = res.presets;
        renderAiPresetBar();
      }
    })
    .catch(() => {});
}

function bindAiAssistantEvents() {
  document.getElementById("topbarAiAssistantBtn")?.addEventListener("click", () => toggleAiAssistant());
  document.getElementById("aiCloseBtn")?.addEventListener("click", () => toggleAiAssistant(false));

  document.getElementById("aiExpandBtn")?.addEventListener("click", () => {
    const panel = document.getElementById("aiAssistantPanel");
    if (!panel) return;
    AIAssistantState.expanded = !AIAssistantState.expanded;
    panel.classList.toggle("is-expanded", AIAssistantState.expanded);
    if (!AIAssistantState.expanded) restoreAiPanelRect();
    syncAiSplitCapability();
    applyAiSbLayout();
  });

  // 独立会话 ID 切换（同机多人快速隔离测试）
  document.getElementById("aiSessionPill")?.addEventListener("click", async () => {
    const nid = `u_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
    AIAssistantState.sessionId = nid;
    try { localStorage.setItem("agcAiSessionId", nid); } catch (_e) {}
    AIAssistantState.history = [];
    AIAssistantState.selectedTaskId = "";
    AIAssistantState.hasMessages = false;
    updateAiContextStrip();
    renderAiWelcomeIfEmpty();
    renderAiResultPane(null);
    renderAiHistorySidebar(true);
    showToast(`Session: ${nid}`, "info");
  });

  // 左侧历史栏开关、悬浮/内嵌、拖拽调宽、筛选与右键菜单
  document.getElementById("aiSbToggleBtn")?.addEventListener("click", () => {
    AIAssistantState.sbOpen = !AIAssistantState.sbOpen;
    try { localStorage.setItem("agcAiSbOpen", AIAssistantState.sbOpen ? "1" : "0"); } catch (_e) {}
    applyAiSbLayout();
  });
  document.getElementById("aiSbCloseBtn")?.addEventListener("click", () => {
    AIAssistantState.sbOpen = false;
    try { localStorage.setItem("agcAiSbOpen", "0"); } catch (_e) {}
    applyAiSbLayout();
  });
  document.getElementById("aiSbBackdrop")?.addEventListener("click", () => {
    AIAssistantState.sbOpen = false;
    applyAiSbLayout();
  });
  document.getElementById("aiSbModeBtn")?.addEventListener("click", () => {
    AIAssistantState.sbMode = AIAssistantState.sbMode === "docked" ? "floating" : "docked";
    try { localStorage.setItem("agcAiSbMode", AIAssistantState.sbMode); } catch (_e) {}
    applyAiSbLayout();
  });
  document.getElementById("aiSbSearch")?.addEventListener("input", () => renderAiHistorySidebar(true));
  document.getElementById("aiSbTimeFilter")?.addEventListener("change", () => renderAiHistorySidebar(true));
  document.getElementById("aiSbStatusFilter")?.addEventListener("change", () => renderAiHistorySidebar(true));
  document.getElementById("aiSbResetFilterBtn")?.addEventListener("click", () => {
    const s = document.getElementById("aiSbSearch");
    const tf = document.getElementById("aiSbTimeFilter");
    const sf = document.getElementById("aiSbStatusFilter");
    if (s) s.value = "";
    if (tf) tf.value = "all";
    if (sf) sf.value = "all";
    renderAiHistorySidebar(true);
  });
  document.getElementById("aiHistSidebar")?.addEventListener("contextmenu", (ev) => openAiCtxMenu(ev, null));
  document.getElementById("aiSbList")?.addEventListener("scroll", () => syncAiSbIndicator(true), { passive: true });

  // 侧栏拖拽调宽
  const sbRsz = document.getElementById("aiSbResizer");
  if (sbRsz) {
    let dragging = false, sx = 0, sw = AIAssistantState.sbWidth;
    sbRsz.addEventListener("mousedown", (ev) => {
      dragging = true;
      sx = ev.clientX;
      sw = AIAssistantState.sbWidth;
      sbRsz.classList.add("is-dragging");
      document.body.classList.add("is-ai-resizing");
      ev.preventDefault();
    });
    window.addEventListener("mousemove", (ev) => {
      if (!dragging) return;
      AIAssistantState.sbWidth = Math.max(176, Math.min(360, Math.round(sw + (ev.clientX - sx))));
      document.getElementById("aiAssistantPanel")?.style.setProperty("--ai-sb-w", `${AIAssistantState.sbWidth}px`);
    });
    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      sbRsz.classList.remove("is-dragging");
      document.body.classList.remove("is-ai-resizing");
      try { localStorage.setItem("agcAiSbW", String(AIAssistantState.sbWidth)); } catch (_e) {}
      syncAiSbIndicator(true);
    });
    sbRsz.addEventListener("dblclick", () => {
      AIAssistantState.sbWidth = 224;
      try { localStorage.setItem("agcAiSbW", "224"); } catch (_e) {}
      applyAiSbLayout();
    });
  }

  // 右键菜单项
  document.getElementById("aiCtxReuse")?.addEventListener("click", () => {
    const it = AIAssistantState.ctxTargetTask;
    closeAiCtxMenu();
    if (!it || !it.prompt) return;
    const inp = document.getElementById("aiInput");
    if (inp) { inp.value = it.prompt; inp.focus(); }
  });
  document.getElementById("aiCtxDelOne")?.addEventListener("click", async () => {
    const it = AIAssistantState.ctxTargetTask;
    closeAiCtxMenu();
    if (!it || it.status === "working") return;
    const ok = await confirmDanger({
      title: t("ai.ctxDeleteOne"),
      target: (it.prompt || "").slice(0, 48),
      message: t("ai.confirmDeleteOne"),
      confirmText: t("action.confirm")
    });
    if (ok) await deleteAiHistoryTasks([it.task_id]);
  });
  document.getElementById("aiCtxDelFiltered")?.addEventListener("click", async () => {
    closeAiCtxMenu();
    const { items } = getFilteredAiHistory();
    const ids = items.filter((x) => x.status !== "working").map((x) => x.task_id);
    if (!ids.length) return;
    const ok = await confirmDanger({
      title: t("ai.ctxDeleteFiltered"),
      target: `${ids.length} items`,
      message: t("ai.confirmDeleteFiltered"),
      confirmText: t("action.confirm")
    });
    if (ok) await deleteAiHistoryTasks(ids);
  });
  document.getElementById("aiCtxClearAll")?.addEventListener("click", async () => {
    closeAiCtxMenu();
    const ok = await confirmDanger({
      title: t("ai.ctxClearAll"),
      target: AIAssistantState.sessionId,
      message: t("ai.confirmClearAll"),
      confirmText: t("action.confirm")
    });
    if (ok) await clearAiAllHistory();
  });
  document.addEventListener("click", closeAiCtxMenu);

  // 分页栏与宽屏分屏分隔条
  document.getElementById("aiTabLog")?.addEventListener("click", () => switchAiTab("log"));
  document.getElementById("aiTabResult")?.addEventListener("click", () => switchAiTab("result"));
  document.getElementById("aiTabSplit")?.addEventListener("click", () => switchAiTab(AIAssistantState.activeTab === "split" ? "result" : "split"));

  const spRsz = document.getElementById("aiSplitResizer");
  const stBody = document.getElementById("aiStageBody");
  if (spRsz && stBody) {
    let dragging = false;
    spRsz.addEventListener("mousedown", (ev) => {
      if (AIAssistantState.activeTab !== "split") return;
      dragging = true;
      spRsz.classList.add("is-dragging");
      document.body.classList.add("is-ai-resizing");
      ev.preventDefault();
    });
    window.addEventListener("mousemove", (ev) => {
      if (!dragging) return;
      const r = stBody.getBoundingClientRect();
      if (r.width <= 0) return;
      const pct = Math.max(28, Math.min(70, ((ev.clientX - r.left) / r.width) * 100));
      document.getElementById("aiAssistantPanel")?.style.setProperty("--ai-split-w", `${pct.toFixed(1)}%`);
    });
    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      spRsz.classList.remove("is-dragging");
      document.body.classList.remove("is-ai-resizing");
    });
    spRsz.addEventListener("dblclick", () => {
      document.getElementById("aiAssistantPanel")?.style.setProperty("--ai-split-w", "45%");
    });
  }

  // 结果页工具栏
  document.getElementById("aiResPrevBtn")?.addEventListener("click", () => stepAiResult(-1));
  document.getElementById("aiResNextBtn")?.addEventListener("click", () => stepAiResult(1));
  document.getElementById("aiResModeBtn")?.addEventListener("click", () => {
    AIAssistantState.resultShowSource = !AIAssistantState.resultShowSource;
    renderAiResultPane(getSelectedAiRecord());
  });
  document.getElementById("aiResCopyBtn")?.addEventListener("click", (ev) => {
    const rec = getSelectedAiRecord();
    if (rec) aiCopyText(rec.reply || "", ev.currentTarget);
  });
  document.getElementById("aiResPrintBtn")?.addEventListener("click", () => {
    const iframe = document.querySelector("#aiResultViewport iframe.ai-result-iframe");
    if (iframe && iframe.contentWindow) {
      try { iframe.contentWindow.focus(); iframe.contentWindow.print(); return; } catch (_e) {}
    }
    const rec = getSelectedAiRecord();
    if (!rec) return;
    const w = window.open("", "_blank");
    if (!w) return;
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${escapeHtml(rec.prompt || "AI Report")}</title><style>body{font-family:"Microsoft YaHei",sans-serif;padding:20px;line-height:1.6}table{border-collapse:collapse;width:100%}th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}</style></head><body><h2>${escapeHtml(rec.prompt || "")}</h2>${renderAiMarkdown(rec.reply || "")}</body></html>`);
    w.document.close();
    w.print();
  });
  document.getElementById("aiResDownloadBtn")?.addEventListener("click", () => {
    const rec = getSelectedAiRecord();
    if (!rec) return;
    const embed = extractAiEmbeddedHtml(rec.reply || "");
    const content = embed ? embed.html : `# ${rec.prompt || "AI Result"}\n\n${rec.reply || ""}`;
    const fname = embed ? embed.filename : `agc-ai-${rec.task_id || "result"}.md`;
    const blob = new Blob([content], { type: embed ? "text/html;charset=utf-8" : "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = fname;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  });

  // 等候队列折叠与回到底部 + 代码块复制委托
  document.getElementById("aiQueueHead")?.addEventListener("click", () => {
    AIAssistantState.queueCollapsed = !AIAssistantState.queueCollapsed;
    renderAiQueue();
  });
  document.getElementById("aiMessages")?.addEventListener("scroll", updateAiScrollBottomBtn, { passive: true });
  document.getElementById("aiScrollBottomBtn")?.addEventListener("click", () => scrollAiToBottom(true));
  const delegateCopy = (ev) => {
    const btn = ev.target?.closest?.(".ai-code-copy-btn");
    if (!btn) return;
    const code = btn.parentElement?.querySelector("code")?.textContent || "";
    aiCopyText(code, btn);
  };
  document.getElementById("aiMessages")?.addEventListener("click", delegateCopy);
  document.getElementById("aiResultViewport")?.addEventListener("click", delegateCopy);

  // 配置面板
  document.getElementById("aiConfigToggleBtn")?.addEventListener("click", () => {
    const drawer = document.getElementById("aiConfigDrawer");
    if (!drawer) return;
    drawer.hidden = !drawer.hidden;
    if (!drawer.hidden) refreshAiConfigAndPresets();
  });
  document.getElementById("aiCfgModelSel")?.addEventListener("change", (ev) => {
    const wrap = document.getElementById("aiCfgCustomModelWrap");
    if (wrap) wrap.hidden = ev.target.value !== "__custom__";
  });
  const collectCfgPayload = () => {
    const sel = document.getElementById("aiCfgModelSel")?.value || "deepseek-chat";
    const model = sel === "__custom__" ? (document.getElementById("aiCfgCustomModel")?.value || "").trim() : sel;
    return {
      base_url: (document.getElementById("aiCfgBaseUrl")?.value || "").trim(),
      model,
      api_key: (document.getElementById("aiCfgApiKey")?.value || "").trim(),
      max_steps: Number(document.getElementById("aiCfgMaxSteps")?.value || 8),
      temperature: Number(document.getElementById("aiCfgTemp")?.value || 0.2)
    };
  };
  document.getElementById("aiCfgSaveBtn")?.addEventListener("click", async () => {
    const statusEl = document.getElementById("aiCfgStatusMsg");
    try {
      const res = await apiPost("/api/ai/config", collectCfgPayload());
      if (res.config) renderAiConfigUi(res.config);
      if (statusEl) { statusEl.textContent = t("ai.cfgSaved"); statusEl.className = "ai-cfg-status is-ok"; }
      showToast(t("ai.cfgSaved"), "ok");
    } catch (err) {
      if (statusEl) { statusEl.textContent = String(err.message || err); statusEl.className = "ai-cfg-status is-err"; }
    }
  });
  document.getElementById("aiCfgClearKeyBtn")?.addEventListener("click", async () => {
    try {
      const res = await apiPost("/api/ai/config", { clear_api_key: true });
      if (res.config) renderAiConfigUi(res.config);
    } catch (err) {
      showToast(String(err.message || err), "error");
    }
  });
  document.getElementById("aiCfgTestBtn")?.addEventListener("click", async () => {
    const statusEl = document.getElementById("aiCfgStatusMsg");
    if (statusEl) { statusEl.textContent = t("ai.cfgTesting"); statusEl.className = "ai-cfg-status"; }
    try {
      const res = await apiPost("/api/ai/test", collectCfgPayload());
      if (statusEl) {
        statusEl.textContent = res.ok ? `✓ ${res.model} (${res.latency_ms}ms)` : `✕ ${res.error || "失败"}`;
        statusEl.className = `ai-cfg-status ${res.ok ? "is-ok" : "is-err"}`;
      }
    } catch (err) {
      if (statusEl) { statusEl.textContent = `✕ ${err.message || err}`; statusEl.className = "ai-cfg-status is-err"; }
    }
  });

  // 顶栏清空历史（带确认保护）
  document.getElementById("aiClearBtn")?.addEventListener("click", async () => {
    const ok = await confirmDanger({
      title: t("ai.ctxClearAll"),
      target: AIAssistantState.sessionId,
      message: t("ai.confirmClearAll"),
      confirmText: t("action.confirm")
    });
    if (ok) await clearAiAllHistory();
  });

  // 发送 / 停止 / 键盘历史上下翻阅
  document.getElementById("aiSendBtn")?.addEventListener("click", () => {
    handleSubmitPrompt(document.getElementById("aiInput")?.value || "");
  });
  document.getElementById("aiStopBtn")?.addEventListener("click", () => cancelCurrentAiTask());
  const aiInp = document.getElementById("aiInput");
  aiInp?.addEventListener("input", () => { AIAssistantState.inputHistIndex = -1; });
  aiInp?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      handleSubmitPrompt(aiInp.value);
      return;
    }
    if ((ev.key === "ArrowUp" || ev.key === "ArrowDown") && !ev.shiftKey && !ev.ctrlKey && !ev.altKey) {
      const prompts = AIAssistantState.history.map((x) => x.prompt).filter(Boolean).reverse();
      if (!prompts.length) return;
      if (ev.key === "ArrowUp") {
        if (AIAssistantState.inputHistIndex === -1) {
          if (aiInp.value.slice(0, aiInp.selectionStart).includes("\n")) return;
          AIAssistantState.inputHistDraft = aiInp.value;
          AIAssistantState.inputHistSnap = prompts;
          AIAssistantState.inputHistIndex = prompts.length - 1;
        } else if (AIAssistantState.inputHistIndex > 0) {
          AIAssistantState.inputHistIndex -= 1;
        }
        ev.preventDefault();
        aiInp.value = AIAssistantState.inputHistSnap[AIAssistantState.inputHistIndex] || "";
      } else if (ev.key === "ArrowDown" && AIAssistantState.inputHistIndex !== -1) {
        ev.preventDefault();
        if (AIAssistantState.inputHistIndex < AIAssistantState.inputHistSnap.length - 1) {
          AIAssistantState.inputHistIndex += 1;
          aiInp.value = AIAssistantState.inputHistSnap[AIAssistantState.inputHistIndex] || "";
        } else {
          AIAssistantState.inputHistIndex = -1;
          aiInp.value = AIAssistantState.inputHistDraft;
        }
      }
    }
  });

  // 全局快捷键：Ctrl+K 开关弹窗，Alt+1/2/S 切页/分屏，Alt+←/→ 上下份结果，Esc 关闭
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      toggleAiAssistant();
      return;
    }
    if (!AIAssistantState.open) return;
    if (ev.key === "Escape") {
      closeAiCtxMenu();
      const dangerDlg = document.getElementById("dangerConfirmDialog");
      if (dangerDlg && dangerDlg.open) return;
      toggleAiAssistant(false);
      return;
    }
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey) {
      if (ev.key === "1") { ev.preventDefault(); switchAiTab("log"); }
      else if (ev.key === "2") { ev.preventDefault(); switchAiTab("result"); }
      else if (ev.key.toLowerCase() === "s" && canAiSplit()) {
        ev.preventDefault();
        switchAiTab(AIAssistantState.activeTab === "split" ? "result" : "split");
      } else if (ev.key === "ArrowLeft") { ev.preventDefault(); stepAiResult(-1); }
      else if (ev.key === "ArrowRight") { ev.preventDefault(); stepAiResult(1); }
    }
  });

  initAiWindowMoveAndResize();
  refreshAiConfigAndPresets();
  setInterval(() => {
    if (AIAssistantState.open) updateAiContextStrip();
  }, 3000);
}
