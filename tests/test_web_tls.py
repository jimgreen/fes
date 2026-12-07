"""统一 HTTPS/TLS 配置解析、默认证书自动探测与 --http 开关单元测试。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from core.web_tls import (
    ENV_SSL_CERT,
    ENV_SSL_DISABLE,
    ENV_SSL_KEY,
    add_tls_arguments,
    resolve_cli_tls,
    resolve_tls_paths,
    wrap_http_server_tls,
)


class WebTlsTests(unittest.TestCase):
    def test_add_tls_arguments_and_resolve_paths(self):
        parser = add_tls_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--ssl-cert", "a.pem", "--ssl-key", "b.pem"])
        self.assertEqual(args.ssl_cert, Path("a.pem"))
        self.assertEqual(args.ssl_key, Path("b.pem"))
        self.assertFalse(args.force_http)

        args_http = parser.parse_args(["--http"])
        self.assertTrue(args_http.force_http)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_SSL_CERT, None)
            os.environ.pop(ENV_SSL_KEY, None)
            os.environ.pop(ENV_SSL_DISABLE, None)
            self.assertIsNone(resolve_tls_paths())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cert = root / "server.pem"
            key = root / "server-key.pem"
            cert.write_text("dummy-cert", encoding="utf-8")
            key.write_text("dummy-key", encoding="utf-8")

            with self.assertRaises(ValueError):
                resolve_tls_paths(cert, None)
            with self.assertRaises(ValueError):
                resolve_tls_paths(None, key)
            with self.assertRaises(FileNotFoundError):
                resolve_tls_paths(root / "missing.pem", key)

            resolved = resolve_tls_paths(cert, key)
            self.assertEqual(resolved, (cert.resolve(), key.resolve()))

            with mock.patch.dict(os.environ, {ENV_SSL_CERT: str(cert), ENV_SSL_KEY: str(key)}):
                self.assertEqual(resolve_tls_paths(), (cert.resolve(), key.resolve()))
                self.assertIsNone(resolve_tls_paths(disable_tls=True))

    def test_auto_discover_default_certs_and_http_override(self):
        with tempfile.TemporaryDirectory() as directory:
            shared_root = Path(directory)
            proj = shared_root / "fes"
            proj.mkdir(parents=True)
            # 证书放在共同上级根目录 <shared_root>/certs/ 下，全部兄弟模块自动共享
            cert_dir = shared_root / "certs"
            cert_dir.mkdir(parents=True)
            cert = cert_dir / "server.pem"
            key = cert_dir / "server-key.pem"
            cert.write_text("dummy-cert", encoding="utf-8")
            key.write_text("dummy-key", encoding="utf-8")

            parser = add_tls_arguments(argparse.ArgumentParser())
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ENV_SSL_CERT, None)
                os.environ.pop(ENV_SSL_KEY, None)
                os.environ.pop(ENV_SSL_DISABLE, None)

                # 零参数自动发现共同根目录共享证书 certs/server.pem + server-key.pem
                args_empty = parser.parse_args([])
                self.assertEqual(resolve_cli_tls(args_empty, project_root=proj), (cert.resolve(), key.resolve()))
                self.assertEqual(resolve_cli_tls(args_empty, project_root=shared_root / "scada"), (cert.resolve(), key.resolve()))

                # --http 强制回退明文 HTTP
                args_http = parser.parse_args(["--http"])
                self.assertIsNone(resolve_cli_tls(args_http, project_root=proj))

                # SCADA_SSL_DISABLE=1 同样强制回退明文 HTTP
                with mock.patch.dict(os.environ, {ENV_SSL_DISABLE: "1"}):
                    self.assertIsNone(resolve_cli_tls(args_empty, project_root=proj))

    def test_https_same_origin_allowed_and_cross_origin_rejected(self):
        import io
        from email.message import Message
        from types import SimpleNamespace
        from core.web_request import RequestBodyMixin
        from scdfe_c.web.service import ApiError

        class DummyHandler(RequestBodyMixin):
            def __init__(self, *, tls_enabled, host, origin):
                self.command = "POST"
                self.path = "/api/monitor/communications/iec104-rtu-1/start"
                self.server = SimpleNamespace(server_address=("0.0.0.0", 8878), tls_enabled=tls_enabled)
                self.headers = Message()
                self.headers["Host"] = host
                if origin is not None:
                    self.headers["Origin"] = origin
                self.headers["Content-Length"] = "2"
                self.rfile = io.BytesIO(b"{}")

        # HTTPS 服务允许同源 https:// Origin
        ok_https = DummyHandler(tls_enabled=True, host="198.120.0.200:8878", origin="https://198.120.0.200:8878")
        ok_https._prepare_request()
        self.assertEqual(ok_https._request_bytes, b"{}")

        # HTTPS 服务拒绝 http:// 或跨站 Origin
        for bad_origin in ("http://198.120.0.200:8878", "https://evil.example:8878"):
            bad = DummyHandler(tls_enabled=True, host="198.120.0.200:8878", origin=bad_origin)
            with self.assertRaises(ApiError) as ctx:
                bad._prepare_request()
            self.assertEqual(ctx.exception.status, 403)

    def test_wrap_http_server_tls_disabled_when_unset(self):
        class DummyServer:
            socket = object()

        srv = DummyServer()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_SSL_CERT, None)
            os.environ.pop(ENV_SSL_KEY, None)
            self.assertFalse(wrap_http_server_tls(srv))
            self.assertFalse(srv.tls_enabled)

    def test_workbench_links_follow_tls_and_forwarded_proto(self):
        from email.message import Message
        from types import SimpleNamespace
        from core.web_ux_api import workbench_links_payload

        def make_handler(*, tls_enabled=False, host="198.120.0.200:8878", forwarded_proto=None):
            headers = Message()
            headers["Host"] = host
            if forwarded_proto:
                headers["X-Forwarded-Proto"] = forwarded_proto
            return SimpleNamespace(
                server=SimpleNamespace(tls_enabled=tls_enabled),
                headers=headers,
            )

        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("SCADA_WEB_C_URL", "SCADA_WEB_S_URL", "SCADA_WEB_T_URL"):
                os.environ.pop(k, None)
            https_links = workbench_links_payload(make_handler(tls_enabled=True), "s")["links"]
            self.assertTrue(all(item["url"].startswith("https://198.120.0.200:") for item in https_links))

            http_links = workbench_links_payload(make_handler(tls_enabled=False), "s")["links"]
            self.assertTrue(all(item["url"].startswith("http://198.120.0.200:") for item in http_links))

            proxied = workbench_links_payload(
                make_handler(tls_enabled=False, host="[::1]:8878", forwarded_proto="https"), "s"
            )["links"]
            self.assertTrue(all(item["url"].startswith("https://[::1]:") for item in proxied))


if __name__ == "__main__":
    unittest.main()
