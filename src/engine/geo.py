"""地理计算工具：坐标系转换、距离、点到线段的投影。

Trackr 协议要求**全部使用 WGS-84**。青岛开放网返回的 GPS 数据通常也是 WGS-84
（车载 GPS 设备原始输出），但部分运营商会上报 GCJ-02。这里提供双向转换，
由配置 `QINGDAO_COORD_SYSTEM` 决定是否需要转换。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6371008.8

# GCJ-02 加密参数
_A = 6378245.0
_EE = 0.00669342162296594323


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """两点间大圆距离（米）。"""
    if lat1 == lat2 and lng1 == lng2:
        return 0.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


def _out_of_china(lat: float, lng: float) -> bool:
    return not (73.66 < lng < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    if _out_of_china(lat, lng):
        return lat, lng
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * math.pi)
    dlng = (dlng * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return lat + dlat, lng + dlng


def gcj02_to_wgs84(lat: float, lng: float) -> tuple[float, float]:
    """GCJ-02 转 WGS-84，用一次迭代逼近（误差 < 1 米）。"""
    if _out_of_china(lat, lng):
        return lat, lng
    dlat, dlng = wgs84_to_gcj02(lat, lng)
    return lat - (dlat - lat), lng - (dlng - lng)


@dataclass(frozen=True)
class Projection:
    """把点投影到折线上的结果。"""

    seg_index: int        # 落在第几段（0-based，连接 pts[i] 与 pts[i+1]）
    t: float              # 该段内的插值比例 [0,1]
    distance_m: float     # 点到折线的垂直距离（米）
    along_m: float        # 从折线起点算起的沿线累计距离（米）


def project_point_to_polyline(
    lat: float,
    lng: float,
    points: list[tuple[float, float]],
    *,
    cumulative: list[float] | None = None,
) -> Projection | None:
    """把 (lat,lng) 投影到折线上，返回最近的那一段。

    在局地平面近似（青岛范围内误差可忽略）下计算，避免逐点大圆公式的性能开销。
    """
    if len(points) < 2:
        return None

    # 以查询点为原点做局地平面投影，单位米
    cos_lat = math.cos(math.radians(lat))
    m_per_deg_lat = 111320.0
    m_per_deg_lng = 111320.0 * cos_lat

    px = 0.0
    py = 0.0

    best: Projection | None = None
    base_along = 0.0

    for i in range(len(points) - 1):
        lat1, lng1 = points[i]
        lat2, lng2 = points[i + 1]
        ax = (lng1 - lng) * m_per_deg_lng
        ay = (lat1 - lat) * m_per_deg_lat
        bx = (lng2 - lng) * m_per_deg_lng
        by = (lat2 - lat) * m_per_deg_lat

        dx = bx - ax
        dy = by - ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq <= 1e-9:
            # 重复点，退化成点距离
            t = 0.0
        else:
            # 求原点在 AB 上的投影参数
            t = -(ax * dx + ay * dy) / seg_len_sq
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)

        # 投影点坐标（相对原点）
        cx = ax + t * dx
        cy = ay + t * dy
        dist = math.hypot(cx, cy)

        if cumulative is not None:
            seg_len = cumulative[i + 1] - cumulative[i]
        else:
            seg_len = math.hypot(dx, dy)

        along = base_along + t * seg_len
        base_along += seg_len

        if best is None or dist < best.distance_m:
            best = Projection(seg_index=i, t=t, distance_m=dist, along_m=along)

    _ = (px, py)
    return best


def build_cumulative(points: list[tuple[float, float]]) -> list[float]:
    """计算折线各顶点的累计距离。"""
    cum = [0.0]
    for i in range(1, len(points)):
        cum.append(cum[-1] + haversine_m(points[i - 1][0], points[i - 1][1], points[i][0], points[i][1]))
    return cum


def bbox(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    """返回 (min_lat, min_lng, max_lat, max_lng)。"""
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    return min(lats), min(lngs), max(lats), max(lngs)
