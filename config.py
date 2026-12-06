"""AGC 全局运行配置模块（workspace 与 scene）。

使用约定：
1. 各入口程序与数据/服务层默认直接从本模块读取 ``WORKSPACE`` 与 ``SCENE``，不在业务代码中写死路径；
2. 当命令行参数或函数调用显式指定 ``workspace`` / ``scene`` 时，优先使用显式指定值；
   未指定（``None``）时才回退至本模块配置值。
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Optional

# AGC 模块仓库根目录
PROJECT_ROOT: Path = Path(__file__).resolve().parent

# 默认工作区根目录：支持绝对路径，或相对于 PROJECT_ROOT 的相对路径
WORKSPACE: str = "../workspace"

# 默认场景子路径（相对于 WORKSPACE，例如 "realtime/qinling"、"simulation/qinling"；
# 留空 "" 表示直接使用 WORKSPACE 根目录）
SCENE: str = "realtime/qinling"


@dataclass(frozen=True)
class ScenePaths:
    """场景标准目录与核心数据文件路径集合。"""

    workspace_root: Path
    scene: str
    scene_root: Path
    model_db: Path
    scada_db: Path
    svg_path: Path
    agc_db: Path
    model_file: Path


def normalize_scene(value: str | os.PathLike[str] | None) -> str:
    """规范化并校验场景相对路径，禁止绝对路径与向上穿越（..）。"""
    if value is None:
        return ""
    raw = os.fspath(value).strip()
    if not raw or raw in (".", "./", ".\\"):
        return ""
    if PureWindowsPath(raw).is_absolute() or PurePosixPath(raw).is_absolute() or raw.startswith(("/", "\\")):
        raise ValueError(f"scene 必须是相对于 workspace 的子路径，不能使用绝对路径：{raw!r}")
    parts: list[str] = []
    for part in raw.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"scene 不能包含向上穿越路径 '..'：{raw!r}")
        parts.append(part)
    return "/".join(parts)


def get_workspace(
    workspace: str | os.PathLike[str] | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> Path:
    """获取生效的 workspace 根目录（显式参数优先，否则取 config.WORKSPACE）。"""
    base = Path(root).resolve() if root is not None else PROJECT_ROOT
    selected: str | os.PathLike[str]
    if workspace is None or (isinstance(workspace, str) and not workspace.strip()):
        selected = WORKSPACE
    else:
        selected = workspace
    candidate = Path(selected)
    if not candidate.is_absolute():
        candidate = base / candidate
    return Path(os.path.abspath(candidate))


def get_scene(scene: str | os.PathLike[str] | None = None) -> str:
    """获取生效的场景路径（显式 scene 参数优先，否则取 config.SCENE）。"""
    if scene is not None:
        return normalize_scene(scene)
    return normalize_scene(SCENE)


def resolve_workspace_root(
    workspace: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> tuple[Path, str]:
    """解析最终生效的场景根目录路径与规范化场景名称：``(scene_root, active_scene)``。"""
    workspace_root = get_workspace(workspace, root=root)
    active_scene = get_scene(scene)
    if not active_scene:
        return workspace_root, ""
    effective = Path(os.path.abspath(workspace_root / active_scene))
    try:
        effective.relative_to(workspace_root)
    except ValueError as error:
        raise ValueError(f"scene 路径不能超出 workspace 根目录：{active_scene!r}") from error
    return effective, active_scene


def _discover_scene_model_paths(scene_root: Path, active_scene: str) -> tuple[Path, Path]:
    """根据场景根目录推导默认 ``(svg_path, model_file)``。"""
    leaf = PurePosixPath(active_scene).name if active_scene else scene_root.name
    if not leaf:
        leaf = "model"
    model_dir = scene_root / "model"
    expected_e = model_dir / f"{leaf}.e"
    expected_svg = model_dir / f"{leaf}.svg"

    model_file = expected_e
    if not expected_e.is_file() and model_dir.is_dir():
        e_candidates = sorted(
            p for p in model_dir.glob("*.e") if p.is_file() and p.name.lower() != "dev_ctrl.e"
        )
        if e_candidates:
            model_file = e_candidates[0]

    if expected_e.is_file():
        svg_path = expected_e
    elif expected_svg.is_file():
        svg_path = expected_svg
    elif model_file.is_file():
        svg_path = model_file
    elif model_dir.is_dir():
        svg_candidates = sorted(p for p in model_dir.glob("*.svg") if p.is_file())
        svg_path = svg_candidates[0] if svg_candidates else expected_e
    else:
        svg_path = expected_e

    return svg_path, model_file


def resolve_scene_paths(
    workspace: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
    model_db: Optional[str | os.PathLike[str]] = None,
    scada_db: Optional[str | os.PathLike[str]] = None,
    svg_path: Optional[str | os.PathLike[str]] = None,
    agc_db: Optional[str | os.PathLike[str]] = None,
    use_env: bool = True,
) -> ScenePaths:
    """统一解析生效场景及各核心文件路径。

    优先级：
    1. 显式传入的单文件路径参数（``model_db`` / ``scada_db`` / ``svg_path`` / ``agc_db``）；
    2. 显式传入的 ``workspace`` / ``scene`` 参数（未指定项自动回退 ``config.py`` 配置）；
    3. 仅当未显式指定 ``workspace`` 与 ``scene`` 且 ``use_env=True`` 时，兼容 ``AGC_*`` 环境变量；
    4. 本模块 ``WORKSPACE`` 与 ``SCENE`` 配置值。
    """
    explicit_ws = workspace is not None and (not isinstance(workspace, str) or bool(workspace.strip()))
    explicit_scene = scene is not None

    eff_ws_arg: str | os.PathLike[str] | None = workspace if explicit_ws else None
    eff_scene_arg: str | os.PathLike[str] | None = scene if explicit_scene else None

    if use_env and not explicit_ws:
        env_ws = os.environ.get("AGC_WORKSPACE", "").strip()
        if env_ws:
            eff_ws_arg = env_ws
    if use_env and not explicit_scene and "AGC_SCENE" in os.environ:
        eff_scene_arg = os.environ.get("AGC_SCENE")

    workspace_root = get_workspace(eff_ws_arg, root=root)
    scene_root, active_scene = resolve_workspace_root(eff_ws_arg, eff_scene_arg, root=root)
    default_svg, default_model_file = _discover_scene_model_paths(scene_root, active_scene)

    allow_file_env = bool(use_env and not explicit_ws and not explicit_scene)

    def _pick(
        explicit_val: Optional[str | os.PathLike[str]],
        env_key: str,
        default_path: Path,
    ) -> Path:
        if explicit_val is not None and str(explicit_val).strip() != "":
            return Path(explicit_val)
        if allow_file_env:
            env_val = os.environ.get(env_key, "").strip()
            if env_val:
                return Path(env_val)
        return default_path

    resolved_svg = _pick(svg_path, "AGC_SVG_PATH", default_svg)
    resolved_model_file = (
        resolved_svg if resolved_svg.suffix.lower() == ".e" else default_model_file
    )

    return ScenePaths(
        workspace_root=workspace_root,
        scene=active_scene,
        scene_root=scene_root,
        model_db=_pick(model_db, "AGC_MODEL_DB", scene_root / "sqldb" / "model" / "devices.db"),
        scada_db=_pick(scada_db, "AGC_SCADA_DB", scene_root / "sqldb" / "scada" / "scdfe_d.db"),
        svg_path=resolved_svg,
        agc_db=_pick(agc_db, "AGC_DB", scene_root / "sqldb" / "agc" / "agc.db"),
        model_file=resolved_model_file,
    )


def add_workspace_scene_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """为入口程序 CLI 解析器统一注册 ``--workspace`` 与 ``--scene`` 参数。"""
    parser.add_argument(
        "--workspace",
        "--workspace-dir",
        dest="workspace",
        type=str,
        default=None,
        help="工作区根目录（有指定值用指定值，未指定时读取 config.WORKSPACE）",
    )
    parser.add_argument(
        "--scene",
        dest="scene",
        type=str,
        default=None,
        help="场景名称或相对子路径（有指定值用指定值，未指定时读取 config.SCENE）",
    )
    return parser
