/**
 * 秦岭微电网 AGC 控制系统软件说明书构建工具（实机高清操作截图采集 + 印刷级 PDF 渲染）
 *
 * 用法：
 *   node tools/build_manual.mjs --capture   # 连接本地 8765 服务采集全部 48 张带步骤标注的高清截图
 *   node tools/build_manual.mjs --pdf       # 将 web/hmi/manual/index.html 渲染为正式版 A4 PDF
 */

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT_DIR = path.resolve(__dirname, "..");
const MANUAL_DIR = path.join(ROOT_DIR, "web", "hmi", "manual");
const ASSETS_DIR = path.join(MANUAL_DIR, "assets");
const BASE_URL = process.env.AGC_BASE_URL || "http://127.0.0.1:8765";

function findBrowserBin() {
  const candidates = [
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
  ];
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error("未找到本机 Chrome 或 Edge 可执行文件");
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function launchHeadlessCdp(port = 9234) {
  const bin = findBrowserBin();
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "agc-manual-cdp-"));
  const proc = spawn(
    bin,
    [
      "--headless=new",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      "--hide-scrollbars",
      "--window-size=1920,1080",
      `--remote-debugging-port=${port}`,
      `--user-data-dir=${userDataDir}`,
      "about:blank",
    ],
    { stdio: "ignore" }
  );

  let wsUrl = null;
  for (let i = 0; i < 40; i++) {
    await sleep(200);
    try {
      const list = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json());
      const pageTarget = list.find((t) => t.type === "page" && t.webSocketDebuggerUrl);
      if (pageTarget) {
        wsUrl = pageTarget.webSocketDebuggerUrl;
        break;
      }
    } catch (_e) {}
  }
  if (!wsUrl) {
    proc.kill();
    throw new Error("无头浏览器 CDP 端口连接超时");
  }

  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", reject, { once: true });
  });

  let seq = 1;
  const pending = new Map();
  ws.addEventListener("message", (ev) => {
    const msg = JSON.parse(typeof ev.data === "string" ? ev.data : ev.data.toString());
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      else resolve(msg.result);
    }
  });

  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = seq++;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params }));
    });

  const evalJs = async (expression) => {
    const res = await send("Runtime.evaluate", {
      expression: `(async () => { ${expression} })()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error(`JS Eval Error: ${res.exceptionDetails.text || JSON.stringify(res.exceptionDetails)}`);
    }
    return res.result?.value;
  };

  const close = async () => {
    try { ws.close(); } catch (_e) {}
    try { proc.kill(); } catch (_e) {}
    await sleep(300);
    try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (_e) {}
  };

  return { send, evalJs, close };
}

// 页面内可视化步骤标注辅助函数（在浏览器页面内注入执行）
const INJECT_ANNOTATOR_SCRIPT = `
window.__clearManualNotes = function () {
  document.querySelectorAll('.__manual-note-layer').forEach((el) => el.remove());
};
window.__addManualNotes = function (items) {
  window.__clearManualNotes();
  if (!Array.isArray(items) || !items.length) return;
  const layer = document.createElement('div');
  layer.className = '__manual-note-layer';
  layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483646;font-family:"Inter","Microsoft YaHei",sans-serif;';
  items.forEach((it, idx) => {
    const el = typeof it.sel === 'string' ? document.querySelector(it.sel) : null;
    if (!el) return;
    const r = el.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) return;
    const pad = it.pad ?? 4;
    const color = it.color || '#FF4D4F';
    const box = document.createElement('div');
    const left = Math.max(2, r.left - pad);
    const top = Math.max(2, r.top - pad);
    const width = Math.min(window.innerWidth - left - 2, r.width + pad * 2);
    const height = Math.min(window.innerHeight - top - 2, r.height + pad * 2);
    box.style.cssText = [
      'position:fixed',
      'left:' + left + 'px',
      'top:' + top + 'px',
      'width:' + width + 'px',
      'height:' + height + 'px',
      'border:2.5px solid ' + color,
      'border-radius:10px',
      'box-shadow:0 0 0 3px rgba(255,77,79,0.22), 0 6px 18px rgba(0,0,0,0.38)',
      'box-sizing:border-box'
    ].join(';');
    layer.appendChild(box);

    if (it.text) {
      const tag = document.createElement('div');
      const num = it.num ?? (idx + 1);
      tag.innerHTML = '<span style="display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:999px;background:#fff;color:' + color + ';font-weight:800;font-size:12px;margin-right:6px;flex-shrink:0;">' + num + '</span><span>' + it.text + '</span>';
      tag.style.cssText = [
        'position:fixed',
        'display:inline-flex',
        'align-items:center',
        'padding:4px 11px 4px 6px',
        'border-radius:999px',
        'background:' + color,
        'color:#fff',
        'font-size:12.5px',
        'font-weight:700',
        'letter-spacing:0.01em',
        'white-space:nowrap',
        'box-shadow:0 6px 18px rgba(0,0,0,0.45), 0 0 0 1.5px rgba(255,255,255,0.65)',
        'z-index:2147483647'
      ].join(';');
      layer.appendChild(tag);
      const pos = it.pos || 'top';
      let tx = left;
      let ty = top - 32;
      if (pos === 'bottom' || ty < 6) {
        ty = Math.min(window.innerHeight - 32, top + height + 6);
      }
      if (pos === 'right') {
        tx = Math.min(window.innerWidth - 260, left + width + 8);
        ty = Math.max(6, top + Math.round((height - 28) / 2));
      }
      if (pos === 'left') {
        tx = Math.max(6, left - (tag.offsetWidth || 180) - 8);
        ty = Math.max(6, top + Math.round((height - 28) / 2));
      }
      if (pos === 'inside-top') {
        tx = left + 8;
        ty = top + 8;
      }
      tx = Math.max(6, Math.min(window.innerWidth - (tag.offsetWidth || 200) - 8, tx));
      tag.style.left = tx + 'px';
      tag.style.top = ty + 'px';
    }
  });
  document.body.appendChild(layer);
};
`;

async function captureAllScreenshots() {
  fs.mkdirSync(ASSETS_DIR, { recursive: true });

  // 先确保后端已执行过至少 2 次策略计算，使所有面板/趋势图数据丰满真实
  await fetch(`${BASE_URL}/api/agc/environment`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "reset", recalculate: true }),
  });
  await fetch(`${BASE_URL}/api/agc/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "set_mode", loop_mode: "open" }),
  });
  await fetch(`${BASE_URL}/api/agc/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "calculate_once" }),
  });

  const cdp = await launchHeadlessCdp(9235);
  try {
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1920,
      height: 1080,
      deviceScaleFactor: 1.25,
      mobile: false,
    });

    await cdp.send("Page.navigate", { url: `${BASE_URL}/` });
    await sleep(2400);
    await cdp.evalJs(INJECT_ANNOTATOR_SCRIPT);

    const shot = async (filename, notes = [], waitMs = 450) => {
      await sleep(waitMs);
      await cdp.evalJs(`
        if (!window.__addManualNotes) { ${INJECT_ANNOTATOR_SCRIPT} }
        window.__addManualNotes(${JSON.stringify(notes)});
      `);
      await sleep(160);
      const { data } = await cdp.send("Page.captureScreenshot", {
        format: "jpeg",
        quality: 88,
      });
      const outPath = path.join(ASSETS_DIR, filename);
      fs.writeFileSync(outPath, Buffer.from(data, "base64"));
      await cdp.evalJs(`window.__clearManualNotes && window.__clearManualNotes();`);
      console.log(`[Shot] ${filename} (${Math.round(Buffer.byteLength(data, "base64") / 1024)} KB)`);
    };

    // ==================== 第一部分：18 张全功能界面与弹窗总览图 ====================
    // 1. 大屏主画面
    await cdp.evalJs(`await switchPage('wallboard'); closeAllPopMenus(); closeFloatingSidebar(true);`);
    await shot("01-wallboard-main.jpg", [
      { sel: ".wb-kpi-strip", text: "全站 8 项核心运行 KPI 摘要条", pos: "bottom" },
      { sel: ".wb-card-polar", text: "南极极端气象与源荷耦合舱", pos: "inside-top" },
      { sel: ".wb-card-cockpit", text: "交直流与氢能闭环调控态势主图", pos: "inside-top" },
      { sel: ".wb-card-rank", text: "本周期控制指令增减榜", pos: "inside-top" },
    ], 700);

    // 2. 顶栏与偏好菜单展开（展示 AI 助手入口、说明书入口、下载入口、三语与 16 套主题）
    await cdp.evalJs(`document.getElementById('prefsMenuBtn').click();`);
    await shot("02-topbar-and-prefs.jpg", [
      { sel: ".topbar-status-strip", text: "控制环路 · 运行态 · 周期 · 时钟", pos: "bottom" },
      { sel: "#topbarAiAssistantBtn", text: "AI 助手工作台 (Ctrl+K)", pos: "bottom" },
      { sel: "#topbarManualLink", text: "在线图文说明书入口", pos: "bottom" },
      { sel: "#topbarEmergencyStopBtn", text: "一键紧急停控 (E-Stop)", pos: "bottom" },
      { sel: "#prefsPopover", text: "三语切换 · 16 套风格 · 说明书 HTML/PDF 下载", pos: "left" },
    ], 450);
    await cdp.evalJs(`closeAllPopMenus();`);

    // 3. 高质感侧边栏（内嵌展开态 · 多级目录字号梯度与引导竖线）
    await cdp.evalJs(`await switchPage('overview'); setSidebarMode('embed', true); setSidebarRail(false, true);`);
    await shot("03-sidebar-expanded.jpg", [
      { sel: "#appSidebar", text: "多级目录字号梯度（一级14px加粗 / 二级12px缩进引导线）", pos: "right" },
      { sel: "#sidebarModeGroup", text: "悬浮 / 内嵌双模式切换", pos: "right" },
      { sel: "#sidebarRailToggle", text: "一键收起为 56px 紧凑图标轨", pos: "right" },
    ], 600);

    // 4. 侧边栏 56px 图标轨 + 脱离文档流浮出子菜单
    await cdp.evalJs(`
      setSidebarRail(true, true);
      await new Promise(r => setTimeout(r, 300));
      const grp = document.querySelector('.nav-acc-group[data-acc-group="dispatch"]');
      openSidebarFlyout(grp, grp.querySelector('.nav-acc-head'));
    `);
    await shot("04-sidebar-rail-flyout.jpg", [
      { sel: "#appSidebar", text: "56px 紧凑图标轨（居中防抖）", pos: "right" },
      { sel: "#sidebarFlyout", text: "防裁切浮出子菜单（一级13px / 二级12px分层）", pos: "right" },
    ], 350);
    await cdp.evalJs(`if (typeof hideSidebarFlyout === 'function') hideSidebarFlyout(true); const fl = document.getElementById('sidebarFlyout'); if (fl) fl.hidden = true; setSidebarRail(false, true); setSidebarMode('float', true); closeFloatingSidebar(true);`);

    // 5. 浅色主题（云雾青瓷）
    await cdp.evalJs(`applyThemeChoice('celestial-mist', false);`);
    await shot("05-theme-light-mist.jpg", [
      { sel: ".overview-kpi-bar", text: "浅色主题（云雾青瓷）高对比自适应渲染", pos: "bottom" },
      { sel: ".energy-flow-panel", text: "SVG 潮流图与左右卡片自动适配浅色令牌", pos: "inside-top" },
    ], 550);
    await cdp.evalJs(`applyThemeChoice('celestial-aurora', false);`);

    // 5b. 英文三语实时切换实机效果
    await cdp.evalJs(`document.querySelector('#langSegmented button[data-lang="en-US"]')?.click();`);
    await shot("05b-i18n-english.jpg", [
      { sel: ".topbar-status-strip", text: "一键实时切换英文 (en-US) 全局状态与菜单", pos: "bottom" },
      { sel: ".overview-kpi-bar", text: "全站指标、潮流图与底栏同步多语言翻译", pos: "bottom" },
    ], 550);
    await cdp.evalJs(`document.querySelector('#langSegmented button[data-lang="zh-CN"]')?.click();`);

    // 6. 主页左中右对称三栏全景
    await cdp.evalJs(`document.querySelector('#ovBottomTabs button[data-ov-tab="summary"]').click();`);
    await shot("06-overview-three-col.jpg", [
      { sel: ".overview-kpi-bar", text: "单行 8 栏：5 项电功率 + 3 项实时气象", pos: "bottom" },
      { sel: ".overview-left-panel", text: "左栏：直流与氢能 5 维指标卡（点击下钻）", pos: "inside-top" },
      { sel: ".energy-flow-panel", text: "中栏：交直流与氢能全景动态潮流图", pos: "inside-top" },
      { sel: ".overview-env-panel", text: "右栏：交流与通道 5 维镜像指标卡", pos: "inside-top" },
      { sel: ".overview-bottom-panel", text: "底栏：决策摘要 / 变动指令 / 协同趋势三标签", pos: "inside-top" },
    ], 500);

    // 7. 主页底部协同趋势标签页
    await cdp.evalJs(`document.querySelector('#ovBottomTabs button[data-ov-tab="trend"]').click();`);
    await shot("07-overview-cmd-and-trend.jpg", [
      { sel: "#ovBottomTabs", text: "切换至「源荷储实时协同趋势」分页", pos: "top" },
      { sel: "#ovTrendHeadTools", text: "双轴图例与 15min / 1h / 6h 时间窗", pos: "top" },
      { sel: "#ovPaneTrend", text: "全宽双轴实时功率与 SOC 趋势曲线", pos: "inside-top" },
    ], 500);
    await cdp.evalJs(`document.querySelector('#ovBottomTabs button[data-ov-tab="summary"]').click();`);

    // 8. AGC 控制决策核心页
    await cdp.evalJs(`await switchPage('agc-control'); document.querySelector('#agcDetailTabs button[data-detail-tab="trend"]')?.click();`);
    await shot("08-agc-control-main.jpg", [
      { sel: "#agcEvalGradeBadge", text: "本拍综合评级得分（点击直达评价比选）", pos: "bottom" },
      { sel: "#agcMetricTableWrap", text: "分区统计指标表（新增 Δ调节 列）", pos: "inside-top" },
      { sel: "#agcStrategyTableWrap", text: "受控设备策略表（支持行内切态与周期回放）", pos: "inside-top" },
      { sel: "#agcDetailTabs", text: "综合趋势 / 评价与方案对比 / 控制日志三页签", pos: "top" },
    ], 700);

    // 8b. 控制评价与同断面四方案横向对比页签
    await cdp.evalJs(`document.querySelector('#agcDetailTabs button[data-detail-tab="eval"]')?.click();`);
    await shot("08b-agc-eval-compare.jpg", [
      { sel: "#agcEvalSummaryBox", text: "五维控制评价表（评级、弃电归因、节油减碳、安全带、耗时）", pos: "inside-top" },
      { sel: "#agcScenarioMatrixWrap", text: "同断面四方案并发比选矩阵（高亮最高分 · 一键采纳）", pos: "inside-top" },
      { sel: "#agcDeviceSpreadWrap", text: "逐设备四方案目标功率差异极差表", pos: "inside-top" },
    ], 1100);
    await cdp.evalJs(`document.querySelector('#agcDetailTabs button[data-detail-tab="trend"]')?.click();`);

    // 9. 控制参数弹窗
    await cdp.evalJs(`document.getElementById('openAgcParamsBtn').click();`);
    await shot("09-agc-params-dialog.jpg", [
      { sel: "#agcPresetSelect", text: "内置 3 套策略预设模板一键载入", pos: "bottom" },
      { sel: "#agcParamTabs", text: "运行步长 / 储能保护 / 氢能 / 优化器四维分组", pos: "bottom" },
      { sel: "#saveAgcParamsBtn", text: "保存并持久化整定参数", pos: "top" },
    ], 450);
    await cdp.evalJs(`document.getElementById('agcParamsDialog').close();`);

    // 10. 储能 SOC 降额折线编辑器弹窗
    await cdp.evalJs(`document.getElementById('openDeratingQuickBtn').click();`);
    await shot("10-derating-dialog.jpg", [
      { sel: "#deratingPreviewCanvas", text: "充放电功率上限折线实时可视化预览", pos: "bottom" },
      { sel: "[data-add-derate='chargeDeratingBody']", text: "点击新增自定义 SOC 折点", pos: "top" },
      { sel: "#saveDeratingBtn", text: "校验单调性并保存降额曲线", pos: "top" },
    ], 450);
    await cdp.evalJs(`document.getElementById('deratingDialog').close();`);

    // 11. 受控设备配置工作台
    await cdp.evalJs(`await switchPage('device-config');`);
    await shot("11-device-config-main.jpg", [
      { sel: ".devcfg-topbar", text: "设备组筛选 · 状态统计胶囊 · 保存配置主按钮", pos: "bottom" },
      { sel: "#devCfgTableWrap", text: "29 台设备无边框内嵌编辑（模式 / 上下限 / 步长 / 死区）", pos: "inside-top" },
      { sel: ".devcfg-curve-panel", text: "96 点（15m 粒度）预设曲线涂抹与剪贴板粘贴编辑器", pos: "inside-top" },
    ], 750);

    // 12. 设备配置批量与整站 JSON 方案菜单
    await cdp.evalJs(`document.querySelector('[data-pop-trigger="devCfgBatchPop"]')?.click();`);
    await shot("12-device-config-batch.jpg", [
      { sel: "#devCfgBatchPop", text: "批量切换状态 · 批量步长死区 · 整站 JSON 方案导入/导出", pos: "left" },
    ], 350);
    await cdp.evalJs(`closeAllPopMenus();`);

    // 13. 秦岭站一次接线图交互页
    await cdp.evalJs(`await switchPage('diagram'); await new Promise(r => setTimeout(r, 800)); fitDiagramToViewport();`);
    await shot("13-diagram-interactive.jpg", [
      { sel: ".diagram-toolbar", text: "无级缩放 · 自适应居中 · 潮流箭头与遥测标签图层", pos: "bottom" },
      { sel: "#diagramViewport", text: "秦岭站真实 SVG 拓扑（滚轮缩放 / 拖拽平移 / 点击设备操控）", pos: "inside-top" },
    ], 600);

    // 14. 电网模型浏览器
    await cdp.evalJs(`await switchPage('model');`);
    await shot("14-model-browser.jpg", [
      { sel: "#modelTreeList", text: "设备类型分类导航树与统计计数", pos: "right" },
      { sel: "#modelParamTable", text: "设备静态额定容量、母线归属与模型参数明细", pos: "inside-top" },
    ], 600);

    // 15. 实时量测监控与单点曲线页
    await cdp.evalJs(`
      await switchPage('measurements');
      await new Promise(r => setTimeout(r, 400));
      document.querySelector('#measTableWrap tbody tr')?.click();
    `);
    await shot("15-measurements-page.jpg", [
      { sel: "#measTreeList", text: "按设备类型或单台设备过滤测点", pos: "right" },
      { sel: "#measAbnormalOnly", text: "一键仅看坏数据/越限异常量测", pos: "bottom" },
      { sel: "#measTraceCanvas", text: "点击任意测点行实时联动绘制历史轨迹", pos: "inside-top" },
    ], 600);

    // 16. 控制指令台账页
    await cdp.evalJs(`await switchPage('commands');`);
    await shot("16-commands-page.jpg", [
      { sel: "#cmdKindTabs", text: "遥调 (YT) / 遥控 (YK) 双通道台账切换", pos: "bottom" },
      { sel: "#openManualCmdTopBtn", text: "常驻人工操作下发入口", pos: "bottom" },
      { sel: "#cmdTableWrap", text: "自动与人工指令下发记录、回执确认与轨迹追踪", pos: "inside-top" },
    ], 600);

    // 17. 多维曲线查询与单设备审计页
    await cdp.evalJs(`await switchPage('curves');`);
    await shot("17-curves-audit-page.jpg", [
      { sel: "#curveModeGroup", text: "系统汇总曲线 ⇄ 单设备指令跟踪审计双模式", pos: "bottom" },
      { sel: "#curveMetricList", text: "多指标自由勾选叠加对比", pos: "right" },
      { sel: "#curveQueryCanvas", text: "高精度双轴交互趋势图与下方采样数据表", pos: "inside-top" },
    ], 600);

    // 18. 运行日志叠加系统运行参数弹窗
    await cdp.evalJs(`
      await switchPage('history');
      await new Promise(r => setTimeout(r, 400));
      document.getElementById('openSystemSettingsBtn').click();
    `);
    await shot("18-history-and-sysset.jpg", [
      { sel: "#sysSetTabs", text: "后台运行留存保护 / WEB 前端参数双标签", pos: "bottom" },
      { sel: "#systemSettingsDialog .data-table", text: "刷新周期 · 帧超时 · 回执故障自动退开环阈值", pos: "right" },
      { sel: "#pruneHistoryNowBtn", text: "一键立即清理过期历史数据", pos: "top" },
    ], 550);
    await cdp.evalJs(`document.getElementById('systemSettingsDialog').close();`);

    // ==================== 第二部分：8 大实战示例教学（每一步配专属带编号操作截图，共 26 张） ====================

    // ---------- 示例教学 1：日常接班巡检、开环单次试算与安全切入闭环运行（4 步） ----------
    await cdp.evalJs(`await switchPage('overview');`);
    await shot("tut1-step1.jpg", [
      { sel: ".conn-line", num: 1, text: "确认连接状态「在线 · qinling」无断联告警", pos: "bottom" },
      { sel: ".overview-kpi-bar", num: 2, text: "巡检全站负荷、绿电占比与实时风速/光照/气温", pos: "bottom" },
      { sel: "#ovCardDcBess", num: 3, text: "核查交直流储能 SOC 均处于绿色安全带内", pos: "right" },
    ], 500);

    await cdp.evalJs(`document.getElementById('ovQuickCalcBtn').click();`);
    await shot("tut1-step2.jpg", [
      { sel: "#ovQuickCalcBtn", num: 1, text: "点击「单次计算」在开环模式下执行安全试算", pos: "bottom" },
      { sel: "#ovDecisionList", num: 2, text: "在底部摘要核查新能源、柴发、储能与氢能本拍分配结论", pos: "top" },
    ], 900);

    await cdp.evalJs(`
      await switchPage('agc-control');
      await new Promise(r => setTimeout(r, 400));
      document.querySelector('#agcLoopModeGroup button[data-loop-mode="closed"]')?.click();
    `);
    await shot("tut1-step3.jpg", [
      { sel: "#agcLoopModeGroup", num: 1, text: "试算无误后将控制方式由「开环」切换为「闭环」", pos: "bottom" },
      { sel: "#agcAutoToggleBtn", num: 2, text: "点击「启动实时控制」投入周期自动闭环下发", pos: "bottom" },
      { sel: "#agcMetricTableWrap", num: 3, text: "实时监盘各分类设备实际值向目标值收敛情况", pos: "inside-top" },
    ], 650);

    await cdp.evalJs(`document.getElementById('topbarEmergencyStopBtn').click();`);
    await shot("tut1-step4.jpg", [
      { sel: "#topbarEmergencyStopBtn", num: 1, text: "遇突发异常时点击顶栏常驻「紧急停控」按钮", pos: "bottom" },
      { sel: "#dangerConfirmDialog .modal-card", num: 2, text: "弹出高危确认框，点击「确认执行」立即停自动并退回开环", pos: "left" },
    ], 450);
    await cdp.evalJs(`document.getElementById('dangerOkBtn')?.click();`);
    await sleep(500);

    // ---------- 示例教学 2：南极下降暴风雪（风速 ≥35 m/s 切出保护）极端工况沙盘仿真（3 步） ----------
    await cdp.evalJs(`
      await switchPage('wallboard');
      await new Promise(r => setTimeout(r, 450));
      const sel = document.getElementById('wbEnvPresetSelect');
      if (sel) { sel.value = 'katabatic_blizzard'; sel.dispatchEvent(new Event('change', { bubbles: true })); }
    `);
    await shot("tut2-step1.jpg", [
      { sel: "#wbEnvPresetSelect", num: 1, text: "在工况下拉框选择「下降暴风雪 · 切出保护 ≥35m/s」", pos: "bottom" },
      { sel: ".wb-polar-table", num: 2, text: "自动填入暴风雪参数：风速 36.5 m/s、气温 -28°C、覆冰 25%", pos: "right" },
    ], 500);

    await cdp.evalJs(`document.getElementById('wbApplyEnvBtn')?.click();`);
    await shot("tut2-step2.jpg", [
      { sel: "#wbApplyEnvBtn", num: 1, text: "点击「应用并计算」触发南极多物理场耦合求解", pos: "bottom" },
      { sel: "#wbEnvSourceBadge", num: 2, text: "状态徽章切换为「仿真覆写」", pos: "bottom" },
      { sel: ".wb-coupling-strip", num: 3, text: "风电触发 ≥35m/s 大风切出保护（可发率降至 0%）", pos: "top" },
    ], 950);

    await shot("tut2-step3.jpg", [
      { sel: "#wbCockpitSvg", num: 1, text: "观察态势主图：风电停机归零，柴发与储能平滑接力保供", pos: "inside-top" },
      { sel: "#wbDecisionStream", num: 2, text: "在右侧决策流核验暴风雪保供调度说明", pos: "top" },
      { sel: "#wbEnvResetBtn", num: 3, text: "演练结束后点击「复位」一键恢复 SCADA 实测数据", pos: "bottom" },
    ], 450);
    await cdp.evalJs(`document.getElementById('wbEnvResetBtn')?.click();`);
    await sleep(700);

    // ---------- 示例教学 3：批量粘贴 96 点计划曲线并将机组投入「跟踪」模式（4 步） ----------
    await cdp.evalJs(`
      await switchPage('device-config');
      await new Promise(r => setTimeout(r, 500));
      const pvRow = Array.from(document.querySelectorAll('#devCfgTableWrap tbody tr')).find(tr => tr.textContent.includes('PV') || tr.textContent.includes('光伏')) || document.querySelector('#devCfgTableWrap tbody tr');
      pvRow?.click();
    `);
    await shot("tut3-step1.jpg", [
      { sel: "#dcGroupSelect", num: 1, text: "可按设备组筛选定位目标光伏或储能机组", pos: "bottom" },
      { sel: "#devCfgTableWrap tbody tr.is-selected, #devCfgTableWrap tbody tr:first-child", num: 2, text: "点击选中目标设备行，右侧自动载入其 96 点预设曲线", pos: "bottom" },
    ], 500);

    await cdp.evalJs(`
      const tpl = document.getElementById('dcCurveTemplateSelect');
      if (tpl) { tpl.value = 'pv_bell'; tpl.dispatchEvent(new Event('change', { bubbles: true })); }
    `);
    await shot("tut3-step2.jpg", [
      { sel: "#dcCurveTemplateSelect", num: 1, text: "选择「光伏钟形」模板（或在下方表格按 Ctrl+V 粘贴 Excel 列）", pos: "bottom" },
      { sel: "#dcCurveCanvas", num: 2, text: "支持在曲线画布直接按住鼠标涂抹微调各时段功率", pos: "inside-top" },
      { sel: "#dcCurveSavedBadge", num: 3, text: "未落盘前显示「草稿」提示徽章", pos: "bottom" },
    ], 500);

    await cdp.evalJs(`
      document.getElementById('dcSaveCurveBtn')?.click();
      await new Promise(r => setTimeout(r, 450));
      const selRow = document.querySelector('#devCfgTableWrap tbody tr.is-selected') || document.querySelector('#devCfgTableWrap tbody tr');
      const stSel = selRow?.querySelector('select[data-cfg-field="control_state"]');
      if (stSel) { stSel.value = 'track'; stSel.dispatchEvent(new Event('change', { bubbles: true })); }
    `);
    await shot("tut3-step3.jpg", [
      { sel: "#dcSaveCurveBtn", num: 1, text: "点击「保存曲线」将 96 点计划写入数据库", pos: "bottom" },
      { sel: "#devCfgTableWrap tbody tr.is-selected, #devCfgTableWrap tbody tr:first-child", num: 2, text: "将该行「控制状态」无缝下拉切换为「跟踪 (Track)」", pos: "bottom" },
      { sel: "#devCfgSaveBtn", num: 3, text: "点击左上角「保存」生效（或点旁侧「放弃修改」撤销）", pos: "bottom" },
    ], 500);

    // 恢复为 closed 保持干净，但先保存一次演示再还原
    await cdp.evalJs(`
      document.getElementById('devCfgSaveBtn')?.click();
      await new Promise(r => setTimeout(r, 500));
      await switchPage('agc-control');
      document.getElementById('agcCalcOnceBtn')?.click();
    `);
    await shot("tut3-step4.jpg", [
      { sel: "#agcStrategyTabs, #agcStrategyCatSelect", num: 1, text: "切至「AGC 控制」点击单次计算验证跟踪效果", pos: "bottom" },
      { sel: "#agcStrategyTableWrap", num: 2, text: "跟踪态机组严格按当前 15 分钟计划值出力，其余闭环机组自动消纳差额", pos: "inside-top" },
    ], 850);
    // 复原设备状态为 closed
    await cdp.evalJs(`
      await switchPage('device-config');
      await new Promise(r => setTimeout(r, 350));
      document.querySelectorAll('select[data-cfg-field="control_state"]').forEach(s => {
        if (s.value !== 'closed') { s.value = 'closed'; s.dispatchEvent(new Event('change', { bubbles: true })); }
      });
      document.getElementById('devCfgSaveBtn')?.click();
    `);
    await sleep(450);

    // ---------- 示例教学 4：整定储能 SOC 降额折线并通过「策略预演」对比基线与一键保存（3 步） ----------
    await cdp.evalJs(`
      await switchPage('agc-control');
      await new Promise(r => setTimeout(r, 400));
      document.getElementById('openDeratingQuickBtn')?.click();
    `);
    await shot("tut4-step1.jpg", [
      { sel: "#openDeratingQuickBtn", num: 1, text: "在运行控制舱点击「降额曲线」打开折线编辑器", pos: "bottom" },
      { sel: "#chargeDeratingBody", num: 2, text: "按 SOC 区间精细整定充/放电最大功率百分比折点", pos: "right" },
      { sel: "#saveDeratingBtn", num: 3, text: "预览双折线平滑无误后点击「保存」", pos: "top" },
    ], 450);
    await cdp.evalJs(`document.getElementById('deratingDialog')?.close(); document.getElementById('openAgcParamsBtn')?.click();`);
    await sleep(300);
    await cdp.evalJs(`
      const pSel = document.getElementById('agcPresetSelect');
      if (pSel) { pSel.value = 'aggressive_renewable'; pSel.dispatchEvent(new Event('change', { bubbles: true })); }
      document.querySelector('#agcParamTabs button[data-param-tab="protection"]')?.click();
    `);
    await shot("tut4-step2.jpg", [
      { sel: "#agcParamTabs button[data-param-tab='protection']", num: 1, text: "在控制参数弹窗切至「储能与安全保护」核对护栏与预设", pos: "bottom" },
      { sel: "#previewAgcParamsBtn", num: 2, text: "先点击「策略预演」零风险对比调参前后差异，无需急于保存", pos: "top" },
    ], 400);
    await cdp.evalJs(`document.getElementById('previewAgcParamsBtn')?.click();`);
    await shot("tut4-step3.jpg", [
      { sel: "#agcCompareDeltaStrip", num: 1, text: "预演横幅亮出相对基线的评分/消纳/弃电/柴发差值", pos: "top" },
      { sel: "#agcApplyPreviewBtn", num: 2, text: "点「应用并保存」落盘，或「继续微调」", pos: "left" },
      { sel: "#agcStrategyTableWrap", num: 3, text: "策略表自动展开「基线目标」与「方案差」逐机对比列", pos: "bottom" },
    ], 950);
    await cdp.evalJs(`document.getElementById('agcCycleLatestBtn')?.click();`);

    // ---------- 示例教学 5：在一次接线图定位机组并执行人工遥调下发（3 步） ----------
    await cdp.evalJs(`
      await switchPage('diagram');
      await new Promise(r => setTimeout(r, 700));
      fitDiagramToViewport();
    `);
    await shot("tut5-step1.jpg", [
      { sel: "#diagramFitBtn", num: 1, text: "进入接线图点击「自适应」或滚轮缩放定位目标母线区域", pos: "bottom" },
      { sel: "[data-pop-trigger='diagLayerPop']", num: 2, text: "确认已开启「潮流箭头」与「遥测数值标签」叠加图层", pos: "bottom" },
    ], 450);

    await cdp.evalJs(`
      const devNode = document.querySelector('#diagramStage use[name]') || document.querySelector('#diagramStage [data-dev-key]');
      if (devNode) devNode.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    `);
    await shot("tut5-step2.jpg", [
      { sel: "#diagramDeviceDialog .modal-card", num: 1, text: "点击图元弹出设备实时遥测卡，核查当前有功与开关状态", pos: "left" },
      { sel: "#diagCardActions", num: 2, text: "点击底部「人工遥调 / 遥控」快捷操作按钮", pos: "top" },
    ], 450);

    await cdp.evalJs(`
      const actBtn = document.querySelector('#diagCardActions button');
      if (actBtn) actBtn.click();
      else {
        document.getElementById('diagramDeviceDialog')?.close();
        await switchPage('commands');
        document.getElementById('openManualCmdTopBtn')?.click();
      }
    `);
    await shot("tut5-step3.jpg", [
      { sel: "#manualCmdDialog .modal-card", num: 1, text: "核对设备、测点及「允许量程」安全上下限", pos: "left" },
      { sel: "#mcYtBox, #mcYkBox", num: 2, text: "输入目标设定值（或使用 0 / -10% / +10% 快捷微调）", pos: "right" },
      { sel: "#mcConfirmBtn", num: 3, text: "点击「确认下发」经二次安全确认后写入四遥下发通道", pos: "top" },
    ], 450);
    await cdp.evalJs(`document.getElementById('manualCmdDialog')?.close(); document.getElementById('diagramDeviceDialog')?.close();`);

    // ---------- 示例教学 6：在「控制指令」台账执行人工遥控（YK）与回执追踪（3 步） ----------
    await cdp.evalJs(`
      await switchPage('commands');
      await new Promise(r => setTimeout(r, 450));
      document.querySelector('#cmdKindTabs button[data-cmd-kind="yk"]')?.click();
    `);
    await shot("tut6-step1.jpg", [
      { sel: "#cmdKindTabs", num: 1, text: "在控制指令页切换至「遥控 (YK)」分栏", pos: "bottom" },
      { sel: "#openManualCmdTopBtn", num: 2, text: "点击工具栏常驻「人工操作」按钮", pos: "bottom" },
    ], 450);

    await cdp.evalJs(`document.getElementById('openManualCmdTopBtn')?.click();`);
    await shot("tut6-step2.jpg", [
      { sel: "#mcPickerBox", num: 1, text: "从下拉列表选择需要操控的目标遥控开关测点", pos: "left" },
      { sel: "#mcYkSelect, #mcYtInput", num: 2, text: "设定目标分合闸状态或定值", pos: "right" },
      { sel: "#mcConfirmBtn", num: 3, text: "点击「确认下发」触发安全确认闭环", pos: "top" },
    ], 450);
    await cdp.evalJs(`
      document.getElementById('manualCmdDialog')?.close();
      document.querySelector('#cmdKindTabs button[data-cmd-kind="yt"]')?.click();
      await new Promise(r => setTimeout(r, 300));
      document.querySelector('#cmdTableWrap tbody tr')?.click();
    `);
    await shot("tut6-step3.jpg", [
      { sel: "#cmdOriginFilter", num: 1, text: "可按「全部 / 自动 / 人工」筛选指令来源", pos: "bottom" },
      { sel: "#cmdTableWrap", num: 2, text: "点击任意指令行查看下发时刻、目标值与回执确认状态", pos: "inside-top" },
      { sel: "#cmdTraceCanvas", num: 3, text: "在右侧同步审阅该测点历史下发轨迹曲线", pos: "inside-top" },
    ], 500);

    // ---------- 示例教学 7：单设备“指令 vs 实际出力”偏差审计与历史周期回放（3 步） ----------
    await cdp.evalJs(`
      await switchPage('curves');
      await new Promise(r => setTimeout(r, 450));
      document.querySelector('#curveModeGroup button[data-curve-mode="device"]')?.click();
    `);
    await shot("tut7-step1.jpg", [
      { sel: "#curveModeGroup", num: 1, text: "在曲线查询页将顶部模式切换为「单设备审计」", pos: "bottom" },
      { sel: "#curveMetricList", num: 2, text: "在左侧设备清单中点选需要审计的受控机组", pos: "right" },
    ], 650);

    await shot("tut7-step2.jpg", [
      { sel: "#curveTrackingStats", num: 1, text: "自动计算平均偏差、最大偏差与跟踪合格率统计徽标", pos: "bottom" },
      { sel: "#curveQueryCanvas", num: 2, text: "双线叠加比对「AGC 目标设定曲线」与「SCADA 实测出力曲线」", pos: "inside-top" },
      { sel: "#exportCurveCsvBtn, .chart-toolbar", num: 3, text: "支持切换时间窗或一键导出审计数据 CSV 报表", pos: "bottom" },
    ], 450);

    await cdp.evalJs(`
      await switchPage('agc-control');
      await new Promise(r => setTimeout(r, 450));
      document.getElementById('agcCyclePrevBtn')?.click();
    `);
    await shot("tut7-step3.jpg", [
      { sel: ".pill-ctrl-group", num: 1, text: "在 AGC 控制页点击「◀ / ▶」回溯定位历史控制周期断面", pos: "bottom" },
      { sel: "#agcCompareDeltaStrip", num: 2, text: "自动对比该历史周期与当前实时基线的核心指标差值", pos: "bottom" },
      { sel: "#agcCycleLatestBtn", num: 3, text: "核查完毕点击「最新 / 返回实时」恢复在线监盘", pos: "bottom" },
    ], 600);
    await cdp.evalJs(`document.getElementById('agcCycleLatestBtn')?.click();`);

    // ---------- 示例教学 8：整站方案 JSON 备份迁移、三语主题切换与历史库瘦身（3 步） ----------
    await cdp.evalJs(`
      await switchPage('device-config');
      await new Promise(r => setTimeout(r, 450));
      document.querySelector('[data-pop-trigger="devCfgBatchPop"]')?.click();
    `);
    await shot("tut8-step1.jpg", [
      { sel: "[data-pop-trigger='devCfgBatchPop']", num: 1, text: "在设备配置页点击「批量与方案 ▾」收纳菜单", pos: "bottom" },
      { sel: "#devCfgExportJsonBtn", num: 2, text: "点击「导出方案 JSON」一键备份整站 29 台设备配置与 96 点曲线", pos: "left" },
      { sel: "#devCfgImportJsonBtn", num: 3, text: "跨环境迁移或班组交接时点击「导入方案 JSON」一键恢复", pos: "left" },
    ], 400);
    await cdp.evalJs(`closeAllPopMenus(); await switchPage('overview'); document.getElementById('prefsMenuBtn')?.click();`);

    await shot("tut8-step2.jpg", [
      { sel: "#langSegmented", num: 1, text: "一键实时切换「中文 / EN / RU」三语界面", pos: "left" },
      { sel: "#themePopover", num: 2, text: "按日间办公或夜间值守需求切换 16 套柔和极光/深浅主题", pos: "left" },
      { sel: ".prefs-manual-dl-row", num: 3, text: "随时离线下载 HTML 单文件或 PDF 印刷版软件说明书", pos: "left" },
    ], 400);

    await cdp.evalJs(`document.getElementById('openSystemSettingsBtn')?.click();`);
    await shot("tut8-step3.jpg", [
      { sel: "#inpRetentionDays", num: 1, text: "配置历史趋势与策略留存天数（如 30 天 / 90 天）", pos: "right" },
      { sel: "#pruneHistoryNowBtn", num: 2, text: "点击「立即清理历史」按留存策略即时压缩清理过期记录", pos: "top" },
      { sel: "#saveBackendParamsBtn", num: 3, text: "点击「保存」持久化系统后台运行参数", pos: "top" },
    ], 450);
    await cdp.evalJs(`document.getElementById('systemSettingsDialog')?.close();`);

    // ---------- 示例教学 9：查看五维控制评价、同断面比选四方案并一键采纳（3 步） ----------
    await cdp.evalJs(`
      await switchPage('agc-control');
      await new Promise(r => setTimeout(r, 450));
      document.getElementById('agcEvalGradeBadge')?.click();
    `);
    await shot("tut9-step1.jpg", [
      { sel: "#agcEvalGradeBadge", num: 1, text: "点击左上角综合评级徽章（或右下「评价与方案对比」标签）", pos: "bottom" },
      { sel: "#agcEvalSummaryBox", num: 2, text: "核对本拍五维评价：评分等级、弃电主因归因、节油/减碳率与求解耗时", pos: "inside-top" },
    ], 1100);

    await cdp.evalJs(`document.getElementById('agcCompareRunBtn')?.click();`);
    await shot("tut9-step2.jpg", [
      { sel: "#agcCompareRunBtn", num: 1, text: "点击「刷新对比」按当前最新 SCADA 断面并发试算四套方案", pos: "bottom" },
      { sel: "#agcScenarioMatrixWrap", num: 2, text: "横向比较四方案评分、消纳率、弃电与节油量（最高分自动高亮）", pos: "inside-top" },
      { sel: "#agcDeviceSpreadWrap", num: 3, text: "查看下方逐设备极差表，快速定位不同策略下出力分歧最大的机组", pos: "inside-top" },
    ], 1000);

    await cdp.evalJs(`
      const adoptBtn = document.querySelector('#agcScenarioMatrixWrap button[data-adopt-preset="aggressive_renewable"]');
      if (adoptBtn) adoptBtn.click();
    `);
    await shot("tut9-step3.jpg", [
      { sel: "#agcScenarioMatrixWrap", num: 1, text: "点击满意方案行右侧「采纳」，系统自动落盘并立刻重算一拍", pos: "inside-top" },
      { sel: "#agcQuickUtil", num: 2, text: "左上角速览同步刷新采纳后的最新消纳率、节油率与综合评级", pos: "bottom" },
    ], 1100);
    // 演示完毕恢复默认标准均衡预设
    await fetch(`${BASE_URL}/api/agc/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "apply_preset", preset: "standard" }),
    }).catch(() => {});

    // ==================== 第三部分：MCP 探活、AI 助手工作台全功能（6 张）与示例教学 10（4 张） ====================
    await captureAiAndMcpShots(cdp, shot);
  } finally {
    await cdp.close();
    // 清理拍摄临时 AI 会话历史
    await fetch(`${BASE_URL}/api/ai/history/clear`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: "__manual_cap_ai__" }),
    }).catch(() => {});
    // 最终兜底确保服务处于干净开环与实测环境
    await fetch(`${BASE_URL}/api/agc/environment`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "reset", recalculate: true }),
    }).catch(() => {});
    await fetch(`${BASE_URL}/api/agc/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "stop" }),
    }).catch(() => {});
    await fetch(`${BASE_URL}/api/agc/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "set_mode", loop_mode: "open" }),
    }).catch(() => {});
  }
}

