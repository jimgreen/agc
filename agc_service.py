"""秦岭 AGC 实时控制决策核心服务与后台调度器。

职责：
- 周期只读采样 ``scdfe_d.db``，维护最新快照与测点滚动跟踪历史；
- 托管 ``RenewableControlSettings``、策略预设、储能充放电降额曲线及开环/闭环状态；
- 按控制周期或单次计算触发 ``calculate_renewable_control_plan``，将控制参数、
  计算策略、设备明细、综合趋势曲线、控制日志与指令审计统一持久化至 ``agc.db``；
- 闭环模式及人工确认遥控/遥调经由 ``QinlingDataAdapter`` 向 SCADA 四遥通道下发。
"""

from __future__ import annotations

import copy
import json
import math
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from agc_datasources import (
    DEFAULT_AGC_DB,
    DEFAULT_MODEL_DB,
    DEFAULT_SCADA_DB,
    DEFAULT_SVG_PATH,
    SCDFE_D_CTRL_STATUS_DISABLED,
    SCDFE_D_CTRL_STATUS_FAILED,
    SCDFE_D_CTRL_STATUS_IDLE,
    SCDFE_D_CTRL_STATUS_PENDING,
    SCDFE_D_CTRL_STATUS_SUCCESS,
    SCDFE_D_CTRL_STATUS_UNCONFIGURED,
    QinlingDataAdapter,
)
from agc_engine import (
    RenewableControlSettings,
    calculate_renewable_control_plan,
    evaluate_device_curve,
    prepare_resource_topology_static_context,
    resolve_snapshot_minute_of_day,
)
from agc_store import (
    AGCRealtimeStore,
    DEFAULT_BACKEND_RUNTIME_SETTINGS,
    DEFAULT_WEB_RUNTIME_SETTINGS,
    enrich_strategy_command_meta,
)
from config import resolve_scene_paths

# 策略预设方案（与学员台对齐）
STRATEGY_PRESETS: Dict[str, Dict[str, Any]] = {
    "standard": {},
    "aggressive_renewable": {
        "step_coefficient": 0.06,
        "storage_step_ratio": 0.05,
        "grid_forming_storage_protection_ratio": 0.04,
        "diesel_power_protection_ratio": 0.02,
        "soc_deadband": 0.04,
        "electrolyzer_storage_soc_start_minimum": 0.60,
        "optimization_renewable_curtailment_weight": 2.0,
        "optimization_diesel_output_weight": 1.2,
    },
    "conservative_protection": {
        "step_coefficient": 0.02,
        "storage_step_ratio": 0.02,
        "grid_forming_storage_protection_ratio": 0.08,
        "diesel_power_protection_ratio": 0.05,
        "soc_deadband": 0.08,
        "electrolyzer_storage_soc_start_minimum": 0.75,
        "electrolyzer_storage_soc_stop_maximum": 0.35,
        "fuel_cell_storage_soc_limit": 0.35,
        "optimization_renewable_curtailment_weight": 0.8,
        "optimization_diesel_output_weight": 1.0,
    },
}

# 南极秦岭站典型极端气象与环境耦合预设工况（切入 3 m/s · 额定 12 m/s · 抗强下降风切出 35 m/s）
ANTARCTIC_ENV_PRESETS: Dict[str, Dict[str, Any]] = {
    "polar_day_gale": {
        "wind_speed": 15.5,
        "solar_irradiance": 820.0,
        "air_temperature": -8.0,
        "icing_ratio": 0.05,
        "load_thermal_pct": 0.0,
    },
    "katabatic_blizzard": {
        "wind_speed": 36.5,
        "solar_irradiance": 35.0,
        "air_temperature": -28.0,
        "icing_ratio": 0.25,
        "load_thermal_pct": 22.0,
    },
    "polar_night_calm": {
        "wind_speed": 1.6,
        "solar_irradiance": 0.0,
        "air_temperature": -42.0,
        "icing_ratio": 0.12,
        "load_thermal_pct": 35.0,
    },
    "polar_transition_gust": {
        "wind_speed": 8.8,
        "solar_irradiance": 260.0,
        "air_temperature": -18.0,
        "icing_ratio": 0.08,
        "load_thermal_pct": 12.0,
    },
    "antarctic_icing_derate": {
        "wind_speed": 11.2,
        "solar_irradiance": 180.0,
        "air_temperature": -32.0,
        "icing_ratio": 0.30,
        "load_thermal_pct": 25.0,
    },
}


def compute_antarctic_coupling(
    raw_env: Mapping[str, Any],
    env_override: Optional[Mapping[str, Any]] = None,
    *,
    base_load_kw: float = 0.0,
    cut_in_mps: float = 3.0,
    rated_mps: float = 12.0,
    cut_out_mps: float = 35.0,
) -> Dict[str, Any]:
    """解算南极极端气象与微电网源-网-荷-储-氢多能耦合指标。"""
    ov = env_override or {}
    active = bool(ov.get("enabled"))
    preset = str(ov.get("preset") or "custom") if active else "scada_live"

    ws = _finite(ov.get("wind_speed") if active else raw_env.get("wind_speed"))
    irr = _finite(ov.get("solar_irradiance") if active else raw_env.get("solar_irradiance"))
    temp_raw = ov.get("air_temperature") if active else raw_env.get("air_temperature", raw_env.get("temperature"))
    temp = _finite(temp_raw)
    if temp is None:
        temp = -12.0
    icing = max(0.0, min(0.6, _finite(ov.get("icing_ratio")) or 0.0)) if active else 0.0
    load_pct = max(-30.0, min(80.0, _finite(ov.get("load_thermal_pct")) or 0.0)) if active else 0.0

    # 1. WMO 标准南极风寒体感温度 T_wc (°C)
    ws_val = max(0.0, ws if ws is not None else 0.0)
    v_kmh = ws_val * 3.6
    if temp <= 10.0 and v_kmh > 4.8:
        v16 = v_kmh ** 0.16
        wind_chill = 13.12 + 0.6215 * temp - 11.37 * v16 + 0.3965 * temp * v16
    else:
        wind_chill = temp

    # 2. 风况工作区间与覆冰气动折损后可发率
    if ws is None:
        wind_regime = "unknown"
        base_wind_factor = 0.0
    elif ws_val < cut_in_mps:
        wind_regime = "calm_cutin"
        base_wind_factor = 0.0
    elif ws_val >= cut_out_mps:
        wind_regime = "katabatic_cutout"
        base_wind_factor = 0.0
    elif ws_val >= rated_mps:
        wind_regime = "rated_full"
        base_wind_factor = 1.0
    else:
        wind_regime = "ramp_cubic"
        base_wind_factor = ((ws_val - cut_in_mps) / max(0.1, rated_mps - cut_in_mps)) ** 3
    wind_cap_factor = max(0.0, min(1.0, base_wind_factor * (1.0 - icing)))

    # 3. 极昼/极夜光照分区与单晶低温增益 + 积雪遮挡后可发率
    irr_val = max(0.0, irr if irr is not None else 0.0)
    if irr is None or irr_val <= 5.0:
        polar_light_regime = "polar_night"
        pv_cap_factor = 0.0
    else:
        polar_light_regime = "twilight_weak" if irr_val <= 200.0 else "polar_day"
        cold_gain = min(1.18, max(0.75, 1.0 - 0.004 * (temp - 25.0)))
        pv_cap_factor = max(0.0, min(1.0, (irr_val / 1000.0) * cold_gain * (1.0 - icing * 0.85)))

    # 4. 极寒电芯充放电倍率保护系数（-5°C ~ -45°C 线性折减至 55%）
    if temp >= -5.0:
        bess_cold_factor = 1.0
    elif temp <= -45.0:
        bess_cold_factor = 0.55
    else:
        bess_cold_factor = 1.0 - 0.45 * ((-5.0 - temp) / 40.0)

    # 5. 极寒站区采暖与舱体伴热耦合电负荷增量
    thermal_delta_kw = max(0.0, float(base_load_kw)) * (load_pct / 100.0)

    return {
        "override_active": active,
        "preset": preset,
        "presets": list(ANTARCTIC_ENV_PRESETS.keys()),
        "wind_speed": round(ws_val, 2) if ws is not None else None,
        "solar_irradiance": round(irr_val, 1) if irr is not None else None,
        "air_temperature": round(temp, 1),
        "wind_chill_c": round(wind_chill, 1),
        "icing_ratio": round(icing, 3),
        "load_thermal_pct": round(load_pct, 1),
        "thermal_delta_kw": round(thermal_delta_kw, 2),
        "wind_regime": wind_regime,
        "polar_light_regime": polar_light_regime,
        "wind_cap_pct": round(wind_cap_factor * 100.0, 1),
        "pv_cap_pct": round(pv_cap_factor * 100.0, 1),
        "bess_cold_pct": round(bess_cold_factor * 100.0, 1),
        "bess_cold_factor": round(bess_cold_factor, 4),
        "cut_in_mps": cut_in_mps,
        "rated_mps": rated_mps,
        "cut_out_mps": cut_out_mps,
    }


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _settings_to_dict(settings: RenewableControlSettings) -> Dict[str, Any]:
    """将控制参数对象序列化为统一的 snake_case 字典（含储能充放电降额曲线）。"""
    out: Dict[str, Any] = {}
    for field_name in settings.__dataclass_fields__:
        val = getattr(settings, field_name)
        if val is None:
            continue
        if field_name in {"storage_charge_derating_curve", "storage_discharge_derating_curve"}:
            out[field_name] = [
                {"soc": float(pt[0]), "power_ratio": float(pt[1])}
                for pt in val
            ]
        else:
            out[field_name] = val
    return out


