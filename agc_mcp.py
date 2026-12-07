"""秦岭微电网 AGC 控制系统标准 MCP（Model Context Protocol）服务封装。

设计目标：
1. 传输协议统一以 Streamable HTTP 为主（挂载于 ``POST /mcp`` 与 ``POST /api/mcp``，
   同时兼容独立端口 Streamable HTTP 与 ``stdio`` 模式），零外部强依赖即可在主 Web 进程内运行。
2. 完整实现标准 MCP JSON-RPC 2.0 能力：
   ``initialize``、``ping``、``tools/list``、``tools/call``、
   ``resources/list``、``resources/read``、``prompts/list``、``prompts/get``。
3. 命名与安全分级：
   - 所有工具由统一适配层按业务模块自动装配前缀（默认 ``agc_<module>_<action>``）；
   - 高危写/控机类工具在描述、``annotations`` 与 ``_meta`` 中清晰标注风险等级，
     并在执行层对闭环投入、人工四遥下发、重置/覆盖配置与清空日志强制实施 ``confirm=True`` 安全门控。
"""

from __future__ import annotations

import gzip
import http.client
import json
import math
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urlparse

import config
from runtime_log import (
    DEFAULT_RETENTION_DAYS as RUNTIME_LOG_DEFAULT_RETENTION_DAYS,
    MAX_RETENTION_DAYS as RUNTIME_LOG_MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS as RUNTIME_LOG_MIN_RETENTION_DAYS,
)

if TYPE_CHECKING:
    from agc_service import AGCRealtimeService

MCP_SERVER_NAME = "qinling-agc-mcp"
MCP_SERVER_VERSION = "2.2.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

# 底层求解器仅供前端拓扑调试使用的超大嵌套结构键（MCP 返回默认剥离，避免单次响应膨胀 26KB+）
_HEAVY_METRICS_KEYS = frozenset(
    {
        "dcTransferGroups",
        "optimizationIslands",
        "hydrogenControl",
        "directGridFormingDcGroups",
        "directStorageDcGroups",
        "acComponentDispatch",
    }
)

# 风险等级与统一标注前缀映射
RISK_META: Dict[str, Dict[str, Any]] = {
    "read_only": {
        "tag": "[只读]",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
        "requiresConfirm": False,
    },
    "simulation": {
        "tag": "[沙盘推演·零下发]",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
        "requiresConfirm": False,
    },
    "write_config": {
        "tag": "[配置写入]",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
        "requiresConfirm": False,
    },
    "high_risk_control": {
        "tag": "[高危·写库/控机·需confirm=true]",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
        "requiresConfirm": True,
    },
    "safety_estop": {
        "tag": "[安全保护·紧急停控]",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
        "requiresConfirm": False,
    },
}


def _json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def _default_web_base_url() -> str:
    """动态从 config.py 推导默认在线 AGC Web 服务地址。"""
    host = config.get_host()
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    return f"http://{host}:{config.get_port('web')}"


def _normalize_loopback_base_url(base_url: Optional[str]) -> str:
    """将 localhost 归一化为 127.0.0.1，避免 Windows 下代理连接撞 IPv6 2 秒超时。"""
    raw = str(base_url or _default_web_base_url()).strip().rstrip("/")
    parsed = urlparse(raw)
    if (parsed.hostname or "").lower() == "localhost":
        port_part = f":{parsed.port}" if parsed.port else ""
        scheme = parsed.scheme or "http"
        path_part = (parsed.path or "").rstrip("/")
        return f"{scheme}://127.0.0.1{port_part}{path_part}"
    return raw


def _slim_strategy_metrics(metrics: Any) -> Any:
    """剔除仅供底层拓扑调试的超重嵌套矩阵，保留全部标量与核心汇总指标（削减约 95% 体积）。"""
    if not isinstance(metrics, Mapping):
        return metrics
    return {k: v for k, v in metrics.items() if k not in _HEAVY_METRICS_KEYS}


def _slim_strategy_obj(strat: Any, *, include_internal_metrics: bool = False) -> Any:
    if not isinstance(strat, Mapping):
        return strat
    out = dict(strat)
    if not include_internal_metrics and "metrics" in out:
        out["metrics"] = _slim_strategy_metrics(out.get("metrics"))
    return out


def _downsample_points(points: Sequence[Any], max_points: int) -> List[Any]:
    n = len(points)
    if n <= max_points or max_points < 2:
        return list(points)
    step = (n - 1) / float(max_points - 1)
    idxs = [round(i * step) for i in range(max_points)]
    return [points[i] for i in idxs]


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, iv))


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or str(val).strip() == "":
        return None
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"参数必须为有限数值: {val!r}")
    return num


def _build_curve_template_points(
    template: str,
    *,
    p_min: Optional[float],
    p_max: Optional[float],
    current_kw: Optional[float],
) -> List[float]:
    """按常用日计划模板生成 96 点（15 分钟步长）功率序列。"""
    lo = float(p_min) if p_min is not None and math.isfinite(float(p_min)) else 0.0
    hi = float(p_max) if p_max is not None and math.isfinite(float(p_max)) else 100.0
    if hi < lo:
        hi = lo
    span = max(0.0, hi - lo)
    cur = float(current_kw) if current_kw is not None and math.isfinite(float(current_kw)) else max(lo, 0.0)

    def _clamp_v(v: float) -> float:
        return round(min(hi, max(lo, v)), 3)

    tpl = str(template or "").strip().lower()
    pts: List[float] = []
    for i in range(96):
        hour = (i * 15.0) / 60.0
        if tpl == "current":
            pts.append(_clamp_v(cur))
        elif tpl == "zero":
            pts.append(_clamp_v(0.0))
        elif tpl == "half":
            pts.append(_clamp_v(lo + span * 0.5 if lo >= 0 else hi * 0.5))
        elif tpl == "pv_bell":
            s = math.sin(((hour - 6.0) / 12.0) * math.pi) if 6.0 <= hour <= 18.0 else 0.0
            base = max(lo, 0.0)
            pts.append(_clamp_v(base + max(0.0, hi - base) * (s ** 1.3)))
        elif tpl == "double_peak":
            p1 = math.exp(-(((hour - 10.5) / 2.6) ** 2))
            p2 = math.exp(-(((hour - 19.5) / 2.8) ** 2))
            ratio = 0.25 + 0.7 * max(p1, p2)
            pts.append(_clamp_v(lo + span * ratio))
        else:
            raise ValueError(
                f"不支持的曲线模板: {template!r}，可选: current / zero / half / pv_bell / double_peak"
            )
    return pts


