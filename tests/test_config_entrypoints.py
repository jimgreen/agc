"""config.py 与全部入口程序 workspace / scene 参数优先级单元测试。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen
from unittest.mock import patch

import agc_backend
import agc_ctrl
import config
import run_agc
import run_agc_mcp
from agc_datasources import QinlingDataAdapter
from agc_db import AGCDataStore
from agc_mcp import AGCBackendBridge
from agc_service import AGCRealtimeService
from agc_store import AGCRealtimeStore
from tools import agc_stress_test
from web import agc_server, server as legacy_server

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_MODEL_E = REPO_ROOT / "model_real.e"


def _populate_scene_files(scene_root: Path, leaf_name: str = "devices") -> dict[str, Path]:
    """在临时沙箱内构建一个独立的最小可运行场景目录结构。"""
    model_dir = scene_root / "model"
    model_db_dir = scene_root / "sqldb" / "model"
    scada_db_dir = scene_root / "sqldb" / "scada"
    agc_db_dir = scene_root / "sqldb" / "agc"
    for folder in (model_dir, model_db_dir, scada_db_dir, agc_db_dir):
        folder.mkdir(parents=True, exist_ok=True)

    e_file = model_dir / f"{leaf_name}.e"
    shutil.copyfile(SAMPLE_MODEL_E, e_file)
    svg_file = model_dir / f"{leaf_name}.svg"
    svg_file.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"></svg>', encoding="utf-8")

    return {
        "e_file": e_file,
        "svg_file": svg_file,
        "model_db": model_db_dir / "devices.db",
        "scada_db": scada_db_dir / "scdfe_d.db",
        "agc_db": agc_db_dir / "agc.db",
    }


class ConfigAndEntrypointsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agc-cfg-test-")
        self.addCleanup(self._tmp.cleanup)
        self.sandbox = Path(self._tmp.name)

        self.ws_default = self.sandbox / "ws_from_config"
        self.scene_default = "alpha/realtime"
        self.files_default = _populate_scene_files(self.ws_default / "alpha" / "realtime", "devices")

        self.ws_cli = self.sandbox / "ws_from_cli"
        self.scene_cli = "beta/simulation"
        self.files_cli = _populate_scene_files(self.ws_cli / "beta" / "simulation", "devices")

        # 清理可能干扰测试的环境变量，并复位 config 全局锁定状态
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("AGC_")
        }
        self._env_patch = patch.dict(os.environ, env_clean, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        config.reset_config(use_env=False)
        self.addCleanup(config.reset_config)

    def test_config_module_defaults_and_validation(self) -> None:
        self.assertTrue(isinstance(config.WORKSPACE, str) and config.WORKSPACE)
        self.assertTrue(isinstance(config.SCENE, str))
        self.assertEqual(config.normalize_scene("  qinling\\realtime/ "), "qinling/realtime")
        self.assertEqual(config.normalize_scene(""), "")
        self.assertEqual(config.normalize_scene("."), "")

        for invalid in ("../escape", "a/../../b", "/abs/linux", r"D:\abs\win", r"\unc\path"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                config.normalize_scene(invalid)

    def test_fallback_to_config_and_override_with_explicit_args(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            # 1. 未指定任何参数：严格使用 config.py 配置值
            p_cfg = config.resolve_scene_paths()
            self.assertEqual(p_cfg.workspace_root, self.ws_default.resolve())
            self.assertEqual(p_cfg.scene, "alpha/realtime")
            self.assertEqual(p_cfg.model_db, self.files_default["model_db"].resolve())
            self.assertEqual(p_cfg.scada_db, self.files_default["scada_db"].resolve())
            self.assertEqual(p_cfg.agc_db, self.files_default["agc_db"].resolve())
            self.assertEqual(p_cfg.svg_path, self.files_default["svg_file"].resolve())
            self.assertEqual(p_cfg.model_file, self.files_default["e_file"].resolve())

            # 2. 同时指定 workspace 与 scene：严格使用指定值
            p_cli = config.resolve_scene_paths(workspace=self.ws_cli, scene=self.scene_cli)
            self.assertEqual(p_cli.workspace_root, self.ws_cli.resolve())
            self.assertEqual(p_cli.scene, "beta/simulation")
            self.assertEqual(p_cli.agc_db, self.files_cli["agc_db"].resolve())
            self.assertEqual(p_cli.svg_path, self.files_cli["svg_file"].resolve())
            self.assertEqual(p_cli.model_file, self.files_cli["e_file"].resolve())

            # 3. 仅指定 scene，未指定 workspace：workspace 取 config.py，scene 取指定值
            p_mix1 = config.resolve_scene_paths(scene="gamma/simulation")
            self.assertEqual(p_mix1.workspace_root, self.ws_default.resolve())
            self.assertEqual(p_mix1.scene, "gamma/simulation")

            # 4. 仅指定 workspace，未指定 scene：workspace 取指定值，scene 取 config.py
            p_mix2 = config.resolve_scene_paths(workspace=self.ws_cli)
            self.assertEqual(p_mix2.workspace_root, self.ws_cli.resolve())
            self.assertEqual(p_mix2.scene, "alpha/realtime")

            # 5. 兼容旧命名 <scene>.svg / <scene>.e 回退
            legacy_files = _populate_scene_files(self.ws_cli / "legacy" / "realtime", "legacy")
            p_legacy = config.resolve_scene_paths(workspace=self.ws_cli, runtime="realtime", scene="legacy")
            self.assertEqual(p_legacy.scene, "legacy/realtime")
            self.assertEqual(p_legacy.svg_path, legacy_files["svg_file"].resolve())
            self.assertEqual(p_legacy.model_file, legacy_files["e_file"].resolve())

    def test_explicit_workspace_scene_not_hijacked_by_file_env(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default), patch.dict(
            os.environ,
            {"AGC_DB": str(self.sandbox / "hijack.db"), "AGC_MODEL_DB": str(self.sandbox / "hijack_model.db")},
        ):
            p_cli = config.resolve_scene_paths(workspace=self.ws_cli, scene=self.scene_cli)
            self.assertEqual(p_cli.agc_db, self.files_cli["agc_db"].resolve())
            self.assertEqual(p_cli.model_db, self.files_cli["model_db"].resolve())

    def test_stores_and_adapters_follow_dynamic_config_and_overrides(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            adapter_def = QinlingDataAdapter()
            self.assertEqual(adapter_def.model_db, self.files_default["model_db"].resolve())

            adapter_ovr = QinlingDataAdapter(workspace=self.ws_cli, scene=self.scene_cli)
            self.assertEqual(adapter_ovr.model_db, self.files_cli["model_db"].resolve())

            rt_store_def = AGCRealtimeStore()
            self.addCleanup(rt_store_def.close)
            self.assertEqual(rt_store_def.path, self.files_default["agc_db"].resolve())

            rt_store_ovr = AGCRealtimeStore(workspace=self.ws_cli, scene=self.scene_cli)
            self.addCleanup(rt_store_ovr.close)
            self.assertEqual(rt_store_ovr.path, self.files_cli["agc_db"].resolve())

            calc_store_def = AGCDataStore()
            self.addCleanup(calc_store_def.close)
            self.assertEqual(calc_store_def.path, self.files_default["agc_db"].resolve())

            calc_store_ovr = AGCDataStore(workspace=self.ws_cli, scene=self.scene_cli)
            self.addCleanup(calc_store_ovr.close)
            self.assertEqual(calc_store_ovr.path, self.files_cli["agc_db"].resolve())

    def test_web_agc_server_and_run_agc_cli_priority(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            # run_agc 无参数 -> workspace/scene 为 None，创建服务时回退 config.py
            args_def = run_agc.parse_args([])
            self.assertIsNone(args_def.workspace)
            self.assertIsNone(args_def.scene)

            httpd_def, svc_def = agc_server.create_server(
                host="127.0.0.1",
                port=0,
                workspace=args_def.workspace,
                scene=args_def.scene,
                start_background=False,
            )
            try:
                self.assertEqual(svc_def.workspace_root, self.ws_default.resolve())
                self.assertEqual(svc_def.scene, "alpha/realtime")
                self.assertEqual(svc_def.store.path, self.files_default["agc_db"].resolve())
            finally:
                httpd_def.server_close()
                svc_def.close()

            # run_agc 指定 --workspace 与 --scene -> 优先使用指定值，并通过 /api/health 验证
            args_ovr = run_agc.parse_args(
                ["--workspace", str(self.ws_cli), "--scene", self.scene_cli, "--port", "0"]
            )
            self.assertEqual(args_ovr.workspace, str(self.ws_cli))
            self.assertEqual(args_ovr.scene, self.scene_cli)

            httpd_ovr, svc_ovr = agc_server.create_server(
                host="127.0.0.1",
                port=0,
                workspace=args_ovr.workspace,
                scene=args_ovr.scene,
                start_background=False,
            )
            import threading

            t = threading.Thread(target=httpd_ovr.serve_forever, daemon=True)
            t.start()
            try:
                port = httpd_ovr.server_address[1]
                with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(Path(health["workspace"]), self.ws_cli.resolve())
                self.assertEqual(health["scene"], "beta/simulation")
                self.assertEqual(Path(health["agc_db"]), self.files_cli["agc_db"].resolve())
            finally:
                httpd_ovr.shutdown()
                httpd_ovr.server_close()
                svc_ovr.close()

    def test_run_agc_mcp_entrypoint_priority(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            args_def = run_agc_mcp.parse_args(["--mode", "embedded"])
            self.assertIsNone(args_def.workspace)
            self.assertIsNone(args_def.scene)
            bridge_def = AGCBackendBridge(mode="embedded", workspace=args_def.workspace, scene=args_def.scene)
            try:
                h_def = bridge_def.get_health()
                self.assertEqual(Path(h_def["workspace"]), self.ws_default.resolve())
                self.assertEqual(h_def["scene"], "alpha/realtime")
                self.assertEqual(Path(h_def["agc_db"]), self.files_default["agc_db"].resolve())
            finally:
                bridge_def.close()

            args_ovr = run_agc_mcp.parse_args(
                ["--mode", "embedded", "--workspace-dir", str(self.ws_cli), "--scene", self.scene_cli]
            )
            self.assertEqual(args_ovr.workspace, str(self.ws_cli))
            self.assertEqual(args_ovr.scene, self.scene_cli)
            bridge_ovr = AGCBackendBridge(mode="embedded", workspace=args_ovr.workspace, scene=args_ovr.scene)
            try:
                h_ovr = bridge_ovr.get_health()
                self.assertEqual(Path(h_ovr["workspace"]), self.ws_cli.resolve())
                self.assertEqual(h_ovr["scene"], "beta/simulation")
                self.assertEqual(Path(h_ovr["agc_db"]), self.files_cli["agc_db"].resolve())
            finally:
                bridge_ovr.close()

    def test_agc_backend_entrypoint_once_with_and_without_args(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            buf_def = io.StringIO()
            with contextlib.redirect_stdout(buf_def):
                rc1 = agc_backend.main(["--once"])
            self.assertEqual(rc1, 0)
            out1 = json.loads(buf_def.getvalue())
            self.assertEqual(Path(out1["workspace"]), self.ws_default.resolve())
            self.assertEqual(out1["scene"], "alpha/realtime")
            self.assertEqual(Path(out1["agc_db"]), self.files_default["agc_db"].resolve())
            self.assertFalse(self.files_cli["agc_db"].exists())

            buf_ovr = io.StringIO()
            with contextlib.redirect_stdout(buf_ovr):
                rc2 = agc_backend.main(
                    ["--workspace", str(self.ws_cli), "--scene", self.scene_cli, "--once"]
                )
            self.assertEqual(rc2, 0)
            out2 = json.loads(buf_ovr.getvalue())
            self.assertEqual(Path(out2["workspace"]), self.ws_cli.resolve())
            self.assertEqual(out2["scene"], "beta/simulation")
            self.assertEqual(Path(out2["agc_db"]), self.files_cli["agc_db"].resolve())
            self.assertTrue(self.files_cli["agc_db"].is_file())

    def test_agc_ctrl_entrypoint_priority(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            args_def = agc_ctrl.build_parser().parse_args(["--ctrl-step", "--ctrl-output", ""])
            model_def, db_def, paths_def = agc_ctrl.resolve_cli_paths(args_def)
            self.assertEqual(paths_def.workspace_root, self.ws_default.resolve())
            self.assertEqual(paths_def.scene, "alpha/realtime")
            self.assertEqual(model_def, self.files_default["e_file"].resolve())

            log_path = self.sandbox / "ctrl.log"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = agc_ctrl.main(
                    [
                        "--workspace",
                        str(self.ws_cli),
                        "--scene",
                        self.scene_cli,
                        "--log-file",
                        str(log_path),
                        "--ctrl-output",
                        "",
                        "--ctrl-step",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(self.files_cli["agc_db"].is_file())
            for handler in list(agc_ctrl.logging.getLogger("AGC_Control").handlers):
                handler.close()

    def test_legacy_web_server_and_stress_test_entrypoints(self) -> None:
        with patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            s_def = legacy_server.parse_args([])
            self.assertIsNone(s_def.workspace)
            self.assertIsNone(s_def.scene)

            s_ovr = legacy_server.parse_args(["--workspace", str(self.ws_cli), "--scene", self.scene_cli])
            self.assertEqual(s_ovr.workspace, str(self.ws_cli))
            self.assertEqual(s_ovr.scene, self.scene_cli)

            st_def = agc_stress_test.parse_args(["--cases", "10000"])
            self.assertEqual(agc_stress_test.resolve_stress_model_path(st_def), self.files_default["e_file"].resolve())

            st_ovr = agc_stress_test.parse_args(
                ["--cases", "10000", "--workspace", str(self.ws_cli), "--scene", self.scene_cli]
            )
            self.assertEqual(agc_stress_test.resolve_stress_model_path(st_ovr), self.files_cli["e_file"].resolve())

    def test_no_hardcoded_workspace_paths_in_runtime_sources(self) -> None:
        startup_cfg = json.loads((REPO_ROOT / "startup.json").read_text(encoding="utf-8"))
        for key in ("model_db", "scada_db", "svg_path", "agc_db"):
            self.assertNotIn(key, startup_cfg)

        targets = list(REPO_ROOT.glob("*.py")) + list((REPO_ROOT / "web").glob("*.py"))
        forbidden = ("d:\\codex\\workspace", "d:/codex/workspace", "d:\\codex\\sqldb", "d:/codex/sqldb")
        for py_file in targets:
            lower = py_file.read_text(encoding="utf-8").lower()
            for token in forbidden:
                self.assertNotIn(token, lower, f"{py_file.name} 仍残留写死路径 {token}")

    @staticmethod
    def _reserve_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def test_config_dynamic_getters_and_configure_lock(self) -> None:
        with patch.multiple(
            config,
            WORKSPACE=str(self.ws_default),
            RUNTIME="sim_rt",
            SCENE="case_dyn",
            HOST="127.0.0.1",
            PORT=19001,
            PORTS={"web": 19001, "mcp": 19002},
        ):
            self.assertEqual(config.get_workspace(), self.ws_default.resolve())
            self.assertEqual(config.get_runtime(), "sim_rt")
            self.assertEqual(config.get_scene(), "case_dyn")
            self.assertEqual(config.get_scene_dir(), (self.ws_default / "case_dyn" / "sim_rt").resolve())
            self.assertEqual(config.get_host(), "127.0.0.1")
            self.assertEqual(config.get_port("web"), 19001)
            self.assertEqual(config.get_port("mcp"), 19002)
            self.assertEqual(config.get_ports(), {"web": 19001, "mcp": 19002})

            # 环境变量动态覆盖（未 configure 锁定时）
            with patch.dict(
                os.environ,
                {
                    "AGC_WORKSPACE": str(self.ws_cli),
                    "AGC_RUNTIME": "env_rt",
                    "AGC_SCENE": "env_sc",
                    "AGC_HOST": "0.0.0.0",
                    "AGC_WEB_PORT": "19101",
                    "AGC_MCP_PORT": "19102",
                },
            ):
                self.assertEqual(config.get_workspace(), self.ws_cli.resolve())
                self.assertEqual(config.get_runtime(), "env_rt")
                self.assertEqual(config.get_scene(), "env_sc")
                self.assertEqual(config.get_host(), "0.0.0.0")
                self.assertEqual(config.get_port("web"), 19101)
                self.assertEqual(config.get_port("mcp"), 19102)
                self.assertEqual(config.get_ports(), {"web": 19101, "mcp": 19102})

            # configure() 锁定覆盖，reset_config() 恢复动态读取
            config.configure(
                workspace=self.ws_cli,
                runtime="locked_rt",
                scene="locked_sc",
                host="127.0.0.2",
                ports={"web": 19201, "mcp": 19202},
                use_env=False,
            )
            self.assertEqual(config.get_workspace(), self.ws_cli.resolve())
            self.assertEqual(config.get_runtime(), "locked_rt")
            self.assertEqual(config.get_scene(), "locked_sc")
            self.assertEqual(config.get_host(), "127.0.0.2")
            self.assertEqual(config.get_port("web"), 19201)
            self.assertEqual(config.get_port("mcp"), 19202)
            config.reset_config(use_env=False)
            self.assertEqual(config.get_port("web"), 19001)
            self.assertEqual(config.get_port("mcp"), 19002)

    def test_servers_and_mcp_use_config_host_ports_and_support_port_zero(self) -> None:
        free_web = self._reserve_free_port()
        free_mcp = self._reserve_free_port()
        while free_mcp == free_web:
            free_mcp = self._reserve_free_port()

        with patch.multiple(
            config,
            WORKSPACE=str(self.ws_default),
            RUNTIME="realtime",
            SCENE="alpha",
            HOST="127.0.0.1",
            PORT=free_web,
            PORTS={"web": free_web, "mcp": free_mcp},
        ):
            # CLI 默认不硬编码 host / port / runtime
            for parsed in (
                run_agc.parse_args([]),
                agc_server.parse_args([]),
                run_agc_mcp.parse_args([]),
                legacy_server.parse_args([]),
            ):
                self.assertIsNone(parsed.host)
                self.assertIsNone(parsed.port)
                self.assertIsNone(parsed.workspace)
                self.assertIsNone(parsed.runtime)
                self.assertIsNone(parsed.scene)

            # AGCBackendBridge 默认 base_url 动态取自 config.py
            bridge_dyn = AGCBackendBridge(mode="proxy")
            try:
                self.assertEqual(bridge_dyn.base_url, f"http://127.0.0.1:{free_web}")
            finally:
                bridge_dyn.close()

            # web/agc_server.create_server 不传 host/port 时绑定 config.HOST / config.PORTS["web"]
            srv_web, svc_web = agc_server.create_server(start_background=False)
            try:
                self.assertEqual(srv_web.server_address[0], "127.0.0.1")
                self.assertEqual(srv_web.server_address[1], free_web)
                self.assertEqual(svc_web.workspace_root, self.ws_default.resolve())
                self.assertEqual(svc_web.scene, "alpha/realtime")
            finally:
                srv_web.server_close()
                svc_web.close()

            # run_agc_mcp._create_standalone_http_server 不传 host/port 时绑定 config.PORTS["mcp"]
            from agc_mcp import AGCMcpServer

            mcp_bridge = AGCBackendBridge(mode="embedded")
            mcp_srv = AGCMcpServer(mcp_bridge)
            srv_mcp = run_agc_mcp._create_standalone_http_server(mcp_srv)
            try:
                self.assertEqual(srv_mcp.server_address[0], "127.0.0.1")
                self.assertEqual(srv_mcp.server_address[1], free_mcp)
            finally:
                srv_mcp.server_close()

            # 显式传入 port=0 保留 0 并分配系统空闲端口
            srv_mcp_zero = run_agc_mcp._create_standalone_http_server(mcp_srv, port=0)
            try:
                self.assertGreater(srv_mcp_zero.server_address[1], 0)
            finally:
                srv_mcp_zero.server_close()
                mcp_bridge.close()

            # runtime 参数端到端覆盖
            srv_rt, svc_rt = agc_server.create_server(
                port=0,
                workspace=self.ws_cli,
                runtime="simulation",
                scene="beta",
                start_background=False,
            )
            try:
                self.assertGreater(srv_rt.server_address[1], 0)
                self.assertEqual(svc_rt.scene, "beta/simulation")
                self.assertEqual(svc_rt.store.path, self.files_cli["agc_db"].resolve())
            finally:
                srv_rt.server_close()
                svc_rt.close()

    def test_web_daemon_flags_and_stdio_mcp_never_daemonize(self) -> None:
        """验证 Web 入口接入 maybe_daemonize，且 stdio MCP 模式严禁转入后台。"""
        for parsed in (
            run_agc.parse_args(["--daemon"]),
            agc_server.parse_args(["--background"]),
            legacy_server.parse_args(["--foreground"]),
            run_agc_mcp.parse_args(["--daemon"]),
        ):
            self.assertTrue(hasattr(parsed, "daemon") and hasattr(parsed, "foreground"))

        # run_agc.main 在 daemonized=True 时立即返回 0，不继续拉起前台服务
        with patch.object(run_agc, "_maybe_daemonize", return_value=(True, ["--port", "0"])) as mock_d, patch.object(
            run_agc, "serve_main"
        ) as mock_serve:
            rc = run_agc.main(["--daemon", "--port", "0"])
            self.assertEqual(rc, 0)
            mock_d.assert_called_once()
            mock_serve.assert_not_called()

        # web/agc_server.main 在 daemonized=True 时立即返回 0
        with patch.object(agc_server, "_maybe_daemonize", return_value=(True, [])) as mock_d, patch.object(
            agc_server, "create_server"
        ) as mock_create:
            rc = agc_server.main(["--daemon"])
            self.assertEqual(rc, 0)
            mock_d.assert_called_once()
            mock_create.assert_not_called()

        # run_agc_mcp 在 --transport stdio 模式下绝不可调用 _maybe_daemonize
        with patch.object(run_agc_mcp, "_maybe_daemonize") as mock_d, patch.object(
            run_agc_mcp, "_run_stdio_loop", return_value=0
        ) as mock_stdio, patch.multiple(config, WORKSPACE=str(self.ws_default), SCENE=self.scene_default):
            rc = run_agc_mcp.main(["--transport", "stdio", "--mode", "embedded", "--daemon"])
            self.assertEqual(rc, 0)
            mock_d.assert_not_called()
            mock_stdio.assert_called_once()

        # run_agc_mcp 在 streamable-http 模式下允许转后台
        with patch.object(run_agc_mcp, "_maybe_daemonize", return_value=(True, [])) as mock_d:
            rc = run_agc_mcp.main(["--transport", "streamable-http", "--daemon"])
            self.assertEqual(rc, 0)
            mock_d.assert_called_once()


if __name__ == "__main__":
    unittest.main()