async function captureAiAndMcpShots(cdp, shot) {
  const capSid = "__manual_cap_ai__";
  // 先清空可能残留的拍摄会话历史
  await fetch(`${BASE_URL}/api/ai/history/clear`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: capSid }),
  }).catch(() => {});

  // 19a. MCP Streamable HTTP 端点 GET /mcp 实时探活能力卡片截图
  const mcpProbe = await fetch(`${BASE_URL}/mcp`).then((r) => r.json());
  const healthProbe = await fetch(`${BASE_URL}/api/health`).then((r) => r.json());
  await cdp.evalJs(`
    const ov = document.createElement('div');
    ov.id = '__mcpProbePreviewOverlay';
    ov.style.cssText = 'position:fixed;inset:0;z-index:2147483600;background:#0b1220;color:#e2e8f0;padding:34px 44px;font-family:"Inter","Microsoft YaHei",sans-serif;display:grid;grid-template-columns:1fr 1fr;gap:24px;box-sizing:border-box;';
    const mkCard = (id, title, badge, url, obj) => {
      const pre = JSON.stringify(obj, null, 2).replace(/</g, '&lt;');
      return '<div id="' + id + '" style="background:#111c30;border:1px solid #263959;border-radius:14px;padding:18px 20px;display:flex;flex-direction:column;gap:10px;box-shadow:0 18px 42px rgba(0,0,0,0.45);overflow:hidden;">'
        + '<div style="display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #1e3150;padding-bottom:10px;">'
        + '<strong style="font-size:16px;color:#38bdf8;">' + title + '</strong>'
        + '<span style="background:rgba(16,185,129,0.16);color:#34d399;border:1px solid rgba(16,185,129,0.45);border-radius:999px;padding:2px 10px;font-size:12px;font-weight:700;">' + badge + '</span>'
        + '</div>'
        + '<div style="font-family:Consolas,monospace;font-size:12.5px;color:#93c5fd;background:#09111f;padding:7px 10px;border-radius:8px;border:1px solid #1e2d48;">' + url + '</div>'
        + '<pre style="margin:0;flex:1;overflow:hidden;font-family:Consolas,monospace;font-size:12px;line-height:1.48;color:#dbeafe;background:#08101c;padding:12px 14px;border-radius:10px;border:1px solid #1a2942;white-space:pre-wrap;">' + pre + '</pre>'
        + '</div>';
    };
    ov.innerHTML = mkCard('__mcpProbeCard', 'Streamable HTTP MCP 实时能力探活响应', 'HTTP 200 OK', 'GET http://127.0.0.1:8765/mcp', ${JSON.stringify(mcpProbe)})
      + mkCard('__healthProbeCard', 'AGC 主服务健康检查与 MCP 端点元数据', 'LIVE · PID ' + ${JSON.stringify(healthProbe.pid)}, 'GET http://127.0.0.1:8765/api/health', ${JSON.stringify(healthProbe)});
    document.body.appendChild(ov);
  `);
  await shot("19a-mcp-endpoint-live.jpg", [
    { sel: "#__mcpProbeCard", num: 1, text: "GET /mcp 实时返回协议版本、28 个工具、5 项资源与 3 项提示词计数", pos: "inside-top" },
    { sel: "#__healthProbeCard", num: 2, text: "GET /api/health 同步暴露 PID、四库路径与 MCP 双挂载端点", pos: "inside-top" },
  ], 300);
  await cdp.evalJs(`document.getElementById('__mcpProbePreviewOverlay')?.remove();`);

  // 回到大屏并打开 AI 助手工作台，绑定隔离拍摄会话 ID
  await cdp.evalJs(`
    await switchPage('wallboard');
    applyThemeChoice('celestial-aurora', false);
    document.querySelector('#langSegmented button[data-lang="zh-CN"]')?.click();
    AIAssistantState.sessionId = ${JSON.stringify(capSid)};
    localStorage.setItem('agcAiSessionId', ${JSON.stringify(capSid)});
    AIAssistantState.sbOpen = true;
    AIAssistantState.sbMode = 'docked';
    AIAssistantState.sbWidth = 248;
    toggleAiAssistant(true);
    const panel = document.getElementById('aiAssistantPanel');
    if (panel) {
      panel.style.width = '1120px';
      panel.style.height = '760px';
      panel.style.left = '390px';
      panel.style.top = '110px';
      panel.style.right = 'auto';
      panel.style.bottom = 'auto';
    }
    if (typeof applyAiSbLayout === 'function') applyAiSbLayout();
    if (typeof refreshAiHistoryFromServer === 'function') await refreshAiHistoryFromServer();
  `);
  await sleep(500);

  // 通过真实后端接口执行 2 条指令（接班巡检 + 四方案同断面比选），沉淀真实历史、工具轨迹与结构化结果
  await cdp.evalJs(`
    const sendReal = async (text) => {
      const inp = document.getElementById('aiInput');
      inp.value = text;
      document.getElementById('aiSendBtn').click();
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 200));
        if (!AIAssistantState.busy) break;
      }
    };
    await sendReal('请执行接班全站巡检，核查实时态势与告警');
    await sendReal('请执行四方案同断面比选并推荐最优方案');
    if (typeof refreshAiHistoryFromServer === 'function') await refreshAiHistoryFromServer();
    if (typeof switchAiTab === 'function') switchAiTab('log');
    const msgs = document.getElementById('aiMessages');
    if (msgs) msgs.scrollTop = msgs.scrollHeight;
  `);
  await sleep(500);

  // 19. AI 助手工作台主界面（8向缩放、历史侧栏、快捷任务、流式 MCP 工具轨迹）
  await shot("19-ai-workbench-main.jpg", [
    { sel: "#aiDragHeader", num: 1, text: "顶栏拖拽移动 · 双击复位 · 配置/清空/最大化 · 8向边缘自由缩放", pos: "top" },
    { sel: "#aiSessionPill", num: 2, text: "独立会话 ID（50+ 并发用户零冲突隔离，支持一键换新会话）", pos: "bottom" },
    { sel: "#aiHistSidebar", num: 3, text: "左侧历史指令侧栏：搜索高亮、时间/状态过滤与悬停删除", pos: "right" },
    { sel: "#aiMessages", num: 4, text: "透明 SSE 流式轨迹：实时展示 MCP 工具调用、耗时与结构化结论", pos: "inside-top" },
    { sel: "#aiPresetBar", num: 5, text: "6 大高频一键巡检 / 比选 / 诊断 / 暴风雪推演快捷任务", pos: "top" },
  ], 450);

  // tut10-step1：呼出工作台并执行四方案比选
  await shot("tut10-step1.jpg", [
    { sel: "#topbarAiAssistantBtn", num: 1, text: "点击顶栏「AI 助手」（或按 Ctrl+K）随时呼出非阻塞工作台", pos: "bottom" },
    { sel: "#aiPresetBar", num: 2, text: "点击快捷芯片「四方案同断面比选」（或在底部自由输入指令）", pos: "top" },
    { sel: "#aiMessages", num: 3, text: "实时查看 MCP 工具调用实况与四方案横向对比表格结论", pos: "inside-top" },
  ], 350);

  // 20. 独立结果页与宽屏分屏视图
  await cdp.evalJs(`
    if (typeof switchAiTab === 'function') switchAiTab('split');
    const resVp = document.getElementById('aiResultViewport');
    if (resVp) resVp.scrollTop = 0;
  `);
  await shot("20-ai-result-split.jpg", [
    { sel: "#aiTabSplit", num: 1, text: "单行分页一键切换「日志 / 结果 / 分屏」(Alt+1 / Alt+2 / Alt+S)", pos: "top" },
    { sel: "#aiResultTools", num: 2, text: "结果工具栏：上一份/下一份 (Alt+←/→) · 原文/HTML · 复制 · 打印PDF · 导出", pos: "top" },
    { sel: "#aiPaneResult", num: 3, text: "独立结果直览页（可拖拽中间分隔轨自由调宽）", pos: "inside-top" },
  ], 500);

  // tut10-step3：独立结果页审阅与导出
  await cdp.evalJs(`if (typeof switchAiTab === 'function') switchAiTab('result');`);
  await shot("tut10-step3.jpg", [
    { sel: "#aiTabResult", num: 1, text: "切至独立「结果」页（或「分屏」）专注阅读完整诊断报告", pos: "top" },
    { sel: "#aiResPrevBtn", num: 2, text: "点击「上一份 / 下一份」快速翻阅历次历史诊断结果", pos: "bottom" },
    { sel: "#aiResDownloadBtn", num: 3, text: "支持一键复制、打印/另存 PDF 或导出 Markdown/HTML 归档", pos: "bottom" },
  ], 450);

  // 21 & tut10-step2：任务运行中排队托盘、↳ 插入当前（Steer）、调序/撤回/删除与停止
  await cdp.evalJs(`
    if (typeof switchAiTab === 'function') switchAiTab('log');
    AIAssistantState.busy = true;
    AIAssistantState.queueCollapsed = false;
    AIAssistantState.queue = [
      { id: 'q_demo_1', text: '补充核查南极暴风雪 36m/s 切出工况下柴发最低负载裕度', createdAt: Date.now() - 4000 },
      { id: 'q_demo_2', text: '排查当前是否存在 SCADA 坏数据越限测点并给出处置清单', createdAt: Date.now() - 1000 }
    ];
    if (typeof renderAiQueue === 'function') renderAiQueue();
    const stopBtn = document.getElementById('aiStopBtn');
    if (stopBtn) stopBtn.hidden = false;
  `);
  await shot("21-ai-queue-steer.jpg", [
    { sel: "#aiQueuePanel", num: 1, text: "任务运行中继续发送指令自动进入「等候序列」托盘（支持拖拽排序）", pos: "top" },
    { sel: "#aiQueueList .ai-q-btn.is-inject", num: 2, text: "点击「↳ 插入当前」将补充指令实时热注入（Steer）运行中任务", pos: "top" },
    { sel: "#aiStopBtn", num: 3, text: "点击「停止」可优雅中止当前任务并自动出队执行下一条", pos: "top" },
  ], 450);
  await shot("tut10-step2.jpg", [
    { sel: "#aiQueueList .ai-q-btn.is-inject", num: 1, text: "点击队列项「↳ 插入当前」向执行中任务热插入修正要求", pos: "top" },
    { sel: "#aiQueueList", num: 2, text: "支持上下移/拖拽调序、撤回至输入框编辑或直接删除排队项", pos: "top" },
    { sel: "#aiStopBtn", num: 3, text: "需要中断长任务时点「停止」，系统自动衔接待发队列", pos: "top" },
  ], 300);
  await cdp.evalJs(`
    AIAssistantState.busy = false;
    AIAssistantState.queue = [];
    if (typeof renderAiQueue === 'function') renderAiQueue();
    const stopBtn = document.getElementById('aiStopBtn');
    if (stopBtn) stopBtn.hidden = true;
  `);

  // 22 & tut10-step4：左侧历史侧栏搜索高亮 + 右键菜单（填入重发/删除单条/删除筛选/清空）
  await cdp.evalJs(`
    const sInp = document.getElementById('aiSbSearch');
    if (sInp) {
      sInp.value = '四方案';
      sInp.dispatchEvent(new Event('input', { bubbles: true }));
    }
    await new Promise(r => setTimeout(r, 250));
    const firstItem = document.querySelector('#aiSbList .ai-sb-item');
    if (firstItem) {
      const r = firstItem.getBoundingClientRect();
      firstItem.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: r.left + 120, clientY: r.top + 24 }));
    }
  `);
  await shot("22-ai-history-ctx.jpg", [
    { sel: "#aiSbSearch", num: 1, text: "关键词检索即时高亮命中文本，可叠加时间与状态过滤", pos: "top" },
    { sel: "#aiSbCtxMenu", num: 2, text: "右键菜单：填入编辑重发 / 删除单条 / 删除当前筛选 / 清空本会话历史", pos: "right" },
  ], 400);
  await shot("tut10-step4.jpg", [
    { sel: "#aiSbSearch", num: 1, text: "输入关键字检索历史指令（或按 ↑/↓ 在输入框翻阅历史）", pos: "top" },
    { sel: "#aiSbCtxMenu", num: 2, text: "右键历史项可一键「填入编辑重发」或定点删除/清空（运行中自动受保护）", pos: "right" },
  ], 300);
  await cdp.evalJs(`
    document.getElementById('aiSbCtxMenu').hidden = true;
    const sInp = document.getElementById('aiSbSearch');
    if (sInp) { sInp.value = ''; sInp.dispatchEvent(new Event('input', { bubbles: true })); }
  `);

  // 23. DeepSeek 模型配置抽屉 + 浅色主题实时跟随主画面配色
  await cdp.evalJs(`
    applyThemeChoice('celestial-mist', false);
    const drw = document.getElementById('aiConfigDrawer');
    if (drw) drw.hidden = false;
  `);
  await shot("23-ai-config-and-theme.jpg", [
    { sel: "#aiConfigDrawer", num: 1, text: "弹窗内配置 DeepSeek 模型 / 网关 / 脱敏 API Key 并一键「测试连通」", pos: "bottom" },
    { sel: "#aiAssistantPanel", num: 2, text: "主画面切换浅色主题「云雾青瓷」后，AI 工作台 100% 同步跟随配色", pos: "left" },
  ], 500);

  // 还原主画面为默认深色极光主题并关闭 AI 弹窗
  await cdp.evalJs(`
    const drw = document.getElementById('aiConfigDrawer');
    if (drw) drw.hidden = true;
    toggleAiAssistant(false);
    applyThemeChoice('celestial-aurora', false);
  `);
}

