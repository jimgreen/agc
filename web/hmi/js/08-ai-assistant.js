// 秦岭微电网 AGC DeepSeek + Agent Harness 交互式 AI 助手弹窗

const AIAssistantState = {
  open: false,
  expanded: false,
  busy: false,
  sessionId: (() => {
    try {
      const k = localStorage.getItem("agcAiSessionId");
      if (k) return k;
      const nid = `s_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
      localStorage.setItem("agcAiSessionId", nid);
      return nid;
    } catch (_e) {
      return `s_${Date.now().toString(36)}`;
    }
  })(),
  config: null,
  presets: [],
  abortCtrl: null,
  hasMessages: false,
  dragPos: null
};

const AI_PRESET_ICONS = {
  shield: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
  layers: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
  zap: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
  wind: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><path d="M9.59 4.59A2 2 0 1 1 11 8H2m10.59 11.41A2 2 0 1 0 14 16H2m15.73-8.27A2.5 2.5 0 1 1 19.5 12H2"/></svg>',
  activity: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>',
  sliders: '<svg class="ui-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>'
};

// 安全轻量 Markdown 渲染（先全量 HTML 转义，再解析表格、代码块、标题、列表与强调）
function renderAiMarkdown(src) {
  const raw = String(src || "").replace(/\r\n/g, "\n");
  if (!raw.trim()) return "";

  const codeBlocks = [];
  let text = raw.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_m, lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre class="ai-code-block"><code>${escapeHtml(code.replace(/\n$/, ""))}</code></pre>`);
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
      const idx = Number(trimmed.match(/\d+/)[0]);
      out.push(codeBlocks[idx] || "");
      i += 1;
      continue;
    }

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Markdown 表格识别（表头行 + 分隔行）
    if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const parseRow = (ln) =>
        ln.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
      const headers = parseRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().includes("|") && !lines[i].trim().startsWith("#")) {
        rows.push(parseRow(lines[i]));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${inlineFmt(h)}</th>`).join("");
      const tbHtml = rows
        .map((r) => `<tr>${headers.map((_h, cIdx) => `<td>${inlineFmt(r[cIdx] ?? "")}</td>`).join("")}</tr>`)
        .join("");
      out.push(`<div class="ai-md-table-wrap"><table class="data-table ai-md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`);
      continue;
    }

    // 标题
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const lvl = Math.min(4, hMatch[1].length + 1);
      out.push(`<h${lvl} class="ai-md-h">${inlineFmt(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    // 引用块
    if (trimmed.startsWith("> ")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith("> ")) {
        qLines.push(inlineFmt(lines[i].trim().slice(2)));
        i += 1;
      }
      out.push(`<blockquote class="ai-md-quote">${qLines.join("<br/>")}</blockquote>`);
      continue;
    }

    // 无序列表
    if (/^[-*•]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFmt(lines[i].trim().replace(/^[-*•]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ul class="ai-md-list">${items.join("")}</ul>`);
      continue;
    }

    // 有序列表
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFmt(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ol class="ai-md-list">${items.join("")}</ol>`);
      continue;
    }

    // 普通段落
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s+|[-*•]\s+|\d+\.\s+|>\s+|\u0000CODEBLOCK_)/.test(lines[i].trim()) &&
      !(lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      pLines.push(inlineFmt(lines[i].trim()));
      i += 1;
    }
    out.push(`<p class="ai-md-p">${pLines.join("<br/>")}</p>`);
  }

  return out.join("");
}

function updateAiContextStrip() {
  const snap = AGCState.snapshot || {};
  const st = snap.agc_status || {};
  const ev = snap.evaluation || {};
  const latest = snap.latest_strategy || {};

  const modeEl = document.getElementById("aiCtxMode");
  const cycEl = document.getElementById("aiCtxCycle");
  const evalEl = document.getElementById("aiCtxEval");
  if (modeEl) {
    const lm = st.loop_mode === "closed" ? t("mode.closed") : t("mode.open");
    const autoTxt = st.auto_enabled ? t("state.running") : t("state.stopped");
    modeEl.textContent = `${lm} · ${autoTxt}`;
  }
  if (cycEl) cycEl.textContent = `#${latest.cycle ?? st.cycle ?? 0}`;
  if (evalEl) {
    evalEl.textContent = ev.grade ? `${ev.grade} (${fmtNum(ev.score, 1)})` : "—";
  }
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
  if (topDot) {
    topDot.classList.toggle("is-live", isDeepSeek);
  }
  if (toolsEl && cfg.tool_count) {
    toolsEl.textContent = `${cfg.tool_count} MCP`;
  }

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
    const known = ["deepseek-chat", "deepseek-reasoner"];
    if (known.includes(cfg.model)) {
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
      if (AIAssistantState.busy) return;
      const hit = AIAssistantState.presets.find((x) => x.id === btn.dataset.aiPreset);
      if (hit) sendAiPrompt(hit.prompt);
    });
  });
}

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