class AGCBackendBridge:
    """AGC 后端统一桥接层。

    支持三种运行形态：
    - ``inproc``：直接复用主 Web 服务内存中的 ``AGCRealtimeService`` 实例（零网络开销、无锁竞争）；
    - ``proxy``：通过 HTTP 转发至已在运行的在线 AGC Web 服务（如 ``http://127.0.0.1:8765``）；
    - ``embedded``：独立进程按需创建本地 ``AGCRealtimeService``（适合离线分析与测试）。
    """

    def __init__(
        self,
        *,
        service: Optional[AGCRealtimeService] = None,
        mode: str = "auto",
        base_url: Optional[str] = None,
        workspace: Optional[str | Path] = None,
        runtime: Optional[str] = None,
        scene: Optional[str] = None,
        model_db: Optional[str | Path] = None,
        scada_db: Optional[str | Path] = None,
        svg_path: Optional[str | Path] = None,
        agc_db: Optional[str | Path] = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._service: Optional[AGCRealtimeService] = service
        self._owns_service: bool = False
        self.mode = str(mode or "auto").strip().lower()
        self.base_url = _normalize_loopback_base_url(base_url)
        self._parsed_base = urlparse(self.base_url)
        self._base_path = (self._parsed_base.path or "").rstrip("/")
        self._workspace = workspace
        self._runtime = runtime
        self._scene = scene
        self._model_db = model_db
        self._scada_db = scada_db
        self._svg_path = svg_path
        self._agc_db = agc_db
        self.timeout_seconds = max(2.0, float(timeout_seconds))
        self._lock = threading.RLock()
        self._http_local = threading.local()
        self._open_conns: set[http.client.HTTPConnection] = set()

        if service is not None:
            self.resolved_mode = "inproc"
        elif self.mode == "proxy":
            self.resolved_mode = "proxy"
        elif self.mode == "embedded":
            self.resolved_mode = "embedded"
        else:
            self.resolved_mode = "auto"

    def _close_thread_conn(self) -> None:
        conn = getattr(self._http_local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            with self._lock:
                self._open_conns.discard(conn)
            self._http_local.conn = None

    def _get_thread_conn(self, timeout: Optional[float] = None) -> http.client.HTTPConnection:
        conn = getattr(self._http_local, "conn", None)
        t_val = float(timeout or self.timeout_seconds)
        if conn is not None:
            conn.timeout = t_val
            return conn
        host = self._parsed_base.hostname or config.get_host()
        is_https = (self._parsed_base.scheme or "http").lower() == "https"
        port = self._parsed_base.port or (443 if is_https else 80)
        cls = http.client.HTTPSConnection if is_https else http.client.HTTPConnection
        conn = cls(host, port, timeout=t_val)
        self._http_local.conn = conn
        with self._lock:
            self._open_conns.add(conn)
        return conn

    def _http_request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        payload: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        target = f"{self._base_path}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean:
                target = f"{target}?{urlencode(clean)}"
        body: Optional[bytes] = None
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if payload is not None:
            body = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn = self._get_thread_conn(timeout=timeout)
            try:
                conn.request(method, target, body=body, headers=headers)
                if conn.sock is not None:
                    try:
                        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                resp = conn.getresponse()
                raw = resp.read()
                if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                status = int(resp.status)
                if status >= 400:
                    body_text = raw.decode("utf-8", errors="ignore")
                    try:
                        parsed = json.loads(body_text)
                        msg = parsed.get("error") or parsed.get("message") or body_text
                    except Exception:
                        msg = body_text or resp.reason
                    raise ValueError(f"AGC 后端返回 HTTP {status}: {msg}")
                return json.loads(raw.decode("utf-8"))
            except ValueError:
                raise
            except Exception as exc:
                self._close_thread_conn()
                last_exc = exc
                if attempt == 0:
                    continue
        raise RuntimeError(f"无法连接在线 AGC 服务 ({self.base_url}): {last_exc}") from last_exc

    def close(self) -> None:
        self._close_thread_conn()
        with self._lock:
            for c in list(self._open_conns):
                try:
                    c.close()
                except Exception:
                    pass
            self._open_conns.clear()
            if self._owns_service and self._service is not None:
                try:
                    self._service.close()
                finally:
                    self._service = None
                    self._owns_service = False

    def _probe_proxy(self) -> bool:
        try:
            data = self._http_request_json("GET", "/api/health", timeout=1.5)
            return bool(isinstance(data, Mapping) and data.get("ok"))
        except Exception:
            return False

    def _ensure_backend(self) -> Tuple[str, Optional[AGCRealtimeService]]:
        with self._lock:
            if self._service is not None:
                return "inproc" if not self._owns_service else "embedded", self._service
            if self.resolved_mode == "proxy":
                return "proxy", None
            if self.resolved_mode == "auto":
                if self._probe_proxy():
                    self.resolved_mode = "proxy"
                    return "proxy", None
                self.resolved_mode = "embedded"
            # 延迟导入重型算法与服务依赖（proxy 模式启动零加载 numpy/scipy）
            from agc_service import AGCRealtimeService as _SvcCls

            kwargs: Dict[str, Any] = {"start_background": False}
            if self._workspace is not None:
                kwargs["workspace"] = self._workspace
            if self._runtime is not None:
                kwargs["runtime"] = self._runtime
            if self._scene is not None:
                kwargs["scene"] = self._scene
            if self._model_db is not None:
                kwargs["model_db"] = self._model_db
            if self._scada_db is not None:
                kwargs["scada_db"] = self._scada_db
            if self._svg_path is not None:
                kwargs["svg_path"] = self._svg_path
            if self._agc_db is not None:
                kwargs["agc_db"] = self._agc_db
            self._service = _SvcCls(**kwargs)
            self._owns_service = True
            return "embedded", self._service

    def _http_get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        return self._http_request_json("GET", path, params=params)

    def _http_post(self, path: str, payload: Optional[Mapping[str, Any]] = None) -> Any:
        return self._http_request_json("POST", path, payload=dict(payload or {}))

    def _http_put(self, path: str, payload: Optional[Mapping[str, Any]] = None) -> Any:
        return self._http_request_json("PUT", path, payload=dict(payload or {}))

    # ---- 统一业务方法（自动路由至进程内服务或在线 HTTP 代理） ----

    def get_health(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            res = self._http_get("/api/health")
            res["mcp_backend_mode"] = "proxy"
            res["mcp_base_url"] = self.base_url
            return res
        assert svc is not None
        return {
            "ok": True,
            "service": "qinling-agc",
            "started_at": svc.started_at,
            "workspace": str(svc.workspace_root),
            "scene": svc.scene,
            "model_db": str(svc.adapter.model_db),
            "scada_db": str(svc.adapter.scada_db),
            "svg_file": str(svc.adapter.svg_file or ""),
            "agc_db": str(svc.store.path),
            "auto_enabled": svc.auto_enabled,
            "loop_mode": svc.loop_mode,
            "worker_alive": bool(svc._worker_thread is not None and svc._worker_thread.is_alive()),
            "ack_watcher_alive": bool(svc._ack_watcher_thread is not None and svc._ack_watcher_thread.is_alive()),
            "mcp_backend_mode": mode,
        }

    def get_snapshot(self, *, include_static: bool = False, lite: bool = False) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/snapshot",
                {"static": "1" if include_static else "0", "lite": "1" if lite else "0"},
            )
        assert svc is not None
        return svc.get_snapshot_payload(include_static=include_static, lite=lite)

    def get_model(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/model")
        assert svc is not None
        snap = svc.get_snapshot_payload(include_static=True)
        return {
            "model": snap.get("model", {}),
            "devices": snap.get("devices", []),
            "device_parameters": snap.get("device_parameters", {}),
        }

    def get_measurement_trace(
        self,
        *,
        dev_type: str,
        dev_name: str,
        meas_type: str,
        window_minutes: int = 60,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/measurements/trace",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "meas_type": meas_type,
                    "window": window_minutes,
                },
            )
        assert svc is not None
        pts = svc.get_measurement_trace(dev_type, dev_name, meas_type, window_minutes=window_minutes)
        return {
            "dev_type": dev_type,
            "dev_name": dev_name,
            "meas_type": meas_type,
            "window_minutes": window_minutes,
            "points": pts,
        }

    def get_agc_control(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/agc/control")
        assert svc is not None
        return svc.get_agc_control_payload()

    def get_strategy_cycle(self, cycle: Optional[int] = None) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/agc/strategy", {"cycle": cycle} if cycle is not None else None)
        assert svc is not None
        return svc.get_strategy_cycle_payload(cycle)

    def query_trend(
        self,
        *,
        window_minutes: int = 60,
        limit: int = 240,
        end_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/agc/trend",
                {"window": window_minutes, "limit": limit, "end_epoch_ms": end_epoch_ms},
            )
        assert svc is not None
        return svc.store.query_trend(
            window_minutes=window_minutes,
            end_epoch_ms=end_epoch_ms,
            limit=limit,
        )

    def get_device_tracking(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str = "p_set",
        window_minutes: int = 60,
        limit: int = 300,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/agc/device-tracking",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "window": window_minutes,
                    "limit": limit,
                },
            )
        assert svc is not None
        return svc.get_device_tracking_payload(
            dev_type=dev_type,
            dev_name=dev_name,
            set_type=set_type,
            window_minutes=window_minutes,
            limit=limit,
        )

    def get_presets(self) -> Dict[str, Any]:
        mode, _svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/agc/presets")
        from agc_engine import RenewableControlSettings as _SettingsCls
        from agc_service import STRATEGY_PRESETS as _PRESETS, _settings_to_dict as _to_dict

        def_d = _to_dict(_SettingsCls())
        return {
            "presets": _PRESETS,
            "default_derating": {
                "storage_charge_derating_curve": def_d.get("storage_charge_derating_curve", []),
                "storage_discharge_derating_curve": def_d.get("storage_discharge_derating_curve", []),
            },
        }

    def preview_strategy(
        self,
        *,
        override_settings: Optional[Mapping[str, Any]] = None,
        preset: Optional[str] = None,
        override_device_configs: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            body: Dict[str, Any] = {}
            if override_settings:
                body["settings"] = dict(override_settings)
            if preset:
                body["preset"] = preset
            if override_device_configs:
                body["device_configs"] = dict(override_device_configs)
            return self._http_post("/api/agc/preview", body)
        assert svc is not None
        return svc.preview_control_cycle(
            override_settings=dict(override_settings) if override_settings else None,
            preset=preset,
            override_device_configs=dict(override_device_configs) if override_device_configs else None,
        )

    def compare_scenarios(self, *, custom_settings: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/agc/compare",
                {"settings": dict(custom_settings)} if custom_settings else {},
            )
        assert svc is not None
        return svc.compare_control_scenarios(
            custom_settings=dict(custom_settings) if custom_settings else None
        )

    def simulate_environment(
        self,
        *,
        action: str = "apply",
        preset: str = "custom",
        wind_speed: Optional[float] = None,
        solar_irradiance: Optional[float] = None,
        air_temperature: Optional[float] = None,
        icing_ratio: Optional[float] = None,
        load_thermal_pct: Optional[float] = None,
        recalculate: bool = True,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        act = str(action or "apply").strip().lower()
        if mode == "proxy":
            return self._http_post(
                "/api/agc/environment",
                {
                    "action": act,
                    "preset": preset,
                    "wind_speed": wind_speed,
                    "solar_irradiance": solar_irradiance,
                    "air_temperature": air_temperature,
                    "icing_ratio": icing_ratio,
                    "load_thermal_pct": load_thermal_pct,
                    "recalculate": recalculate,
                },
            )
        assert svc is not None
        if act == "reset":
            return svc.reset_environment_override(recalculate=recalculate)
        return svc.set_environment_override(
            preset=preset,
            wind_speed=wind_speed,
            solar_irradiance=solar_irradiance,
            air_temperature=air_temperature,
            icing_ratio=icing_ratio,
            load_thermal_pct=load_thermal_pct,
            recalculate=recalculate,
        )

    def control_action(self, action: str, **kwargs: Any) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        act = str(action or "").strip().lower()
        if mode == "proxy":
            return self._http_post("/api/agc/control", {"action": act, **kwargs})
        assert svc is not None
        if act == "calculate_once":
            return {"ok": True, "control": svc.run_control_cycle(trigger="manual")}
        if act == "start":
            return {"ok": True, "control": svc.set_auto_enabled(True)}
        if act == "stop":
            return {"ok": True, "control": svc.set_auto_enabled(False)}
        if act == "set_mode":
            return {"ok": True, "control": svc.set_loop_mode(str(kwargs.get("loop_mode") or "open"))}
        if act == "save_settings":
            return {
                "ok": True,
                "control": svc.update_control_parameters(
                    kwargs.get("settings") or {},
                    preset=str(kwargs.get("preset") or "custom"),
                ),
            }
        if act == "apply_preset":
            return {
                "ok": True,
                "control": svc.update_control_parameters(
                    {},
                    preset=str(kwargs.get("preset") or "standard"),
                ),
            }
        if act == "reload_model":
            return {"ok": True, "control": svc.reload_model()}
        raise ValueError(f"不支持的控制动作: {action}")

    def emergency_stop(self, reason: str) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post("/api/agc/emergency-stop", {"reason": reason})
        assert svc is not None
        return {"ok": True, "control": svc.emergency_stop(reason=reason)}

    def list_device_configs(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/device-configs")
        assert svc is not None
        return svc.get_device_configs_payload()

    def save_device_configs(self, items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post("/api/device-configs", {"items": list(items)})
        assert svc is not None
        return {"ok": True, **svc.save_device_configs(list(items))}

    def reset_device_configs(
        self,
        *,
        dev_type: str = "",
        dev_name: str = "",
        set_type: str = "",
        reset_curves: bool = False,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/device-configs/reset",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "reset_curves": reset_curves,
                },
            )
        assert svc is not None
        return {
            "ok": True,
            **svc.reset_device_configs(
                dev_type=dev_type,
                dev_name=dev_name,
                set_type=set_type,
                reset_curves=reset_curves,
            ),
        }

    def get_device_curve(self, *, dev_type: str, dev_name: str, set_type: str = "p_set") -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/device-configs/curve",
                {"dev_type": dev_type, "dev_name": dev_name, "set_type": set_type},
            )
        assert svc is not None
        return svc.get_device_curve_payload(dev_type=dev_type, dev_name=dev_name, set_type=set_type)

    def save_device_curve(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str,
        points: Sequence[float],
        curve_interp: Optional[str] = None,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/device-configs/curve",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "points": list(points),
                    "curve_interp": curve_interp,
                },
            )
        assert svc is not None
        return {
            "ok": True,
            **svc.save_device_curve(
                dev_type=dev_type,
                dev_name=dev_name,
                set_type=set_type,
                points=list(points),
                curve_interp=curve_interp,
            ),
        }

    def copy_device_curve(
        self,
        *,
        source_name: str,
        points: Sequence[float],
        targets: Sequence[Mapping[str, Any]],
        curve_interp: Optional[str] = None,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/device-configs/curve/copy",
                {
                    "source_name": source_name,
                    "points": list(points),
                    "curve_interp": curve_interp,
                    "targets": list(targets),
                },
            )
        assert svc is not None
        return {
            "ok": True,
            **svc.copy_device_curve_to_targets(
                source_name=source_name,
                points=list(points),
                curve_interp=curve_interp,
                targets=list(targets),
            ),
        }

    def export_device_scheme(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/device-configs/export")
        assert svc is not None
        return svc.export_device_config_bundle()

    def import_device_scheme(self, bundle: Mapping[str, Any]) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post("/api/device-configs/import", dict(bundle))
        assert svc is not None
        return {"ok": True, **svc.import_device_config_bundle(dict(bundle))}

    def list_commands(self, *, only_active: bool = False, origin: str = "all") -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/commands",
                {"only_active": "1" if only_active else "0", "origin": origin},
            )
        assert svc is not None
        return svc.get_commands_payload(only_active=only_active, origin=origin)

    def get_command_trace(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str,
        window_minutes: int = 60,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get(
                "/api/commands/trace",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "window": window_minutes,
                },
            )
        assert svc is not None
        pts = svc.store.query_command_trace(
            dev_type=dev_type,
            dev_name=dev_name,
            set_type=set_type,
            window_minutes=window_minutes,
        )
        return {"points": pts, "window_minutes": window_minutes}

    def execute_manual_command(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str,
        value: Any,
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/commands/manual",
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "value": value,
                },
            )
        assert svc is not None
        return svc.execute_manual_command(
            dev_type=dev_type,
            dev_name=dev_name,
            set_type=set_type,
            value=value,
        )

    def query_logs(
        self,
        *,
        log_scope: str = "control",
        page: int = 1,
        page_size: int = 20,
        level: str = "all",
        log_type: str = "all",
        only_alert: bool = False,
        keyword: str = "",
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        scope = str(log_scope or "control").strip().lower()
        if mode == "proxy":
            if scope == "runtime":
                return self._http_get(
                    "/api/runtime-logs",
                    {
                        "page": page,
                        "page_size": page_size,
                        "log_type": log_type,
                        "only_alert": "1" if only_alert else "0",
                        "keyword": keyword,
                    },
                )
            return self._http_get(
                "/api/agc/logs",
                {"page": page, "page_size": page_size, "level": level, "keyword": keyword},
            )
        assert svc is not None
        if scope == "runtime":
            return svc.store.query_runtime_logs(
                page=page,
                page_size=page_size,
                log_type=log_type,
                only_alert=only_alert,
                keyword=keyword,
            )
        return svc.store.query_control_logs(
            page=page,
            page_size=page_size,
            level=level,
            keyword=keyword,
        )

    def get_runtime_settings(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_get("/api/runtime-settings")
        assert svc is not None
        return svc.store.load_runtime_settings()

    def update_runtime_settings(
        self,
        *,
        backend: Optional[Mapping[str, Any]] = None,
        web: Optional[Mapping[str, Any]] = None,
        reset_scope: str = "",
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return self._http_post(
                "/api/runtime-settings",
                {
                    "backend": dict(backend) if backend else None,
                    "web": dict(web) if web else None,
                    "reset_scope": reset_scope,
                },
            )
        assert svc is not None
        saved = svc.update_runtime_settings(
            backend=dict(backend) if backend else None,
            web=dict(web) if web else None,
            reset_scope=reset_scope,
        )
        return {"ok": True, "runtime_settings": saved}

    def maintain_history(self, action: str) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        act = str(action or "").strip().lower()
        if mode == "proxy":
            if act == "prune_history":
                return self._http_post("/api/agc/prune-history", {})
            if act == "clear_control_logs":
                return self._http_post("/api/agc/logs/clear", {})
            if act == "clear_runtime_logs":
                return self._http_post("/api/runtime-logs/clear", {})
            raise ValueError(f"不支持的维护动作: {action}")
        assert svc is not None
        if act == "prune_history":
            return svc.prune_history_now(reason="mcp_manual")
        if act == "clear_control_logs":
            return {"ok": True, "deleted": svc.store.clear_control_logs()}
        if act == "clear_runtime_logs":
            return {"ok": True, "deleted": svc.store.clear_runtime_logs()}
        raise ValueError(f"不支持的维护动作: {action}")

    def list_runtime_log_files(
        self,
        *,
        date_str: str = "",
        name_filter: str = "",
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            listing = dict(
                self._http_get(
                    "/api/runtime-file-logs/files",
                    {"date": date_str, "name": name_filter},
                )
                or {}
            )
            full_listing = (
                listing
                if (not date_str and not name_filter)
                else dict(self._http_get("/api/runtime-file-logs/files") or {})
            )
        else:
            assert svc is not None
            listing = svc.runtime_log.list_files(date_str=date_str, name_filter=name_filter)
            full_listing = listing if (not date_str and not name_filter) else svc.runtime_log.list_files()
        files = list(listing.get("files") or [])
        all_files = list(full_listing.get("files") or [])
        return {
            **listing,
            "matched_files": len(files),
            "total_bytes": sum(int(f.get("size") or 0) for f in all_files),
            "matched_bytes": sum(int(f.get("size") or 0) for f in files),
        }

    def query_runtime_file_logs(
        self,
        *,
        file_name: str = "",
        date_str: str = "",
        name_filter: str = "",
        level: str = "",
        log_type: str = "",
        keyword: str = "",
        limit: int = 200,
        order: str = "desc",
    ) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            return dict(
                self._http_get(
                    "/api/runtime-file-logs/read",
                    {
                        "file": file_name,
                        "date": date_str,
                        "name": name_filter,
                        "level": level,
                        "type": log_type,
                        "keyword": keyword,
                        "limit": limit,
                        "order": order,
                    },
                )
                or {}
            )
        assert svc is not None
        return svc.runtime_log.read_logs(
            file_name=file_name,
            date_str=date_str,
            name_filter=name_filter,
            level=level,
            log_type=log_type,
            keyword=keyword,
            limit=limit,
            order=order,
        )

    def get_runtime_log_policy(self) -> Dict[str, Any]:
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            cfg = dict(self._http_get("/api/runtime-file-logs/config") or {})
            listing = dict(self._http_get("/api/runtime-file-logs/files") or {})
        else:
            assert svc is not None
            cfg = svc.runtime_log.get_config()
            listing = svc.runtime_log.list_files()
        files = list(listing.get("files") or [])
        return {
            **cfg,
            "min_retention_days": RUNTIME_LOG_MIN_RETENTION_DAYS,
            "max_retention_days": RUNTIME_LOG_MAX_RETENTION_DAYS,
            "file_count": len(files),
            "total_bytes": sum(int(f.get("size") or 0) for f in files),
            "dates": list(listing.get("dates") or []),
        }

    def set_runtime_log_retention(self, retention_days: Any) -> Dict[str, Any]:
        if isinstance(retention_days, bool):
            raise ValueError("retention_days 必须为 1 到 3650 之间的整数")
        try:
            days = int(retention_days)
        except (TypeError, ValueError) as exc:
            raise ValueError("retention_days 必须为 1 到 3650 之间的整数") from exc
        if days < RUNTIME_LOG_MIN_RETENTION_DAYS or days > RUNTIME_LOG_MAX_RETENTION_DAYS:
            raise ValueError(
                f"retention_days 必须在 {RUNTIME_LOG_MIN_RETENTION_DAYS} 到 {RUNTIME_LOG_MAX_RETENTION_DAYS} 之间"
            )
        mode, svc = self._ensure_backend()
        if mode == "proxy":
            updated = dict(self._http_put("/api/runtime-file-logs/config", {"retention_days": days}) or {})
            cleanup = dict(self._http_post("/api/runtime-file-logs/cleanup", {}) or {})
            listing = dict(self._http_get("/api/runtime-file-logs/files") or {})
        else:
            assert svc is not None
            updated = svc.runtime_log.set_retention_days(days)
            cleanup = svc.runtime_log.cleanup_expired(force=True)
            listing = svc.runtime_log.list_files()
        files = list(listing.get("files") or [])
        return {
            "ok": True,
            **updated,
            "cleanup": cleanup,
            "file_count": len(files),
            "total_bytes": sum(int(f.get("size") or 0) for f in files),
        }


@dataclass(frozen=True)
class McpToolSpec:
    """带模块前缀与安全风险标注的 MCP 工具定义。"""

    name: str
    module: str
    action: str
    title: str
    description: str
    risk_level: str
    input_schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], Any]
    annotations: Dict[str, Any] = field(default_factory=dict)

    def to_mcp_dict(self) -> Dict[str, Any]:
        risk = RISK_META[self.risk_level]
        return {
            "name": self.name,
            "description": f"{risk['tag']} {self.description}",
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": risk["readOnlyHint"],
                "destructiveHint": risk["destructiveHint"],
                "idempotentHint": risk["idempotentHint"],
                "openWorldHint": risk["openWorldHint"],
                **self.annotations,
            },
            "_meta": {
                "module": self.module,
                "riskLevel": self.risk_level,
                "requiresConfirm": risk["requiresConfirm"],
            },
        }


@dataclass(frozen=True)
class McpResourceSpec:
    """只读 MCP 资源定义。"""

    uri: str
    name: str
    description: str
    mime_type: str
    reader: Callable[[], Any]

    def to_mcp_dict(self) -> Dict[str, Any]:
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


@dataclass(frozen=True)
class McpPromptSpec:
    """MCP 提示词模板定义。"""

    name: str
    description: str
    arguments: List[Dict[str, Any]]
    builder: Callable[[Dict[str, Any]], List[Dict[str, Any]]]

    def to_mcp_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "arguments": self.arguments,
        }


class AGCMcpServer:
    """中国南极秦岭站 AGC 控制系统标准 MCP 协议服务引擎。

    提供统一模块前缀适配、安全门控拦截、JSON-RPC 2.0 路由及 Streamable HTTP 会话管理。
    """

    def __init__(
        self,
        bridge: AGCBackendBridge,
        *,
        tool_prefix: str = "agc",
    ) -> None:
        self.bridge = bridge
        self.tool_prefix = str(tool_prefix or "agc").strip().strip("_")
        self._tools: Dict[str, McpToolSpec] = {}
        self._resources: Dict[str, McpResourceSpec] = {}
        self._prompts: Dict[str, McpPromptSpec] = {}
        self._sessions: Dict[str, float] = {}
        self._session_lock = threading.Lock()
        self._register_all_tools()
        self._register_all_resources()
        self._register_all_prompts()

    # ---- 统一模块前缀适配层 ----

    def format_tool_name(self, module: str, action: str) -> str:
        """按 `<prefix>_<module>_<action>` 规范自动拼装工具名。"""
        parts = [p for p in (self.tool_prefix, module.strip("_"), action.strip("_")) if p]
        return "_".join(parts)

    def register_tool(
        self,
        *,
        module: str,
        action: str,
        title: str,
        description: str,
        risk_level: str,
        input_schema: Dict[str, Any],
        handler: Callable[[Dict[str, Any]], Any],
    ) -> None:
        if risk_level not in RISK_META:
            raise ValueError(f"未知风险等级: {risk_level}")
        full_name = self.format_tool_name(module, action)
        self._tools[full_name] = McpToolSpec(
            name=full_name,
            module=module,
            action=action,
            title=title,
            description=description,
            risk_level=risk_level,
            input_schema=input_schema,
            handler=handler,
        )

    def list_tools(self) -> List[Dict[str, Any]]:
        return [spec.to_mcp_dict() for spec in self._tools.values()]

    def list_resources(self) -> List[Dict[str, Any]]:
        return [res.to_mcp_dict() for res in self._resources.values()]

    def list_prompts(self) -> List[Dict[str, Any]]:
        return [p.to_mcp_dict() for p in self._prompts.values()]

    # ---- 高危确认统一响应 ----

    @staticmethod
    def _safety_block(action_desc: str, impact: str, **extra: Any) -> Dict[str, Any]:
        return {
            "ok": False,
            "blocked_by_safety_guard": True,
            "required": "confirm=true",
            "action": action_desc,
            "impact": impact,
            "message": f"安全门控已拦截高危操作「{action_desc}」：请向用户确认影响范围后，显式传入 confirm=true 再执行。",
            **extra,
        }

    # ---- 注册全部 32 个按模块分域的 MCP 工具 ----

    def _register_all_tools(self) -> None:
        b = self.bridge

        # ==============================================================
        # 1. monitor 模块：态势观测、模型浏览、实时量测、历史趋势与审计（只读）
        # ==============================================================

        self.register_tool(
            module="monitor",
            action="get_health",
            title="获取 AGC 服务健康状态",
            description="查询秦岭站 AGC 服务存活状态、当前开环/闭环模式、自动循环运行状态、后台线程存活与四库路径。",
            risk_level="read_only",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: b.get_health(),
        )

        def _h_snapshot(args: Dict[str, Any]) -> Dict[str, Any]:
            include_devices = bool(args.get("include_devices", False))
            include_measurements = bool(args.get("include_measurements", False))
            include_internal = bool(args.get("include_internal_metrics", False))
            lite = not (include_devices or include_measurements)
            snap = b.get_snapshot(include_static=include_devices, lite=lite)
            out: Dict[str, Any] = {
                "model": snap.get("model"),
                "clock": snap.get("clock"),
                "agc_status": snap.get("agc_status"),
                "environment": snap.get("environment"),
                "antarctic_coupling": snap.get("antarctic_coupling"),
                "evaluation": snap.get("evaluation"),
                "latest_strategy_summary": None,
            }
            latest = snap.get("latest_strategy")
            if isinstance(latest, Mapping):
                out["latest_strategy_summary"] = {
                    "cycle": latest.get("cycle"),
                    "recorded_at": latest.get("recorded_at"),
                    "loop_mode": latest.get("loop_mode"),
                    "data_quality": latest.get("data_quality"),
                    "changed_count": latest.get("changed_count"),
                    "summary_text": latest.get("summary_text"),
                    "metrics": (
                        latest.get("metrics")
                        if include_internal
                        else _slim_strategy_metrics(latest.get("metrics"))
                    ),
                }
            if include_devices:
                out["devices"] = [
                    {k: v for k, v in d.items() if k != "raw"} if isinstance(d, Mapping) else d
                    for d in (snap.get("devices") or [])
                ]
            if include_measurements:
                out["measurements_scada"] = (snap.get("measurements") or {}).get("scada", [])
            return out

        self.register_tool(
            module="monitor",
            action="get_snapshot",
            title="获取全站实时态势快照",
            description="获取秦岭站交直流与氢能微电网实时运行态势、气象折算、五维控制评价及最新周期核心指标（默认返回紧凑摘要，可按需展开设备与量测）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "include_devices": {"type": "boolean", "default": False, "description": "是否附带全站设备列表"},
                    "include_measurements": {"type": "boolean", "default": False, "description": "是否附带全量 SCADA 遥测点"},
                    "include_internal_metrics": {"type": "boolean", "default": False, "description": "是否展开底层拓扑求解调试矩阵"},
                },
                "additionalProperties": False,
            },
            handler=_h_snapshot,
        )

        def _h_list_devices(args: Dict[str, Any]) -> Dict[str, Any]:
            data = b.get_model()
            devs = list(data.get("devices") or [])
            dev_type = str(args.get("dev_type") or "").strip()
            keyword = str(args.get("keyword") or "").strip().lower()
            include_raw = bool(args.get("include_raw", False))
            limit = _clamp_int(args.get("limit"), 100, 1, 500)
            if dev_type:
                devs = [d for d in devs if str(d.get("dev_type") or "") == dev_type]
            if keyword:
                devs = [
                    d
                    for d in devs
                    if keyword in str(d.get("dev_name") or "").lower()
                    or keyword in str(d.get("dev_type") or "").lower()
                    or keyword in str(d.get("device_kind") or "").lower()
                ]
            sliced = devs[:limit]
            if not include_raw:
                sliced = [
                    {k: v for k, v in d.items() if k != "raw"} if isinstance(d, Mapping) else d
                    for d in sliced
                ]
            return {
                "model": data.get("model"),
                "total_matched": len(devs),
                "items": sliced,
            }

        self.register_tool(
            module="monitor",
            action="list_devices",
            title="检索电网静态模型设备",
            description="按模型表类型（如 ACGenerator/DCGenerator/DCACConverter）或关键字检索全站静态设备台账、额定容量与母线归属。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "dev_type": {"type": "string", "description": "设备模型表名过滤，留空查全部"},
                    "keyword": {"type": "string", "description": "设备名称或类别关键字"},
                    "include_raw": {"type": "boolean", "default": False, "description": "是否附带原始模型库整行字段"},
                    "limit": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
                },
                "additionalProperties": False,
            },
            handler=_h_list_devices,
        )

        def _h_query_measurements(args: Dict[str, Any]) -> Dict[str, Any]:
            snap = b.get_snapshot(include_static=False, lite=False)
            scada = list((snap.get("measurements") or {}).get("scada") or [])
            dev_type = str(args.get("dev_type") or "").strip()
            dev_name = str(args.get("dev_name") or "").strip()
            meas_type = str(args.get("meas_type") or "").strip().upper()
            keyword = str(args.get("keyword") or "").strip().lower()
            abnormal_only = bool(args.get("abnormal_only", False))
            limit = _clamp_int(args.get("limit"), 120, 1, 1000)

            filtered = []
            for m in scada:
                if dev_type and str(m.get("dev_type") or "") != dev_type:
                    continue
                if dev_name and str(m.get("dev_name") or "") != dev_name:
                    continue
                if meas_type and str(m.get("meas_type") or "").upper() != meas_type:
                    continue
                if abnormal_only and int(m.get("valid") or 0) == 1 and int(m.get("quality") or 0) == 0:
                    continue
                if keyword:
                    hay = f"{m.get('dev_type', '')} {m.get('dev_name', '')} {m.get('meas_type', '')}".lower()
                    if keyword not in hay:
                        continue
                filtered.append(m)
            return {
                "clock": snap.get("clock"),
                "total_scada": len(scada),
                "total_matched": len(filtered),
                "items": filtered[:limit],
            }

        self.register_tool(
            module="monitor",
            action="query_measurements",
            title="查询 SCADA 实时量测与异常点",
            description="查询全站 SCADA 实时遥测/遥信值，支持按设备、量测类型（如 P_GEN/P_LOAD/SOC）、关键字筛选或勾选 abnormal_only 快速排查无效坏数据。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "dev_type": {"type": "string", "description": "设备表名，如 ACGenerator"},
                    "dev_name": {"type": "string", "description": "精确设备名称"},
                    "meas_type": {"type": "string", "description": "量测类型，如 P_GEN / P_LOAD / SOC / WIND_SPEED"},
                    "keyword": {"type": "string", "description": "模糊搜索关键字"},
                    "abnormal_only": {"type": "boolean", "default": False, "description": "仅返回无效或品质异常测点"},
                    "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 1000},
                },
                "additionalProperties": False,
            },
            handler=_h_query_measurements,
        )

        self.register_tool(
            module="monitor",
            action="get_measurement_trace",
            title="查询单测点实时滚动轨迹",
            description="获取指定设备的单个 SCADA 遥测点在最近时间窗内的实时采样轨迹，用于判断测点是否卡死或异常抖动。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["dev_type", "dev_name", "meas_type"],
                "properties": {
                    "dev_type": {"type": "string", "description": "设备表名，如 ACGenerator"},
                    "dev_name": {"type": "string", "description": "设备名称"},
                    "meas_type": {"type": "string", "description": "量测类型，如 P_GEN / SOC"},
                    "window_minutes": {"type": "integer", "default": 60, "minimum": 1, "maximum": 1440},
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.get_measurement_trace(
                dev_type=str(args["dev_type"]),
                dev_name=str(args["dev_name"]),
                meas_type=str(args["meas_type"]),
                window_minutes=_clamp_int(args.get("window_minutes"), 60, 1, 1440),
            ),
        )

        def _h_agc_status(args: Dict[str, Any]) -> Dict[str, Any]:
            ctrl = dict(b.get_agc_control() or {})
            only_changed = bool(args.get("only_changed_rows", False))
            include_internal = bool(args.get("include_internal_metrics", False))
            if isinstance(ctrl.get("latest"), Mapping):
                latest_copy = _slim_strategy_obj(ctrl["latest"], include_internal_metrics=include_internal)
                if only_changed:
                    latest_copy["command_rows"] = [
                        r for r in (latest_copy.get("command_rows") or []) if r.get("changed")
                    ]
                ctrl["latest"] = latest_copy
            return ctrl

        self.register_tool(
            module="monitor",
            action="get_agc_status",
            title="获取 AGC 控制状态与五维评价",
            description="获取当前 AGC 控制模式、整定参数、最新一拍逐设备策略表、孤岛功率残差诊断与五维控制评价（评分等级、消纳归因、节油减碳、安全带、求解耗时）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "only_changed_rows": {"type": "boolean", "default": False, "description": "策略表仅返回本拍有变动的设备行"},
                    "include_internal_metrics": {"type": "boolean", "default": False, "description": "是否展开底层拓扑求解调试矩阵"},
                },
                "additionalProperties": False,
            },
            handler=_h_agc_status,
        )

        def _h_strategy_cycle(args: Dict[str, Any]) -> Dict[str, Any]:
            res = dict(
                b.get_strategy_cycle(int(args["cycle"]) if args.get("cycle") is not None else None) or {}
            )
            include_internal = bool(args.get("include_internal_metrics", False))
            if isinstance(res.get("strategy"), Mapping):
                res["strategy"] = _slim_strategy_obj(res["strategy"], include_internal_metrics=include_internal)
            return res

        self.register_tool(
            module="monitor",
            action="get_strategy_cycle",
            title="回放历史控制周期与基线对比",
            description="按周期号查询任意历史控制周期的完整策略明细、评价得分，并自动返回相对当前最新实时基线的差值对比。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "cycle": {"type": "integer", "minimum": 1, "description": "目标历史周期号，留空查最新周期"},
                    "include_internal_metrics": {"type": "boolean", "default": False, "description": "是否展开底层拓扑求解调试矩阵"},
                },
                "additionalProperties": False,
            },
            handler=_h_strategy_cycle,
        )

        self.register_tool(
            module="monitor",
            action="query_trends",
            title="查询全站多源历史趋势曲线",
            description="查询全站负荷、风光出力、储能功率与 SOC、柴发出力、氢能压力等多序列历史趋势采样点。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "window_minutes": {"type": "integer", "default": 60, "minimum": 1, "maximum": 43200},
                    "limit": {"type": "integer", "default": 240, "minimum": 10, "maximum": 1000},
                    "end_epoch_ms": {"type": "integer", "description": "可选截止毫秒时间戳（用于向前翻页）"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.query_trend(
                window_minutes=_clamp_int(args.get("window_minutes"), 60, 1, 43200),
                limit=_clamp_int(args.get("limit"), 240, 10, 1000),
                end_epoch_ms=int(args["end_epoch_ms"]) if args.get("end_epoch_ms") is not None else None,
            ),
        )

        def _h_device_tracking(args: Dict[str, Any]) -> Dict[str, Any]:
            res = dict(
                b.get_device_tracking(
                    dev_type=str(args["dev_type"]),
                    dev_name=str(args["dev_name"]),
                    set_type=str(args.get("set_type") or "p_set"),
                    window_minutes=_clamp_int(args.get("window_minutes"), 60, 1, 43200),
                    limit=_clamp_int(args.get("limit"), 300, 10, 1000),
                )
                or {}
            )
            max_pts = _clamp_int(args.get("max_points"), 60, 10, 600)
            pts = res.get("points")
            if isinstance(pts, list) and len(pts) > max_pts:
                res["total_points"] = len(pts)
                res["points"] = _downsample_points(pts, max_pts)
            return res

        self.register_tool(
            module="monitor",
            action="get_device_tracking",
            title="单设备三线跟踪考核审计",
            description="查询单台受控设备的「实测出力 vs AGC 目标 vs 96 点预设曲线」三线历史轨迹，输出跟踪合格率（pass_rate_pct）、RMSE、MAE、最大误差与均值偏移。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["dev_type", "dev_name"],
                "properties": {
                    "dev_type": {"type": "string", "description": "设备表名，如 ACGenerator / DCGenerator / DCACConverter"},
                    "dev_name": {"type": "string", "description": "受控设备名称"},
                    "set_type": {"type": "string", "default": "p_set", "description": "控制变量名，如 p_set / p_ac_set"},
                    "window_minutes": {"type": "integer", "default": 60, "minimum": 1, "maximum": 43200},
                    "limit": {"type": "integer", "default": 300, "minimum": 10, "maximum": 1000},
                    "max_points": {"type": "integer", "default": 60, "minimum": 10, "maximum": 600, "description": "返回曲线最大采样点数（保留全量统计 stats）"},
                },
                "additionalProperties": False,
            },
            handler=_h_device_tracking,
        )

        # ==============================================================
        # 2. sim 模块：策略评价、零副作用预演、四方案对比与极地气象沙盘
        # ==============================================================

        self.register_tool(
            module="sim",
            action="get_presets",
            title="获取内置策略预设与默认降额折线",
            description="查看内置三套控制预设模板（standard / aggressive_renewable / conservative_protection）及默认储能 SOC 充放电降额折线。",
            risk_level="read_only",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: b.get_presets(),
        )

        def _h_preview_strategy(args: Dict[str, Any]) -> Dict[str, Any]:
            res = dict(
                b.preview_strategy(
                    override_settings=args.get("settings"),
                    preset=args.get("preset"),
                    override_device_configs=args.get("device_configs"),
                )
                or {}
            )
            include_internal = bool(args.get("include_internal_metrics", False))
            if isinstance(res.get("preview"), Mapping):
                res["preview"] = _slim_strategy_obj(res["preview"], include_internal_metrics=include_internal)
            return res

        self.register_tool(
            module="sim",
            action="preview_strategy",
            title="纯内存零副作用策略沙盒预演",
            description="在不写库、不推进周期号、不下发任何四遥指令的前提下，使用临时控制参数或预设执行沙盒预演，返回预演结果、五维评价与相对当前实时基线的逐机差值对比。",
            risk_level="simulation",
            input_schema={
                "type": "object",
                "properties": {
                    "preset": {
                        "type": "string",
                        "enum": ["standard", "aggressive_renewable", "conservative_protection", "custom"],
                        "description": "可选临时套用的预设模板名",
                    },
                    "settings": {"type": "object", "description": "可选临时覆盖的控制参数键值对（如 step_coefficient, soc_min 等）"},
                    "device_configs": {"type": "object", "description": "可选临时覆盖的设备配置映射"},
                    "include_internal_metrics": {"type": "boolean", "default": False, "description": "是否展开底层拓扑求解调试矩阵"},
                },
                "additionalProperties": False,
            },
            handler=_h_preview_strategy,
        )

        self.register_tool(
            module="sim",
            action="compare_scenarios",
            title="同断面四方案并发横向比选",
            description="基于当前同一帧 SCADA 实时断面，并发试算「当前生效 / 标准均衡 / 绿电消纳优先 / 保守护网护储」四套方案，输出综合评分、消纳率、弃电、节油量矩阵与逐设备目标极差表（零写库、零下发）。",
            risk_level="simulation",
            input_schema={
                "type": "object",
                "properties": {
                    "custom_settings": {"type": "object", "description": "可选：将 current 方案替换为自定义待比选参数集"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.compare_scenarios(custom_settings=args.get("custom_settings")),
        )

        def _h_sim_env(args: Dict[str, Any]) -> Dict[str, Any]:
            act = str(args.get("action") or "apply").strip().lower()
            if act not in {"apply", "reset"}:
                raise ValueError("action 必须为 apply 或 reset")
            return b.simulate_environment(
                action=act,
                preset=str(args.get("preset") or "custom"),
                wind_speed=_opt_float(args.get("wind_speed")),
                solar_irradiance=_opt_float(args.get("solar_irradiance")),
                air_temperature=_opt_float(args.get("air_temperature")),
                icing_ratio=_opt_float(args.get("icing_ratio")),
                load_thermal_pct=_opt_float(args.get("load_thermal_pct")),
                recalculate=bool(args.get("recalculate", True)),
            )

        self.register_tool(
            module="sim",
            action="antarctic_environment",
            title="南极极端气象耦合沙盘推演与复位",
            description="注入南极极端气象工况（下降暴风雪切出 ≥35m/s、极夜严寒低温电池降额、冻雾覆冰、采暖热负荷上浮等）并重算（若原为闭环会自动退开环保护，零真下发），或传 action='reset' 恢复 SCADA 实测。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["apply", "reset"], "default": "apply"},
                    "preset": {
                        "type": "string",
                        "enum": [
                            "polar_day_gale",
                            "katabatic_blizzard",
                            "polar_night_calm",
                            "polar_transition_gust",
                            "antarctic_icing_derate",
                            "custom",
                        ],
                        "default": "custom",
                    },
                    "wind_speed": {"type": "number", "description": "模拟风速 (m/s)，≥35 触发风机超速切出"},
                    "solar_irradiance": {"type": "number", "description": "模拟辐照度 (W/m²)"},
                    "air_temperature": {"type": "number", "description": "模拟气温 (°C)，低温触发电池倍率折算"},
                    "icing_ratio": {"type": "number", "minimum": 0, "maximum": 0.6, "description": "覆冰降额比例 (0~0.6)"},
                    "load_thermal_pct": {"type": "number", "minimum": -50, "maximum": 100, "description": "采暖负荷增幅 (%)"},
                    "recalculate": {"type": "boolean", "default": True, "description": "应用或复位后是否立即重算一拍"},
                },
                "additionalProperties": False,
            },
            handler=_h_sim_env,
        )

        # ==============================================================
        # 3. ctrl 模块：AGC 调度执行、开闭环启停、参数整定与紧急停控
        # ==============================================================

        def _h_run_cycle(args: Dict[str, Any]) -> Dict[str, Any]:
            health = b.get_health()
            if health.get("loop_mode") == "closed" and not bool(args.get("confirm", False)):
                return self._safety_block(
                    "闭环状态下执行单次控制计算并下发",
                    "当前系统处于闭环 (closed) 模式，执行 calculate_once 会将变动指令真实写入 SCADA 通道。",
                    current_loop_mode="closed",
                )
            return b.control_action("calculate_once")

        self.register_tool(
            module="ctrl",
            action="run_cycle",
            title="触发执行单次 AGC 控制计算",
            description="立即执行一拍完整的 AGC 策略计算并持久化周期结果与评价。开环模式下仅算不发；若当前处于闭环模式则会真实下发四遥指令，需显式传 confirm=true。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "properties": {
                    "confirm": {"type": "boolean", "default": False, "description": "当系统处于闭环模式时必须传 true 确认真实下发"},
                },
                "additionalProperties": False,
            },
            handler=_h_run_cycle,
        )

        def _h_set_mode_and_auto(args: Dict[str, Any]) -> Dict[str, Any]:
            loop_mode = args.get("loop_mode")
            auto_enabled = args.get("auto_enabled")
            confirm = bool(args.get("confirm", False))
            if loop_mode is None and auto_enabled is None:
                raise ValueError("loop_mode 与 auto_enabled 至少需指定一项")

            health = b.get_health()
            target_mode = str(loop_mode).strip().lower() if loop_mode is not None else str(health.get("loop_mode") or "open")
            if target_mode not in {"open", "closed"}:
                raise ValueError("loop_mode 仅支持 'open' 或 'closed'")

            # 切入闭环 或 在闭环态下启动自动循环 均属于高危控机动作
            entering_closed = loop_mode is not None and target_mode == "closed"
            starting_closed_auto = auto_enabled is True and target_mode == "closed"
            if (entering_closed or starting_closed_auto) and not confirm:
                return self._safety_block(
                    "切入闭环或启动闭环自动控制",
                    "投入闭环后，AGC 将向 scdfe_d.db 真实写入遥调/遥控指令驱动现场机组出力变化。",
                    requested_loop_mode=loop_mode,
                    requested_auto_enabled=auto_enabled,
                )

            result: Dict[str, Any] = {"ok": True}
            if loop_mode is not None:
                result = b.control_action("set_mode", loop_mode=target_mode)
            if auto_enabled is not None:
                result = b.control_action("start" if bool(auto_enabled) else "stop")
            return result

        self.register_tool(
            module="ctrl",
            action="set_mode_and_auto",
            title="切换开环/闭环模式与启停自动循环",
            description="切换 AGC 控制环路模式（open 开环 / closed 闭环）或启停周期自动控制循环。切回开环或停止循环可直接执行；切入闭环或启动闭环自动必须显式传入 confirm=true。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "properties": {
                    "loop_mode": {"type": "string", "enum": ["open", "closed"], "description": "目标环路模式"},
                    "auto_enabled": {"type": "boolean", "description": "true 启动周期自动循环，false 停止自动循环"},
                    "confirm": {"type": "boolean", "default": False, "description": "切入闭环或启动闭环自动时必须传 true"},
                },
                "additionalProperties": False,
            },
            handler=_h_set_mode_and_auto,
        )

        def _h_update_params(args: Dict[str, Any]) -> Dict[str, Any]:
            preset = args.get("preset")
            settings = args.get("settings")
            if preset and not settings:
                res = b.control_action("apply_preset", preset=str(preset))
            else:
                res = b.control_action(
                    "save_settings",
                    settings=dict(settings or {}),
                    preset=str(preset or "custom"),
                )
            if bool(args.get("recalculate", False)):
                health = b.get_health()
                if health.get("loop_mode") != "closed" or bool(args.get("confirm", False)):
                    res = b.control_action("calculate_once")
            return res

        self.register_tool(
            module="ctrl",
            action="update_control_parameters",
            title="整定 AGC 控制参数或应用预设方案",
            description="持久化保存 AGC 控制参数（步长、SOC 上下限、柴发护栏、氢能闭环、优化权重及储能充放电降额折线）或一键采纳内置预设（standard / aggressive_renewable / conservative_protection）。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "properties": {
                    "preset": {
                        "type": "string",
                        "enum": ["standard", "aggressive_renewable", "conservative_protection", "custom"],
                        "description": "策略预设名；仅传 preset 不传 settings 时直接采纳该预设",
                    },
                    "settings": {"type": "object", "description": "需要更新的控制参数字典（含降额曲线数组）"},
                    "recalculate": {"type": "boolean", "default": False, "description": "保存后是否立即执行一次重算（开环立即算；闭环需同时传 confirm=true）"},
                    "confirm": {"type": "boolean", "default": False, "description": "闭环态配合 recalculate=true 时确认下发"},
                },
                "additionalProperties": False,
            },
            handler=_h_update_params,
        )

        self.register_tool(
            module="ctrl",
            action="emergency_stop",
            title="一键紧急停控 (E-Stop)",
            description="最高优先级安全保护动作：立即停止 AGC 周期自动循环并强制退回开环模式，阻断一切后续自动下发并写入告警审计日志（无需二次确认，随时立即生效）。",
            risk_level="safety_estop",
            input_schema={
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "default": "AI 智能体通过 MCP 触发紧急停控", "description": "触发急停的原因说明"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.emergency_stop(str(args.get("reason") or "AI 智能体通过 MCP 触发紧急停控")),
        )

        self.register_tool(
            module="ctrl",
            action="reload_model",
            title="热重载电网模型与点表",
            description="重新加载本地模型库（devices.db）、接线图（qinling.svg）与四遥控制点表映射。",
            risk_level="write_config",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: b.control_action("reload_model"),
        )

        # ==============================================================
        # 4. dev 模块：受控设备三态配置与 96 点计划曲线管理
        # ==============================================================

        def _h_list_dev_configs(args: Dict[str, Any]) -> Dict[str, Any]:
            data = b.list_device_configs()
            items = list(data.get("items") or [])
            group = str(args.get("group") or "all").strip().lower()
            state = str(args.get("control_state") or "all").strip().lower()
            keyword = str(args.get("keyword") or "").strip().lower()
            if group and group != "all":
                items = [it for it in items if str(it.get("group") or "").lower() == group]
            if state and state != "all":
                items = [it for it in items if str(it.get("control_state") or "").lower() == state]
            if keyword:
                items = [
                    it
                    for it in items
                    if keyword in f"{it.get('category', '')} {it.get('dev_name', '')} {it.get('dev_type', '')}".lower()
                ]
            return {
                "counts": data.get("counts"),
                "current_slot_index": data.get("current_slot_index"),
                "current_slot_label": data.get("current_slot_label"),
                "matched_count": len(items),
                "items": items,
            }

        self.register_tool(
            module="dev",
            action="list_configs",
            title="查询受控设备三态配置清单",
            description="查询全站 29 台受控设备的控制状态（closed 闭环 / track 跟踪 / open 开环）、出力上下限、步长、死区及当前 15 分钟计划曲线值。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "group": {"type": "string", "enum": ["all", "wind", "pv", "storage", "diesel", "converter", "hydrogen"], "default": "all"},
                    "control_state": {"type": "string", "enum": ["all", "closed", "track", "open"], "default": "all"},
                    "keyword": {"type": "string", "description": "按设备名称或分类模糊筛选"},
                },
                "additionalProperties": False,
            },
            handler=_h_list_dev_configs,
        )

        self.register_tool(
            module="dev",
            action="save_configs",
            title="批量保存受控设备控制参数",
            description="批量修改一台或多台受控设备的 control_state（closed/track/open）、p_min、p_max、control_step、control_deadband 与 curve_interp，自动校验合法性并持久化。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["dev_type", "dev_name"],
                            "properties": {
                                "dev_type": {"type": "string"},
                                "dev_name": {"type": "string"},
                                "set_type": {"type": "string", "default": "p_set"},
                                "control_state": {"type": "string", "enum": ["closed", "track", "open"]},
                                "p_min": {"type": ["number", "null"]},
                                "p_max": {"type": ["number", "null"]},
                                "control_step": {"type": ["number", "null"]},
                                "control_deadband": {"type": ["number", "null"]},
                                "curve_interp": {"type": "string", "enum": ["step", "linear"]},
                            },
                        },
                    }
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.save_device_configs(args["items"]),
        )

        def _h_manage_curve(args: Dict[str, Any]) -> Dict[str, Any]:
            act = str(args.get("action") or "get").strip().lower()
            dev_type = str(args.get("dev_type") or "")
            dev_name = str(args.get("dev_name") or "")
            set_type = str(args.get("set_type") or "p_set")
            if act == "get":
                return b.get_device_curve(dev_type=dev_type, dev_name=dev_name, set_type=set_type)
            if act == "save":
                pts = args.get("points")
                tpl = args.get("template")
                if not pts and tpl:
                    cur_info = b.get_device_curve(dev_type=dev_type, dev_name=dev_name, set_type=set_type)
                    pts = _build_curve_template_points(
                        str(tpl),
                        p_min=cur_info.get("effective_min"),
                        p_max=cur_info.get("effective_max"),
                        current_kw=cur_info.get("current_kw"),
                    )
                if not isinstance(pts, list) or len(pts) != 96:
                    raise ValueError("保存 96 点计划曲线必须提供长度为 96 的 points 数组或有效 template")
                return b.save_device_curve(
                    dev_type=dev_type,
                    dev_name=dev_name,
                    set_type=set_type,
                    points=[float(x) for x in pts],
                    curve_interp=args.get("curve_interp"),
                )
            if act == "copy_to_targets":
                targets = args.get("targets") or []
                pts = args.get("points")
                if not pts:
                    cur_info = b.get_device_curve(dev_type=dev_type, dev_name=dev_name, set_type=set_type)
                    pts = cur_info.get("points") or []
                return b.copy_device_curve(
                    source_name=dev_name or str(args.get("source_name") or "MCP"),
                    points=[float(x) for x in pts],
                    targets=targets,
                    curve_interp=args.get("curve_interp"),
                )
            raise ValueError(f"不支持的曲线操作: {act}，可选: get / save / copy_to_targets")

        self.register_tool(
            module="dev",
            action="manage_curve",
            title="读写与复制单设备 96 点日计划曲线",
            description="读取（get）、保存（save，支持 96 点数组或一键按 current/zero/half/pv_bell/double_peak 模板生成）或批量复制（copy_to_targets）单台受控设备的 96 点（15 分钟粒度）日计划曲线。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "required": ["action", "dev_type", "dev_name"],
                "properties": {
                    "action": {"type": "string", "enum": ["get", "save", "copy_to_targets"]},
                    "dev_type": {"type": "string"},
                    "dev_name": {"type": "string"},
                    "set_type": {"type": "string", "default": "p_set"},
                    "points": {"type": "array", "items": {"type": "number"}, "description": "96 个时段目标功率值（kW）"},
                    "template": {"type": "string", "enum": ["current", "zero", "half", "pv_bell", "double_peak"], "description": "按内置模板自动生成 96 点曲线"},
                    "curve_interp": {"type": "string", "enum": ["step", "linear"]},
                    "targets": {"type": "array", "items": {"type": "object"}, "description": "copy_to_targets 时的目标设备清单"},
                },
                "additionalProperties": False,
            },
            handler=_h_manage_curve,
        )

        def _h_transfer_scheme(args: Dict[str, Any]) -> Dict[str, Any]:
            act = str(args.get("action") or "export").strip().lower()
            if act == "export":
                return b.export_device_scheme()
            if act == "import":
                if not bool(args.get("confirm", False)):
                    bundle = args.get("bundle") or {}
                    return self._safety_block(
                        "整站导入覆盖设备配置与 96 点曲线方案",
                        f"将覆盖 {len(bundle.get('configs') or [])} 台设备配置与 {len(bundle.get('curves') or [])} 条计划曲线，下一周期立即生效。",
                    )
                bundle = args.get("bundle")
                if not isinstance(bundle, Mapping):
                    raise ValueError("import 操作必须提供有效的 bundle 对象")
                return b.import_device_scheme(bundle)
            raise ValueError("action 必须为 export 或 import")

        self.register_tool(
            module="dev",
            action="transfer_scheme",
            title="整站设备配置方案 JSON 导出/导入",
            description="导出全站 29 台设备配置与全部 96 点计划曲线方案包（export，只读），或导入方案包整站覆盖（import，高危覆盖需 confirm=true）。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["export", "import"]},
                    "bundle": {"type": "object", "description": "import 时传入导出的完整 JSON 方案对象"},
                    "confirm": {"type": "boolean", "default": False, "description": "import 整站覆盖时必须传 true"},
                },
                "additionalProperties": False,
            },
            handler=_h_transfer_scheme,
        )

        def _h_reset_dev_configs(args: Dict[str, Any]) -> Dict[str, Any]:
            if not bool(args.get("confirm", False)):
                scope = args.get("dev_name") or "全部 29 台受控设备"
                return self._safety_block(
                    f"重置设备配置（{scope}）",
                    f"将恢复「{scope}」为默认闭环态与模型默认上下限/步长（reset_curves={bool(args.get('reset_curves', False))}）。",
                )
            return b.reset_device_configs(
                dev_type=str(args.get("dev_type") or ""),
                dev_name=str(args.get("dev_name") or ""),
                set_type=str(args.get("set_type") or ""),
                reset_curves=bool(args.get("reset_curves", False)),
            )

        self.register_tool(
            module="dev",
            action="reset_configs",
            title="重置受控设备配置为默认值",
            description="将单台或全站受控设备重置为默认闭环与模型默认限值，可选一并清空 96 点计划曲线（高危不可逆操作，必须传 confirm=true）。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "properties": {
                    "dev_type": {"type": "string", "default": ""},
                    "dev_name": {"type": "string", "default": "", "description": "留空则重置全站全部受控设备"},
                    "set_type": {"type": "string", "default": ""},
                    "reset_curves": {"type": "boolean", "default": False, "description": "是否同时清空 96 点预设曲线"},
                    "confirm": {"type": "boolean", "default": False, "description": "必须传 true 确认重置"},
                },
                "additionalProperties": False,
            },
            handler=_h_reset_dev_configs,
        )

        # ==============================================================
        # 5. cmd 模块：四遥控制指令台账、轨迹追踪与人工遥控遥调
        # ==============================================================

        def _h_list_commands(args: Dict[str, Any]) -> Dict[str, Any]:
            if args.get("trace_dev_type") and args.get("trace_dev_name") and args.get("trace_set_type"):
                return b.get_command_trace(
                    dev_type=str(args["trace_dev_type"]),
                    dev_name=str(args["trace_dev_name"]),
                    set_type=str(args["trace_set_type"]),
                    window_minutes=_clamp_int(args.get("window_minutes"), 60, 1, 43200),
                )
            data = b.list_commands(
                only_active=bool(args.get("only_active", False)),
                origin=str(args.get("origin") or "all"),
            )
            kind = str(args.get("kind") or "all").strip().lower()
            keyword = str(args.get("keyword") or "").strip().lower()

            def _filter(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                if not keyword:
                    return rows
                return [
                    r
                    for r in rows
                    if keyword in f"{r.get('dev_name', '')} {r.get('dev_type', '')} {r.get('set_type', '')}".lower()
                ]

            out: Dict[str, Any] = {
                "command_channel": data.get("command_channel"),
                "pending_ack_count": data.get("pending_ack_count"),
                "channel_alarm": data.get("channel_alarm"),
            }
            if kind in {"all", "yt"}:
                out["yt"] = _filter(list(data.get("yt") or []))
            if kind in {"all", "yk"}:
                out["yk"] = _filter(list(data.get("yk") or []))
            return out

        self.register_tool(
            module="cmd",
            action="list_commands",
            title="查询四遥指令台账与单点下发轨迹",
            description="查询遥调（YT）/ 遥控（YK）指令台账、在途回执状态与通道告警；若传入 trace_dev_type/trace_dev_name/trace_set_type 则返回该测点历史下发轨迹。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["all", "yt", "yk"], "default": "all"},
                    "only_active": {"type": "boolean", "default": False},
                    "origin": {"type": "string", "enum": ["all", "automatic", "manual"], "default": "all"},
                    "keyword": {"type": "string", "description": "按设备名或测点名模糊筛选"},
                    "trace_dev_type": {"type": "string", "description": "可选：查单测点历史指令轨迹时的设备表名"},
                    "trace_dev_name": {"type": "string", "description": "可选：查单测点历史指令轨迹时的设备名"},
                    "trace_set_type": {"type": "string", "description": "可选：查单测点历史指令轨迹时的测点名"},
                    "window_minutes": {"type": "integer", "default": 60, "minimum": 1, "maximum": 43200},
                },
                "additionalProperties": False,
            },
            handler=_h_list_commands,
        )

        def _h_exec_manual(args: Dict[str, Any]) -> Dict[str, Any]:
            dev_type = str(args["dev_type"])
            dev_name = str(args["dev_name"])
            set_type = str(args["set_type"])
            value = args["value"]
            if not bool(args.get("confirm", False)):
                return self._safety_block(
                    f"人工四遥指令下发 ({dev_name}.{set_type} = {value})",
                    "该操作将直接写入 scdfe_d.db 控制列并驱动现场设备动作，请确认允许量程与现场安全条件后传入 confirm=true。",
                    target={"dev_type": dev_type, "dev_name": dev_name, "set_type": set_type, "value": value},
                )
            return b.execute_manual_command(
                dev_type=dev_type,
                dev_name=dev_name,
                set_type=set_type,
                value=value,
            )

        self.register_tool(
            module="cmd",
            action="execute_manual",
            title="人工下发单点遥调 (YT) 或遥控 (YK)",
            description="向指定受控设备直接下发人工遥调（YT 数值定值）或遥控（YK 0/1 分合闸）指令并追踪回执。高危控机操作，必须显式传入 confirm=true。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "required": ["dev_type", "dev_name", "set_type", "value"],
                "properties": {
                    "dev_type": {"type": "string", "description": "设备表名，如 ACGenerator / ACBreak"},
                    "dev_name": {"type": "string", "description": "精确设备名称"},
                    "set_type": {"type": "string", "description": "控制点名，如 p_set / p_ac_set / run_stat / closed_status"},
                    "value": {"type": ["number", "integer", "string", "boolean"], "description": "目标设定值（YT 为数值 kW，YK 为 0 或 1）"},
                    "confirm": {"type": "boolean", "default": False, "description": "高危控机确认标志，必须传 true 才会真实写入 scdfe_d.db"},
                },
                "additionalProperties": False,
            },
            handler=_h_exec_manual,
        )

        # ==============================================================
        # 6. sys 模块：运行/控制日志、系统参数与历史留存维护
        # ==============================================================

        def _h_query_logs(args: Dict[str, Any]) -> Dict[str, Any]:
            res = dict(
                b.query_logs(
                    log_scope=str(args.get("log_scope") or "control"),
                    page=_clamp_int(args.get("page"), 1, 1, 10000),
                    page_size=_clamp_int(args.get("page_size"), 20, 1, 200),
                    level=str(args.get("level") or "all"),
                    log_type=str(args.get("log_type") or "all"),
                    only_alert=bool(args.get("only_alert", False)),
                    keyword=str(args.get("keyword") or ""),
                )
                or {}
            )
            full_detail = bool(args.get("full_detail", False))
            if not full_detail and isinstance(res.get("items"), list):
                slim_items = []
                for it in res["items"]:
                    if isinstance(it, Mapping):
                        row = dict(it)
                        det = row.get("detail")
                        if isinstance(det, str) and len(det) > 360:
                            row["detail"] = det[:360] + "...(truncated)"
                        slim_items.append(row)
                    else:
                        slim_items.append(it)
                res["items"] = slim_items
            return res

        self.register_tool(
            module="sys",
            action="query_logs",
            title="检索控制决策日志与系统运行告警日志",
            description="分页、分级、按关键字检索 AGC 控制决策日志（log_scope='control'）或系统运行与通道告警日志（log_scope='runtime'）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "log_scope": {"type": "string", "enum": ["control", "runtime"], "default": "control"},
                    "page": {"type": "integer", "default": 1, "minimum": 1},
                    "page_size": {"type": "integer", "default": 20, "minimum": 1, "maximum": 200},
                    "level": {"type": "string", "enum": ["all", "info", "warn", "error"], "default": "all"},
                    "log_type": {"type": "string", "default": "all"},
                    "only_alert": {"type": "boolean", "default": False, "description": "runtime 日志仅看 warn/error 告警"},
                    "keyword": {"type": "string", "default": ""},
                    "full_detail": {"type": "boolean", "default": False, "description": "是否返回未截断的长日志 detail 全文"},
                },
                "additionalProperties": False,
            },
            handler=_h_query_logs,
        )

        def _h_runtime_settings(args: Dict[str, Any]) -> Dict[str, Any]:
            act = str(args.get("action") or "get").strip().lower()
            if act == "get":
                return b.get_runtime_settings()
            if act == "update":
                return b.update_runtime_settings(
                    backend=args.get("backend"),
                    web=args.get("web"),
                    reset_scope=str(args.get("reset_scope") or ""),
                )
            raise ValueError("action 必须为 get 或 update")

        self.register_tool(
            module="sys",
            action="runtime_settings",
            title="读取或更新系统后台与前端运行参数",
            description="读取（get）或更新（update）后台采集刷新周期、数据帧超时上限、回执故障自动退开环阈值、历史留存天数与前端刷新参数。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "update"], "default": "get"},
                    "backend": {"type": "object", "description": "更新的后台运行参数字典"},
                    "web": {"type": "object", "description": "更新的前端参数字典"},
                    "reset_scope": {"type": "string", "enum": ["", "backend", "web"], "default": ""},
                },
                "additionalProperties": False,
            },
            handler=_h_runtime_settings,
        )

        def _h_maintain_history(args: Dict[str, Any]) -> Dict[str, Any]:
            act = str(args["action"]).strip().lower()
            if not bool(args.get("confirm", False)):
                return self._safety_block(
                    f"历史数据维护 ({act})",
                    "将删除过期历史策略/趋势记录或清空对应日志表，该操作不可逆。",
                )
            return b.maintain_history(act)

        self.register_tool(
            module="sys",
            action="maintain_history",
            title="历史库留存清理与日志清空",
            description="按留存天数立即清理过期历史记录（prune_history）或清空控制日志（clear_control_logs）/ 运行日志（clear_runtime_logs）。高危不可逆操作，必须传 confirm=true。",
            risk_level="high_risk_control",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["prune_history", "clear_control_logs", "clear_runtime_logs"]},
                    "confirm": {"type": "boolean", "default": False, "description": "必须传 true 确认不可逆清理"},
                },
                "additionalProperties": False,
            },
            handler=_h_maintain_history,
        )

        # ---- 按天滚动运行日志文件管理（复用 runtime_log.py） ----

        self.register_tool(
            module="sys",
            action="list_runtime_log_files",
            title="列出按天运行日志文件",
            description="列出 AGC 按天滚动运行日志文件清单（支持按 date、filename 过滤，返回可用日期、文件数与磁盘占用字节数）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "date": {"type": "string", "default": "", "description": "按自然日过滤（YYYY-MM-DD）"},
                    "filename": {"type": "string", "default": "", "description": "按日志文件名关键字过滤"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.list_runtime_log_files(
                date_str=str(args.get("date") or "").strip(),
                name_filter=str(args.get("filename") or "").strip(),
            ),
        )

        def _h_query_runtime_logs(args: Dict[str, Any]) -> Dict[str, Any]:
            filename = str(args.get("filename") or "").strip()
            if filename and ("/" in filename or "\\" in filename or ".." in filename):
                raise ValueError("无效的日志文件名")
            order = str(args.get("order") or "desc").strip().lower()
            if order not in {"desc", "asc"}:
                raise ValueError("order 仅支持 desc 或 asc")
            file_name_arg = filename if filename.lower().endswith(".log") else ""
            name_filter_arg = "" if file_name_arg else filename
            return b.query_runtime_file_logs(
                file_name=file_name_arg,
                date_str=str(args.get("date") or "").strip(),
                name_filter=name_filter_arg,
                level=str(args.get("level") or "").strip(),
                log_type=str(args.get("log_type") or "").strip(),
                keyword=str(args.get("keyword") or "").strip(),
                limit=_clamp_int(args.get("limit"), 200, 1, 2000),
                order=order,
            )

        self.register_tool(
            module="sys",
            action="query_runtime_logs",
            title="查询按天运行日志内容",
            description="按日期、文件名、关键字、级别（INFO/WARNING/ERROR）与条数上限查询 AGC 按天滚动运行日志文件正文。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "date": {"type": "string", "default": "", "description": "按自然日过滤（YYYY-MM-DD）"},
                    "filename": {"type": "string", "default": "", "description": "指定日志文件名（如 agc-runtime-20261207.log）或名称关键字"},
                    "keyword": {"type": "string", "default": "", "description": "日志正文关键字过滤"},
                    "level": {"type": "string", "enum": ["", "DEBUG", "INFO", "WARNING", "ERROR"], "default": "", "description": "日志级别过滤"},
                    "log_type": {"type": "string", "default": "", "description": "日志分类过滤（如 telemetry / channel_guard / http）"},
                    "limit": {"type": "integer", "default": 200, "minimum": 1, "maximum": 2000, "description": "最多返回行数"},
                    "order": {"type": "string", "enum": ["desc", "asc"], "default": "desc", "description": "排序方向（desc 最新优先 / asc 正序）"},
                },
                "additionalProperties": False,
            },
            handler=_h_query_runtime_logs,
        )

        self.register_tool(
            module="sys",
            action="get_runtime_log_policy",
            title="获取运行日志保留策略",
            description="查询 AGC 按天运行日志文件的保留天数配置、日志目录、当前文件总数与磁盘占用字节数。",
            risk_level="read_only",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: b.get_runtime_log_policy(),
        )

        self.register_tool(
            module="sys",
            action="set_runtime_log_retention",
            title="设置运行日志保留天数并清理",
            description="设置 AGC 按天运行日志文件的保留天数（1~3650 天，默认 90）并立即清理所有超期日志文件。",
            risk_level="write_config",
            input_schema={
                "type": "object",
                "properties": {
                    "retention_days": {
                        "type": "integer",
                        "default": RUNTIME_LOG_DEFAULT_RETENTION_DAYS,
                        "minimum": RUNTIME_LOG_MIN_RETENTION_DAYS,
                        "maximum": RUNTIME_LOG_MAX_RETENTION_DAYS,
                        "description": "保留天数（1~3650，默认 90）",
                    },
                },
                "additionalProperties": False,
            },
            handler=lambda args: b.set_runtime_log_retention(
                RUNTIME_LOG_DEFAULT_RETENTION_DAYS
                if args.get("retention_days") is None
                else args.get("retention_days")
            ),
        )

    # ---- 注册只读 MCP Resources ----

    def _register_all_resources(self) -> None:
        b = self.bridge
        specs = [
            McpResourceSpec(
                uri="agc://health",
                name="AGC 服务健康状态",
                description="秦岭站 AGC 服务实时存活状态、开闭环模式与四库路径。",
                mime_type="application/json",
                reader=b.get_health,
            ),
            McpResourceSpec(
                uri="agc://snapshot/summary",
                name="全站实时运行态势摘要",
                description="秦岭站微电网交直流/氢能功率、气象折算与五维评价实时摘要。",
                mime_type="application/json",
                reader=lambda: self._tools[self.format_tool_name("monitor", "get_snapshot")].handler({}),
            ),
            McpResourceSpec(
                uri="agc://control/latest",
                name="最新 AGC 控制策略与评价",
                description="最新一拍策略目标表、五维综合评价、弃电归因与孤岛诊断。",
                mime_type="application/json",
                reader=lambda: self._tools[self.format_tool_name("monitor", "get_agc_status")].handler({}),
            ),
            McpResourceSpec(
                uri="agc://device-configs",
                name="29 台受控设备三态配置总览",
                description="全站受控设备闭环/跟踪/开环配置、出力限值与曲线概况。",
                mime_type="application/json",
                reader=b.list_device_configs,
            ),
            McpResourceSpec(
                uri="agc://presets",
                name="AGC 控制预设模板与默认降额折线",
                description="标准均衡、绿电消纳优先、保守护栏三套预设参数及默认储能降额曲线。",
                mime_type="application/json",
                reader=b.get_presets,
            ),
        ]
        for sp in specs:
            self._resources[sp.uri] = sp

    # ---- 注册高频调度专家 Prompts ----

    def _register_all_prompts(self) -> None:
        prompts = [
            McpPromptSpec(
                name="shift_handover_inspection",
                description="南极秦岭站 AGC 接班巡检：系统核查通信在线态、异常量测、储能安全带、五维评价与通道告警，输出交接班简报。",
                arguments=[],
                builder=lambda _args: [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                "请作为秦岭站微电网值班工程师执行一次标准接班巡检，依次调用只读工具：\n"
                                f"1. `{self.format_tool_name('monitor', 'get_health')}` 确认服务与模式；\n"
                                f"2. `{self.format_tool_name('monitor', 'get_snapshot')}` 核查负荷、绿电占比、气象与五维评分；\n"
                                f"3. `{self.format_tool_name('monitor', 'query_measurements')}`（abnormal_only=true）排查坏数据；\n"
                                f"4. `{self.format_tool_name('sys', 'query_logs')}`（log_scope='runtime', only_alert=true）检查近期告警；\n"
                                "最后用简洁表格汇总巡检结论与是否存在投闭环风险。"
                            ),
                        },
                    }
                ],
            ),
            McpPromptSpec(
                name="optimize_dispatch_scheme",
                description="同断面四方案绿电消纳比选与调参建议：量化对比当前/标准/绿电优先/保守护栏四套策略。",
                arguments=[
                    {"name": "goal", "description": "优化侧重点（如 最大化绿电消纳 / 优先护电池与柴发）", "required": False}
                ],
                builder=lambda args: [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                f"当前调度优化关注目标：{args.get('goal') or '在守住安全红线前提下最大化绿电消纳与节油减碳'}。\n"
                                f"请调用 `{self.format_tool_name('sim', 'compare_scenarios')}` 对比四套方案，"
                                f"并结合 `{self.format_tool_name('monitor', 'get_agc_status')}` 的弃电归因给出量化对比表和采纳建议。"
                                "在未获得人工明确授权前，只做分析与预演，不要直接切换闭环或修改现场定值。"
                            ),
                        },
                    }
                ],
            ),
            McpPromptSpec(
                name="blizzard_contingency_drill",
                description="南极下降暴风雪（≥35m/s 大风切出）反事故沙盘推演与自动复位流程。",
                arguments=[],
                builder=lambda _args: [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                "请执行一次南极下降暴风雪反事故沙盘推演：\n"
                                f"1. 先调用 `{self.format_tool_name('monitor', 'get_snapshot')}` 记录基准负荷与发电结构；\n"
                                f"2. 调用 `{self.format_tool_name('sim', 'antarctic_environment')}`（action='apply', preset='katabatic_blizzard'）推演风速≥35m/s 切出；\n"
                                "3. 对比分析风电归零后柴发保供出力、储能充放电响应与孤岛功率残差；\n"
                                f"4. 推演结束后务必再次调用 `{self.format_tool_name('sim', 'antarctic_environment')}`（action='reset'）复位回 SCADA 实测！"
                            ),
                        },
                    }
                ],
            ),
        ]
        for p in prompts:
            self._prompts[p.name] = p

    # ---- Streamable HTTP 会话管理 ----

    def create_session(self) -> str:
        sid = uuid.uuid4().hex
        with self._session_lock:
            now = time.monotonic()
            # 顺手清理超过 1 小时未活跃的旧会话
            stale = [k for k, ts in self._sessions.items() if now - ts > 3600.0]
            for k in stale:
                self._sessions.pop(k, None)
            self._sessions[sid] = now
        return sid

    def touch_session(self, session_id: Optional[str]) -> Optional[str]:
        if not session_id:
            return None
        with self._session_lock:
            if session_id in self._sessions:
                self._sessions[session_id] = time.monotonic()
                return session_id
        return None

    def close_session(self, session_id: Optional[str]) -> bool:
        if not session_id:
            return False
        with self._session_lock:
            return self._sessions.pop(session_id, None) is not None

    # ---- 核心 JSON-RPC 2.0 请求分发 ----

    def handle_jsonrpc_message(
        self,
        message: Any,
        *,
        session_id: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """处理单条 MCP JSON-RPC 2.0 消息，返回 ``(response_dict_or_None, session_id)``。"""
        if not isinstance(message, Mapping):
            return self._rpc_error(None, -32600, "Invalid Request: 消息体必须为 JSON 对象"), session_id

        rpc_ver = message.get("jsonrpc")
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
        is_notification = "id" not in message

        if rpc_ver != "2.0" or not isinstance(method, str) or not method:
            if is_notification:
                return None, session_id
            return self._rpc_error(req_id, -32600, "Invalid Request: 缺少 jsonrpc='2.0' 或有效 method"), session_id

        # 通知类方法无需返回 JSON-RPC 响应体
        if method.startswith("notifications/"):
            return None, session_id

        try:
            if method == "initialize":
                req_ver = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSIONS[0])
                chosen_ver = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                active_sid = self.touch_session(session_id) or self.create_session()
                res = {
                    "protocolVersion": chosen_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "title": "中国南极秦岭站微电网 AGC MCP 服务",
                        "version": MCP_SERVER_VERSION,
                    },
                    "instructions": (
                        "本服务封装中国南极秦岭站交直流混合氢能微电网 AGC 控制系统的全部只读监测、五维控制评价、"
                        "四方案同断面比选、极地气象沙盘、参数整定、96点曲线与四遥控制能力。"
                        "所有 [高危·写库/控机·需confirm=true] 工具（如投入闭环、人工遥控遥调、重置/覆盖配置、清空日志）"
                        "必须在向用户核实影响后显式传入 confirm=true 方可执行；紧急停控可直接调用。"
                    ),
                }
                return self._rpc_result(req_id, res), active_sid

            if method == "ping":
                return self._rpc_result(req_id, {}), session_id

            if method == "tools/list":
                return self._rpc_result(req_id, {"tools": self.list_tools()}), session_id

            if method == "tools/call":
                tool_name = str(params.get("name") or "").strip()
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, Mapping):
                    return self._rpc_error(req_id, -32602, "Invalid params: arguments 必须为 JSON 对象"), session_id
                spec = self._tools.get(tool_name)
                if spec is None:
                    return self._rpc_error(req_id, -32602, f"未知工具: {tool_name}"), session_id
                try:
                    payload = spec.handler(dict(arguments))
                    is_err = isinstance(payload, Mapping) and payload.get("ok") is False
                    call_res: Dict[str, Any] = {
                        "content": [{"type": "text", "text": _json_dumps(payload)}],
                        "isError": bool(is_err),
                    }
                    if isinstance(payload, Mapping):
                        call_res["structuredContent"] = dict(payload)
                    return self._rpc_result(req_id, call_res), session_id
                except Exception as exc:
                    err_payload = {"ok": False, "tool": tool_name, "error": str(exc)}
                    return (
                        self._rpc_result(
                            req_id,
                            {
                                "content": [{"type": "text", "text": _json_dumps(err_payload)}],
                                "structuredContent": err_payload,
                                "isError": True,
                            },
                        ),
                        session_id,
                    )

            if method == "resources/list":
                return self._rpc_result(req_id, {"resources": self.list_resources()}), session_id

            if method == "resources/read":
                uri = str(params.get("uri") or "").strip()
                res_spec = self._resources.get(uri)
                if res_spec is None:
                    return self._rpc_error(req_id, -32602, f"未知资源 URI: {uri}"), session_id
                data = res_spec.reader()
                return (
                    self._rpc_result(
                        req_id,
                        {
                            "contents": [
                                {
                                    "uri": res_spec.uri,
                                    "mimeType": res_spec.mime_type,
                                    "text": _json_dumps(data),
                                }
                            ]
                        },
                    ),
                    session_id,
                )

            if method == "prompts/list":
                return self._rpc_result(req_id, {"prompts": self.list_prompts()}), session_id

            if method == "prompts/get":
                pname = str(params.get("name") or "").strip()
                pargs = params.get("arguments")
                if pargs is None:
                    pargs = {}
                pspec = self._prompts.get(pname)
                if pspec is None:
                    return self._rpc_error(req_id, -32602, f"未知提示词模板: {pname}"), session_id
                msgs = pspec.builder(dict(pargs) if isinstance(pargs, Mapping) else {})
                return (
                    self._rpc_result(
                        req_id,
                        {"description": pspec.description, "messages": msgs},
                    ),
                    session_id,
                )

            if is_notification:
                return None, session_id
            return self._rpc_error(req_id, -32601, f"Method not found: {method}"), session_id
        except Exception as exc:
            if is_notification:
                return None, session_id
            return self._rpc_error(req_id, -32603, f"Internal error: {exc}"), session_id

    def handle_http_post(
        self,
        raw_body: bytes,
        *,
        accept_header: str = "",
        session_id: Optional[str] = None,
    ) -> Tuple[int, bytes, str, Optional[str]]:
        """处理 Streamable HTTP ``POST /mcp`` 或 ``POST /api/mcp`` 请求。

        返回 ``(status_code, body_bytes, content_type, response_session_id)``。
        """
        try:
            decoded = json.loads(raw_body.decode("utf-8")) if raw_body else None
        except Exception as exc:
            err_body = _json_dumps(self._rpc_error(None, -32700, f"Parse error: {exc}")).encode("utf-8")
            return int(HTTPStatus.BAD_REQUEST), err_body, "application/json; charset=utf-8", session_id

        active_sid = self.touch_session(session_id) or session_id
        if isinstance(decoded, list):
            if not decoded:
                err_body = _json_dumps(self._rpc_error(None, -32600, "Invalid Request: 空批量数组")).encode("utf-8")
                return int(HTTPStatus.BAD_REQUEST), err_body, "application/json; charset=utf-8", active_sid
            responses: List[Dict[str, Any]] = []
            for item in decoded:
                resp_obj, active_sid = self.handle_jsonrpc_message(item, session_id=active_sid)
                if resp_obj is not None:
                    responses.append(resp_obj)
            if not responses:
                return int(HTTPStatus.ACCEPTED), b"", "application/json; charset=utf-8", active_sid
            payload_obj: Any = responses
        else:
            resp_obj, active_sid = self.handle_jsonrpc_message(decoded, session_id=active_sid)
            if resp_obj is None:
                return int(HTTPStatus.ACCEPTED), b"", "application/json; charset=utf-8", active_sid
            payload_obj = resp_obj

        # 依据客户端 Accept 头协商 JSON 或 SSE 封装（MCP Streamable HTTP 标准）
        accept_lower = str(accept_header or "").lower()
        wants_sse_only = "text/event-stream" in accept_lower and "application/json" not in accept_lower
        if wants_sse_only:
            sse_chunks: List[str] = []
            items = payload_obj if isinstance(payload_obj, list) else [payload_obj]
            for it in items:
                sse_chunks.append(f"event: message\ndata: {_json_dumps(it)}\n\n")
            return (
                int(HTTPStatus.OK),
                "".join(sse_chunks).encode("utf-8"),
                "text/event-stream; charset=utf-8",
                active_sid,
            )
        return (
            int(HTTPStatus.OK),
            _json_dumps(payload_obj).encode("utf-8"),
            "application/json; charset=utf-8",
            active_sid,
        )

    @staticmethod
    def _rpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        err: Dict[str, Any] = {"code": int(code), "message": str(message)}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}
