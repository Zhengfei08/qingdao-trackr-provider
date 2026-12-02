"""青岛开放网客户端测试：鉴权头、字段映射、异常处理。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.qdopen.client import QingdaoClient, UpstreamError  # noqa: E402


class SignatureTest(unittest.TestCase):
    def test_headers_present(self):
        c = QingdaoClient("cid123", "secret", "https://example.com/api")
        h = c._sign_headers()
        for key in ("X-Client-Id", "X-Timestamp", "X-Nonce", "X-Signature"):
            self.assertIn(key, h)
        self.assertEqual(h["X-Client-Id"], "cid123")

    def test_timestamp_is_millis(self):
        c = QingdaoClient("cid", "secret", "https://example.com")
        h = c._sign_headers()
        ts = int(h["X-Timestamp"])
        self.assertGreater(ts, 1_600_000_000_000, "时间戳应为毫秒级")

    def test_signature_matches_hmac_sha256(self):
        c = QingdaoClient("cid", "sekret", "https://example.com")
        h = c._sign_headers()
        raw = f"cid{h['X-Timestamp']}{h['X-Nonce']}"
        expect = base64.b64encode(
            hmac.new(b"sekret", raw.encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(h["X-Signature"], expect)

    def test_nonce_is_random(self):
        c = QingdaoClient("cid", "s", "https://example.com")
        self.assertNotEqual(c._sign_headers()["X-Nonce"], c._sign_headers()["X-Nonce"])


class ParseTest(unittest.TestCase):
    def setUp(self):
        self.c = QingdaoClient("cid", "s", "https://example.com")

    def test_parse_wrapped_data_array(self):
        body = json.dumps(
            {
                "code": 0,
                "data": [
                    {
                        "cph": "鲁B12345",
                        "wd": "36.0805",
                        "jd": "120.3298",
                        "线路ID": "1",
                        "当前车速（km/h）": "22.5",
                        "站点分段序号": "7",
                    }
                ],
            }
        )
        buses = self.c._parse(body)
        self.assertEqual(len(buses), 1)
        b = buses[0]
        self.assertEqual(b.plate, "鲁B12345")
        self.assertAlmostEqual(b.lat, 36.0805)
        self.assertAlmostEqual(b.lng, 120.3298)
        self.assertEqual(b.line_id, "1")
        self.assertAlmostEqual(b.speed_kmh, 22.5)
        self.assertEqual(b.stop_seq, 7)

    def test_parse_bare_array(self):
        body = json.dumps([{"cph": "鲁B1", "wd": 36.0, "jd": 120.0, "线路ID": "2"}])
        self.assertEqual(len(self.c._parse(body)), 1)

    def test_skip_invalid_coords(self):
        body = json.dumps(
            [
                {"cph": "A", "wd": "0", "jd": "0", "线路ID": "1"},
                {"cph": "B", "wd": "abc", "jd": "120", "线路ID": "1"},
                {"cph": "C", "线路ID": "1"},
                {"cph": "D", "wd": "36.1", "jd": "120.1", "线路ID": "1"},
            ]
        )
        buses = self.c._parse(body)
        self.assertEqual(len(buses), 1, "只有坐标有效的车应被保留")
        self.assertEqual(buses[0].plate, "D")

    def test_parse_non_json_raises(self):
        with self.assertRaises(UpstreamError):
            self.c._parse("<html>502 Bad Gateway</html>")

    def test_parse_missing_array_raises(self):
        with self.assertRaises(UpstreamError):
            self.c._parse(json.dumps({"code": 0, "message": "ok"}))

    def test_gcj_conversion_applied(self):
        c = QingdaoClient("cid", "s", "https://example.com", coord_system="gcj02")
        # 36.0815,120.3341 是青岛某点的 GCJ-02 值，转成 WGS 后纬度应更小
        body = json.dumps([{"cph": "A", "wd": "36.0815", "jd": "120.3341", "线路ID": "1"}])
        b = c._parse(body)[0]
        self.assertLess(b.lat, 36.0815, "GCJ-02 转 WGS-84 后纬度应变小")
        self.assertLess(b.lng, 120.3341, "GCJ-02 转 WGS-84 后经度应变小")

    def test_time_parse_millis(self):
        body = json.dumps([{"cph": "A", "wd": "36.0", "jd": "120.0", "线路ID": "1",
                            "sjsbsj": "1796201814141"}])
        b = self.c._parse(body)[0]
        self.assertIsNotNone(b.reported_at)
        self.assertGreater(b.reported_at, 1_600_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