function scrollAiToBottom() {
  const box = document.getElementById("aiMessages");
  if (box) box.scrollTop = box.scrollHeight;
}

function setAiBusy(busy) {
  AIAssistantState.busy = busy;
  const sendBtn = document.getElementById("aiSendBtn");
  const stopBtn = document.getElementById("aiStopBtn");
  const inp = document.getElementById("aiInput");
  if (sendBtn) sendBtn.hidden = busy;
  if (stopBtn) stopBtn.hidden = !busy;
  if (inp) inp.disabled = busy;
  document.querySelectorAll(".ai-preset-chip").forEach((b) => {
    b.disabled = busy;
  });
}

function appendUserMessage(text) {
  const box = document.getElementById("aiMessages");
  if (!box) return;
  if (!AIAssistantState.hasMessages) {
    box.innerHTML = "";
    AIAssistantState.hasMessages = true;
  }
  const el = document.createElement("div");
  el.className = "ai-msg is-user";
  el.innerHTML = `<div class="ai-bubble">${escapeHtml(text).replace(/\n/g, "<br/>")}</div>`;
  box.appendChild(el);
  scrollAiToBottom();
}

function createAssistantTurnCard() {
  const box = document.getElementById("aiMessages");
  if (!AIAssistantState.hasMessages && box) {
    box.innerHTML = "";
    AIAssistantState.hasMessages = true;
  }
  const wrap = document.createElement("div");
  wrap.className = "ai-msg is-assistant";
  wrap.innerHTML = `
    <div class="ai-bubble">
      <div class="ai-turn-status" hidden><span class="ai-spinner"></span><span class="ai-status-text"></span></div>
      <details class="ai-reasoning-box" hidden>
        <summary>${escapeHtml(t("ai.thinking"))}</summary>
        <div class="ai-reasoning-body mono"></div>
      </details>
      <div class="ai-tool-list"></div>
      <div class="ai-approval-slot"></div>
      <div class="ai-md-body"></div>
      <div class="ai-quick-jumps" hidden></div>
    </div>`;
  box?.appendChild(wrap);
  scrollAiToBottom();

  return {
    el: wrap,
    statusRow: wrap.querySelector(".ai-turn-status"),
    statusText: wrap.querySelector(".ai-status-text"),
    reasoningBox: wrap.querySelector(".ai-reasoning-box"),
    reasoningBody: wrap.querySelector(".ai-reasoning-body"),
    toolList: wrap.querySelector(".ai-tool-list"),
    approvalSlot: wrap.querySelector(".ai-approval-slot"),
    mdBody: wrap.querySelector(".ai-md-body"),
    jumpsRow: wrap.querySelector(".ai-quick-jumps"),
    toolCards: new Map(),
    rawText: "",
    rawReasoning: "",
    usedTools: new Set()
  };
}

