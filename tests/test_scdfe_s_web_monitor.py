from pathlib import Path
import http.client
import json
import tempfile
import threading
import unittest

from scdfe_s.web.server import _rtu_point_counts, make_server


class ScdfeSWebMonitorTests(unittest.TestCase):
    def test_selected_rtu_controls_only_its_service(self):
        from unittest.mock import Mock, patch
        for rid in (1,2):
            self.store.create_row('fes_rtu_define',dict(rtu_id=rid,channel_id=rid,channel_type='modbus-tcp'))
        first,second=Mock(),Mock()
        for action in ('start','stop','poll'):
            getattr(second,action).return_value={'rtu_id':2}
        self.httpd._channel_service_cache.update({'modbus-tcp-rtu-1':first,'modbus-tcp-rtu-2':second})
        with patch.object(self.httpd.modbus_tcp_service,'start') as default_start:
            for action in ('start','stop','poll'):
                status,body=self.request('POST',f'/api/rtus/2/service/{action}',{})
                self.assertEqual(status,200,body)
                self.assertEqual(body['item']['rtu_id'],2)
                getattr(second,action).assert_called_once_with()
                getattr(first,action).assert_not_called()
            default_start.assert_not_called()
        self.assertEqual(self.request('GET','/api/rtus/2/service/start')[0],405)
        self.assertEqual(self.request('POST','/api/rtus/999/service/start',{})[0],404)
        self.assertEqual(self.request('POST','/api/rtus/2/service/start',{'rtu_id':1})[0],400)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scada.db"
        self.httpd = make_server("127.0.0.1", 0, db_path=self.db)
        self.store = self.httpd.store
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.thread.join(3)
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        raw = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if raw is not None else {}
        conn.request(method, path, raw, headers)
        response = conn.getresponse()
        payload = response.read()
        content_type = response.getheader("Content-Type", "")
        conn.close()
        if "json" in content_type:
            return response.status, json.loads(payload.decode())
        return response.status, payload.decode()

    def test_independent_monitor_pages_and_apis(self):
        for path in ("/processes", "/communication", "/logs", "/channels", "/processes.html"):
            status, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)
        for path in ("/api/monitor/processes", "/api/monitor/communications", "/api/monitor/logs"):
            status, payload = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("items", payload)

    def test_point_counts_are_aggregated_across_all_rtu_tables(self):
        for rtu_id in (1, 2):
            self.store.create_row("fes_rtu_define", {
                "rtu_id": rtu_id, "channel_id": 100 + rtu_id,
                "channel_type": "iec104", "name": f"RTU-{rtu_id}",
                "process_enable": 0,
            })
        for table, rtu_id, point_no in (
            ("fes_yc_define", 1, 1),
            ("fes_yx_define", 1, 2),
            ("fes_yk_define", 1, 3),
            ("fes_yt_define", 2, 1),
        ):
            self.store.create_row(table, {
                "rtu_id": rtu_id, "pnt_no": point_no,
                "name": f"{table}-{point_no}", "value": 0,
            })
        self.assertEqual(_rtu_point_counts(self.store), {1: 3, 2: 1})

    def test_communication_monitor_can_scope_to_one_rtu(self):
        for rtu_id in (1, 2):
            self.store.create_row("fes_rtu_define", {
                "rtu_id": rtu_id, "channel_id": 100 + rtu_id,
                "channel_type": "iec104", "name": f"RTU-{rtu_id}",
                "process_enable": 0,
            })
        status, payload = self.request(
            "GET", "/api/monitor/communications?rtu_id=2"
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["rtu_id"], 2)
        self.assertEqual(set(self.httpd._channel_service_cache), {"iec104-rtu-2"})
        selected_service = self.httpd._channel_service_cache["iec104-rtu-2"]
        status, payload = self.request("GET", "/api/monitor/communications")
        self.assertEqual(status, 200)
        self.assertEqual({item["rtu_id"] for item in payload["items"]}, {1, 2})
        self.assertIs(self.httpd._channel_service_cache["iec104-rtu-2"], selected_service)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=99")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"items": [], "total": 0})
        status, _ = self.request(
            "GET", "/api/monitor/communications?rtu_id=invalid"
        )
        self.assertEqual(status, 400)

    def test_scoped_channel_services_keep_protocol_port_and_binding(self):
        for rtu_id, protocol in ((1, "iec104"), (2, "modbus-tcp")):
            self.store.create_row("fes_rtu_define", {
                "rtu_id": rtu_id, "channel_id": 100 + rtu_id,
                "channel_type": protocol, "name": f"RTU-{rtu_id}",
                "process_enable": 0,
            })
        with self.store.connection() as connection:
            connection.execute(
                "INSERT INTO fes_channel_iec104_define(channel_id, remote_port) VALUES(101, 24041)"
            )
        services = self.httpd.channel_services(rtu_id=1)
        self.assertEqual(set(services), {"iec104-rtu-1"})
        self.assertEqual(services["iec104-rtu-1"]._config["port"], 24041)
        self.assertEqual(services["iec104-rtu-1"]._config["rtu_id"], 1)
        other = self.httpd.channel_services(rtu_id=2)
        self.assertEqual(set(other), {"modbus-tcp-rtu-2"})
        self.assertIs(self.httpd.channel_services(rtu_id=1)["iec104-rtu-1"], services["iec104-rtu-1"])
        self.store.update_row("fes_rtu_define", [1], {"channel_type": "can"})
        self.assertEqual(set(self.httpd.channel_services(rtu_id=1)), {"can-rtu-1"})

    def test_channel_and_point_crud_alias(self):
        status, payload = self.request("POST", "/api/channels", {
            "rtu_id": 1, "channel_id": 11, "channel_type": "iec104",
            "name": "测试通道", "process_enable": 0,
        })
        self.assertEqual(status, 201)
        self.assertEqual(payload["item"]["channel_id"], 11)
        status, payload = self.request("POST", "/api/channels/1/points/yc", {
            "pnt_no": 1, "name": "电压", "value": 1.5,
        })
        self.assertEqual(status, 201)
        status, payload = self.request("GET", "/api/channels/1/points/yc")
        self.assertEqual(status, 200)
        self.assertEqual(payload["items"][0]["pnt_no"], 1)
        status, payload = self.request("PATCH", "/api/channels/1/points/yc/1", {
            "name": "电压更新", "value": 2.5,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["item"]["name"], "电压更新")
        status, _ = self.request("DELETE", "/api/channels/1/points/yc/1", {})
        self.assertEqual(status, 200)
        status, _ = self.request("DELETE", "/api/channels/1", {})
        self.assertEqual(status, 200)

    def test_monitor_saves_network_endpoints_for_each_transport(self):
        cases = [
            (1, "iec104", {"bind_ip": "127.0.0.2", "port": 24041},
             {"host": "127.0.0.2", "port": 24041, "role": "listen", "transport": "TCP"}),
            (2, "modbus-tcp", {"mode": "master", "remote_host": "192.0.2.10", "remote_port": 1502},
             {"host": "192.0.2.10", "port": 1502, "role": "remote", "transport": "TCP"}),
            (3, "modbus-tcp", {"mode": "server", "bind_ip": "0.0.0.0", "listen_port": 1503},
             {"host": "0.0.0.0", "port": 1503, "role": "listen", "transport": "TCP"}),
            (4, "opc", {"bind_ip": "::1", "port": 4841},
             {"host": "::1", "port": 4841, "role": "listen", "transport": "TCP"}),
            (5, "bacnet", {"bind_ip": "127.0.0.3", "bind_port": 47809},
             {"host": "127.0.0.3", "port": 47809, "role": "listen", "transport": "UDP"}),
            (6, "modbus-rtu", {}, None),
            (7, "can", {}, None),
        ]
        for rid, protocol, config, expected in cases:
            with self.subTest(protocol=protocol, mode=config.get("mode")):
                self.store.create_row("fes_rtu_define", {
                    "rtu_id": rid, "channel_id": rid + 100, "channel_type": protocol,
                })
                service = self.httpd.channel_services(rtu_id=rid)[f"{protocol}-rtu-{rid}"]
                service._config.update(config)
                status, payload = self.request("GET", f"/api/monitor/communications?rtu_id={rid}")
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["items"][0]["endpoint"], expected)
                with self.store.connection() as con:
                    stored = con.execute(
                        "SELECT diagnostic_json FROM fes_channel_runtime_status "
                        "WHERE service_name='scdfe_s' AND channel_id=?", (rid + 100,),
                    ).fetchone()
                self.assertEqual(json.loads(stored[0])["endpoint"], expected)

    def test_saved_endpoint_survives_service_reload_and_changes_on_refresh(self):
        from scdfe_s.web.iec104_service import IEC104Service
        self.store.create_row("fes_rtu_define", {
            "rtu_id": 1, "channel_id": 101, "channel_type": "iec104",
        })
        service = self.httpd.channel_services(rtu_id=1)["iec104-rtu-1"]
        service.configure({"bind_ip": "127.0.0.2", "port": 24041})
        self.request("GET", "/api/monitor/communications?rtu_id=1")
        service.configure({"bind_ip": "::1", "port": 24042})
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=1")
        expected = {"host": "::1", "port": 24042, "role": "listen", "transport": "TCP"}
        self.assertEqual(status, 200)
        self.assertEqual(payload["items"][0]["endpoint"], expected)
        reloaded = IEC104Service(self.store, config_path=service.config_path)
        try:
            self.assertEqual(reloaded.status()["endpoint"], expected)
        finally:
            reloaded.close()

    def test_generic_yx_patch_only_updates_database(self):
        status, _ = self.request("POST", "/api/channels", {
            "rtu_id": 2, "channel_id": 12, "channel_type": "iec104",
            "name": "IEC104 测试通道", "process_enable": 0,
        })
        self.assertEqual(status, 201)
        status, _ = self.request("POST", "/api/channels/2/points/yx", {
            "pnt_no": 1, "name": "开关量", "value": 0,
        })
        self.assertEqual(status, 201)

        from unittest.mock import Mock

        service = Mock()
        service.running = True
        service.incremental_update.return_value = {"value": 1, "sent": True}
        self.httpd._channel_service_cache["iec104-rtu-2"] = service

        status, payload = self.request("PATCH", "/api/channels/2/points/yx/1", {
            "name": "开关量更新", "value": 1,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["item"]["value"], 1)
        self.assertEqual(payload["item"]["name"], "开关量更新")
        self.assertGreater(payload["item"]["refresh_time"], 0)
        service.incremental_update.assert_not_called()
        stored = self.store.get_row("fes_yx_define", [2, 1])
        self.assertEqual(stored["_version"], payload["item"]["_version"])

    def test_yc_yx_value_or_status_change_stamps_refresh_time(self):
        self.store.create_row("fes_rtu_define", {
            "rtu_id": 10, "channel_id": 10, "channel_type": "custom", "name": "测试 RTU",
        })
        for kind, value in (("yc", 1.5), ("yx", 0)):
            table = f"fes_{kind}_define"
            self.store.create_row(table, {
                "rtu_id": 10, "pnt_no": 1, "name": kind,
                "value": value, "status": 0, "refresh_time": 1,
            })
            before = self.store.get_row(table, [10, 1])

            changed_status = self.store.update_row(table, [10, 1], {"status": 1})
            self.assertGreater(changed_status["refresh_time"], before["refresh_time"], kind)

            unchanged = self.store.update_row(table, [10, 1], {
                "value": value, "status": 1,
            })
            self.assertEqual(unchanged["refresh_time"], changed_status["refresh_time"], kind)

            changed_value = self.store.update_row(table, [10, 1], {
                "value": 2.5 if kind == "yc" else 1,
            })
            self.assertGreater(changed_value["refresh_time"], unchanged["refresh_time"], kind)

    def test_default_bind_ip_is_all_interfaces_and_syncs_from_channel_parameters(self):
        # 1. 默认所有本地服务端绑定 0.0.0.0
        for rid, protocol, expected_port, transport in (
            (21, "iec104", 2404, "TCP"),
            (22, "opc", 4840, "TCP"),
            (23, "bacnet", 47808, "UDP"),
        ):
            self.store.create_row("fes_rtu_define", {
                "rtu_id": rid, "channel_id": rid + 200, "channel_type": protocol,
            })
            status, payload = self.request("GET", f"/api/monitor/communications?rtu_id={rid}")
            self.assertEqual(status, 200, payload)
            self.assertEqual(
                payload["items"][0]["endpoint"],
                {"host": "0.0.0.0", "port": expected_port, "role": "listen", "transport": transport},
            )
        self.assertEqual(self.httpd.modbus_tcp_server_service.config()["bind_ip"], "0.0.0.0")

        # 2. IEC104 通道参数 remote_host/remote_port 修改后立即同步到监控页与有效配置，清空回落 0.0.0.0
        status, _ = self.request("POST", "/api/channels/21/parameters", {
            "rtu_addr": 1, "remote_host": "198.120.0.200", "remote_port": 8404,
        })
        self.assertEqual(status, 201)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=21")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "198.120.0.200", "port": 8404, "role": "listen", "transport": "TCP"},
        )
        status, _ = self.request("PATCH", "/api/channels/21/parameters", {
            "remote_host": None, "remote_port": 8405,
        })
        self.assertEqual(status, 200)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=21")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "0.0.0.0", "port": 8405, "role": "listen", "transport": "TCP"},
        )

        # 3. OPC UA 从 opc_name 解析监听地址与端口，BACnet 从 bind_ip/bind_port 透传，Modbus TCP 服务端从 remote_host/remote_port 映射
        status, _ = self.request("POST", "/api/channels/22/parameters", {
            "opc_name": "opc.tcp://198.120.0.200:4849/custom/opc/",
        })
        self.assertEqual(status, 201)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=22")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "198.120.0.200", "port": 4849, "role": "listen", "transport": "TCP"},
        )
        self.assertEqual(
            self.httpd.channel_services(rtu_id=22)["opc-rtu-22"].config()["endpoint_path"],
            "/custom/opc/",
        )

        status, _ = self.request("POST", "/api/channels/23/parameters", {
            "bind_ip": "198.120.0.200", "bind_port": 47810,
        })
        self.assertEqual(status, 201)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=23")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "198.120.0.200", "port": 47810, "role": "listen", "transport": "UDP"},
        )

        self.store.create_row("fes_rtu_define", {
            "rtu_id": 24, "channel_id": 224, "channel_type": "modbus-tcp",
        })
        status, _ = self.request("POST", "/api/channels/24/parameters", {
            "remote_host": "198.120.0.200", "remote_port": 15020, "unit_id": 2,
        })
        self.assertEqual(status, 201)
        mb_svc = self.httpd.channel_services(rtu_id=24)["modbus-tcp-rtu-24"]
        mb_svc._config["mode"] = "server"
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=24")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "198.120.0.200", "port": 15020, "role": "listen", "transport": "TCP"},
        )

        # 4. 显式 configure() 覆盖优先级高于通道参数表
        iec_svc = self.httpd.channel_services(rtu_id=21)["iec104-rtu-21"]
        iec_svc.configure({"bind_ip": "127.0.0.1", "port": 24049})
        status, _ = self.request("PATCH", "/api/channels/21/parameters", {
            "remote_host": "198.120.0.200", "remote_port": 8406,
        })
        self.assertEqual(status, 200)
        status, payload = self.request("GET", "/api/monitor/communications?rtu_id=21")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["items"][0]["endpoint"],
            {"host": "127.0.0.1", "port": 24049, "role": "listen", "transport": "TCP"},
        )

    def test_iec104_channel_starts_on_0_0_0_0_from_parameters_and_accepts_client(self):
        import socket
        from client import IEC104Master

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("0.0.0.0", 0))
            port = probe.getsockname()[1]

        self.store.create_row("fes_rtu_define", {
            "rtu_id": 31, "channel_id": 231, "channel_type": "iec104", "name": "全网段测试站",
        })
        self.store.create_row("fes_channel_iec104_define", {
            "id": 31, "channel_id": 231, "rtu_addr": 1, "remote_host": "0.0.0.0", "remote_port": port,
        })
        self.store.create_row("fes_yc_define", {"rtu_id": 31, "pnt_no": 1, "name": "电压", "value": 220.5})
        self.store.create_row("fes_channel_iec104_point_define", {
            "channel_id": 231, "kind": "yc", "pnt_no": 1, "io_address": 0x4001, "type_id": 1,
        })

        status, body = self.request("POST", "/api/monitor/communications/iec104-rtu-31/start", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["item"]["running"])
        self.assertEqual(
            body["item"]["endpoint"],
            {"host": "0.0.0.0", "port": port, "role": "listen", "transport": "TCP"},
        )
        try:
            client = IEC104Master("127.0.0.1", port, common_address=1, init="NONE")
            self.addCleanup(client.close)
            client.add_point("yc", 1)
            client.connect(timeout=3)
            self.assertTrue(client.general_interrogation())
        finally:
            self.request("POST", "/api/monitor/communications/iec104-rtu-31/stop", {})


if __name__ == "__main__":
    unittest.main()
