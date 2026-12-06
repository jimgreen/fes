"""scdfe_s / scdfe_t 多客户端并发、最大连接数上限与 IP 白名单安全专项测试。"""
from __future__ import annotations

from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from client.iec104 import IEC104Master
from client.modbus_tcp import ModbusTcpMaster
from core.connection_history import read_history
from core.connection_policy import ConnectionGuard, normalize_peer_ip, parse_ip_whitelist, parse_max_connections
from core.connection_trace import configure_history
from scdfe_c.web.service import ScadaStore
from scdfe_s.web.iec104_service import IEC104Service
from scdfe_s.web.protocol_service import ModbusTcpServerService
from scdfe_t.trans import TransRuntime
from server.iec104_server import IEC104Server
from server.modbus_server import ModbusTcpServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until(predicate, timeout: float = 8.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError("等待条件超时")


class ConnectionPolicyUnitTests(unittest.TestCase):
    def test_whitelist_and_max_connections_parsing(self):
        self.assertEqual(parse_max_connections(0), 0)
        self.assertEqual(parse_max_connections("25"), 25)
        with self.assertRaises(ValueError):
            parse_max_connections(-1)
        with self.assertRaises(ValueError):
            parse_max_connections(99999)

        text, nets = parse_ip_whitelist("127.0.0.1, 10.0.0.0/24; ::1\n127.0.0.1")
        self.assertEqual(text, "127.0.0.1, 10.0.0.0/24, ::1")
        self.assertEqual(len(nets), 3)
        self.assertEqual(normalize_peer_ip(("::ffff:127.0.0.1", 51000)), "127.0.0.1")
        with self.assertRaises(ValueError):
            parse_ip_whitelist("not-an-ip")

    def test_guard_evaluation_and_hot_update(self):
        guard = ConnectionGuard(max_connections=2, ip_whitelist="127.0.0.1, 192.168.10.0/24")
        self.assertEqual(guard.evaluate(("127.0.0.1", 1001), 0)[0], True)
        self.assertEqual(guard.evaluate(("::ffff:192.168.10.55", 1002), 1)[0], True)
        ok, reason, _ = guard.evaluate(("10.1.1.1", 1003), 1)
        self.assertFalse(ok)
        self.assertEqual(reason, "ip_not_allowed")
        ok, reason, _ = guard.evaluate(("127.0.0.1", 1004), 2)
        self.assertFalse(ok)
        self.assertEqual(reason, "max_connections_reached")
        snap = guard.snapshot()
        self.assertEqual(snap["rejected_total"], 2)
        self.assertEqual(snap["rejected_ip"], 1)
        self.assertEqual(snap["rejected_limit"], 1)

        # 热更新放宽策略后统计保留且新规则生效
        guard.update(max_connections=5, ip_whitelist="")
        self.assertTrue(guard.evaluate(("10.1.1.1", 1005), 3)[0])
        self.assertEqual(guard.snapshot()["rejected_total"], 2)


class ProtocolServerSecurityTests(unittest.TestCase):
    def test_iec104_multi_client_limit_whitelist_and_rejected_history(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "scada.db"
        port = _free_port()

        server = IEC104Server(
            ip="127.0.0.1", port=port, common_address=1, tick_rate_ms=50,
            max_connections=2, ip_whitelist="127.0.0.1",
        )
        server.add_point("yc", 1, data_type=13, value=42.0)
        configure_history(server, db, "s", protocol="IEC104", channel_id=1, rtu_id=1)
        server.start()
        self.addCleanup(server.stop)

        c1 = IEC104Master("127.0.0.1", port, common_address=1)
        c1.add_point("yc", 1, data_type=13)
        c2 = IEC104Master("127.0.0.1", port, common_address=1)
        c2.add_point("yc", 1, data_type=13)
        self.addCleanup(c1.close)
        self.addCleanup(c2.close)

        # 两个合法客户端同时并发接入，均能通过总召读取到同一服务端数据
        c1.connect()
        c2.connect()
        _wait_until(lambda: server.open_connection_count == 2)
        _wait_until(lambda: server.active_connection_count == 2)
        self.assertTrue(c1.general_interrogation())
        self.assertTrue(c2.general_interrogation())
        _wait_until(lambda: abs(float(c1.value("yc", 1).value) - 42.0) < 0.01)
        _wait_until(lambda: abs(float(c2.value("yc", 1).value) - 42.0) < 0.01)

        # 第 3 个客户端超出 max_connections=2，立即被拒绝并写入 rejected 历史
        raw_sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(raw_sock.close)
        _wait_until(lambda: server.connection_policy_snapshot()["rejected_limit"] >= 1)
        raw_sock.close()

        # 热更新白名单为不包含 127.0.0.1 的网段：已有 2 个连接不受影响，新连接被白名单拒绝
        server.update_access_policy(max_connections=5, ip_whitelist="10.20.30.0/24")
        self.assertEqual(server.open_connection_count, 2)
        raw_sock2 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(raw_sock2.close)
        _wait_until(lambda: server.connection_policy_snapshot()["rejected_ip"] >= 1)
        raw_sock2.close()

        # 确认 connection_history 可按 state='rejected' 查询出拒绝记录
        def _rejected_count():
            res = read_history(db, "s", query={"state": "rejected"})
            return res["total"] if res else 0
        _wait_until(lambda: _rejected_count() >= 2)
        rejected = read_history(db, "s", query={"state": "rejected"})
        self.assertGreaterEqual(rejected["total"], 2)
        self.assertTrue(all(item["state"] == "rejected" for item in rejected["items"]))

    def test_modbus_tcp_multi_client_limit_whitelist_and_hot_update(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "scada.db"
        port = _free_port()

        server = ModbusTcpServer(
            host="127.0.0.1", port=port, unit_id=1,
            max_connections=2, ip_whitelist="127.0.0.0/8",
        )
        server.update_point("yc", 1, 77)
        configure_history(server, db, "s", protocol="Modbus-TCP", channel_id=2, rtu_id=2)
        server.start()
        self.addCleanup(server.close)

        m1 = ModbusTcpMaster("127.0.0.1", port, unit_id=1, timeout=2.0)
        m2 = ModbusTcpMaster("127.0.0.1", port, unit_id=1, timeout=2.0)
        self.addCleanup(m1.close)
        self.addCleanup(m2.close)

        m1.connect()
        m2.connect()
        self.assertEqual(m1.read_holding_registers(0, 1)[0], 77)
        self.assertEqual(m2.read_holding_registers(0, 1)[0], 77)
        _wait_until(lambda: server.open_connection_count == 2)

        # 第 3 条 TCP 连接超上限被拒
        s3 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(s3.close)
        _wait_until(lambda: server.connection_policy_snapshot()["rejected_limit"] >= 1)
        s3.close()

        # 热更新白名单拒绝 127.0.0.1，既有 m1/m2 保持连通，新连接被拒
        server.update_access_policy(max_connections=5, ip_whitelist="192.0.2.0/24")
        self.assertEqual(m1.read_holding_registers(0, 1)[0], 77)
        s4 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(s4.close)
        _wait_until(lambda: server.connection_policy_snapshot()["rejected_ip"] >= 1)
        s4.close()

        _wait_until(lambda: read_history(db, "s", query={"state": "rejected"})["total"] >= 2)

    def test_scdfe_t_hot_updates_access_policy_without_dropping_clients(self):
        """scdfe_t 修改 max_connections / ip_whitelist 时热更新，不重启监听也不踢掉既有客户端。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "scada.db"
        store = ScadaStore(db)
        self.addCleanup(store.close)
        port = _free_port()

        store.create_row("fes_channel_iec104_define", {"id": 1, "channel_id": 1, "name": "src", "remote_host": "127.0.0.1", "remote_port": 2404})
        store.create_row("fes_rtu_define", {"rtu_id": 1, "channel_id": 1, "channel_type": "iec104", "name": "SRC"})
        store.create_row("fes_yc_define", {"rtu_id": 1, "pnt_no": 1, "name": "YC1", "value": 88.0})
        store.create_row("fes_scdfe_t_define", {
            "channel_id": 1, "name": "转发104", "protocol": "iec104",
            "bind_host": "127.0.0.1", "bind_port": port, "common_address": 1,
            "scan_interval_ms": 100, "max_connections": 2, "ip_whitelist": "127.0.0.1",
        })
        store.create_row("fes_scdfe_t_point_define", {
            "channel_id": 1, "pnt_no": 1, "kind": "yc",
            "source_rtu_id": 1, "source_pnt_no": 1, "enabled": 1, "io_address": 0x4001, "type_id": 13,
        })

        stop = threading.Event()
        runtime = TransRuntime(db, channel_id=1, log_dir=Path(tmp.name) / "logs", stop_event=stop)
        runtime.definition_check_interval = 0.15
        thread = threading.Thread(target=runtime.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(timeout=8)))

        _wait_until(lambda: runtime.server is not None and getattr(runtime.server, "running", False))
        original_server = runtime.server

        client = IEC104Master("127.0.0.1", port, common_address=1)
        client.add_point("yc", 1, data_type=13)
        self.addCleanup(client.close)
        client.connect()
        _wait_until(lambda: runtime.server.open_connection_count == 1)

        # 修改 max_connections=1 与 ip_whitelist="198.51.100.0/24"，触发热更新（同一 server 实例不断线）
        store.update_row("fes_scdfe_t_define", [1], {"max_connections": 1, "ip_whitelist": "198.51.100.0/24"})
        _wait_until(lambda: runtime.server.connection_policy_snapshot()["ip_whitelist"] == "198.51.100.0/24")
        self.assertIs(runtime.server, original_server)
        self.assertEqual(runtime.server.open_connection_count, 1)

        # 新连接应被拒绝并反映在 _runtime_diagnostic() 中
        bad = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(bad.close)
        _wait_until(lambda: runtime._runtime_diagnostic().get("rejected_connections", 0) >= 1)
        bad.close()

    def test_scdfe_s_services_hot_update_access_policy(self):
        """scdfe_s IEC104Service 与 ModbusTcpServerService 支持运行期热更新安全策略。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "scada.db"
        store = ScadaStore(db)
        self.addCleanup(store.close)
        p_iec = _free_port()
        p_mb = _free_port()

        store.create_row("fes_channel_iec104_define", {"id": 1, "channel_id": 1, "name": "s104", "remote_host": "127.0.0.1", "remote_port": p_iec})
        store.create_row("fes_rtu_define", {"rtu_id": 1, "channel_id": 1, "channel_type": "iec104", "name": "S104"})
        store.create_row("fes_yc_define", {"rtu_id": 1, "pnt_no": 1, "name": "YC1", "value": 12.0})

        iec_svc = IEC104Service(store, config_path=Path(tmp.name) / "iec.json")
        self.addCleanup(iec_svc.close)
        iec_svc.configure({"bind_ip": "127.0.0.1", "port": p_iec, "rtu_id": 1, "max_connections": 3, "ip_whitelist": "127.0.0.1"})
        iec_svc.start()
        srv_ref = iec_svc._server
        iec_svc.configure({"max_connections": 2, "ip_whitelist": "127.0.0.0/8"})
        self.assertIs(iec_svc._server, srv_ref)
        st = iec_svc.status()
        self.assertEqual(st["max_connections"], 2)
        self.assertEqual(st["ip_whitelist"], "127.0.0.0/8")

        mb_svc = ModbusTcpServerService(store, config_path=Path(tmp.name) / "mb.json")
        self.addCleanup(mb_svc.close)
        mb_svc.configure({"bind_ip": "127.0.0.1", "listen_port": p_mb, "max_connections": 4, "ip_whitelist": "127.0.0.1"})
        mb_svc.start()
        mb_ref = mb_svc._engine
        mb_svc.configure({"max_connections": 1, "ip_whitelist": "10.0.0.0/8"})
        self.assertIs(mb_svc._engine, mb_ref)
        mst = mb_svc.status()
        self.assertEqual(mst["max_connections"], 1)
        self.assertEqual(mst["ip_whitelist"], "10.0.0.0/8")


if __name__ == "__main__":
    unittest.main()