function attachSuggestedJumps(turn) {
  const pages = [];
  const used = turn.usedTools;
  const txt = turn.rawText || "";
  if (used.has("agc_sim_compare_scenarios") || used.has("agc_sim_preview_strategy") || used.has("agc_monitor_get_agc_status") || /方案|预演|AGC 控制/.test(txt)) {
    pages.push({ page: "agc-control", label: t("ai.jumpAgc") });
  }
  if (used.has("agc_dev_list_configs") || used.has("agc_dev_manage_curve") || /设备配置|96 点/.test(txt)) {
    pages.push({ page: "device-config", label: t("ai.jumpDev") });
  }
  if (used.has("agc_monitor_query_measurements") || /实时量测|坏数据/.test(txt)) {
    pages.push({ page: "measurements", label: t("ai.jumpMeas") });
  }
  if (used.has("agc_cmd_list_commands") || used.has("agc_cmd_execute_manual") || /指令|回执/.test(txt)) {
    pages.push({ page: "commands", label: t("ai.jumpCmd") });
  }
  if (!pages.length) return;
  turn.jumpsRow.innerHTML = pages
    .slice(0, 3)
    .map((p) => `<button type="button" class="btn btn-xs ai-jump-btn" data-ai-jump="${p.page}">${escapeHtml(p.label)} →</button>`)
    .join("");
  turn.jumpsRow.hidden = false;
  turn.jumpsRow.querySelectorAll("[data-ai-jump]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (typeof switchPage === "function") switchPage(btn.dataset.aiJump, { syncHash: true });
    });
  });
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
  const argsJson = JSON.stringify(ev.arguments || {}, null, 2);
  card.innerHTML = `
    <div class="ai-approval-head">
      <span class="badge badge-danger">${escapeHtml(t("ai.approvalBadge"))}</span>
      <strong class="mono">${escapeHtml(ev.tool || "")}</strong>
    </div>
    <div class="ai-approval-action">${escapeHtml(ev.action || ev.title || "")}</div>
    <div class="ai-approval-impact">${escapeHtml(ev.impact || "")}</div>
    <pre class="ai-approval-args mono">${escapeHtml(argsJson)}</pre>
    <div class="ai-approval-foot">
      <button type="button" class="btn btn-xs" data-ap-act="reject">${escapeHtml(t("ai.approvalReject"))}</button>
      <button type="button" class="btn btn-xs btn-danger" data-ap-act="approve">${escapeHtml(t("ai.approvalApprove"))}</button>
    </div>`;

  const rejectBtn = card.querySelector('[data-ap-act="reject"]');
  const approveBtn = card.querySelector('[data-ap-act="approve"]');

  const finalizeState = (approved) => {
    card.classList.add(approved ? "is-approved" : "is-rejected");
    const foot = card.querySelector(".ai-approval-foot");
    if (foot) {
      foot.innerHTML = `<span class="badge ${approved ? "badge-ok" : "badge-neutral"}">${escapeHtml(approved ? t("ai.approvalApproved") : t("ai.approvalRejected"))}</span>`;
    }
  };

  rejectBtn?.addEventListener("click", async () => {
    if (AIAssistantState.busy) return;
    finalizeState(false);
    await consumeAiSseStream("/api/ai/approve", { approval_id: ev.approval_id, approved: false }, turn);
  });

  approveBtn?.addEventListener("click", async () => {
    if (AIAssistantState.busy) return;
    const confirmed = await confirmDanger({
      title: t("ai.approvalConfirmTitle"),
      target: `${ev.tool} · ${ev.action || ""}`,
      message: ev.impact || "",
      confirmText: t("ai.approvalApprove")
    });
    if (!confirmed) return;
    finalizeState(true);
    await consumeAiSseStream("/api/ai/approve", { approval_id: ev.approval_id, approved: true }, turn);
  });

  turn.approvalSlot.appendChild(card);
  scrollAiToBottom();
}

