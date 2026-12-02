"""Trackr 数据源协议 v1 的业务实现。

对应文档：https://github.com/5151561/Trackr/blob/main/docs/provider-api.md

设计要点：
  - 所有坐标一律 WGS-84
  - 站点 order 严格 1-based
  - LiveBus.order = 正在驶向（或已停靠）的站序；segmentProgress 是 (order-1)→order 的进度
  - 缺字段就用协议默认值，不多塞 App 不认识的字段
  - 所有方法无共享可变状态（除了车辆位置的时序记忆，已加锁），并发安全
"""

from __future__ import annotations

import threading
import time

from ..engine.arrival import LineGeo, estimate_eta, fmt_eta_clock, locate_bus
from ..engine.geo import haversine_m
from ..qdopen.client import QingdaoClient, RawBus, UpstreamError
from ..store.library import LineLibrary, StopRef, fuzzy_score

CITY_ADCODE = "370200"
CITY_NAME = "青岛"


class TransitService:
    """把线路库 + 上游车辆 + 推算引擎组装成协议响应。"""

    def __init__(self, library: LineLibrary, client: QingdaoClient | None, settings) -> None:
        self.library = library
        self.client = client
        self.settings = settings
        # 上一轮每辆车的沿线里程，用于抑制环线/往返的投影跳变
        self._prev_along: dict[str, dict[str, float]] = {}
        self._prev_lock = threading.Lock()

    # ================= 城市 =================

    def manifest(self) -> dict:
        return {
            "protocolVersion": 1,
            "name": "青岛公交（自建数据源）",
            "capabilities": {
                "nearby": True,
                "geocode": True,
                "timetable": False,
                "stopDetailIncludesBuses": True,
                "listAllLines": bool(self.library.lines),
                "cityReachability": False,
            },
        }

    def cities(self) -> list:
        # 标准简写：直接给 GB/T 2260 的 6 位 adcode，App 自己补城市名/省份
        return [CITY_ADCODE]

    def geocode(self, lat: float, lng: float) -> dict:
        if 35.35 <= lat <= 37.10 and 119.30 <= lng <= 121.10:
            return {"city": CITY_NAME}
        return {}

    # ================= 线路描述 =================

    def _line_direction(self, line: dict) -> dict:
        stops = line["stops"]
        return {
            "lineId": line["lineId"],
            "name": line.get("name") or line.get("lineNo") or "未知线路",
            "lineNo": line.get("lineNo", ""),
            "direction": int(line.get("direction", 0)),
            "startStop": stops[0]["name"] if stops else line.get("startStop", ""),
            "endStop": stops[-1]["name"] if stops else line.get("endStop", ""),
            "firstTime": line.get("firstTime", ""),
            "lastTime": line.get("lastTime", ""),
            "price": line.get("price", ""),
        }

    def _line_summary(self, line: dict) -> dict:
        return {
            "name": line.get("name") or line.get("lineNo") or "未知线路",
            "lineNo": line.get("lineNo", ""),
            "isSubway": False,
            "directions": [self._line_direction(line)],
        }

    def list_all_lines(self) -> list[dict]:
        return [self._line_summary(l) for l in self.library.lines.values()]

    def search(self, keyword: str) -> dict:
        kw = (keyword or "").strip()
        lines = [self._line_summary(l) for l in self.library.search_lines(kw, limit=30)]

        scored = []
        for ref in self.library.search_stops(kw, limit=60):
            s = fuzzy_score(kw, ref.name)
            if s == s:  # 排除 NaN
                scored.append((s, ref))
        scored.sort(key=lambda x: -x[0])

        stops_out = [self._nearby_stop(ref, None) for _, ref in scored[:20]]
        return {"keyword": kw, "lines": lines, "stops": stops_out}

    # ================= 车辆定位 =================

    def _fetch_raw_buses(self, line_id: str) -> tuple[list[RawBus], str | None]:
        if self.settings.data_mode == "live" and self.client is not None:
            try:
                all_buses = self.client.fetch_buses()
            except UpstreamError as e:
                return [], str(e)
            return [b for b in all_buses if _same_line(b.line_id, line_id)], None

        from ..store.sample import SampleBusSource

        return SampleBusSource.instance().buses_for(line_id, self.library), None

    def _locate(self, line_id: str) -> tuple[LineGeo | None, list[tuple[RawBus, object]], str | None]:
        """返回 (线路几何, [(原始车辆, BusFix)], 错误说明)。"""
        geo = self.library.get_geo(line_id)
        if geo is None:
            return None, [], None

        raws, err = self._fetch_raw_buses(line_id)

        with self._prev_lock:
            prev_map = dict(self._prev_along.get(line_id, {}))

        located: list[tuple[RawBus, object]] = []
        for raw in raws:
            key = raw.plate or f"{raw.lat:.5f},{raw.lng:.5f}"
            fix = locate_bus(
                geo,
                raw.lat,
                raw.lng,
                speed_kmh=raw.speed_kmh,
                prev_along_m=prev_map.get(key),
                raw_stop_id=raw.stop_id,
                raw_order=raw.stop_seq,
            )
            if fix is None:
                continue
            fix.bus_id = key
            fix.plate = raw.plate or key
            located.append((raw, fix))

        with self._prev_lock:
            bucket = self._prev_along.setdefault(line_id, {})
            for _raw, fix in located:
                bucket[fix.bus_id] = fix.along_m

        located.sort(key=lambda x: x[1].order)  # type: ignore[attr-defined]
        return geo, located, err

    def _live_bus(self, geo: LineGeo, fix, target_order: int, now: float) -> dict:
        eta, dist = estimate_eta(geo, fix, target_order)
        payload = {
            "busId": fix.bus_id,
            "plateOrFleetNo": fix.plate,
            "order": fix.order,
            "segmentProgress": round(float(fix.segment_progress), 3),
            "isArrived": bool(fix.is_arrived),
            "wgsLat": round(fix.lat, 6),
            "wgsLng": round(fix.lng, 6),
            "etaSeconds": eta,
            "capacityLevel": -1,
        }
        if dist:
            payload["distanceToTargetMeters"] = dist
        clock = fmt_eta_clock(eta, now)
        if clock:
            payload["expectedArrivalTimeText"] = clock
        # nextStopName 表示「车接下来要去哪」：已到站时是下一站，否则就是 order 对应站
        nxt_order = fix.order + 1 if fix.is_arrived else fix.order
        nxt = geo.stop_by_order(nxt_order)
        if nxt:
            payload["nextStopName"] = nxt.name
        return payload

    # ================= 线路详情 =================

    def line_detail(self, line_id: str, target_order: int | None, station_id: str | None) -> dict:
        line = self.library.get_line(line_id)
        geo, located, err = self._locate(line_id)
        if line is None or geo is None:
            raise KeyError(line_id)

        now = time.time()
        target = int(target_order or 0)
        if not target and station_id:
            ref = geo.stop_by_id(station_id)
            if ref:
                target = ref.order
        if target < 0 or target > geo.stop_count:
            target = 0

        buses_payload = [self._live_bus(geo, fix, target, now) for _raw, fix in located]

        if err:
            operating, desc = "NO_REALTIME", f"实时数据暂不可用：{err}"
        elif not buses_payload:
            operating, desc = "WAITING", "暂无在途车辆"
        else:
            operating, desc = "RUNNING", ""

        payload = {
            "line": self._line_direction(line),
            "stops": [
                {
                    "stopId": s.stop_id,
                    "name": s.name,
                    "order": s.order,
                    "wgsLat": round(s.lat, 6),
                    "wgsLng": round(s.lng, 6),
                    "physicalStId": s.physical_st_id,
                    "namesakeStId": s.namesake_st_id,
                }
                for s in geo.stops
            ],
            "buses": buses_payload,
            "operatingState": operating,
            "statusDescription": desc,
            "targetOrder": target,
        }

        reverse_id = line.get("reverseLineId")
        if reverse_id and self.library.get_line(reverse_id):
            payload["reverseDirection"] = self._line_direction(self.library.get_line(reverse_id))
        return payload

    # ================= 站点 =================

    def _nearby_stop(self, ref: StopRef, user: tuple[float, float] | None) -> dict:
        out = {
            "stopId": ref.stop_id,
            "name": ref.name,
            "wgsLat": round(ref.lat, 6),
            "wgsLng": round(ref.lng, 6),
            "isSubway": False,
            "lines": self._lines_status_at(ref.stop_id),
        }
        if user:
            out["distanceMeters"] = int(haversine_m(user[0], user[1], ref.lat, ref.lng))
        return out

    def _lines_status_at(self, stop_id: str) -> list[dict]:
        """该站途经线路的到站状态。

        stop_id 可能是某条线路上的别名，这里把所有别名线路合并，
        让一个物理站只出现一张卡片、卡片里列出全部途经线路。
        """
        refs = self.library.lines_at_all_aliases(stop_id)
        now = time.time()
        out: list[dict] = []
        seen_lines: set[str] = set()

        for ref in refs[:20]:
            if ref.line_id in seen_lines:
                continue
            seen_lines.add(ref.line_id)

            line = self.library.get_line(ref.line_id)
            geo, located, _err = self._locate(ref.line_id)
            if line is None or geo is None:
                continue

            # 只保留还没开过这一站的车，按站序排
            ahead = [
                fix for _raw, fix in located
                if fix.order < ref.order or (fix.order == ref.order and not fix.is_arrived)
            ]
            ahead.sort(key=lambda f: f.order)
            buses = [self._live_bus(geo, f, ref.order, now) for f in ahead[:3]]

            if not buses:
                status_text = "暂无来车"
            else:
                first = buses[0]
                eta = first.get("etaSeconds", -1)
                if first.get("isArrived"):
                    status_text = "已到站"
                elif isinstance(eta, int) and eta > 0:
                    remain = max(ref.order - first["order"], 0)
                    status_text = f"{remain} 站 · {max(eta // 60, 1)} 分钟"
                elif first["order"] == ref.order:
                    status_text = "即将到站"
                else:
                    status_text = f"距 {ref.order - first['order']} 站"

            out.append(
                {
                    "line": self._line_direction(line),
                    "targetOrder": ref.order,
                    "targetStopId": ref.stop_id,
                    "targetStopName": ref.name,
                    "statusText": status_text,
                    "approachingBuses": buses,
                }
            )
        return out

    def stop_detail(
        self,
        stop_id: str | None,
        stop_name: str | None,
        physical_st_id: str | None,
        namesake_st_id: str | None,
        station_lat: float | None,
        station_lng: float | None,
        user_lat: float | None,
        user_lng: float | None,
    ) -> list[dict]:
        user = (user_lat, user_lng) if user_lat is not None and user_lng is not None else None

        target_ids: list[str] = []
        for candidate in (stop_id, physical_st_id, namesake_st_id):
            if candidate and self.library.lines_at_stop(candidate) and candidate not in target_ids:
                target_ids.append(candidate)

        if not target_ids and stop_name:
            for ref in self.library.all_stops:
                if ref.name == stop_name and ref.stop_id not in target_ids:
                    target_ids.append(ref.stop_id)

        if not target_ids:
            ref = self.library.find_stop_ref(stop_id, stop_name, station_lat, station_lng)
            if ref:
                target_ids = [ref.stop_id]

        # 同一物理站的别名合并成一条，避免 App 里出现重复站台卡片
        out: list[dict] = []
        used: set[str] = set()
        for sid in target_ids[:8]:
            refs = self.library.lines_at_all_aliases(sid)
            if not refs:
                continue
            primary = refs[0]
            if primary.stop_id in used:
                continue
            used.add(primary.stop_id)
            item = self._nearby_stop(primary, user)
            # 把别名挂到 physicalStId，App 可据此理解这是同一物理站
            alias = next((r.stop_id for r in refs if r.stop_id != primary.stop_id), None)
            if alias:
                item["physicalStId"] = alias
            out.append(item)
        return out

    # ================= 附近 =================

    def nearby(self, lat: float, lng: float, limit: int) -> list[dict]:
        limit = max(1, min(int(limit or 20), 50))
        user = (lat, lng)
        return [self._nearby_stop(ref, user) for ref, _d in self.library.nearby_stops(lat, lng, limit=limit)]


def _same_line(upstream_line_id: str, our_line_id: str) -> bool:
    """把上游线路 ID 对到本地线路 ID。

    本地 ID 形如 `qd-1-0`；上游可能给 `1`、`1路`、`qd-1-0` 等。
    """
    if not upstream_line_id:
        return False
    a = upstream_line_id.strip()
    if a == our_line_id:
        return True
    parts = our_line_id.split("-")
    if len(parts) >= 3:
        no = parts[1]
        if a in (no, f"{no}路"):
            return True
    return False
