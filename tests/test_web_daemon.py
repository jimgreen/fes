"""FES Web 服务（scdfe_c / scdfe_s / scdfe_t）后台脱离运行与子进程防级联终止回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from core import web_daemon
from scdfe_c.web import process_control, server as c_server
from scdfe_s.web import server as s_server
from scdfe_t.web import server as t_server, service as t_service

ROOT = Path(__file__).resolve().parents[1]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_pid(pid: int) -> None:
    """可靠终止测试派生的后台子进程，避免残留进程占用端口或文件。"""
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if os.name == "nt":
            probe = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            if str(pid) not in (probe.stdout or ""):
                return
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.1)


def _wait_health(port: int, timeout: float = 10.0) -> dict:
    """等待后台 Web 服务 HTTP 健康检查就绪。"""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.15)
    raise AssertionError(f"等待 {url} 就绪超时: {last_err}")


class FesWebDaemonTests(unittest.TestCase):
    def test_strip_flags_and_non_tty_foreground_behavior(self):
        cleaned, is_daemon, is_fg = web_daemon.strip_daemon_flags(
            ["--host", "127.0.0.1", "--daemon", "--port", "8800"]
        )
        self.assertEqual(cleaned, ["--host", "127.0.0.1", "--port", "8800"])
        self.assertTrue(is_daemon)
        self.assertFalse(is_fg)

        cleaned2, is_daemon2, is_fg2 = web_daemon.strip_daemon_flags(["--foreground", "--port", "0"])
        self.assertEqual(cleaned2, ["--port", "0"])
        self.assertFalse(is_daemon2)
        self.assertTrue(is_fg2)

        # 测试框架下传 --foreground 或不传任何后台标志，均不会派生后台子进程
        daemonized, args_out = web_daemon.maybe_daemonize(
            "test_fes", module="scdfe_c.web.server", argv=["--foreground", "--port", "0"]
        )
        self.assertFalse(daemonized)
        self.assertEqual(args_out, ["--port", "0"])

        daemonized_default, args_default = web_daemon.maybe_daemonize(
            "test_fes", module="scdfe_c.web.server", argv=["--port", "0"]
        )
        self.assertFalse(daemonized_default)
        self.assertEqual(args_default, ["--port", "0"])

    def test_popen_options_and_trans_child_detachment(self):
        with patch.object(process_control.os, "name", "nt"), \
                patch.object(process_control.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200), \
                patch.object(process_control.subprocess, "CREATE_NO_WINDOW", 0x08000000):
            opts = process_control.popen_options()
        self.assertEqual(opts, {"creationflags": 0x200 | 0x08000000, "close_fds": True})

        # 验证 scdfe_t 转发子进程启动同样携带 Windows 防级联被杀标志
        source = Path(t_service.__file__).read_text(encoding="utf-8")
        self.assertIn("CREATE_NEW_PROCESS_GROUP", source)
        self.assertIn("CREATE_NO_WINDOW", source)
        self.assertIn("start_new_session", source)

    def test_start_scripts_default_daemon_and_support_foreground(self):
        for rel in (
            "scdfe_c/web/start.bat",
            "scdfe_s/web/start.bat",
            "scdfe_t/web/start.bat",
            "scdfe_c/web/start.sh",
            "scdfe_s/web/start.sh",
            "scdfe_t/web/start.sh",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("--daemon", text, rel)
            self.assertIn("--foreground", text, rel)

    def test_main_respects_foreground_without_spawning(self):
        # 模拟 --foreground 与非 TTY 调用直接走 make_server，不触发后台派生
        for mod in (c_server, s_server, t_server):
            with self.subTest(module=mod.__name__):
                with patch.object(mod, "make_server") as fake_make:
                    fake_srv = fake_make.return_value
                    fake_srv.server_address = ("127.0.0.1", 12345)
                    fake_srv.tls_enabled = False
                    fake_srv.store.db_path = Path("dummy.db")
                    fake_srv.serve_forever.side_effect = KeyboardInterrupt()
                    mod.main(["--foreground", "--host", "127.0.0.1", "--port", "0"])
                    fake_make.assert_called_once()
                    fake_srv.server_close.assert_called_once()

    def test_scdfe_c_s_t_daemon_mode_survives_parent_exit(self):
        cases = (
            ("scdfe_c.web.server", "scdfe_c_web", "scdfe_c.db"),
            ("scdfe_s.web.server", "scdfe_s_web", "scdfe_s.db"),
            ("scdfe_t.web.server", "scdfe_t_web", "scdfe_t.db"),
        )
        with tempfile.TemporaryDirectory(prefix="fes-daemon-test-") as tmp_dir:
            ws = Path(tmp_dir)
            for module_name, service_name, db_name in cases:
                with self.subTest(module=module_name):
                    port = _pick_free_port()
                    env = dict(os.environ)
                    env.pop("PYTEST_CURRENT_TEST", None)
                    env.pop("SCADA_FOREGROUND", None)
                    env.pop("_SCADA_WEB_DAEMON_CHILD", None)
                    cmd = [
                        sys.executable,
                        "-X",
                        "utf8",
                        "-B",
                        "-m",
                        module_name,
                        "--daemon",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--workspace-root",
                        str(ws),
                        "--db",
                        db_name,
                    ]
                    daemon_pid = 0
                    try:
                        res = subprocess.run(
                            cmd,
                            cwd=str(ROOT),
                            env=env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=20,
                            check=False,
                        )
                        self.assertEqual(
                            res.returncode,
                            0,
                            f"{module_name} 启动返回非 0: stdout={res.stdout!r}, stderr={res.stderr!r}",
                        )
                        match = re.search(r"PID=(\d+)", res.stdout or "")
                        self.assertIsNotNone(match, f"未在输出中发现 PID: {res.stdout!r}")
                        daemon_pid = int(match.group(1))
                        self.assertGreater(daemon_pid, 0)
                        # 父进程已退出，验证后台脱离进程仍在正常响应 HTTP 请求
                        payload = _wait_health(port, timeout=10.0)
                        self.assertEqual(payload.get("status"), "ok")
                    finally:
                        if daemon_pid:
                            _terminate_pid(daemon_pid)


if __name__ == "__main__":
    unittest.main()