function handleAiStreamEvent(ev, turn) {
  if (!ev || typeof ev !== "object") return;
  const type = ev.type;

  if (type === "meta") {
    if (ev.session_id) {
      AIAssistantState.sessionId = ev.session_id;
      try { localStorage.setItem("agcAiSessionId", ev.session_id); } catch (_e) {}
    }
    return;
  }

  if (type === "status") {
    turn.statusRow.hidden = false;
    turn.statusText.textContent = ev.text || "";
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
      const previewStr = JSON.stringify(ev.data || {}, null, 2).slice(0, 2600);
      outSlot.innerHTML = `<div class="ai-tool-sec-lbl">${escapeHtml(t("ai.toolOut"))}</div><pre class="mono">${escapeHtml(previewStr)}</pre>`;
    }
    scrollAiToBottom();
    return;
  }

  if (type === "approval_required") {
    turn.statusRow.hidden = true;
    renderApprovalCard(turn, ev);
    return;
  }

  if (type === "ui_refresh") {
    triggerHmiRefreshAfterMutation();
    return;
  }

  if (type === "delta") {
    turn.statusRow.hidden = true;
    turn.rawText += String(ev.text || "");
    turn.mdBody.innerHTML = renderAiMarkdown(turn.rawText);
    scrollAiToBottom();
    return;
  }

  if (type === "error") {
    turn.statusRow.hidden = true;
    const errDiv = document.createElement("div");
    errDiv.className = "ai-err-banner";
    errDiv.textContent = ev.message || "AI 请求失败";
    turn.mdBody.appendChild(errDiv);
    scrollAiToBottom();
    return;
  }

  if (type === "done") {
    turn.statusRow.hidden = true;
    if (!ev.awaiting_approval) {
      attachSuggestedJumps(turn);
    }
    scrollAiToBottom();
  }
}

async function consumeAiSseStream(url, body, turn) {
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
          const ev = JSON.parse(line.slice(5).trim());
          handleAiStreamEvent(ev, turn);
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
      turn.statusRow.hidden = true;
    } else {
      handleAiStreamEvent({ type: "error", message: String(err?.message || err) }, turn);
    }
  } finally {
    AIAssistantState.abortCtrl = null;
    setAiBusy(false);
  }
}

async function sendAiPrompt(rawText) {
  const msg = String(rawText || "").trim();
  if (!msg || AIAssistantState.busy) return;
  const inp = document.getElementById("aiInput");
  if (inp) inp.value = "";
  appendUserMessage(msg);
  const turn = createAssistantTurnCard();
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

function toggleAiAssistant(forceOpen = null) {
  const panel = document.getElementById("aiAssistantPanel");
  const btn = document.getElementById("topbarAiAssistantBtn");
  if (!panel) return;
  const next = forceOpen === null ? !AIAssistantState.open : Boolean(forceOpen);
  AIAssistantState.open = next;
  panel.hidden = !next;
  btn?.classList.toggle("is-active", next);
  if (next) {
    updateAiContextStrip();
    refreshAiConfigAndPresets();
    renderAiWelcomeIfEmpty();
    requestAnimationFrame(() => document.getElementById("aiInput")?.focus());
  }
}

function initAiPanelDrag() {
  const panel = document.getElementById("aiAssistantPanel");
  const handle = document.getElementById("aiDragHeader");
  if (!panel || !handle) return;
  let dragging = false;
  let sx = 0;
  let sy = 0;
  let startLeft = 0;
  let startTop = 0;

  handle.addEventListener("mousedown", (ev) => {
    if (ev.target.closest("button") || AIAssistantState.expanded) return;
    dragging = true;
    const rect = panel.getBoundingClientRect();
    sx = ev.clientX;
    sy = ev.clientY;
    startLeft = rect.left;
    startTop = rect.top;
    panel.style.right = "auto";
    panel.style.bottom = "auto";
    panel.style.left = `${startLeft}px`;
    panel.style.top = `${startTop}px`;
    document.body.style.userSelect = "none";
  });

  window.addEventListener("mousemove", (ev) => {
    if (!dragging) return;
    const rect = panel.getBoundingClientRect();
    const maxL = Math.max(8, window.innerWidth - rect.width - 8);
    const maxT = Math.max(44, window.innerHeight - 120);
    const nx = Math.max(8, Math.min(maxL, startLeft + (ev.clientX - sx)));
    const ny = Math.max(44, Math.min(maxT, startTop + (ev.clientY - sy)));
    panel.style.left = `${nx}px`;
    panel.style.top = `${ny}px`;
  });

  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    document.body.style.userSelect = "";
  });
}

