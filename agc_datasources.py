"""秦岭微电网模型库、实时库（scdfe_d）、SVG 接线图与四遥控制适配器。

职责：
1. 只读解析 ``devices.db``（兼容 RTDB ``rtdb_data_*`` 与原生表及 ``.e`` 文件回退），
   构造 AGC 算法引擎与 Web HMI 所需的标准模型定义与设备列表。
2. 只读轮询 ``scdfe_d.db``（WAL 友好），实时采集交直流发电、储能 SOC、负荷、
   变流器、氢能系统、断路器与气象量（风速、辐照度），生成标准快照与测点列表。
3. 解析 SVG 接线图路径（优先匹配 ``devices.svg``，传入 ``devices.e`` 等 ``.e`` 文件时自动关联同目录 ``.svg``）。
4. 直接面向 ``scdfe_d.db`` 设备宽表控制列读取四遥控制点、直写 YT/YK 控制设定值，
   并供独立回执监听线程批量只读查询 ``*_cmd_status / *_cmd_ack_time``，不直接与 ``scdfe_c`` 交互。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from config import resolve_scene_paths

# scdfe_d 设备宽表控制状态码（与 scdfe_d/measurement_layout.py 官方枚举完全对齐）
SCDFE_D_CTRL_STATUS_IDLE = 0          # 空闲
SCDFE_D_CTRL_STATUS_PENDING = 1       # 待回执
SCDFE_D_CTRL_STATUS_SUCCESS = 2       # 执行成功
SCDFE_D_CTRL_STATUS_FAILED = 3        # 执行失败
SCDFE_D_CTRL_STATUS_UNCONFIGURED = 4  # 无配置
SCDFE_D_CTRL_STATUS_DISABLED = 5      # 控制禁用

SCDFE_D_CTRL_STATUS_LABELS: Dict[int, str] = {
    SCDFE_D_CTRL_STATUS_IDLE: "空闲",
    SCDFE_D_CTRL_STATUS_PENDING: "待回执",
    SCDFE_D_CTRL_STATUS_SUCCESS: "执行成功",
    SCDFE_D_CTRL_STATUS_FAILED: "执行失败",
    SCDFE_D_CTRL_STATUS_UNCONFIGURED: "无配置",
    SCDFE_D_CTRL_STATUS_DISABLED: "控制禁用",
}

SCDFE_D_YK_COLUMNS = frozenset({"run_stat", "status", "closed_status", "start_stop", "open_close"})

_INITIAL_SCENE_PATHS = resolve_scene_paths()
DEFAULT_MODEL_DB = _INITIAL_SCENE_PATHS.model_db
DEFAULT_SCADA_DB = _INITIAL_SCENE_PATHS.scada_db
DEFAULT_SVG_PATH = _INITIAL_SCENE_PATHS.svg_path
DEFAULT_AGC_DB = _INITIAL_SCENE_PATHS.agc_db


# 物理设备主表及域归属
PRIMARY_DEVICE_TABLES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("ACGenerator", ("AC",)),
    ("DCGenerator", ("DC",)),
    ("ACLoad", ("AC",)),
    ("DCLoad", ("DC",)),
    ("DCACConverter", ("AC", "DC")),
    ("DCDCConverter", ("DC",)),
    ("ACBreak", ("AC",)),
    ("DCBreak", ("DC",)),
    ("ACBranch", ("AC",)),
    ("DCBranch", ("DC",)),
    ("ACZeroBranch", ("AC",)),
    ("ACRealBs", ("AC",)),
    ("DCRealBs", ("DC",)),
    ("AcE2Hydro", ("AC", "HYDRO")),
    ("Hydro2DcE", ("DC", "HYDRO")),
    ("HydroStorage", ("HYDRO",)),
    ("HydroSource", ("HYDRO",)),
    ("HydroLoad", ("HYDRO",)),
    ("HydroValve", ("HYDRO",)),
    ("HydroCompressor", ("HYDRO",)),
)

# 储能与新能源扩展参数表
EXTENSION_LINK_TABLES: Tuple[Tuple[str, str, str], ...] = (
    ("ACWindGen", "ACGenerator", "idx_acgenerator"),
    ("ACPVGen", "ACGenerator", "idx_acgenerator"),
    ("ACStorageGen", "ACGenerator", "idx_acgenerator"),
    ("ACDieselGen", "ACGenerator", "idx_acgenerator"),
    ("DCPVGen", "DCGenerator", "idx_dcgenerator"),
    ("DCStorageGen", "DCGenerator", "idx_dcgenerator"),
)

# 控制字段名到 scdfe_d 控制列 / 点表 metric 的映射关系
SET_TYPE_TO_METRICS: Dict[str, Tuple[str, ...]] = {
    "p_set": ("p_set",),
    "q_set": ("q_set",),
    "v_set": ("v_set",),
    "i_set": ("i_set",),
    "p_ac_set": ("p_ac_set", "p_set"),
    "q_ac_set": ("q_ac_set", "q_set"),
    "p_dc_set": ("p_dc_set", "p_set"),
    "v_ac_set": ("v_ac_set",),
    "v_dc_set": ("v_dc_set",),
    "run_stat": ("run_stat", "start_stop", "run"),
    "closed_status": ("status", "closed_status", "open_close", "start_stop"),
    "flow_set": ("flow_set", "p_set"),
}


@dataclass(frozen=True)
class ScadaControlPoint:
    """单个四遥控制点映射定义（优先绑定 scdfe_d 设备宽表控制列）。"""

    kind: str  # "yt" 或 "yk"
    rtu_id: Optional[int]
    pnt_no: Optional[int]
    model_table: str
    model_idx: int
    device_name: str
    dev_type: str
    metric: str
    name: str
    unit: str = ""
    eng_min: Optional[float] = None
    eng_max: Optional[float] = None
    scdfe_table: str = ""
    scdfe_idx: int = 0
    scdfe_col: str = ""
    notuse: int = 0


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _int_or_default(value: Any, default: int = 0) -> int:
    num = _finite(value)
    if num is None:
        return default
    return int(round(num))


def _sqlite_ro_connect(path: Path, timeout: float = 5.0) -> sqlite3.Connection:
    """以只读 URI 方式连接 SQLite（兼容 WAL 并发读写，绝不写入目标库）。"""
    resolved = Path(path).resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(max(1000, timeout * 1000))}")
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return conn


def resolve_svg_file(svg_or_e_path: str | Path) -> Tuple[Optional[Path], Optional[Path]]:
    """解析接线图 SVG 路径与关联的 .e 模型文件路径。

    若用户传入的是 ``devices.e``（或旧名 ``<scene>.e``），自动在同目录优先寻找同名 ``.svg``，
    缺失时回退匹配同目录 ``devices.svg``；
    若传入 ``.svg``，同时记录同目录同名 ``.e``（缺失时回退同目录 ``devices.e`` 或首个有效 ``*.e``）。
    """
    raw = Path(svg_or_e_path)
    svg_path: Optional[Path] = None
    e_path: Optional[Path] = None
    suffix = raw.suffix.lower()
    if suffix == ".svg":
        if raw.is_file():
            svg_path = raw
        elif (raw.parent / "devices.svg").is_file():
            svg_path = raw.parent / "devices.svg"
        candidate_e = raw.with_suffix(".e")
        if candidate_e.is_file():
            e_path = candidate_e
        elif (raw.parent / "devices.e").is_file():
            e_path = raw.parent / "devices.e"
        elif raw.parent.is_dir():
            e_candidates = sorted(
                p for p in raw.parent.glob("*.e") if p.is_file() and p.name.lower() != "dev_ctrl.e"
            )
            if e_candidates:
                e_path = e_candidates[0]
    elif suffix == ".e":
        if raw.is_file():
            e_path = raw
        candidate_svg = raw.with_suffix(".svg")
        if candidate_svg.is_file():
            svg_path = candidate_svg
        elif (raw.parent / "devices.svg").is_file():
            svg_path = raw.parent / "devices.svg"
    else:
        if raw.is_file():
            svg_path = raw
        elif raw.with_suffix(".svg").is_file():
            svg_path = raw.with_suffix(".svg")
        elif (raw.parent / "devices.svg").is_file():
            svg_path = raw.parent / "devices.svg"
        if raw.with_suffix(".e").is_file():
            e_path = raw.with_suffix(".e")
        elif (raw.parent / "devices.e").is_file():
            e_path = raw.parent / "devices.e"
    return svg_path, e_path


def _parse_e_file_tables(e_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """轻量解析标准 E-file（如 devices.e）为表行字典，用作数据库缺失时的回退。"""
    tables: Dict[str, List[Dict[str, Any]]] = {}
    if not e_path.is_file():
        return tables
    text = e_path.read_text(encoding="utf-8", errors="ignore")
    current_block = ""
    headers: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("<") and line.endswith(">"):
            tag = line[1:-1].strip()
            if tag.startswith("/"):
                current_block = ""
                headers = []
            else:
                current_block = tag.split()[0]
                headers = []
                tables.setdefault(current_block, [])
            continue
        if not current_block:
            continue
        if line.startswith("@"):
            headers = line[1:].strip().split()
        elif line.startswith("#") and headers:
            parts = line[1:].strip().split()
            row: Dict[str, Any] = {}
            for i, col in enumerate(headers):
                val_raw = parts[i] if i < len(parts) else ""
                row[col] = _coerce_scalar(val_raw)
            tables[current_block].append(row)
    return tables


def _coerce_scalar(raw: str) -> Any:
    text = str(raw).strip()
    if text == "":
        return ""
    if re.fullmatch(r"[+-]?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", text):
        try:
            return float(text)
        except ValueError:
            return text
    return text


def load_model_tables(model_db: Path, fallback_e_path: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    """只读读取 ``devices.db`` 中的全部模型表（支持 RTDB ``rtdb_data_*`` 布局与原生表）。"""
    if model_db.is_file():
        conn = _sqlite_ro_connect(model_db)
        try:
            cur = conn.cursor()
            has_rtdb = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rtdb_schema_tables'"
            ).fetchone()
            tables: Dict[str, List[Dict[str, Any]]] = {}
            if has_rtdb:
                t_rows = cur.execute(
                    "SELECT table_name FROM rtdb_schema_tables ORDER BY ordinal"
                ).fetchall()
                for (tname,) in t_rows:
                    cols = [
                        row[0]
                        for row in cur.execute(
                            "SELECT eng_name FROM rtdb_schema_columns WHERE table_name=? ORDER BY ordinal",
                            (tname,),
                        ).fetchall()
                    ]
                    phys = f"rtdb_data_{tname}"
                    exists_phys = cur.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (phys,),
                    ).fetchone()
                    if exists_phys:
                        rows = cur.execute(f'SELECT * FROM "{phys}" ORDER BY _pos').fetchall()
                        parsed: List[Dict[str, Any]] = []
                        for r in rows:
                            # rtdb_data_* 首列为 _pos
                            vals = list(r)[1:]
                            parsed.append(
                                {cols[i]: vals[i] for i in range(min(len(cols), len(vals)))}
                            )
                        tables[tname] = parsed
                    else:
                        exists_native = cur.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (tname,),
                        ).fetchone()
                        if exists_native:
                            rows = cur.execute(f'SELECT * FROM "{tname}"').fetchall()
                            tables[tname] = [dict(r) for r in rows]
            else:
                t_rows = cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                for (tname,) in t_rows:
                    rows = cur.execute(f'SELECT * FROM "{tname}"').fetchall()
                    tables[tname] = [dict(r) for r in rows]
            if tables:
                return tables
        finally:
            conn.close()

    if fallback_e_path is not None and fallback_e_path.is_file():
        return _parse_e_file_tables(fallback_e_path)
    return {}


def _is_sqlite_busy_error(exc: BaseException) -> bool:
    """判断异常是否为 SQLite 锁繁忙或数据库锁定错误。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _sqlite_rw_connect(path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    """以读写方式连接 scdfe_d.db（启用 WAL 兼容忙等待，用于写回控制设定列）。"""
    resolved = Path(path).resolve()
    conn = sqlite3.connect(str(resolved), timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(max(1000, timeout * 1000))}")
    try:
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error:
        pass
    return conn


def _normalize_yk_value(value: Any) -> int:
    """严格解析遥控（YK）目标值为 0 或 1，防止字符串 '0'/'false' 被误判为 1。"""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("遥控控制值不能为 NaN 或 Inf")
        return 1 if int(round(float(value))) != 0 else 0
    if isinstance(value, str):
        s = value.strip().lower()
        if s in {"1", "true", "on", "yes", "close", "closed"}:
            return 1
        if s in {"0", "false", "off", "no", "open", "opened"}:
            return 0
        num = _finite(s)
        if num is not None:
            return 1 if int(round(num)) != 0 else 0
    raise ValueError(f"无效的遥控控制值: {value!r}")


def _normalize_yt_value(value: Any) -> float:
    """严格解析遥调（YT）目标值为有限浮点数。"""
    num = _finite(value)
    if num is None:
        raise ValueError(f"遥调控制值必须为有限数值: {value!r}")
    return float(num)


def _normalize_soc_ratio(raw_soc: Any, unit_hint: Any = None) -> Optional[float]:
    """安全将实时 SOC 归一化至 [0.0, 1.0] 标幺值，拦截越界坏数。"""
    val = _finite(raw_soc)
    if val is None:
        return None
    u_str = str(unit_hint or "").strip()
    if "%" in u_str:
        ratio = val / 100.0
    elif val > 1.0:
        ratio = val / 100.0
    else:
        ratio = val
    if ratio < -0.05 or ratio > 1.05:
        return None
    return max(0.0, min(1.0, ratio))


def _parse_positive_int(val: Any) -> Optional[int]:
    num = _finite(val)
    if num is None:
        return None
    iv = int(round(num))
    return iv if iv > 0 else None


def load_control_point_catalog(scada_db: Path) -> Tuple[List[ScadaControlPoint], Dict[str, Any]]:
    """从 ``scdfe_d.db`` 设备宽表控制列加载四遥控制点（绝不访问 ``scdfe_c``）；
    若遇不含 ``*_cmd_status`` 列的最小测试库，则回退读取同目录 ``point_catalog.json``。
    """
    db_path = Path(scada_db)
    points: List[ScadaControlPoint] = []
    meta: Dict[str, Any] = {"source": "", "channel": "scdfe_d", "yt_count": 0, "yk_count": 0}

    if db_path.is_file():
        try:
            conn = _sqlite_ro_connect(db_path)
            try:
                t_rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'rtdb_%' ORDER BY name"
                ).fetchall()
                for (tname,) in t_rows:
                    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()]
                    col_set = set(cols)
                    if "idx" not in col_set or "name" not in col_set:
                        continue
                    cmd_cols = [c[:-11] for c in cols if c.endswith("_cmd_status") and c[:-11] in col_set]
                    if not cmd_cols:
                        continue
                    select_cols = ['"idx"', '"name"']
                    for ctrl in cmd_cols:
                        for suffix in ("_cmd_rtu", "_cmd_pnt", "_cmd_notuse", "_cmd_min", "_cmd_max"):
                            cname = f"{ctrl}{suffix}"
                            if cname in col_set:
                                select_cols.append(f'"{cname}"')
                    rows = conn.execute(f'SELECT {", ".join(select_cols)} FROM "{tname}" ORDER BY idx').fetchall()
                    for r in rows:
                        idx_val = _int_or_default(r["idx"], 0)
                        dev_name = str(r["name"] or "").strip()
                        if not dev_name:
                            continue
                        for ctrl in cmd_cols:
                            rtu_id = _parse_positive_int(r[f"{ctrl}_cmd_rtu"]) if f"{ctrl}_cmd_rtu" in r.keys() else None
                            pnt_no = _parse_positive_int(r[f"{ctrl}_cmd_pnt"]) if f"{ctrl}_cmd_pnt" in r.keys() else None
                            notuse = _int_or_default(r[f"{ctrl}_cmd_notuse"], 0) if f"{ctrl}_cmd_notuse" in r.keys() else 0
                            eng_min = _finite(r[f"{ctrl}_cmd_min"]) if f"{ctrl}_cmd_min" in r.keys() else None
                            eng_max = _finite(r[f"{ctrl}_cmd_max"]) if f"{ctrl}_cmd_max" in r.keys() else None
                            kind = "yk" if ctrl in SCDFE_D_YK_COLUMNS else "yt"
                            points.append(
                                ScadaControlPoint(
                                    kind=kind,
                                    rtu_id=rtu_id,
                                    pnt_no=pnt_no,
                                    model_table=tname,
                                    model_idx=idx_val,
                                    device_name=dev_name,
                                    dev_type=tname,
                                    metric=ctrl,
                                    name=f"{dev_name} / {ctrl}",
                                    unit="" if kind == "yk" else ("kW" if "p_" in ctrl else ""),
                                    eng_min=eng_min,
                                    eng_max=eng_max,
                                    scdfe_table=tname,
                                    scdfe_idx=idx_val,
                                    scdfe_col=ctrl,
                                    notuse=1 if notuse else 0,
                                )
                            )
                if points:
                    meta["source"] = str(db_path)
                    meta["yt_count"] = sum(1 for p in points if p.kind == "yt" and p.rtu_id and p.pnt_no)
                    meta["yk_count"] = sum(1 for p in points if p.kind == "yk" and p.rtu_id and p.pnt_no)
                    return points, meta
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    # 回退：仅当 scdfe_d 无控制列（如极简离线测试环境）时读取同目录 point_catalog.json
    scada_dir = db_path.resolve().parent
    catalog_path = scada_dir / "point_catalog.json"
    if catalog_path.is_file():
        try:
            payload = json.loads(catalog_path.read_text(encoding="utf-8"))
            for item in payload.get("points", []) or []:
                kind = str(item.get("kind", "")).strip().lower()
                if kind not in {"yt", "yk"}:
                    continue
                points.append(
                    ScadaControlPoint(
                        kind=kind,
                        rtu_id=_parse_positive_int(item.get("rtu_id")),
                        pnt_no=_parse_positive_int(item.get("pnt_no")),
                        model_table=str(item.get("model_table", "")),
                        model_idx=_int_or_default(item.get("model_idx", 0), 0),
                        device_name=str(item.get("device_name", "")),
                        dev_type=str(item.get("dev_type", "")),
                        metric=str(item.get("metric", "")),
                        name=str(item.get("name", "")),
                        unit=str(item.get("unit", "")),
                        eng_min=_finite(item.get("eng_min")),
                        eng_max=_finite(item.get("eng_max")),
                    )
                )
            meta["source"] = str(catalog_path)
            meta["yt_count"] = sum(1 for p in points if p.kind == "yt")
            meta["yk_count"] = sum(1 for p in points if p.kind == "yk")
            return points, meta
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return points, meta


