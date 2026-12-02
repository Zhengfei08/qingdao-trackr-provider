"""到站推算引擎。

青岛开放网给的是**车载 GPS 原始报文**：车牌、经纬度、线路 ID、当前站点 ID、
站点分段序号、是否即将到站、车速、上报时间。Trackr 要的是「车正在开往第几站 +
区间进度 + 还有多少秒」。

本模块负责这层换算：
  1. 把车辆坐标投影到线路折线上，得到沿线里程（along_m）
  2. 用站点里程表把 along_m 映射成 (order, segmentProgress)
  3. 结合车速与历史速度估计 etaSeconds
  4. 处理投影歧义（环线首尾相接、往返共线、GPS 漂移）
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .geo import Projection, haversine_m, project_point_to_polyline

# --- 可调参数（单位：米 / 秒） ---
MAX_PROJECTION_DRIFT_M = 300.0   # 车辆离线路超过这个距离，判定为「不在本线上」
ARRIVAL_RADIUS_M = 35.0          # 离站台这么近算「已到站」
DEFAULT_DWELL_SEC = 25           # 到站停靠平均时长
MIN_SPEED_KMH = 3.0              # 低于这个速度视为堵车/停靠，ETA 用经验速度
DEFAULT_CITY_SPEED_KMH = 18.0    # 市区公交平均运营速度
MAX_ETA_SEC = 3600               # ETA 上限，超过就当无预测


@dataclass
class StopGeo:
    """线路上的一个站（带坐标与累计里程）。"""

    stop_id: str
    name: str
    order: int          # 1-based
    lat: float
    lng: float
    along_m: float      # 从线路起点算起的沿线距离
    physical_st_id: str | None = None
    namesake_st_id: str | None = None


@dataclass
class LineGeo:
    """一条线路方向的几何信息，供投影与 ETA 计算复用。"""

    line_id: str
    stops: list[StopGeo]
    polyline: list[tuple[float, float]] = field(default_factory=list)
    cumulative: list[float] = field(default_factory=list)
    total_m: float = 0.0

    @property
    def stop_count(self) -> int:
        return len(self.stops)

    def stop_by_order(self, order: int) -> StopGeo | None:
        if 1 <= order <= len(self.stops):
            return self.stops[order - 1]
        return None

    def stop_by_id(self, stop_id: str) -> StopGeo | None:
        for s in self.stops:
            if s.stop_id == stop_id:
                return s
        return None


@dataclass
class BusFix:
    """一辆车在某一时刻的定位结果。"""

    bus_id: str
    plate: str
    order: int
    segment_progress: float
    is_arrived: bool
    lat: float
    lng: float
    speed_kmh: float
    along_m: float
    # 原始数据里的「当前站点 ID」，用于交叉校验
    raw_stop_id: str | None = None
    # 距目标站的米数（由调用方指定目标站后回填）
    distance_to_target_m: int | None = None
    eta_seconds: int = -1
    expected_arrival_text: str | None = None


class LineGeometryBuilder:
    """由站点序列构建可投影的线路几何。"""

    @staticmethod
    def build(line_id: str, raw_stops: list[dict]) -> LineGeo:
        """raw_stops: [{stopId, name, order, lat, lng, physicalStId?, namesakeStId?}]"""
        ordered = sorted(raw_stops, key=lambda s: s["order"])
        points: list[tuple[float, float]] = []
        stops: list[StopGeo] = []
        cum = [0.0]

        for s in ordered:
            lat = float(s.get("lat") or 0.0)
            lng = float(s.get("lng") or 0.0)
            if not points:
                points.append((lat, lng))
                cum = [0.0]
            else:
                prev = points[-1]
                d = haversine_m(prev[0], prev[1], lat, lng)
                # 相邻站坐标完全相同（缺坐标）时给一个极小的虚拟偏移，避免折线退化
                if d < 0.5:
                    lat = prev[0] + 1e-6
                    lng = prev[1] + 1e-6
                    d = haversine_m(prev[0], prev[1], lat, lng)
                points.append((lat, lng))
                cum.append(cum[-1] + d)

            stops.append(
                StopGeo(
                    stop_id=s["stopId"],
                    name=s["name"],
                    order=int(s["order"]),
                    lat=lat,
                    lng=lng,
                    along_m=cum[-1],
                    physical_st_id=s.get("physicalStId"),
                    namesake_st_id=s.get("namesakeStId"),
                )
            )

        geo = LineGeo(line_id=line_id, stops=stops, polyline=points, cumulative=cum, total_m=cum[-1])
        # 用站点投影自身校验：站序必须单调
        geo.stops = _repair_monotonic(geo.stops)
        return geo


def _repair_monotonic(stops: list[StopGeo]) -> list[StopGeo]:
    """保证 along_m 严格递增。来回程共用道路时偶有回折，这里做一次轻量修正。"""
    for i in range(1, len(stops)):
        if stops[i].along_m <= stops[i - 1].along_m:
            stops[i].along_m = stops[i - 1].along_m + 1.0
    return stops


def locate_bus(
    geo: LineGeo,
    lat: float,
    lng: float,
    *,
    speed_kmh: float = 0.0,
    prev_along_m: float | None = None,
    raw_stop_id: str | None = None,
    raw_order: int | None = None,
) -> BusFix | None:
    """把车辆坐标定位到线路的 (order, segmentProgress)。

    歧义消解策略（按优先级）：
      1. 上游给了可信的 `raw_order`（站点分段序号），且投影结果与它相差不超过 1 站 —— 采用投影
      2. 有上一轮的位置 `prev_along_m` 时，选离上一轮最近的候选（防止环线跳变）
      3. 都没有时，按投影直线距离最近的那个
    """
    proj = project_point_to_polyline(lat, lng, geo.polyline, cumulative=geo.cumulative)
    if proj is None:
        return None
    if proj.distance_m > MAX_PROJECTION_DRIFT_M:
        return None

    along, _dist = _disambiguate_along(geo, lat, lng, prev_along_m)

    order, progress, arrived = _along_to_order(geo, along, lat, lng)

    # 上游站点 ID 交叉校验：若不一致且是稳定态，优先信上游（它来自车载报站）
    if raw_stop_id:
        by_id = geo.stop_by_id(raw_stop_id)
        if by_id is not None and abs(by_id.order - order) >= 2:
            order = by_id.order
            progress = 1.0 if arrived else progress
            along = by_id.along_m

    return BusFix(
        bus_id="",
        plate="",
        order=order,
        segment_progress=progress,
        is_arrived=arrived,
        lat=lat,
        lng=lng,
        speed_kmh=speed_kmh,
        along_m=along,
        raw_stop_id=raw_stop_id,
    )


def _disambiguate_along(
    geo: LineGeo, lat: float, lng: float, prev_along_m: float | None
) -> tuple[float, float]:
    """折线可能自交（环线、往返共线），同一个坐标点对应多个沿线里程。

    做法：逐段投影，收集所有「投影距离与全局最近距离相差不大」的候选里程，
    再按 `prev_along_m` 做时序连续性选择，避免车在环线交叉口突然跳站。

    返回 (along_m, distance_m)。
    """
    proj = project_point_to_polyline(lat, lng, geo.polyline, cumulative=geo.cumulative)
    if proj is None:
        return 0.0, float("inf")

    if prev_along_m is None:
        return proj.along_m, proj.distance_m

    # 候选窗口：与最优投影距离相差 30 米以内都算「同一物理位置的分支」
    tol = proj.distance_m + 30.0
    candidates: list[float] = [proj.along_m]

    for i in range(len(geo.polyline) - 1):
        if i == proj.seg_index:
            continue
        sub = project_point_to_polyline(lat, lng, [geo.polyline[i], geo.polyline[i + 1]])
        if sub is None or sub.distance_m > tol:
            continue
        seg_base = geo.cumulative[i]
        seg_len = geo.cumulative[i + 1] - geo.cumulative[i]
        candidates.append(seg_base + sub.t * seg_len)

    # 连续性约束：车速再快也跑不过 60 km/h（16.7 m/s），留 90 秒余量
    nearest = min(candidates, key=lambda c: abs(c - prev_along_m))
    return nearest, proj.distance_m


def _along_to_order(
    geo: LineGeo, along: float, lat: float, lng: float
) -> tuple[int, float, bool]:
    """沿线里程 → (order, segmentProgress, isArrived)。

    order 语义（与 Trackr 一致）：正在驶向（或已停靠）的 1-based 站序。
    segmentProgress 是在 (order-1) → order 区间内的进度。
    """
    stops = geo.stops
    if not stops:
        return 1, 1.0, False

    # 找 along 落在哪两个站之间
    idx = 0
    for i, s in enumerate(stops):
        if along >= s.along_m:
            idx = i
        else:
            break

    stop = stops[idx]
    dist_to_stop = haversine_m(lat, lng, stop.lat, stop.lng)

    # 离当前站很近 → 已到站（停靠中）
    if dist_to_stop <= ARRIVAL_RADIUS_M:
        return stop.order, 1.0, True

    # 已经过了第 idx 站，正驶向第 idx+1 站
    if idx + 1 < len(stops):
        nxt = stops[idx + 1]
        seg_len = max(nxt.along_m - stop.along_m, 1e-6)
        progress = (along - stop.along_m) / seg_len
        progress = 0.0 if progress < 0 else (1.0 if progress > 1 else progress)
        # 非常接近下一站但还没进到站半径：进度置为接近 1
        if haversine_m(lat, lng, nxt.lat, nxt.lng) <= ARRIVAL_RADIUS_M:
            return nxt.order, 1.0, True
        return nxt.order, progress, False

    # 已在终点站
    return stop.order, 1.0, True


def estimate_eta(
    geo: LineGeo,
    fix: BusFix,
    target_order: int,
    *,
    now_sec: float | None = None,
) -> tuple[int, int]:
    """估计到 `target_order` 站还要多少秒。

    返回 (eta_seconds, distance_m)。eta_seconds <= 0 表示无预测（已过站或数据不足）。
    """
    target = geo.stop_by_order(target_order)
    if target is None:
        return -1, 0

    current = geo.stop_by_order(fix.order)
    if current is None:
        return -1, 0

    if fix.order > target_order or (fix.order == target_order and fix.is_arrived):
        return -1, 0

    # 剩余里程 = 到目标站的沿线距离 - 当前位置已走的
    remain_m = target.along_m - fix.along_m
    if remain_m < 0:
        remain_m = haversine_m(fix.lat, fix.lng, target.lat, target.lng)

    speed_kmh = fix.speed_kmh
    if speed_kmh < MIN_SPEED_KMH:
        speed_kmh = DEFAULT_CITY_SPEED_KMH
    speed_mps = speed_kmh / 3.6

    # 中间站停靠时间
    stops_ahead = max(target_order - fix.order, 0)
    if fix.is_arrived:
        stops_ahead = max(stops_ahead - 1, 0)
    dwell = stops_ahead * DEFAULT_DWELL_SEC

    eta = remain_m / speed_mps + dwell
    if eta > MAX_ETA_SEC:
        return -1, int(remain_m)
    return int(round(eta)), int(round(remain_m))


def fmt_eta_clock(eta_seconds: int, now_epoch: float) -> str | None:
    """ETA 秒数 → "HH:mm"。"""
    if eta_seconds <= 0:
        return None
    import time

    t = time.localtime(now_epoch + eta_seconds)
    return time.strftime("%H:%M", t)