async function captureRefreshScreenshots() {
  fs.mkdirSync(ASSETS_DIR, { recursive: true });
  await fetch(`${BASE_URL}/api/agc/environment`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "reset", recalculate: true }),
  });
  await fetch(`${BASE_URL}/api/agc/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "calculate_once" }),
  });

  const cdp = await launchHeadlessCdp(9237);
  try {
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1920,
      height: 1080,
      deviceScaleFactor: 1.25,
      mobile: false,
    });
    await cdp.send("Page.navigate", { url: `${BASE_URL}/` });
    await sleep(2400);
    await cdp.evalJs(INJECT_ANNOTATOR_SCRIPT);

    const shot = async (filename, notes = [], waitMs = 450) => {
      await sleep(waitMs);
      await cdp.evalJs(`
        if (!window.__addManualNotes) { ${INJECT_ANNOTATOR_SCRIPT} }
        window.__addManualNotes(${JSON.stringify(notes)});
      `);
      await sleep(160);
      const { data } = await cdp.send("Page.captureScreenshot", {
        format: "jpeg",
        quality: 88,
      });
      const outPath = path.join(ASSETS_DIR, filename);
      fs.writeFileSync(outPath, Buffer.from(data, "base64"));
      await cdp.evalJs(`window.__clearManualNotes && window.__clearManualNotes();`);
      console.log(`[Shot] ${filename} (${Math.round(Buffer.byteLength(data, "base64") / 1024)} KB)`);
    };

    // 刷新 02 / 03 / 04 + 新增 05b
    await cdp.evalJs(`await switchPage('wallboard'); closeAllPopMenus(); closeFloatingSidebar(true);`);
    await cdp.evalJs(`document.getElementById('prefsMenuBtn').click();`);
    await shot("02-topbar-and-prefs.jpg", [
      { sel: ".topbar-status-strip", text: "控制环路 · 运行态 · 周期 · 时钟", pos: "bottom" },
      { sel: "#topbarAiAssistantBtn", text: "AI 助手工作台 (Ctrl+K)", pos: "bottom" },
      { sel: "#topbarManualLink", text: "在线图文说明书入口", pos: "bottom" },
      { sel: "#topbarEmergencyStopBtn", text: "一键紧急停控 (E-Stop)", pos: "bottom" },
      { sel: "#prefsPopover", text: "三语切换 · 16 套风格 · 说明书 HTML/PDF 下载", pos: "left" },
    ], 450);
    await cdp.evalJs(`closeAllPopMenus();`);

    await cdp.evalJs(`await switchPage('overview'); setSidebarMode('embed', true); setSidebarRail(false, true);`);
    await shot("03-sidebar-expanded.jpg", [
      { sel: "#appSidebar", text: "多级目录字号梯度（一级14px加粗 / 二级12px缩进引导线）", pos: "right" },
      { sel: "#sidebarModeGroup", text: "悬浮 / 内嵌双模式切换", pos: "right" },
      { sel: "#sidebarRailToggle", text: "一键收起为 56px 紧凑图标轨", pos: "right" },
    ], 600);

    await cdp.evalJs(`
      setSidebarRail(true, true);
      await new Promise(r => setTimeout(r, 300));
      const grp = document.querySelector('.nav-acc-group[data-acc-group="dispatch"]');
      openSidebarFlyout(grp, grp.querySelector('.nav-acc-head'));
    `);
    await shot("04-sidebar-rail-flyout.jpg", [
      { sel: "#appSidebar", text: "56px 紧凑图标轨（居中防抖）", pos: "right" },
      { sel: "#sidebarFlyout", text: "防裁切浮出子菜单（一级13px / 二级12px分层）", pos: "right" },
    ], 350);
    await cdp.evalJs(`if (typeof hideSidebarFlyout === 'function') hideSidebarFlyout(true); const fl = document.getElementById('sidebarFlyout'); if (fl) fl.hidden = true; setSidebarRail(false, true); setSidebarMode('float', true); closeFloatingSidebar(true);`);

    await cdp.evalJs(`document.querySelector('#langSegmented button[data-lang="en-US"]')?.click();`);
    await shot("05b-i18n-english.jpg", [
      { sel: ".topbar-status-strip", text: "一键实时切换英文 (en-US) 全局状态与菜单", pos: "bottom" },
      { sel: ".overview-kpi-bar", text: "全站指标、潮流图与底栏同步多语言翻译", pos: "bottom" },
    ], 550);
    await cdp.evalJs(`document.querySelector('#langSegmented button[data-lang="zh-CN"]')?.click();`);

    // 拍摄 MCP 与 AI 助手工作台 10 张图
    await captureAiAndMcpShots(cdp, shot);
  } finally {
    await cdp.close();
    await fetch(`${BASE_URL}/api/ai/history/clear`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: "__manual_cap_ai__" }),
    }).catch(() => {});
  }
}

async function renderManualPdf() {
  const manualHtmlPath = path.join(MANUAL_DIR, "index.html");
  if (!fs.existsSync(manualHtmlPath)) {
    throw new Error(`未找到说明书文件: ${manualHtmlPath}`);
  }
  const cdp = await launchHeadlessCdp(9236);
  try {
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Page.navigate", { url: `${BASE_URL}/manual?print=1` });
    await sleep(2200);
    // 解除懒加载以确保全部 48 张截图在 PDF 导出前 100% 解码完成
    await cdp.evalJs(`
      document.documentElement.dataset.theme = 'light';
      const imgs = Array.from(document.querySelectorAll('figure.doc-shot img'));
      imgs.forEach(img => { img.loading = 'eager'; });
      window.scrollTo(0, document.body.scrollHeight);
      await new Promise(r => setTimeout(r, 400));
      window.scrollTo(0, 0);
      await Promise.all(imgs.map(img => {
        if (img.complete && img.naturalWidth > 0) return Promise.resolve();
        return new Promise(res => {
          const timer = setTimeout(res, 5000);
          img.onload = () => { clearTimeout(timer); res(); };
          img.onerror = () => { clearTimeout(timer); res(); };
        });
      }));
    `);
    await sleep(500);

    const { data } = await cdp.send("Page.printToPDF", {
      printBackground: true,
      landscape: false,
      paperWidth: 8.268,  // ISO 216 A4 宽 210mm
      paperHeight: 11.693, // ISO 216 A4 高 297mm
      marginTop: 0.63,    // 16mm
      marginBottom: 0.63, // 16mm
      marginLeft: 0.59,   // 15mm
      marginRight: 0.59,  // 15mm
      displayHeaderFooter: true,
      headerTemplate: `
        <div style="width:100%;font-size:8pt;color:#64748b;padding:0 15mm;display:flex;justify-content:space-between;border-bottom:0.5pt solid #e2e8f0;padding-bottom:3px;font-family:'Microsoft YaHei',sans-serif;">
          <span>中国南极秦岭站交直流混合氢能微电网 AGC 控制系统 · 软件使用说明书</span>
          <span>A4 标准版 v2.5</span>
        </div>`,
      footerTemplate: `
        <div style="width:100%;font-size:8pt;color:#64748b;padding:0 15mm;display:flex;justify-content:space-between;border-top:0.5pt solid #e2e8f0;padding-top:3px;font-family:'Microsoft YaHei',sans-serif;">
          <span>秦岭站清洁能源微电网自动发电控制平台</span>
          <span>第 <span class="pageNumber"></span> 页 / 共 <span class="totalPages"></span> 页</span>
        </div>`,
      generateTaggedPDF: true,
      generateDocumentOutline: true,
    });

    const outPdf = path.join(MANUAL_DIR, "qinling-agc-manual.pdf");
    fs.writeFileSync(outPdf, Buffer.from(data, "base64"));
    const sizeMb = (fs.statSync(outPdf).size / (1024 * 1024)).toFixed(2);
    console.log(`[PDF] 已生成正式版 PDF: ${outPdf} (${sizeMb} MB)`);
  } finally {
    await cdp.close();
  }
}

const args = new Set(process.argv.slice(2));
if (args.has("--capture-refresh")) {
  await captureRefreshScreenshots();
} else if (args.has("--capture") || args.size === 0) {
  await captureAllScreenshots();
}
if (args.has("--pdf")) {
  await renderManualPdf();
}
