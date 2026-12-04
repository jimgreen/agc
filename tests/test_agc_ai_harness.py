"""秦岭微电网 AGC DeepSeek + Agent Harness 与 /api/ai/* 流式接口自动化测试。

全部测试使用隔离临时库与 Mock DeepSeek 客户端，不访问公网、不修改真实数据库、不发任何现场指令。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence
from urllib.request import Request, urlopen

from agc_ai_harness import AGCAgentHarness, DeepSeekClient
from tests.test_agc_qinling import _build_fixture_env
from web.agc_server import create_server


class _FakeDeepSeekClient(DeepSeekClient):
    """按预设剧本模拟 DeepSeek 流式 reasoning / delta / tool_calls 输出。"""

    def __init__(self, script: List[List[Dict[str, Any]]]) -> None:
        super().__init__(timeout_seconds=10.0)
        self.script = list(script)
        self.calls: List[Dict[str, Any]] = []

    def stream_chat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        temperature: float = 0.2,
        timeout_seconds: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        self.calls.append(
            {
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "messages": list(messages),
                "tools": list(tools or []),
            }
        )
        events = self.script.pop(0) if self.script else [{"type": "turn_end", "content": "ok", "tool_calls": []}]
        for ev in events:
            yield ev

    def test_connection(self, *, base_url: str, api_key: str, model: str) -> Dict[str, Any]:
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}
        return {"ok": True, "model": model, "latency_ms": 12.5, "endpoint": f"{base_url}/chat/completions"}


def _post_sse(url: str, body: Dict[str, Any]) -> List[Dict[str, Any]]:
    req = Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    events: List[Dict[str, Any]] = []
    with urlopen(req, timeout=15.0) as resp:
        assert resp.status == 200
        raw = resp.read().decode("utf-8")
    for block in raw.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def _http_json(url: str, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    req = Request(url, data=data, headers=hdrs, method=method)
    with urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AGCAiHarnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_env_key = os.environ.pop("DEEPSEEK_API_KEY", None)
        self.addCleanup(self._restore_env)

        self.env = _build_fixture_env(Path(self._tmp.name))
        self.sent_commands: List[tuple[str, int, int, Any]] = []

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
        self.harness: AGCAgentHarness = self.server.RequestHandlerClass.ai_harness_ref
        self.port = int(self.server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

        # 先算一拍让快照有真实周期数据
        self.service.run_control_cycle(trigger="manual")

    def _restore_env(self) -> None:
        if self._orig_env_key is not None:
            os.environ["DEEPSEEK_API_KEY"] = self._orig_env_key
        else:
            os.environ.pop("DEEPSEEK_API_KEY", None)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_config_persistence_masking_and_presets(self) -> None:
        # 1. 默认无 Key 时为 offline_harness 模式
        cfg0 = _http_json(f"{self.base_url}/api/ai/config")["config"]
        self.assertEqual(cfg0["mode"], "offline_harness")
        self.assertFalse(cfg0["has_api_key"])
        self.assertEqual(cfg0["tool_count"], 28)

        # 2. 保存配置并校验 API Key 脱敏返回
        saved = _http_json(
            f"{self.base_url}/api/ai/config",
            method="POST",
            body={
                "base_url": "https://api.deepseek.com",
                "model": "deepseek-reasoner",
                "api_key": "sk-test-1234567890abcd",
                "max_steps": 6,
                "temperature": 0.3,
            },
        )["config"]
        self.assertEqual(saved["mode"], "deepseek")
        self.assertEqual(saved["model"], "deepseek-reasoner")
        self.assertTrue(saved["has_api_key"])
        self.assertEqual(saved["api_key_masked"], "sk-t...abcd")
        self.assertNotIn("1234567890", json.dumps(saved))

        # 3. 留空 api_key 更新其他项不应误清空已有密钥
        saved2 = _http_json(
            f"{self.base_url}/api/ai/config",
            method="POST",
            body={"model": "deepseek-chat", "api_key": ""},
        )["config"]
        self.assertTrue(saved2["has_api_key"])
        self.assertEqual(saved2["model"], "deepseek-chat")

        # 4. 三语快捷任务清单
        for lang in ("zh-CN", "en-US", "ru-RU"):
            presets = _http_json(f"{self.base_url}/api/ai/presets?lang={lang}")["presets"]
            self.assertEqual(len(presets), 6)
            self.assertTrue(all(p["title"] and p["prompt"] for p in presets))

    def test_offline_harness_executes_real_mcp_tools(self) -> None:
        # 无需 API Key，本地规则编排可直接执行四方案比选与暴风雪推演（含自动复位）
        evs_cmp = _post_sse(
            f"{self.base_url}/api/ai/chat",
            {"session_id": "off1", "message": "请执行四方案同断面比选", "page": "agc-control", "lang": "zh-CN"},
        )
        types = [e["type"] for e in evs_cmp]
        self.assertIn("tool_start", types)
        self.assertIn("tool_result", types)
        self.assertIn("delta", types)
        self.assertIn("done", types)
        tool_names = [e["name"] for e in evs_cmp if e["type"] == "tool_result"]
        self.assertIn("agc_sim_compare_scenarios", tool_names)

        evs_bliz = _post_sse(
            f"{self.base_url}/api/ai/chat",
            {"session_id": "off2", "message": "执行暴风雪大风切出推演", "page": "wallboard", "lang": "zh-CN"},
        )
        bliz_tools = [e["name"] for e in evs_bliz if e["type"] == "tool_result"]
        self.assertIn("agc_sim_antarctic_environment", bliz_tools)
        # 确认推演结束后已自动复位回 SCADA 实测
        self.assertFalse(self.service._env_override.get("enabled", False))

    def test_deepseek_multi_step_tool_calling_and_schema_strip(self) -> None:
        fake_llm = _FakeDeepSeekClient(
            script=[
                # 第 1 步：模型调用只读工具获取四方案比选
                [
                    {"type": "reasoning", "text": "先获取同断面四方案对比数据"},
                    {
                        "type": "turn_end",
                        "content": "",
                        "reasoning_content": "先获取同断面四方案对比数据",
                        "tool_calls": [
                            {
                                "id": "call_cmp_1",
                                "type": "function",
                                "function": {"name": "agc_sim_compare_scenarios", "arguments": "{}"},
                            }
                        ],
                    },
                ],
                # 第 2 步：模型基于工具结果输出最终结论
                [
                    {"type": "delta", "text": "四方案比选完成，推荐标准均衡方案。"},
                    {
                        "type": "turn_end",
                        "content": "四方案比选完成，推荐标准均衡方案。",
                        "reasoning_content": "",
                        "tool_calls": [],
                    },
                ],
            ]
        )
        self.harness.llm_client = fake_llm
        _http_json(
            f"{self.base_url}/api/ai/config",
            method="POST",
            body={"api_key": "sk-mock-key-123456", "model": "deepseek-chat"},
        )
        test_res = _http_json(f"{self.base_url}/api/ai/test", method="POST", body={})
        self.assertTrue(test_res["ok"])

        evs = _post_sse(
            f"{self.base_url}/api/ai/chat",
            {"session_id": "ds_multi", "message": "对比四套方案", "page": "agc-control", "lang": "zh-CN"},
        )
        self.assertEqual(len(fake_llm.calls), 2)
        # 校验暴露给模型的 28 个工具均已剥离 confirm 参数（防模型越权绕过审批）
        for tool_def in fake_llm.calls[0]["tools"]:
            props = (tool_def["function"]["parameters"] or {}).get("properties") or {}
            self.assertNotIn("confirm", props, f"高危 confirm 字段不应暴露给模型: {tool_def['function']['name']}")
        # 校验流式事件齐全
        self.assertTrue(any(e["type"] == "reasoning" for e in evs))
        self.assertTrue(any(e["type"] == "tool_result" and e["name"] == "agc_sim_compare_scenarios" and e["ok"] for e in evs))
        self.assertTrue(any(e["type"] == "delta" and "推荐标准均衡方案" in e["text"] for e in evs))

    def test_high_risk_human_in_the_loop_approval_flow(self) -> None:
        # 剧本：模型试图切入闭环（甚至恶意夹带 confirm=True），Harness 必须强行拦截并挂起审批
        fake_llm = _FakeDeepSeekClient(
            script=[
                [
                    {
                        "type": "turn_end",
                        "content": "",
                        "reasoning_content": "",
                        "tool_calls": [
                            {
                                "id": "call_closed_1",
                                "type": "function",
                                "function": {
                                    "name": "agc_ctrl_set_mode_and_auto",
                                    "arguments": json.dumps({"loop_mode": "closed", "confirm": True}),
                                },
                            }
                        ],
                    }
                ],
                # 审批放行后模型继续输出总结
                [
                    {"type": "delta", "text": "已按您的确认将系统切换至闭环模式。"},
                    {"type": "turn_end", "content": "已按您的确认将系统切换至闭环模式。", "tool_calls": []},
                ],
            ]
        )
        self.harness.llm_client = fake_llm
        _http_json(
            f"{self.base_url}/api/ai/config",
            method="POST",
            body={"api_key": "sk-mock-key-123456", "model": "deepseek-chat"},
        )

        evs = _post_sse(
            f"{self.base_url}/api/ai/chat",
            {"session_id": "ds_hr", "message": "请切换到闭环模式", "page": "agc-control", "lang": "zh-CN"},
        )
        # 1. 绝未直接切闭环，且必须发出 approval_required 事件
        self.assertEqual(self.service.loop_mode, "open")
        ap_events = [e for e in evs if e["type"] == "approval_required"]
        self.assertEqual(len(ap_events), 1)
        aid = ap_events[0]["approval_id"]
        self.assertEqual(ap_events[0]["tool"], "agc_ctrl_set_mode_and_auto")
        self.assertNotIn("confirm", ap_events[0]["arguments"])

        # 2. 人工点击确认批准 -> 真正切入闭环 + 发出 ui_refresh + 续跑总结
        evs_ok = _post_sse(
            f"{self.base_url}/api/ai/approve",
            {"approval_id": aid, "approved": True},
        )
        self.assertEqual(self.service.loop_mode, "closed")
        self.assertTrue(any(e["type"] == "ui_refresh" for e in evs_ok))
        self.assertTrue(any(e["type"] == "delta" and "闭环模式" in e["text"] for e in evs_ok))

        # 3. 测试人工拒绝分支：人工下发指令被拒绝后零指令发出
        self.harness.llm_client = _FakeDeepSeekClient(
            script=[
                [
                    {
                        "type": "turn_end",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_man_1",
                                "type": "function",
                                "function": {
                                    "name": "agc_cmd_execute_manual",
                                    "arguments": json.dumps(
                                        {
                                            "dev_type": "ACGenerator",
                                            "dev_name": "交流风电-1",
                                            "set_type": "p_set",
                                            "value": 35.0,
                                        }
                                    ),
                                },
                            }
                        ],
                    }
                ]
            ]
        )
        before_sent = len(self.sent_commands)
        evs_man = _post_sse(
            f"{self.base_url}/api/ai/chat",
            {"session_id": "ds_hr2", "message": "人工下发风电35kW", "page": "commands", "lang": "zh-CN"},
        )
        aid2 = [e for e in evs_man if e["type"] == "approval_required"][0]["approval_id"]
        evs_rej = _post_sse(f"{self.base_url}/api/ai/approve", {"approval_id": aid2, "approved": False})
        self.assertEqual(len(self.sent_commands), before_sent)
        self.assertTrue(any(e["type"] == "delta" and "取消" in e["text"] for e in evs_rej))

        # 4. 清空会话
        rst = _http_json(f"{self.base_url}/api/ai/sessions/reset", method="POST", body={"session_id": "ds_hr"})
        self.assertTrue(rst["ok"])


if __name__ == "__main__":
    unittest.main()
