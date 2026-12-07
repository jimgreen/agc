"""秦岭微电网 AGC 实时算法后台与 Web HMI 服务。

提供完整 REST API 与静态前端服务（目录 ``web/hmi``），复用 ``AGCRealtimeService``
与 ``AGCRealtimeStore``，支持高并发线程处理与排他端口监听。
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import mimetypes
import os
import re
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from agc_datasources import (
    DEFAULT_AGC_DB,
    DEFAULT_MODEL_DB,
    DEFAULT_SCADA_DB,
    DEFAULT_SVG_PATH,
)
from agc_service import AGCRealtimeService, STRATEGY_PRESETS
from config import add_config_arguments, add_workspace_scene_args

HMI_DIR = Path(__file__).resolve().parent / "hmi"


class _IPv6LoopbackCompanionServer(ThreadingHTTPServer):
    """伴生 IPv6 ::1 监听服务，彻底消除 Windows 客户端访问 localhost 时 2 秒 IPv6 SYN 超时。"""

    address_family = socket.AF_INET6
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 256

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        except OSError:
            pass
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def get_request(self):
        conn, addr = super().get_request()
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return conn, addr


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Windows 下启用排他端口绑定、TCP_NODELAY 与 IPv6 ::1 伴生监听，支持 50+ 并发与毫秒级 localhost 访问。"""

    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 256

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate: bool = True) -> None:
        self._ipv6_companion: Optional[_IPv6LoopbackCompanionServer] = None
        self._ipv6_thread: Optional[threading.Thread] = None
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)
        # 绑定固定端口的 127.0.0.1 时自动伴生监听 [::1]:port，避免 Windows 下 localhost 撞 2 秒超时
        host_str = str(server_address[0] or "").strip()
        req_port = int(server_address[1] or 0)
        if bind_and_activate and host_str == "127.0.0.1" and req_port > 0 and socket.has_ipv6:
            try:
                bound_port = int(self.server_address[1])
                comp = _IPv6LoopbackCompanionServer(("::1", bound_port), RequestHandlerClass)
                th = threading.Thread(target=comp.serve_forever, name=f"ipv6-loopback-{bound_port}", daemon=True)
                th.start()
                self._ipv6_companion = comp
                self._ipv6_thread = th
            except OSError:
                self._ipv6_companion = None
                self._ipv6_thread = None

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def get_request(self):
        conn, addr = super().get_request()
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return conn, addr

    def shutdown(self) -> None:
        if self._ipv6_companion is not None:
            try:
                self._ipv6_companion.shutdown()
            except Exception:
                pass
        super().shutdown()

    def server_close(self) -> None:
        if self._ipv6_companion is not None:
            try:
                self._ipv6_companion.shutdown()
            except Exception:
                pass
            try:
                self._ipv6_companion.server_close()
            except Exception:
                pass
            self._ipv6_companion = None
        harness = getattr(getattr(self, "RequestHandlerClass", None), "ai_harness_ref", None)
        if harness is not None and hasattr(harness, "close"):
            try:
                harness.close()
            except Exception:
                pass
        super().server_close()


def _parse_int(qs: Dict[str, list[str]], key: str, default: int) -> int:
    raw = (qs.get(key) or [""])[0].strip()
    if not raw:
        return default
    try:
        return int(float(raw))
    except (ValueError, OverflowError):
        return default


def _parse_opt_int(qs: Dict[str, list[str]], key: str) -> Optional[int]:
    raw = (qs.get(key) or [""])[0].strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"无效的整型查询参数 {key}: {raw!r}") from exc


_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_BYTE_CACHE: Dict[str, Tuple[str, bytes, bytes]] = {}
_MANUAL_HTML_CACHE: Tuple[int, bytes, bytes] = (0, b"", b"")
_CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def _parse_bool(qs: Dict[str, list[str]], key: str, default: bool = False) -> bool:
    raw = (qs.get(key) or [""])[0].strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _build_standalone_manual_html(manual_dir: Path) -> bytes:
    """将软件说明书 HTML 中的本地截图内联为 Base64 Data URI，生成单文件离线版。"""
    index_path = manual_dir / "index.html"
    if not index_path.is_file():
        raise FileNotFoundError("未找到软件说明书 index.html")
    html = index_path.read_text(encoding="utf-8")

    def _replace_img_src(match: re.Match[str]) -> str:
        attr_prefix, rel_url, attr_suffix = match.group(1), match.group(2), match.group(3)
        clean_rel = rel_url.split("?", 1)[0].lstrip("/")
        if clean_rel.startswith("manual/"):
            clean_rel = clean_rel[len("manual/") :]
        img_path = (manual_dir / clean_rel).resolve()
        if not str(img_path).startswith(str(manual_dir.resolve())) or not img_path.is_file():
            return match.group(0)
        mime, _ = mimetypes.guess_type(str(img_path))
        mime = mime or "image/png"
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        return f"{attr_prefix}data:{mime};base64,{b64}{attr_suffix}"

    # 内联所有 <img src="assets/..."> 或 <img src="/manual/assets/...">
    html = re.sub(
        r'(\bsrc=["\'])((?:/manual/)?assets/[^"\']+)(["\'])',
        _replace_img_src,
        html,
    )
    html = html.replace('data-manual-mode="online"', 'data-manual-mode="offline"')
    return html.encode("utf-8")


