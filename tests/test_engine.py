"""到站推算引擎的单元测试。

运行：python -m pytest tests -q     （或 python tests/test_engine.py）
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.arrival import (  # noqa: E402
    LineGeometryBuilder,
    estimate_eta,
    locate_bus,
)
from src.engine.geo import gcj02_to_wgs84, haversine_m, wgs84_to_gcj02  # noqa: E402

# 一条笔直向北的 5 站测试线路，站距约 500 米
BASE_LAT, BASE_LNG = 36.0000, 120.0000
STOPS = [
    {"stopId": f"s{i}", "name": f"站{i}", "order": i, "lat": BASE_LAT + (i - 1) * 0.0045, "lng": BASE_LNG}
    for i in range(1, 6)
]


class GeoTest(unittest.TestCase):
    def test_haversine_zero(self):
        self.assertEqual(haversine_m(36.0, 120.0, 36.0, 120.0), 0.0)

    def test_haversine_known_distance(self):
        # 纬度差 0.009 度 ≈ 1000 米（青岛纬度附近）
        d = haversine_m(36.0, 120.0, 36.009, 120.0)
        self.assertAlmostEqual(d, 1000, delta=15)

    def test_gcj_roundtrip_within_one_meter(self):
        lat, lng = 36.0671, 120.3826
        g_lat, g_lng = wgs84_to_gcj02(lat, lng)
        self.assertNotAlmostEqual(g_lat, lat, places=4, msg="GCJ-02 应该发生偏移")
        b_lat, b_lng = gcj02_to_wgs84(g_lat, g_lng)
        self.assertLess(haversine_m(lat, lng, b_lat, b_lng), 1.0)

    def test_gcj_offshore_passthrough(self):
        # 中国范围外不偏移
        self.assertEqual(wgs84_to_gcj02(40.0, 0.0), (40.0, 0.0))


class LocateTest(unittest.TestCase):
    def setUp(self):
        self.geo = LineGeometryBuilder.build("t", STOPS)

    def test_geometry_built(self):
        self.assertEqual(len(self.geo.stops), 5)
        self.assertGreater(self.geo.total_m, 1500)

    def test_at_each_stop_is_arrived(self):
        for s in self.geo.stops:
            fix = locate_bus(self.geo, s.lat, s.lng, speed_kmh=15)
            self.assertIsNotNone(fix, f"第 {s.order} 站定位失败")
            self.assertEqual(fix.order, s.order, f"第 {s.order} 站站序判定错误")
            self.assertTrue(fix.is_arrived)

    def test_midway_progress_is_monotonic(self):
        a, b = self.geo.stops[1], self.geo.stops[2]
        progress = []
        for t in (0.1, 0.3, 0.5, 0.7, 0.9):
            lat = a.lat + (b.lat - a.lat) * t
            lng = a.lng + (b.lng - a.lng) * t
            fix = locate_bus(self.geo, lat, lng, speed_kmh=20)
            self.assertIsNotNone(fix)
            self.assertEqual(fix.order, b.order)
            self.assertFalse(fix.is_arrived)
            progress.append(fix.segment_progress)
        # 进度应随行驶单调递增
        self.assertEqual(progress, sorted(progress))
        self.assertAlmostEqual(progress[2], 0.5, delta=0.05)

    def test_far_off_route_is_rejected(self):
        fix = locate_bus(self.geo, 37.5, 121.5, speed_kmh=0)
        self.assertIsNone(fix, "离线路几十公里的点应被剔除")

    def test_moderate_drift_still_accepted(self):
        s = self.geo.stops[2]
        # 漂移约 100 米
        fix = locate_bus(self.geo, s.lat + 0.0009, s.lng, speed_kmh=0)
        self.assertIsNotNone(fix)


class EtaTest(unittest.TestCase):
    def setUp(self):
        self.geo = LineGeometryBuilder.build("t", STOPS)

    def test_eta_decreases_toward_target(self):
        target = 5
        a, b = self.geo.stops[0], self.geo.stops[1]
        etas = []
        for t in (0.0, 0.25, 0.5, 0.75):
            lat = a.lat + (b.lat - a.lat) * t
            fix = locate_bus(self.geo, lat, a.lng + (b.lng - a.lng) * t, speed_kmh=20)
            eta, _dist = estimate_eta(self.geo, fix, target)
            etas.append(eta)
        self.assertTrue(all(e > 0 for e in etas), f"ETA 应为正数：{etas}")
        self.assertGreater(etas[0], etas[-1])

    def test_eta_negative_after_passing_target(self):
        s = self.geo.stops[4]
        fix = locate_bus(self.geo, s.lat, s.lng, speed_kmh=10)
        eta, _ = estimate_eta(self.geo, fix, 2)
        self.assertLessEqual(eta, 0, "已过目标站时应返回无预测")

    def test_eta_uses_fallback_speed_when_stopped(self):
        s = self.geo.stops[0]
        fix = locate_bus(self.geo, s.lat, s.lng, speed_kmh=0.0)
        eta, dist = estimate_eta(self.geo, fix, 5)
        self.assertGreater(eta, 0, "静止时应使用经验速度而不是 0 速度")
        self.assertGreater(dist, 0)


class RobustnessTest(unittest.TestCase):
    def test_single_stop_line_returns_none(self):
        geo = LineGeometryBuilder.build("x", [{"stopId": "a", "name": "A", "order": 1, "lat": 36.0, "lng": 120.0}])
        self.assertIsNone(locate_bus(geo, 36.0, 120.0))

    def test_duplicate_coordinates_do_not_crash(self):
        stops = [
            {"stopId": "a", "name": "A", "order": 1, "lat": 36.0, "lng": 120.0},
            {"stopId": "b", "name": "B", "order": 2, "lat": 36.0, "lng": 120.0},
            {"stopId": "c", "name": "C", "order": 3, "lat": 36.01, "lng": 120.0},
        ]
        geo = LineGeometryBuilder.build("d", stops)
        self.assertEqual(len(geo.stops), 3)
        fix = locate_bus(geo, 36.005, 120.0)
        self.assertIsNotNone(fix)

    def test_along_is_monotonic(self):
        geo = LineGeometryBuilder.build("t", STOPS)
        alongs = [s.along_m for s in geo.stops]
        self.assertEqual(alongs, sorted(alongs))
        self.assertEqual(len(set(alongs)), len(alongs), "沿线里程不应重复")


if __name__ == "__main__":
    unittest.main(verbosity=2)
