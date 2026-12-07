"""AGC SQLite WAL/忙等待/批量指令重试与旧版前端勾选契约回归测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agc_datasources
from agc_datasources import QinlingDataAdapter, ScadaControlPoint, _sqlite_rw_connect
from agc_schema import open_database, open_realtime_database


class AgcConcurrencyAndSelectionTests(unittest.TestCase):
    def test_open_database_and_realtime_enable_wal_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, conn_legacy = open_database(root / "agc_legacy.db")
            try:
                mode = str(conn_legacy.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                timeout_ms = int(conn_legacy.execute("PRAGMA busy_timeout").fetchone()[0])
                self.assertEqual(mode, "wal")
                self.assertEqual(timeout_ms, 30000)
            finally:
                conn_legacy.close()

            _, conn_rt = open_realtime_database(root / "agc_rt.db")
            try:
                mode = str(conn_rt.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                timeout_ms = int(conn_rt.execute("PRAGMA busy_timeout").fetchone()[0])
                self.assertEqual(mode, "wal")
                self.assertEqual(timeout_ms, 30000)
            finally:
                conn_rt.close()

    def test_sqlite_rw_connect_default_busy_timeout_10s(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "scdfe_d.db"
            conn = _sqlite_rw_connect(db)
            try:
                self.assertEqual(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 10000)
            finally:
                conn.close()

    def test_write_scdfe_d_commands_batch_retries_on_transient_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scada_db = root / "scdfe_d.db"
            conn = sqlite3.connect(str(scada_db))
            try:
                conn.execute(
                    """
                    CREATE TABLE WT (
                        idx INTEGER PRIMARY KEY,
                        name TEXT,
                        p_ctrl REAL,
                        p_ctrl_cmd_time INTEGER,
                        p_ctrl_cmd_rtu INTEGER,
                        p_ctrl_cmd_pnt INTEGER,
                        p_ctrl_cmd_notuse INTEGER,
                        p_ctrl_cmd_status INTEGER,
                        p_ctrl_cmd_ack_time INTEGER
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO WT VALUES (1, '风机01', 0.0, 1000, 2, 11, 0, 0, NULL)"
                )
                conn.commit()
            finally:
                conn.close()

            adapter = QinlingDataAdapter.__new__(QinlingDataAdapter)
            adapter.scada_db = scada_db
            adapter._custom_sender = None
            pt = ScadaControlPoint(
                kind="yt",
                rtu_id=2,
                pnt_no=11,
                model_table="WT",
                model_idx=1,
                device_name="风机01",
                dev_type="WT",
                metric="p_ctrl",
                name="风机01有功设定",
                scdfe_table="WT",
                scdfe_col="p_ctrl",
                scdfe_idx=1,
            )
            adapter.resolve_control_point = mock.MagicMock(return_value=pt)

            attempts = {"count": 0}
            real_rw_connect = agc_datasources._sqlite_rw_connect

            def flaky_rw_connect(path: Path, timeout: float = 10.0):
                attempts["count"] += 1
                if attempts["count"] <= 2:
                    raise sqlite3.OperationalError("database is locked")
                self.assertGreaterEqual(timeout, 10.0)
                return real_rw_connect(path, timeout=timeout)

            with mock.patch.object(
                agc_datasources, "_sqlite_rw_connect", side_effect=flaky_rw_connect
            ), mock.patch("agc_datasources.time.sleep", return_value=None) as sleep_mock:
                res = adapter.write_scdfe_d_commands_batch([("WT", "风机01", "P_CTRL", 42.5)])

            self.assertEqual(len(res), 1)
            ok, status, _msg, _pt, cmd_time = res[0]
            self.assertTrue(ok)
            self.assertEqual(status, "pending")
            self.assertIsNotNone(cmd_time)
            self.assertEqual(attempts["count"], 3)
            self.assertEqual(sleep_mock.call_count, 2)

            check_conn = sqlite3.connect(str(scada_db))
            try:
                val, st = check_conn.execute(
                    "SELECT p_ctrl, p_ctrl_cmd_status FROM WT WHERE idx = 1"
                ).fetchone()
                self.assertAlmostEqual(val, 42.5)
                self.assertEqual(st, 1)
            finally:
                check_conn.close()

    def test_legacy_frontend_prunes_and_clears_selection_on_filter_search_page(self):
        app_js = (Path(__file__).resolve().parents[1] / "web" / "public" / "app.js").read_text(
            encoding="utf-8"
        )
        render_idx = app_js.index("function renderDevices(devices)")
        render_block = app_js[render_idx : render_idx + 1200]
        self.assertIn("const visibleKeys = new Set(visible.map(", render_block)
        self.assertIn("if (!visibleKeys.has(key)) state.selectedDevices.delete(key);", render_block)

        pager_idx = app_js.index('renderPager("#devicePager"')
        pager_line = app_js[pager_idx : pager_idx + 160]
        self.assertIn("state.selectedDevices.clear();", pager_line)

        bind_idx = app_js.index('if (pageName === "monitor")')
        bind_block = app_js[bind_idx : bind_idx + 800]
        self.assertGreaterEqual(bind_block.count("state.selectedDevices.clear();"), 2)


if __name__ == "__main__":
    unittest.main()
