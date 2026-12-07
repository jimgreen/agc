"""AGC 按天运行日志文件、90 天清理与检索回归测试。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from runtime_log import DailyRuntimeLogger, render_runtime_log_viewer_html


class AgcRuntimeLogTests(unittest.TestCase):
    def test_daily_log_and_90d_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            rlog = DailyRuntimeLogger(log_dir, module="agc", env_prefix="AGC")
            self.assertEqual(rlog.get_retention_days(), 90)

            rlog.log("ERROR", "optimizer", "opt_failed", "优化岛求解失败")
            rlog.log("WARNING", "telemetry", "scada_read_error", "实时库读取异常")
            old_day = (datetime.now() - timedelta(days=91)).strftime("%Y%m%d")
            old_file = log_dir / f"agc-runtime-{old_day}.log"
            old_file.write_text("2025-01-01 00:00:00.000 [ERROR] [optimizer] [old] expired\n", encoding="utf-8")

            res = rlog.read_logs(log_type="optimizer", keyword="求解失败")
            self.assertEqual(res["matched_lines"], 1)
            self.assertEqual(res["items"][0]["level"], "ERROR")

            cleaned = rlog.cleanup_expired(force=True)
            self.assertEqual(cleaned["removed_files"], 1)
            self.assertFalse(old_file.exists())

            html_doc = render_runtime_log_viewer_html(module_title="AGC 运行日志", api_prefix="/api/runtime-file-logs")
            self.assertIn("/api/runtime-file-logs", html_doc)


if __name__ == "__main__":
    unittest.main()
