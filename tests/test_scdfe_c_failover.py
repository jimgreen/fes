"""scdfe_c 单通道主备双 IP 自动切换、人工切换与旧库无损升级专项测试。"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest

from core.channel_failover import read_failover_states
from core.database_validation import COMPAT_APPEND_COLUMNS
from scdfe_c import ChannelSpec, ChannelWorker
from scdfe_c.web.server import ScadaHTTPServer
from scdfe_c.web.service import ApiError, ScadaStore
from server.iec104_server import IEC104Server
from server.modbus_server import ModbusTcpServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until(predicate, timeout: float = 12.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError("等待条件超时")


class ScdfeCFailoverTests(unittest.TestCase):
    def _make_store(self) -> tuple[Path, ScadaStore]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "scada.db"
        store = ScadaStore(db)
        self.addCleanup(store.close)
        return Path(tmp.name), store

    def test_legacy_database_auto_migrates_compat_columns_without_data_loss(self):
        """模拟缺少双 IP / 安全策略新列的旧库，验证 ScadaStore 幂等无损补列升级。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "legacy.db"
        store = ScadaStore(db)
        store.create_row("fes_channel_iec104_define", {
            "id": 10, "channel_id": 10, "name": "旧104通道", "remote_host": "127.0.0.1", "remote_port": 2404,
        })
        store.create_row("fes_rtu_define", {
            "rtu_id": 10, "channel_id": 10, "channel_type": "iec104", "name": "旧RTU",
        })
        store.close()

        # 构造模拟旧库：先移除触发器，再用 ALTER TABLE DROP COLUMN 移除新增 5 列（完整保留主键），并写入旧指纹。
        con = sqlite3.connect(db)
        try:
            for op in ("ins", "del", "upd"):
                con.execute(f"DROP TRIGGER IF EXISTS _scada_defver_fes_channel_iec104_define_{op}")
            for col in COMPAT_APPEND_COLUMNS["fes_channel_iec104_define"]:
                con.execute(f'ALTER TABLE fes_channel_iec104_define DROP COLUMN "{col}"')
            con.execute("DROP TABLE IF EXISTS _scada_channel_failover")
            con.execute(
                "UPDATE _scada_schema SET fingerprint='legacy-old-fingerprint' "
                "WHERE table_name='fes_channel_iec104_define'"
            )
            con.commit()
        finally:
            con.close()

        # 重新打开旧库应自动补齐新列、刷新指纹并保留原有业务数据。
        migrated = ScadaStore(db)
        self.addCleanup(migrated.close)
        row = migrated.get_row("fes_channel_iec104_define", [10])
        self.assertEqual(row["remote_host"], "127.0.0.1")
        self.assertEqual(row["backup_host"], "")
        self.assertEqual(row["backup_port"], 0)
        self.assertEqual(row["failover_threshold"], 2)
        self.assertEqual(row["max_connections"], 0)
        self.assertEqual(row["ip_whitelist"], "")

    def test_validation_rejects_invalid_backup_and_security_fields(self):
        _, store = self._make_store()
        with self.assertRaises(ApiError):
            store.create_row("fes_channel_iec104_define", {
                "id": 1, "channel_id": 1, "name": "bad-host", "remote_host": "127.0.0.1", "remote_port": 2404,
                "backup_host": "bad host with spaces",
            })
        with self.assertRaises(ApiError):
            store.create_row("fes_channel_iec104_define", {
                "id": 2, "channel_id": 2, "name": "bad-port", "remote_host": "127.0.0.1", "remote_port": 2404,
                "backup_host": "127.0.0.1", "backup_port": 70000,
            })
        with self.assertRaises(ApiError):
            store.create_row("fes_channel_iec104_define", {
                "id": 3, "channel_id": 3, "name": "bad-th", "remote_host": "127.0.0.1", "remote_port": 2404,
                "failover_threshold": 0,
            })
        with self.assertRaises(ApiError):
            store.create_row("fes_scdfe_t_define", {
                "channel_id": 1, "name": "bad-wl", "protocol": "iec104",
                "ip_whitelist": "999.999.999.999",
            })

    def test_iec104_auto_failover_primary_to_backup_and_back(self):
        """主 IP 中断后自动切至备 IP；备 IP 中断且主 IP 恢复后自动切回主 IP。"""
        root, store = self._make_store()
        p_port = _free_port()
        b_port = _free_port()

        primary = IEC104Server(ip="127.0.0.1", port=p_port, common_address=1, tick_rate_ms=50)
        primary.add_point("yc", 1, data_type=13, value=11.5)
        primary.start()
        self.addCleanup(primary.stop)

        backup = IEC104Server(ip="127.0.0.1", port=b_port, common_address=1, tick_rate_ms=50)
        backup.add_point("yc", 1, data_type=13, value=22.5)
        backup.start()
        self.addCleanup(backup.stop)

        store.create_row("fes_channel_iec104_define", {
            "id": 1, "channel_id": 1, "name": "双IP104",
            "remote_host": "127.0.0.1", "remote_port": p_port,
            "backup_host": "127.0.0.1", "backup_port": b_port,
            "failover_threshold": 1,
            "rtu_addr": 1,
        })
        store.create_row("fes_rtu_define", {
            "rtu_id": 1, "channel_id": 1, "channel_type": "iec104", "name": "RTU1", "process_enable": 1,
        })
        store.create_row("fes_yc_define", {"rtu_id": 1, "pnt_no": 1, "name": "YC1"})

        stop = threading.Event()
        spec = ChannelSpec(rtu_id=1, channel_id=1, channel_type="iec104", name="RTU1", process_enable=1)
        worker = ChannelWorker(store, spec, log_dir=root / "logs", poll_interval=0.1, retry_interval=0.2, stop_event=stop)
        thread = threading.Thread(target=worker.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(timeout=8)))

        # 1) 初始连主 IP，采集到 11.5
        _wait_until(lambda: abs(float(store.get_row("fes_yc_define", [1, 1])["value"] or 0) - 11.5) < 0.01)
        with store.connection() as con:
            st = read_failover_states(con, [1]).get(1)
        self.assertIsNotNone(st)
        self.assertEqual(st["active_role"], "primary")
        self.assertEqual(st["active_port"], p_port)

        # 2) 停止主 IP，触发自动切换至备 IP，采集到 22.5
        primary.stop()
        _wait_until(lambda: abs(float(store.get_row("fes_yc_define", [1, 1])["value"] or 0) - 22.5) < 0.01, timeout=15.0)
        with store.connection() as con:
            st = read_failover_states(con, [1]).get(1)
        self.assertEqual(st["active_role"], "backup")
        self.assertEqual(st["active_port"], b_port)
        self.assertGreaterEqual(st["switch_count"], 1)

        # 3) 恢复主 IP（新值 33.5），断开备 IP，验证自动回切至主 IP
        primary2 = IEC104Server(ip="127.0.0.1", port=p_port, common_address=1, tick_rate_ms=50)
        primary2.add_point("yc", 1, data_type=13, value=33.5)
        primary2.start()
        self.addCleanup(primary2.stop)
        backup.stop()
        _wait_until(lambda: abs(float(store.get_row("fes_yc_define", [1, 1])["value"] or 0) - 33.5) < 0.01, timeout=15.0)
        with store.connection() as con:
            st = read_failover_states(con, [1]).get(1)
        self.assertEqual(st["active_role"], "primary")
        self.assertGreaterEqual(st["switch_count"], 2)

    def test_modbus_tcp_manual_switch_web_api_and_command_follow(self):
        """Modbus-TCP 单通道双 IP 通过 Web API 人工切换，并验证下行遥控自动跟随活动 IP。"""
        root, store = self._make_store()
        p_port = _free_port()
        b_port = _free_port()

        primary = ModbusTcpServer(
            host="127.0.0.1", port=p_port, unit_id=1,
            points=[{"kind": "yc", "pnt_no": 1, "value": 101}, {"kind": "yk", "pnt_no": 1, "value": False}],
        )
        primary.update_point("yc", 1, 101)
        primary.start()
        self.addCleanup(primary.close)

        backup = ModbusTcpServer(
            host="127.0.0.1", port=b_port, unit_id=1,
            points=[{"kind": "yc", "pnt_no": 1, "value": 202}, {"kind": "yk", "pnt_no": 1, "value": False}],
        )
        backup.update_point("yc", 1, 202)
        backup.start()
        self.addCleanup(backup.close)

        store.create_row("fes_channel_modbus_tcp_define", {
            "channel_id": 2, "name": "双IPModbus",
            "remote_host": "127.0.0.1", "remote_port": p_port,
            "backup_host": "127.0.0.1", "backup_port": b_port,
            "failover_threshold": 2,
            "unit_id": 1,
        })
        store.create_row("fes_rtu_define", {
            "rtu_id": 2, "channel_id": 2, "channel_type": "modbus-tcp", "name": "RTU2", "process_enable": 1,
        })
        store.create_row("fes_yc_define", {"rtu_id": 2, "pnt_no": 1, "name": "YC1"})
        store.create_row("fes_yk_define", {"rtu_id": 2, "pnt_no": 1, "name": "YK1"})
        store.create_row("fes_channel_modbus_define_call", {
            "id": 1, "channel_id": 2, "call_seq": 1, "irtuaddr": 1,
            "iplace": 0, "inum": 1, "icode": 3,
        })
        store.create_row("fes_channel_modbus_define_data", {
            "id": 1, "channel_id": 2, "call_seq": 1, "cnt": 1,
            "if_yx": 0, "trans_type": 2, "reg_addr": 0, "offset_bit": 0, "all_bit": 16,
        })
        store.create_row("fes_channel_modbus_define_ytyk", {
            "id": 1, "channel_id": 2, "irtuaddr": 1, "ifyk": 1, "cnt": 1,
            "reg_addr": 0, "icode": 5, "ytyk_type": 1,
        })
        # 单 IP 通道（无 backup_host），用于验证兼容拒绝切换
        store.create_row("fes_channel_modbus_tcp_define", {
            "channel_id": 3, "name": "单IPModbus", "remote_host": "127.0.0.1", "remote_port": p_port,
        })
        store.create_row("fes_rtu_define", {
            "rtu_id": 3, "channel_id": 3, "channel_type": "modbus-tcp", "name": "RTU3", "process_enable": 0,
        })

        httpd = ScadaHTTPServer(("127.0.0.1", 0), db_path=store.db_path)
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), server_thread.join(timeout=5)))
        http_port = httpd.server_address[1]

        def req(method: str, path: str, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", http_port, timeout=5)
            try:
                payload = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if payload is not None else {}
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        # 未配备 IP 的通道应返回 400
        code, data = req("POST", "/api/scdfe_c/rtus/3/switch-endpoint", {"target": "backup"})
        self.assertEqual(code, 400)
        self.assertIn("backup_host", data["error"]["message"])

        stop = threading.Event()
        spec = ChannelSpec(rtu_id=2, channel_id=2, channel_type="modbus-tcp", name="RTU2", process_enable=1)
        worker = ChannelWorker(store, spec, log_dir=root / "logs", poll_interval=0.1, retry_interval=0.2, stop_event=stop)
        thread = threading.Thread(target=worker.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(timeout=8)))

        # 初始采集主 IP = 101
        _wait_until(lambda: int(round(float(store.get_row("fes_yc_define", [2, 1])["value"] or 0))) == 101)

        # 通过 Web API 人工切至备 IP
        code, body = req("POST", "/api/scdfe_c/rtus/2/switch-endpoint", {"target": "backup", "reason": "运维巡检"})
        self.assertEqual(code, 200)
        self.assertTrue(body["failover"]["enabled"])

        # 等待采集值变为备 IP = 202
        _wait_until(lambda: int(round(float(store.get_row("fes_yc_define", [2, 1])["value"] or 0))) == 202, timeout=10.0)

        # 验证 GET /api/scdfe_c/status 暴露正确 failover 摘要
        code, status_data = req("GET", "/api/scdfe_c/status")
        self.assertEqual(code, 200)
        rtu2 = next(r for r in status_data["rtus"] if r["rtu_id"] == 2)
        self.assertEqual(rtu2["failover"]["active_role"], "backup")
        self.assertEqual(rtu2["failover"]["active_endpoint"], f"127.0.0.1:{b_port}")

        # 下发遥控指令，确认写到备 IP 而非主 IP
        store.update_row("fes_yk_define", [2, 1], {"value": 1, "cmd_time": int(time.time() * 1000)})
        _wait_until(
            lambda: any(r["kind"] == "yk" and r["pnt_no"] == 1 and bool(r["value"]) for r in backup.snapshot()),
            timeout=8.0,
        )

        # 切回主 IP，验证恢复采集 101
        code, _ = req("POST", "/api/scdfe_c/rtus/2/switch-endpoint", {"target": "primary"})
        self.assertEqual(code, 200)
        _wait_until(lambda: int(round(float(store.get_row("fes_yc_define", [2, 1])["value"] or 0))) == 101, timeout=10.0)


if __name__ == "__main__":
    unittest.main()
