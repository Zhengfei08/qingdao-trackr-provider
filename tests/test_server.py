"""HTTP 层测试：鉴权、路由、错误码。"""

from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.trackr_provider.server import make_server  # noqa: E402

TOKEN = "test-token-abc123"


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = Settings(
            host="127.0.0.1",
            port=0,  # 由系统分配，避免端口冲突
            access_token=TOKEN,
            data_mode="sample",
            lines_file=str(ROOT / "data/qingdao_lines.json"),
        )
        cls.server = make_server(cls.settings)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _get(self, path: str, token: str | None = None):
        req = urllib.request.Request(self._url(path))
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        return urllib.request.urlopen(req, timeout=5)

    def _post(self, path: str, body: dict, token: str | None = TOKEN):
        req = urllib.request.Request(
            self._url(path),
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        return urllib.request.urlopen(req, timeout=5)

    # ---------- 鉴权 ----------

    def test_health_is_open(self):
        with self._get("/health") as r:
            data = json.loads(r.read())
            self.assertEqual(data["status"], "ok")

    def test_manifest_is_open(self):
        with self._get("/v1/manifest") as r:
            self.assertEqual(json.loads(r.read())["protocolVersion"], 1)

    def test_cities_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/v1/cities")
        self.assertEqual(ctx.exception.code, 401)

    def test_wrong_token_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/v1/cities", token="wrong")
        self.assertEqual(ctx.exception.code, 401)

    def test_correct_token_accepted(self):
        with self._get("/v1/cities", token=TOKEN) as r:
            self.assertEqual(json.loads(r.read()), ["370200"])

    # ---------- 路由 ----------

    def test_line_endpoint(self):
        with self._post("/v1/line", {"lineId": "qd-1-0", "targetOrder": 5}) as r:
            d = json.loads(r.read())
            self.assertEqual(d["line"]["name"], "1路")
            self.assertEqual(d["targetOrder"], 5)

    def test_line_missing_id_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/v1/line", {})
        self.assertEqual(ctx.exception.code, 400)

    def test_unknown_line_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/v1/line", {"lineId": "not-exist"})
        self.assertEqual(ctx.exception.code, 404)

    def test_nearby_missing_coords_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/v1/nearby", {"city": {}})
        self.assertEqual(ctx.exception.code, 400)

    def test_nearby_ok(self):
        with self._post("/v1/nearby", {"lat": 36.0805, "lng": 120.3298, "limit": 3}) as r:
            self.assertEqual(len(json.loads(r.read())), 3)

    def test_search_ok(self):
        with self._post("/v1/search", {"keyword": "1路"}) as r:
            self.assertTrue(json.loads(r.read())["lines"])

    def test_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/v1/nope", {})
        self.assertEqual(ctx.exception.code, 404)

    def test_empty_post_body_is_tolerated(self):
        # 空 body 不应 500
        req = urllib.request.Request(
            self._url("/v1/search"), data=b"", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(json.loads(r.read())["keyword"], "")
        except urllib.error.HTTPError as e:
            self.assertNotEqual(e.code, 500, "空 body 不应导致 500")

    def test_utf8_chinese_roundtrip(self):
        with self._post("/v1/search", {"keyword": "台东"}) as r:
            raw = r.read().decode("utf-8")
            self.assertIn("台东", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