class QinlingDataAdapter:
    """秦岭微电网模型、实时库（scdfe_d）、SVG 与四遥控制统一适配器（不直接访问 scdfe_c）。"""

    def __init__(
        self,
        model_db: Optional[str | Path] = None,
        scada_db: Optional[str | Path] = None,
        svg_path: Optional[str | Path] = None,
        command_endpoint: Optional[str | Path] = None,
        command_sender: Optional[Callable[[str, int, int, Any], bool]] = None,
        *,
        workspace: Optional[str | Path] = None,
        runtime: Optional[str] = None,
        scene: Optional[str] = None,
    ) -> None:
        paths = resolve_scene_paths(
            workspace=workspace,
            runtime=runtime,
            scene=scene,
            model_db=model_db,
            scada_db=scada_db,
            svg_path=svg_path,
        )
        self.workspace_root = paths.workspace_root
        self.scene = paths.scene
        self.scene_root = paths.scene_root
        self.model_db = paths.model_db
        self.scada_db = paths.scada_db
        self.svg_input_path = paths.svg_path
        self.svg_file, self.e_file = resolve_svg_file(self.svg_input_path)
        # 保留参数签名兼容旧调用方，但严禁直接连接 scdfe_c；控制通道统一面向 scdfe_d.db
        self.command_endpoint: Optional[Path] = self.scada_db
        self._custom_sender = command_sender

        self.model_tables: Dict[str, List[Dict[str, Any]]] = {}
        self.model_meta: Dict[str, Any] = {}
        self.control_points: List[ScadaControlPoint] = []
        self.control_point_meta: Dict[str, Any] = {}
        self._control_index: Dict[Tuple[str, str, str], ScadaControlPoint] = {}
        self._control_name_index: Dict[Tuple[str, str], ScadaControlPoint] = {}
        self._svg_text: str = ""
        self._svg_signature: str = ""
        self._definition_revision: int = 1
        self._boot_mono: float = time.monotonic()
        self._static_lock = threading.RLock()
        self._ro_lock = threading.Lock()
        self._ro_scada_conn: Optional[sqlite3.Connection] = None
        self._ro_scada_tables: Optional[List[str]] = None
        self._cached_device_parameters: Dict[str, List[Dict[str, Any]]] = {}
        self._cached_model_def: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        self._cached_control_defs: List[Dict[str, Any]] = []
        self._cached_set_value_rows: List[Dict[str, Any]] = []
        self._cached_run_stat_rows: List[Dict[str, Any]] = []
        self._cached_set_types_by_dev: Dict[Tuple[str, str], List[str]] = {}

        self.reload_static()

    def close(self) -> None:
        """关闭缓存的只读实时库长连接（确保临时目录与服务关闭无句柄残留）。"""
        with self._ro_lock:
            if self._ro_scada_conn is not None:
                try:
                    self._ro_scada_conn.close()
                except sqlite3.Error:
                    pass
                self._ro_scada_conn = None
            self._ro_scada_tables = None

    def reload_static(self) -> None:
        """重新加载模型静态表、SVG 接线图与四遥点表（线程安全并预构建只读静态视图缓存）。"""
        with self._static_lock:
            self.close()
            self.svg_file, self.e_file = resolve_svg_file(self.svg_input_path)
            self.model_tables = load_model_tables(self.model_db, self.e_file)
            model_rows = self.model_tables.get("Model", [])
            first = model_rows[0] if model_rows else {}
            self.model_meta = {
                "id": str(first.get("name") or "qinling"),
                "name": str(first.get("name") or "qinling"),
                "path": str(first.get("path") or ""),
                "p_base": _finite(first.get("p_base")) or 100.0,
                "u_unit": str(first.get("u_unit") or "V"),
                "p_unit": str(first.get("p_unit") or "kW"),
                "i_unit": str(first.get("i_unit") or "A"),
                "model_db": str(self.model_db),
                "scada_db": str(self.scada_db),
                "svg_file": str(self.svg_file or self.svg_input_path),
            }

            if self.svg_file is not None and self.svg_file.is_file():
                self._svg_text = self.svg_file.read_text(encoding="utf-8", errors="ignore")
                self._svg_signature = hashlib.sha256(self._svg_text.encode("utf-8")).hexdigest()[:16]
            else:
                self._svg_text = ""
                self._svg_signature = ""

            self.control_points, self.control_point_meta = load_control_point_catalog(self.scada_db)
            self._control_index.clear()
            self._control_name_index.clear()
            for pt in self.control_points:
                if pt.model_table and pt.device_name and pt.metric:
                    self._control_index[(pt.model_table, pt.device_name, pt.metric)] = pt
                if pt.device_name and pt.metric:
                    self._control_name_index.setdefault((pt.device_name, pt.metric), pt)
            self._definition_revision += 1

            # 预构建不可变静态表视图与控制定义，避免每秒采样深/浅拷贝静态模型
            self._cached_device_parameters = {
                k: [dict(row) for row in v] for k, v in self.model_tables.items()
            }
            self._cached_model_def = {
                k: {"rows": rows} for k, rows in self._cached_device_parameters.items()
            }
            c_defs = self._build_control_definitions()
            self._cached_control_defs = c_defs
            self._cached_set_value_rows = [
                row for row in c_defs if row.get("set_type") not in {"run_stat", "closed_status"}
            ]
            self._cached_run_stat_rows = [
                row for row in c_defs if row.get("set_type") in {"run_stat", "closed_status"}
            ]
            by_dev: Dict[Tuple[str, str], List[str]] = {}
            for crow in self._cached_set_value_rows:
                by_dev.setdefault(
                    (str(crow["dev_type"]), str(crow["dev_name"])), []
                ).append(str(crow["set_type"]))
            self._cached_set_types_by_dev = by_dev

    @property
    def svg_text(self) -> str:
        return self._svg_text

    @property
    def definition_revision(self) -> int:
        return self._definition_revision

    def resolve_control_point(
        self,
        dev_type: str,
        dev_name: str,
        set_type: str,
    ) -> Optional[ScadaControlPoint]:
        """将算法/人工指令目标解析为 SCADA 真实四遥点。"""
        with self._static_lock:
            metrics = SET_TYPE_TO_METRICS.get(set_type, (set_type,))
            # 对 AcE2Hydro / Hydro2DcE 自动映射到其电气侧实体（ACLoad / DCGenerator）
            candidate_targets: List[Tuple[str, str]] = [(dev_type, dev_name)]
            if dev_type == "AcE2Hydro":
                for row in self.model_tables.get("AcE2Hydro", []):
                    if str(row.get("name", "")) == dev_name:
                        load_idx = _int_or_default(row.get("idx_ac_load_t1"), -1)
                        for lrow in self.model_tables.get("ACLoad", []):
                            if _int_or_default(lrow.get("idx"), -2) == load_idx:
                                candidate_targets.append(("ACLoad", str(lrow.get("name", ""))))
            elif dev_type == "Hydro2DcE":
                for row in self.model_tables.get("Hydro2DcE", []):
                    if str(row.get("name", "")) == dev_name:
                        gen_idx = _int_or_default(row.get("idx_dc_unit_t1"), -1)
                        for grow in self.model_tables.get("DCGenerator", []):
                            if _int_or_default(grow.get("idx"), -2) == gen_idx:
                                candidate_targets.append(("DCGenerator", str(grow.get("name", ""))))

            for tbl, name in candidate_targets:
                for metric in metrics:
                    pt = self._control_index.get((tbl, name, metric))
                    if pt is not None:
                        return pt
                    pt = self._control_name_index.get((name, metric))
                    if pt is not None:
                        return pt
            return None

    def write_scdfe_d_commands_batch(
        self,
        commands: Sequence[Tuple[str, str, str, Any]],
    ) -> List[Tuple[bool, str, str, Optional[ScadaControlPoint], Optional[int]]]:
        """在单个 SQLite 读写连接与事务内批量向 ``scdfe_d.db`` 写入多条控制指令，降低锁竞争。"""
        if not commands:
            return []
        results: List[Optional[Tuple[bool, str, str, Optional[ScadaControlPoint], Optional[int]]]] = [
            None
        ] * len(commands)
        db_tasks: List[Tuple[int, str, str, ScadaControlPoint, Any]] = []

        for i, (dev_type, dev_name, set_type, value) in enumerate(commands):
            pt = self.resolve_control_point(dev_type, dev_name, set_type)
            if pt is None:
                results[i] = (
                    False,
                    "unconfigured",
                    f"未在 scdfe_d 控制列中找到映射: {dev_type}.{dev_name}.{set_type}",
                    None,
                    None,
                )
                continue
            try:
                norm_val: Any = (
                    _normalize_yk_value(value) if pt.kind == "yk" else _normalize_yt_value(value)
                )
            except ValueError as exc:
                results[i] = (False, "failed", str(exc), pt, None)
                continue

            if self._custom_sender is not None:
                try:
                    ok = bool(
                        self._custom_sender(pt.kind, int(pt.rtu_id or 0), int(pt.pnt_no or 0), norm_val)
                    )
                    results[i] = (
                        ok,
                        "dispatched" if ok else "failed",
                        "已提交(自定义测试通道)" if ok else "自定义测试通道拒绝",
                        pt,
                        int(round(time.time() * 1000)),
                    )
                except Exception as exc:
                    results[i] = (False, "failed", f"自定义通道异常: {exc}", pt, None)
                continue

            if not pt.scdfe_table or not pt.scdfe_col or pt.scdfe_idx <= 0:
                results[i] = (
                    False,
                    "unconfigured",
                    f"scdfe_d 未包含设备控制宽表列: {dev_type}.{dev_name}.{set_type}",
                    pt,
                    None,
                )
                continue

            db_tasks.append((i, dev_type, dev_name, pt, norm_val))

        if db_tasks:
            if not self.scada_db.is_file():
                for i, _dt, _dn, pt, _nv in db_tasks:
                    results[i] = (False, "failed", f"实时库不存在: {self.scada_db}", pt, None)
            else:
                max_attempts = 5
                base_delay = 0.05
                for attempt in range(max_attempts):
                    batch_results: Dict[
                        int,
                        Tuple[bool, str, str, Optional[ScadaControlPoint], Optional[int]],
                    ] = {}
                    try:
                        conn = _sqlite_rw_connect(self.scada_db, timeout=10.0)
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            now_base_ms = int(round(time.time() * 1000))
                            for i, _dt, dev_name, pt, norm_val in db_tasks:
                                tbl = pt.scdfe_table
                                col = pt.scdfe_col
                                idx = int(pt.scdfe_idx)
                                row = conn.execute(
                                    f'SELECT "{col}_cmd_time", "{col}_cmd_rtu", "{col}_cmd_pnt", "{col}_cmd_notuse" '
                                    f'FROM "{tbl}" WHERE idx = ?',
                                    (idx,),
                                ).fetchone()
                                if row is None:
                                    batch_results[i] = (
                                        False,
                                        "unconfigured",
                                        f"scdfe_d 表 {tbl} 中未找到 idx={idx}({dev_name})",
                                        pt,
                                        None,
                                    )
                                    continue
                                rtu_live = _parse_positive_int(row[f"{col}_cmd_rtu"])
                                pnt_live = _parse_positive_int(row[f"{col}_cmd_pnt"])
                                notuse_live = _int_or_default(row[f"{col}_cmd_notuse"], 0)
                                if rtu_live is None or pnt_live is None:
                                    batch_results[i] = (
                                        False,
                                        "unconfigured",
                                        f"scdfe_d 控制点 {tbl}.{dev_name}.{col} 未配置有效 RTU/点号",
                                        pt,
                                        None,
                                    )
                                    continue
                                if notuse_live:
                                    batch_results[i] = (
                                        False,
                                        "disabled",
                                        f"scdfe_d 控制点 {tbl}.{dev_name}.{col} 已禁用闭锁",
                                        pt,
                                        None,
                                    )
                                    continue
                                prev_time = _int_or_default(row[f"{col}_cmd_time"], 0)
                                cmd_time_ms = max(now_base_ms, prev_time + 1)
                                conn.execute(
                                    f'UPDATE "{tbl}" SET "{col}" = ?, "{col}_cmd_time" = ?, '
                                    f'"{col}_cmd_status" = ?, "{col}_cmd_ack_time" = NULL WHERE idx = ?',
                                    (norm_val, cmd_time_ms, SCDFE_D_CTRL_STATUS_PENDING, idx),
                                )
                                batch_results[i] = (
                                    True,
                                    "pending",
                                    f"已写入 scdfe_d ({tbl}.{col}, RTU {rtu_live}:{pnt_live}) 待回执",
                                    pt,
                                    cmd_time_ms,
                                )
                            conn.commit()
                            for i, res_item in batch_results.items():
                                results[i] = res_item
                            break
                        except BaseException:
                            try:
                                conn.rollback()
                            except sqlite3.Error:
                                pass
                            raise
                        finally:
                            conn.close()
                    except sqlite3.OperationalError as exc:
                        if _is_sqlite_busy_error(exc) and attempt < max_attempts - 1:
                            time.sleep(min(0.4, base_delay * (2**attempt)))
                            continue
                        for i, _dt, _dn, pt, _nv in db_tasks:
                            if results[i] is None:
                                results[i] = (False, "failed", f"写入 scdfe_d 控制列失败: {exc}", pt, None)
                        break
                    except sqlite3.Error as exc:
                        for i, _dt, _dn, pt, _nv in db_tasks:
                            if results[i] is None:
                                results[i] = (False, "failed", f"写入 scdfe_d 控制列失败: {exc}", pt, None)
                        break

        return [
            r if r is not None else (False, "failed", "未知下发异常", None, None)
            for r in results
        ]

    def write_scdfe_d_command(
        self,
        dev_type: str,
        dev_name: str,
        set_type: str,
        value: Any,
    ) -> Tuple[bool, str, str, Optional[ScadaControlPoint], Optional[int]]:
        """将单条控制策略直写至 ``scdfe_d.db`` 对应设备宽表控制列组。"""
        return self.write_scdfe_d_commands_batch([(dev_type, dev_name, set_type, value)])[0]

    def read_scdfe_d_command_states(
        self,
        slots: Sequence[Tuple[str, int, str]],
    ) -> Dict[Tuple[str, int, str], Dict[str, Any]]:
        """供独立回执监听线程以只读方式批量查询 ``scdfe_d.db`` 中在途指令的返回状态（复用只读长连接）。"""
        if not slots or not self.scada_db.is_file():
            return {}
        by_table: Dict[str, List[Tuple[int, str]]] = {}
        for tbl, idx, col in slots:
            if tbl and col and idx > 0:
                by_table.setdefault(tbl, []).append((int(idx), col))
        result: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        with self._ro_lock:
            for attempt in range(2):
                try:
                    if self._ro_scada_conn is None:
                        self._ro_scada_conn = _sqlite_ro_connect(self.scada_db, timeout=3.0)
                    for tbl, pairs in by_table.items():
                        idxs = sorted({i for i, _ in pairs})
                        cols = sorted({c for _, c in pairs})
                        select_parts = ['"idx"']
                        for c in cols:
                            select_parts.extend(
                                [
                                    f'"{c}"',
                                    f'"{c}_cmd_time"',
                                    f'"{c}_cmd_status"',
                                    f'"{c}_cmd_ack_time"',
                                    f'"{c}_cmd_notuse"',
                                ]
                            )
                        placeholders = ",".join("?" for _ in idxs)
                        rows = self._ro_scada_conn.execute(
                            f'SELECT {", ".join(select_parts)} FROM "{tbl}" WHERE idx IN ({placeholders})',
                            idxs,
                        ).fetchall()
                        row_by_idx = {_int_or_default(r["idx"], 0): r for r in rows}
                        for idx_val, col in pairs:
                            r = row_by_idx.get(idx_val)
                            if r is None:
                                continue
                            status_code = _int_or_default(r[f"{col}_cmd_status"], SCDFE_D_CTRL_STATUS_IDLE)
                            result[(tbl, idx_val, col)] = {
                                "value": r[col],
                                "cmd_time": _int_or_default(r[f"{col}_cmd_time"], 0) if r[f"{col}_cmd_time"] is not None else None,
                                "cmd_status": status_code,
                                "cmd_status_label": SCDFE_D_CTRL_STATUS_LABELS.get(status_code, str(status_code)),
                                "cmd_ack_time": _int_or_default(r[f"{col}_cmd_ack_time"], 0) if r[f"{col}_cmd_ack_time"] is not None else None,
                                "notuse": _int_or_default(r[f"{col}_cmd_notuse"], 0),
                            }
                    return result
                except sqlite3.Error:
                    if self._ro_scada_conn is not None:
                        try:
                            self._ro_scada_conn.close()
                        except sqlite3.Error:
                            pass
                        self._ro_scada_conn = None
                    if attempt == 1:
                        return result
        return result

    def dispatch_scada_command(
        self,
        dev_type: str,
        dev_name: str,
        set_type: str,
        value: Any,
    ) -> Tuple[bool, str, Optional[ScadaControlPoint]]:
        """兼容入口：通过 ``scdfe_d.db`` 控制列下发单条 YT/YK 指令。"""
        ok, _status, msg, pt, _cmd_time = self.write_scdfe_d_command(dev_type, dev_name, set_type, value)
        return ok, msg, pt

    def _read_scdfe_tables(self) -> Tuple[Dict[str, List[Dict[str, Any]]], Optional[float], str]:
        """只读抓取 ``scdfe_d.db`` 全部实时表（复用线程安全只读 URI 长连接与表清单缓存）。"""
        if not self.scada_db.is_file():
            self.close()
            return {}, None, f"实时数据库不存在: {self.scada_db}"
        with self._ro_lock:
            for attempt in range(2):
                try:
                    if self._ro_scada_conn is None:
                        self._ro_scada_conn = _sqlite_ro_connect(self.scada_db, timeout=5.0)
                        self._ro_scada_tables = None
                    cur = self._ro_scada_conn.cursor()
                    if self._ro_scada_tables is None:
                        t_rows = cur.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'rtdb_%' ORDER BY name"
                        ).fetchall()
                        self._ro_scada_tables = [str(r[0]) for r in t_rows]
                    result: Dict[str, List[Dict[str, Any]]] = {}
                    latest_ms: Optional[float] = None
                    for tname in self._ro_scada_tables:
                        rows = [dict(r) for r in cur.execute(f'SELECT * FROM "{tname}"').fetchall()]
                        result[tname] = rows
                        for r in rows:
                            for k, v in r.items():
                                if k.endswith("_time") and isinstance(v, (int, float)) and v > 1e11:
                                    if latest_ms is None or float(v) > latest_ms:
                                        latest_ms = float(v)
                    return result, latest_ms, ""
                except sqlite3.Error as exc:
                    if self._ro_scada_conn is not None:
                        try:
                            self._ro_scada_conn.close()
                        except sqlite3.Error:
                            pass
                        self._ro_scada_conn = None
                    self._ro_scada_tables = None
                    if attempt == 1:
                        return {}, None, f"读取实时库失败: {exc}"
        return {}, None, "读取实时库失败"

    def _build_control_definitions(self) -> List[Dict[str, Any]]:
        """生成控制引擎和前端控制指令页使用的 control 定义列表。"""
        rows: List[Dict[str, Any]] = []
        # 1. 从模型主表生成标准可控设备的控制定义
        for block, _domains in PRIMARY_DEVICE_TABLES:
            for item in self.model_tables.get(block, []):
                name = str(item.get("name", "")).strip()
                if not name:
                    continue
                kind = str(item.get("dev_type", "")).strip()
                if block in {"ACGenerator", "DCGenerator"}:
                    p_max = _finite(item.get("p_max"))
                    p_min = _finite(item.get("p_min"))
                    rated = _finite(item.get("rated_capacity")) or 0.0
                    if (p_max is None or p_max == 0.0) and rated > 0:
                        p_max = rated
                        if "storage" in kind:
                            p_min = -rated
                    self._append_control_def(rows, block, name, "p_set", "kW", p_min, p_max)
                    self._append_control_def(rows, block, name, "run_stat", "", 0.0, 1.0)
                elif block == "DCACConverter":
                    cap = _finite(item.get("rated_capacity")) or 0.0
                    ac_max = _finite(item.get("ac_p_max"))
                    ac_min = _finite(item.get("ac_p_min"))
                    dc_max = _finite(item.get("dc_p_max"))
                    dc_min = _finite(item.get("dc_p_min"))
                    if ac_max is None or (ac_max == 0 and cap > 0):
                        ac_max, ac_min = cap, -cap
                    if dc_max is None or (dc_max == 0 and cap > 0):
                        dc_max, dc_min = cap, -cap
                    self._append_control_def(rows, block, name, "p_ac_set", "kW", ac_min, ac_max)
                    self._append_control_def(rows, block, name, "p_dc_set", "kW", dc_min, dc_max)
                    self._append_control_def(rows, block, name, "run_stat", "", 0.0, 1.0)
                elif block == "DCDCConverter":
                    cap = _finite(item.get("rated_capacity")) or 0.0
                    self._append_control_def(rows, block, name, "p_set", "kW", -cap, cap)
                    self._append_control_def(rows, block, name, "run_stat", "", 0.0, 1.0)
                elif block in {"ACLoad", "DCLoad"}:
                    p_max = _finite(item.get("p_max")) or _finite(item.get("rated_capacity")) or 0.0
                    self._append_control_def(rows, block, name, "p_set", "kW", 0.0, p_max if p_max > 0 else None)
                    self._append_control_def(rows, block, name, "run_stat", "", 0.0, 1.0)
                elif block in {"ACBreak", "DCBreak"}:
                    self._append_control_def(rows, block, name, "closed_status", "", 0.0, 1.0)
                elif block in {"AcE2Hydro", "Hydro2DcE"}:
                    self._append_control_def(rows, block, name, "p_set", "kW", 0.0, None)
                    self._append_control_def(rows, block, name, "run_stat", "", 0.0, 1.0)
        return rows

    def _append_control_def(
        self,
        rows: List[Dict[str, Any]],
        dev_type: str,
        dev_name: str,
        set_type: str,
        unit: str,
        min_val: Optional[float],
        max_val: Optional[float],
    ) -> None:
        pt = self.resolve_control_point(dev_type, dev_name, set_type)
        rows.append(
            {
                "dev_type": dev_type,
                "dev_name": dev_name,
                "set_type": set_type,
                "unit": unit,
                "min": min_val,
                "max": max_val,
                "kind": pt.kind if pt else ("yk" if set_type in {"run_stat", "closed_status"} else "yt"),
                "rtu_id": pt.rtu_id if pt else None,
                "pnt_no": pt.pnt_no if pt else None,
                "point_name": pt.name if pt else f"{dev_name} / {set_type}",
                "scada_mapped": pt is not None,
            }
        )

    def read_snapshot(self) -> Tuple[Dict[str, Any], float, str]:
        """读取当前秦岭实时快照，返回 ``(snapshot, age_seconds, error_text)``。"""
        now_dt = datetime.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_hms = now_dt.strftime("%H:%M:%S")
        now_epoch = time.time()

        scada_tables, latest_ms, scada_error = self._read_scdfe_tables()

        # 按 (table, idx) 与 (table, name) 建立快速索引
        scada_by_idx: Dict[Tuple[str, int], Dict[str, Any]] = {}
        scada_by_name: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for tname, trows in scada_tables.items():
            for r in trows:
                idx = _int_or_default(r.get("idx"), -1)
                name = str(r.get("name") or "").strip()
                if idx >= 0:
                    scada_by_idx[(tname, idx)] = r
                if name:
                    scada_by_name[(tname, name)] = r

        # 计算储能 SOC 映射（从 ACStorageGen / DCStorageGen 映射到对应 ACGenerator / DCGenerator idx）
        ac_soc_by_gen_idx: Dict[int, Tuple[float, Optional[int], Optional[int]]] = {}
        for ext in self.model_tables.get("ACStorageGen", []):
            ext_idx = _int_or_default(ext.get("idx"), -1)
            gen_idx = _int_or_default(ext.get("idx_acgenerator"), -1)
            srow = scada_by_idx.get(("ACStorageGen", ext_idx))
            if srow is not None:
                soc_val = _normalize_soc_ratio(srow.get("soc"), srow.get("soc_unit"))
                if soc_val is not None:
                    ac_soc_by_gen_idx[gen_idx] = (
                        soc_val,
                        srow.get("soc_rtu"),
                        srow.get("soc_pnt"),
                    )

        dc_soc_by_gen_idx: Dict[int, Tuple[float, Optional[int], Optional[int]]] = {}
        for ext in self.model_tables.get("DCStorageGen", []):
            ext_idx = _int_or_default(ext.get("idx"), -1)
            gen_idx = _int_or_default(ext.get("idx_dcgenerator"), -1)
            srow = scada_by_idx.get(("DCStorageGen", ext_idx))
            if srow is not None:
                soc_val = _normalize_soc_ratio(srow.get("soc"), srow.get("soc_unit"))
                if soc_val is not None:
                    dc_soc_by_gen_idx[gen_idx] = (
                        soc_val,
                        srow.get("soc_rtu"),
                        srow.get("soc_pnt"),
                    )

        # 构造 devices、device_states 与 measurements.scada
        devices: List[Dict[str, Any]] = []
        device_states: List[Dict[str, Any]] = []
        scada_meas: List[Dict[str, Any]] = []
        meas_defs: List[Dict[str, Any]] = []

        def add_meas(
            dev_type: str,
            dev_name: str,
            meas_type: str,
            value: Any,
            unit: str = "",
            srow: Optional[Mapping[str, Any]] = None,
            field_prefix: str = "",
            valid: Optional[int] = None,
        ) -> None:
            num = _finite(value)
            qual = None
            rtu_id = None
            pnt_no = None
            ts_ms = None
            if srow is not None and field_prefix:
                qual = srow.get(f"{field_prefix}_qual")
                rtu_id = srow.get(f"{field_prefix}_rtu")
                pnt_no = srow.get(f"{field_prefix}_pnt")
                ts_ms = srow.get(f"{field_prefix}_time")
            is_valid = 1 if (num is not None and (valid is None or valid == 1)) else 0
            ts_str = (
                datetime.fromtimestamp(float(ts_ms) / 1000.0).isoformat(timespec="seconds")
                if isinstance(ts_ms, (int, float)) and ts_ms > 1e11
                else now_iso
            )
            scada_meas.append(
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "meas_type": meas_type,
                    "value": num,
                    "valid": is_valid,
                    "quality": _int_or_default(qual, 0),
                    "unit": unit,
                    "timestamp": ts_str,
                    "rtu_id": rtu_id,
                    "pnt_no": pnt_no,
                }
            )
            meas_defs.append(
                {
                    "dev_type": dev_type,
                    "dev_name": dev_name,
                    "meas_type": meas_type,
                    "unit": unit,
                    "enabled": 1,
                }
            )

        # 汇总气象量（风速、辐照度、气温）
        wind_speeds = [
            float(r["wind_speed"])
            for r in scada_tables.get("ACWindGen", [])
            if _finite(r.get("wind_speed")) is not None
        ]
        irradiances = [
            float(r["irradiance"])
            for r in (scada_tables.get("ACPVGen", []) + scada_tables.get("DCPVGen", []))
            if _finite(r.get("irradiance")) is not None
        ]
        if wind_speeds:
            ws_avg = sum(wind_speeds) / len(wind_speeds)
            add_meas("Environment", "weather", "WIND_SPEED", ws_avg, "m/s")
        if irradiances:
            irr_avg = sum(irradiances) / len(irradiances)
            add_meas("Environment", "weather", "SOLAR_IRRADIANCE", irr_avg, "W/m2")
        # 秦岭环境温度如实测无值则提供标准 25°C 参考（算法用做 PV 温度修正）
        module_temps = [
            float(r["module_temp"])
            for r in (scada_tables.get("ACPVGen", []) + scada_tables.get("DCPVGen", []))
            if _finite(r.get("module_temp")) is not None
        ]
        air_temp = (sum(module_temps) / len(module_temps)) if module_temps else 25.0
        add_meas("Environment", "weather", "AIR_TEMP", air_temp, "°C")

        # 氢能系统索引（用于 AcE2Hydro / Hydro2DcE 聚合）
        ac_load_scada_by_idx = {
            _int_or_default(r.get("idx"), -1): r for r in scada_tables.get("ACLoad", [])
        }
        dc_gen_scada_by_idx = {
            _int_or_default(r.get("idx"), -1): r for r in scada_tables.get("DCGenerator", [])
        }
        hydro_src_scada_by_idx = {
            _int_or_default(r.get("idx"), -1): r for r in scada_tables.get("HydroSource", [])
        }
        hydro_load_scada_by_idx = {
            _int_or_default(r.get("idx"), -1): r for r in scada_tables.get("HydroLoad", [])
        }

        for block, domains in PRIMARY_DEVICE_TABLES:
            for item in self.model_tables.get(block, []):
                idx = _int_or_default(item.get("idx"), 0)
                name = str(item.get("name", "")).strip()
                if not name:
                    continue
                srow = scada_by_idx.get((block, idx)) or scada_by_name.get((block, name))
                raw_copy = dict(item)
                dev_kind = str(item.get("dev_type") or "").strip()

                # 控制模式
                if block == "DCACConverter":
                    ac_ctrl = str(item.get("ac_control_type") or "").strip().upper()
                    dc_ctrl = str(item.get("dc_control_type") or "").strip().upper()
                    mode = ac_ctrl if ac_ctrl and ac_ctrl != "NONE" else dc_ctrl
                elif block == "DCDCConverter":
                    i_ctrl = str(item.get("i_control_type") or "").strip().upper()
                    j_ctrl = str(item.get("j_control_type") or "").strip().upper()
                    mode = i_ctrl if i_ctrl and i_ctrl != "NONE" else j_ctrl
                else:
                    mode = str(item.get("control_type") or "").strip().upper()

                # 实时运行态与开关位
                run_val = item.get("run_stat", 1)
                if srow is not None and srow.get("run") is not None:
                    run_val = _int_or_default(srow.get("run"), 1)
                elif srow is not None and srow.get("position") is not None:
                    run_val = _int_or_default(srow.get("position"), 1)
                run_stat = _int_or_default(run_val, 1)

                closed_status = _int_or_default(item.get("status", 1), 1)
                if srow is not None and srow.get("position") is not None:
                    closed_status = _int_or_default(srow.get("position"), closed_status)

                # 初始 set_values
                set_values: Dict[str, Any] = {}
                for k in ("p_set", "q_set", "v_set", "i_set", "p_ac_set", "q_ac_set", "p_dc_set", "v_ac_set", "v_dc_set", "flow_set"):
                    if k in item and _finite(item.get(k)) is not None:
                        set_values[k] = float(item[k])

                dev_record: Dict[str, Any] = {
                    "dev_type": block,
                    "model_block": block,
                    "idx": idx,
                    "dev_name": name,
                    "name": name,
                    "device_kind": dev_kind,
                    "mode": mode,
                    "control_type": mode,
                    "run_stat": run_stat,
                    "status": closed_status if block in {"ACBreak", "DCBreak"} else run_stat,
                    "closed_status": closed_status,
                    "rated_capacity": _finite(item.get("rated_capacity")) or 0.0,
                    "terminal_domains": list(domains),
                    "set_values": set_values,
                    "raw": raw_copy,
                }

                # 挂载储能/储氢 SOC 及各类实时量测
                if block == "ACGenerator":
                    if idx in ac_soc_by_gen_idx:
                        soc_v, soc_rtu, soc_pnt = ac_soc_by_gen_idx[idx]
                        dev_record["soc_curr"] = soc_v
                        scada_meas.append(
                            {
                                "dev_type": block,
                                "dev_name": name,
                                "meas_type": "SOC",
                                "value": soc_v,
                                "valid": 1,
                                "quality": 0,
                                "unit": "",
                                "timestamp": now_iso,
                                "rtu_id": soc_rtu,
                                "pnt_no": soc_pnt,
                            }
                        )
                    if srow is not None:
                        add_meas(block, name, "P_GEN", srow.get("p"), "kW", srow, "p")
                        add_meas(block, name, "Q_GEN", srow.get("q"), "kvar", srow, "q")
                        add_meas(block, name, "UAB", srow.get("uab"), "V", srow, "uab")
                        add_meas(block, name, "IA", srow.get("ia"), "A", srow, "ia")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "DCGenerator":
                    if idx in dc_soc_by_gen_idx:
                        soc_v, soc_rtu, soc_pnt = dc_soc_by_gen_idx[idx]
                        dev_record["soc_curr"] = soc_v
                        scada_meas.append(
                            {
                                "dev_type": block,
                                "dev_name": name,
                                "meas_type": "SOC",
                                "value": soc_v,
                                "valid": 1,
                                "quality": 0,
                                "unit": "",
                                "timestamp": now_iso,
                                "rtu_id": soc_rtu,
                                "pnt_no": soc_pnt,
                            }
                        )
                    if srow is not None:
                        add_meas(block, name, "P_GEN", srow.get("p"), "kW", srow, "p")
                        add_meas(block, name, "U", srow.get("u"), "V", srow, "u")
                        add_meas(block, name, "I", srow.get("i"), "A", srow, "i")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "ACLoad":
                    if srow is not None:
                        add_meas(block, name, "P_LOAD", srow.get("p"), "kW", srow, "p")
                        add_meas(block, name, "Q_LOAD", srow.get("q"), "kvar", srow, "q")
                        add_meas(block, name, "UAB", srow.get("uab"), "V", srow, "uab")
                        add_meas(block, name, "IA", srow.get("ia"), "A", srow, "ia")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "DCLoad":
                    if srow is not None:
                        add_meas(block, name, "P_LOAD", srow.get("p"), "kW", srow, "p")
                        add_meas(block, name, "U", srow.get("u"), "V", srow, "u")
                        add_meas(block, name, "I", srow.get("i"), "A", srow, "i")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "DCACConverter":
                    if srow is not None:
                        add_meas(block, name, "P_AC", srow.get("ac_p"), "kW", srow, "ac_p")
                        add_meas(block, name, "Q_AC", srow.get("ac_q"), "kvar", srow, "ac_q")
                        add_meas(block, name, "P_DC", srow.get("dc_p"), "kW", srow, "dc_p")
                        add_meas(block, name, "U_AC", srow.get("ac_uab"), "V", srow, "ac_uab")
                        add_meas(block, name, "U_DC", srow.get("dc_u"), "V", srow, "dc_u")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "DCDCConverter":
                    if srow is not None:
                        add_meas(block, name, "P_I", srow.get("i_p"), "kW", srow, "i_p")
                        add_meas(block, name, "P_J", srow.get("j_p"), "kW", srow, "j_p")
                        add_meas(block, name, "U_I", srow.get("i_u"), "V", srow, "i_u")
                        add_meas(block, name, "U_J", srow.get("j_u"), "V", srow, "j_u")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block in {"ACBreak", "DCBreak"}:
                    if srow is not None:
                        add_meas(block, name, "CLOSED_STATUS", closed_status, "", srow, "position")
                        i_field = "ia" if block == "ACBreak" else "i"
                        add_meas(block, name, "IA" if block == "ACBreak" else "I", srow.get(i_field), "A", srow, i_field)

                elif block in {"ACBranch", "ACZeroBranch"}:
                    if srow is not None:
                        add_meas(block, name, "P_I", srow.get("i_p"), "kW", srow, "i_p")
                        add_meas(block, name, "Q_I", srow.get("i_q"), "kvar", srow, "i_q")
                        add_meas(block, name, "IA", srow.get("i_ia"), "A", srow, "i_ia")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "DCBranch":
                    if srow is not None:
                        add_meas(block, name, "P_I", srow.get("i_p"), "kW", srow, "i_p")
                        add_meas(block, name, "P_J", srow.get("j_p"), "kW", srow, "j_p")
                        add_meas(block, name, "I", srow.get("i_i"), "A", srow, "i_i")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "AcE2Hydro":
                    load_srow = ac_load_scada_by_idx.get(_int_or_default(item.get("idx_ac_load_t1"), -1))
                    hsrc_srow = hydro_src_scada_by_idx.get(_int_or_default(item.get("idx_h2_unit_t2"), -1))
                    p_val = srow.get("p") if (srow and _finite(srow.get("p")) is not None) else (load_srow.get("p") if load_srow else None)
                    fl_val = srow.get("flow") if (srow and _finite(srow.get("flow")) is not None) else (hsrc_srow.get("flow") if hsrc_srow else None)
                    pr_val = srow.get("pressure") if (srow and _finite(srow.get("pressure")) is not None) else (hsrc_srow.get("pressure") if hsrc_srow else None)
                    add_meas(block, name, "P_LOAD", p_val, "kW", load_srow or srow, "p")
                    add_meas(block, name, "FLOW", fl_val, "Nm3/h", hsrc_srow or srow, "flow")
                    add_meas(block, name, "PRESSURE", pr_val, "MPa", hsrc_srow or srow, "pressure")
                    add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "Hydro2DcE":
                    gen_srow = dc_gen_scada_by_idx.get(_int_or_default(item.get("idx_dc_unit_t1"), -1))
                    hld_srow = hydro_load_scada_by_idx.get(_int_or_default(item.get("idx_h2_load_t2"), -1))
                    p_val = srow.get("p") if (srow and _finite(srow.get("p")) is not None) else (gen_srow.get("p") if gen_srow else None)
                    fl_val = srow.get("flow") if (srow and _finite(srow.get("flow")) is not None) else (hld_srow.get("flow") if hld_srow else None)
                    pr_val = srow.get("pressure") if (srow and _finite(srow.get("pressure")) is not None) else (hld_srow.get("pressure") if hld_srow else None)
                    add_meas(block, name, "P_GEN", p_val, "kW", gen_srow or srow, "p")
                    add_meas(block, name, "FLOW", fl_val, "Nm3/h", hld_srow or srow, "flow")
                    add_meas(block, name, "PRESSURE", pr_val, "MPa", hld_srow or srow, "pressure")
                    add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block == "HydroStorage":
                    if srow is not None:
                        soc_v = _normalize_soc_ratio(srow.get("soc"), srow.get("soc_unit"))
                        if soc_v is not None:
                            dev_record["soc_curr"] = soc_v
                        add_meas(block, name, "SOC", soc_v, "", srow, "soc")
                        add_meas(block, name, "PRESSURE", srow.get("pressure"), "MPa", srow, "pressure")
                        add_meas(block, name, "FLOW", srow.get("flow"), "Nm3/h", srow, "flow")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                elif block in {"HydroSource", "HydroLoad"}:
                    if srow is not None:
                        add_meas(block, name, "PRESSURE", srow.get("pressure"), "MPa", srow, "pressure")
                        add_meas(block, name, "FLOW", srow.get("flow"), "Nm3/h", srow, "flow")
                        add_meas(block, name, "RUN_STAT", run_stat, "", srow, "run")

                devices.append(dev_record)
                device_states.append(
                    {
                        "dev_type": block,
                        "dev_name": name,
                        "run_stat": run_stat,
                        "dead_island": 0,
                    }
                )

        # 补充节点电压量测（便于接线图与量测页展示）
        for node_tbl, u_col in (("ACNode", "uab"), ("DCNode", "u")):
            for r in scada_tables.get(node_tbl, []):
                nname = str(r.get("name") or "").strip()
                if not nname:
                    continue
                if _finite(r.get(u_col)) is not None:
                    add_meas(node_tbl, nname, "UAB" if u_col == "uab" else "U", r.get(u_col), "V", r, u_col)

        # 数据陈旧度计算
        if latest_ms is not None:
            age_seconds = max(0.0, now_epoch - (latest_ms / 1000.0))
            sample_iso = datetime.fromtimestamp(latest_ms / 1000.0).isoformat(timespec="seconds")
        else:
            age_seconds = 0.0 if not scada_error else 9999.0
            sample_iso = now_iso

        minute_of_day = now_dt.hour * 60 + now_dt.minute + now_dt.second / 60.0
        with self._static_lock:
            control_defs = self._cached_control_defs
            set_value_rows = self._cached_set_value_rows
            run_stat_rows = self._cached_run_stat_rows
            set_types_by_dev = self._cached_set_types_by_dev
            dev_params_cached = self._cached_device_parameters
            model_def_cached = self._cached_model_def
            model_meta_copy = dict(self.model_meta)
            def_rev = self._definition_revision
            svg_sig = self._svg_signature
            svg_ok = bool(self._svg_text)
            svg_f_str = str(self.svg_file or "")

        for dev in devices:
            dev["set_types"] = set_types_by_dev.get(
                (str(dev["dev_type"]), str(dev["dev_name"])), []
            )

        monotonic_sec = round(max(0.0, time.monotonic() - self._boot_mono), 3)
        snapshot: Dict[str, Any] = {
            "model": model_meta_copy,
            "clock": {
                "time": now_hms,
                "timestamp": now_iso,
                "sample_timestamp": sample_iso,
                "absolute_minute": round(minute_of_day, 4),
                "absolute_second": monotonic_sec,
                "minute": int(minute_of_day),
                "step_minutes": 1.0,
                "speed": 1.0,
                "running": True,
                "state": "running" if not scada_error else "degraded",
            },
            "measurement_clock": {
                "timestamp": sample_iso,
                "epoch_ms": latest_ms,
                "age_seconds": round(age_seconds, 3),
                "absolute_second": monotonic_sec,
            },
            "devices": devices,
            "device_states": device_states,
            "device_parameters": dev_params_cached,
            "definitions": {
                "model": model_def_cached,
                "control": {
                    "SetValue": {"rows": set_value_rows},
                    "RunStat": {"rows": run_stat_rows},
                },
                "control_list": control_defs,
                "measurement": meas_defs,
            },
            "measurements": {
                "scada": scada_meas,
                "definitions": meas_defs,
            },
            "settings": {
                "modes": [],
            },
            "static_meta": {
                "definition_revision": def_rev,
                "diagram": {
                    "path": svg_f_str,
                    "signature": svg_sig,
                    "available": svg_ok,
                },
                "scada_command": {
                    "channel": "scdfe_d",
                    "endpoint": str(self.scada_db),
                    "available": bool(
                        self._custom_sender is not None
                        or (
                            self.scada_db.is_file()
                            and (
                                self.control_point_meta.get("yt_count", 0) > 0
                                or self.control_point_meta.get("yk_count", 0) > 0
                            )
                        )
                    ),
                    "yt_count": self.control_point_meta.get("yt_count", 0),
                    "yk_count": self.control_point_meta.get("yk_count", 0),
                },
            },
            "environment": {
                "wind_speed": round(sum(wind_speeds) / len(wind_speeds), 3) if wind_speeds else None,
                "solar_irradiance": round(sum(irradiances) / len(irradiances), 3) if irradiances else None,
                "air_temperature": round(air_temp, 2),
                "sample_timestamp": sample_iso,
            },
        }
        return snapshot, age_seconds, scada_error
