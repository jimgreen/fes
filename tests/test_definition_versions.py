"""Regression tests for SQLite-maintained RTU definition/command tokens."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from scdfe_c import command_version_token, definition_version_token
from scdfe_c.web.service import ScadaStore


class DefinitionVersionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = ScadaStore(Path(self.temp.name) / "scada.db")
        self.store.create_row("fes_rtu_define", {
            "rtu_id": 7, "channel_id": 70, "channel_type": "modbus-tcp", "name": "站 7",
        })
        self.store.create_row("fes_yc_define", {
            "rtu_id": 7, "pnt_no": 1, "name": "电压", "value": 0.0,
        })
        self.store.create_row("fes_yk_define", {
            "rtu_id": 7, "pnt_no": 1, "name": "开关", "value": 0, "cmd_time": 0,
        })
        self.addCleanup(self.temp.cleanup)

    def test_runtime_updates_do_not_change_definition_or_command_token(self):
        definition = definition_version_token(self.store, 7)
        command = command_version_token(self.store, 7)
        self.store.update_row("fes_yc_define", [7, 1], {
            "value": 12.5, "status": 1, "refresh_time": 123,
        })
        self.store.update_row("fes_yk_define", [7, 1], {
            "status": 1, "cmd_handle_time": 456, "refresh_time": 456,
        })
        self.assertEqual(definition_version_token(self.store, 7), definition)
        self.assertEqual(command_version_token(self.store, 7), command)

    def test_packet_recording_policy_does_not_force_definition_reload(self):
        definition = definition_version_token(self.store, 7)
        self.store.update_row("fes_rtu_define", [7], {"packet_recording": 1})
        self.assertEqual(definition_version_token(self.store, 7), definition)
        self.store.update_row("fes_rtu_define", [7], {"packet_recording": 0})
        self.assertEqual(definition_version_token(self.store, 7), definition)

    def test_static_and_command_inputs_advance_only_their_token(self):
        definition = definition_version_token(self.store, 7)
        command = command_version_token(self.store, 7)
        self.store.update_row("fes_yc_define", [7, 1], {"name": "新电压"})
        self.assertGreater(definition_version_token(self.store, 7), definition)
        self.assertEqual(command_version_token(self.store, 7), command)

        command = command_version_token(self.store, 7)
        self.store.update_row("fes_yk_define", [7, 1], {"value": 1, "cmd_time": 789})
        self.assertGreater(command_version_token(self.store, 7), command)
        command = command_version_token(self.store, 7)
        self.store.update_row("fes_yk_define", [7, 1], {"value": 1, "cmd_time": 789})
        self.assertEqual(command_version_token(self.store, 7), command)

    def test_insert_delete_and_rtu_cascade_cleanup_tokens(self):
        definition = definition_version_token(self.store, 7)
        command = command_version_token(self.store, 7)
        self.store.create_row("fes_yc_define", {
            "rtu_id": 7, "pnt_no": 2, "name": "温度", "value": 0.0,
        })
        self.assertGreater(definition_version_token(self.store, 7), definition)
        self.store.delete_row("fes_yc_define", [7, 2])
        self.assertGreater(definition_version_token(self.store, 7), definition)

        self.store.delete_rtu_cascade(7)
        with self.store.connection() as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM _scada_rtu_version WHERE rtu_id=7",
            ).fetchone())
        # Keep the local variable meaningful: the command token existed before
        # the cascade and is intentionally removed with its RTU.
        self.assertGreaterEqual(command, 0)

    def test_unchanged_static_values_keep_definition_token_but_version_advances(self):
        with self.store.connection() as connection:
            connection.execute('UPDATE fes_yc_define SET name=NULL WHERE rtu_id=7')
            before = connection.execute(
                'SELECT _version FROM fes_yc_define WHERE rtu_id=7').fetchone()[0]
        token = definition_version_token(self.store, 7)
        with self.store.connection() as connection:
            connection.execute('UPDATE fes_yc_define SET name=name, pnt_no=pnt_no, '
                               '_version=_version+1 WHERE rtu_id=7')
            after = connection.execute(
                'SELECT _version FROM fes_yc_define WHERE rtu_id=7').fetchone()[0]
        self.assertEqual(definition_version_token(self.store, 7), token)
        self.assertGreater(after, before)
        self.store.update_row('fes_yc_define', [7, 1], {'name': '恢复电压'})
        self.assertGreater(definition_version_token(self.store, 7), token)
        token = definition_version_token(self.store, 7)
        self.store.update_row('fes_yc_define', [7, 1], {'name': '恢复电压'})
        self.assertEqual(definition_version_token(self.store, 7), token)

    def test_legacy_update_trigger_is_migrated_once_without_changing_tokens(self):
        with self.store.connection() as connection:
            connection.execute('DROP TRIGGER _scada_defver_fes_yc_define_upd')
            connection.execute('''CREATE TRIGGER _scada_defver_fes_yc_define_upd
                AFTER UPDATE OF name ON fes_yc_define BEGIN
                INSERT INTO _scada_definition_version(rtu_id, version) VALUES (NEW.rtu_id, 1)
                ON CONFLICT(rtu_id) DO UPDATE SET version=version+1; END''')
        token = definition_version_token(self.store, 7)
        reopened = ScadaStore(self.store.db_path)
        self.assertEqual(definition_version_token(reopened, 7), token)
        reopened.update_row('fes_yc_define', [7, 1], {'name': '电压'})
        self.assertEqual(definition_version_token(reopened, 7), token)
        with reopened.connection() as connection:
            schema_version = connection.execute('PRAGMA schema_version').fetchone()[0]
        ScadaStore(self.store.db_path)
        with reopened.connection() as connection:
            self.assertEqual(connection.execute('PRAGMA schema_version').fetchone()[0], schema_version)

    def test_rtu_runtime_updates_do_not_bump_optimistic_version(self):
        from scdfe_c import _batch_update_sql

        before = self.store.get_row("fes_rtu_define", [7])["_version"]
        sql = _batch_update_sql(
            "fes_rtu_define",
            ("process_status", "process_heartbeat_time", "process_error"),
            ("rtu_id",),
            (0, 1, 2),
        )
        self.assertNotIn("_version", sql)
        with self.store.connection() as con:
            con.execute(sql, (5, 1700000000000, "模拟重连错误", 7))
            con.commit()
        after = self.store.get_row("fes_rtu_define", [7])["_version"]
        self.assertEqual(after, before)
        # 使用原先缓存的 If-Match 版本停用 RTU 不应触发 409 冲突
        updated = self.store.update_row("fes_rtu_define", [7], {"process_enable": 0}, if_match=before)
        self.assertEqual(updated["process_enable"], 0)
        self.assertEqual(updated["_version"], before + 1)

        # 点表更新纯实时数据字段同样不递增 _version，避免实时采集期间与编辑/批量修改触发 409 冲突
        point_sql = _batch_update_sql("fes_yc_define", ("value", "status"), ("rtu_id", "pnt_no"), (0, 1))
        self.assertNotIn("_version", point_sql)
        # 修改点表定义字段（如 raw_scale）仍正常递增 _version
        point_def_sql = _batch_update_sql("fes_yc_define", ("raw_scale",), ("rtu_id", "pnt_no"), (0,))
        self.assertIn("_version=_version+1", point_def_sql)

    def test_command_server_and_scdfe_t_runtime_updates_keep_version_and_normalize_samples(self):
        import math
        from scdfe_c.command_server import _ensure_command_row, _update_command_row
        from scdfe_t.trans import TransRuntime
        from server.bacnet_server import BacnetServer
        from server.point_store import PointStore, coerce_value

        # 1. scdfe_c 指令服务心跳/运行态写入不递增 _version，修改配置正常递增
        cmd_row = _ensure_command_row(self.store)
        before_cmd_ver = cmd_row["_version"]
        _update_command_row(
            self.store,
            process_status=2,
            process_pid=12345,
            process_heartbeat_time=1700000001000,
            process_error="",
        )
        self.assertEqual(self.store.get_row("fes_scdfe_command_define", [1])["_version"], before_cmd_ver)
        updated_cmd = self.store.update_row(
            "fes_scdfe_command_define", [1], {"bind_port": 18890}, if_match=before_cmd_ver
        )
        self.assertEqual(updated_cmd["_version"], before_cmd_ver + 1)

        # 2. scdfe_t 运行态状态/错误写入不递增 fes_scdfe_t_define._version，且样本质量规整为 0..255
        t_row = self.store.create_row("fes_scdfe_t_define", {
            "channel_id": 1, "name": "转发1", "protocol": "iec104", "bind_host": "0.0.0.0", "bind_port": 24040,
        })
        before_t_ver = t_row["_version"]
        rt = TransRuntime(self.store.db_path, channel_id=1)
        try:
            self.assertTrue(rt._update_state(process_status=5, process_pid=0, process_error="模拟错误"))
            self.assertEqual(self.store.get_row("fes_scdfe_t_define", [1])["_version"], before_t_ver)
            self.assertEqual(rt._normalize_sample(12.5, 256), (12.5, 128))
            self.assertEqual(rt._normalize_sample(None, 0), (0.0, 128))
            self.assertEqual(rt._normalize_sample(math.nan, 0), (0.0, 128))
        finally:
            rt.store.close()

        # 3. PointStore 与 BACnet 初始化加载 None/NaN 不崩溃，显式写入 NaN 仍校验拒绝
        ps = PointStore([
            {"kind": "yc", "pnt_no": 1, "value": None},
            {"kind": "yc", "pnt_no": 2, "value": float("nan")},
            {"kind": "yx", "pnt_no": 1, "value": None},
        ])
        self.assertEqual(ps.get("yc", 1).value, 0.0)
        self.assertEqual(ps.get("yc", 2).value, 0.0)
        self.assertIs(ps.get("yx", 1).value, False)
        with self.assertRaises(ValueError):
            coerce_value("yc", float("nan"))
        self.assertEqual(BacnetServer._bacnet_value("yc", None), 0.0)
        self.assertEqual(BacnetServer._bacnet_value("yc", float("inf")), 0.0)


if __name__ == "__main__":
    unittest.main()
