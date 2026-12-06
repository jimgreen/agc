"""秦岭微电网 AGC 算法后台与 Web HMI 统一启动入口。

场景与工作区默认直接从同模块 ``config.py``（``WORKSPACE`` / ``SCENE``）读取，
监听地址与端口读取同目录 ``startup.json``；命令行传入 ``--workspace``、``--scene``
或其他参数时优先使用命令行指定值。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web.agc_server import main as serve_main, parse_args as serve_parse_args


def build_effective_argv(argv: Optional[Sequence[str]] = None) -> list[str]:
    """合并 startup.json 可选默认值与用户命令行参数（用户参数始终在后并优先覆盖）。"""
    user_args = list(sys.argv[1:] if argv is None else argv)
    startup_file = ROOT / "startup.json"
    defaults: list[str] = []
    if startup_file.is_file():
        cfg = json.loads(startup_file.read_text(encoding="utf-8"))
        mapping = {
            "host": "--host",
            "port": "--port",
            "workspace": "--workspace",
            "scene": "--scene",
            "model_db": "--model-db",
            "scada_db": "--scada-db",
            "svg_path": "--svg",
            "agc_db": "--agc-db",
        }
        for key, flag in mapping.items():
            if key in cfg and cfg[key] is not None:
                defaults.extend([flag, str(cfg[key])])
    return defaults + user_args


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析合并后的启动参数。"""
    return serve_parse_args(build_effective_argv(argv))


def main(argv: Optional[Sequence[str]] = None) -> int:
    return serve_main(build_effective_argv(argv))


if __name__ == "__main__":
    raise SystemExit(main())
