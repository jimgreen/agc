"""秦岭微电网 AGC 控制系统 DeepSeek + Agent Harness 智能体引擎。

设计原则：
1. 纯 Python 3.11+ 标准库实现（零新增第三方依赖），直接复用同进程 ``AGCMcpServer`` 28 个工具；
2. 完整 Agent Harness 闭环：实时态势上下文注入 -> 多步 Tool-Calling 循环（最多 8 步）->
   结果智能压缩防上下文溢出 -> Human-in-the-Loop 高危审批门控 -> UI 自动刷新联动；
3. 安全底线：剥离模型可传入的 ``confirm`` 参数，凡触发 MCP 安全门控的高危控机/写库操作，
   必须挂起下发审批单，待运行人员在弹窗中人工确认后再带 ``confirm=True`` 执行；
4. 离线可用：未配置 DeepSeek API Key 时自动切换本地规则编排模式，仍可调用真实 MCP 工具
   执行巡检、四方案比选、弃电诊断与暴风雪推演，做到开箱即用。
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from agc_mcp import AGCMcpServer

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
SUPPORTED_MODELS = ("deepseek-chat", "deepseek-reasoner")

# 会修改后台状态/参数/设备配置/气象或下发指令的工具集合（成功后触发前端刷新）
MUTATING_TOOLS = {
    "agc_ctrl_run_cycle",
    "agc_ctrl_set_mode_and_auto",
    "agc_ctrl_update_control_parameters",
    "agc_ctrl_emergency_stop",
    "agc_ctrl_reload_model",
    "agc_sim_antarctic_environment",
    "agc_dev_save_configs",
    "agc_dev_manage_curve",
    "agc_dev_transfer_scheme",
    "agc_dev_reset_configs",
    "agc_cmd_execute_manual",
    "agc_sys_runtime_settings",
    "agc_sys_maintain_history",
}

PRESET_TASKS: List[Dict[str, Any]] = [
    {
        "id": "handover_inspect",
        "icon": "shield",
        "title": {"zh-CN": "接班全站巡检", "en-US": "Shift Inspection", "ru-RU": "Осмотр смены"},
        "prompt": {
            "zh-CN": "请执行一次标准接班全站巡检：核查服务健康与开闭环状态、实时源荷与五维控制评价、SCADA 坏数据测点及近期运行告警日志，输出结构化巡检简报与投闭环风险结论。",
            "en-US": "Run a standard shift handover inspection: check health/mode, live snapshot & 5D evaluation, abnormal SCADA points, and recent runtime alerts. Output a structured report.",
            "ru-RU": "Выполните стандартный осмотр при сдаче смены: проверьте состояние сервиса и контура, текущий снимок и 5D-оценку, дефектные точки SCADA и недавние тревоги.",
        },
    },
    {
        "id": "compare_scenarios",
        "icon": "layers",
        "title": {"zh-CN": "四方案同断面比选", "en-US": "4-Plan Compare", "ru-RU": "Сравнение 4 планов"},
        "prompt": {
            "zh-CN": "请基于当前实时 SCADA 断面调用四方案横向比选，对比当前/标准均衡/绿电消纳优先/保守护栏的评分、消纳率、弃电量与节油率，指出差异最大的机组并给出是否切换的建议（暂不修改参数）。",
            "en-US": "Compare the 4 dispatch presets on the current live SCADA snapshot (score, utilization, curtailment, fuel saving), highlight top divergent units, and recommend whether to adopt.",
            "ru-RU": "Сравните 4 схемы диспетчеризации на текущем срезе SCADA (оценка, освоение ВИЭ, ограничения, экономия топлива), укажите ключевые агрегаты и дайте рекомендацию.",
        },
    },
    {
        "id": "curtailment_diag",
        "icon": "zap",
        "title": {"zh-CN": "弃电原因诊断", "en-US": "Curtailment Diag", "ru-RU": "Анализ ограничений"},
        "prompt": {
            "zh-CN": "请深入诊断当前周期是否存在弃风弃光：检查五维评价中的弃电归因、各新能源与储能/柴发/变流器的限幅与控制状态，给出可落地的调参或沙盒预演方案。",
            "en-US": "Diagnose current wind/PV curtailment: inspect evaluation attribution, renewable/storage/diesel/converter limits and control states, then propose actionable tuning.",
            "ru-RU": "Проанализируйте текущие ограничения ВЭУ/СЭС: причины в оценке, ограничения СНЭ/ДГУ/преобразователей и предложите практические корректировки.",
        },
    },
    {
        "id": "blizzard_drill",
        "icon": "wind",
        "title": {"zh-CN": "暴风雪切出推演", "en-US": "Blizzard Drill", "ru-RU": "Симуляция пурги"},
        "prompt": {
            "zh-CN": "请执行一次南极下降暴风雪（风速 ≥35m/s 大风切出）反事故沙盘推演：先记录基准工况，再注入 katabatic_blizzard 重算并对比风电归零后的柴发与储能保供响应，最后务必复位回 SCADA 实测！",
            "en-US": "Run an Antarctic katabatic blizzard (>=35m/s cutout) drill: record baseline, apply katabatic_blizzard, analyze diesel/BESS backup response, and strictly reset back to live SCADA.",
            "ru-RU": "Проведите тренировку по стоковому урагану (>=35 м/с): зафиксируйте базу, примените katabatic_blizzard, оцените резерв ДГУ/СНЭ и обязательно выполните сброс к SCADA.",
        },
    },
    {
        "id": "tracking_audit",
        "icon": "activity",
        "title": {"zh-CN": "单机偏差与回执排查", "en-US": "Tracking & Ack Audit", "ru-RU": "Аудит слежения"},
        "prompt": {
            "zh-CN": "请核查当前四遥指令台账是否存在超时/失败回执，并抽检关键受控机组（储能、柴发或变流器）的三线跟踪合格率与误差，定位未跟上指令的设备。",
            "en-US": "Check command ledger for timeout/failed acks and audit key units (storage, diesel, converter) tracking pass rate and RMSE to identify lagging units.",
            "ru-RU": "Проверьте журнал команд на таймауты/ошибки и проанализируйте точность слежения ключевых установок (СНЭ, ДГУ, преобразователь).",
        },
    },
    {
        "id": "sandbox_preview",
        "icon": "sliders",
        "title": {"zh-CN": "绿电优先沙盒预演", "en-US": "Green Sandbox Preview", "ru-RU": "Песочница ВИЭ"},
        "prompt": {
            "zh-CN": "请在不写库、不下发的前提下，使用绿电消纳优先预设（aggressive_renewable）执行一次纯内存策略沙盒预演，量化对比相对当前实时基线的评分、弃电与柴发出力变化。",
            "en-US": "Run a zero-side-effect sandbox preview with aggressive_renewable preset and quantify score, curtailment, and diesel deltas against live baseline.",
            "ru-RU": "Выполните моделирование в песочнице с пресетом aggressive_renewable без записи в БД и сравните оценку, ограничения и ДГУ с базовой линией.",
        },
    },
]


def _mask_secret(secret: str) -> str:
    raw = str(secret or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "*" * len(raw)
    return f"{raw[:4]}...{raw[-4:]}"


def _normalize_base_url(url: str) -> str:
    u = str(url or DEFAULT_DEEPSEEK_BASE_URL).strip().rstrip("/")
    if not u:
        return DEFAULT_DEEPSEEK_BASE_URL
    if not (u.startswith("http://") or u.startswith("https://")):
        raise ValueError("API Base URL 必须以 http:// 或 https:// 开头")
    return u


def _compact_tool_payload(payload: Any, max_chars: int = 7500) -> str:
    """将工具返回压缩为适合 LLM 上下文的精炼 JSON，避免大数组撑爆窗口。"""
    def _prune(obj: Any, depth: int = 0) -> Any:
        if depth > 5:
            return "..."
        if isinstance(obj, dict):
            out: Dict[str, Any] = {}
            for k, v in obj.items():
                if k in {"points", "items", "command_rows", "devices", "measurements_scada", "yt", "yk", "curves"} and isinstance(v, list):
                    limit = 28 if k in {"command_rows", "items"} else 20
                    if len(v) > limit:
                        out[k] = [_prune(x, depth + 1) for x in v[:limit]]
                        out[f"_{k}_truncated"] = f"共 {len(v)} 条，仅保留前 {limit} 条"
                    else:
                        out[k] = [_prune(x, depth + 1) for x in v]
                else:
                    out[k] = _prune(v, depth + 1)
            return out
        if isinstance(obj, list):
            if len(obj) > 32:
                return [_prune(x, depth + 1) for x in obj[:32]] + [f"...(共 {len(obj)} 项，已截断)"]
            return [_prune(x, depth + 1) for x in obj]
        if isinstance(obj, float):
            return round(obj, 4)
        if isinstance(obj, str) and len(obj) > 600:
            return obj[:600] + "...(截断)"
        return obj

    pruned = _prune(payload)
    text = json.dumps(pruned, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) > max_chars:
        text = text[:max_chars] + "...(输出已按上下文预算截断)"
    return text


def _build_tool_brief(tool_name: str, payload: Any, is_error: bool) -> str:
    """为前端工具调用卡片生成一行高信息密度摘要。"""
    if isinstance(payload, Mapping):
        if payload.get("blocked_by_safety_guard"):
            return f"安全门控挂起：{payload.get('action') or tool_name}"
        if is_error:
            return f"失败：{payload.get('error') or payload.get('message') or '未知错误'}"
        if tool_name == "agc_monitor_get_health":
            return f"模式={payload.get('loop_mode')} · 自动={payload.get('auto_enabled')} · 在线"
        if tool_name == "agc_monitor_get_snapshot":
            ev = payload.get("evaluation") or {}
            st = payload.get("agc_status") or {}
            return f"模式={st.get('loop_mode')} · 评级={ev.get('grade', '--')} ({ev.get('score', '--')})"
        if tool_name == "agc_sim_compare_scenarios":
            scs = payload.get("scenarios") or []
            best = max(scs, key=lambda x: float((x.get("evaluation") or {}).get("score") or -1), default=None)
            if best:
                ev = best.get("evaluation") or {}
                return f"4 方案完成 · 最高分 {best.get('label') or best.get('key')} ({ev.get('score')})"
            return f"完成 {len(scs)} 套方案对比"
        if tool_name == "agc_sim_preview_strategy":
            ev = payload.get("evaluation") or {}
            return f"零副作用预演完成 · 评级={ev.get('grade', '--')} ({ev.get('score', '--')})"
        if tool_name == "agc_sim_antarctic_environment":
            ac = payload.get("antarctic_coupling") or {}
            if ac.get("override_active"):
                return f"仿真注入 {ac.get('preset')} · 风电可发 {ac.get('wind_cap_pct')}%"
            return "已复位回 SCADA 实测气象"
        if tool_name == "agc_monitor_query_measurements":
            return f"匹配 {payload.get('total_matched', 0)} / {payload.get('total_scada', 0)} 测点"
        if tool_name == "agc_dev_list_configs":
            return f"返回 {payload.get('matched_count', 0)} 台受控设备配置"
        if tool_name == "agc_sys_query_logs":
            return f"共 {payload.get('total', len(payload.get('items') or []))} 条日志"
        if payload.get("ok") is True:
            return "执行成功"
    return "执行失败" if is_error else "已完成"


@dataclass
class AIConfig:
    """DeepSeek 与 Agent Harness 运行配置。"""

    base_url: str = DEFAULT_DEEPSEEK_BASE_URL
    model: str = DEFAULT_DEEPSEEK_MODEL
    api_key: str = ""
    temperature: float = 0.2
    max_steps: int = 8
    timeout_seconds: float = 60.0

    def effective_api_key(self) -> Tuple[str, str]:
        """返回 ``(api_key, source)``，source 为 ``saved | env | none``。"""
        saved = str(self.api_key or "").strip()
        if saved:
            return saved, "saved"
        env_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        if env_key:
            return env_key, "env"
        return "", "none"

    def to_public_dict(self) -> Dict[str, Any]:
        key, source = self.effective_api_key()
        return {
            "base_url": self.base_url,
            "model": self.model,
            "supported_models": list(SUPPORTED_MODELS),
            "has_api_key": bool(key),
            "api_key_source": source,
            "api_key_masked": _mask_secret(key),
            "mode": "deepseek" if key else "offline_harness",
            "temperature": self.temperature,
            "max_steps": self.max_steps,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass
class PendingApproval:
    """挂起等待运行人员二次确认的高危工具调用。"""

    approval_id: str
    session_id: str
    task_id: str
    tool_call_id: str
    tool_name: str
    tool_title: str
    arguments: Dict[str, Any]
    action_desc: str
    impact: str
    lang: str
    page: str
    created_at: float = field(default_factory=time.time)
    resolved: bool = False


@dataclass
class ActiveTask:
    """运行中 AI 任务的实时控制句柄（支持运行中热插入 Steer 与优雅中止）。"""

    task_id: str
    session_id: str
    prompt: str
    mode: str
    model: str
    page: str
    lang: str
    created_at: int = field(default_factory=lambda: int(time.time() * 1000))
    started_perf: float = field(default_factory=time.perf_counter)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    steer_queue: List[str] = field(default_factory=list)
    steers: List[Dict[str, Any]] = field(default_factory=list)
    logs: List[Dict[str, Any]] = field(default_factory=list)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    reply_parts: List[str] = field(default_factory=list)
    reasoning_parts: List[str] = field(default_factory=list)
    status: str = "working"
    percent: int = 5
    error_message: str = ""

    def add_log(self, text: str, percent: int) -> Dict[str, Any]:
        self.percent = max(self.percent, min(100, int(percent)))
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "percent": self.percent,
            "text": str(text),
        }
        self.logs.append(entry)
        return entry

    def to_record(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "prompt": self.prompt,
            "steers": [dict(s) for s in self.steers],
            "status": self.status,
            "percent": self.percent,
            "mode": self.mode,
            "model": self.model,
            "page": self.page,
            "lang": self.lang,
            "logs": [dict(x) for x in self.logs],
            "tools": [dict(x) for x in self.tools],
            "reply": "".join(self.reply_parts),
            "reasoning": "".join(self.reasoning_parts),
            "error": self.error_message,
            "created_at": self.created_at,
            "elapsed_ms": round((time.perf_counter() - self.started_perf) * 1000.0, 1),
        }


class DeepSeekClient:
    """基于标准库 urllib 的 DeepSeek（OpenAI 兼容）流式 Chat Completions 客户端。"""

    def __init__(self, timeout_seconds: float = 60.0) -> None:
        self.timeout_seconds = max(5.0, min(180.0, float(timeout_seconds)))

    @staticmethod
    def _completions_url(base_url: str) -> str:
        base = _normalize_base_url(base_url)
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        return f"{base}/chat/completions"

    def stream_chat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        temperature: float = 0.2,
        timeout_seconds: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        """发起流式请求，按事件逐条 yield ``reasoning`` / ``delta`` / ``turn_end``。"""
        url = self._completions_url(base_url)
        body: Dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "stream": True,
        }
        # deepseek-reasoner 不接受 temperature 或会忽略；deepseek-chat 正常透传
        if "reasoner" not in str(model).lower():
            body["temperature"] = max(0.0, min(1.5, float(temperature)))
        if tools:
            body["tools"] = list(tools)
            body["tool_choice"] = "auto"

        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(
            url,
            data=raw,
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        timeout = float(timeout_seconds or self.timeout_seconds)

        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls_map: Dict[int, Dict[str, Any]] = {}
        finish_reason: Optional[str] = None
        usage: Dict[str, Any] = {}

        try:
            with urlopen(req, timeout=timeout) as resp:
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    # 兼容某些代理返回非流式 JSON
                    data = json.loads(resp.read().decode("utf-8"))
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    rc = msg.get("reasoning_content") or ""
                    if rc:
                        reasoning_parts.append(rc)
                        yield {"type": "reasoning", "text": rc}
                    txt = msg.get("content") or ""
                    if txt:
                        content_parts.append(txt)
                        yield {"type": "delta", "text": txt}
                    tcs = msg.get("tool_calls") or []
                    yield {
                        "type": "turn_end",
                        "content": "".join(content_parts),
                        "reasoning_content": "".join(reasoning_parts),
                        "tool_calls": list(tcs),
                        "finish_reason": choice.get("finish_reason"),
                        "usage": data.get("usage") or {},
                    }
                    return

                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or {}

                    rc = delta.get("reasoning_content")
                    if rc:
                        reasoning_parts.append(str(rc))
                        yield {"type": "reasoning", "text": str(rc)}

                    txt = delta.get("content")
                    if txt:
                        content_parts.append(str(txt))
                        yield {"type": "delta", "text": str(txt)}

                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_map.setdefault(
                            idx,
                            {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if tc.get("id"):
                            entry["id"] = str(tc["id"])
                        if tc.get("type"):
                            entry["type"] = str(tc["type"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += str(fn["arguments"])
        except HTTPError as err:
            err_detail = ""
            try:
                err_detail = err.read().decode("utf-8", errors="replace")[:400]
            finally:
                err.close()
            raise RuntimeError(f"DeepSeek 接口 HTTP {err.code}: {err_detail or err.reason}") from err
        except URLError as err:
            raise RuntimeError(f"无法连接 DeepSeek 服务 ({url}): {err.reason}") from err

        ordered_tcs: List[Dict[str, Any]] = []
        for idx in sorted(tool_calls_map.keys()):
            item = tool_calls_map[idx]
            if not item["id"]:
                item["id"] = f"call_{uuid.uuid4().hex[:12]}"
            ordered_tcs.append(item)

        yield {
            "type": "turn_end",
            "content": "".join(content_parts),
            "reasoning_content": "".join(reasoning_parts),
            "tool_calls": ordered_tcs,
            "finish_reason": finish_reason,
            "usage": usage,
        }

    def test_connection(self, *, base_url: str, api_key: str, model: str) -> Dict[str, Any]:
        """发送极短探活请求校验 DeepSeek Key、网关与模型是否可用。"""
        if not str(api_key or "").strip():
            return {"ok": False, "error": "尚未配置 DeepSeek API Key"}
        url = self._completions_url(base_url)
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8,
            "stream": False,
        }
        req = Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with urlopen(req, timeout=15.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "model": data.get("model") or model,
                "latency_ms": ms,
                "endpoint": url,
            }
        except HTTPError as err:
            detail = ""
            try:
                detail = err.read().decode("utf-8", errors="replace")[:300]
            finally:
                err.close()
            return {"ok": False, "error": f"HTTP {err.code}: {detail or err.reason}", "endpoint": url}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "endpoint": url}


class AGCAgentHarness:
    """面向秦岭微电网 AGC 的 DeepSeek + MCP 工具编排与安全护栏引擎。"""

    def __init__(
        self,
        mcp_server: AGCMcpServer,
        *,
        config_path: Optional[str | Path] = None,
        llm_client: Optional[DeepSeekClient] = None,
    ) -> None:
        self.mcp_server = mcp_server
        self.config_path = Path(config_path) if config_path is not None else None
        self.history_db_path = (self.config_path.parent / "agc_ai_history.db") if self.config_path else None
        self.llm_client = llm_client or DeepSeekClient()
        self._lock = threading.RLock()
        self._db_lock = threading.RLock()
        self._config = self._load_config()
        self._sessions: Dict[str, List[Dict[str, Any]]] = {}
        self._session_ts: Dict[str, float] = {}
        self._session_locks: Dict[str, threading.RLock] = {}
        self._approvals: Dict[str, PendingApproval] = {}
        self._active_tasks: Dict[str, ActiveTask] = {}
        self._last_gc_ts: float = 0.0
        self._ctx_cache: Tuple[float, str] = (0.0, "")
        self._mem_history: Dict[str, Dict[str, Any]] = {}
        self._history_conn: Optional[sqlite3.Connection] = self._init_history_db()

    # ---- 配置持久化与脱敏 ----

    def _load_config(self) -> AIConfig:
        cfg = AIConfig(
            base_url=os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_DEEPSEEK_BASE_URL,
            model=os.environ.get("DEEPSEEK_MODEL") or DEFAULT_DEEPSEEK_MODEL,
        )
        if self.config_path and self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if raw.get("base_url"):
                        cfg.base_url = _normalize_base_url(str(raw["base_url"]))
                    if raw.get("model"):
                        cfg.model = str(raw["model"]).strip() or DEFAULT_DEEPSEEK_MODEL
                    if isinstance(raw.get("api_key"), str):
                        cfg.api_key = raw["api_key"].strip()
                    if raw.get("temperature") is not None:
                        cfg.temperature = max(0.0, min(1.5, float(raw["temperature"])))
                    if raw.get("max_steps") is not None:
                        cfg.max_steps = max(1, min(12, int(raw["max_steps"])))
                    if raw.get("timeout_seconds") is not None:
                        cfg.timeout_seconds = max(10.0, min(180.0, float(raw["timeout_seconds"])))
            except Exception:
                pass
        return cfg

    def _persist_config(self) -> None:
        if not self.config_path:
            return
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "base_url": self._config.base_url,
            "model": self._config.model,
            "api_key": self._config.api_key,
            "temperature": self._config.temperature,
            "max_steps": self._config.max_steps,
            "timeout_seconds": self._config.timeout_seconds,
        }
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    def get_public_config(self) -> Dict[str, Any]:
        with self._lock:
            out = self._config.to_public_dict()
            out["tool_count"] = len(self.mcp_server.list_tools())
            return out

    def update_config(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "base_url" in patch and patch["base_url"] is not None:
                self._config.base_url = _normalize_base_url(str(patch["base_url"]))
            if "model" in patch and patch["model"] is not None:
                model = str(patch["model"]).strip()
                if not model:
                    raise ValueError("模型名称不能为空")
                self._config.model = model
            if bool(patch.get("clear_api_key", False)):
                self._config.api_key = ""
            elif "api_key" in patch and patch["api_key"] is not None:
                new_key = str(patch["api_key"]).strip()
                if new_key and "..." not in new_key and not set(new_key) <= {"*"}:
                    self._config.api_key = new_key
            if "temperature" in patch and patch["temperature"] is not None:
                self._config.temperature = max(0.0, min(1.5, float(patch["temperature"])))
            if "max_steps" in patch and patch["max_steps"] is not None:
                self._config.max_steps = max(1, min(12, int(patch["max_steps"])))
            if "timeout_seconds" in patch and patch["timeout_seconds"] is not None:
                self._config.timeout_seconds = max(10.0, min(180.0, float(patch["timeout_seconds"])))
            self._persist_config()
            return self.get_public_config()

    def test_connection(self, override: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            base_url = self._config.base_url
            model = self._config.model
            api_key, _ = self._config.effective_api_key()
        if override:
            if override.get("base_url"):
                base_url = _normalize_base_url(str(override["base_url"]))
            if override.get("model"):
                model = str(override["model"]).strip()
            raw_k = str(override.get("api_key") or "").strip()
            if raw_k and "..." not in raw_k and not set(raw_k) <= {"*"}:
                api_key = raw_k
        return self.llm_client.test_connection(base_url=base_url, api_key=api_key, model=model)

    @staticmethod
    def get_presets(lang: str = "zh-CN") -> List[Dict[str, str]]:
        lc = lang if lang in {"zh-CN", "en-US", "ru-RU"} else "zh-CN"
        return [
            {
                "id": it["id"],
                "icon": it["icon"],
                "title": it["title"].get(lc) or it["title"]["zh-CN"],
                "prompt": it["prompt"].get(lc) or it["prompt"]["zh-CN"],
            }
            for it in PRESET_TASKS
        ]

    # ---- 独立 SQLite WAL 历史存储（支持 50+ 并发用户独立零冲突读写） ----

    def _get_session_lock(self, session_id: str) -> threading.RLock:
        with self._lock:
            lk = self._session_locks.get(session_id)
            if lk is None:
                lk = threading.RLock()
                self._session_locks[session_id] = lk
            return lk

    def _init_history_db(self) -> Optional[sqlite3.Connection]:
        if not self.history_db_path:
            return None
        try:
            self.history_db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.history_db_path), timeout=15.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_task_history (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    prompt TEXT NOT NULL,
                    record_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_hist_sess_time ON ai_task_history(session_id, created_at DESC)"
            )
            # 重启恢复：将上次进程异常中断遗留的 working 标记为 cancelled
            conn.execute("UPDATE ai_task_history SET status='cancelled' WHERE status='working'")
            conn.commit()
            return conn
        except Exception:
            return None

    def close(self) -> None:
        with self._db_lock:
            if self._history_conn is not None:
                try:
                    self._history_conn.close()
                except Exception:
                    pass
                self._history_conn = None

    def _upsert_history_record(self, rec: Dict[str, Any], *, persist: bool = True) -> None:
        tid = str(rec.get("task_id") or "")
        sid = str(rec.get("session_id") or "")
        if not tid:
            return
        if not persist and self._history_conn is not None:
            return
        if self._history_conn is None:
            with self._db_lock:
                self._mem_history[tid] = dict(rec)
                if len(self._mem_history) > 5000:
                    oldest = sorted(self._mem_history.values(), key=lambda x: int(x.get("created_at") or 0))[:1000]
                    for item in oldest:
                        self._mem_history.pop(str(item.get("task_id") or ""), None)
            return
        raw_json = json.dumps(rec, ensure_ascii=False, default=str)
        with self._db_lock:
            if self._history_conn is None:
                return
            self._history_conn.execute(
                """
                INSERT INTO ai_task_history(task_id, session_id, status, created_at, prompt, record_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status,
                    prompt=excluded.prompt,
                    record_json=excluded.record_json
                """,
                (
                    tid,
                    sid,
                    str(rec.get("status") or "done"),
                    int(rec.get("created_at") or int(time.time() * 1000)),
                    str(rec.get("prompt") or ""),
                    raw_json,
                ),
            )
            self._history_conn.commit()

    def _get_single_history_record(self, task_id: str) -> Optional[Dict[str, Any]]:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        if self._history_conn is None:
            with self._db_lock:
                item = self._mem_history.get(tid)
                return dict(item) if item else None
        with self._db_lock:
            if self._history_conn is None:
                return None
            row = self._history_conn.execute(
                "SELECT record_json FROM ai_task_history WHERE task_id = ?",
                (tid,),
            ).fetchone()
            if not row:
                return None
            try:
                return json.loads(row[0])
            except Exception:
                return None

    def list_history(
        self,
        *,
        session_id: str = "",
        keyword: str = "",
        status: str = "all",
        limit: int = 120,
    ) -> List[Dict[str, Any]]:
        sid = str(session_id or "").strip()
        kw = str(keyword or "").strip().lower()
        st = str(status or "all").strip().lower()
        lim = max(1, min(300, int(limit or 120)))

        with self._lock:
            active_map = {
                tid: t.to_record()
                for tid, t in self._active_tasks.items()
                if not sid or t.session_id == sid
            }

        db_records: List[Dict[str, Any]] = []
        if self._history_conn is None:
            with self._db_lock:
                db_records = sorted(
                    (
                        dict(r)
                        for r in self._mem_history.values()
                        if not sid or str(r.get("session_id") or "") == sid
                    ),
                    key=lambda x: int(x.get("created_at") or 0),
                    reverse=True,
                )
        else:
            sql = "SELECT record_json FROM ai_task_history"
            conds: List[str] = []
            params: List[Any] = []
            if sid:
                conds.append("session_id = ?")
                params.append(sid)
            if st != "all":
                conds.append("status = ?")
                params.append(st)
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(max(lim * 2, 200) if kw else lim)
            with self._db_lock:
                rows = self._history_conn.execute(sql, params).fetchall() if self._history_conn else []
            for (raw_json,) in rows:
                try:
                    rec = json.loads(raw_json)
                    if isinstance(rec, dict):
                        db_records.append(rec)
                except Exception:
                    continue

        merged: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for tid, item in sorted(active_map.items(), key=lambda kv: int(kv[1].get("created_at") or 0), reverse=True):
            seen.add(tid)
            merged.append(item)
        for rec in db_records:
            tid = str(rec.get("task_id") or "")
            if tid in seen:
                continue
            seen.add(tid)
            merged.append(rec)

        out: List[Dict[str, Any]] = []
        for it in merged:
            if sid and str(it.get("session_id") or "") != sid:
                continue
            if st != "all" and str(it.get("status") or "").lower() != st:
                continue
            if kw:
                steers_txt = " ".join(str(s.get("text") or "") for s in (it.get("steers") or []))
                hay = f"{it.get('prompt', '')} {steers_txt} {it.get('reply', '')}".lower()
                if kw not in hay:
                    continue
            out.append(it)
            if len(out) >= lim:
                break
        return out

    def delete_history(self, task_ids: Sequence[str], *, session_id: str = "") -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        targets = {str(x).strip() for x in (task_ids or []) if str(x).strip()}
        if not targets:
            return {"ok": True, "deleted": 0, "skipped_working": []}
        with self._lock:
            running_ids = {tid for tid, t in self._active_tasks.items() if t.status == "working"}
        skipped = sorted(targets & running_ids)
        removable = sorted(targets - running_ids)
        if not removable:
            return {"ok": True, "deleted": 0, "skipped_working": skipped}

        if self._history_conn is None:
            deleted = 0
            with self._db_lock:
                for tid in removable:
                    rec = self._mem_history.get(tid)
                    if rec and (not sid or str(rec.get("session_id") or "") == sid):
                        self._mem_history.pop(tid, None)
                        deleted += 1
            return {"ok": True, "deleted": deleted, "skipped_working": skipped}

        placeholders = ",".join("?" for _ in removable)
        with self._db_lock:
            if self._history_conn is None:
                return {"ok": True, "deleted": 0, "skipped_working": skipped}
            if sid:
                cur = self._history_conn.execute(
                    f"DELETE FROM ai_task_history WHERE session_id = ? AND task_id IN ({placeholders})",
                    [sid, *removable],
                )
            else:
                cur = self._history_conn.execute(
                    f"DELETE FROM ai_task_history WHERE task_id IN ({placeholders})",
                    removable,
                )
            self._history_conn.commit()
            deleted = int(cur.rowcount or 0)
        return {"ok": True, "deleted": deleted, "skipped_working": skipped}

    def clear_history(self, *, session_id: str = "") -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        with self._lock:
            running_ids = sorted(
                tid for tid, t in self._active_tasks.items() if t.status == "working" and (not sid or t.session_id == sid)
            )
        if self._history_conn is None:
            deleted = 0
            keep_set = set(running_ids)
            with self._db_lock:
                for tid in list(self._mem_history.keys()):
                    rec = self._mem_history[tid]
                    if tid in keep_set:
                        continue
                    if sid and str(rec.get("session_id") or "") != sid:
                        continue
                    self._mem_history.pop(tid, None)
                    deleted += 1
            return {"ok": True, "deleted": deleted, "kept_working": len(running_ids)}

        with self._db_lock:
            if self._history_conn is None:
                return {"ok": True, "deleted": 0, "kept_working": len(running_ids)}
            if sid and running_ids:
                ph = ",".join("?" for _ in running_ids)
                cur = self._history_conn.execute(
                    f"DELETE FROM ai_task_history WHERE session_id = ? AND task_id NOT IN ({ph})",
                    [sid, *running_ids],
                )
            elif sid:
                cur = self._history_conn.execute("DELETE FROM ai_task_history WHERE session_id = ?", (sid,))
            elif running_ids:
                ph = ",".join("?" for _ in running_ids)
                cur = self._history_conn.execute(f"DELETE FROM ai_task_history WHERE task_id NOT IN ({ph})", running_ids)
            else:
                cur = self._history_conn.execute("DELETE FROM ai_task_history")
            self._history_conn.commit()
            deleted = int(cur.rowcount or 0)
        return {"ok": True, "deleted": deleted, "kept_working": len(running_ids)}

    def steer_task(self, *, session_id: str = "", task_id: str = "", text: str = "") -> Dict[str, Any]:
        """向当前用户正在执行的任务热插入补充/修正指令（Steer），严格隔离其他用户。"""
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("插入指令内容不能为空")
        sid = str(session_id or "").strip()
        tid = str(task_id or "").strip()
        with self._lock:
            target: Optional[ActiveTask] = None
            if tid and tid in self._active_tasks:
                cand = self._active_tasks[tid]
                if cand.status == "working" and (not sid or cand.session_id == sid):
                    target = cand
            elif not tid:
                working = [
                    t
                    for t in self._active_tasks.values()
                    if t.status == "working" and (not sid or t.session_id == sid)
                ]
                if working:
                    target = working[-1]
            if target is None:
                return {"ok": True, "injected": False, "reason": "no_active_task"}
            target.steer_queue.append(clean)
            steer_entry = {"text": clean, "status": "injected", "ts": int(time.time() * 1000)}
            target.steers.append(steer_entry)
            self._upsert_history_record(target.to_record(), persist=False)
            return {"ok": True, "injected": True, "task_id": target.task_id, "steer": steer_entry}

    def cancel_task(self, *, session_id: str = "", task_id: str = "") -> Dict[str, Any]:
        """中止当前用户指定或运行中的任务，绝不影响其他并发用户。"""
        sid = str(session_id or "").strip()
        tid = str(task_id or "").strip()
        cancelled: List[str] = []
        with self._lock:
            if tid and tid in self._active_tasks:
                t = self._active_tasks[tid]
                if t.status == "working" and (not sid or t.session_id == sid):
                    t.cancel_event.set()
                    cancelled.append(t.task_id)
            else:
                for t in self._active_tasks.values():
                    if t.status == "working" and (not sid or t.session_id == sid):
                        t.cancel_event.set()
                        cancelled.append(t.task_id)
        return {"ok": True, "cancelled_task_ids": cancelled}

    def _consume_pending_steers(self, task: ActiveTask, history: List[Dict[str, Any]]) -> List[str]:
        with self._lock:
            if not task.steer_queue:
                return []
            steers = list(task.steer_queue)
            task.steer_queue.clear()
        for s in steers:
            history.append({"role": "user", "content": f"[运行中插入补充/修正指令]\n{s}"})
        return steers

    def _finalize_task(self, task: ActiveTask, status: str, *, error: str = "") -> Dict[str, Any]:
        task.status = status
        if error:
            task.error_message = error
        if status == "done":
            task.percent = 100
            for st in task.steers:
                st["status"] = "done"
        elif status == "cancelled":
            for st in task.steers:
                if st.get("status") != "done":
                    st["status"] = "cancelled"
        rec = task.to_record()
        with self._lock:
            self._active_tasks.pop(task.task_id, None)
        self._upsert_history_record(rec, persist=True)
        return rec

    # ---- 会话管理 ----

    def reset_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            existed = sid in self._sessions
            self._sessions.pop(sid, None)
            self._session_ts.pop(sid, None)
            stale_approvals = [aid for aid, ap in self._approvals.items() if ap.session_id == sid]
            for aid in stale_approvals:
                self._approvals.pop(aid, None)
            return existed

    def _get_or_create_history(self, session_id: str) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            # 节流清理（每 60 秒最多执行一次，避免 50+ 并发每次全表扫描）
            if now - self._last_gc_ts > 60.0:
                self._last_gc_ts = now
                for old_sid in [k for k, ts in self._session_ts.items() if now - ts > 7200.0]:
                    if not any(t.session_id == old_sid for t in self._active_tasks.values()):
                        self._sessions.pop(old_sid, None)
                        self._session_ts.pop(old_sid, None)
                        self._session_locks.pop(old_sid, None)
                for old_aid in [k for k, ap in self._approvals.items() if now - ap.created_at > 900.0]:
                    self._approvals.pop(old_aid, None)
            self._session_ts[session_id] = now
            hist = self._sessions.setdefault(session_id, [])
            if len(hist) > 24:
                hist[:] = hist[-24:]
                while hist and hist[0].get("role") == "tool":
                    hist.pop(0)
            return hist

    # ---- MCP 工具转换与 Harness 安全剥离 ----

    def _build_openai_tools(self) -> List[Dict[str, Any]]:
        """将 28 个 MCP 工具转为 DeepSeek Function Calling 定义，并剥离 confirm 字段防模型越权。"""
        out: List[Dict[str, Any]] = []
        for spec in self.mcp_server.list_tools():
            schema = copy.deepcopy(spec.get("inputSchema") or {"type": "object", "properties": {}})
            props = schema.get("properties")
            if isinstance(props, dict) and "confirm" in props:
                props.pop("confirm", None)
            req = schema.get("required")
            if isinstance(req, list) and "confirm" in req:
                schema["required"] = [r for r in req if r != "confirm"]
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": spec["description"],
                        "parameters": schema,
                    },
                }
            )
        return out

    def _call_mcp_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        allow_confirm: bool = False,
    ) -> Tuple[Dict[str, Any], bool]:
        """统一经由同进程 AGCMcpServer 执行工具调用。"""
        safe_args = dict(arguments or {})
        if not allow_confirm:
            # 严禁大模型自行传入 confirm=True 绕过人工审批门控
            safe_args.pop("confirm", None)
        else:
            safe_args["confirm"] = True

        resp, _ = self.mcp_server.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": "harness",
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": safe_args},
            }
        )
        if not resp or "error" in resp:
            err = (resp or {}).get("error") or {"message": "MCP 工具调用失败"}
            return {"ok": False, "error": err.get("message", str(err))}, True
        res = resp.get("result") or {}
        is_err = bool(res.get("isError", False))
        structured = res.get("structuredContent")
        if isinstance(structured, dict):
            return structured, is_err
        try:
            txt = ((res.get("content") or [{}])[0]).get("text") or "{}"
            parsed = json.loads(txt)
            return (parsed if isinstance(parsed, dict) else {"value": parsed}), is_err
        except Exception:
            return {"ok": not is_err}, is_err

    def _tool_meta(self, tool_name: str) -> Dict[str, Any]:
        for t in self.mcp_server.list_tools():
            if t["name"] == tool_name:
                return t
        return {"name": tool_name, "annotations": {"title": tool_name}, "_meta": {"riskLevel": "read_only"}}

    # ---- 实时运行态势上下文注入 ----

    def _build_system_prompt(self, *, page: str, lang: str) -> str:
        lang_hint = {
            "zh-CN": "请始终使用简洁、专业、直奔主题的简体中文回复，优先使用紧凑 Markdown 表格呈现数值对比与设备清单。",
            "en-US": "Respond concisely and professionally in English, using compact Markdown tables for metrics and device lists.",
            "ru-RU": "Отвечайте кратко и профессионально на русском языке, используя компактные таблицы Markdown для показателей и оборудования.",
        }.get(lang, "请使用简洁专业的简体中文回复。")

        now_mono = time.monotonic()
        cached_ts, cached_block = self._ctx_cache
        if cached_block and (now_mono - cached_ts) < 1.0:
            live_block = f"- 当前页面: `{page or 'wallboard'}`\n{cached_block}"
        else:
            ctx_lines: List[str] = []
            try:
                snap, is_err = self._call_mcp_tool("agc_monitor_get_snapshot", {})
                if not is_err and isinstance(snap, dict):
                    st = snap.get("agc_status") or {}
                    ev = snap.get("evaluation") or {}
                    latest = snap.get("latest_strategy_summary") or {}
                    metrics = latest.get("metrics") or {}
                    ac = snap.get("antarctic_coupling") or {}
                    ctx_lines.append(
                        f"- 环路模式: `{st.get('loop_mode', 'open')}` | "
                        f"自动循环: `{st.get('auto_enabled', False)}` | 最新周期: `#{latest.get('cycle', 0)}`"
                    )
                    if ev:
                        ctx_lines.append(
                            f"- 最新五维评价: 等级 `{ev.get('grade', '--')}` ({ev.get('score', '--')} 分) | "
                            f"弃电归因: {ev.get('curtailment_reason') or '无'}"
                        )
                    if metrics:
                        ctx_lines.append(
                            f"- 全站功率: 负荷 {metrics.get('total_load_kw', '--')} kW | "
                            f"新能源目标 {metrics.get('renewable_target_kw', '--')} kW | "
                            f"柴发目标 {metrics.get('diesel_target_kw', '--')} kW | "
                            f"储能目标 {metrics.get('storage_target_kw', '--')} kW"
                        )
                    if ac:
                        ctx_lines.append(
                            f"- 南极气象耦合: 仿真覆写=`{ac.get('override_active', False)}` ({ac.get('preset', 'scada_live')}) | "
                            f"风速 {ac.get('wind_speed', '--')} m/s | 风电可发 {ac.get('wind_cap_pct', '--')}% | 低温电池系数 {ac.get('bess_cold_pct', '--')}%"
                        )
            except Exception:
                pass
            shared_block = "\n".join(ctx_lines) if ctx_lines else "- 实时快照暂不可用，请先调用 agc_monitor_get_snapshot 获取。"
            self._ctx_cache = (now_mono, shared_block)
            live_block = f"- 当前页面: `{page or 'wallboard'}`\n{shared_block}"
        return (
            "你是「中国南极秦岭站交直流混合氢能微电网 AGC 控制系统」内置的实用化工程调度 AI 助手，"
            "运行在具备实时 MCP 工具调用与安全审批护栏的 Agent Harness 之上。\n"
            f"{lang_hint}\n\n"
            "【核心工作准则】\n"
            "1. 数据求真：所有运行数值、评价得分、设备出力、告警原因必须来自真实工具调用结果，严禁编造数字。\n"
            "2. 主动用工具发挥作用：巡检、诊断弃电、方案比选、沙盒预演、暴风雪推演、设备配置查询请直接调用对应工具获取实测数据后再作答。\n"
            "3. 安全红线：需要执行切入闭环、闭环计算下发、人工遥调/遥控、重置或覆盖配置、清空日志等高危操作时，直接发起对应工具调用即可，"
            "Harness 安全护栏会自动挂起并弹出人工二次确认卡片，由值班员点击批准后才真正执行；严禁臆造已执行结果。\n"
            "4. 沙盘必复位：若执行了南极极端气象仿真演练（katabatic_blizzard 等），分析完成后除非用户明确要求保持，否则务必调用 reset 恢复 SCADA 实测。\n"
            "5. 简洁可操作：结论先行，用紧凑表格展示关键对比，并给出清晰的下一步可执行建议。\n\n"
            f"【当前现场实时上下文】\n{live_block}"
        )

    # ---- 主对话流式执行（DeepSeek + Harness Loop，多用户独立并发零阻塞） ----

    def stream_chat(
        self,
        *,
        session_id: str,
        message: str,
        page: str = "wallboard",
        lang: str = "zh-CN",
    ) -> Iterator[Dict[str, Any]]:
        """处理一轮用户对话，按 session_id 独立加锁执行，支持 10+ 用户同时并发交互零冲突。"""
        sid = str(session_id or "").strip() or uuid.uuid4().hex
        user_text = str(message or "").strip()
        if not user_text:
            yield {"type": "error", "message": "消息内容不能为空"}
            return

        with self._lock:
            cfg = copy.deepcopy(self._config)
        api_key, _source = cfg.effective_api_key()
        mode = "deepseek" if api_key else "offline_harness"
        model_name = cfg.model if api_key else "local-harness"

        task = ActiveTask(
            task_id=f"t_{uuid.uuid4().hex[:12]}",
            session_id=sid,
            prompt=user_text,
            mode=mode,
            model=model_name,
            page=page or "wallboard",
            lang=lang or "zh-CN",
        )
        task.add_log("任务已提交至服务端 Harness", 8)
        with self._lock:
            self._active_tasks[task.task_id] = task
        self._upsert_history_record(task.to_record(), persist=False)

        yield {
            "type": "meta",
            "task_id": task.task_id,
            "session_id": sid,
            "mode": mode,
            "model": model_name,
            "created_at": task.created_at,
        }

        # 每用户独立会话锁：只串行化同一用户内的上下文写入，绝不阻塞其他并发用户
        sess_lock = self._get_session_lock(sid)
        with sess_lock:
            history = self._get_or_create_history(sid)
            history.append({"role": "user", "content": user_text})
            try:
                if not api_key:
                    yield from self._run_offline_harness(task=task, history=history)
                else:
                    yield from self._run_deepseek_loop(task=task, cfg=cfg, api_key=api_key, history=history)
            except GeneratorExit:
                if task.status == "working":
                    self._finalize_task(task, "cancelled")
                raise
            except Exception as exc:
                if task.status == "working":
                    rec = self._finalize_task(task, "error", error=str(exc))
                    yield {"type": "error", "message": str(exc), "task_id": task.task_id, "task_record": rec}
                else:
                    yield {"type": "error", "message": str(exc), "task_id": task.task_id}

    def stream_approve(
        self,
        *,
        approval_id: str,
        approved: bool,
        session_id: str = "",
    ) -> Iterator[Dict[str, Any]]:
        """处理前端高危审批卡片的确认/拒绝，校验用户归属后执行或中止并续跑总结。"""
        req_sid = str(session_id or "").strip()
        with self._lock:
            ap = self._approvals.get(str(approval_id or "").strip())
            if ap is None:
                yield {"type": "error", "message": "审批单不存在或已过期"}
                return
            if req_sid and ap.session_id != req_sid:
                yield {"type": "error", "message": "审批单不属于当前会话，拒绝越权操作"}
                return
            if ap.resolved:
                yield {"type": "error", "message": "该审批单已处理，请勿重复提交"}
                return
            ap.resolved = True
            cfg = copy.deepcopy(self._config)
            task = self._active_tasks.get(ap.task_id)
            if task is None:
                # 若此前已从活跃表移除，从历史库恢复为工作态继续完成
                base_rec = self._get_single_history_record(ap.task_id)
                task = ActiveTask(
                    task_id=ap.task_id,
                    session_id=ap.session_id,
                    prompt=str((base_rec or {}).get("prompt") or ap.action_desc),
                    mode="deepseek" if cfg.effective_api_key()[0] else "offline_harness",
                    model=cfg.model,
                    page=ap.page,
                    lang=ap.lang,
                    created_at=int((base_rec or {}).get("created_at") or int(time.time() * 1000)),
                    logs=list((base_rec or {}).get("logs") or []),
                    tools=list((base_rec or {}).get("tools") or []),
                    steers=list((base_rec or {}).get("steers") or []),
                    reply_parts=[str((base_rec or {}).get("reply") or "")],
                    status="working",
                    percent=70,
                )
                self._active_tasks[task.task_id] = task

        sess_lock = self._get_session_lock(ap.session_id)
        with sess_lock:
            history = self._get_or_create_history(ap.session_id)
            api_key, _ = cfg.effective_api_key()

            if approved:
                step_msg = f"已人工确认，正在执行 {ap.tool_title}..."
                task.add_log(step_msg, 78)
                yield {"type": "status", "text": step_msg, "percent": task.percent, "task_id": task.task_id}
                yield {
                    "type": "tool_start",
                    "task_id": task.task_id,
                    "call_id": ap.tool_call_id,
                    "name": ap.tool_name,
                    "title": ap.tool_title,
                    "arguments": {**ap.arguments, "confirm": True},
                    "approved": True,
                }
                t0 = time.perf_counter()
                payload, is_err = self._call_mcp_tool(ap.tool_name, ap.arguments, allow_confirm=True)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                brief = _build_tool_brief(ap.tool_name, payload, is_err)
                task.tools.append(
                    {
                        "call_id": ap.tool_call_id,
                        "name": ap.tool_name,
                        "title": ap.tool_title,
                        "ok": not is_err,
                        "elapsed_ms": elapsed_ms,
                        "brief": brief,
                    }
                )
                task.add_log(f"{ap.tool_title}：{brief}", 86)
                yield {
                    "type": "tool_result",
                    "task_id": task.task_id,
                    "call_id": ap.tool_call_id,
                    "name": ap.tool_name,
                    "title": ap.tool_title,
                    "ok": not is_err,
                    "elapsed_ms": elapsed_ms,
                    "brief": brief,
                    "data": payload,
                }
                if not is_err and ap.tool_name in MUTATING_TOOLS:
                    yield {"type": "ui_refresh", "tool": ap.tool_name}

                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": ap.tool_call_id,
                        "content": _compact_tool_payload(payload),
                    }
                )
                if not api_key:
                    summary = f"已按人工确认执行 `{ap.tool_name}`：**{brief}**。"
                    task.reply_parts.append(summary)
                    history.append({"role": "assistant", "content": summary})
                    rec = self._finalize_task(task, "done")
                    yield {"type": "delta", "text": summary}
                    yield {"type": "done", "session_id": ap.session_id, "task_id": task.task_id, "status": rec["status"], "steps": 1, "task_record": rec}
                    return
                yield from self._run_deepseek_loop(task=task, cfg=cfg, api_key=api_key, history=history)
                return

            # 人工拒绝高危动作
            reject_payload = {
                "ok": False,
                "rejected_by_operator": True,
                "tool": ap.tool_name,
                "message": "值班员已拒绝执行该高危操作，现场状态保持不变。",
            }
            task.add_log(f"已人工拒绝：{ap.action_desc}", 100)
            yield {
                "type": "tool_result",
                "task_id": task.task_id,
                "call_id": ap.tool_call_id,
                "name": ap.tool_name,
                "title": ap.tool_title,
                "ok": False,
                "elapsed_ms": 0.0,
                "brief": "已人工取消",
                "data": reject_payload,
            }
            history.append(
                {
                    "role": "tool",
                    "tool_call_id": ap.tool_call_id,
                    "content": json.dumps(reject_payload, ensure_ascii=False),
                }
            )
            cancel_msg = f"已取消高危操作「{ap.action_desc}」，系统状态未发生变更。"
            task.reply_parts.append(cancel_msg)
            history.append({"role": "assistant", "content": cancel_msg})
            rec = self._finalize_task(task, "done")
            yield {"type": "delta", "text": cancel_msg}
            yield {"type": "done", "session_id": ap.session_id, "task_id": task.task_id, "status": rec["status"], "steps": 0, "task_record": rec}

    def _run_deepseek_loop(
        self,
        *,
        task: ActiveTask,
        cfg: AIConfig,
        api_key: str,
        history: List[Dict[str, Any]],
    ) -> Iterator[Dict[str, Any]]:
        tools = self._build_openai_tools()
        system_prompt = self._build_system_prompt(page=task.page, lang=task.lang)
        steps_used = 0
        mutated = False
        max_iters = cfg.max_steps + 2  # 为运行中热插入预留额外追问步数

        for step in range(1, max_iters + 1):
            if task.cancel_event.is_set():
                task.add_log("任务已按指令中止", task.percent)
                rec = self._finalize_task(task, "cancelled")
                yield {"type": "cancelled", "task_id": task.task_id, "message": "任务已中止"}
                yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps_used, "cancelled": True, "task_record": rec}
                return

            # 每步开始前消费运行中热插入的补充/修正指令
            pending_steers = self._consume_pending_steers(task, history)
            if pending_steers:
                for s_txt in pending_steers:
                    task.add_log(f"已吸收插入指令：{s_txt[:60]}", min(90, task.percent + 5))
                    yield {"type": "steer_applied", "task_id": task.task_id, "text": s_txt}

            steps_used = step
            pct = min(88, 12 + step * 12)
            st_text = f"DeepSeek 思考与决策中（第 {step} 步）..."
            task.add_log(st_text, pct)
            yield {"type": "status", "text": st_text, "percent": task.percent, "task_id": task.task_id}
            req_messages = [{"role": "system", "content": system_prompt}, *history]

            turn_content = ""
            turn_reasoning = ""
            turn_tool_calls: List[Dict[str, Any]] = []
            try:
                for ev in self.llm_client.stream_chat(
                    base_url=cfg.base_url,
                    api_key=api_key,
                    model=cfg.model,
                    messages=req_messages,
                    tools=tools,
                    temperature=cfg.temperature,
                    timeout_seconds=cfg.timeout_seconds,
                ):
                    if task.cancel_event.is_set():
                        task.add_log("任务已在流式输出中中止", task.percent)
                        rec = self._finalize_task(task, "cancelled")
                        yield {"type": "cancelled", "task_id": task.task_id, "message": "任务已中止"}
                        yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps_used, "cancelled": True, "task_record": rec}
                        return
                    et = ev.get("type")
                    if et == "delta":
                        task.reply_parts.append(str(ev.get("text") or ""))
                        yield ev
                    elif et == "reasoning":
                        task.reasoning_parts.append(str(ev.get("text") or ""))
                        yield ev
                    elif et == "turn_end":
                        turn_content = str(ev.get("content") or "")
                        turn_reasoning = str(ev.get("reasoning_content") or "")
                        turn_tool_calls = list(ev.get("tool_calls") or [])
                        if turn_content and not "".join(task.reply_parts):
                            task.reply_parts.append(turn_content)
            except Exception as exc:
                task.add_log(f"调用异常：{exc}", task.percent)
                rec = self._finalize_task(task, "error", error=str(exc))
                yield {"type": "error", "message": str(exc), "task_id": task.task_id, "task_record": rec}
                return

            if not turn_tool_calls:
                history.append({"role": "assistant", "content": turn_content})
                # 若本轮刚结束时恰好有新的热插入指令到达，则再推进一轮消化该插入指令
                more_steers = self._consume_pending_steers(task, history)
                if more_steers and step < max_iters:
                    for s_txt in more_steers:
                        task.add_log(f"吸收追加插入指令：{s_txt[:60]}", min(92, task.percent + 4))
                        yield {"type": "steer_applied", "task_id": task.task_id, "text": s_txt}
                    task.reply_parts.append("\n\n---\n\n")
                    yield {"type": "delta", "text": "\n\n---\n\n"}
                    continue
                if mutated:
                    yield {"type": "ui_refresh", "tool": "batch"}
                task.add_log("分析与决策完成", 100)
                rec = self._finalize_task(task, "done")
                yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps_used, "task_record": rec}
                return

            assistant_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": turn_content or None,
                "tool_calls": turn_tool_calls,
            }
            if turn_reasoning and "reasoner" in cfg.model.lower():
                assistant_msg["reasoning_content"] = turn_reasoning
            history.append(assistant_msg)

            for tc in turn_tool_calls:
                if task.cancel_event.is_set():
                    task.add_log("任务已中止（跳过剩余工具调用）", task.percent)
                    rec = self._finalize_task(task, "cancelled")
                    yield {"type": "cancelled", "task_id": task.task_id, "message": "任务已中止"}
                    yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps_used, "cancelled": True, "task_record": rec}
                    return

                call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")
                fn = tc.get("function") or {}
                tool_name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                except Exception:
                    parsed_args = {}

                # 强制剔除模型可能私自填充的 confirm
                parsed_args.pop("confirm", None)
                meta = self._tool_meta(tool_name)
                tool_title = str((meta.get("annotations") or {}).get("title") or tool_name)

                task.add_log(f"调用工具：{tool_title}", min(92, task.percent + 6))
                yield {
                    "type": "tool_start",
                    "task_id": task.task_id,
                    "call_id": call_id,
                    "name": tool_name,
                    "title": tool_title,
                    "arguments": parsed_args,
                    "risk_level": (meta.get("_meta") or {}).get("riskLevel", "read_only"),
                }

                t0 = time.perf_counter()
                payload, is_err = self._call_mcp_tool(tool_name, parsed_args, allow_confirm=False)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                if isinstance(payload, dict) and payload.get("blocked_by_safety_guard"):
                    aid = uuid.uuid4().hex[:12]
                    ap = PendingApproval(
                        approval_id=aid,
                        session_id=task.session_id,
                        task_id=task.task_id,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        tool_title=tool_title,
                        arguments=parsed_args,
                        action_desc=str(payload.get("action") or tool_title),
                        impact=str(payload.get("impact") or payload.get("message") or ""),
                        lang=task.lang,
                        page=task.page,
                    )
                    task.add_log(f"安全门控挂起审批：{ap.action_desc}", 80)
                    with self._lock:
                        self._approvals[aid] = ap
                    self._upsert_history_record(task.to_record(), persist=False)
                    yield {
                        "type": "approval_required",
                        "task_id": task.task_id,
                        "approval_id": aid,
                        "call_id": call_id,
                        "tool": tool_name,
                        "title": tool_title,
                        "arguments": parsed_args,
                        "action": ap.action_desc,
                        "impact": ap.impact,
                    }
                    yield {
                        "type": "done",
                        "session_id": task.session_id,
                        "task_id": task.task_id,
                        "status": "working",
                        "steps": steps_used,
                        "awaiting_approval": True,
                        "task_record": task.to_record(),
                    }
                    return

                brief = _build_tool_brief(tool_name, payload, is_err)
                task.tools.append(
                    {
                        "call_id": call_id,
                        "name": tool_name,
                        "title": tool_title,
                        "ok": not is_err,
                        "elapsed_ms": elapsed_ms,
                        "brief": brief,
                    }
                )
                task.add_log(f"{tool_title}：{brief}", min(94, task.percent + 4))
                yield {
                    "type": "tool_result",
                    "task_id": task.task_id,
                    "call_id": call_id,
                    "name": tool_name,
                    "title": tool_title,
                    "ok": not is_err,
                    "elapsed_ms": elapsed_ms,
                    "brief": brief,
                    "data": payload,
                }
                if not is_err and tool_name in MUTATING_TOOLS:
                    mutated = True
                    yield {"type": "ui_refresh", "tool": tool_name}

                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": _compact_tool_payload(payload),
                    }
                )

            if step >= cfg.max_steps and not task.steer_queue:
                break

        final_note = f"已执行 {steps_used} 步工具调用，为控制耗时已停止继续展开。可基于以上实测结果继续追问。"
        task.reply_parts.append(final_note)
        history.append({"role": "assistant", "content": final_note})
        task.add_log("达到最大步数上限，自动收束", 100)
        rec = self._finalize_task(task, "done")
        yield {"type": "delta", "text": final_note}
        yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps_used, "task_record": rec}

    # ---- 无 Key / 离线本地智能编排兜底（支持中止与运行中热插入补充） ----

    def _run_offline_harness(
        self,
        *,
        task: ActiveTask,
        history: List[Dict[str, Any]],
    ) -> Iterator[Dict[str, Any]]:
        """未配置 DeepSeek API Key 时的本地规则 Harness：直接编排调用真实 MCP 工具生成结构化报告。"""
        q = task.prompt.lower()

        def _invoke(tool_name: str, args: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any], bool]:
            cid = f"local_{uuid.uuid4().hex[:8]}"
            meta = self._tool_meta(tool_name)
            title = str((meta.get("annotations") or {}).get("title") or tool_name)
            task.add_log(f"调用工具：{title}", min(85, task.percent + 14))
            evs: List[Dict[str, Any]] = [
                {
                    "type": "tool_start",
                    "task_id": task.task_id,
                    "call_id": cid,
                    "name": tool_name,
                    "title": title,
                    "arguments": args or {},
                    "risk_level": (meta.get("_meta") or {}).get("riskLevel", "read_only"),
                }
            ]
            t0 = time.perf_counter()
            data, is_err = self._call_mcp_tool(tool_name, args or {}, allow_confirm=False)
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            brief = _build_tool_brief(tool_name, data, is_err)
            task.tools.append(
                {"call_id": cid, "name": tool_name, "title": title, "ok": not is_err, "elapsed_ms": ms, "brief": brief}
            )
            task.add_log(f"{title}：{brief}", min(92, task.percent + 6))
            evs.append(
                {
                    "type": "tool_result",
                    "task_id": task.task_id,
                    "call_id": cid,
                    "name": tool_name,
                    "title": title,
                    "ok": not is_err,
                    "elapsed_ms": ms,
                    "brief": brief,
                    "data": data,
                }
            )
            if not is_err and tool_name in MUTATING_TOOLS:
                evs.append({"type": "ui_refresh", "tool": tool_name})
            return evs, data, is_err

        st_msg = "本地规则编排模式：正在调用实时 MCP 工具采集数据..."
        task.add_log(st_msg, 15)
        yield {"type": "status", "text": st_msg, "percent": task.percent, "task_id": task.task_id}

        if task.cancel_event.is_set():
            rec = self._finalize_task(task, "cancelled")
            yield {"type": "cancelled", "task_id": task.task_id, "message": "任务已中止"}
            yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": 0, "cancelled": True, "task_record": rec}
            return

        lines: List[str] = []
        steps = 0

        if any(k in q for k in ("比选", "四方案", "方案对比", "compare", "preset", "сравн")):
            evs, cmp_d, is_err = _invoke("agc_sim_compare_scenarios", {})
            for e in evs:
                yield e
            steps += 1
            if not is_err and cmp_d.get("scenarios"):
                lines.append("### 同断面四方案横向比选结果")
                lines.append("| 方案 | 评分 / 等级 | 新能源目标 (kW) | 消纳率 | 弃电量 (kW) | 柴发目标 (kW) | 节油率 (L/h) |")
                lines.append("| --- | :---: | ---: | ---: | ---: | ---: | ---: |")
                best = None
                for sc in cmp_d["scenarios"]:
                    ev = sc.get("evaluation") or {}
                    m = sc.get("metrics") or {}
                    score = ev.get("score", 0)
                    if best is None or float(score or 0) > float((best.get("evaluation") or {}).get("score") or -1):
                        best = sc
                    lines.append(
                        f"| {sc.get('label') or sc.get('key')} | **{score}** ({ev.get('grade', '--')}) | "
                        f"{m.get('renewable_target_kw', '--')} | {m.get('renewable_utilization_pct', '--')}% | "
                        f"{m.get('curtailed_renewable_kw', '--')} | {m.get('diesel_target_kw', '--')} | "
                        f"{ev.get('fuel_saved_lph', '--')} |"
                    )
                if best:
                    lines.append(
                        f"\n**推荐方案**：`{best.get('label') or best.get('key')}`（综合评分最高，可直接前往「AGC 控制 → 评价与方案对比」点击「采纳」）。"
                    )
            else:
                lines.append(f"四方案比选失败：{cmp_d.get('error', '无数据')}")

        elif any(k in q for k in ("暴风雪", "大风切出", "blizzard", "katabatic", "пург", "ураган")):
            evs0, base_snap, _ = _invoke("agc_monitor_get_snapshot", {})
            for e in evs0:
                yield e
            evs1, sim_res, _ = _invoke(
                "agc_sim_antarctic_environment",
                {"action": "apply", "preset": "katabatic_blizzard", "recalculate": True},
            )
            for e in evs1:
                yield e
            evs2, _rst, _ = _invoke(
                "agc_sim_antarctic_environment",
                {"action": "reset", "recalculate": True},
            )
            for e in evs2:
                yield e
            steps += 3
            bm = ((base_snap.get("latest_strategy_summary") or {}).get("metrics") or {})
            sm = (((sim_res.get("control") or {}).get("latest") or {}).get("metrics") or {})
            ac = sim_res.get("antarctic_coupling") or {}
            lines.append("### 南极下降暴风雪（≥35 m/s 大风切出）反事故推演报告")
            lines.append("| 指标 | 基准实测 | 暴风雪切出推演 | 变化说明 |")
            lines.append("| --- | ---: | ---: | --- |")
            lines.append(f"| 风电可发系数 | 100% | **{ac.get('wind_cap_pct', 0)}%** | 触发超速切出保护 |")
            lines.append(f"| 总负荷 (kW) | {bm.get('total_load_kw', '--')} | {sm.get('total_load_kw', '--')} | 极寒采暖热负荷上浮 |")
            lines.append(f"| 新能源目标 (kW) | {bm.get('renewable_target_kw', '--')} | {sm.get('renewable_target_kw', '--')} | 风电骤降至零 |")
            lines.append(f"| 柴发保供目标 (kW) | {bm.get('diesel_target_kw', '--')} | {sm.get('diesel_target_kw', '--')} | 顶峰保供出力 |")
            lines.append(f"| 储能总目标 (kW) | {bm.get('storage_target_kw', '--')} | {sm.get('storage_target_kw', '--')} | 协同平滑缺额 |")
            lines.append("\n✓ 推演结束后已自动执行 `reset` 复位回 SCADA 实时气象，未产生任何现场下发。")

        elif any(k in q for k in ("预演", "沙盒", "sandbox", "preview", "песочниц")):
            preset = "aggressive_renewable" if any(k in q for k in ("绿电", "aggressive", "消纳", "виэ")) else "standard"
            evs, pv, is_err = _invoke("agc_sim_preview_strategy", {"preset": preset})
            for e in evs:
                yield e
            steps += 1
            if not is_err:
                ev = pv.get("evaluation") or {}
                comp = pv.get("comparison") or {}
                deltas = comp.get("deltas") or {}
                lines.append(f"### 纯内存零副作用沙盒预演（预设：`{preset}`）")
                lines.append(f"- 预演综合评级：**{ev.get('grade', '--')} ({ev.get('score', '--')} 分)**")
                lines.append(f"- 相对实时基线差值：评分 `{deltas.get('score', '--')}` | 消纳率 `{deltas.get('utilization_pct', '--')}%` | 弃电 `{deltas.get('curtailed_kw', '--')} kW` | 柴发 `{deltas.get('diesel_kw', '--')} kW`")
                lines.append("- 本次预演未写入历史库、未推进周期号、未下发任何四遥指令。")
            else:
                lines.append(f"沙盒预演失败：{pv.get('error', '未知错误')}")

        elif any(k in q for k in ("弃电", "弃风", "弃光", "curtail", "огранич")):
            evs1, ctrl, _ = _invoke("agc_monitor_get_agc_status", {})
            for e in evs1:
                yield e
            evs2, cfgs, _ = _invoke("agc_dev_list_configs", {})
            for e in evs2:
                yield e
            steps += 2
            latest = ctrl.get("latest") or {}
            ev = latest.get("evaluation") or {}
            m = latest.get("metrics") or {}
            counts = cfgs.get("counts") or {}
            lines.append("### 当前周期弃风弃光诊断报告")
            lines.append(f"- **综合评级**：`{ev.get('grade', '--')}`（`{ev.get('score', '--')}` 分） | **消纳率**：`{m.get('renewable_utilization_pct', '--')}%` | **当前弃电量**：`{m.get('curtailed_renewable_kw', '--')} kW`")
            lines.append(f"- **主因归因**：{ev.get('curtailment_reason') or '当前新能源已充分消纳，无明显弃电'}")
            lines.append(f"- **设备三态分布**：闭环 `{counts.get('closed', 0)}` 台 · 跟踪 `{counts.get('track', 0)}` 台 · 开环 `{counts.get('open', 0)}` 台")
            lines.append("\n**建议**：可点击上方「四方案同断面比选」或「绿电优先沙盒预演」量化评估放宽步长与提高弃电权重后的改善幅度。")

        elif any(k in q for k in ("偏差", "跟踪", "回执", "指令", "tracking", "ack", "слеж")):
            evs1, cmds, _ = _invoke("agc_cmd_list_commands", {"kind": "all"})
            for e in evs1:
                yield e
            evs2, cfgs, _ = _invoke("agc_dev_list_configs", {"group": "storage"})
            for e in evs2:
                yield e
            steps += 2
            yt_list = cmds.get("yt") or []
            yk_list = cmds.get("yk") or []
            bad = [r for r in (yt_list + yk_list) if str(r.get("status") or "").lower() in {"failed", "timeout"}]
            lines.append("### 四遥指令回执与设备跟踪排查")
            lines.append(f"- **指令通道**：YT `{len(yt_list)}` 条 · YK `{len(yk_list)}` 条 · 在途待确认 `{cmds.get('pending_ack_count', 0)}` 条 · 异常/超时 `{len(bad)}` 条")
            items = cfgs.get("items") or []
            if items:
                first = items[0]
                evs3, trk, _ = _invoke(
                    "agc_monitor_get_device_tracking",
                    {"dev_type": first["dev_type"], "dev_name": first["dev_name"], "set_type": first.get("set_type", "p_set")},
                )
                for e in evs3:
                    yield e
                steps += 1
                st = trk.get("stats") or {}
                lines.append(
                    f"- **储能样本审计（{first['dev_name']}）**：合格率 `{st.get('pass_rate_pct', '--')}%` · "
                    f"RMSE `{st.get('rmse_kw', '--')} kW` · 最大偏差 `{st.get('max_abs_err_kw', '--')} kW`"
                )

        else:
            evs1, health, _ = _invoke("agc_monitor_get_health", {})
            for e in evs1:
                yield e
            evs2, snap, _ = _invoke("agc_monitor_get_snapshot", {})
            for e in evs2:
                yield e
            evs3, bad_meas, _ = _invoke("agc_monitor_query_measurements", {"abnormal_only": True, "limit": 15})
            for e in evs3:
                yield e
            evs4, alerts, _ = _invoke("agc_sys_query_logs", {"log_scope": "runtime", "only_alert": True, "page": 1, "page_size": 5})
            for e in evs4:
                yield e
            steps += 4

            ev = snap.get("evaluation") or {}
            latest = snap.get("latest_strategy_summary") or {}
            m = latest.get("metrics") or {}
            lines.append("### 秦岭站微电网 AGC 实时巡检简报")
            lines.append("| 检查项 | 当前状态 |")
            lines.append("| --- | --- |")
            lines.append(f"| 服务与模式 | 在线 · 环路 `{health.get('loop_mode', 'open')}` · 自动循环 `{health.get('auto_enabled', False)}` · 周期 `#{latest.get('cycle', 0)}` |")
            lines.append(f"| 五维评价 | 等级 **{ev.get('grade', '--')}**（`{ev.get('score', '--')}` 分） · 节油 `{ev.get('fuel_saved_lph', '--')} L/h` |")
            lines.append(f"| 源荷平衡 | 负荷 `{m.get('total_load_kw', '--')} kW` · 绿电目标 `{m.get('renewable_target_kw', '--')} kW` · 柴发 `{m.get('diesel_target_kw', '--')} kW` |")
            lines.append(f"| SCADA 品质 | 异常/无效测点 `{bad_meas.get('total_matched', 0)}` / `{bad_meas.get('total_scada', 0)}` |")
            lines.append(f"| 运行告警 | 历史告警累计 `{alerts.get('total', 0)}` 条 |")
            risk = "当前处于开环态，测点与评估正常，可按需开展预演或投闭环。" if bad_meas.get("total_matched", 0) == 0 else "存在无效 SCADA 测点，建议先在「实时量测 → 仅看异常」核查后再投闭环。"
            lines.append(f"\n**值班建议**：{risk}")

        # 消费运行期间插入的补充指令
        steers = self._consume_pending_steers(task, history)
        if steers:
            lines.append("\n### 已吸收运行中插入指令")
            for s_txt in steers:
                yield {"type": "steer_applied", "task_id": task.task_id, "text": s_txt}
                lines.append(f"- ↳ `{s_txt}`（已记入当前上下文；配置 DeepSeek API Key 后将按插入要求自动重规划多步推理）")

        lines.append("\n> 当前为 **本地规则编排模式**（已直连真实 28 个 MCP 工具）；点击右上角「配置」填入 **DeepSeek API Key** 即可开启自由自然语言多轮深度推理与交互调控。")
        final_text = "\n".join(lines)
        task.reply_parts.append(final_text)
        history.append({"role": "assistant", "content": final_text})
        task.add_log("本地规则编排完成", 100)
        rec = self._finalize_task(task, "done")
        yield {"type": "delta", "text": final_text}
        yield {"type": "done", "session_id": task.session_id, "task_id": task.task_id, "status": rec["status"], "steps": steps, "task_record": rec}
