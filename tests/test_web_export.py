"""统一工作区文件导出 API（目录浏览、新建目录、原子保存与安全校验）单元测试。"""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from scdfe_c.web.server import make_server as make_c
from scdfe_s.web.server import make_server as make_s
from scdfe_t.web.server import make_server as make_t


@contextmanager
def running_server(factory):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        db_name = "scdfe_s.db" if factory is make_s else "scdfe_c.db"
        server = factory("127.0.0.1", 0, db_path=root / db_name, workspace_root=root)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield server, root
        finally:
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()


def request(server, path, *, method="GET", body=None):
    with closing(http.client.HTTPConnection(*server.server_address, timeout=5)) as conn:
        payload = json.dumps(body) if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        raw = resp.read()
        ctype = resp.getheader("Content-Type", "")
        if ctype.startswith("application/json"):
            return resp.status, json.loads(raw.decode("utf-8"))
        return resp.status, raw.decode("utf-8", errors="replace")


class WebExportTests(unittest.TestCase):
    def test_dirs_mkdir_save_overwrite_and_security_across_roles(self):
        for factory in (make_c, make_s, make_t):
            with self.subTest(role=factory.__module__), running_server(factory) as (server, root):
                # 1. 静态资源可正常访问
                for asset in ("/static/file-export.js", "/static/file-export.css"):
                    st, text = request(server, asset)
                    self.assertEqual(st, 200, asset)
                    self.assertTrue(len(text) > 100)

                # 2. 列出根目录 & 新建子目录
                st, listing = request(server, "/api/export/dirs")
                self.assertEqual(st, 200, listing)
                self.assertEqual(listing["dir"], "")
                self.assertIsNone(listing["parent"])

                st, mk = request(server, "/api/export/mkdir", method="POST", body={"dir": "", "name": "exports"})
                self.assertEqual(st, 201, mk)
                self.assertEqual(mk["dir"], "exports")

                st, listing2 = request(server, "/api/export/dirs")
                self.assertEqual(st, 200)
                self.assertIn("exports", listing2["dirs"])

                # 3. 保存文本文件（如 E 文件）
                st, saved = request(
                    server,
                    "/api/export/save",
                    method="POST",
                    body={
                        "dir": "exports/2026",
                        "filename": "station_1.e",
                        "content": "<RTU id=1>\nhello\n",
                        "encoding": "utf-8",
                    },
                )
                self.assertEqual(st, 200, saved)
                self.assertEqual(saved["relative_path"], "exports/2026/station_1.e")
                target = root / "exports" / "2026" / "station_1.e"
                self.assertTrue(target.is_file())
                self.assertEqual(target.read_text(encoding="utf-8"), "<RTU id=1>\nhello\n")

                # 4. 同名文件默认返回 409 file_exists，显式 overwrite=True 方可覆盖
                st, conflict = request(
                    server,
                    "/api/export/save",
                    method="POST",
                    body={"dir": "exports/2026", "filename": "station_1.e", "content": "v2"},
                )
                self.assertEqual(st, 409, conflict)
                self.assertEqual(conflict["error"]["code"], "file_exists")

                st, overwritten = request(
                    server,
                    "/api/export/save",
                    method="POST",
                    body={"dir": "exports/2026", "filename": "station_1.e", "content": "v2", "overwrite": True},
                )
                self.assertEqual(st, 200, overwritten)
                self.assertEqual(target.read_text(encoding="utf-8"), "v2")

                # 5. 保存 Base64 二进制文件（如 PDF / PNG）
                raw_bin = b"%PDF-1.4\n\x00\x01\x02demo"
                st, bin_saved = request(
                    server,
                    "/api/export/save",
                    method="POST",
                    body={
                        "dir": "exports",
                        "filename": "manual.pdf",
                        "content": base64.b64encode(raw_bin).decode("ascii"),
                        "encoding": "base64",
                    },
                )
                self.assertEqual(st, 200, bin_saved)
                self.assertEqual((root / "exports" / "manual.pdf").read_bytes(), raw_bin)

                # 6. 安全防护：拒绝路径穿越、绝对路径、系统目录与覆盖数据库文件
                for bad_body in (
                    {"dir": "../outside", "filename": "a.txt", "content": "x"},
                    {"dir": "C:/temp", "filename": "a.txt", "content": "x"},
                    {"dir": ".scdfe", "filename": "a.txt", "content": "x"},
                    {"dir": "exports", "filename": "scdfe_c.db", "content": "x"},
                    {"dir": "exports", "filename": "../escape.txt", "content": "x"},
                ):
                    st, err = request(server, "/api/export/save", method="POST", body=bad_body)
                    self.assertEqual(st, 400, msg=f"应拦截非法请求 {bad_body}，实际返回 {st} {err}")


if __name__ == "__main__":
    unittest.main()