def _get_cached_standalone_manual_html(manual_dir: Path) -> Tuple[bytes, bytes]:
    global _MANUAL_HTML_CACHE
    index_path = manual_dir / "index.html"
    mtime = index_path.stat().st_mtime_ns
    with _STATIC_CACHE_LOCK:
        if _MANUAL_HTML_CACHE[0] == mtime and _MANUAL_HTML_CACHE[1]:
            return _MANUAL_HTML_CACHE[1], _MANUAL_HTML_CACHE[2]
    raw = _build_standalone_manual_html(manual_dir)
    gz = gzip.compress(raw, compresslevel=5)
    with _STATIC_CACHE_LOCK:
        _MANUAL_HTML_CACHE = (mtime, raw, gz)
    return raw, gz


def make_handler(service: AGCRealtimeService, static_dir: Path = HMI_DIR):
    from agc_ai_harness import AGCAgentHarness
    from agc_mcp import AGCBackendBridge, AGCMcpServer, SUPPORTED_PROTOCOL_VERSIONS

    resolved_static = static_dir.resolve()
    mcp_server = AGCMcpServer(AGCBackendBridge(service=service))
    ai_harness = AGCAgentHarness(
        mcp_server,
        config_path=service.store.path.parent / "agc_ai_config.json",
    )
    mcp_paths = {"/mcp", "/api/mcp"}

    class AGCHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        mcp_server_ref = mcp_server
        ai_harness_ref = ai_harness

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_mcp_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Authorization",
            )
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, MCP-Protocol-Version")

        def _send_mcp_response(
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
            try:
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
                self._send_mcp_cors_headers()
                self.end_headers()
                if out:
                    self.wfile.write(out)
            except _CLIENT_DISCONNECT_ERRORS:
                return

        def do_OPTIONS(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in mcp_paths:
                try:
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self._send_mcp_cors_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except _CLIENT_DISCONNECT_ERRORS:
                    return
                return
            self._send_json({"ok": False, "error": "Method Not Allowed"}, HTTPStatus.METHOD_NOT_ALLOWED)

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in mcp_paths:
                sid = (self.headers.get("Mcp-Session-Id") or "").strip() or None
                closed = mcp_server.close_session(sid)
                raw = json.dumps({"ok": True, "session_closed": closed}, ensure_ascii=False).encode("utf-8")
                self._send_mcp_response(HTTPStatus.OK, raw, "application/json; charset=utf-8")
                return
            self._send_json({"ok": False, "error": "Method Not Allowed"}, HTTPStatus.METHOD_NOT_ALLOWED)

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            cache_control: str = "no-store",
            etag: Optional[str] = None,
            content_disposition: Optional[str] = None,
            prebuilt_gzip: Optional[bytes] = None,
        ) -> None:
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            use_gzip = len(body) >= 512 and "gzip" in accept_enc and not content_type.startswith("application/pdf")
            out = (prebuilt_gzip if prebuilt_gzip is not None else gzip.compress(body, compresslevel=5)) if use_gzip else body
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if content_disposition:
                    self.send_header("Content-Disposition", content_disposition)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                if etag:
                    self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(out)))
                self.send_header("Cache-Control", cache_control)
                self.end_headers()
                self.wfile.write(out)
            except _CLIENT_DISCONNECT_ERRORS:
                return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _send_sse_stream(self, event_iter) -> None:
            """以标准 SSE 流逐事件推送 AI Harness 推理、工具轨迹与审批卡片。"""
            self.close_connection = True
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                for ev in event_iter:
                    chunk = f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n".encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except Exception as exc:
                try:
                    err_chunk = f"data: {json.dumps({'type': 'error', 'message': str(exc)}, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(err_chunk)
                    self.wfile.flush()
                except Exception:
                    pass

        def _read_json_body(self) -> Dict[str, Any]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len or "0")
            except ValueError as exc:
                raise ValueError(f"无效的 Content-Length: {raw_len!r}") from exc
            if length <= 0:
                return {}
            if length > 5_000_000:
                raise ValueError("请求体超过 5MB 上限")
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"JSON 格式错误: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON 请求体必须为对象")
            return parsed

        def _serve_static(self, rel_path: str) -> None:
            if rel_path in {"/", "/screen", "/wallboard"}:
                clean = "index.html"
            elif rel_path in {"/manual", "/manual/"}:
                clean = "manual/index.html"
            else:
                clean = rel_path.lstrip("/") or "index.html"
            candidate = (resolved_static / clean).resolve()
            if not str(candidate).startswith(str(resolved_static)) or not candidate.is_file():
                self._send_json({"error": "Not Found", "path": rel_path}, HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(candidate))
            if candidate.suffix.lower() == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif candidate.suffix.lower() == ".css":
                ctype = "text/css; charset=utf-8"
            elif candidate.suffix.lower() == ".html":
                ctype = "text/html; charset=utf-8"
            elif candidate.suffix.lower() == ".svg":
                ctype = "image/svg+xml; charset=utf-8"
            else:
                ctype = ctype or "application/octet-stream"
            st = candidate.stat()
            etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and inm == etag:
                try:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                except _CLIENT_DISCONNECT_ERRORS:
                    pass
                return
            cache_key = str(candidate)
            raw_bytes: Optional[bytes] = None
            gz_bytes: Optional[bytes] = None
            cacheable = st.st_size <= 4_000_000 and not ctype.startswith("application/pdf")
            if cacheable:
                with _STATIC_CACHE_LOCK:
                    hit = _STATIC_BYTE_CACHE.get(cache_key)
                    if hit is not None and hit[0] == etag:
                        raw_bytes, gz_bytes = hit[1], hit[2]
                if raw_bytes is None:
                    raw_bytes = candidate.read_bytes()
                    gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) >= 512 else raw_bytes
                    with _STATIC_CACHE_LOCK:
                        if len(_STATIC_BYTE_CACHE) > 128:
                            _STATIC_BYTE_CACHE.clear()
                        _STATIC_BYTE_CACHE[cache_key] = (etag, raw_bytes, gz_bytes)
            else:
                raw_bytes = candidate.read_bytes()
            self._send_bytes(
                HTTPStatus.OK,
                raw_bytes,
                ctype,
                cache_control="no-cache",
                etag=etag,
                prebuilt_gzip=gz_bytes if (cacheable and len(raw_bytes) >= 512) else None,
            )

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=True)
            try:
                if path == "/api/health":
                    self._send_json(
                        {
                            "ok": True,
                            "service": "qinling-agc",
                            "pid": os.getpid(),
                            "started_at": service.started_at,
                            "workspace": str(service.workspace_root),
                            "scene": service.scene,
                            "model_db": str(service.adapter.model_db),
                            "scada_db": str(service.adapter.scada_db),
                            "svg_file": str(service.adapter.svg_file or ""),
                            "agc_db": str(service.store.path),
                            "auto_enabled": service.auto_enabled,
                            "loop_mode": service.loop_mode,
                            "worker_alive": bool(service._worker_thread is not None and service._worker_thread.is_alive()),
                            "ack_watcher_alive": bool(service._ack_watcher_thread is not None and service._ack_watcher_thread.is_alive()),
                            "mcp_endpoints": ["/mcp", "/api/mcp"],
                            "mcp_tool_count": len(mcp_server.list_tools()),
                        }
                    )
                    return

                if path in mcp_paths:
                    info = {
                        "ok": True,
                        "transport": "streamable-http",
                        "endpoints": ["/mcp", "/api/mcp"],
                        "protocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                        "toolCount": len(mcp_server.list_tools()),
                        "resourceCount": len(mcp_server.list_resources()),
                        "promptCount": len(mcp_server.list_prompts()),
                        "hint": "请使用 POST /mcp 或 POST /api/mcp 发送标准 MCP JSON-RPC 2.0 请求（initialize / tools/list / tools/call / resources/list / resources/read）。",
                    }
                    raw = json.dumps(info, ensure_ascii=False).encode("utf-8")
                    self._send_mcp_response(HTTPStatus.OK, raw, "application/json; charset=utf-8")
                    return

                if path == "/api/ai/config":
                    self._send_json({"ok": True, "config": ai_harness.get_public_config()})
                    return

                if path == "/api/ai/presets":
                    lang = (qs.get("lang") or ["zh-CN"])[0]
                    self._send_json({"ok": True, "presets": ai_harness.get_presets(lang)})
                    return

                if path == "/api/ai/history":
                    sid = (qs.get("session_id") or [""])[0]
                    kw = (qs.get("keyword") or [""])[0]
                    st = (qs.get("status") or ["all"])[0]
                    lim = _parse_int(qs, "limit", 120)
                    self._send_json(
                        {
                            "ok": True,
                            "items": ai_harness.list_history(session_id=sid, keyword=kw, status=st, limit=lim),
                        }
                    )
                    return

                if path == "/api/snapshot":
                    include_static = _parse_bool(qs, "static", False)
                    lite = _parse_bool(qs, "lite", False)
                    since_cycle = _parse_opt_int(qs, "since_cycle")
                    since_rev = _parse_opt_int(qs, "since_rev")
                    self._send_json(
                        service.get_snapshot_payload(
                            include_static=include_static,
                            lite=lite,
                            since_cycle=since_cycle,
                            since_rev=since_rev,
                        )
                    )
                    return

                if path == "/api/diagram/svg":
                    svg = service.adapter.svg_text
                    if not svg:
                        self._send_json({"error": "未找到可用的 SVG 接线图文件"}, HTTPStatus.NOT_FOUND)
                        return
                    sig = f'W/"svg-{service.adapter._svg_signature or len(svg)}"'
                    inm = (self.headers.get("If-None-Match") or "").strip()
                    if inm and inm == sig:
                        try:
                            self.send_response(HTTPStatus.NOT_MODIFIED)
                            self.send_header("ETag", sig)
                            self.send_header("Cache-Control", "no-cache")
                            self.end_headers()
                        except _CLIENT_DISCONNECT_ERRORS:
                            pass
                        return
                    cache_key = "__diagram_svg__"
                    raw_svg = gz_svg = None
                    with _STATIC_CACHE_LOCK:
                        hit = _STATIC_BYTE_CACHE.get(cache_key)
                        if hit is not None and hit[0] == sig:
                            raw_svg, gz_svg = hit[1], hit[2]
                    if raw_svg is None:
                        raw_svg = svg.encode("utf-8")
                        gz_svg = gzip.compress(raw_svg, compresslevel=5)
                        with _STATIC_CACHE_LOCK:
                            _STATIC_BYTE_CACHE[cache_key] = (sig, raw_svg, gz_svg)
                    self._send_bytes(
                        HTTPStatus.OK,
                        raw_svg,
                        "image/svg+xml; charset=utf-8",
                        cache_control="no-cache",
                        etag=sig,
                        prebuilt_gzip=gz_svg,
                    )
                    return

                if path == "/api/model":
                    snap = service.get_snapshot_payload(include_static=True)
                    self._send_json(
                        {
                            "model": snap.get("model", {}),
                            "devices": snap.get("devices", []),
                            "device_parameters": snap.get("device_parameters", {}),
                        }
                    )
                    return

                if path == "/api/measurements/trace":
                    dev_type = (qs.get("dev_type") or [""])[0]
                    dev_name = (qs.get("dev_name") or [""])[0]
                    meas_type = (qs.get("meas_type") or [""])[0]
                    window = _parse_int(qs, "window", 60)
                    pts = service.get_measurement_trace(dev_type, dev_name, meas_type, window_minutes=window)
                    self._send_json(
                        {
                            "dev_type": dev_type,
                            "dev_name": dev_name,
                            "meas_type": meas_type,
                            "window_minutes": window,
                            "points": pts,
                        }
                    )
                    return

                if path == "/api/commands":
                    only_active = _parse_bool(qs, "only_active", False)
                    origin = (qs.get("origin") or ["all"])[0] or "all"
                    self._send_json(service.get_commands_payload(only_active=only_active, origin=origin))
                    return

                if path == "/api/commands/trace":
                    dev_type = (qs.get("dev_type") or [""])[0]
                    dev_name = (qs.get("dev_name") or [""])[0]
                    set_type = (qs.get("set_type") or [""])[0]
                    window = _parse_int(qs, "window", 60)
                    pts = service.store.query_command_trace(
                        dev_type=dev_type,
                        dev_name=dev_name,
                        set_type=set_type,
                        window_minutes=window,
                    )
                    self._send_json({"points": pts, "window_minutes": window})
                    return

                if path == "/api/agc/control":
                    self._send_json(service.get_agc_control_payload())
                    return

                if path == "/api/agc/strategy":
                    cycle_no = _parse_opt_int(qs, "cycle")
                    res = service.get_strategy_cycle_payload(cycle_no)
                    self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.NOT_FOUND)
                    return

                if path == "/api/agc/compare":
                    self._send_json(service.compare_control_scenarios())
                    return

                if path == "/api/agc/device-tracking":
                    dev_type = (qs.get("dev_type") or [""])[0]
                    dev_name = (qs.get("dev_name") or [""])[0]
                    set_type = (qs.get("set_type") or ["p_set"])[0] or "p_set"
                    window = _parse_int(qs, "window", 60)
                    limit = _parse_int(qs, "limit", 600)
                    self._send_json(
                        service.get_device_tracking_payload(
                            dev_type=dev_type,
                            dev_name=dev_name,
                            set_type=set_type,
                            window_minutes=window,
                            limit=limit,
                        )
                    )
                    return

                if path == "/api/device-configs/export":
                    self._send_json(service.export_device_config_bundle())
                    return

                if path == "/api/agc/presets":
                    from agc_engine import RenewableControlSettings as _RCS
                    from agc_service import _settings_to_dict as _s2d
                    _def_d = _s2d(_RCS())
                    self._send_json(
                        {
                            "presets": STRATEGY_PRESETS,
                            "default_derating": {
                                "storage_charge_derating_curve": _def_d.get("storage_charge_derating_curve", []),
                                "storage_discharge_derating_curve": _def_d.get("storage_discharge_derating_curve", []),
                            },
                        }
                    )
                    return

                if path == "/api/agc/trend":
                    window = _parse_int(qs, "window", 60)
                    limit = _parse_int(qs, "limit", 600)
                    end_ms = _parse_opt_int(qs, "end_epoch_ms")
                    self._send_json(
                        service.store.query_trend(
                            window_minutes=window,
                            end_epoch_ms=end_ms,
                            limit=limit,
                        )
                    )
                    return

                if path == "/api/agc/logs":
                    page = _parse_int(qs, "page", 1)
                    page_size = _parse_int(qs, "page_size", 20)
                    level = (qs.get("level") or ["all"])[0]
                    keyword = (qs.get("keyword") or [""])[0]
                    self._send_json(
                        service.store.query_control_logs(
                            page=page,
                            page_size=page_size,
                            level=level,
                            keyword=keyword,
                        )
                    )
                    return

                if path == "/api/runtime-settings":
                    self._send_json(service.store.load_runtime_settings())
                    return

                if path == "/api/device-configs":
                    self._send_json(service.get_device_configs_payload())
                    return

                if path == "/api/device-configs/curve":
                    dev_type = (qs.get("dev_type") or [""])[0]
                    dev_name = (qs.get("dev_name") or [""])[0]
                    set_type = (qs.get("set_type") or ["p_set"])[0] or "p_set"
                    self._send_json(
                        service.get_device_curve_payload(
                            dev_type=dev_type,
                            dev_name=dev_name,
                            set_type=set_type,
                        )
                    )
                    return

                if path in {"/runtime-logs", "/runtime-logs.html"}:
                    from runtime_log import render_runtime_log_viewer_html
                    html_bytes = render_runtime_log_viewer_html(
                        module_title="AGC 运行日志文件 (.log)",
                        api_prefix="/api/runtime-file-logs",
                        back_url="/",
                    ).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, html_bytes, "text/html; charset=utf-8", cache_control="no-store")
                    return

                if path == "/api/runtime-file-logs/files":
                    self._send_json(service.runtime_log.list_files(
                        date_str=(qs.get("date") or [""])[0],
                        name_filter=(qs.get("name") or [""])[0],
                    ))
                    return

                if path == "/api/runtime-file-logs/read":
                    lim = _parse_int(qs, "limit", 500)
                    try:
                        self._send_json(service.runtime_log.read_logs(
                            file_name=(qs.get("file") or [""])[0],
                            date_str=(qs.get("date") or [""])[0],
                            name_filter=(qs.get("name") or [""])[0],
                            level=(qs.get("level") or [""])[0],
                            log_type=(qs.get("type") or [""])[0],
                            keyword=(qs.get("keyword") or [""])[0],
                            limit=lim,
                            order=(qs.get("order") or ["desc"])[0],
                        ))
                    except FileNotFoundError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
                    return

                if path == "/api/runtime-file-logs/download":
                    try:
                        fpath = service.runtime_log.resolve_file_path((qs.get("file") or [""])[0])
                        self._send_bytes(
                            HTTPStatus.OK,
                            fpath.read_bytes(),
                            "text/plain; charset=utf-8",
                            cache_control="no-store",
                            content_disposition=f'attachment; filename="{fpath.name}"',
                        )
                    except FileNotFoundError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
                    return

                if path == "/api/runtime-file-logs/config":
                    self._send_json(service.runtime_log.get_config())
                    return

                if path == "/api/runtime-logs":
                    page = _parse_int(qs, "page", 1)
                    page_size = _parse_int(qs, "page_size", 20)
                    log_type = (qs.get("log_type") or ["all"])[0]
                    only_alert = _parse_bool(qs, "only_alert", False)
                    keyword = (qs.get("keyword") or [""])[0]
                    self._send_json(
                        service.store.query_runtime_logs(
                            page=page,
                            page_size=page_size,
                            log_type=log_type,
                            only_alert=only_alert,
                            keyword=keyword,
                        )
                    )
                    return

                if path == "/api/manual/download":
                    fmt = ((qs.get("format") or ["html"])[0] or "html").strip().lower()
                    manual_dir = resolved_static / "manual"
                    if fmt == "html":
                        if not (manual_dir / "index.html").is_file():
                            self._send_json({"ok": False, "error": "软件说明书尚未生成"}, HTTPStatus.NOT_FOUND)
                            return
                        standalone, standalone_gz = _get_cached_standalone_manual_html(manual_dir)
                        cn_name = quote("秦岭微电网AGC控制系统软件说明书.html")
                        disp = f'attachment; filename="qinling-agc-manual.html"; filename*=UTF-8\'\'{cn_name}'
                        self._send_bytes(
                            HTTPStatus.OK,
                            standalone,
                            "text/html; charset=utf-8",
                            cache_control="no-cache",
                            content_disposition=disp,
                            prebuilt_gzip=standalone_gz,
                        )
                        return
                    if fmt == "pdf":
                        pdf_path = manual_dir / "qinling-agc-manual.pdf"
                        if not pdf_path.is_file():
                            self._send_json({"ok": False, "error": "PDF 说明书尚未生成"}, HTTPStatus.NOT_FOUND)
                            return
                        cn_name = quote("秦岭微电网AGC控制系统软件说明书.pdf")
                        disp = f'attachment; filename="qinling-agc-manual.pdf"; filename*=UTF-8\'\'{cn_name}'
                        self._send_bytes(
                            HTTPStatus.OK,
                            pdf_path.read_bytes(),
                            "application/pdf",
                            cache_control="no-cache",
                            content_disposition=disp,
                        )
                        return
                    self._send_json({"ok": False, "error": f"不支持的说明书下载格式: {fmt}"}, HTTPStatus.BAD_REQUEST)
                    return

                self._serve_static(path)
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                service.runtime_log.log_throttled(f"http_get:{path}", "ERROR", "http", "get_500", f"GET {path} 服务端内部异常", cooldown_sec=15.0, exc=exc)
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path == "/api/runtime-file-logs/config":
                    if "retention_days" not in body:
                        raise ValueError("缺少 retention_days 参数")
                    self._send_json(service.runtime_log.set_retention_days(body["retention_days"]))
                    return
                self._send_json({"ok": False, "error": f"未知接口: {path}"}, HTTPStatus.NOT_FOUND)
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                service.runtime_log.log_throttled(f"http_put:{path}", "ERROR", "http", "put_500", f"PUT {path} 服务端内部异常", cooldown_sec=15.0, exc=exc)
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path in mcp_paths:
                    raw_len = (self.headers.get("Content-Length") or "0").strip()
                    length = int(raw_len or "0")
                    if length > 5_000_000:
                        raise ValueError("MCP 请求体超过 5MB 上限")
                    raw_body = self.rfile.read(length) if length > 0 else b""
                    status_code, resp_bytes, ctype, resp_sid = mcp_server.handle_http_post(
                        raw_body,
                        accept_header=self.headers.get("Accept") or "",
                        session_id=(self.headers.get("Mcp-Session-Id") or "").strip() or None,
                    )
                    self._send_mcp_response(status_code, resp_bytes, ctype, session_id=resp_sid)
                    return

                body = self._read_json_body()

                if path == "/api/agc/control":
                    action = str(body.get("action") or "").strip().lower()
                    if action == "calculate_once":
                        self._send_json({"ok": True, "control": service.run_control_cycle(trigger="manual")})
                        return
                    if action == "start":
                        self._send_json({"ok": True, "control": service.set_auto_enabled(True)})
                        return
                    if action == "stop":
                        self._send_json({"ok": True, "control": service.set_auto_enabled(False)})
                        return
                    if action == "set_mode":
                        mode = str(body.get("loop_mode") or "open")
                        self._send_json({"ok": True, "control": service.set_loop_mode(mode)})
                        return
                    if action == "save_settings":
                        params = body.get("settings") or {}
                        preset = str(body.get("preset") or "custom")
                        self._send_json(
                            {"ok": True, "control": service.update_control_parameters(params, preset=preset)}
                        )
                        return
                    if action == "apply_preset":
                        preset = str(body.get("preset") or "standard")
                        self._send_json(
                            {"ok": True, "control": service.update_control_parameters({}, preset=preset)}
                        )
                        return
                    if action == "reload_model":
                        self._send_json({"ok": True, "control": service.reload_model()})
                        return
                    self._send_json({"ok": False, "error": f"不支持的控制动作: {action}"}, HTTPStatus.BAD_REQUEST)
                    return

                if path == "/api/agc/preview":
                    res = service.preview_control_cycle(
                        override_settings=body.get("settings"),
                        preset=body.get("preset"),
                        override_device_configs=body.get("device_configs"),
                    )
                    self._send_json(res)
                    return

                if path == "/api/agc/compare":
                    res = service.compare_control_scenarios(
                        custom_settings=body.get("settings"),
                    )
                    self._send_json(res)
                    return

                if path == "/api/agc/environment":
                    action = str(body.get("action") or "apply").strip().lower()
                    recalc = bool(body.get("recalculate", True))
                    if action == "reset":
                        res = service.reset_environment_override(recalculate=recalc)
                    else:
                        res = service.set_environment_override(
                            preset=str(body.get("preset") or "custom"),
                            wind_speed=body.get("wind_speed"),
                            solar_irradiance=body.get("solar_irradiance"),
                            air_temperature=body.get("air_temperature"),
                            icing_ratio=body.get("icing_ratio"),
                            load_thermal_pct=body.get("load_thermal_pct"),
                            recalculate=recalc,
                        )
                    self._send_json(res)
                    return

                if path == "/api/commands/manual":
                    res = service.execute_manual_command(
                        dev_type=str(body.get("dev_type") or ""),
                        dev_name=str(body.get("dev_name") or ""),
                        set_type=str(body.get("set_type") or ""),
                        value=body.get("value"),
                    )
                    self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_GATEWAY)
                    return

                if path == "/api/runtime-settings":
                    saved = service.update_runtime_settings(
                        backend=body.get("backend"),
                        web=body.get("web"),
                        reset_scope=str(body.get("reset_scope") or ""),
                    )
                    self._send_json({"ok": True, "runtime_settings": saved})
                    return

                if path == "/api/device-configs":
                    items = body.get("items")
                    if items is None and body.get("dev_type") and body.get("dev_name"):
                        items = [body]
                    res = service.save_device_configs(items or [])
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/device-configs/reset":
                    res = service.reset_device_configs(
                        dev_type=str(body.get("dev_type") or ""),
                        dev_name=str(body.get("dev_name") or ""),
                        set_type=str(body.get("set_type") or ""),
                        reset_curves=bool(body.get("reset_curves", False)),
                    )
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/device-configs/curve":
                    res = service.save_device_curve(
                        dev_type=str(body.get("dev_type") or ""),
                        dev_name=str(body.get("dev_name") or ""),
                        set_type=str(body.get("set_type") or "p_set"),
                        points=body.get("points") or [],
                        curve_interp=body.get("curve_interp"),
                    )
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/device-configs/curve/copy":
                    res = service.copy_device_curve_to_targets(
                        source_name=str(body.get("source_name") or ""),
                        points=body.get("points") or [],
                        curve_interp=body.get("curve_interp"),
                        targets=body.get("targets") or [],
                    )
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/device-configs/import":
                    res = service.import_device_config_bundle(body)
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/agc/emergency-stop":
                    reason = str(body.get("reason") or "操作员触发紧急停控")
                    self._send_json({"ok": True, "control": service.emergency_stop(reason=reason)})
                    return

                if path == "/api/agc/prune-history":
                    res = service.prune_history_now(reason="manual")
                    self._send_json(res)
                    return

                if path == "/api/runtime-file-logs/cleanup":
                    self._send_json(service.runtime_log.cleanup_expired(force=True))
                    return

                if path == "/api/runtime-logs/clear":
                    deleted = service.store.clear_runtime_logs()
                    self._send_json({"ok": True, "deleted": deleted})
                    return

                if path == "/api/agc/logs/clear":
                    deleted = service.store.clear_control_logs()
                    self._send_json({"ok": True, "deleted": deleted})
                    return

                if path == "/api/ai/config":
                    saved = ai_harness.update_config(body)
                    self._send_json({"ok": True, "config": saved})
                    return

                if path == "/api/ai/test":
                    res = ai_harness.test_connection(body if body else None)
                    self._send_json(res)
                    return

                if path == "/api/ai/sessions/reset":
                    existed = ai_harness.reset_session(str(body.get("session_id") or ""))
                    self._send_json({"ok": True, "reset": existed})
                    return

                if path == "/api/ai/chat":
                    self._send_sse_stream(
                        ai_harness.stream_chat(
                            session_id=str(body.get("session_id") or ""),
                            message=str(body.get("message") or ""),
                            page=str(body.get("page") or "wallboard"),
                            lang=str(body.get("lang") or "zh-CN"),
                        )
                    )
                    return

                if path == "/api/ai/approve":
                    self._send_sse_stream(
                        ai_harness.stream_approve(
                            approval_id=str(body.get("approval_id") or ""),
                            approved=bool(body.get("approved", False)),
                            session_id=str(body.get("session_id") or ""),
                        )
                    )
                    return

                if path == "/api/ai/steer":
                    res = ai_harness.steer_task(
                        session_id=str(body.get("session_id") or ""),
                        task_id=str(body.get("task_id") or ""),
                        text=str(body.get("text") or ""),
                    )
                    self._send_json(res)
                    return

                if path == "/api/ai/cancel":
                    res = ai_harness.cancel_task(
                        session_id=str(body.get("session_id") or ""),
                        task_id=str(body.get("task_id") or ""),
                    )
                    self._send_json(res)
                    return

                if path == "/api/ai/history/delete":
                    raw_ids = body.get("task_ids")
                    if raw_ids is None and body.get("task_id"):
                        raw_ids = [body.get("task_id")]
                    res = ai_harness.delete_history(
                        list(raw_ids or []),
                        session_id=str(body.get("session_id") or ""),
                    )
                    self._send_json(res)
                    return

                if path == "/api/ai/history/clear":
                    res = ai_harness.clear_history(session_id=str(body.get("session_id") or ""))
                    self._send_json(res)
                    return

                self._send_json({"ok": False, "error": f"未知接口: {path}"}, HTTPStatus.NOT_FOUND)
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except (ValueError, OverflowError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                service.runtime_log.log_throttled(f"http_post:{path}", "ERROR", "http", "post_500", f"POST {path} 服务端内部异常", cooldown_sec=15.0, exc=exc)
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return AGCHttpHandler


def create_server(
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    workspace: Optional[str | Path] = None,
    runtime: Optional[str] = None,
    scene: Optional[str] = None,
    model_db: Optional[str | Path] = None,
    scada_db: Optional[str | Path] = None,
    svg_path: Optional[str | Path] = None,
    agc_db: Optional[str | Path] = None,
    command_endpoint: Optional[str | Path] = None,
    command_sender=None,
    start_background: bool = True,
) -> tuple[ExclusiveThreadingHTTPServer, AGCRealtimeService]:
    """创建排他监听的 AGC HTTP 服务与后台算法服务实例。"""
    resolved_host = config.get_host(host)
    if port == 0 and not isinstance(port, bool):
        resolved_port = 0
    else:
        resolved_port = config.get_port("web", override=port)
    service = AGCRealtimeService(
        workspace=workspace,
        runtime=runtime,
        scene=scene,
        model_db=model_db,
        scada_db=scada_db,
        svg_path=svg_path,
        agc_db=agc_db,
        command_endpoint=command_endpoint,
        command_sender=command_sender,
        start_background=start_background,
    )
    handler_cls = make_handler(service, HMI_DIR)
    try:
        server = ExclusiveThreadingHTTPServer((resolved_host, int(resolved_port)), handler_cls)
    except BaseException:
        service.close()
        raise
    return server, service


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

    for candidate in (PROJECT_ROOT.parent / "web_daemon.py", PROJECT_ROOT / "web_daemon.py"):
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


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="秦岭微电网 AGC 算法后台与 Web HMI 服务")
    add_config_arguments(parser, service="web", include_server=True)
    parser.add_argument("--model-db", default=None, help="输入模型库 (devices.db；未指定时按 workspace/scene/runtime 推导)")
    parser.add_argument("--scada-db", default=None, help="实时数据库 (scdfe_d.db；未指定时按 workspace/scene/runtime 推导)")
    parser.add_argument("--svg", default=None, help="SVG 接线图或关联 .e 路径（未指定时按 workspace/scene/runtime 推导）")
    parser.add_argument("--agc-db", default=None, help="AGC 持久化库 (agc.db；未指定时按 workspace/scene/runtime 推导)")
    parser.add_argument("--daemon", "--background", dest="daemon", action="store_true", help="强制转入后台脱离终端运行（关闭窗口不退出）")
    parser.add_argument("--foreground", dest="foreground", action="store_true", help="强制留在前台运行（便于控制台调试）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    resolved_host = config.get_host(args.host)
    if args.port == 0 and not isinstance(args.port, bool):
        resolved_port = 0
    else:
        resolved_port = config.get_port("web", override=args.port)
    url_hint = f"http://{resolved_host}:{resolved_port}/" if resolved_port else f"http://{resolved_host}/"
    daemonized, _ = _maybe_daemonize(
        "agc_web",
        script=Path(__file__).resolve(),
        argv=raw_argv,
        cwd=PROJECT_ROOT,
        log_dir=PROJECT_ROOT / "log",
        url_hint=url_hint,
    )
    if daemonized:
        return 0
    server, service = create_server(
        host=args.host,
        port=args.port,
        workspace=args.workspace,
        runtime=args.runtime,
        scene=args.scene,
        model_db=args.model_db,
        scada_db=args.scada_db,
        svg_path=args.svg,
        agc_db=args.agc_db,
        start_background=True,
    )
    bind_host, bind_port = server.server_address[0], server.server_address[1]
    print(
        f"[AGC Web] 服务已启动: http://{bind_host}:{bind_port}/\n"
        f"  MCP 端点: http://{bind_host}:{bind_port}/mcp (Streamable HTTP · 别名 /api/mcp)\n"
        f"  工作区: {service.workspace_root} | 场景: {service.scene or '(root)'}\n"
        f"  模型库: {service.adapter.model_db}\n"
        f"  实时库: {service.adapter.scada_db}\n"
        f"  接线图: {service.adapter.svg_file}\n"
        f"  AGC 库: {service.store.path}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
