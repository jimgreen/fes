"""统一 HTTPS/TLS 配置解析与全服务参数校验单元测试。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from core.web_tls import ENV_SSL_CERT, ENV_SSL_KEY, add_tls_arguments, resolve_tls_paths, wrap_http_server_tls


class WebTlsTests(unittest.TestCase):
    def test_add_tls_arguments_and_resolve_paths(self):
        parser = add_tls_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--ssl-cert", "a.pem", "--ssl-key", "b.pem"])
        self.assertEqual(args.ssl_cert, Path("a.pem"))
        self.assertEqual(args.ssl_key, Path("b.pem"))

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_SSL_CERT, None)
            os.environ.pop(ENV_SSL_KEY, None)
            self.assertIsNone(resolve_tls_paths())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cert = root / "server.pem"
            key = root / "server-key.pem"
            cert.write_text("dummy-cert", encoding="utf-8")
            key.write_text("dummy-key", encoding="utf-8")

            # 单边传参必须报错
            with self.assertRaises(ValueError):
                resolve_tls_paths(cert, None)
            with self.assertRaises(ValueError):
                resolve_tls_paths(None, key)

            # 文件不存在必须报错
            with self.assertRaises(FileNotFoundError):
                resolve_tls_paths(root / "missing.pem", key)

            # 成对有效路径可正常解析
            resolved = resolve_tls_paths(cert, key)
            self.assertEqual(resolved, (cert.resolve(), key.resolve()))

            # 环境变量兜底自动生效
            with mock.patch.dict(os.environ, {ENV_SSL_CERT: str(cert), ENV_SSL_KEY: str(key)}):
                self.assertEqual(resolve_tls_paths(), (cert.resolve(), key.resolve()))

    def test_wrap_http_server_tls_disabled_when_unset(self):
        class DummyServer:
            socket = object()

        srv = DummyServer()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_SSL_CERT, None)
            os.environ.pop(ENV_SSL_KEY, None)
            self.assertFalse(wrap_http_server_tls(srv))
            self.assertFalse(srv.tls_enabled)


if __name__ == "__main__":
    unittest.main()
