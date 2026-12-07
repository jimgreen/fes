"""三参数工作区数据库路径体系与安全迁移工具单元测试。"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import config as project_config
from core.web_database import resolve_web_database_args, selection_file
from core.workspace_paths import (
    ENV_RUNTIME_NAME,
    ENV_SCENE_NAME,
    ENV_WORKSPACE_ROOT,
    LEGACY_REPO_DB_DIR,
    add_workspace_arguments,
    database_directory,
    default_database_path,
    infer_workspace_context,
    list_runtimes,
    list_scenes,
    resolve_cli_database,
    resolve_runtime_name,
    resolve_scene_name,
    resolve_workspace_root,
    validate_segment,
)
from scdfe_c.web.service import ScadaStore
from scdfe_s.database import SimulatorStore
from tools.migrate_db_workspace import migrate_workspace_databases


class WorkspacePathsTests(unittest.TestCase):
    def test_three_parameter_resolution_and_env_override(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "ws"
            root.mkdir()
            with patch.dict(
                os.environ,
                {
                    ENV_WORKSPACE_ROOT: str(root),
                    ENV_RUNTIME_NAME: "simulation",
                    ENV_SCENE_NAME: "huashan",
                },
                clear=False,
            ):
                self.assertEqual(
                    database_directory(),
                    (root / "huashan" / "simulation" / "sqldb" / "fes").resolve(),
                )
                self.assertEqual(
                    default_database_path("c"),
                    (root / "huashan" / "simulation" / "sqldb" / "fes" / "scdfe_c.db").resolve(),
                )
                self.assertEqual(
                    default_database_path("t"),
                    default_database_path("c"),
                )
                self.assertEqual(
                    default_database_path("s"),
                    (root / "huashan" / "simulation" / "sqldb" / "fes" / "scdfe_s.db").resolve(),
                )
                # 显式参数优先于环境变量
                self.assertEqual(
                    default_database_path("c", root, "realtime", "qinling"),
                    (root / "qinling" / "realtime" / "sqldb" / "fes" / "scdfe_c.db").resolve(),
                )

    def test_validate_segment_rejects_traversal(self):
        for bad in ("", " ", ".", "..", ".hidden", "a/b", r"a\b", "a:b", "bad.", "bad "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_segment(bad, "运行态名称")
        self.assertEqual(validate_segment("realtime", "运行态名称"), "realtime")
        self.assertEqual(validate_segment("qinling_01", "场景名称"), "qinling_01")

    def test_selection_file_confined_to_workspace_and_isolated_by_context(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "ws"
            root.mkdir()
            pref_rt = selection_file("c", "127.0.0.1", 8977, workspace_root=root, runtime_name="realtime", scene_name="qinling")
            pref_sim = selection_file("c", "127.0.0.1", 8977, workspace_root=root, runtime_name="simulation", scene_name="qinling")
            self.assertTrue(pref_rt.is_relative_to(root.resolve()))
            self.assertFalse(pref_rt.is_relative_to(LEGACY_REPO_DB_DIR.resolve()))
            self.assertNotEqual(pref_rt, pref_sim)

    def test_resolve_web_database_args_respects_explicit_runtime_and_scene(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "ws"
            root.mkdir()
            parser = argparse.ArgumentParser()
            parser.add_argument("--host", default="127.0.0.1")
            parser.add_argument("--port", type=int, default=8977)
            parser.add_argument("--db", type=Path, default=None)
            add_workspace_arguments(parser)

            args = parser.parse_args(
                ["--workspace-root", str(root), "--runtime-name", "simulation", "--scene-name", "qinling"]
            )
            ws_root, pref, db_path = resolve_web_database_args("c", args)
            self.assertEqual(ws_root, root.resolve())
            self.assertEqual(
                db_path,
                (root / "qinling" / "simulation" / "sqldb" / "fes" / "scdfe_c.db").resolve(),
            )
            self.assertTrue(pref.is_relative_to(root.resolve()))

            # CLI 解析同样遵循三参数
            _, cli_db = resolve_cli_database("s", None, workspace_root=root, runtime_name="realtime", scene_name="qinling")
            self.assertEqual(
                cli_db,
                (root / "qinling" / "realtime" / "sqldb" / "fes" / "scdfe_s.db").resolve(),
            )

    def test_context_discovery_and_inference(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "ws"
            (root / "qinling" / "realtime" / "sqldb" / "fes").mkdir(parents=True)
            (root / "demo" / "simulation" / "sqldb" / "fes").mkdir(parents=True)
            (root / ".scdfe").mkdir(parents=True)
            self.assertEqual(list_scenes(root), ["demo", "qinling"])
            self.assertEqual(list_scenes(root, "realtime"), ["demo", "qinling"])
            self.assertEqual(list_runtimes(root), ["realtime", "simulation"])
            self.assertEqual(list_runtimes(root, "qinling"), ["realtime"])
            self.assertEqual(list_runtimes(root, "demo"), ["simulation"])
            ctx = infer_workspace_context(
                root / "qinling" / "realtime" / "sqldb" / "fes" / "scdfe_c.db",
                root,
            )
            self.assertEqual(ctx["runtime_name"], "realtime")
            self.assertEqual(ctx["scene_name"], "qinling")
            self.assertEqual(ctx["sqldb_directory"], "qinling/realtime/sqldb/fes")

    def test_simulator_store_blocks_business_filename_in_new_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "qinling" / "realtime" / "sqldb" / "fes" / "scdfe_c.db"
            with self.assertRaisesRegex(ValueError, "业务库"):
                SimulatorStore(target)

    def test_migration_tool_dry_run_apply_overwrite_and_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source_dir = base / "legacy_db"
            workspace_root = base / "workspace"
            repo_dir = base / "repo"
            source_dir.mkdir()
            workspace_root.mkdir()
            repo_dir.mkdir()

            # 准备源库（模拟旧仓库 db/ 布局与历史垃圾）
            src_c = source_dir / "scada.db"
            src_s = source_dir / "scdfe_s.db"
            with closing(ScadaStore(src_c)) as c_store:
                c_store.create_row("fes_rtu_define", {"rtu_id": 1, "name": "秦岭1号", "channel_id": 1, "channel_type": "iec104"})
                c_store.create_row("fes_channel_iec104_define", {"id": 1, "channel_id": 1, "rtu_addr": 1})
                c_store.create_row("fes_scdfe_c_define", {"id": 1, "log_dir": r"D:\old\outside\logs"})
            with closing(SimulatorStore(src_s)) as s_store:
                s_store.create_row("fes_rtu_define", {"rtu_id": 2, "name": "模拟站", "channel_id": 2, "channel_type": "iec104"})
                s_store.create_row("fes_channel_iec104_define", {"id": 2, "channel_id": 2, "rtu_addr": 2})

            (source_dir / "scada.db.old.bak").write_bytes(b"bak" * 100)
            (source_dir / "scada.db.scdfe_c-main.lock").write_bytes(b"1")
            (source_dir / "web_database_c_123456.json").write_text("{}", encoding="utf-8")
            (source_dir / "test_protocol_schema.db").write_bytes(b"old")
            (repo_dir / ".tmp_junk.py").write_text("x = 1\n", encoding="utf-8")

            # 先在目标放一个已存在旧库，测试 --overwrite 备份覆盖
            target_dir = workspace_root / "qinling" / "realtime" / "sqldb" / "fes"
            target_dir.mkdir(parents=True)
            with closing(ScadaStore(target_dir / "scdfe_c.db")) as old_dst:
                old_dst.create_row("fes_rtu_define", {"rtu_id": 99, "name": "旧目标", "channel_id": 99, "channel_type": "iec104"})

            # 1) dry-run 不写入、不清理
            dry = migrate_workspace_databases(
                source_dir=source_dir,
                workspace_root=workspace_root,
                runtime_name="realtime",
                scene_name="qinling",
                apply=False,
                overwrite=True,
                clean_legacy=True,
                repo_root=repo_dir,
            )
            self.assertEqual(dry["mode"], "dry_run")
            self.assertEqual(len(dry["databases"]), 2)
            self.assertTrue((source_dir / "scada.db.old.bak").exists())

            # 2) apply 正式迁移 + 覆盖备份 + VACUUM + 清理遗留
            res = migrate_workspace_databases(
                source_dir=source_dir,
                workspace_root=workspace_root,
                runtime_name="realtime",
                scene_name="qinling",
                apply=True,
                overwrite=True,
                vacuum=True,
                clean_legacy=True,
                repo_root=repo_dir,
            )
            self.assertEqual(res["mode"], "apply")
            self.assertEqual(len(res["databases"]), 2)
            c_entry = next(item for item in res["databases"] if item["role"] == "c")
            self.assertTrue(c_entry["validation"]["valid"])
            self.assertIsNotNone(c_entry["backup"])
            self.assertTrue(Path(c_entry["backup"]).is_file())

            with closing(ScadaStore(target_dir / "scdfe_c.db")) as migrated_c:
                self.assertEqual(migrated_c.get_row("fes_rtu_define", [1])["name"], "秦岭1号")
                with migrated_c.connection() as con:
                    log_dir = con.execute("SELECT log_dir FROM fes_scdfe_c_define WHERE id=1").fetchone()[0]
                    self.assertEqual(log_dir, "logs")

            with closing(SimulatorStore(target_dir / "scdfe_s.db")) as migrated_s:
                self.assertEqual(migrated_s.get_row("fes_rtu_define", [2])["name"], "模拟站")

            # 旧垃圾均已清理
            self.assertFalse((source_dir / "scada.db.old.bak").exists())
            self.assertFalse((source_dir / "web_database_c_123456.json").exists())
            self.assertFalse((source_dir / "test_protocol_schema.db").exists())
            self.assertFalse((repo_dir / ".tmp_junk.py").exists())

    def test_config_py_drives_defaults_and_cli_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            cfg_ws = base / "cfg_ws"
            cli_ws = base / "cli_ws"
            cfg_ws.mkdir()
            cli_ws.mkdir()
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {ENV_WORKSPACE_ROOT, ENV_RUNTIME_NAME, ENV_SCENE_NAME}
            }
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch.object(project_config, "WORKSPACE", cfg_ws), \
                 patch.object(project_config, "RUNTIME", "simulation"), \
                 patch.object(project_config, "SCENE", "taibai"):
                # 未传命令行参数时直接读取 config.py 配置
                self.assertEqual(resolve_workspace_root(), cfg_ws.resolve())
                self.assertEqual(resolve_runtime_name(), "simulation")
                self.assertEqual(resolve_scene_name(), "taibai")
                self.assertEqual(
                    default_database_path("c"),
                    (cfg_ws / "taibai" / "simulation" / "sqldb" / "fes" / "scdfe_c.db").resolve(),
                )

                # 通过 --workspace / --scene 显式指定时优先采用指定值，未指定项仍回落 config.py
                parser = argparse.ArgumentParser()
                add_workspace_arguments(parser)
                args_only_scene = parser.parse_args(["--scene", "huashan"])
                _, db_only_scene = resolve_cli_database(
                    "s",
                    None,
                    workspace_root=args_only_scene.workspace_root,
                    runtime_name=args_only_scene.runtime_name,
                    scene_name=args_only_scene.scene_name,
                )
                self.assertEqual(
                    db_only_scene,
                    (cfg_ws / "huashan" / "simulation" / "sqldb" / "fes" / "scdfe_s.db").resolve(),
                )

                args_both = parser.parse_args(["--workspace", str(cli_ws), "--scene", "zhongnan"])
                _, db_both = resolve_cli_database(
                    "c",
                    None,
                    workspace_root=args_both.workspace_root,
                    runtime_name=args_both.runtime_name,
                    scene_name=args_both.scene_name,
                )
                self.assertEqual(
                    db_both,
                    (cli_ws / "zhongnan" / "simulation" / "sqldb" / "fes" / "scdfe_c.db").resolve(),
                )

                # config.WORKSPACE 为相对路径时，相对于仓库根目录解析
                with patch.object(project_config, "WORKSPACE", "../rel_workspace_check"):
                    self.assertEqual(
                        project_config.get_workspace_root(),
                        (project_config.REPO_ROOT / "../rel_workspace_check").resolve(),
                    )

    def test_web_selection_isolated_when_config_scene_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "ws"
            root.mkdir()
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {ENV_WORKSPACE_ROOT, ENV_RUNTIME_NAME, ENV_SCENE_NAME}
            }
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch.object(project_config, "WORKSPACE", root), \
                 patch.object(project_config, "RUNTIME", "realtime"):
                with patch.object(project_config, "SCENE", "scene_a"):
                    pref_a = selection_file("c", "127.0.0.1", 8977)
                with patch.object(project_config, "SCENE", "scene_b"):
                    pref_b = selection_file("c", "127.0.0.1", 8977)
                self.assertNotEqual(pref_a, pref_b)

    def test_scdfe_s_migrate_respects_config_and_cli_workspace_scene(self):
        import scdfe_s.migrate as s_migrate

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            cfg_ws = base / "cfg_ws"
            cli_ws = base / "cli_ws"
            cfg_c = cfg_ws / "alpha" / "realtime" / "sqldb" / "fes" / "scdfe_c.db"
            cli_c = cli_ws / "beta" / "realtime" / "sqldb" / "fes" / "scdfe_c.db"
            cfg_c.parent.mkdir(parents=True)
            cli_c.parent.mkdir(parents=True)
            with closing(ScadaStore(cfg_c)) as store:
                store.create_row("fes_rtu_define", {"rtu_id": 1, "name": "alpha_rtu", "channel_id": 1, "channel_type": "iec104"})
                store.create_row("fes_channel_iec104_define", {"id": 1, "channel_id": 1, "rtu_addr": 1})
            with closing(ScadaStore(cli_c)) as store:
                store.create_row("fes_rtu_define", {"rtu_id": 2, "name": "beta_rtu", "channel_id": 2, "channel_type": "iec104"})
                store.create_row("fes_channel_iec104_define", {"id": 2, "channel_id": 2, "rtu_addr": 2})

            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {ENV_WORKSPACE_ROOT, ENV_RUNTIME_NAME, ENV_SCENE_NAME}
            }
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch.object(project_config, "WORKSPACE", cfg_ws), \
                 patch.object(project_config, "RUNTIME", "realtime"), \
                 patch.object(project_config, "SCENE", "alpha"):
                # 不带参数：自动使用 config.py 的 alpha 场景
                s_migrate.main([])
                cfg_s = cfg_ws / "alpha" / "realtime" / "sqldb" / "fes" / "scdfe_s.db"
                self.assertTrue(cfg_s.is_file())
                with closing(SimulatorStore(cfg_s)) as store:
                    self.assertEqual(store.get_row("fes_rtu_define", [1])["name"], "alpha_rtu")

                # 带参数：优先使用命令行指定的 workspace 与 scene
                s_migrate.main(["--workspace", str(cli_ws), "--scene", "beta"])
                cli_s = cli_ws / "beta" / "realtime" / "sqldb" / "fes" / "scdfe_s.db"
                self.assertTrue(cli_s.is_file())
                with closing(SimulatorStore(cli_s)) as store:
                    self.assertEqual(store.get_row("fes_rtu_define", [2])["name"], "beta_rtu")

    def test_all_entrypoints_expose_workspace_and_scene_cli_options(self):
        modules = [
            "scdfe_c",
            "scdfe_c.command_server",
            "scdfe_c.web.server",
            "scdfe_c.web.seed_protocol_test_data",
            "scdfe_s",
            "scdfe_s.web.server",
            "scdfe_s.run_iec104_server",
            "scdfe_s.run_modbus_tcp_server",
            "scdfe_s.run_modbus_rtu_server",
            "scdfe_s.run_can_server",
            "scdfe_s.migrate",
            "scdfe_t",
            "scdfe_t.web.server",
            "tools.migrate_db_workspace",
        ]
        for module_name in modules:
            with self.subTest(module=module_name):
                proc = subprocess.run(
                    [sys.executable, "-m", module_name, "--help"],
                    cwd=str(project_config.REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=f"{module_name} --help 失败: {proc.stderr}")
                self.assertIn("--workspace", proc.stdout)
                self.assertIn("--scene", proc.stdout)
                self.assertIn("--runtime", proc.stdout)


if __name__ == "__main__":
    unittest.main()