function syncAiAssistantI18n() {
  if (AIAssistantState.config) renderAiConfigUi(AIAssistantState.config);
  updateAiContextStrip();
  if (!AIAssistantState.hasMessages) renderAiWelcomeIfEmpty();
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
    if (AIAssistantState.expanded) {
      panel.style.left = "";
      panel.style.top = "";
      panel.style.right = "";
      panel.style.bottom = "";
    }
  });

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
      if (statusEl) {
        statusEl.textContent = t("ai.cfgSaved");
        statusEl.className = "ai-cfg-status is-ok";
      }
      showToast(t("ai.cfgSaved"), "ok");
    } catch (err) {
      if (statusEl) {
        statusEl.textContent = String(err.message || err);
        statusEl.className = "ai-cfg-status is-err";
      }
    }
  });

  document.getElementById("aiCfgClearKeyBtn")?.addEventListener("click", async () => {
    const statusEl = document.getElementById("aiCfgStatusMsg");
    try {
      const res = await apiPost("/api/ai/config", { clear_api_key: true });
      if (res.config) renderAiConfigUi(res.config);
      if (statusEl) {
        statusEl.textContent = t("ai.cfgKeyNone");
        statusEl.className = "ai-cfg-status";
      }
    } catch (err) {
      showToast(String(err.message || err), "error");
    }
  });

  document.getElementById("aiCfgTestBtn")?.addEventListener("click", async () => {
    const statusEl = document.getElementById("aiCfgStatusMsg");
    if (statusEl) {
      statusEl.textContent = t("ai.cfgTesting");
      statusEl.className = "ai-cfg-status";
    }
    try {
      const res = await apiPost("/api/ai/test", collectCfgPayload());
      if (statusEl) {
        statusEl.textContent = res.ok ? `✓ ${res.model} (${res.latency_ms}ms)` : `✕ ${res.error || "失败"}`;
        statusEl.className = `ai-cfg-status ${res.ok ? "is-ok" : "is-err"}`;
      }
    } catch (err) {
      if (statusEl) {
        statusEl.textContent = `✕ ${err.message || err}`;
        statusEl.className = "ai-cfg-status is-err";
      }
    }
  });

  document.getElementById("aiClearBtn")?.addEventListener("click", async () => {
    if (AIAssistantState.busy && AIAssistantState.abortCtrl) AIAssistantState.abortCtrl.abort();
    await apiPost("/api/ai/sessions/reset", { session_id: AIAssistantState.sessionId }).catch(() => {});
    AIAssistantState.hasMessages = false;
    renderAiWelcomeIfEmpty();
    showToast(t("ai.clearDone"), "info");
  });

  document.getElementById("aiSendBtn")?.addEventListener("click", () => {
    sendAiPrompt(document.getElementById("aiInput")?.value || "");
  });

  document.getElementById("aiStopBtn")?.addEventListener("click", () => {
    if (AIAssistantState.abortCtrl) AIAssistantState.abortCtrl.abort();
  });

  document.getElementById("aiInput")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      sendAiPrompt(ev.target.value);
    }
  });

  // 全局快捷键 Ctrl+K 呼出/收起 AI 助手，Esc 收起
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      toggleAiAssistant();
    } else if (ev.key === "Escape" && AIAssistantState.open) {
      const dangerDlg = document.getElementById("dangerConfirmDialog");
      if (dangerDlg && dangerDlg.open) return;
      toggleAiAssistant(false);
    }
  });

  initAiPanelDrag();
  refreshAiConfigAndPresets();
  setInterval(() => {
    if (AIAssistantState.open) updateAiContextStrip();
  }, 3000);
}