class AGCRealtimeService:
    """秦岭微电网 AGC 实时算法后台与 Web 服务共享控制器。"""

    def __init__(
        self,
        *,
        workspace: Optional[str | Path] = None,
        runtime: Optional[str] = None,
        scene: Optional[str] = None,
        model_db: Optional[str | Path] = None,
        scada_db: Optional[str | Path] = None,
        svg_path: Optional[str | Path] = None,
        agc_db: Optional[str | Path] = None,
        command_endpoint: Optional[str | Path] = None,
        command_sender: Optional[Callable[[str, int, int, Any], bool]] = None,
        start_background: bool = True,
        ack_timeout_seconds: float = 15.0,
        ack_poll_interval_seconds: float = 0.2,
    ) -> None:
        paths = resolve_scene_paths(
            workspace=workspace,
            runtime=runtime,
            scene=scene,
            model_db=model_db,
            scada_db=scada_db,
            svg_path=svg_path,
            agc_db=agc_db,
        )
        self.workspace_root = paths.workspace_root
        self.scene = paths.scene
        self.scene_root = paths.scene_root
        self.adapter = QinlingDataAdapter(
            model_db=paths.model_db,
            scada_db=paths.scada_db,
            svg_path=paths.svg_path,
            command_endpoint=command_endpoint,
            command_sender=command_sender,
            workspace=workspace,
            runtime=runtime,
            scene=scene,
        )
        self.store = AGCRealtimeStore(paths.agc_db, workspace=workspace, runtime=runtime, scene=scene)
        from runtime_log import DailyRuntimeLogger
        self.runtime_log = DailyRuntimeLogger(Path(paths.agc_db).resolve().parent / "logs", module="agc", env_prefix="AGC")
        self.lock = threading.RLock()
        self._cycle_lock = threading.RLock()
        self.started_at = _now_iso()

        # 从 SQLite 恢复配置
        cfg = self.store.load_control_config()
        self.preset: str = cfg["preset"]
        self.loop_mode: str = "closed" if cfg["loop_mode"] == "closed" else "open"
        self.auto_enabled: bool = False
        self.settings: RenewableControlSettings = self._build_settings(cfg["parameters"])
        # 首次启动将默认控制参数落盘，保证数据库内配置完整可读
        if not cfg["parameters"]:
            self.store.save_control_parameters(_settings_to_dict(self.settings), preset=self.preset)

        self.runtime_settings: Dict[str, Any] = self.store.load_runtime_settings()
        if self.runtime_settings["backend"].get("auto_start_on_boot"):
            self.auto_enabled = bool(cfg["auto_enabled"])

        self._topology_ctx: Any = None
        self._runtime_memory: Dict[str, Any] = {}
        self._last_snapshot: Optional[Dict[str, Any]] = None
        self._last_age_seconds: float = 0.0
        self._last_scada_error: str = ""
        self._last_plan: Optional[Dict[str, Any]] = None
        self._last_cycle: int = self.store.latest_cycle()
        self._last_calculated_at: str = ""
        self._last_dispatched_at: str = ""
        self._status_text: str = "待命（可点击单次计算或启动自动控制）"
        self._last_control_monotonic: float = 0.0
        self._meas_history: Dict[Tuple[str, str, str], Deque[Dict[str, Any]]] = {}
        self._meas_history_limit: int = 600
        self._latest_manual_commands: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._env_override: Dict[str, Any] = {"enabled": False, "preset": "scada_live"}
        self._raw_environment: Dict[str, Any] = {}
        self._raw_base_load_kw: float = 0.0

        # 初始化时立即做一次只读采集（不写库不发令）
        self.refresh_telemetry()

        # 如果数据库已有历史策略，恢复最近一次展示并初始化内存缓存
        persisted_latest = self.store.get_latest_strategy()
        self._cached_latest_strategy: Optional[Dict[str, Any]] = persisted_latest
        self._strategy_revision: int = 1
        if persisted_latest is not None:
            self._last_calculated_at = str(persisted_latest.get("recorded_at") or "")
            self._status_text = str(persisted_latest.get("summary_text") or self._status_text)

        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        # 独立指令回执监听线程状态（异步等待 scdfe_d 写回 *_cmd_status / *_cmd_ack_time）
        self._ack_timeout_seconds: float = max(0.5, float(ack_timeout_seconds))
        self._ack_poll_interval_seconds: float = max(0.05, float(ack_poll_interval_seconds))
        self._ack_lock = threading.Lock()
        self._ack_stop_event = threading.Event()
        self._ack_wake_event = threading.Event()
        self._pending_acks: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        self._ack_watcher_thread: Optional[threading.Thread] = None
        self._consecutive_ack_failures: int = 0
        self._channel_alarm_text: str = ""
        self._last_prune_monotonic: float = time.monotonic()
        self.start_ack_watcher()

        if start_background:
            self.start_background_loop()

    def _build_settings(self, raw_params: Mapping[str, Any]) -> RenewableControlSettings:
        base = RenewableControlSettings()
        if not raw_params:
            return base
        try:
            merged = base.updated(dict(raw_params))
            merged.validate()
            return merged
        except Exception as exc:
            if hasattr(self, "runtime_log"):
                self.runtime_log.log("WARNING", "config", "settings_fallback", "持久化控制参数校验失败，已回退默认参数", exc=exc)
            return base

    def _pending_ack_count(self) -> int:
        with self._ack_lock:
            return len(self._pending_acks)

    def reload_model(self) -> Dict[str, Any]:
        """线程安全地重新加载静态模型、四遥点表与接线图，并重置拓扑静态缓存。"""
        self.adapter.reload_static()
        with self.lock:
            self._topology_ctx = None
        self.refresh_telemetry()
        return self.get_agc_control_payload()

    def start_background_loop(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._background_loop,
            name="agc-realtime-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_background_loop(self) -> None:
        self._stop_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

    def start_ack_watcher(self) -> None:
        """启动独立的指令回执等待守护线程（空闲休眠零开销，有在途指令时轮询 scdfe_d 回执状态）。"""
        if self._ack_watcher_thread is not None and self._ack_watcher_thread.is_alive():
            return
        self._ack_stop_event.clear()
        self._ack_watcher_thread = threading.Thread(
            target=self._ack_watcher_loop,
            name="agc-cmd-ack-watcher",
            daemon=True,
        )
        self._ack_watcher_thread.start()

    def stop_ack_watcher(self) -> None:
        self._ack_stop_event.set()
        self._ack_wake_event.set()
        if self._ack_watcher_thread is not None and self._ack_watcher_thread.is_alive():
            self._ack_watcher_thread.join(timeout=3.0)

    def close(self) -> None:
        self.stop_background_loop()
        self.stop_ack_watcher()
        self.adapter.close()
        self.store.close()

    def _invalidate_strategy_cache(self) -> None:
        with self.lock:
            self._cached_latest_strategy = None
            self._strategy_revision += 1

    def _get_cached_latest_strategy(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            if self._cached_latest_strategy is not None:
                return self._cached_latest_strategy
        fresh = self.store.get_latest_strategy()
        with self.lock:
            self._cached_latest_strategy = fresh
        return fresh

    def _register_pending_ack(self, entry: Dict[str, Any]) -> None:
        """将在途指令登记至独立回执监听队列；同点位旧在途指令标记为 superseded。"""
        slot = entry["slot"]
        replaced: Optional[Dict[str, Any]] = None
        with self._ack_lock:
            replaced = self._pending_acks.get(slot)
            self._pending_acks[slot] = entry
        if replaced is not None:
            self._finalize_ack_entry(
                replaced,
                final_status="superseded",
                final_msg="已被同点位更新指令覆盖",
                log_event=False,
            )
        self._ack_wake_event.set()

    def _finalize_ack_entry(
        self,
        entry: Mapping[str, Any],
        *,
        final_status: str,
        final_msg: str,
        log_event: bool = True,
    ) -> None:
        rec_id = int(entry.get("record_id") or 0)
        cycle = int(entry.get("cycle") or 0)
        origin = str(entry.get("origin") or "automatic")
        dev_type = str(entry.get("dev_type") or "")
        dev_name = str(entry.get("dev_name") or "")
        set_type = str(entry.get("set_type") or "")

        if rec_id > 0:
            try:
                self.store.update_command_record_status(
                    rec_id,
                    status=final_status,
                    message=final_msg,
                )
            except Exception:
                pass
        if origin == "automatic" and cycle > 0:
            try:
                self.store.update_strategy_command_dispatch_status(
                    cycle=cycle,
                    dev_type=dev_type,
                    dev_name=dev_name,
                    set_type=set_type,
                    dispatch_status=final_status,
                    dispatch_message=final_msg,
                )
                self._invalidate_strategy_cache()
            except Exception:
                pass
        elif origin == "manual":
            with self.lock:
                cur_rec = self._latest_manual_commands.get((dev_type, dev_name, set_type))
                if cur_rec is not None and int(cur_rec.get("cmd_time_ms") or 0) == int(entry.get("cmd_time_ms") or 0):
                    cur_rec["status"] = final_status
                    cur_rec["message"] = final_msg

        if final_status == "dispatched":
            with self.lock:
                self._last_dispatched_at = _now_iso()
                self._consecutive_ack_failures = 0
                self._channel_alarm_text = ""
        elif final_status in {"failed", "timeout", "disabled", "unconfigured"}:
            auto_fallback = False
            fail_cnt = 0
            thr = 5
            with self.lock:
                self._consecutive_ack_failures += 1
                fail_cnt = self._consecutive_ack_failures
                bcfg = self.runtime_settings.get("backend") or {}
                thr = max(1, int(bcfg.get("ack_fail_alarm_threshold", 5)))
                if fail_cnt >= thr:
                    self._channel_alarm_text = f"scdfe_d 通道连续 {fail_cnt} 次回执异常（最近：{final_status}）"
                    self.runtime_log.log_throttled(
                        "agc:channel_guard_threshold",
                        "ERROR" if bool(bcfg.get("ack_fail_auto_open_loop", False)) else "WARNING",
                        "channel_guard",
                        "ack_failure_threshold",
                        self._channel_alarm_text,
                        cooldown_sec=30.0,
                        details={"fail_cnt": fail_cnt, "threshold": thr, "loop_mode": self.loop_mode},
                    )
                    if bool(bcfg.get("ack_fail_auto_open_loop", False)) and self.loop_mode == "closed":
                        self.loop_mode = "open"
                        self._status_text = f"四遥通道连续 {fail_cnt} 次异常，已自动退回开环保护"
                        auto_on_now = self.auto_enabled
                        auto_fallback = True
            if auto_fallback:
                try:
                    self.store.save_control_mode("open", auto_on_now)
                    self.store.append_control_log(
                        level="error",
                        event_type="channel_guard",
                        cycle=cycle,
                        subject="四遥通道保护：自动退回开环",
                        summary=f"scdfe_d 连续 {fail_cnt} 次指令回执异常（阈值 {thr}），已自动切换为开环保护",
                    )
                    self.store.append_runtime_log(
                        level="error",
                        log_type="channel_guard",
                        target="scdfe_d 通道",
                        result="自动退开环",
                        summary=f"连续 {fail_cnt} 次回执异常触发保护",
                    )
                except Exception as exc:
                    self.runtime_log.log("ERROR", "channel_guard", "open_loop_persist_failed", "自动退开环保护写库失败", exc=exc)

        if log_event:
            is_ok = final_status == "dispatched"
            level = "info" if is_ok else "warn"
            try:
                self.store.append_runtime_log(
                    level=level,
                    log_type="command_ack",
                    target=f"{dev_name} ({set_type})",
                    result="执行成功" if is_ok else final_status,
                    summary=f"{'自动' if origin == 'automatic' else '人工'}指令={entry.get('value')}｜{final_msg}",
                )
                if not is_ok:
                    self.store.append_control_log(
                        level="warn",
                        event_type="command_ack",
                        cycle=cycle,
                        subject=f"指令回执异常：{dev_name} ({set_type})",
                        summary=final_msg,
                    )
            except Exception:
                pass

    def _ack_watcher_loop(self) -> None:
        """独立线程主循环：只读轮询 scdfe_d.db 中在途指令的返回状态并异步更新审计与策略表。"""
        while not self._ack_stop_event.is_set():
            with self._ack_lock:
                pending_items = dict(self._pending_acks)
            if not pending_items:
                self._ack_wake_event.clear()
                self._ack_wake_event.wait(timeout=1.0)
                continue

            try:
                states = self.adapter.read_scdfe_d_command_states(list(pending_items.keys()))
                self.runtime_log.clear_throttle("agc:ack_watcher_read", "scdfe_d 指令回执轮询已恢复正常", log_type="channel_guard", event="ack_read_recovered")
            except Exception as exc:
                self.runtime_log.log_throttled("agc:ack_watcher_read", "ERROR", "channel_guard", "ack_read_failed", "轮询 scdfe_d.db 指令回执状态失败", cooldown_sec=30.0, exc=exc)
                states = {}

            now_mono = time.monotonic()
            backend_cfg = self.runtime_settings.get("backend", {})
            cfg_timeout = backend_cfg.get(
                "command_ack_timeout_seconds",
                backend_cfg.get("scada_command_timeout_seconds", self._ack_timeout_seconds),
            )
            # 若构造时显式指定了更短的测试超时（<15s），优先保留构造值
            timeout_sec = max(
                0.5,
                float(self._ack_timeout_seconds if self._ack_timeout_seconds < 15.0 else cfg_timeout),
            )
            resolved: List[Tuple[Tuple[str, int, str], Dict[str, Any], str, str]] = []

            for slot, entry in pending_items.items():
                st = states.get(slot)
                expected_time = int(entry.get("cmd_time_ms") or 0)
                elapsed_ms = int(round((now_mono - float(entry.get("submitted_mono") or now_mono)) * 1000.0))

                if st is not None:
                    live_time = st.get("cmd_time")
                    live_status = int(st.get("cmd_status") or 0)
                    live_ack = st.get("cmd_ack_time")

                    # 若库内时标已经大于本条写入时标，说明已被更新指令覆写
                    if live_time is not None and expected_time > 0 and int(live_time) > expected_time:
                        resolved.append((slot, entry, "superseded", f"已被更新指令覆盖 (new_time={live_time})"))
                        continue

                    if live_status == SCDFE_D_CTRL_STATUS_SUCCESS:
                        ack_note = f"ack={live_ack}" if live_ack else f"{elapsed_ms}ms"
                        resolved.append((slot, entry, "dispatched", f"scdfe_d 回执：执行成功 ({ack_note})"))
                        continue
                    if live_status == SCDFE_D_CTRL_STATUS_FAILED:
                        resolved.append((slot, entry, "failed", f"scdfe_d 回执：执行失败 ({elapsed_ms}ms)"))
                        continue
                    if live_status == SCDFE_D_CTRL_STATUS_UNCONFIGURED:
                        resolved.append((slot, entry, "unconfigured", "scdfe_d 回执：控调点未配置有效 RTU/点号"))
                        continue
                    if live_status == SCDFE_D_CTRL_STATUS_DISABLED:
                        resolved.append((slot, entry, "disabled", "scdfe_d 回执：控制点已禁用闭锁"))
                        continue
                    if live_status == SCDFE_D_CTRL_STATUS_IDLE and live_ack is not None and live_ack >= expected_time:
                        resolved.append((slot, entry, "dispatched", f"scdfe_d 回执完成 (ack={live_ack})"))
                        continue

                if now_mono - float(entry.get("submitted_mono") or now_mono) >= timeout_sec:
                    resolved.append((slot, entry, "timeout", f"等待 scdfe_d 回执超时 ({timeout_sec:.1f}s)"))

            for slot, entry, final_status, final_msg in resolved:
                removed = False
                with self._ack_lock:
                    cur = self._pending_acks.get(slot)
                    if cur is entry:
                        self._pending_acks.pop(slot, None)
                        removed = True
                if removed:
                    self._finalize_ack_entry(
                        entry,
                        final_status=final_status,
                        final_msg=final_msg,
                        log_event=(final_status != "superseded"),
                    )

            self._ack_stop_event.wait(timeout=self._ack_poll_interval_seconds)

    def _background_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.refresh_telemetry()
                with self.lock:
                    auto_on = self.auto_enabled
                    interval = max(1.0, float(self.settings.interval_seconds))
                    last_run = self._last_control_monotonic
                    refresh_sec = max(
                        0.3,
                        float(self.runtime_settings["backend"].get("backend_refresh_seconds", 1.0)),
                    )
                now_mono = time.monotonic()
                if auto_on and (now_mono - last_run >= interval):
                    self.run_control_cycle(trigger="auto")
                if now_mono - self._last_prune_monotonic >= 3600.0:
                    self._last_prune_monotonic = now_mono
                    self.prune_history_now(reason="auto_hourly")
            except Exception as exc:
                try:
                    self.store.append_runtime_log(
                        level="error",
                        log_type="backend",
                        target="AGC 后台循环",
                        result="异常",
                        summary=f"后台周期执行异常: {exc}",
                    )
                except Exception as exc:
                    self.runtime_log.log_throttled("agc:bg_refresh_cfg", "WARNING", "backend", "bg_loop_cfg_error", "后台控制循环读取刷新周期异常", cooldown_sec=60.0, exc=exc)
                refresh_sec = 2.0
            self._stop_event.wait(timeout=refresh_sec)

    # ------------------------------------------------------------------
    # 实时数据采集与测点历史
    # ------------------------------------------------------------------

    def _classify_model_unit(self, block: str, item: Mapping[str, Any]) -> Tuple[str, float]:
        """识别机组技术类型（wind / pv / storage / other）及额定容量 kW。"""
        kind = str(item.get("dev_type") or "").strip().lower()
        name = str(item.get("name") or "").strip()
        cap = max(
            0.0,
            _finite(item.get("rated_capacity"))
            or _finite(item.get("p_max"))
            or 0.0,
        )
        if "wind" in kind or "风" in name:
            return "wind", cap
        if "pv" in kind or "solar" in kind or "光" in name:
            return "pv", cap
        if "storage" in kind or "储" in name:
            return "storage", cap
        return "other", cap

    def _apply_env_override_to_snapshot(
        self,
        snapshot: Dict[str, Any],
        coupling: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """在内存快照上应用南极极端气象与热电负荷耦合覆盖（绝不修改外部实时数据库）。"""
        now_iso = _now_iso()
        env_dict = dict(snapshot.get("environment") or {})
        ws = coupling.get("wind_speed")
        irr = coupling.get("solar_irradiance")
        temp = coupling.get("air_temperature")
        env_dict["wind_speed"] = ws
        env_dict["solar_irradiance"] = irr
        env_dict["air_temperature"] = temp
        env_dict["override_active"] = True
        env_dict["preset"] = coupling.get("preset", "custom")
        snapshot["environment"] = env_dict

        # 构建风/光机组额定容量映射
        unit_tech_cap: Dict[Tuple[str, str], Tuple[str, float]] = {}
        for blk in ("ACGenerator", "DCGenerator"):
            for item in self.adapter.model_tables.get(blk, []):
                nm = str(item.get("name") or "").strip()
                if nm:
                    unit_tech_cap[(blk, nm)] = self._classify_model_unit(blk, item)

        scada = list((snapshot.get("measurements") or {}).get("scada") or [])
        load_scale = max(0.2, 1.0 + float(coupling.get("load_thermal_pct") or 0.0) / 100.0)
        wind_ratio = max(0.0, min(1.0, float(coupling.get("wind_cap_pct") or 0.0) / 100.0))
        pv_ratio = max(0.0, min(1.0, float(coupling.get("pv_cap_pct") or 0.0) / 100.0))

        seen_env_types: set[str] = set()
        new_scada: List[Dict[str, Any]] = []
        for m in scada:
            mc = dict(m)
            dt = str(mc.get("dev_type") or "")
            dn = str(mc.get("dev_name") or "")
            mt = str(mc.get("meas_type") or "")
            if dt == "Environment" and dn == "weather":
                seen_env_types.add(mt)
                if mt == "WIND_SPEED" and ws is not None:
                    mc["value"] = float(ws)
                    mc["valid"] = 1
                elif mt == "SOLAR_IRRADIANCE" and irr is not None:
                    mc["value"] = float(irr)
                    mc["valid"] = 1
                elif mt == "AIR_TEMP" and temp is not None:
                    mc["value"] = float(temp)
                    mc["valid"] = 1
            elif dt in {"ACLoad", "DCLoad"} and mt == "P_LOAD" and _finite(mc.get("value")) is not None:
                mc["value"] = round(float(mc["value"]) * load_scale, 3)
            elif dt in {"ACGenerator", "DCGenerator"} and mt == "P_GEN" and (dt, dn) in unit_tech_cap:
                tech, cap = unit_tech_cap[(dt, dn)]
                cur_v = max(0.0, _finite(mc.get("value")) or 0.0)
                if tech == "wind" and cap > 0:
                    avail = cap * wind_ratio
                    mc["value"] = 0.0 if avail <= 0.05 else round(min(avail, cur_v if cur_v >= 0.1 else avail * 0.72), 3)
                elif tech == "pv" and cap > 0:
                    avail = cap * pv_ratio
                    mc["value"] = 0.0 if avail <= 0.05 else round(min(avail, cur_v if cur_v >= 0.1 else avail * 0.72), 3)
            new_scada.append(mc)

        for mt, val, unit in (
            ("WIND_SPEED", ws, "m/s"),
            ("SOLAR_IRRADIANCE", irr, "W/m2"),
            ("AIR_TEMP", temp, "°C"),
        ):
            if mt not in seen_env_types and val is not None:
                new_scada.append(
                    {
                        "dev_type": "Environment",
                        "dev_name": "weather",
                        "meas_type": mt,
                        "value": float(val),
                        "valid": 1,
                        "quality": 0,
                        "unit": unit,
                        "timestamp": now_iso,
                        "rtu_id": None,
                        "pnt_no": None,
                    }
                )
        if "measurements" in snapshot and isinstance(snapshot["measurements"], dict):
            snapshot["measurements"]["scada"] = new_scada
        return snapshot

    def _apply_antarctic_coupling_to_device_configs(
        self,
        device_configs_map: Dict[Tuple[str, str, str], Dict[str, Any]],
        coupling: Mapping[str, Any],
    ) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
        """当南极工况注入激活时，将叶片覆冰折损与极寒电芯充放电倍率限幅映射至本次求解边界。"""
        if not coupling.get("override_active"):
            return device_configs_map
        bess_factor = float(coupling.get("bess_cold_factor") or 1.0)
        icing = float(coupling.get("icing_ratio") or 0.0)
        wind_ratio = float(coupling.get("wind_cap_pct") or 0.0) / 100.0
        pv_ratio = float(coupling.get("pv_cap_pct") or 0.0) / 100.0
        if bess_factor >= 0.999 and icing <= 0.001:
            return device_configs_map

        out = {k: dict(v) for k, v in device_configs_map.items()}
        for blk in ("ACGenerator", "DCGenerator"):
            for item in self.adapter.model_tables.get(blk, []):
                nm = str(item.get("name") or "").strip()
                if not nm:
                    continue
                tech, cap = self._classify_model_unit(blk, item)
                if cap <= 0:
                    continue
                key = (blk, nm, "p_set")
                cfg = dict(
                    out.get(
                        key,
                        {
                            "dev_type": blk,
                            "dev_name": nm,
                            "set_type": "p_set",
                            "control_state": "closed",
                            "p_min": None,
                            "p_max": None,
                            "control_step": None,
                            "control_deadband": 0.0,
                            "curve_interp": "step",
                        },
                    )
                )
                if tech == "storage" and bess_factor < 0.999:
                    cold_hi = round(cap * bess_factor, 3)
                    cold_lo = -cold_hi
                    u_min = _finite(cfg.get("p_min"))
                    u_max = _finite(cfg.get("p_max"))
                    cfg["p_min"] = max(u_min, cold_lo) if u_min is not None else cold_lo
                    cfg["p_max"] = min(u_max, cold_hi) if u_max is not None else cold_hi
                    out[key] = cfg
                elif tech in {"wind", "pv"} and icing > 0.001:
                    eff_hi = round(cap * (wind_ratio if tech == "wind" else pv_ratio), 3)
                    u_max = _finite(cfg.get("p_max"))
                    cfg["p_max"] = min(u_max, eff_hi) if u_max is not None else eff_hi
                    out[key] = cfg
        return out

    def refresh_telemetry(self) -> Dict[str, Any]:
        """只读拉取一次秦岭实时库，刷新内存快照与测点跟踪历史。"""
        snapshot, age_seconds, err = self.adapter.read_snapshot()
        raw_env = dict(snapshot.get("environment") or {})
        raw_scada = (snapshot.get("measurements") or {}).get("scada") or []
        raw_load = sum(
            float(m["value"])
            for m in raw_scada
            if m.get("dev_type") in {"ACLoad", "DCLoad"}
            and m.get("meas_type") == "P_LOAD"
            and int(m.get("valid", 0)) == 1
            and _finite(m.get("value")) is not None
        )
        epoch_ms = int(round(time.time() * 1000))
        time_label = snapshot.get("clock", {}).get("time", datetime.now().strftime("%H:%M:%S"))
        with self.lock:
            self._raw_environment = raw_env
            self._raw_base_load_kw = raw_load
            if self._topology_ctx is None:
                try:
                    self._topology_ctx = prepare_resource_topology_static_context(snapshot)
                except Exception as exc:
                    self.runtime_log.log_throttled("agc:topology_ctx", "WARNING", "telemetry", "topology_build_failed", "构建静态资源拓扑上下文失败", cooldown_sec=120.0, exc=exc)
                    self._topology_ctx = None
            if self._env_override.get("enabled"):
                coupling = compute_antarctic_coupling(raw_env, self._env_override, base_load_kw=raw_load)
                snapshot = self._apply_env_override_to_snapshot(snapshot, coupling)
            self._last_snapshot = snapshot
            self._last_age_seconds = age_seconds
            self._last_scada_error = err
            if err:
                self.runtime_log.log_throttled("agc:scada_error", "ERROR", "telemetry", "scada_read_error", f"读取实时库快照异常：{err}", cooldown_sec=60.0)
            else:
                self.runtime_log.clear_throttle("agc:scada_error", "实时库快照读取已恢复正常", log_type="telemetry", event="scada_read_recovered")
            for m in snapshot.get("measurements", {}).get("scada", []):
                if int(m.get("valid", 0)) != 1 or m.get("value") is None:
                    continue
                key = (str(m["dev_type"]), str(m["dev_name"]), str(m["meas_type"]))
                dq = self._meas_history.get(key)
                if dq is None:
                    dq = deque(maxlen=self._meas_history_limit)
                    self._meas_history[key] = dq
                dq.append({"t": epoch_ms, "label": time_label, "v": float(m["value"])})
        return snapshot

    def get_measurement_trace(
        self,
        dev_type: str,
        dev_name: str,
        meas_type: str,
        window_minutes: int = 60,
    ) -> List[Dict[str, Any]]:
        cutoff = int(round(time.time() * 1000)) - max(1, int(window_minutes)) * 60 * 1000
        with self.lock:
            dq = self._meas_history.get((dev_type, dev_name, meas_type))
            if not dq:
                return []
            pts = [p for p in dq if p["t"] >= cutoff]
            return pts if pts else list(dq)[-60:]

    # ------------------------------------------------------------------
    # 核心 AGC 控制决策周期计算与下发
    # ------------------------------------------------------------------

    def run_control_cycle(self, *, trigger: str = "manual") -> Dict[str, Any]:
        """执行一次完整的 AGC 控制决策计算，并在闭环允许时下发四遥指令（带周期级互斥保护）。"""
        with self._cycle_lock:
            return self._run_control_cycle_locked(trigger=trigger)

    def _inject_realtime_step_horizon(
        self,
        snapshot: Dict[str, Any],
        settings: RenewableControlSettings,
    ) -> Dict[str, Any]:
        """为实时快照注入真实控制步长（分钟），避免按离线仿真 1.0 分钟压低储能/储氢单拍功率边界。"""
        snap_for_plan = dict(snapshot)
        sys_params = dict(snap_for_plan.get("system_parameters") or {})
        sys_params.setdefault(
            "effective_step_minutes",
            max(1.0 / 60.0, float(settings.interval_seconds) / 60.0),
        )
        snap_for_plan["system_parameters"] = sys_params
        return snap_for_plan

    def _run_control_cycle_locked(self, *, trigger: str = "manual") -> Dict[str, Any]:
        snapshot = self.refresh_telemetry()
        with self.lock:
            settings = self.settings
            loop_mode = self.loop_mode
            auto_enabled = self.auto_enabled
            age_seconds = self._last_age_seconds
            scada_err = self._last_scada_error
            frame_age_limit = float(
                self.runtime_settings["backend"].get("frame_age_limit_seconds", 30.0)
            )
            topo_ctx = self._topology_ctx
            runtime_memory = self._runtime_memory
            env_ov = dict(self._env_override)
            raw_env = dict(self._raw_environment)
            raw_load = self._raw_base_load_kw
            self._last_control_monotonic = time.monotonic()

        coupling = compute_antarctic_coupling(raw_env, env_ov, base_load_kw=raw_load)
        device_configs_map = self._apply_antarctic_coupling_to_device_configs(
            self._load_effective_device_configs_map(), coupling
        )
        plan_snapshot = self._inject_realtime_step_horizon(snapshot, settings)

        plan = calculate_renewable_control_plan(
            plan_snapshot,
            settings,
            data_source="remote",
            snapshot_age_seconds=age_seconds,
            topology_static_context=topo_ctx,
            runtime_memory=runtime_memory,
            device_configs=device_configs_map,
        )
        perf_phases = ((plan.get("performanceDiagnostics") or {}).get("phasesMs"))
        if isinstance(perf_phases, Mapping) and isinstance(plan.get("metrics"), dict):
            plan["metrics"]["performancePhasesMs"] = dict(perf_phases)

        dq = plan.get("dataQuality") if isinstance(plan.get("dataQuality"), Mapping) else {}
        stale_blocked = age_seconds > frame_age_limit
        dispatch_allowed = bool(dq.get("dispatchAllowed")) and not stale_blocked and not scada_err

        # 求解完成后在锁内二次复核实时模式与急停/仿真状态，杜绝求解期间急停仍继续下发（TOCTOU）
        with self.lock:
            loop_mode = self.loop_mode
            auto_enabled = self.auto_enabled
            env_sim_active = bool(self._env_override.get("enabled"))

        command_rows = list(plan.get("commandRows") or [])
        commands_to_send = list(plan.get("commands") or [])
        run_commands_to_send = list(plan.get("runCommands") or [])

        # 建立设备实时值索引用于指令审计
        current_by_dev: Dict[Tuple[str, str], Optional[float]] = {
            (str(r.get("dev_type", "")), str(r.get("dev_name", ""))): _finite(r.get("currentKw"))
            for r in command_rows
        }
        changed_set = {
            (str(r.get("dev_type", "")), str(r.get("dev_name", "")), str(r.get("set_type", "")))
            for r in command_rows
            if bool(r.get("strategyTargetChanged"))
        }

        dispatch_results: List[Dict[str, Any]] = []
        audit_records: List[Dict[str, Any]] = []
        now_iso = _now_iso()
        now_ms = int(round(time.time() * 1000))

        # 仅在闭环模式、数据质量允许且未开启南极仿真工况覆盖时单事务批量写回 scdfe_d.db
        pending_to_watch: List[Tuple[int, Dict[str, Any]]] = []
        if loop_mode == "closed" and dispatch_allowed and not env_sim_active:
            batch_specs: List[Tuple[str, str, str, Any, str]] = []
            for cmd in commands_to_send:
                d_type = str(cmd.get("dev_type", ""))
                d_name = str(cmd.get("dev_name", ""))
                s_type = str(cmd.get("set_type", "p_set"))
                s_val = _finite(cmd.get("set_value"))
                if s_val is None:
                    continue
                if (d_type, d_name, s_type) not in changed_set:
                    dispatch_results.append(
                        {
                            "dev_type": d_type,
                            "dev_name": d_name,
                            "set_type": s_type,
                            "status": "unchanged",
                            "message": "维持当前值",
                        }
                    )
                    continue
                batch_specs.append((d_type, d_name, s_type, s_val, "yt"))
            for rcmd in run_commands_to_send:
                d_type = str(rcmd.get("dev_type", ""))
                d_name = str(rcmd.get("dev_name", ""))
                s_val = int(bool(rcmd.get("run_stat", 1)))
                batch_specs.append((d_type, d_name, "run_stat", s_val, "yk"))

            batch_outcomes = self.adapter.write_scdfe_d_commands_batch(
                [(dt, dn, stp, sv) for dt, dn, stp, sv, _k in batch_specs]
            )
            for (d_type, d_name, s_type, s_val, cmd_kind), (ok, st, msg, pt, cmd_time_ms) in zip(
                batch_specs, batch_outcomes
            ):
                if cmd_kind == "yt":
                    dispatch_results.append(
                        {
                            "dev_type": d_type,
                            "dev_name": d_name,
                            "set_type": s_type,
                            "status": st,
                            "message": msg,
                        }
                    )
                audit_idx = len(audit_records)
                audit_records.append(
                    {
                        "issued_at": now_iso,
                        "epoch_ms": now_ms,
                        "origin": "automatic",
                        "kind": pt.kind if pt else cmd_kind,
                        "dev_type": d_type,
                        "dev_name": d_name,
                        "set_type": s_type,
                        "measured_value": current_by_dev.get((d_type, d_name)) if cmd_kind == "yt" else None,
                        "command_value": float(s_val),
                        "rtu_id": pt.rtu_id if pt else None,
                        "pnt_no": pt.pnt_no if pt else None,
                        "status": st,
                        "message": msg,
                    }
                )
                if ok and st == "pending" and pt is not None and pt.scdfe_table and pt.scdfe_col:
                    pending_to_watch.append(
                        (
                            audit_idx,
                            {
                                "slot": (pt.scdfe_table, int(pt.scdfe_idx), pt.scdfe_col),
                                "origin": "automatic",
                                "kind": pt.kind,
                                "dev_type": d_type,
                                "dev_name": d_name,
                                "set_type": s_type,
                                "value": s_val,
                                "cmd_time_ms": int(cmd_time_ms or now_ms),
                                "submitted_mono": time.monotonic(),
                            },
                        )
                    )
        else:
            # 开环模式、气象推演保护或数据陈旧闭锁：仅记录策略计算值，不下发
            if loop_mode != "closed":
                reason_msg = "开环模式（仅计算不下发）"
                block_status = "open_loop_only"
            elif env_sim_active:
                reason_msg = "南极气象推演模式（保护性禁止下发）"
                block_status = "open_loop_only"
            elif stale_blocked:
                reason_msg = f"数据陈旧({age_seconds:.1f}s > {frame_age_limit:.0f}s)已闭锁"
                block_status = "blocked"
            else:
                reason_msg = "数据质量受限，已闭锁闭环下发"
                block_status = "blocked"
            for cmd in commands_to_send:
                d_type = str(cmd.get("dev_type", ""))
                d_name = str(cmd.get("dev_name", ""))
                s_type = str(cmd.get("set_type", "p_set"))
                s_val = _finite(cmd.get("set_value"))
                if (d_type, d_name, s_type) in changed_set:
                    dispatch_results.append(
                        {
                            "dev_type": d_type,
                            "dev_name": d_name,
                            "set_type": s_type,
                            "status": block_status,
                            "message": reason_msg,
                        }
                    )
                    audit_records.append(
                        {
                            "issued_at": now_iso,
                            "epoch_ms": now_ms,
                            "origin": "automatic",
                            "kind": "yt",
                            "dev_type": d_type,
                            "dev_name": d_name,
                            "set_type": s_type,
                            "measured_value": current_by_dev.get((d_type, d_name)),
                            "command_value": s_val,
                            "rtu_id": None,
                            "pnt_no": None,
                            "status": block_status,
                            "message": reason_msg,
                        }
                    )

        decision_detail = list(plan.get("decisionDetail") or [])
        summary_line = str(decision_detail[0]) if decision_detail else "控制策略计算完成"
        cycle = self.store.record_strategy_cycle(
            plan=plan,
            loop_mode=loop_mode,
            auto_enabled=auto_enabled,
            sample_timestamp=str(snapshot.get("measurement_clock", {}).get("timestamp") or now_iso),
            environment=snapshot.get("environment") or {},
            dispatch_results=dispatch_results,
            summary_text=summary_line,
            epoch_ms=now_ms,
        )
        for rec in audit_records:
            rec["cycle"] = cycle
        inserted_ids = self.store.append_command_records(audit_records)

        # 将已写入 scdfe_d 的待回执指令交由独立线程异步等待返回状态
        for audit_idx, entry in pending_to_watch:
            entry["cycle"] = cycle
            entry["record_id"] = inserted_ids[audit_idx] if audit_idx < len(inserted_ids) else 0
            self._register_pending_ack(entry)

        dispatched_ok = sum(1 for r in dispatch_results if r["status"] == "dispatched")
        dispatched_pending = sum(1 for r in dispatch_results if r["status"] == "pending")
        dispatched_fail = sum(
            1 for r in dispatch_results if r["status"] in {"failed", "disabled", "unconfigured", "timeout"}
        )
        plan_warnings = [str(w) for w in (plan.get("warnings") or []) if str(w).strip()]
        metrics_map = plan.get("metrics") or {}
        all_opt_ok = bool(metrics_map.get("optimizationAllSuccess", True))
        if not all_opt_ok:
            level = "error"
        elif dispatched_fail > 0 or stale_blocked or dq.get("status") != "ok" or plan_warnings:
            level = "warn"
        else:
            level = "info"
        if not all_opt_ok or plan_warnings or dispatched_fail > 0 or stale_blocked or dq.get("status") != "ok":
            warn_preview = " ; ".join(plan_warnings[:4]) if plan_warnings else summary_line
            self.runtime_log.log_throttled(
                f"agc:cycle:{level}:{warn_preview[:100]}",
                "ERROR" if level == "error" else "WARNING",
                "optimizer" if (not all_opt_ok or plan_warnings) else "control",
                "opt_failed" if not all_opt_ok else "cycle_warning",
                f"控制周期 #{cycle}（{trigger}）告警：{warn_preview}",
                cooldown_sec=30.0,
                details={
                    "cycle": cycle,
                    "opt_ok": all_opt_ok,
                    "dispatched_fail": dispatched_fail,
                    "stale_blocked": stale_blocked,
                    "dq": dq.get("status"),
                },
            )
        trigger_cn = "自动周期" if trigger == "auto" else "单次计算"
        mode_cn = "闭环" if loop_mode == "closed" else "开环"
        dispatch_brief = (
            f"写入 scdfe_d 待回执 {dispatched_pending}，成功 {dispatched_ok}，失败 {dispatched_fail}"
            if dispatched_pending > 0
            else f"下发成功 {dispatched_ok}，失败 {dispatched_fail}"
        )
        detail_lines = [str(line) for line in decision_detail]
        if plan_warnings:
            detail_lines.append("【优化/运行告警】" + "；".join(plan_warnings))
        self.store.append_control_log(
            level=level,
            event_type=trigger,
            cycle=cycle,
            subject=f"周期 #{cycle}（{trigger_cn} · {mode_cn}）",
            summary=f"{summary_line}｜{dispatch_brief}",
            detail="\n".join(detail_lines),
        )

        with self.lock:
            self._last_plan = plan
            self._last_cycle = cycle
            self._last_calculated_at = now_iso
            if dispatched_ok > 0:
                self._last_dispatched_at = now_iso
            self._status_text = summary_line
            self._cached_latest_strategy = None
            self._strategy_revision += 1

        return self.get_agc_control_payload()

    def preview_control_cycle(
        self,
        *,
        override_settings: Optional[Mapping[str, Any]] = None,
        preset: Optional[str] = None,
        override_device_configs: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """无副作用策略沙盒预演：基于最新实时遥测与待试参数内存求解一拍，零写库、零下发四遥。"""
        snapshot = self.refresh_telemetry()
        with self.lock:
            base_settings = self.settings
            age_seconds = self._last_age_seconds
            topo_ctx = self._topology_ctx
            mem_copy = copy.deepcopy(self._runtime_memory)
            cur_cycle = self._last_cycle
            env_ov = dict(self._env_override)
            raw_env = dict(self._raw_environment)
            raw_load = self._raw_base_load_kw

        if preset and preset in STRATEGY_PRESETS and not override_settings:
            sim_settings = RenewableControlSettings().updated(STRATEGY_PRESETS[preset])
        elif override_settings:
            sim_settings = base_settings.updated(dict(override_settings))
        else:
            sim_settings = base_settings
        sim_settings.validate()

        coupling = compute_antarctic_coupling(raw_env, env_ov, base_load_kw=raw_load)
        device_configs_map = self._apply_antarctic_coupling_to_device_configs(
            self._load_effective_device_configs_map(), coupling
        )
        if override_device_configs:
            for item in override_device_configs:
                dt = str(item.get("dev_type") or "").strip()
                dn = str(item.get("dev_name") or "").strip()
                st = str(item.get("set_type") or "p_set").strip()
                if not dt or not dn:
                    continue
                cur_cfg = dict(device_configs_map.get((dt, dn, st), {"dev_type": dt, "dev_name": dn, "set_type": st}))
                for fld in ("control_state", "p_min", "p_max", "control_step", "control_deadband", "curve_interp"):
                    if fld in item:
                        cur_cfg[fld] = item[fld]
                device_configs_map[(dt, dn, st)] = cur_cfg

        plan_snapshot = self._inject_realtime_step_horizon(snapshot, sim_settings)
        plan = calculate_renewable_control_plan(
            plan_snapshot,
            sim_settings,
            data_source="remote",
            snapshot_age_seconds=age_seconds,
            topology_static_context=topo_ctx,
            runtime_memory=mem_copy,
            device_configs=device_configs_map,
        )
        perf_phases = ((plan.get("performanceDiagnostics") or {}).get("phasesMs"))
        if isinstance(perf_phases, Mapping) and isinstance(plan.get("metrics"), dict):
            plan["metrics"]["performancePhasesMs"] = dict(perf_phases)
        dq = plan.get("dataQuality") if isinstance(plan.get("dataQuality"), Mapping) else {}
        metrics = plan.get("metrics") if isinstance(plan.get("metrics"), Mapping) else {}
        command_rows = list(plan.get("commandRows") or [])
        decision_detail = list(plan.get("decisionDetail") or [])
        warnings = list(plan.get("warnings") or [])

        preview_rows: List[Dict[str, Any]] = []
        changed_count = 0
        for crow in command_rows:
            cur_kw = _finite(crow.get("currentKw"))
            tgt_kw = _finite(crow.get("targetKw", crow.get("commandKw")))
            avail_kw = _finite(crow.get("weatherAvailableKw", crow.get("availableKw", crow.get("capacityKw"))))
            delta_kw = round(tgt_kw - cur_kw, 4) if (cur_kw is not None and tgt_kw is not None) else None
            changed = bool(crow.get("strategyTargetChanged"))
            if changed:
                changed_count += 1
            dev_state = str(crow.get("deviceControlState") or "closed").strip().lower()
            meta = enrich_strategy_command_meta(crow, avail_kw)
            preview_rows.append(
                {
                    "category": str(crow.get("category", "")),
                    "dev_type": str(crow.get("dev_type", "")),
                    "dev_name": str(crow.get("dev_name", "")),
                    "connection_side": str(crow.get("connectionSide", "")),
                    "control_mode": str(crow.get("mode", "")),
                    "device_control_state": dev_state,
                    "online": bool(crow.get("online", True)),
                    "commandable": bool(crow.get("commandable", False)),
                    "set_type": str(crow.get("set_type", "")),
                    "current_kw": cur_kw,
                    "available_kw": avail_kw,
                    "env_min_kw": meta["env_min_kw"],
                    "env_max_kw": meta["env_max_kw"],
                    "limit_tags": meta["limit_tags"],
                    "target_kw": tgt_kw,
                    "delta_kw": delta_kw,
                    "soc": _finite(crow.get("soc")),
                    "changed": changed,
                    "status_label": str(crow.get("statusLabel", "")),
                    "dispatch_status": "device_open" if dev_state == "open" else "preview",
                    "dispatch_message": "沙盒预演（零写库/零下发）",
                }
            )

        summary_line = str(decision_detail[0]) if decision_detail else f"沙盒预演完成（变动 {changed_count} 条）"
        preview_strategy = {
            "is_preview": True,
            "cycle": cur_cycle,
            "prev_cycle": cur_cycle if cur_cycle > 0 else None,
            "next_cycle": None,
            "latest_cycle": cur_cycle,
            "recorded_at": _now_iso(),
            "sample_timestamp": str((snapshot.get("measurement_clock") or {}).get("timestamp") or _now_iso()),
            "loop_mode": "preview",
            "auto_enabled": self.auto_enabled,
            "data_quality": str(dq.get("status", "ok")),
            "dispatch_allowed": bool(dq.get("dispatchAllowed")),
            "command_count": len(preview_rows),
            "changed_count": changed_count,
            "dispatched_count": 0,
            "summary_text": f"[沙盒预演] {summary_line}",
            "metrics": dict(metrics),
            "decision_detail": decision_detail,
            "warnings": warnings,
            "command_rows": preview_rows,
        }
        baseline = self._get_cached_latest_strategy()
        eval_res = self._build_strategy_evaluation(preview_strategy)
        preview_strategy["evaluation"] = eval_res
        return {
            "ok": True,
            "preview": preview_strategy,
            "applied_settings": _settings_to_dict(sim_settings),
            "applied_preset": preset or "custom",
            "evaluation": eval_res,
            "comparison": self._build_strategy_comparison(
                preview_strategy,
                baseline,
                candidate_label="沙盒预演",
                baseline_label=f"实时 #{baseline['cycle']}" if baseline else "实时基线",
            ),
            "island_diagnostics": self._extract_island_diagnostics(preview_strategy),
        }

    # ------------------------------------------------------------------
    # 南极极端气象与环境工况注入（内存级耦合仿真，零污染 scdfe_d.db）
    # ------------------------------------------------------------------

    def set_environment_override(
        self,
        *,
        preset: str = "custom",
        wind_speed: Any = None,
        solar_irradiance: Any = None,
        air_temperature: Any = None,
        icing_ratio: Any = None,
        load_thermal_pct: Any = None,
        recalculate: bool = True,
    ) -> Dict[str, Any]:
        """注入南极极端气象与环境工况（若处于闭环则自动安全退回开环），可选立即重算一拍 AGC 策略。"""
        p_key = str(preset or "custom").strip()
        if p_key == "scada_live":
            return self.reset_environment_override(recalculate=recalculate)

        base_tpl = dict(ANTARCTIC_ENV_PRESETS.get(p_key, {}))
        with self.lock:
            raw_env = dict(self._raw_environment)
            cur_ov = dict(self._env_override)

        def _pick(user_val: Any, fld: str, fallback: float, lo: float, hi: float) -> float:
            fv = _finite(user_val)
            if fv is None and fld in base_tpl:
                fv = _finite(base_tpl[fld])
            if fv is None and cur_ov.get("enabled"):
                fv = _finite(cur_ov.get(fld))
            if fv is None:
                fv = _finite(raw_env.get(fld))
            if fv is None:
                fv = fallback
            return max(lo, min(hi, float(fv)))

        ws = _pick(wind_speed, "wind_speed", 10.0, 0.0, 50.0)
        irr = _pick(solar_irradiance, "solar_irradiance", 300.0, 0.0, 1400.0)
        temp = _pick(air_temperature, "air_temperature", -15.0, -70.0, 35.0)
        icing = _pick(icing_ratio, "icing_ratio", 0.0, 0.0, 0.6)
        load_pct = _pick(load_thermal_pct, "load_thermal_pct", 0.0, -30.0, 80.0)

        reverted_open = False
        auto_now = False
        with self.lock:
            self._env_override = {
                "enabled": True,
                "preset": p_key if p_key in ANTARCTIC_ENV_PRESETS else "custom",
                "wind_speed": round(ws, 2),
                "solar_irradiance": round(irr, 1),
                "air_temperature": round(temp, 1),
                "icing_ratio": round(icing, 3),
                "load_thermal_pct": round(load_pct, 1),
            }
            if self.loop_mode == "closed":
                self.loop_mode = "open"
                auto_now = self.auto_enabled
                reverted_open = True
        if reverted_open:
            self.store.save_control_mode("open", auto_now)

        self.refresh_telemetry()
        self.store.append_runtime_log(
            level="warn" if reverted_open else "info",
            log_type="environment",
            target=f"南极工况注入 ({self._env_override['preset']})",
            result="已生效（自动退开环）" if reverted_open else "已生效",
            summary=f"风速 {ws:.1f}m/s, 辐照 {irr:.0f}W/m², 气温 {temp:.1f}°C, 覆冰 {icing*100:.0f}%, 供暖负荷 {load_pct:+.0f}%",
        )
        ctrl = self.run_control_cycle(trigger="env_sim") if recalculate else self.get_agc_control_payload()
        return {
            "ok": True,
            "reverted_to_open": reverted_open,
            "control": ctrl,
            "antarctic_coupling": ctrl.get("antarctic_coupling"),
        }

    def reset_environment_override(self, *, recalculate: bool = True) -> Dict[str, Any]:
        """恢复 SCADA 实时实测气象与负荷数据源。"""
        with self.lock:
            self._env_override = {"enabled": False, "preset": "scada_live"}
        self.refresh_telemetry()
        self.store.append_runtime_log(
            level="info",
            log_type="environment",
            target="SCADA 实时气象",
            result="已恢复实测",
            summary="已退出南极人工环境工况覆盖，恢复实时数据库遥测输入",
        )
        ctrl = self.run_control_cycle(trigger="manual") if recalculate else self.get_agc_control_payload()
        return {
            "ok": True,
            "control": ctrl,
            "antarctic_coupling": ctrl.get("antarctic_coupling"),
        }

    # ------------------------------------------------------------------
    # 控制参数、模式、启停与人工四遥操作
    # ------------------------------------------------------------------

    def set_auto_enabled(self, enabled: bool) -> Dict[str, Any]:
        with self.lock:
            self.auto_enabled = bool(enabled)
            if self.auto_enabled:
                self._last_control_monotonic = time.monotonic()
            self._status_text = "实时自动控制运行中" if self.auto_enabled else "实时自动控制已停止"
            cur_mode = self.loop_mode
            cur_auto = self.auto_enabled
        self.store.save_control_mode(cur_mode, cur_auto)
        self.store.append_control_log(
            level="info",
            event_type="state",
            cycle=self._last_cycle,
            subject="AGC 自动控制",
            summary="已启动自动控制循环" if enabled else "已停止自动控制循环",
        )
        self.store.append_runtime_log(
            level="info",
            log_type="agc_control",
            target="AGC 自动控制",
            result="运行中" if enabled else "已停止",
            summary="启动实时自动控制" if enabled else "停止实时自动控制",
        )
        if enabled:
            return self.run_control_cycle(trigger="auto")
        return self.get_agc_control_payload()

    def set_loop_mode(self, loop_mode: str) -> Dict[str, Any]:
        normalized = "closed" if str(loop_mode).strip().lower() == "closed" else "open"
        reset_sim = False
        with self.lock:
            self.loop_mode = normalized
            if normalized == "closed" and self._env_override.get("enabled"):
                self._env_override = {"enabled": False, "preset": "scada_live"}
                reset_sim = True
            cur_auto = self.auto_enabled
        self.store.save_control_mode(normalized, cur_auto)
        if reset_sim:
            self.refresh_telemetry()
        label = "闭环控制（允许下发四遥）" if normalized == "closed" else "开环控制（仅计算不下发）"
        self.store.append_control_log(
            level="warn" if normalized == "closed" else "info",
            event_type="mode",
            cycle=self._last_cycle,
            subject="控制方式切换",
            summary=f"已切换为 {label}",
        )
        self.store.append_runtime_log(
            level="warn" if normalized == "closed" else "info",
            log_type="agc_control",
            target="控制方式",
            result="闭环" if normalized == "closed" else "开环",
            summary=f"切换为 {label}",
        )
        return self.get_agc_control_payload()

    def update_control_parameters(
        self,
        params: Mapping[str, Any],
        preset: str = "custom",
    ) -> Dict[str, Any]:
        """校验并持久化 AGC 控制参数（含储能充放电降额曲线）。"""
        with self.lock:
            if preset in STRATEGY_PRESETS and not params:
                merged = RenewableControlSettings().updated(STRATEGY_PRESETS[preset])
            else:
                merged = self.settings.updated(dict(params))
            merged.validate()
            self.settings = merged
            self.preset = str(preset or "custom")
            saved_preset = self.preset
            serialized = _settings_to_dict(merged)
        self.store.save_control_parameters(serialized, preset=saved_preset)
        self.store.append_control_log(
            level="info",
            event_type="settings",
            cycle=self._last_cycle,
            subject="控制参数更新",
            summary=f"已保存控制参数（方案：{saved_preset}，周期 {merged.interval_seconds}s）",
        )
        self.store.append_runtime_log(
            level="info",
            log_type="parameters",
            target="AGC 控制参数",
            result="已保存",
            summary=f"更新策略参数（方案 {saved_preset}）",
        )
        return self.get_agc_control_payload()

    def update_runtime_settings(
        self,
        *,
        backend: Optional[Mapping[str, Any]] = None,
        web: Optional[Mapping[str, Any]] = None,
        reset_scope: str = "",
    ) -> Dict[str, Any]:
        if reset_scope == "backend":
            backend = dict(DEFAULT_BACKEND_RUNTIME_SETTINGS)
        elif reset_scope == "web":
            web = dict(DEFAULT_WEB_RUNTIME_SETTINGS)
        saved = self.store.save_runtime_settings(backend=backend, web=web)
        with self.lock:
            self.runtime_settings = saved
        self.store.append_runtime_log(
            level="info",
            log_type="parameters",
            target="运行参数",
            result="已保存",
            summary="更新后台/Web 运行参数",
        )
        return saved

    def execute_manual_command(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str,
        value: Any,
    ) -> Dict[str, Any]:
        """执行人工遥控（YK）或遥调（YT）指令并写入审计数据库。"""
        is_yk = set_type in {"run_stat", "closed_status", "start_stop"}
        if is_yk:
            if isinstance(value, str):
                sv = value.strip().lower()
                if sv in {"1", "true", "on", "yes"}:
                    parsed_val: Any = 1
                elif sv in {"0", "false", "off", "no"}:
                    parsed_val = 0
                else:
                    fv = _finite(sv)
                    if fv is None:
                        raise ValueError("遥控控制值无效")
                    parsed_val = 1 if int(round(fv)) != 0 else 0
            else:
                fv = _finite(value)
                if fv is None and not isinstance(value, bool):
                    raise ValueError("遥控控制值无效")
                parsed_val = int(bool(value)) if isinstance(value, bool) else (1 if int(round(float(fv))) != 0 else 0)
        else:
            fv = _finite(value)
            if fv is None:
                raise ValueError("遥调控制值必须为有效有限数值")
            parsed_val = float(fv)
            pt_chk = self.adapter.resolve_control_point(dev_type, dev_name, set_type)
            if pt_chk is not None:
                if pt_chk.eng_min is not None and parsed_val < pt_chk.eng_min - 1e-6:
                    raise ValueError(f"{dev_name} 遥调值 ({parsed_val}) 低于工程下限 ({pt_chk.eng_min})")
                if pt_chk.eng_max is not None and parsed_val > pt_chk.eng_max + 1e-6:
                    raise ValueError(f"{dev_name} 遥调值 ({parsed_val}) 超出工程上限 ({pt_chk.eng_max})")

        # 读取当前量测值
        measured_val: Optional[float] = None
        with self.lock:
            snap = self._last_snapshot or {}
            for m in snap.get("measurements", {}).get("scada", []):
                if m.get("dev_type") == dev_type and m.get("dev_name") == dev_name:
                    mt = str(m.get("meas_type", ""))
                    if (is_yk and mt in {"RUN_STAT", "CLOSED_STATUS"}) or (
                        not is_yk and mt in {"P_GEN", "P_LOAD", "P_AC", "P_DC"}
                    ):
                        measured_val = _finite(m.get("value"))
                        break

        ok, status, msg, pt, cmd_time_ms = self.adapter.write_scdfe_d_command(
            dev_type, dev_name, set_type, parsed_val
        )
        now_iso = _now_iso()
        now_ms = int(round(time.time() * 1000))
        record = {
            "issued_at": now_iso,
            "epoch_ms": now_ms,
            "cycle": self._last_cycle,
            "origin": "manual",
            "kind": pt.kind if pt else ("yk" if is_yk else "yt"),
            "dev_type": dev_type,
            "dev_name": dev_name,
            "set_type": set_type,
            "measured_value": measured_val,
            "command_value": float(parsed_val),
            "rtu_id": pt.rtu_id if pt else None,
            "pnt_no": pt.pnt_no if pt else None,
            "status": status,
            "message": msg,
            "cmd_time_ms": cmd_time_ms,
        }
        inserted_ids = self.store.append_command_records([record])
        rec_id = inserted_ids[0] if inserted_ids else 0
        record["id"] = rec_id
        with self.lock:
            self._latest_manual_commands[(dev_type, dev_name, set_type)] = record
        if ok and status == "pending" and pt is not None and pt.scdfe_table and pt.scdfe_col:
            self._register_pending_ack(
                {
                    "slot": (pt.scdfe_table, int(pt.scdfe_idx), pt.scdfe_col),
                    "record_id": rec_id,
                    "cycle": self._last_cycle,
                    "origin": "manual",
                    "kind": pt.kind,
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "set_type": set_type,
                    "value": parsed_val,
                    "cmd_time_ms": int(cmd_time_ms or now_ms),
                    "submitted_mono": time.monotonic(),
                }
            )
        self.store.append_runtime_log(
            level="info" if ok else "warn",
            log_type="manual_command",
            target=f"{dev_name} ({set_type})",
            result="待回执" if status == "pending" else ("已下发" if ok else status),
            summary=f"人工{'遥控' if is_yk else '遥调'} = {parsed_val}｜{msg}",
        )
        return {"ok": ok, "record": record, "message": msg}

    # ------------------------------------------------------------------
    # 前端视图聚合载荷构造
    # ------------------------------------------------------------------

    def get_snapshot_payload(
        self,
        *,
        include_static: bool = False,
        lite: bool = False,
        since_cycle: Optional[int] = None,
        since_rev: Optional[int] = None,
    ) -> Dict[str, Any]:
        latest_strategy = self._get_cached_latest_strategy()
        latest_eval = self._build_strategy_evaluation(latest_strategy)
        pending_cnt = self._pending_ack_count()
        with self.lock:
            snap = self._last_snapshot or {}
            scada_list = (snap.get("measurements") or {}).get("scada") or []
            valid_meas_cnt = sum(1 for x in scada_list if int(x.get("valid", 0)) == 1)
            strategy_unchanged = bool(
                since_cycle is not None
                and int(since_cycle) == self._last_cycle
                and (since_rev is None or int(since_rev) == self._strategy_revision)
            )
            coupling = compute_antarctic_coupling(
                self._raw_environment or snap.get("environment") or {},
                self._env_override,
                base_load_kw=self._raw_base_load_kw,
            )
            worker_ok = bool(self._worker_thread is not None and self._worker_thread.is_alive())
            ack_ok = bool(self._ack_watcher_thread is not None and self._ack_watcher_thread.is_alive())
            payload: Dict[str, Any] = {
                "model": snap.get("model", self.adapter.model_meta),
                "clock": snap.get("clock", {}),
                "measurement_clock": snap.get("measurement_clock", {}),
                "environment": snap.get("environment", {}),
                "antarctic_coupling": coupling,
                "devices": [] if lite else snap.get("devices", []),
                "device_states": snap.get("device_states", []),
                "measurements": (
                    {"scada": [], "total_count": len(scada_list), "valid_count": valid_meas_cnt}
                    if lite
                    else snap.get("measurements", {"scada": []})
                ),
                "static_meta": snap.get("static_meta", {}),
                "agc_status": {
                    "auto_enabled": self.auto_enabled,
                    "loop_mode": self.loop_mode,
                    "cycle": self._last_cycle,
                    "strategy_revision": self._strategy_revision,
                    "status_text": self._status_text,
                    "last_calculated_at": self._last_calculated_at,
                    "last_dispatched_at": self._last_dispatched_at,
                    "scada_error": self._last_scada_error,
                    "age_seconds": round(self._last_age_seconds, 2),
                    "agc_db": str(self.store.path),
                    "command_channel": "scdfe_d",
                    "pending_ack_count": pending_cnt,
                    "consecutive_ack_failures": self._consecutive_ack_failures,
                    "channel_alarm": self._channel_alarm_text,
                    "valid_meas_count": valid_meas_cnt,
                    "worker_alive": worker_ok,
                    "ack_watcher_alive": ack_ok,
                },
                "evaluation": latest_eval,
                "strategy_unchanged": strategy_unchanged,
                "latest_strategy": None if strategy_unchanged else latest_strategy,
                "runtime_settings": self.runtime_settings,
            }
            if include_static:
                payload["device_parameters"] = snap.get("device_parameters", {})
                payload["definitions"] = {
                    "control_list": (snap.get("definitions") or {}).get("control_list", []),
                }
        return payload

    def _build_strategy_evaluation(self, strategy: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """构造控制周期五维综合评价对象（绿电消纳、燃油替代与低碳、平衡与求解性能、安全裕度、量化评分）。"""
        if not strategy:
            return {
                "ready": False,
                "score": None,
                "grade": "--",
                "status": "idle",
                "renewable": {},
                "diesel_carbon": {},
                "safety": {},
                "solver": {},
            }
        m = strategy.get("metrics") if isinstance(strategy.get("metrics"), Mapping) else {}
        crows = strategy.get("command_rows") if isinstance(strategy.get("command_rows"), list) else []

        def _f(*keys: str, default: float = 0.0) -> float:
            for k in keys:
                v = _finite(m.get(k))
                if v is not None:
                    return float(v)
            return default

        def _f_opt(*keys: str) -> Optional[float]:
            for k in keys:
                v = _finite(m.get(k))
                if v is not None:
                    return float(v)
            return None

        load_kw = max(0.0, _f("totalLoadKw", "loadKw"))
        ren_cur = (
            _f_opt("totalRenewableCurrentKw", "renewableCurrentKw")
            if _f_opt("totalRenewableCurrentKw", "renewableCurrentKw") is not None
            else (_f("acRenewableCurrentKw") + _f("dcRenewableCurrentKw"))
        )
        ren_tgt = (
            _f_opt("totalRenewableTargetKw", "renewableTarget")
            if _f_opt("totalRenewableTargetKw", "renewableTarget") is not None
            else (_f("acRenewableTargetKw") + _f("dcRenewableTargetKw"))
        )
        ren_max = max(
            ren_cur,
            ren_tgt,
            _f_opt("totalRenewableMaxAvailableKw", "renewableMaxAvailableKw", "availableRenewable")
            if _f_opt("totalRenewableMaxAvailableKw", "renewableMaxAvailableKw", "availableRenewable") is not None
            else (_f("acRenewableMaxAvailableKw") + _f("dcRenewableMaxAvailableKw")),
        )
        curtail_kw = max(0.0, _f_opt("curtailKw") if _f_opt("curtailKw") is not None else max(0.0, ren_max - ren_tgt))

        cur_util_pct = (min(1.0, ren_cur / ren_max) * 100.0) if ren_max > 0.05 else 100.0
        tgt_util_pct = (min(1.0, ren_tgt / ren_max) * 100.0) if ren_max > 0.05 else 100.0
        curtail_pct = max(0.0, 100.0 - tgt_util_pct) if ren_max > 0.05 else 0.0

        el_cur = max(0.0, _f("electrolyzerCurrentKw"))
        el_tgt = max(0.0, _f("electrolyzerTargetKw"))
        fc_cur = max(0.0, _f("fuelCellCurrentKw"))
        fc_tgt = max(0.0, _f("fuelCellTargetKw"))

        eff_load_cur = max(0.0, load_kw + el_cur)
        eff_load_tgt = max(0.0, load_kw + el_tgt)
        cur_green_pct = min(100.0, ((ren_cur + fc_cur) / eff_load_cur) * 100.0) if eff_load_cur > 0.1 else 0.0
        tgt_green_pct = min(100.0, ((ren_tgt + fc_tgt) / eff_load_tgt) * 100.0) if eff_load_tgt > 0.1 else 0.0

        ch_safety_curtail = _f("renewableChargeSafetyCurtailDeliveredKw", "renewableChargeSafetyCurtailRequiredKw")
        diesel_guard_curtail = _f("renewableDieselGuardCurtailRequestKw")
        high_soc_curtail = _f("highSocRequiredCurtailKw")
        if curtail_kw <= 0.1:
            curtail_reason = "none"
        elif ch_safety_curtail > 0.1 or bool(m.get("storageChargeDeratingActive")):
            curtail_reason = "soc_charge_derating"
        elif diesel_guard_curtail > 0.1 or bool(m.get("renewableRaiseBlockedByDieselGuard")):
            curtail_reason = "diesel_min_guard"
        elif high_soc_curtail > 0.1 or bool(m.get("socAboveUpperDeadband")):
            curtail_reason = "high_soc_limit"
        else:
            curtail_reason = "ramp_or_converter_limit"

        diesel_cur = max(0.0, _f("totalDieselCurrentKw", "dieselCurrentKw"))
        diesel_tgt = max(0.0, _f("totalDieselTargetKw", "dieselTargetKw"))
        diesel_min = max(0.0, _f("totalDieselMinKw", "dieselMinKw"))
        diesel_cap = max(diesel_tgt, _f("dieselCapacityKw"))
        diesel_margin = diesel_tgt - diesel_min
        diesel_violation = max(0.0, _f("dieselPredictedViolationKw"))

        # 南极高寒柴油机典型比油耗 0.245 L/kWh，CO2 排放因子 2.63 kg/L
        clean_gen_kw = max(0.0, ren_tgt + fc_tgt)
        fuel_saved_lph = clean_gen_kw * 0.245
        co2_avoided_kgph = fuel_saved_lph * 2.63
        step_fuel_delta_lph = (diesel_cur - diesel_tgt) * 0.245

        st_cur = _f_opt("totalStorageCurrentKw", "storageCurrentKw")
        if st_cur is None:
            st_cur = _f("acStorageCurrentKw") + _f("dcStorageCurrentKw")
        st_tgt = _f_opt("totalStorageTargetKw", "storageTarget")
        if st_tgt is None:
            st_tgt = _f("acStorageTargetKw") + _f("dcStorageTargetKw")
        st_soc_raw = _f_opt("totalStorageSoc", "storageSoc")
        st_soc_pct = round(st_soc_raw * 100.0, 1) if st_soc_raw is not None else None
        soc_lo = _f("storageSocLowerLimit", default=0.1)
        soc_hi = _f("storageSocUpperLimit", default=0.9)

        acdc_cur = _f("acdcCurrentKw")
        acdc_tgt = _f("acdcTargetKw")
        acdc_cap = max(abs(acdc_tgt), _f("converterRatedCapacityKw"))
        acdc_load_pct = round((abs(acdc_tgt) / acdc_cap) * 100.0, 1) if acdc_cap > 0.1 else 0.0

        h2_soc_raw = _f_opt("hydrogenStorageSoc")
        h2_soc_pct = round(h2_soc_raw * 100.0, 1) if h2_soc_raw is not None else None
        h2_press = _f_opt("hydrogenStoragePressureMpa")
        h2_lo = _f_opt("hydrogenStoragePressureLowGuardMpa")
        h2_hi = _f_opt("hydrogenStoragePressureHighGuardMpa")

        isl_diag = self._extract_island_diagnostics(strategy)
        max_bal_delta = float(isl_diag.get("max_balance_delta_kw") or 0.0)
        unserved_kw = max(0.0, _f("unservedKw"))
        surplus_kw = max(0.0, _f("surplusKw"))

        phases_raw = m.get("performancePhasesMs") if isinstance(m.get("performancePhasesMs"), Mapping) else {}
        solve_ms = _finite(phases_raw.get("optimizationSolveMs"))
        if solve_ms is None:
            solve_ms = float(isl_diag.get("solve_ms") or 0.0)
        topo_ms = _finite(phases_raw.get("topologyAnalysisMs")) or 0.0
        build_ms = _finite(phases_raw.get("optimizationBuildMs")) or 0.0
        total_ms = _finite(phases_raw.get("planTotalMs")) or max(solve_ms + topo_ms + build_ms, solve_ms)

        deadband_cnt = 0
        sat_cnt = 0
        open_cnt = 0
        track_cnt = 0
        for r in crows:
            tags = r.get("limit_tags") or []
            st_lbl = str(r.get("status_label") or "")
            d_st = str(r.get("device_control_state") or "closed")
            if d_st == "open":
                open_cnt += 1
            elif d_st == "track":
                track_cnt += 1
            if "死区保持" in tags or "死区内保持" in st_lbl:
                deadband_cnt += 1
            if "饱和锁顶" in tags:
                sat_cnt += 1

        # 客观工程量化评分（100 分制）
        score = 100.0
        dq_str = str(strategy.get("data_quality") or "ok").lower()
        disp_ok = bool(strategy.get("dispatch_allowed", True))
        if dq_str != "ok" or not disp_ok:
            score -= 35.0
        if not isl_diag.get("all_success", True):
            score -= 25.0
        if unserved_kw > 0.1:
            score -= min(30.0, 10.0 + unserved_kw * 0.5)
        if max_bal_delta > 0.2:
            score -= min(22.0, (max_bal_delta - 0.2) * 3.0)
        if curtail_pct > 1.0:
            score -= min(15.0, curtail_pct * 0.22)
        if diesel_violation > 0.1:
            score -= min(15.0, 5.0 + diesel_violation * 0.5)
        if st_soc_raw is not None and (st_soc_raw < soc_lo - 0.01 or st_soc_raw > soc_hi + 0.01):
            score -= 10.0
        score = round(max(0.0, min(100.0, score)), 1)
        grade = "A" if score >= 90.0 else ("B" if score >= 75.0 else ("C" if score >= 60.0 else "D"))
        eval_status = "ok" if score >= 82.0 else ("warn" if score >= 60.0 else "danger")

        return {
            "ready": True,
            "score": score,
            "grade": grade,
            "status": eval_status,
            "renewable": {
                "load_kw": round(load_kw, 2),
                "max_available_kw": round(ren_max, 2),
                "current_kw": round(ren_cur, 2),
                "target_kw": round(ren_tgt, 2),
                "delta_kw": round(ren_tgt - ren_cur, 2),
                "cur_utilization_pct": round(cur_util_pct, 1),
                "tgt_utilization_pct": round(tgt_util_pct, 1),
                "utilization_gain_pct": round(tgt_util_pct - cur_util_pct, 1),
                "cur_green_share_pct": round(cur_green_pct, 1),
                "tgt_green_share_pct": round(tgt_green_pct, 1),
                "green_share_gain_pct": round(tgt_green_pct - cur_green_pct, 1),
                "curtail_kw": round(curtail_kw, 2),
                "curtail_pct": round(curtail_pct, 1),
                "curtail_reason": curtail_reason,
            },
            "diesel_carbon": {
                "diesel_current_kw": round(diesel_cur, 2),
                "diesel_target_kw": round(diesel_tgt, 2),
                "diesel_delta_kw": round(diesel_tgt - diesel_cur, 2),
                "diesel_min_kw": round(diesel_min, 2),
                "diesel_capacity_kw": round(diesel_cap, 2),
                "diesel_margin_kw": round(diesel_margin, 2),
                "clean_gen_kw": round(clean_gen_kw, 2),
                "fuel_saved_lph": round(fuel_saved_lph, 2),
                "co2_avoided_kgph": round(co2_avoided_kgph, 2),
                "step_fuel_delta_lph": round(step_fuel_delta_lph, 2),
            },
            "safety": {
                "storage_current_kw": round(st_cur, 2),
                "storage_target_kw": round(st_tgt, 2),
                "storage_delta_kw": round(st_tgt - st_cur, 2),
                "storage_soc_pct": st_soc_pct,
                "soc_min_pct": round(soc_lo * 100.0, 1),
                "soc_max_pct": round(soc_hi * 100.0, 1),
                "soc_region": str(m.get("storageSocRegion") or "normal"),
                "charge_derating_active": bool(m.get("storageChargeDeratingActive")),
                "charge_derating_pct": round((_f("storageChargeDeratingFactor", default=1.0)) * 100.0, 1),
                "discharge_derating_active": bool(m.get("storageDischargeDeratingActive")),
                "discharge_derating_pct": round((_f("storageDischargeDeratingFactor", default=1.0)) * 100.0, 1),
                "acdc_current_kw": round(acdc_cur, 2),
                "acdc_target_kw": round(acdc_tgt, 2),
                "acdc_capacity_kw": round(acdc_cap, 2),
                "acdc_load_pct": acdc_load_pct,
                "electrolyzer_current_kw": round(el_cur, 2),
                "electrolyzer_target_kw": round(el_tgt, 2),
                "fuel_cell_current_kw": round(fc_cur, 2),
                "fuel_cell_target_kw": round(fc_tgt, 2),
                "hydrogen_soc_pct": h2_soc_pct,
                "hydrogen_pressure_mpa": round(h2_press, 3) if h2_press is not None else None,
                "hydrogen_low_guard_mpa": round(h2_lo, 3) if h2_lo is not None else None,
                "hydrogen_high_guard_mpa": round(h2_hi, 3) if h2_hi is not None else None,
            },
            "solver": {
                "island_count": int(isl_diag.get("island_count") or 1),
                "all_success": bool(isl_diag.get("all_success", True)),
                "max_balance_delta_kw": round(max_bal_delta, 3),
                "unserved_kw": round(unserved_kw, 2),
                "surplus_kw": round(surplus_kw, 2),
                "total_device_count": len(crows),
                "changed_device_count": int(strategy.get("changed_count") or 0),
                "deadband_hold_count": deadband_cnt,
                "saturated_lock_count": sat_cnt,
                "track_device_count": track_cnt,
                "open_device_count": open_cnt,
                "topology_ms": round(topo_ms, 2),
                "build_ms": round(build_ms, 2),
                "solve_ms": round(solve_ms, 2),
                "total_ms": round(total_ms, 2),
            },
        }

    def _build_strategy_comparison(
        self,
        candidate: Optional[Mapping[str, Any]],
        baseline: Optional[Mapping[str, Any]],
        *,
        candidate_label: str = "候选方案",
        baseline_label: str = "实时基线",
    ) -> Optional[Dict[str, Any]]:
        """生成两个控制策略快照之间的关键评价差值与逐台设备基准目标映射。"""
        if not candidate or not baseline:
            return None
        ev_c = candidate.get("evaluation") or self._build_strategy_evaluation(candidate)
        ev_b = baseline.get("evaluation") or self._build_strategy_evaluation(baseline)
        if not ev_c.get("ready") or not ev_b.get("ready"):
            return None

        rc, rb = ev_c["renewable"], ev_b["renewable"]
        dc, db = ev_c["diesel_carbon"], ev_b["diesel_carbon"]
        sc, sb = ev_c["safety"], ev_b["safety"]
        slc, slb = ev_c["solver"], ev_b["solver"]

        base_targets: Dict[str, Dict[str, Any]] = {}
        for r in baseline.get("command_rows") or []:
            dt = str(r.get("dev_type") or "")
            dn = str(r.get("dev_name") or "")
            st = str(r.get("set_type") or ("p_ac_set" if dt == "DCACConverter" else "p_set"))
            base_targets[f"{dt}::{dn}::{st}"] = {
                "target_kw": _finite(r.get("target_kw")),
                "current_kw": _finite(r.get("current_kw")),
                "changed": bool(r.get("changed")),
            }

        diff_dev_cnt = 0
        for r in candidate.get("command_rows") or []:
            dt = str(r.get("dev_type") or "")
            dn = str(r.get("dev_name") or "")
            st = str(r.get("set_type") or ("p_ac_set" if dt == "DCACConverter" else "p_set"))
            b_item = base_targets.get(f"{dt}::{dn}::{st}")
            c_tgt = _finite(r.get("target_kw"))
            b_tgt = b_item["target_kw"] if b_item else None
            if c_tgt is not None and b_tgt is not None and abs(c_tgt - b_tgt) > 0.05:
                diff_dev_cnt += 1

        return {
            "candidate_label": candidate_label,
            "baseline_label": baseline_label,
            "baseline_cycle": baseline.get("cycle"),
            "diff_device_count": diff_dev_cnt,
            "deltas": {
                "score": round(float(ev_c["score"] or 0) - float(ev_b["score"] or 0), 1),
                "utilization_pct": round(rc["tgt_utilization_pct"] - rb["tgt_utilization_pct"], 1),
                "green_share_pct": round(rc["tgt_green_share_pct"] - rb["tgt_green_share_pct"], 1),
                "renewable_target_kw": round(rc["target_kw"] - rb["target_kw"], 2),
                "curtail_kw": round(rc["curtail_kw"] - rb["curtail_kw"], 2),
                "diesel_target_kw": round(dc["diesel_target_kw"] - db["diesel_target_kw"], 2),
                "fuel_saved_lph": round(dc["fuel_saved_lph"] - db["fuel_saved_lph"], 2),
                "storage_target_kw": round(sc["storage_target_kw"] - sb["storage_target_kw"], 2),
                "acdc_target_kw": round(sc["acdc_target_kw"] - sb["acdc_target_kw"], 2),
                "electrolyzer_target_kw": round(sc["electrolyzer_target_kw"] - sb["electrolyzer_target_kw"], 2),
                "balance_delta_kw": round(slc["max_balance_delta_kw"] - slb["max_balance_delta_kw"], 3),
                "changed_count": int(slc["changed_device_count"] - slb["changed_device_count"]),
            },
            "baseline_targets": base_targets,
        }

    def compare_control_scenarios(
        self,
        *,
        custom_settings: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """在同一帧实时遥测快照上无副作用横向对比多套控制参数方案（当前/待试 vs 标准 vs 激进消纳 vs 保守保护）。"""
        snapshot = self.refresh_telemetry()
        with self.lock:
            cur_settings = self.settings
            cur_preset = self.preset
            age_seconds = self._last_age_seconds
            topo_ctx = self._topology_ctx
            base_mem = copy.deepcopy(self._runtime_memory)
            env_ov = dict(self._env_override)
            raw_env = dict(self._raw_environment)
            raw_load = self._raw_base_load_kw

        coupling = compute_antarctic_coupling(raw_env, env_ov, base_load_kw=raw_load)
        device_configs_map = self._apply_antarctic_coupling_to_device_configs(
            self._load_effective_device_configs_map(), coupling
        )

        active_settings = cur_settings.updated(dict(custom_settings)) if custom_settings else cur_settings
        active_settings.validate()

        sampled_ts = str((snapshot.get("measurement_clock") or {}).get("timestamp") or "")
        dev_cfg_sig = hash(
            tuple(
                sorted(
                    (
                        str(k),
                        str(v.get("control_state") if isinstance(v, Mapping) else getattr(v, "control_state", "")),
                        str(v.get("p_min") if isinstance(v, Mapping) else getattr(v, "p_min", "")),
                        str(v.get("p_max") if isinstance(v, Mapping) else getattr(v, "p_max", "")),
                    )
                    for k, v in device_configs_map.items()
                )
            )
        )
        cache_key = (
            sampled_ts,
            json.dumps(_settings_to_dict(active_settings), sort_keys=True, ensure_ascii=False),
            json.dumps(env_ov, sort_keys=True, ensure_ascii=False),
            len(device_configs_map),
            dev_cfg_sig,
        )
        now_mono = time.monotonic()
        cached_cmp = getattr(self, "_compare_cache", None)
        if cached_cmp is not None and cached_cmp[0] == cache_key and (now_mono - cached_cmp[1]) < 2.0:
            return copy.deepcopy(cached_cmp[2])

        scenario_defs: List[Tuple[str, str, RenewableControlSettings]] = [
            ("current", custom_settings and "custom" or cur_preset, active_settings),
            ("standard", "standard", RenewableControlSettings().updated(STRATEGY_PRESETS["standard"])),
            (
                "aggressive_renewable",
                "aggressive_renewable",
                RenewableControlSettings().updated(STRATEGY_PRESETS["aggressive_renewable"]),
            ),
            (
                "conservative_protection",
                "conservative_protection",
                RenewableControlSettings().updated(STRATEGY_PRESETS["conservative_protection"]),
            ),
        ]

        scenarios_out: List[Dict[str, Any]] = []
        dev_rows_acc: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        dev_order: List[Tuple[str, str, str]] = []
        ref_eval: Optional[Dict[str, Any]] = None
        solved_by_sig: Dict[str, Dict[str, Any]] = {}

        for sc_key, sc_preset, sc_settings in scenario_defs:
            sc_sig = json.dumps(_settings_to_dict(sc_settings), sort_keys=True, ensure_ascii=False)
            if sc_sig in solved_by_sig:
                plan = solved_by_sig[sc_sig]
            else:
                plan_snap = self._inject_realtime_step_horizon(snapshot, sc_settings)
                plan = calculate_renewable_control_plan(
                    plan_snap,
                    sc_settings,
                    data_source="remote",
                    snapshot_age_seconds=age_seconds,
                    topology_static_context=topo_ctx,
                    runtime_memory=copy.deepcopy(base_mem),
                    device_configs=device_configs_map,
                )
                solved_by_sig[sc_sig] = plan
            perf_phases = ((plan.get("performanceDiagnostics") or {}).get("phasesMs"))
            if isinstance(perf_phases, Mapping) and isinstance(plan.get("metrics"), dict):
                plan["metrics"]["performancePhasesMs"] = dict(perf_phases)
            crows = list(plan.get("commandRows") or [])
            dq = plan.get("dataQuality") if isinstance(plan.get("dataQuality"), Mapping) else {}
            norm_rows: List[Dict[str, Any]] = []
            changed_cnt = 0
            for crow in crows:
                dt = str(crow.get("dev_type", ""))
                dn = str(crow.get("dev_name", ""))
                st = str(crow.get("set_type") or ("p_ac_set" if dt == "DCACConverter" else "p_set"))
                cur_kw = _finite(crow.get("currentKw"))
                tgt_kw = _finite(crow.get("targetKw", crow.get("commandKw")))
                avail_kw = _finite(crow.get("weatherAvailableKw", crow.get("availableKw", crow.get("capacityKw"))))
                chg = bool(crow.get("strategyTargetChanged"))
                if chg:
                    changed_cnt += 1
                meta = enrich_strategy_command_meta(crow, avail_kw)
                norm_rows.append(
                    {
                        "category": str(crow.get("category", "")),
                        "dev_type": dt,
                        "dev_name": dn,
                        "set_type": st,
                        "device_control_state": str(crow.get("deviceControlState") or "closed"),
                        "current_kw": cur_kw,
                        "available_kw": avail_kw,
                        "target_kw": tgt_kw,
                        "changed": chg,
                        "limit_tags": meta["limit_tags"],
                        "status_label": str(crow.get("statusLabel", "")),
                    }
                )
                d_key = (dt, dn, st)
                if d_key not in dev_rows_acc:
                    dev_order.append(d_key)
                    dev_rows_acc[d_key] = {
                        "category": str(crow.get("category", "")),
                        "dev_type": dt,
                        "dev_name": dn,
                        "set_type": st,
                        "current_kw": cur_kw,
                        "available_kw": avail_kw,
                        "targets": {},
                    }
                dev_rows_acc[d_key]["targets"][sc_key] = round(tgt_kw, 2) if tgt_kw is not None else None

            strat_like = {
                "data_quality": str(dq.get("status", "ok")),
                "dispatch_allowed": bool(dq.get("dispatchAllowed", True)),
                "changed_count": changed_cnt,
                "metrics": plan.get("metrics") or {},
                "command_rows": norm_rows,
            }
            ev = self._build_strategy_evaluation(strat_like)
            if ref_eval is None:
                ref_eval = ev
            vs_cur = None
            if ref_eval is not None and sc_key != "current":
                vs_cur = {
                    "score": round(float(ev["score"] or 0) - float(ref_eval["score"] or 0), 1),
                    "utilization_pct": round(
                        ev["renewable"]["tgt_utilization_pct"] - ref_eval["renewable"]["tgt_utilization_pct"], 1
                    ),
                    "curtail_kw": round(ev["renewable"]["curtail_kw"] - ref_eval["renewable"]["curtail_kw"], 2),
                    "diesel_target_kw": round(
                        ev["diesel_carbon"]["diesel_target_kw"] - ref_eval["diesel_carbon"]["diesel_target_kw"], 2
                    ),
                    "storage_target_kw": round(
                        ev["safety"]["storage_target_kw"] - ref_eval["safety"]["storage_target_kw"], 2
                    ),
                    "fuel_saved_lph": round(
                        ev["diesel_carbon"]["fuel_saved_lph"] - ref_eval["diesel_carbon"]["fuel_saved_lph"], 2
                    ),
                }
            scenarios_out.append(
                {
                    "key": sc_key,
                    "preset": sc_preset,
                    "settings_brief": {
                        "step_coefficient": sc_settings.step_coefficient,
                        "storage_step_ratio": sc_settings.storage_step_ratio,
                        "soc_deadband": sc_settings.soc_deadband,
                        "curtail_weight": sc_settings.optimization_renewable_curtailment_weight,
                        "diesel_weight": sc_settings.optimization_diesel_output_weight,
                    },
                    "evaluation": ev,
                    "vs_current": vs_cur,
                }
            )

        matrix_rows: List[Dict[str, Any]] = []
        for d_key in dev_order:
            entry = dev_rows_acc[d_key]
            vals = [v for v in entry["targets"].values() if v is not None]
            spread = round(max(vals) - min(vals), 2) if len(vals) >= 2 else 0.0
            entry["spread_kw"] = spread
            matrix_rows.append(entry)
        matrix_rows.sort(key=lambda r: (-float(r["spread_kw"]), r["category"], r["dev_name"]))

        result_payload = {
            "ok": True,
            "sampled_at": sampled_ts or _now_iso(),
            "antarctic_coupling": coupling,
            "scenarios": scenarios_out,
            "device_matrix": matrix_rows,
        }
        self._compare_cache = (cache_key, time.monotonic(), copy.deepcopy(result_payload))
        return result_payload

    def _extract_island_diagnostics(self, strategy: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """提取拓扑孤岛优化与功率平衡诊断摘要，供人机状态灯展示。"""
        if not strategy:
            return {
                "island_count": 0,
                "all_success": True,
                "max_balance_delta_kw": 0.0,
                "solve_ms": 0.0,
                "status": "idle",
                "summary": "尚未计算",
                "islands": [],
            }
        metrics = strategy.get("metrics") if isinstance(strategy.get("metrics"), Mapping) else {}
        raw_islands = metrics.get("optimizationIslands")
        islands_out: List[Dict[str, Any]] = []
        max_delta = _finite(metrics.get("optimizationMaxBalanceResidualKw")) or 0.0
        all_ok = bool(metrics.get("optimizationAllSuccess", True))
        any_override = False
        if isinstance(raw_islands, list):
            for idx, isl in enumerate(raw_islands):
                if not isinstance(isl, Mapping):
                    continue
                st = str(isl.get("status") or "optimal")
                ok = bool(isl.get("success", True))
                d_kw = _finite(isl.get("maxBalanceDeltaKw", isl.get("max_balance_delta_kw"))) or 0.0
                max_delta = max(max_delta, abs(d_kw))
                if not ok:
                    all_ok = False
                if "override" in st or "safety" in st:
                    any_override = True
                islands_out.append(
                    {
                        "id": str(isl.get("islandId") or isl.get("island_id") or f"I{idx + 1}"),
                        "status": st,
                        "success": ok,
                        "device_count": int(isl.get("variableCount") or isl.get("variable_count") or 0),
                        "max_balance_delta_kw": round(abs(d_kw), 3),
                        "message": str(isl.get("message") or ""),
                    }
                )
        dq = str(strategy.get("data_quality") or "ok").lower()
        dispatch_ok = bool(strategy.get("dispatch_allowed", True))
        solve_sec = _finite(metrics.get("optimizationSolveSeconds")) or 0.0
        if dq != "ok" or not dispatch_ok or not all_ok:
            status = "danger"
        elif any_override or max_delta > 0.5:
            status = "warn"
        else:
            status = "ok"
        island_cnt = len(islands_out) or int(metrics.get("optimizationIslandCount") or 1)
        summary = f"{island_cnt} 岛 · 平衡偏差 {max_delta:.2f} kW"
        if dq != "ok" or not dispatch_ok:
            summary = f"闭锁 ({dq}) · {summary}"
        elif any_override:
            summary = f"安全放开 · {summary}"
        return {
            "island_count": island_cnt,
            "all_success": all_ok,
            "max_balance_delta_kw": round(max_delta, 3),
            "solve_ms": round(solve_sec * 1000.0, 1),
            "status": status,
            "summary": summary,
            "islands": islands_out,
        }

    def get_strategy_cycle_payload(self, cycle: Optional[int] = None) -> Dict[str, Any]:
        """查询指定历史周期（或最新周期）的控制策略快照、综合评价及与当前实时基线的对比。"""
        strategy = self.store.get_strategy_by_cycle(cycle)
        eval_res = self._build_strategy_evaluation(strategy)
        if strategy is not None:
            strategy["evaluation"] = eval_res
        latest = self._get_cached_latest_strategy()
        comp = None
        if strategy is not None and latest is not None and strategy.get("cycle") != latest.get("cycle"):
            comp = self._build_strategy_comparison(
                strategy,
                latest,
                candidate_label=f"周期 #{strategy['cycle']}",
                baseline_label=f"实时 #{latest['cycle']}",
            )
        return {
            "ok": strategy is not None,
            "strategy": strategy,
            "evaluation": eval_res,
            "comparison": comp,
            "island_diagnostics": self._extract_island_diagnostics(strategy),
        }

    def get_agc_control_payload(self) -> Dict[str, Any]:
        latest = self._get_cached_latest_strategy()
        eval_res = self._build_strategy_evaluation(latest)
        if latest is not None and "evaluation" not in latest:
            latest = {**latest, "evaluation": eval_res}
        pending_cnt = self._pending_ack_count()
        with self.lock:
            env = (self._last_snapshot or {}).get("environment", {})
            coupling = compute_antarctic_coupling(
                self._raw_environment or env,
                self._env_override,
                base_load_kw=self._raw_base_load_kw,
            )
            return {
                "auto_enabled": self.auto_enabled,
                "loop_mode": self.loop_mode,
                "preset": self.preset,
                "presets": list(STRATEGY_PRESETS.keys()),
                "settings": _settings_to_dict(self.settings),
                "cycle": self._last_cycle,
                "status_text": self._status_text,
                "last_calculated_at": self._last_calculated_at,
                "last_dispatched_at": self._last_dispatched_at,
                "environment": env,
                "antarctic_coupling": coupling,
                "age_seconds": round(self._last_age_seconds, 2),
                "scada_error": self._last_scada_error,
                "agc_db": str(self.store.path),
                "command_channel": "scdfe_d",
                "pending_ack_count": pending_cnt,
                "consecutive_ack_failures": self._consecutive_ack_failures,
                "channel_alarm": self._channel_alarm_text,
                "island_diagnostics": self._extract_island_diagnostics(latest),
                "evaluation": eval_res,
                "latest": latest,
            }

    def get_commands_payload(
        self,
        *,
        only_active: bool = False,
        origin: str = "all",
    ) -> Dict[str, Any]:
        with self.lock:
            snap = self._last_snapshot or {}
            control_list = list((snap.get("definitions") or {}).get("control_list") or [])
            meas_map: Dict[Tuple[str, str, str], float] = {}
            for m in snap.get("measurements", {}).get("scada", []):
                if int(m.get("valid", 0)) == 1 and m.get("value") is not None:
                    meas_map[(str(m["dev_type"]), str(m["dev_name"]), str(m["meas_type"]))] = float(m["value"])
        latest = self._get_cached_latest_strategy()
        strat_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        if latest:
            for r in latest.get("command_rows") or []:
                strat_by_key[(str(r["dev_type"]), str(r["dev_name"]), str(r["set_type"]))] = r

        recent_records = self.store.query_command_records(limit=300)
        last_rec_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for rec in recent_records:
            key = (str(rec["dev_type"]), str(rec["dev_name"]), str(rec["set_type"]))
            if key not in last_rec_by_key:
                last_rec_by_key[key] = rec

        yk_rows: List[Dict[str, Any]] = []
        yt_rows: List[Dict[str, Any]] = []
        for item in control_list:
            d_type = str(item["dev_type"])
            d_name = str(item["dev_name"])
            s_type = str(item["set_type"])
            kind = str(item["kind"])
            srow = strat_by_key.get((d_type, d_name, s_type))
            lrec = last_rec_by_key.get((d_type, d_name, s_type))
            if kind == "yk":
                cur_val = meas_map.get((d_type, d_name, "CLOSED_STATUS"))
                if cur_val is None:
                    cur_val = meas_map.get((d_type, d_name, "RUN_STAT"))
            else:
                primary_mt = "P_AC" if s_type == "p_ac_set" else ("P_DC" if s_type == "p_dc_set" else "P_GEN")
                cur_val = meas_map.get((d_type, d_name, primary_mt))
                if cur_val is None:
                    cur_val = meas_map.get((d_type, d_name, "P_LOAD"))
            cmd_val = (
                lrec["command_value"]
                if lrec is not None
                else (srow["target_kw"] if srow is not None else None)
            )
            row_origin = lrec["origin"] if lrec is not None else ("automatic" if srow is not None else "")
            row_status = lrec["status"] if lrec is not None else (srow["dispatch_status"] if srow is not None else "idle")
            active = cmd_val is not None and row_status in {"pending", "dispatched", "calculated", "open_loop_only"}
            if only_active and not active:
                continue
            if origin != "all" and row_origin != origin:
                continue
            entry = {
                "dev_type": d_type,
                "dev_name": d_name,
                "set_type": s_type,
                "kind": kind,
                "point_name": item.get("point_name", ""),
                "unit": item.get("unit", ""),
                "min": item.get("min"),
                "max": item.get("max"),
                "rtu_id": item.get("rtu_id"),
                "pnt_no": item.get("pnt_no"),
                "scada_mapped": bool(item.get("scada_mapped")),
                "measured_value": cur_val,
                "command_value": cmd_val,
                "origin": row_origin or "-",
                "status": row_status,
                "issued_at": lrec["issued_at"] if lrec is not None else (latest["recorded_at"] if (latest and srow) else ""),
                "message": lrec["message"] if lrec is not None else (srow["status_label"] if srow is not None else ""),
                "active": active,
            }
            if kind == "yk":
                yk_rows.append(entry)
            else:
                yt_rows.append(entry)
        return {
            "command_channel": "scdfe_d",
            "pending_ack_count": self._pending_ack_count(),
            "yk": yk_rows,
            "yt": yt_rows,
            "recent_records": recent_records[:100],
        }

    # ------------------------------------------------------------------
    # 受控设备控制配置（上下限/步长/死区/闭环-跟踪-开环）与 96 点预设曲线
    # ------------------------------------------------------------------

    def _load_effective_device_configs_map(self) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
        """加载并合并全部受控设备配置与 96 点预设曲线，供控制引擎消费。"""
        cfgs = self.store.load_device_configs()
        curves = self.store.load_all_device_curves()
        merged: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        all_keys = set(cfgs.keys()) | set(curves.keys())
        for key in all_keys:
            base = dict(
                cfgs.get(
                    key,
                    {
                        "dev_type": key[0],
                        "dev_name": key[1],
                        "set_type": key[2],
                        "control_state": "closed",
                        "p_min": None,
                        "p_max": None,
                        "control_step": None,
                        "control_deadband": 0.0,
                        "curve_interp": "step",
                        "updated_at": "",
                    },
                )
            )
            if key in curves:
                base["curve"] = curves[key]
            merged[key] = base
        return merged

    def _build_controlled_device_inventory(self) -> List[Dict[str, Any]]:
        """聚合模型、四遥点表与最近策略，列出全部 AGC 受控设备及模型默认边界/步长。"""
        with self.lock:
            snap = self._last_snapshot or {}
            settings = self.settings
        latest = self._get_cached_latest_strategy()
        strat_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if latest:
            for r in latest.get("command_rows") or []:
                strat_by_key[(str(r.get("dev_type", "")), str(r.get("dev_name", "")))] = r

        meas_map: Dict[Tuple[str, str, str], float] = {}
        for m in snap.get("measurements", {}).get("scada", []):
            if int(m.get("valid", 0)) == 1 and m.get("value") is not None:
                meas_map[(str(m["dev_type"]), str(m["dev_name"]), str(m["meas_type"]))] = float(m["value"])

        ctrl_by_dev: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for item in (snap.get("definitions") or {}).get("control_list") or []:
            if item.get("kind") == "yt":
                ctrl_by_dev[(str(item["dev_type"]), str(item["dev_name"]), str(item["set_type"]))] = item

        dev_params = snap.get("device_parameters") or {}
        param_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        param_by_idx: Dict[Tuple[str, int], Dict[str, Any]] = {}
        storage_ext_by_gen: Dict[Tuple[str, int], Dict[str, Any]] = {}
        internal_coupling_gen_idxs: set[Tuple[str, int]] = set()
        for blk, rows in dev_params.items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                nm = str(row.get("name") or row.get("dev_name") or "").strip()
                r_idx = _finite(row.get("idx"))
                if nm:
                    param_by_key[(str(blk), nm)] = dict(row)
                if r_idx is not None:
                    param_by_idx[(str(blk), int(round(r_idx)))] = dict(row)
                if blk == "ACStorageGen" and _finite(row.get("idx_acgenerator")) is not None:
                    storage_ext_by_gen[("ACGenerator", int(round(float(row["idx_acgenerator"]))))] = dict(row)
                elif blk == "DCStorageGen" and _finite(row.get("idx_dcgenerator")) is not None:
                    storage_ext_by_gen[("DCGenerator", int(round(float(row["idx_dcgenerator"]))))] = dict(row)
                elif blk == "Hydro2DcE" and _finite(row.get("idx_dc_unit_t1")) is not None:
                    internal_coupling_gen_idxs.add(("DCGenerator", int(round(float(row["idx_dc_unit_t1"])))))
                elif blk == "Hydro2AcE" and _finite(row.get("idx_ac_unit_t1")) is not None:
                    internal_coupling_gen_idxs.add(("ACGenerator", int(round(float(row["idx_ac_unit_t1"])))))

        def _classify(dev_type: str, dev_name: str, sub_type: str, srow: Optional[Mapping[str, Any]]) -> Tuple[str, str]:
            if srow and srow.get("category"):
                cat = str(srow["category"])
                if "风" in cat:
                    return "wind", cat
                if "光" in cat:
                    return "pv", cat
                if "储" in cat:
                    return "storage", cat
                if "柴" in cat:
                    return "diesel", cat
                if "变流" in cat:
                    return "converter", cat
                if "氢" in cat or "燃" in cat:
                    return "hydrogen", cat
            st = (sub_type or "").lower()
            nm = dev_name
            if dev_type == "AcE2Hydro":
                return "hydrogen", "电制氢"
            if dev_type == "Hydro2DcE":
                return "hydrogen", "燃料电池"
            if dev_type == "DCACConverter":
                return "converter", "交直流变流器"
            if "wind" in st or "风" in nm:
                return "wind", "交流风电" if dev_type == "ACGenerator" else "直流风电"
            if "pv" in st or "光" in nm:
                return "pv", "交流光伏" if dev_type == "ACGenerator" else "直流光伏"
            if "storage" in st or "储" in nm:
                return "storage", "交流储能" if dev_type == "ACGenerator" else "直流储能"
            if "diesel" in st or "柴" in nm:
                return "diesel", "柴油发电"
            return "other", dev_type

        inventory: List[Dict[str, Any]] = []
        seen: set[Tuple[str, str, str]] = set()
        devices_list = snap.get("devices") or []
        dev_meta_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for d in devices_list:
            if not isinstance(d, Mapping):
                continue
            dt = str(d.get("dev_type") or d.get("type") or "").strip()
            dn = str(d.get("dev_name") or d.get("name") or "").strip()
            if dt and dn:
                dev_meta_map[(dt, dn)] = dict(d)

        # 收集候选受控设备：优先覆盖策略全量设备 + 模型中所有发电/储能/网侧变流器/氢能耦合设备
        candidate_keys: List[Tuple[str, str, str]] = []
        if latest:
            for r in latest.get("command_rows") or []:
                dt = str(r.get("dev_type") or "").strip()
                dn = str(r.get("dev_name") or "").strip()
                st = str(r.get("set_type") or ("p_ac_set" if dt == "DCACConverter" else "p_set")).strip()
                if dt and dn and st:
                    candidate_keys.append((dt, dn, st))

        for (dt, dn), meta in dev_meta_map.items():
            if dt in {"ACGenerator", "DCGenerator"}:
                prow_chk = param_by_key.get((dt, dn), {})
                chk_idx = _finite(prow_chk.get("idx"))
                if chk_idx is not None and (dt, int(round(chk_idx))) in internal_coupling_gen_idxs:
                    continue
                if "_直流设备端" in dn or "_交流设备端" in dn:
                    continue
                candidate_keys.append((dt, dn, "p_set"))
            elif dt == "DCACConverter" and ("DCAC" in dn or (dt, dn) in strat_by_key):
                candidate_keys.append((dt, dn, "p_ac_set"))
            elif dt in {"AcE2Hydro", "Hydro2DcE"}:
                candidate_keys.append((dt, dn, "p_set"))

        for dt, dn, st in candidate_keys:
            if (dt, dn, st) in seen:
                continue
            seen.add((dt, dn, st))
            srow = strat_by_key.get((dt, dn))
            meta = dev_meta_map.get((dt, dn), {})
            prow = param_by_key.get((dt, dn), {})
            ctrl_pt = ctrl_by_dev.get((dt, dn, st))
            sub_type = str(meta.get("sub_type") or meta.get("role") or "")
            group, category = _classify(dt, dn, sub_type, srow)

            # 实时量测值
            if dt == "DCACConverter":
                cur_val = meas_map.get((dt, dn, "P_AC" if st == "p_ac_set" else "P_DC"))
            elif dt == "AcE2Hydro":
                cur_val = meas_map.get((dt, dn, "P_LOAD"))
                if cur_val is None:
                    cur_val = meas_map.get((dt, dn, "P_GEN"))
            else:
                cur_val = meas_map.get((dt, dn, "P_GEN"))
                if cur_val is None:
                    cur_val = meas_map.get((dt, dn, "P_LOAD"))
            if cur_val is None and srow is not None:
                cur_val = _finite(srow.get("current_kw"))

            run_val = meas_map.get((dt, dn, "RUN_STAT"))
            online = bool(srow.get("online")) if srow is not None else (run_val is None or run_val > 0.5)

            # 推导模型默认上下限与默认步长（严格使用铭牌/模型额定参数，绝不混用瞬时气象估算值）
            def _pos_num(*vals: Any) -> Optional[float]:
                for v in vals:
                    fv = _finite(v)
                    if fv is not None and fv > 1e-9:
                        return fv
                return None

            r_idx_val = _finite(prow.get("idx"))
            ext_row = storage_ext_by_gen.get((dt, int(round(r_idx_val))), {}) if r_idx_val is not None else {}
            p_max_raw = _pos_num(
                prow.get("rated_capacity"),
                prow.get("p_max"),
                prow.get("ac_p_max"),
                prow.get("p_rated"),
                prow.get("sn"),
                ctrl_pt.get("max") if ctrl_pt else None,
            )
            p_min_raw = _finite(prow.get("p_min"))
            if p_min_raw is None:
                p_min_raw = _finite(prow.get("ac_p_min"))

            default_min: Optional[float] = None
            default_max: Optional[float] = None
            default_step: Optional[float] = None

            if group in {"wind", "pv"}:
                cap = max(0.0, p_max_raw or 0.0)
                default_min = 0.0
                default_max = round(cap, 3)
                default_step = round(max(0.0, settings.step_coefficient * cap), 3)
            elif group == "storage":
                max_dis = _pos_num(
                    ext_row.get("max_discharge_power"),
                    prow.get("p_dis_max"),
                    prow.get("p_max"),
                    prow.get("rated_capacity"),
                    p_max_raw,
                ) or 0.0
                max_ch = _pos_num(
                    ext_row.get("max_charge_power"),
                    prow.get("p_ch_max"),
                    abs(p_min_raw) if (p_min_raw is not None and p_min_raw < -1e-9) else None,
                    max_dis,
                ) or max_dis
                default_min = round(-abs(max_ch), 3)
                default_max = round(abs(max_dis), 3)
                default_step = round(max(0.0, settings.storage_step_ratio * max(abs(max_ch), abs(max_dis))), 3)
            elif group == "diesel":
                cap = max(0.0, _pos_num(prow.get("p_max"), prow.get("rated_capacity"), p_max_raw) or 0.0)
                lo = max(0.0, p_min_raw if p_min_raw is not None else 0.0)
                default_min = round(lo, 3)
                default_max = round(cap, 3)
                default_step = round(
                    max(0.0, settings.diesel_step_ratio * cap) if 0.0 < settings.diesel_step_ratio < 1.0 else 0.0,
                    3,
                )
            elif group == "converter":
                cap = abs(_pos_num(prow.get("ac_p_max"), prow.get("rated_capacity"), p_max_raw) or 0.0)
                default_min = round(-cap, 3)
                default_max = round(cap, 3)
                ratio = (
                    settings.converter_ramp_step_ratio
                    if settings.converter_ramp_step_ratio > 1e-9
                    else settings.converter_step_ratio
                )
                default_step = round(max(0.0, ratio * cap) if 0.0 < ratio < 1.0 else 0.0, 3)
            elif group == "hydrogen":
                # 从关联的电侧/氢侧端口设备读取氢能耦合设备额定功率；若模型未定义则返回 None，避免生成虚假 [0, 0] 上限
                linked_row: Dict[str, Any] = {}
                flow_power_cap: Optional[float] = None
                if dt == "AcE2Hydro":
                    if _finite(prow.get("idx_ac_load_t1")) is not None:
                        linked_row = param_by_idx.get(("ACLoad", int(round(float(prow["idx_ac_load_t1"])))), {})
                    if _finite(prow.get("idx_h2_unit_t2")) is not None:
                        h2_row = param_by_idx.get(("HydroSource", int(round(float(prow["idx_h2_unit_t2"])))), {})
                        f_max = _pos_num(h2_row.get("flow_max"))
                        coeff = _pos_num(prow.get("e2h_coeff"))
                        if f_max is not None and coeff is not None:
                            flow_power_cap = f_max / coeff
                elif dt == "Hydro2DcE":
                    if _finite(prow.get("idx_dc_unit_t1")) is not None:
                        linked_row = param_by_idx.get(("DCGenerator", int(round(float(prow["idx_dc_unit_t1"])))), {})
                    if _finite(prow.get("idx_h2_load_t2")) is not None:
                        h2_row = param_by_idx.get(("HydroLoad", int(round(float(prow["idx_h2_load_t2"])))), {})
                        f_max = _pos_num(h2_row.get("flow_max"))
                        coeff = _pos_num(prow.get("h2e_coeff"))
                        if f_max is not None and coeff is not None:
                            flow_power_cap = f_max * coeff
                cap = _pos_num(
                    p_max_raw,
                    linked_row.get("rated_capacity"),
                    linked_row.get("p_max"),
                    linked_row.get("p_load"),
                    flow_power_cap,
                    ctrl_pt.get("max") if ctrl_pt else None,
                )
                if cap is not None:
                    if dt == "AcE2Hydro":
                        default_min = round(cap * settings.electrolyzer_power_min_ratio, 3)
                        default_max = round(cap * settings.electrolyzer_power_max_ratio, 3)
                        default_step = round(cap * settings.electrolyzer_power_step_ratio, 3)
                    else:
                        default_min = round(cap * settings.fuel_cell_power_min_ratio, 3)
                        default_max = round(cap * settings.fuel_cell_power_max_ratio, 3)
                        default_step = round(cap * settings.fuel_cell_power_step_ratio, 3)
                else:
                    default_min = 0.0
                    default_max = None
                    default_step = None
            else:
                default_min = round(p_min_raw, 3) if p_min_raw is not None else 0.0
                default_max = round(p_max_raw, 3) if p_max_raw is not None else 0.0
                default_step = 0.0

            inventory.append(
                {
                    "group": group,
                    "category": category,
                    "dev_type": dt,
                    "dev_name": dn,
                    "set_type": st,
                    "unit": (ctrl_pt.get("unit") if ctrl_pt else "") or "kW",
                    "online": online,
                    "scada_mapped": bool(ctrl_pt and ctrl_pt.get("scada_mapped")),
                    "current_kw": round(cur_val, 3) if cur_val is not None else None,
                    "default_min": default_min,
                    "default_max": default_max,
                    "default_step": default_step,
                    "allow_negative": group in {"storage", "converter"},
                }
            )

        group_order = {"wind": 0, "pv": 1, "storage": 2, "diesel": 3, "converter": 4, "hydrogen": 5, "other": 6}
        inventory.sort(key=lambda r: (group_order.get(r["group"], 9), r["category"], r["dev_name"]))
        return inventory

    def get_device_configs_payload(self) -> Dict[str, Any]:
        """返回全部受控设备的当前配置、默认限值、当前时刻曲线现值及状态汇总。"""
        inventory = self._build_controlled_device_inventory()
        saved_cfgs = self.store.load_device_configs()
        saved_curves = self.store.load_all_device_curves()
        with self.lock:
            snap = self._last_snapshot or {}
        minute_of_day = resolve_snapshot_minute_of_day(snap)
        now_idx = int(minute_of_day // 15.0) % 96
        items: List[Dict[str, Any]] = []
        counts = {"total": 0, "closed": 0, "track": 0, "open": 0}

        for dev in inventory:
            key = (dev["dev_type"], dev["dev_name"], dev["set_type"])
            cfg = saved_cfgs.get(key)
            curve = saved_curves.get(key)
            state = str((cfg or {}).get("control_state") or "closed")
            interp = str((cfg or {}).get("curve_interp") or "step")
            curve_now = evaluate_device_curve(curve, minute_of_day, interp) if curve else None
            counts["total"] += 1
            counts[state] = counts.get(state, 0) + 1
            items.append(
                {
                    **dev,
                    "control_state": state,
                    "p_min": cfg["p_min"] if cfg else None,
                    "p_max": cfg["p_max"] if cfg else None,
                    "control_step": cfg["control_step"] if cfg else None,
                    "control_deadband": cfg["control_deadband"] if cfg else 0.0,
                    "curve_interp": interp,
                    "has_curve": curve is not None,
                    "curve_now_kw": round(curve_now, 3) if curve_now is not None else None,
                    "updated_at": cfg["updated_at"] if cfg else "",
                }
            )
        return {
            "items": items,
            "counts": counts,
            "minute_of_day": round(minute_of_day, 2),
            "current_slot_index": now_idx,
            "current_slot_label": f"{(now_idx * 15) // 60:02d}:{(now_idx * 15) % 60:02d}",
        }

    def save_device_configs(self, items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """校验并批量保存受控设备控制配置，同时写入审计日志。"""
        if not isinstance(items, Sequence) or not items:
            raise ValueError("待保存的设备配置列表不能为空")
        inv_map = {
            (d["dev_type"], d["dev_name"], d["set_type"]): d
            for d in self._build_controlled_device_inventory()
        }
        for raw in items:
            d_type = str(raw.get("dev_type") or "").strip()
            d_name = str(raw.get("dev_name") or "").strip()
            s_type = str(raw.get("set_type") or "p_set").strip()
            dev_info = inv_map.get((d_type, d_name, s_type))
            p_min = _finite(raw.get("p_min")) if raw.get("p_min") not in (None, "") else None
            p_max = _finite(raw.get("p_max")) if raw.get("p_max") not in (None, "") else None
            if dev_info and not dev_info.get("allow_negative"):
                if p_min is not None and p_min < -1e-9:
                    raise ValueError(f"{d_name} 下限不能为负值 ({p_min})")
                if p_max is not None and p_max < -1e-9:
                    raise ValueError(f"{d_name} 上限不能为负值 ({p_max})")
            if p_min is not None and p_max is not None and p_min > p_max + 1e-9:
                raise ValueError(f"{d_name} 下限 ({p_min}) 不能大于上限 ({p_max})")
        saved_count, ts = self.store.save_device_configs(items)
        self.store.append_control_log(
            level="info",
            event_type="device_config",
            cycle=self._last_cycle,
            subject="受控设备参数更新",
            summary=f"已保存 {saved_count} 台受控设备控制配置",
        )
        self.store.append_runtime_log(
            level="info",
            log_type="parameters",
            target="受控设备控制配置",
            result="已保存",
            summary=f"批量保存 {saved_count} 台设备上下限/步长/死区/控制状态",
        )
        payload = self.get_device_configs_payload()
        payload["saved_count"] = saved_count
        payload["updated_at"] = ts
        return payload

    def reset_device_configs(
        self,
        *,
        dev_type: str = "",
        dev_name: str = "",
        set_type: str = "",
        reset_curves: bool = False,
    ) -> Dict[str, Any]:
        """恢复单台或全部受控设备配置为默认闭环与模型默认边界。"""
        removed = self.store.reset_device_configs(
            dev_type=dev_type,
            dev_name=dev_name,
            set_type=set_type,
            reset_curves=reset_curves,
        )
        target_label = f"{dev_name} ({set_type})" if dev_name else "全部受控设备"
        self.store.append_control_log(
            level="warn",
            event_type="device_config",
            cycle=self._last_cycle,
            subject="受控设备配置恢复默认",
            summary=f"已重置 {target_label}（影响 {removed} 项，{'含曲线' if reset_curves else '保留曲线'}）",
        )
        self.store.append_runtime_log(
            level="warn",
            log_type="parameters",
            target=target_label,
            result="已恢复默认",
            summary=f"重置受控设备控制配置（{removed} 项）",
        )
        payload = self.get_device_configs_payload()
        payload["reset_count"] = removed
        return payload

    def get_device_curve_payload(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str = "p_set",
    ) -> Dict[str, Any]:
        """读取单台受控设备的 96 点预设曲线（未配置时自动返回合理基线曲线）。"""
        d_type = str(dev_type or "").strip()
        d_name = str(dev_name or "").strip()
        s_type = str(set_type or "p_set").strip()
        if not d_type or not d_name:
            raise ValueError("缺少 dev_type 或 dev_name")
        all_cfgs = self.get_device_configs_payload()
        dev_info = next(
            (
                item
                for item in all_cfgs["items"]
                if item["dev_type"] == d_type and item["dev_name"] == d_name and item["set_type"] == s_type
            ),
            None,
        )
        saved = self.store.load_device_curve(d_type, d_name, s_type)
        has_saved = saved is not None
        if saved is None:
            # 未曾保存过曲线时：以当前实时值（或默认下限与上限中值）生成平滑基线
            base_val = 0.0
            if dev_info is not None:
                if dev_info.get("current_kw") is not None:
                    base_val = float(dev_info["current_kw"])
                elif dev_info.get("default_min") is not None and dev_info.get("default_max") is not None:
                    base_val = max(float(dev_info["default_min"]), 0.0)
                lo = dev_info.get("p_min") if dev_info.get("p_min") is not None else dev_info.get("default_min")
                hi = dev_info.get("p_max") if dev_info.get("p_max") is not None else dev_info.get("default_max")
                if lo is not None:
                    base_val = max(float(lo), base_val)
                if hi is not None:
                    base_val = min(float(hi), base_val)
            saved = [round(base_val, 3)] * 96

        labels = [f"{(i * 15) // 60:02d}:{(i * 15) % 60:02d}" for i in range(96)]
        return {
            "dev_type": d_type,
            "dev_name": d_name,
            "set_type": s_type,
            "has_saved": has_saved,
            "curve_interp": (dev_info or {}).get("curve_interp", "step"),
            "control_state": (dev_info or {}).get("control_state", "closed"),
            "current_kw": (dev_info or {}).get("current_kw"),
            "effective_min": (
                dev_info["p_min"]
                if (dev_info and dev_info.get("p_min") is not None)
                else (dev_info.get("default_min") if dev_info else None)
            ),
            "effective_max": (
                dev_info["p_max"]
                if (dev_info and dev_info.get("p_max") is not None)
                else (dev_info.get("default_max") if dev_info else None)
            ),
            "unit": (dev_info or {}).get("unit", "kW"),
            "current_slot_index": all_cfgs["current_slot_index"],
            "labels": labels,
            "points": saved,
        }

    def save_device_curve(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str = "p_set",
        points: Sequence[Any],
        curve_interp: Optional[str] = None,
    ) -> Dict[str, Any]:
        """保存受控设备 96 点预设曲线并记录审计日志。"""
        ts = self.store.save_device_curve(
            dev_type=dev_type,
            dev_name=dev_name,
            set_type=set_type,
            points=points,
            curve_interp=curve_interp,
        )
        self.store.append_control_log(
            level="info",
            event_type="device_curve",
            cycle=self._last_cycle,
            subject=f"预设曲线更新：{dev_name}",
            summary=f"已保存 {dev_name} ({set_type}) 96 点预设曲线（取点：{curve_interp or '保持原方式'}）",
        )
        self.store.append_runtime_log(
            level="info",
            log_type="parameters",
            target=f"{dev_name} ({set_type})",
            result="已保存",
            summary="更新 96 点预设跟踪曲线",
        )
        res = self.get_device_curve_payload(dev_type=dev_type, dev_name=dev_name, set_type=set_type)
        res["updated_at"] = ts
        return res

    def copy_device_curve_to_targets(
        self,
        *,
        source_name: str = "",
        points: Sequence[Any],
        curve_interp: Optional[str] = None,
        targets: Sequence[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        """将 96 点预设曲线批量复制应用至多台同类受控设备并记录审计日志。"""
        if not isinstance(targets, Sequence) or not targets:
            raise ValueError("目标设备列表不能为空")
        copied_names: List[str] = []
        last_ts = ""
        for tgt in targets:
            dt = str(tgt.get("dev_type") or "").strip()
            dn = str(tgt.get("dev_name") or "").strip()
            st = str(tgt.get("set_type") or "p_set").strip()
            if not dt or not dn:
                continue
            last_ts = self.store.save_device_curve(
                dev_type=dt,
                dev_name=dn,
                set_type=st,
                points=points,
                curve_interp=curve_interp,
            )
            copied_names.append(dn)
        if not copied_names:
            raise ValueError("未找到有效的目标设备")
        src_lbl = source_name or "当前曲线"
        self.store.append_control_log(
            level="info",
            event_type="device_curve",
            cycle=self._last_cycle,
            subject=f"批量复制预设曲线（{len(copied_names)} 台）",
            summary=f"已将 {src_lbl} 的 96 点曲线复制至：{', '.join(copied_names[:6])}{' 等' if len(copied_names) > 6 else ''}",
        )
        self.store.append_runtime_log(
            level="info",
            log_type="parameters",
            target=f"同类设备 ({len(copied_names)} 台)",
            result="已批量复制",
            summary=f"由 {src_lbl} 复制 96 点预设曲线",
        )
        payload = self.get_device_configs_payload()
        payload["copied_count"] = len(copied_names)
        payload["updated_at"] = last_ts
        return payload

    def emergency_stop(self, reason: str = "操作员触发紧急停控") -> Dict[str, Any]:
        """一键紧急停控：立即停止自动控制循环并强制退回开环模式，阻断自动四遥下发。"""
        with self.lock:
            self.auto_enabled = False
            self.loop_mode = "open"
            self._consecutive_ack_failures = 0
            self._channel_alarm_text = ""
            self._status_text = f"已紧急停控（退回开环）：{reason}"
        self.store.save_control_mode("open", False)
        self.store.append_control_log(
            level="error",
            event_type="emergency_stop",
            cycle=self._last_cycle,
            subject="一键紧急停控",
            summary=f"已停止 AGC 自动控制并强制退回开环（{reason}）",
        )
        self.store.append_runtime_log(
            level="error",
            log_type="agc_control",
            target="AGC 紧急停控",
            result="已退开环",
            summary=f"紧急停控触发：{reason}",
        )
        return self.get_agc_control_payload()

    def prune_history_now(self, *, reason: str = "manual") -> Dict[str, Any]:
        """执行历史数据滚动留存清理并记录清理统计。"""
        with self.lock:
            bcfg = dict(self.runtime_settings.get("backend") or {})
        deleted = self.store.prune_historical_data(
            retention_days=int(bcfg.get("retention_days", 30)),
            max_strategy_cycles=int(bcfg.get("max_strategy_cycles", 50000)),
            max_trend_points=int(bcfg.get("trend_retention_points", 50000)),
            max_log_rows=max(20000, int(bcfg.get("trend_retention_points", 50000))),
        )
        total_deleted = sum(deleted.values())
        if total_deleted > 0:
            self._invalidate_strategy_cache()
        if total_deleted > 0 or reason == "manual":
            self.store.append_runtime_log(
                level="info",
                log_type="maintenance",
                target="agc.db 留存清理",
                result=f"清理 {total_deleted} 条",
                summary=f"触发={reason}｜策略={deleted['strategy_snapshots']} 明细={deleted['strategy_commands']} 趋势={deleted['trend_points']} 指令={deleted['command_records']} 日志={deleted['control_logs'] + deleted['runtime_logs']}",
            )
        return {"ok": True, "deleted": deleted, "total_deleted": total_deleted}

    def get_device_tracking_payload(
        self,
        *,
        dev_type: str,
        dev_name: str,
        set_type: str = "p_set",
        window_minutes: int = 60,
        limit: int = 600,
    ) -> Dict[str, Any]:
        """单设备“实测出力 vs AGC 下发目标 vs 96 点预设曲线”三线跟踪考核数据与偏差指标。"""
        d_type = str(dev_type or "").strip()
        d_name = str(dev_name or "").strip()
        s_type = str(set_type or "p_set").strip()
        if not d_type or not d_name:
            raise ValueError("缺少 dev_type 或 dev_name")
        rows = self.store.query_device_strategy_history(
            dev_type=d_type,
            dev_name=d_name,
            window_minutes=window_minutes,
            limit=limit,
        )
        cfgs = self.store.load_device_configs()
        cfg = cfgs.get((d_type, d_name, s_type))
        curve = self.store.load_device_curve(d_type, d_name, s_type)
        interp = str((cfg or {}).get("curve_interp") or "step")
        control_state = str((cfg or {}).get("control_state") or "closed")

        points_out: List[Dict[str, Any]] = []
        abs_errors: List[float] = []
        signed_errors: List[float] = []
        sq_errors: List[float] = []
        tol_kw = max(1.0, float((cfg or {}).get("control_deadband") or 0.0), 1.5)
        pass_cnt = 0

        for r in rows:
            rec_at = str(r.get("recorded_at") or "")
            raw_time = rec_at.split("T", 1)[1] if "T" in rec_at else rec_at[-8:]
            clean_time = raw_time.split("+", 1)[0].split("Z", 1)[0]
            if "-" in clean_time and clean_time.count(":") >= 2:
                clean_time = clean_time.split("-", 1)[0]
            preset_val: Optional[float] = None
            if curve is not None and ":" in clean_time:
                parts = clean_time.split(":")
                try:
                    hh = int(parts[0])
                    mm = int(parts[1])
                    ss = float(parts[2]) if len(parts) >= 3 else 0.0
                    min_of_day = hh * 60.0 + mm + ss / 60.0
                    preset_val = evaluate_device_curve(curve, min_of_day, interp)
                except ValueError:
                    preset_val = None
            cur_v = _finite(r.get("current_kw"))
            tgt_v = _finite(r.get("target_kw"))
            ref_v = preset_val if (control_state == "track" and preset_val is not None) else tgt_v
            err_v: Optional[float] = None
            if cur_v is not None and ref_v is not None:
                err_v = cur_v - ref_v
                signed_errors.append(err_v)
                abs_errors.append(abs(err_v))
                sq_errors.append(err_v * err_v)
                if abs(err_v) <= tol_kw:
                    pass_cnt += 1
            points_out.append(
                {
                    "cycle": int(r.get("cycle") or 0),
                    "recorded_at": rec_at,
                    "time_label": clean_time[:8],
                    "current_kw": round(cur_v, 3) if cur_v is not None else None,
                    "target_kw": round(tgt_v, 3) if tgt_v is not None else None,
                    "preset_kw": round(preset_val, 3) if preset_val is not None else None,
                    "error_kw": round(err_v, 3) if err_v is not None else None,
                    "dispatch_status": str(r.get("dispatch_status") or ""),
                    "status_label": str(r.get("status_label") or ""),
                }
            )

        n_err = len(abs_errors)
        stats = {
            "sample_count": len(points_out),
            "valid_error_count": n_err,
            "mae_kw": round(sum(abs_errors) / n_err, 3) if n_err else None,
            "rmse_kw": round(math.sqrt(sum(sq_errors) / n_err), 3) if n_err else None,
            "max_error_kw": round(max(abs_errors), 3) if n_err else None,
            "bias_kw": round(sum(signed_errors) / n_err, 3) if n_err else None,
            "tolerance_kw": round(tol_kw, 2),
            "pass_rate_pct": round((pass_cnt / n_err) * 100.0, 1) if n_err else None,
            "reference_mode": "preset_curve" if (control_state == "track" and curve is not None) else "agc_target",
        }
        return {
            "dev_type": d_type,
            "dev_name": d_name,
            "set_type": s_type,
            "control_state": control_state,
            "has_curve": curve is not None,
            "window_minutes": int(window_minutes),
            "stats": stats,
            "points": points_out,
        }

    def export_device_config_bundle(self) -> Dict[str, Any]:
        """导出整站受控设备配置与全部 96 点预设曲线 JSON 方案包。"""
        payload = self.get_device_configs_payload()
        curves = self.store.load_all_device_curves()
        configs_out: List[Dict[str, Any]] = []
        for it in payload["items"]:
            configs_out.append(
                {
                    "dev_type": it["dev_type"],
                    "dev_name": it["dev_name"],
                    "set_type": it["set_type"],
                    "control_state": it["control_state"],
                    "p_min": it["p_min"],
                    "p_max": it["p_max"],
                    "control_step": it["control_step"],
                    "control_deadband": it["control_deadband"],
                    "curve_interp": it["curve_interp"],
                }
            )
        curves_out: List[Dict[str, Any]] = [
            {
                "dev_type": k[0],
                "dev_name": k[1],
                "set_type": k[2],
                "points": pts,
            }
            for k, pts in sorted(curves.items())
        ]
        return {
            "schema_version": "agc-device-config-v1",
            "exported_at": _now_iso(),
            "model_name": str((self.adapter.model_meta or {}).get("name") or "qinling"),
            "configs": configs_out,
            "curves": curves_out,
        }

    def import_device_config_bundle(self, bundle: Mapping[str, Any]) -> Dict[str, Any]:
        """校验并导入整站受控设备配置与 96 点预设曲线 JSON 方案包。"""
        if not isinstance(bundle, Mapping):
            raise ValueError("配置方案必须为 JSON 对象")
        raw_configs = bundle.get("configs")
        raw_curves = bundle.get("curves")
        if not isinstance(raw_configs, list) and not isinstance(raw_curves, list):
            raise ValueError("配置方案缺少 configs 或 curves 列表")

        saved_cfg_cnt = 0
        saved_curve_cnt = 0
        if isinstance(raw_configs, list) and raw_configs:
            res_cfg = self.save_device_configs(raw_configs)
            saved_cfg_cnt = int(res_cfg.get("saved_count") or len(raw_configs))
        if isinstance(raw_curves, list):
            for entry in raw_curves:
                if not isinstance(entry, Mapping):
                    continue
                self.store.save_device_curve(
                    dev_type=str(entry.get("dev_type") or ""),
                    dev_name=str(entry.get("dev_name") or ""),
                    set_type=str(entry.get("set_type") or "p_set"),
                    points=entry.get("points") or [],
                    curve_interp=entry.get("curve_interp"),
                )
                saved_curve_cnt += 1

        self.store.append_control_log(
            level="warn",
            event_type="device_config",
            cycle=self._last_cycle,
            subject="整站设备配置方案导入",
            summary=f"已导入 {saved_cfg_cnt} 台设备配置与 {saved_curve_cnt} 条 96 点预设曲线",
        )
        self.store.append_runtime_log(
            level="warn",
            log_type="parameters",
            target="整站设备配置方案",
            result="已导入",
            summary=f"导入 {saved_cfg_cnt} 项配置 / {saved_curve_cnt} 条曲线",
        )
        payload = self.get_device_configs_payload()
        payload["imported_configs"] = saved_cfg_cnt
        payload["imported_curves"] = saved_curve_cnt
        return payload
