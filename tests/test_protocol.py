"""协议层测试：验证响应 JSON 的字段与取值符合 Trackr 数据源协议 v1。

对应 https://github.com/5151561/Trackr/blob/main/docs/provider-api.md
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.store.library import LineLibrary  # noqa: E402
from src.trackr_provider.service import TransitService  # noqa: E402

CITY = {"cityId": "370200", "cityName": "青岛", "adcode": "370200"}


def _service() -> TransitService:
    settings = Settings(data_mode="sample", lines_file=str(ROOT / "data/qingdao_lines.json"))
    lib = LineLibrary(settings.lines_path())
    return TransitService(lib, None, settings)


class ManifestTest(unittest.TestCase):
    def test_manifest_shape(self):
        m = _service().manifest()
        self.assertEqual(m["protocolVersion"], 1)
        caps = m["capabilities"]
        for key in ("nearby", "geocode", "timetable", "stopDetailIncludesBuses",
                    "listAllLines", "cityReachability"):
            self.assertIn(key, caps, f"manifest 缺少能力项 {key}")

    def test_cities_are_adcodes(self):
        cities = _service().cities()
        self.assertIn("370200", cities)
        self.assertTrue(all(isinstance(c, str) and len(c) == 6 for c in cities))


class LineDetailTest(unittest.TestCase):
    def setUp(self):
        self.svc = _service()

    def test_required_fields(self):
        d = self.svc.line_detail("qd-1-0", target_order=7, station_id=None)
        for key in ("line", "stops", "buses", "operatingState", "targetOrder"):
            self.assertIn(key, d)

        line = d["line"]
        for key in ("lineId", "name", "startStop", "endStop"):
            self.assertTrue(line.get(key), f"line 缺少 {key}")

        # 站序严格 1-based 且连续
        orders = [s["order"] for s in d["stops"]]
        self.assertEqual(orders, list(range(1, len(orders) + 1)))

        self.assertEqual(d["targetOrder"], 7)

    def test_operating_state_is_enum_name(self):
        d = self.svc.line_detail("qd-1-0", target_order=1, station_id=None)
        self.assertIn(
            d["operatingState"],
            {"RUNNING", "WAITING", "SUSPENDED", "ENDED", "NO_REALTIME"},
        )

    def test_bus_fields_within_range(self):
        d = self.svc.line_detail("qd-1-0", target_order=15, station_id=None)
        n = len(d["stops"])
        for bus in d["buses"]:
            self.assertTrue(bus["busId"])
            self.assertTrue(bus["plateOrFleetNo"])
            self.assertGreaterEqual(bus["order"], 1)
            self.assertLessEqual(bus["order"], n, "order 超出站点范围")
            self.assertGreaterEqual(bus["segmentProgress"], 0.0)
            self.assertLessEqual(bus["segmentProgress"], 1.0)
            self.assertIsInstance(bus["etaSeconds"], int)
            # 坐标必须是有效数值（WGS-84）
            self.assertNotEqual(bus["wgsLat"], 0.0)
            self.assertNotEqual(bus["wgsLng"], 0.0)

    def test_unknown_line_raises(self):
        with self.assertRaises(KeyError):
            self.svc.line_detail("nope", None, None)

    def test_target_from_station_id(self):
        d = self.svc.line_detail("qd-1-0", target_order=None, station_id="1-05")
        self.assertEqual(d["targetOrder"], 5)


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.svc = _service()

    def test_search_line_by_name(self):
        r = self.svc.search("1路")
        self.assertEqual(r["keyword"], "1路")
        self.assertTrue(any(l["name"] == "1路" for l in r["lines"]))

    def test_search_stop_returns_lines_status(self):
        r = self.svc.search("台东")
        self.assertTrue(r["stops"], "应该能搜到台东站")
        st = r["stops"][0]
        self.assertEqual(st["name"], "台东")
        self.assertTrue(st["lines"], "站点应带途经线路状态")
        first = st["lines"][0]
        for key in ("line", "targetOrder", "targetStopId", "targetStopName", "statusText"):
            self.assertIn(key, first)

    def test_empty_keyword_does_not_crash(self):
        r = self.svc.search("")
        self.assertEqual(r["keyword"], "")

    def test_no_match_returns_empty(self):
        r = self.svc.search("不存在的线路xyz")
        self.assertEqual(r["lines"], [])
        self.assertEqual(r["stops"], [])


class StopTest(unittest.TestCase):
    def setUp(self):
        self.svc = _service()

    def test_nearby_returns_sorted_by_distance(self):
        stops = self.svc.nearby(36.0805, 120.3298, 10)
        self.assertTrue(stops)
        dists = [s["distanceMeters"] for s in stops]
        self.assertEqual(dists, sorted(dists), "附近站应按距离升序")

    def test_nearby_merges_same_physical_stop(self):
        stops = self.svc.nearby(36.0805, 120.3298, 10)
        taidong = [s for s in stops if s["name"] == "台东"]
        self.assertEqual(len(taidong), 1, "同一物理站不应重复出现")
        self.assertGreaterEqual(len(taidong[0]["lines"]), 1)
        # 台东同时被 1 路和 26 路经过，应合并显示
        names = {l["line"]["name"] for l in taidong[0]["lines"]}
        self.assertIn("1路", names)
        self.assertIn("26路", names)

    def test_stop_detail_by_id(self):
        items = self.svc.stop_detail("1-07", None, None, None, None, None, 36.0805, 120.3298)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "台东")
        self.assertIsNotNone(items[0]["distanceMeters"])

    def test_stop_detail_by_name(self):
        items = self.svc.stop_detail(None, "台东", None, None, None, None, None, None)
        self.assertTrue(items)
        self.assertEqual(items[0]["name"], "台东")

    def test_stop_detail_unknown_returns_empty(self):
        items = self.svc.stop_detail("zzz", None, None, None, None, None, None, None)
        self.assertEqual(items, [])

    def test_approaching_buses_before_target(self):
        """一起等场景：返回的车必须还没到目标站。"""
        items = self.svc.stop_detail("1-10", None, None, None, None, None, None, None)
        for status in items[0]["lines"]:
            for bus in status["approachingBuses"]:
                self.assertLessEqual(bus["order"], status["targetOrder"])


class GeocodeTest(unittest.TestCase):
    def test_inside_qingdao(self):
        self.assertEqual(_service().geocode(36.08, 120.32).get("city"), "青岛")

    def test_outside_returns_empty(self):
        self.assertEqual(_service().geocode(39.9, 116.4), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
