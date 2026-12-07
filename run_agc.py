"""秦岭微电网 AGC 算法后台与 Web HMI 统一启动入口。

工作区、运行态、场景、监听地址与端口默认统一从同模块 ``config.py``
（``WORKSPACE`` / ``RUNTIME`` / ``SCENE`` / ``HOST`` / ``PORTS["web"]``）读取；
若同目录 ``startup.json`` 中存在显式覆盖项则次优先，命令行显式参数优先级最高。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as _agc_config
from web.agc_server import main as serve_main, parse_args as serve_parse_args


def _maybe_daemonize(
    service_name: str,
    *,
    script: Path,
    argv: Sequence[str],
    cwd: Path,
    log_dir: Path,
    url_hint: str = "",
) -> tuple[bool, list[str]]:
    """优先调用上级公共 web_daemon.py，缺失时平滑回退到前台运行。"""
    for candidate in (ROOT.parent / "web_daemon.py", ROOT / "web_daemon.py"):
        if candidate.is_file():
            mod_key = "_codex_web_daemon"
            mod = sys.modules.get(mod_key)
            cached = getattr(mod, "__file__", None) if mod is not None else None
            if mod is None or not cached or Path(cached).resolve() != candidate.resolve():
                spec = importlib.util.spec_from_file_location(mod_key, candidate)
                if spec is not None and spec.loader is not None:
                    loaded = importlib.util.module_from_spec(spec)
                    sys.modules[mod_key] = loaded
                    spec.loader.exec_module(loaded)
                    mod = loaded
            fn = getattr(mod, "maybe_daemonize", None)
            if callable(fn):
                return fn(
                    service_name,
                    script=script,
                    argv=argv,
                    cwd=cwd,
                    log_dir=log_dir,
                    url_hint=url_hint,
                )
    cleaned = [tok for tok in argv if tok not in {"--daemon", "--background", "--foreground"}]
    return False, cleaned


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
            "runtime": "--runtime",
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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    effective_argv = build_effective_argv(raw_argv)
    # 先校验命令行参数与 --help，避免参数错误时转入后台
    args = serve_parse_args(effective_argv)
    bind_host = _agc_config.get_host(args.host)
    if args.port == 0 and not isinstance(args.port, bool):
        bind_port = 0
    else:
        bind_port = _agc_config.get_port("web", override=args.port)
    url_hint = f"http://{bind_host}:{bind_port}/" if bind_port else f"http://{bind_host}/"
    daemonized, cleaned_user_argv = _maybe_daemonize(
        "agc_web",
        script=Path(__file__).resolve(),
        argv=raw_argv,
        cwd=ROOT,
        log_dir=ROOT / "log",
        url_hint=url_hint,
    )
    if daemonized:
        return 0
    return serve_main(build_effective_argv(cleaned_user_argv))


if __name__ == "__main__":
    raise SystemExit(main())
