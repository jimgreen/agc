"""秦岭微电网 AGC MCP 服务（Streamable HTTP / Proxy / 安全门控）自动化测试。

全部测试在临时目录隔离运行，不修改真实数据库，不向现场发送任何指令。
"""

from __future__ import annotations

import gzip
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agc_mcp import AGCBackendBridge, AGCMcpServer
from agc_service import AGCRealtimeService
from run_agc_mcp import _create_standalone_http_server
from tests.test_agc_qinling import _build_fixture_env
from web.agc_server import create_server


def _http_request(
    url: str,
    *,
    method: str = "GET",
    payload: Any = None,
    raw_body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    req_headers = dict(headers or {})
    body = raw_body
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=body, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=10.0) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except HTTPError as err:
        try:
            hdrs = {k.lower(): v for k, v in err.headers.items()}
            return int(err.code), hdrs, err.read()
        finally:
            err.close()


class AGCMcpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = _build_fixture_env(Path(self._tmp.name))
        self.sent_commands: list[tuple[str, int, int, Any]] = []

        def fake_sender(kind: str, rtu: int, pnt: int, val: Any) -> bool:
            self.sent_commands.append((kind, rtu, pnt, val))
            return True

        self.server, self.service = create_server(
            host="127.0.0.1",
            port=0,
            model_db=self.env["model_db"],
            scada_db=self.env["scada_db"],
            svg_path=self.env["svg_path"],
            agc_db=self.env["agc_db"],
            command_sender=fake_sender,
            start_background=False,
        )
        self.addCleanup(self.service.close)
        self.port = int(self.server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _mcp_call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        endpoint: str = "/mcp",
        req_id: Any = 1,
        session_id: Optional[str] = None,
        accept: str = "application/json",
    ) -> Tuple[int, Dict[str, str], Any]:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            body["id"] = req_id
        if params is not None:
            body["params"] = params
        headers = {"Accept": accept}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        status, resp_headers, raw = _http_request(
            f"{self.base_url}{endpoint}",
            method="POST",
            payload=body,
            headers=headers,
        )
        if not raw:
            return status, resp_headers, None
        ctype = resp_headers.get("content-type", "")
        if "application/json" in ctype:
            return status, resp_headers, json.loads(raw.decode("utf-8"))
        return status, resp_headers, raw.decode("utf-8")

    def _tool_call(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        endpoint: str = "/mcp",
        session_id: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        status, _, resp = self._mcp_call(
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            endpoint=endpoint,
            session_id=session_id,
        )
        self.assertEqual(status, 200)
        self.assertIn("result", resp, f"工具调用返回异常: {resp}")
        result = resp["result"]
        text_content = result["content"][0]["text"]
        parsed = json.loads(text_content)
        return result, parsed

    def test_streamable_http_lifecycle_both_endpoints(self) -> None:
        # 1. /api/health 暴露 MCP 端点元数据
        status, _, raw = _http_request(f"{self.base_url}/api/health")
        self.assertEqual(status, 200)
        health = json.loads(raw.decode("utf-8"))
        self.assertEqual(health["mcp_endpoints"], ["/mcp", "/api/mcp"])
        self.assertEqual(health["mcp_tool_count"], 32)

        # 2. OPTIONS 预检与 GET 能力探活（/mcp 与 /api/mcp）
        for ep in ("/mcp", "/api/mcp"):
            st_opt, hdr_opt, _ = _http_request(f"{self.base_url}{ep}", method="OPTIONS")
            self.assertEqual(st_opt, 204)
            self.assertIn("POST", hdr_opt.get("access-control-allow-methods", ""))

            st_get, _, raw_get = _http_request(f"{self.base_url}{ep}", method="GET")
            self.assertEqual(st_get, 200)
            info = json.loads(raw_get.decode("utf-8"))
            self.assertEqual(info["transport"], "streamable-http")
            self.assertEqual(info["toolCount"], 32)
            self.assertEqual(info["resourceCount"], 5)
            self.assertEqual(info["promptCount"], 3)

        # 3. initialize -> notifications/initialized -> ping -> tools/list -> resources -> prompts -> DELETE
        st, hdrs, init_resp = self._mcp_call(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "unit-test-client", "version": "1.0.0"},
            },
            endpoint="/mcp",
        )
        self.assertEqual(st, 200)
        sid = hdrs.get("mcp-session-id")
        self.assertTrue(sid)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", init_resp["result"]["capabilities"])
        self.assertIn("resources", init_resp["result"]["capabilities"])

        st_notif, _, notif_body = self._mcp_call(
            "notifications/initialized",
            {},
            endpoint="/mcp",
            req_id=None,
            session_id=sid,
        )
        self.assertEqual(st_notif, 202)
        self.assertIsNone(notif_body)

        st_ping, _, ping_resp = self._mcp_call("ping", {}, endpoint="/api/mcp", session_id=sid)
        self.assertEqual(st_ping, 200)
        self.assertEqual(ping_resp["result"], {})

        # 资源清单与全部 5 个只读资源读取
        st_rl, _, rl_resp = self._mcp_call("resources/list", {}, endpoint="/api/mcp", session_id=sid)
        self.assertEqual(st_rl, 200)
        uris = [r["uri"] for r in rl_resp["result"]["resources"]]
        self.assertEqual(
            uris,
            [
                "agc://health",
                "agc://snapshot/summary",
                "agc://control/latest",
                "agc://device-configs",
                "agc://presets",
            ],
        )
        for uri in uris:
            st_rr, _, rr_resp = self._mcp_call("resources/read", {"uri": uri}, endpoint="/mcp", session_id=sid)
            self.assertEqual(st_rr, 200)
            contents = rr_resp["result"]["contents"]
            self.assertEqual(contents[0]["uri"], uri)
            self.assertEqual(contents[0]["mimeType"], "application/json")
            self.assertIsInstance(json.loads(contents[0]["text"]), dict)

        # Prompts 列表与读取
        st_pl, _, pl_resp = self._mcp_call("prompts/list", {}, endpoint="/mcp", session_id=sid)
        self.assertEqual(st_pl, 200)
        prompt_names = [p["name"] for p in pl_resp["result"]["prompts"]]
        self.assertIn("shift_handover_inspection", prompt_names)
        self.assertIn("optimize_dispatch_scheme", prompt_names)
        self.assertIn("blizzard_contingency_drill", prompt_names)

        st_pg, _, pg_resp = self._mcp_call(
            "prompts/get",
            {"name": "optimize_dispatch_scheme", "arguments": {"goal": "优先护电池"}},
            endpoint="/mcp",
            session_id=sid,
        )
        self.assertEqual(st_pg, 200)
        self.assertIn("优先护电池", pg_resp["result"]["messages"][0]["content"]["text"])

        # DELETE 注销会话
        st_del, _, raw_del = _http_request(
            f"{self.base_url}/mcp",
            method="DELETE",
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_del, 200)
        self.assertTrue(json.loads(raw_del.decode("utf-8"))["session_closed"])

    def test_protocol_sse_batch_and_errors(self) -> None:
        # 1. Accept: text/event-stream 返回标准 SSE 封装
        st_sse, hdr_sse, sse_text = self._mcp_call(
            "ping",
            {},
            accept="text/event-stream",
        )
        self.assertEqual(st_sse, 200)
        self.assertIn("text/event-stream", hdr_sse.get("content-type", ""))
        self.assertTrue(sse_text.startswith("event: message\ndata: "))
        data_line = [ln[6:] for ln in sse_text.splitlines() if ln.startswith("data: ")][0]
        self.assertEqual(json.loads(data_line)["result"], {})

        # 2. JSON-RPC Batch 数组请求
        batch_payload = [
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 11, "method": "resources/list"},
        ]
        st_batch, _, raw_batch = _http_request(
            f"{self.base_url}/api/mcp",
            method="POST",
            payload=batch_payload,
        )
        self.assertEqual(st_batch, 200)
        batch_resp = json.loads(raw_batch.decode("utf-8"))
        self.assertEqual(len(batch_resp), 2)
        self.assertEqual(batch_resp[0]["id"], 10)
        self.assertEqual(batch_resp[1]["id"], 11)

        # 3. 非法 JSON -> HTTP 400 + -32700
        st_bad, _, raw_bad = _http_request(
            f"{self.base_url}/mcp",
            method="POST",
            raw_body=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(json.loads(raw_bad.decode("utf-8"))["error"]["code"], -32700)

        # 4. 未知方法 / 未知工具 / 未知资源
        _, _, err_method = self._mcp_call("unknown/method", {})
        self.assertEqual(err_method["error"]["code"], -32601)

        _, _, err_tool = self._mcp_call("tools/call", {"name": "agc_nonexistent", "arguments": {}})
        self.assertEqual(err_tool["error"]["code"], -32602)

        _, _, err_res = self._mcp_call("resources/read", {"uri": "agc://unknown"})
        self.assertEqual(err_res["error"]["code"], -32602)

    def test_tool_prefix_naming_and_risk_annotations(self) -> None:
        _, _, resp = self._mcp_call("tools/list", {})
        tools = resp["result"]["tools"]
        self.assertEqual(len(tools), 32)

        module_counts: Dict[str, int] = {}
        high_risk_names = set()
        for tool in tools:
            name = tool["name"]
            meta = tool["_meta"]
            ann = tool["annotations"]
            mod = meta["module"]
            module_counts[mod] = module_counts.get(mod, 0) + 1
            self.assertTrue(name.startswith(f"agc_{mod}_"), f"工具命名未带模块前缀: {name}")

            risk = meta["riskLevel"]
            if risk == "high_risk_control":
                high_risk_names.add(name)
                self.assertIn("[高危·写库/控机·需confirm=true]", tool["description"])
                self.assertTrue(ann["destructiveHint"])
                self.assertTrue(meta["requiresConfirm"])
            elif risk == "read_only":
                self.assertIn("[只读]", tool["description"])
                self.assertTrue(ann["readOnlyHint"])
                self.assertFalse(meta["requiresConfirm"])
            elif risk == "safety_estop":
                self.assertIn("[安全保护·紧急停控]", tool["description"])
                self.assertFalse(meta["requiresConfirm"])

        self.assertEqual(
            module_counts,
            {"monitor": 9, "sim": 4, "ctrl": 5, "dev": 5, "cmd": 2, "sys": 7},
        )
        self.assertEqual(
            high_risk_names,
            {
                "agc_ctrl_run_cycle",
                "agc_ctrl_set_mode_and_auto",
                "agc_dev_transfer_scheme",
                "agc_dev_reset_configs",
                "agc_cmd_execute_manual",
                "agc_sys_maintain_history",
            },
        )

        # 验证自定义总前缀适配层
        custom_server = AGCMcpServer(AGCBackendBridge(service=self.service), tool_prefix="qinling")
        custom_names = [t["name"] for t in custom_server.list_tools()]
        self.assertTrue(all(n.startswith("qinling_") for n in custom_names))
        self.assertIn("qinling_monitor_get_snapshot", custom_names)
        self.assertIn("qinling_ctrl_emergency_stop", custom_names)

    def test_core_readonly_simulation_and_config_tools_e2e(self) -> None:
        # 1. 开环试算一拍（无需 confirm）
        res_run, data_run = self._tool_call("agc_ctrl_run_cycle", {})
        self.assertFalse(res_run["isError"])
        self.assertTrue(data_run.get("ok"))
        latest_cycle = int(data_run["control"]["cycle"])
        self.assertGreaterEqual(latest_cycle, 1)

        # 2. monitor 全系列只读工具
        _, health = self._tool_call("agc_monitor_get_health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["loop_mode"], "open")

        _, snap = self._tool_call("agc_monitor_get_snapshot", {"include_devices": True})
        self.assertIn("agc_status", snap)
        self.assertIn("evaluation", snap)
        self.assertGreaterEqual(len(snap.get("devices", [])), 3)

        _, dev_list = self._tool_call("agc_monitor_list_devices", {"dev_type": "ACGenerator"})
        self.assertEqual(dev_list["total_matched"], 3)

        _, meas = self._tool_call("agc_monitor_query_measurements", {"dev_type": "ACGenerator", "meas_type": "P_GEN"})
        self.assertGreaterEqual(meas["total_matched"], 1)

        _, trace = self._tool_call(
            "agc_monitor_get_measurement_trace",
            {"dev_type": "ACGenerator", "dev_name": "交流风电-1", "meas_type": "P_GEN", "window_minutes": 30},
        )
        self.assertIn("points", trace)

        _, agc_status = self._tool_call("agc_monitor_get_agc_status", {"only_changed_rows": False})
        self.assertIn("latest", agc_status)
        self.assertIn("evaluation", agc_status["latest"])

        _, cyc_replay = self._tool_call("agc_monitor_get_strategy_cycle", {"cycle": latest_cycle})
        self.assertTrue(cyc_replay.get("ok"))
        self.assertEqual(int(cyc_replay["strategy"]["cycle"]), latest_cycle)

        _, trends = self._tool_call("agc_monitor_query_trends", {"window_minutes": 60, "limit": 50})
        self.assertIn("points", trends)

        _, tracking = self._tool_call(
            "agc_monitor_get_device_tracking",
            {"dev_type": "ACGenerator", "dev_name": "交流柴发-1", "set_type": "p_set"},
        )
        self.assertIn("stats", tracking)

        # 3. sim 系列（预演零副作用、四方案对比、极地气象推演+复位）
        _, presets = self._tool_call("agc_sim_get_presets")
        self.assertIn("presets", presets)

        _, preview = self._tool_call(
            "agc_sim_preview_strategy",
            {"preset": "aggressive_renewable", "settings": {"step_coefficient": 0.9}},
        )
        self.assertTrue(preview.get("ok"))
        self.assertIn("preview", preview)
        self.assertIn("evaluation", preview)
        self.assertIn("comparison", preview)
        # 确认零写库：周期号未递增
        _, status_after_preview = self._tool_call("agc_monitor_get_agc_status")
        self.assertEqual(int(status_after_preview["latest"]["cycle"]), latest_cycle)

        _, compare = self._tool_call("agc_sim_compare_scenarios")
        self.assertTrue(compare.get("ok"))
        self.assertEqual(len(compare.get("scenarios", [])), 4)

        _, env_apply = self._tool_call(
            "agc_sim_antarctic_environment",
            {"action": "apply", "preset": "katabatic_blizzard", "recalculate": True},
        )
        self.assertTrue(env_apply.get("ok"))
        self.assertTrue(env_apply["antarctic_coupling"]["override_active"])
        self.assertEqual(env_apply["antarctic_coupling"]["wind_cap_pct"], 0.0)

        _, env_reset = self._tool_call(
            "agc_sim_antarctic_environment",
            {"action": "reset", "recalculate": True},
        )
        self.assertTrue(env_reset.get("ok"))
        self.assertFalse(env_reset["antarctic_coupling"]["override_active"])

        # 4. 参数整定与热重载
        _, param_res = self._tool_call(
            "agc_ctrl_update_control_parameters",
            {"preset": "standard", "recalculate": True},
        )
        self.assertTrue(param_res.get("ok"))

        _, reload_res = self._tool_call("agc_ctrl_reload_model")
        self.assertTrue(reload_res.get("ok"))

        # 5. dev 设备配置与 96 点曲线管理
        _, cfgs = self._tool_call("agc_dev_list_configs")
        self.assertGreaterEqual(cfgs["matched_count"], 3)

        _, save_cfg = self._tool_call(
            "agc_dev_save_configs",
            {
                "items": [
                    {
                        "dev_type": "ACGenerator",
                        "dev_name": "交流风电-1",
                        "set_type": "p_set",
                        "control_state": "track",
                        "curve_interp": "linear",
                    }
                ]
            },
        )
        self.assertTrue(save_cfg.get("ok"))

        _, save_curve = self._tool_call(
            "agc_dev_manage_curve",
            {
                "action": "save",
                "dev_type": "ACGenerator",
                "dev_name": "交流风电-1",
                "set_type": "p_set",
                "template": "pv_bell",
                "curve_interp": "linear",
            },
        )
        self.assertTrue(save_curve.get("ok"))

        _, got_curve = self._tool_call(
            "agc_dev_manage_curve",
            {"action": "get", "dev_type": "ACGenerator", "dev_name": "交流风电-1", "set_type": "p_set"},
        )
        self.assertEqual(len(got_curve["points"]), 96)

        _, exported = self._tool_call("agc_dev_transfer_scheme", {"action": "export"})
        self.assertIn("configs", exported)
        self.assertIn("curves", exported)

        # 6. cmd 与 sys 只读/参数查询
        _, cmds = self._tool_call("agc_cmd_list_commands", {"kind": "all"})
        self.assertIn("yt", cmds)
        self.assertIn("yk", cmds)

        _, logs = self._tool_call("agc_sys_query_logs", {"log_scope": "control", "page": 1, "page_size": 10})
        self.assertIn("items", logs)

        _, rset = self._tool_call("agc_sys_runtime_settings", {"action": "get"})
        self.assertIn("backend", rset)

    def test_high_risk_safety_guard_and_emergency_stop(self) -> None:
        # 1. 未传 confirm=True 切入闭环 -> 被安全门控拦截
        res_blk, blk = self._tool_call("agc_ctrl_set_mode_and_auto", {"loop_mode": "closed"})
        self.assertTrue(res_blk["isError"])
        self.assertTrue(blk["blocked_by_safety_guard"])
        self.assertEqual(self.service.loop_mode, "open")

        # 2. 未传 confirm=True 人工下发指令 -> 拦截且零指令发出
        res_cmd_blk, cmd_blk = self._tool_call(
            "agc_cmd_execute_manual",
            {"dev_type": "ACGenerator", "dev_name": "交流风电-1", "set_type": "p_set", "value": 25.0},
        )
        self.assertTrue(res_cmd_blk["isError"])
        self.assertTrue(cmd_blk["blocked_by_safety_guard"])
        self.assertEqual(len(self.sent_commands), 0)

        # 3. 未传 confirm=True 重置配置 / 整站导入 / 清空日志 -> 全部拦截
        res_rst_blk, rst_blk = self._tool_call("agc_dev_reset_configs", {})
        self.assertTrue(res_rst_blk["isError"])
        self.assertTrue(rst_blk["blocked_by_safety_guard"])

        _, exported = self._tool_call("agc_dev_transfer_scheme", {"action": "export"})
        res_imp_blk, imp_blk = self._tool_call(
            "agc_dev_transfer_scheme",
            {"action": "import", "bundle": exported},
        )
        self.assertTrue(res_imp_blk["isError"])
        self.assertTrue(imp_blk["blocked_by_safety_guard"])

        res_clr_blk, clr_blk = self._tool_call("agc_sys_maintain_history", {"action": "clear_runtime_logs"})
        self.assertTrue(res_clr_blk["isError"])
        self.assertTrue(clr_blk["blocked_by_safety_guard"])

        # 4. 传入 confirm=True 切入闭环 -> 放行
        res_closed, closed_data = self._tool_call(
            "agc_ctrl_set_mode_and_auto",
            {"loop_mode": "closed", "confirm": True},
        )
        self.assertFalse(res_closed["isError"])
        self.assertTrue(closed_data.get("ok"))
        self.assertEqual(self.service.loop_mode, "closed")

        # 5. 闭环状态下不传 confirm 执行 run_cycle -> 拦截；传 confirm=True -> 放行
        res_cyc_blk, cyc_blk = self._tool_call("agc_ctrl_run_cycle", {})
        self.assertTrue(res_cyc_blk["isError"])
        self.assertTrue(cyc_blk["blocked_by_safety_guard"])

        res_cyc_ok, cyc_ok = self._tool_call("agc_ctrl_run_cycle", {"confirm": True})
        self.assertFalse(res_cyc_ok["isError"])
        self.assertTrue(cyc_ok.get("ok"))

        # 6. 传入 confirm=True 人工下发指令 -> 成功调用 fake_sender
        before_cnt = len(self.sent_commands)
        res_manual_ok, manual_ok = self._tool_call(
            "agc_cmd_execute_manual",
            {
                "dev_type": "ACGenerator",
                "dev_name": "交流风电-1",
                "set_type": "p_set",
                "value": 30.0,
                "confirm": True,
            },
        )
        self.assertFalse(res_manual_ok["isError"])
        self.assertTrue(manual_ok.get("ok"))
        self.assertGreater(len(self.sent_commands), before_cnt)

        # 7. 紧急停控无需 confirm，随时立即生效并强制退开环
        res_estop, estop_data = self._tool_call("agc_ctrl_emergency_stop", {"reason": "自动化测试验证急停"})
        self.assertFalse(res_estop["isError"])
        self.assertTrue(estop_data.get("ok"))
        self.assertEqual(self.service.loop_mode, "open")
        self.assertFalse(self.service.auto_enabled)

        # 8. 传入 confirm=True 放行重置、导入与清空运行日志
        res_rst_ok, rst_ok = self._tool_call("agc_dev_reset_configs", {"confirm": True})
        self.assertFalse(res_rst_ok["isError"])
        self.assertTrue(rst_ok.get("ok"))

        res_imp_ok, imp_ok = self._tool_call(
            "agc_dev_transfer_scheme",
            {"action": "import", "bundle": exported, "confirm": True},
        )
        self.assertFalse(res_imp_ok["isError"])
        self.assertTrue(imp_ok.get("ok"))

        res_clr_ok, clr_ok = self._tool_call(
            "agc_sys_maintain_history",
            {"action": "clear_runtime_logs", "confirm": True},
        )
        self.assertFalse(res_clr_ok["isError"])
        self.assertTrue(clr_ok.get("ok"))

    def test_proxy_bridge_and_standalone_http_server(self) -> None:
        bridge = AGCBackendBridge(mode="proxy", base_url=self.base_url)
        mcp_srv = AGCMcpServer(bridge)
        standalone = _create_standalone_http_server(mcp_srv, host="127.0.0.1", port=0)
        standalone_port = int(standalone.server_address[1])
        t = threading.Thread(target=standalone.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{standalone_port}/mcp"
            st_init, hdrs, raw_init = _http_request(
                url,
                method="POST",
                payload={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "proxy-test"}},
                },
            )
            self.assertEqual(st_init, 200)
            sid = hdrs.get("mcp-session-id")
            self.assertTrue(sid)
            self.assertEqual(json.loads(raw_init.decode("utf-8"))["result"]["protocolVersion"], "2025-03-26")

            # 通过 proxy 调用健康检查与四方案比选
            for tool_name in ("agc_monitor_get_health", "agc_sim_compare_scenarios"):
                st_call, _, raw_call = _http_request(
                    url,
                    method="POST",
                    payload={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": {}},
                    },
                    headers={"Mcp-Session-Id": sid},
                )
                self.assertEqual(st_call, 200)
                parsed = json.loads(json.loads(raw_call.decode("utf-8"))["result"]["content"][0]["text"])
                self.assertTrue(parsed.get("ok"))
        finally:
            bridge.close()
            standalone.shutdown()
            standalone.server_close()

    def test_mcp_gzip_slim_payload_and_loopback_normalization(self) -> None:
        """验证 MCP 响应 gzip 压缩、默认载荷瘦身（剥离 26KB 内部拓扑矩阵与 raw）、按需展开及 localhost 归一化。"""
        # 1. localhost 代理地址自动归一化为 127.0.0.1，且 mode=auto 探活无锁死
        b_local = AGCBackendBridge(mode="auto", base_url=f"http://localhost:{self.port}")
        self.assertEqual(b_local.base_url, f"http://127.0.0.1:{self.port}")
        try:
            self.assertTrue(b_local.get_health()["ok"])
            self.assertEqual(b_local.resolved_mode, "proxy")
            # 复用同一 Keep-Alive 连接二次调用
            self.assertTrue(b_local.get_health()["ok"])
        finally:
            b_local.close()

        # 2. 先算一拍让快照与策略表就绪
        self._tool_call("agc_ctrl_run_cycle", {})

        # 3. 校验默认响应已剥离重型内部拓扑调试键与设备 raw 字段
        _, snap = self._tool_call("agc_monitor_get_snapshot", {})
        metrics = (snap.get("latest_strategy_summary") or {}).get("metrics") or {}
        for heavy_key in ("dcTransferGroups", "optimizationIslands", "hydrogenControl"):
            self.assertNotIn(heavy_key, metrics)

        _, dev_list = self._tool_call("agc_monitor_list_devices", {})
        self.assertGreaterEqual(len(dev_list.get("items") or []), 3)
        for item in dev_list["items"]:
            self.assertNotIn("raw", item)

        # 按需 include_raw=True 仍可完整取回 raw
        _, dev_raw = self._tool_call("agc_monitor_list_devices", {"include_raw": True, "limit": 2})
        self.assertTrue(any("raw" in item for item in dev_raw["items"]))

        # 4. 校验 /mcp 支持 Accept-Encoding: gzip 压缩传输
        st, hdrs, raw_gz = _http_request(
            f"{self.base_url}/mcp",
            method="POST",
            payload={"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json", "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-encoding"), "gzip")
        decoded = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
        self.assertEqual(len(decoded["result"]["tools"]), 32)

    def test_runtime_file_log_mcp_tools_inproc_and_proxy(self) -> None:
        from datetime import datetime
        import os
        import time

        rlog = self.service.runtime_log
        rlog.log("INFO", "telemetry", "startup", "AGC MCP 按天运行日志测试启动")
        rlog.log("WARNING", "channel_guard", "ack_slow", "回执延迟预警")
        rlog.log("ERROR", "telemetry", "scada_read_error", "模拟读取实时库失败 RTU-9")

        old_file = rlog.log_dir / "agc-runtime-20250101.log"
        old_file.write_text("2025-01-01 00:00:01.000 [ERROR] [system] [old] 过期日志\n", encoding="utf-8")
        old_ts = time.time() - 120 * 86400
        os.utime(old_file, (old_ts, old_ts))

        today_str = datetime.now().strftime("%Y-%m-%d")

        # 1. inproc 模式：列出文件（支持 date / filename 过滤）
        res_list, d_list = self._tool_call("agc_sys_list_runtime_log_files", {})
        self.assertFalse(res_list["isError"])
        self.assertGreaterEqual(d_list["total_files"], 2)
        self.assertGreater(d_list["total_bytes"], 0)
        self.assertIn(today_str, d_list["dates"])

        res_filt, d_filt = self._tool_call(
            "agc_sys_list_runtime_log_files",
            {"date": today_str, "filename": "agc-runtime"},
        )
        self.assertFalse(res_filt["isError"])
        self.assertEqual(d_filt["matched_files"], 1)
        today_name = d_filt["files"][0]["name"]

        # 2. 查询日志内容（按日期、文件名、关键字、级别、limit）
        res_err, d_err = self._tool_call(
            "agc_sys_query_runtime_logs",
            {"date": today_str, "filename": today_name, "level": "ERROR", "keyword": "RTU-9", "limit": 20},
        )
        self.assertFalse(res_err["isError"])
        self.assertEqual(d_err["matched_lines"], 1)
        self.assertEqual(d_err["items"][0]["level"], "ERROR")
        self.assertIn("模拟读取实时库失败", d_err["items"][0]["message"])

        # 3. 通过 proxy 模式验证读取保留策略与设置保留天数并清理
        bridge = AGCBackendBridge(mode="proxy", base_url=self.base_url)
        mcp_proxy = AGCMcpServer(bridge)
        try:
            pol_resp, _ = mcp_proxy.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "agc_sys_get_runtime_log_policy", "arguments": {}},
                }
            )
            pol = pol_resp["result"]["structuredContent"]
            self.assertEqual(pol["retention_days"], 90)
            self.assertGreaterEqual(pol["file_count"], 2)
            self.assertGreater(pol["total_bytes"], 0)

            # 非法保留天数拒绝
            bad_resp, _ = mcp_proxy.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "agc_sys_set_runtime_log_retention", "arguments": {"retention_days": 0}},
                }
            )
            self.assertTrue(bad_resp["result"]["isError"])

            # 合法保留天数生效并立即清理 120 天前过期文件
            set_resp, _ = mcp_proxy.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "agc_sys_set_runtime_log_retention", "arguments": {"retention_days": 30}},
                }
            )
            self.assertFalse(set_resp["result"]["isError"])
            set_data = set_resp["result"]["structuredContent"]
            self.assertEqual(set_data["retention_days"], 30)
            self.assertEqual(set_data["cleanup"]["removed_files"], 1)
            self.assertFalse(old_file.exists())

            # 复查保留策略已变为 30 天
            _, pol2 = self._tool_call("agc_sys_get_runtime_log_policy", {})
            self.assertEqual(pol2["retention_days"], 30)
        finally:
            bridge.close()


if __name__ == "__main__":
    unittest.main()
