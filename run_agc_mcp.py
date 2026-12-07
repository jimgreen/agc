"""秦岭微电网 AGC 控制系统独立 MCP 服务启动入口。

默认以标准 Streamable HTTP 协议运行（暴露 ``POST /mcp`` 与 ``POST /api/mcp``），
同时支持 ``--transport stdio`` 模式供本地命令行智能体拉起。

说明：若已启动主服务 ``python -X utf8 run_agc.py``，主服务本身已直接内置挂载
``http://127.0.0.1:8765/mcp`` 与 ``http://127.0.0.1:8765/api/mcp``，AI 客户端
可直接连接，无需重复启动本脚本；本脚本适用于独立端口代理、自定义前缀或 stdio 场景。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from agc_mcp import AGCBackendBridge, AGCMcpServer, SUPPORTED_PROTOCOL_VERSIONS
from config import add_config_arguments, resolve_scene_paths


def _load_startup_defaults() -> dict[str, Any]:
    startup_file = ROOT / "startup.json"
    if startup_file.is_file():
        try:
            return json.loads(startup_file.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _create_standalone_http_server(
    mcp_server: AGCMcpServer,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
):
    from web.agc_server import ExclusiveThreadingHTTPServer

    resolved_host = config.get_host(host)
    if port == 0 and not isinstance(port, bool):
        resolved_port = 0
    else:
        resolved_port = config.get_port("mcp", override=port)

    mcp_paths = {"/mcp", "/api/mcp"}

    class StandaloneMcpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Authorization",
            )
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, MCP-Protocol-Version")

        def _send_mcp(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            session_id: Optional[str] = None,
        ) -> None:
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            use_gzip = (
                len(body) >= 512
                and "gzip" in accept_enc
                and not content_type.startswith("text/event-stream")
            )
            out = gzip.compress(body, compresslevel=4) if use_gzip else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(out)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("MCP-Protocol-Version", SUPPORTED_PROTOCOL_VERSIONS[0])
            if session_id:
                self.send_header("Mcp-Session-Id", session_id)
            self._send_cors()
            self.end_headers()
            if out:
                self.wfile.write(out)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path not in mcp_paths:
                self._send_mcp(HTTPStatus.NOT_FOUND, b'{"error":"Not Found"}', "application/json; charset=utf-8")
                return
            sid = (self.headers.get("Mcp-Session-Id") or "").strip() or None
            closed = mcp_server.close_session(sid)
            raw = json.dumps({"ok": True, "session_closed": closed}, ensure_ascii=False).encode("utf-8")
            self._send_mcp(HTTPStatus.OK, raw, "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in mcp_paths or path in {"/", "/health"}:
                info = {
                    "ok": True,
                    "transport": "streamable-http",
                    "endpoints": ["/mcp", "/api/mcp"],
                    "protocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                    "toolCount": len(mcp_server.list_tools()),
                    "resourceCount": len(mcp_server.list_resources()),
                    "promptCount": len(mcp_server.list_prompts()),
                }
                raw = json.dumps(info, ensure_ascii=False).encode("utf-8")
                self._send_mcp(HTTPStatus.OK, raw, "application/json; charset=utf-8")
                return
            self._send_mcp(HTTPStatus.NOT_FOUND, b'{"error":"Not Found"}', "application/json; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path not in mcp_paths:
                self._send_mcp(HTTPStatus.NOT_FOUND, b'{"error":"Not Found"}', "application/json; charset=utf-8")
                return
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            length = int(raw_len or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            status_code, resp_bytes, ctype, resp_sid = mcp_server.handle_http_post(
                raw_body,
                accept_header=self.headers.get("Accept") or "",
                session_id=(self.headers.get("Mcp-Session-Id") or "").strip() or None,
            )
            self._send_mcp(status_code, resp_bytes, ctype, session_id=resp_sid)

    return ExclusiveThreadingHTTPServer((resolved_host, int(resolved_port)), StandaloneMcpHandler)


def _run_stdio_loop(mcp_server: AGCMcpServer) -> int:
    """按标准 MCP stdio 传输逐行处理 JSON-RPC 2.0 请求。"""
    session_id = mcp_server.create_session()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = mcp_server._rpc_error(None, -32700, f"Parse error: {exc}")
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp, session_id = mcp_server.handle_jsonrpc_message(msg, session_id=session_id)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False, default=str) + "\n")
            sys.stdout.flush()
    return 0


def _resolve_default_base_url(cfg: dict[str, Any]) -> str:
    env_url = os.environ.get("AGC_BASE_URL", "").strip()
    if env_url:
        return env_url
    web_host = config.get_host(cfg.get("host"))
    if web_host in {"0.0.0.0", "::", "[::]"}:
        web_host = "127.0.0.1"
    web_port = config.get_port("web", override=cfg.get("port"))
    return f"http://{web_host}:{web_port}"


def _maybe_daemonize(
    service_name: str,
    *,
    script: Path,
    argv: list[str],
    cwd: Path,
    log_dir: Path,
    url_hint: str = "",
) -> tuple[bool, list[str]]:
    """优先调用上级公共 web_daemon.py，缺失时平滑回退到前台运行。"""
    import importlib.util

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


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    cfg = _load_startup_defaults()

    parser = argparse.ArgumentParser(description="秦岭微电网 AGC MCP 服务启动入口")
    add_config_arguments(parser, service="mcp", include_server=True)
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio"),
        default="streamable-http",
        help="传输协议（默认推荐 streamable-http，兼容 stdio）",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "proxy", "embedded"),
        default=os.environ.get("AGC_MCP_MODE", "auto"),
        help="后端连接模式：auto 自动优先连在线 Web 服务，不可达回退内嵌引擎",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="在线 AGC Web 服务地址（proxy/auto 模式；未指定时按 AGC_BASE_URL / config.HOST + config.PORTS['web'] 推导）",
    )
    parser.add_argument("--prefix", default="agc", help="统一工具模块总前缀（默认 agc）")
    parser.add_argument("--model-db", default=cfg.get("model_db"), help="embedded 模式模型库路径")
    parser.add_argument("--scada-db", default=cfg.get("scada_db"), help="embedded 模式实时库路径")
    parser.add_argument("--svg", default=cfg.get("svg_path"), help="embedded 模式接线图路径")
    parser.add_argument("--agc-db", default=cfg.get("agc_db"), help="embedded 模式 AGC 库路径")
    parser.add_argument("--daemon", "--background", dest="daemon", action="store_true", help="仅 HTTP 传输模式有效：强制转入后台脱离终端运行")
    parser.add_argument("--foreground", dest="foreground", action="store_true", help="强制留在前台运行（便于控制台调试）")
    args = parser.parse_args(argv)
    if args.workspace is None and cfg.get("workspace") is not None:
        args.workspace = str(cfg["workspace"])
    if args.runtime is None and cfg.get("runtime") is not None:
        args.runtime = str(cfg["runtime"])
    if args.scene is None and cfg.get("scene") is not None:
        args.scene = str(cfg["scene"])
    return args


def main(argv: Optional[list[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    # 仅 HTTP/SSE 网络传输模式允许转后台，stdio 模式严禁脱离控制台
    if args.transport != "stdio":
        resolved_host = config.get_host(args.host)
        if args.port == 0 and not isinstance(args.port, bool):
            resolved_port = 0
        else:
            resolved_port = config.get_port("mcp", override=args.port)
        url_hint = f"http://{resolved_host}:{resolved_port}/mcp" if resolved_port else f"http://{resolved_host}/mcp"
        daemonized, _ = _maybe_daemonize(
            "agc_mcp",
            script=Path(__file__).resolve(),
            argv=raw_argv,
            cwd=ROOT,
            log_dir=ROOT / "log",
            url_hint=url_hint,
        )
        if daemonized:
            return 0
    cfg = _load_startup_defaults()
    effective_base_url = args.base_url or _resolve_default_base_url(cfg)
    paths = resolve_scene_paths(
        workspace=args.workspace,
        runtime=args.runtime,
        scene=args.scene,
        model_db=args.model_db,
        scada_db=args.scada_db,
        svg_path=args.svg,
        agc_db=args.agc_db,
    )
    bridge = AGCBackendBridge(
        mode=args.mode,
        base_url=effective_base_url,
        workspace=args.workspace,
        runtime=args.runtime,
        scene=args.scene,
        model_db=paths.model_db,
        scada_db=paths.scada_db,
        svg_path=paths.svg_path,
        agc_db=paths.agc_db,
    )
    mcp_server = AGCMcpServer(bridge, tool_prefix=args.prefix)
    try:
        if args.transport == "stdio":
            print(
                f"[AGC MCP] stdio 模式就绪 (mode={args.mode}, prefix={args.prefix}, tools={len(mcp_server.list_tools())})",
                file=sys.stderr,
                flush=True,
            )
            return _run_stdio_loop(mcp_server)

        httpd = _create_standalone_http_server(mcp_server, host=args.host, port=args.port)
        bind_host, bind_port = httpd.server_address[0], httpd.server_address[1]
        print(
            f"[AGC MCP] Streamable HTTP 服务已启动: http://{bind_host}:{bind_port}/mcp (别名 /api/mcp)\n"
            f"  后端模式: {args.mode} (base_url={effective_base_url})\n"
            f"  工具前缀: {args.prefix}_<module>_<action> (共 {len(mcp_server.list_tools())} 个工具 / {len(mcp_server.list_resources())} 个资源)",
            flush=True,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0
    finally:
        bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
