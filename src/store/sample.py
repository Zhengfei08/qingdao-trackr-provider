"""示例车辆数据源（sample 模式）。

在拿到青岛开放网授权之前，用它在本地复现"车在线上跑"的效果，
把 Trackr 的全部页面链路打通。**这不是真实数据，坐标沿线路匀速推进生成。**

一旦 `.env` 里配好 QINGDAO_CLIENT_ID 且 TRACKR_DATA_MODE=live，
这个模块就不再被调用。
"""

from __future__ import annotations

import math
import threading
import time

from ..qdopen.client import RawBus
from ..store.library import LineLibrary

# 每线投放的车辆数与发车间隔（仅用于演示）
VEHICLES_PER_LINE = 3


class SampleBusSource:
    _instance: "SampleBusSource | None" = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        # line_id -> [(车牌, 初始相位)]
        self._seeds: dict[str, list[tuple[str, float]]] = {}

    @classmethod
    def instance(cls) -> "SampleBusSource":
        with cls._lock:
            if cls._instance is None:
                cls._instance = SampleBusSource()
            return cls._instance

    def _seed_for(self, line_id: str, line_no: str) -> list[tuple[str, float]]:
        if line_id not in self._seeds:
            seeds = []
            for i in range(VEHICLES_PER_LINE):
                plate = f"鲁B{line_no}{i + 1:02d}"
                phase = i / VEHICLES_PER_LINE
                seeds.append((plate, phase))
            self._seeds[line_id] = seeds
        return self._seeds[line_id]

    def buses_for(self, line_id: str, library: LineLibrary) -> list[RawBus]:
        geo = library.get_geo(line_id)
        line = library.get_line(line_id)
        if geo is None or line is None or len(geo.stops) < 2:
            return []

        now = time.time()
        # 全程约 42 分钟跑完一圈，速度用市区平均 18 km/h 折算
        total = max(geo.total_m, 1.0)
        speed_kmh = 18.0
        speed_mps = speed_kmh / 3.6
        loop_sec = total / speed_mps

        line_no = line.get("lineNo") or "0"
        out: list[RawBus] = []

        for plate, phase in self._seed_for(line_id, line_no):
            frac = ((now / loop_sec) + phase) % 1.0
            along = frac * total
            lat, lng = _point_at_along(geo, along)
            out.append(
                RawBus(
                    plate=plate,
                    lat=lat,
                    lng=lng,
                    line_id=line_no,
                    speed_kmh=speed_kmh,
                    stop_id=None,
                    stop_seq=None,
                    reported_at=now,
                )
            )
        return out


def _point_at_along(geo, along: float) -> tuple[float, float]:
    """按沿线里程插值出坐标。"""
    stops = geo.stops
    if not stops:
        return 0.0, 0.0
    if len(stops) == 1:
        return stops[0].lat, stops[0].lng

    # 找到 along 落在哪两个站之间
    prev = stops[0]
    for s in stops[1:]:
        if along <= s.along_m:
            span = max(s.along_m - prev.along_m, 1e-6)
            t = (along - prev.along_m) / span
            t = max(0.0, min(1.0, t))
            return (
                prev.lat + (s.lat - prev.lat) * t,
                prev.lng + (s.lng - prev.lng) * t,
            )
        prev = s
    # 超出末站，停在终点
    _ = math
    return stops[-1].lat, stops[-1].lng
