"""静态线路库：加载、索引、附近站检索。"""

from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass
from pathlib import Path

from ..engine.arrival import LineGeo, LineGeometryBuilder
from ..engine.geo import haversine_m


@dataclass
class StopRef:
    """站点在某条线路上的引用（同一个物理站可能被多条线经过）。"""

    stop_id: str
    name: str
    order: int
    lat: float
    lng: float
    line_id: str
    # 合并同一物理站后，指向其它线路上的别名 stopId
    physical_st_id: str | None = None


class LineLibrary:
    """线路库。线程安全（读多写少）。"""

    def __init__(self, path: Path, allow_placeholder: bool = True) -> None:
        self.path = path
        self.allow_placeholder = allow_placeholder
        self._lock = threading.RLock()
        self.lines: dict[str, dict] = {}
        self.geo: dict[str, LineGeo] = {}
        self.stop_index: dict[str, list[StopRef]] = {}
        self.all_stops: list[StopRef] = []
        self._loaded_at: float = 0.0
        self.load()

    # ---------- 加载 ----------

    def load(self) -> None:
        with self._lock:
            self.lines.clear()
            self.geo.clear()
            self.stop_index.clear()
            self.all_stops.clear()

            if not self.path.exists():
                return

            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for item in raw.get("lines", []):
                line_id = item.get("lineId")
                stops = item.get("stops") or []
                if not line_id or len(stops) < 2:
                    continue

                normalized = []
                for i, s in enumerate(sorted(stops, key=lambda x: x.get("order", 0)), start=1):
                    normalized.append(
                        {
                            "stopId": str(s.get("stopId") or f"{line_id}-{i}"),
                            "name": s.get("name") or f"站点{i}",
                            "order": i,
                            "lat": float(s.get("lat") or 0.0),
                            "lng": float(s.get("lng") or 0.0),
                            "physicalStId": s.get("physicalStId"),
                            "namesakeStId": s.get("namesakeStId"),
                        }
                    )

                # 坐标缺失兜底：全部缺失时用青岛市中心，否则用最近的有效点
                if self.allow_placeholder:
                    normalized = self._fill_missing_coords(normalized)

                item = dict(item)
                item["stops"] = normalized
                self.lines[line_id] = item
                self.geo[line_id] = LineGeometryBuilder.build(line_id, normalized)

                for s in normalized:
                    ref = StopRef(
                        stop_id=s["stopId"],
                        name=s["name"],
                        order=s["order"],
                        lat=s["lat"],
                        lng=s["lng"],
                        line_id=line_id,
                    )
                    self.stop_index.setdefault(s["stopId"], []).append(ref)
                    self.all_stops.append(ref)

            self._loaded_at = __import__("time").time()

    @staticmethod
    def _fill_missing_coords(stops: list[dict]) -> list[dict]:
        valid = [s for s in stops if s["lat"] and s["lng"]]
        if not valid:
            # 全部缺失：沿一条虚构的东西向直线铺开（仅用于联调，不代表真实位置）
            base_lat, base_lng = 36.0671, 120.3826
            for i, s in enumerate(stops):
                s["lat"] = round(base_lat + i * 0.004, 6)
                s["lng"] = round(base_lng + i * 0.006, 6)
            return stops

        for i, s in enumerate(stops):
            if s["lat"] and s["lng"]:
                continue
            # 取前后最近的有效点做线性插值
            prev = next((stops[j] for j in range(i - 1, -1, -1) if stops[j]["lat"]), None)
            nxt = next((stops[j] for j in range(i + 1, len(stops)) if stops[j]["lat"]), None)
            if prev and nxt:
                s["lat"] = round((prev["lat"] + nxt["lat"]) / 2, 6)
                s["lng"] = round((prev["lng"] + nxt["lng"]) / 2, 6)
            elif prev:
                s["lat"], s["lng"] = prev["lat"], prev["lng"]
            else:
                s["lat"], s["lng"] = nxt["lat"], nxt["lng"]  # type: ignore[index]
        return stops

    # ---------- 查询 ----------

    @property
    def is_empty(self) -> bool:
        return not self.lines

    @property
    def loaded_at(self) -> float:
        return self._loaded_at

    def get_line(self, line_id: str) -> dict | None:
        return self.lines.get(line_id)

    def get_geo(self, line_id: str) -> LineGeo | None:
        return self.geo.get(line_id)

    def search_lines(self, keyword: str, limit: int = 20) -> list[dict]:
        kw = (keyword or "").strip().lower()
        if not kw:
            return list(self.lines.values())[:limit]
        out = []
        for line in self.lines.values():
            name = (line.get("name") or "").lower()
            no = (line.get("lineNo") or "").lower()
            if kw in name or kw in no:
                out.append(line)
                continue
            # 站点名也能搜到线路
            if any(kw in (s["name"] or "").lower() for s in line["stops"]):
                out.append(line)
        return out[:limit]

    def search_stops(self, keyword: str, limit: int = 20) -> list[StopRef]:
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        seen: set[str] = set()
        out: list[StopRef] = []
        for ref in self.all_stops:
            if ref.stop_id in seen:
                continue
            if kw in (ref.name or "").lower():
                seen.add(ref.stop_id)
                out.append(ref)
                if len(out) >= limit:
                    break
        return out

    def nearby_stops(
        self, lat: float, lng: float, limit: int = 20, radius_m: float = 1500.0
    ) -> list[tuple[StopRef, int]]:
        """按距离返回附近站点。

        同一物理站（同名且相距 80 米内）即使在各线路上有不同 stopId，也只返回一条，
        避免 App 的附近站列表出现重复卡片。合并后在 `physical_st_id` 里记录其它别名。
        """
        raw: list[tuple[StopRef, int]] = []
        for ref in self.all_stops:
            if not ref.lat or not ref.lng:
                continue
            d = haversine_m(lat, lng, ref.lat, ref.lng)
            if d <= radius_m:
                raw.append((ref, int(d)))
        raw.sort(key=lambda x: x[1])

        merged: list[tuple[StopRef, int]] = []
        for ref, d in raw:
            dup = None
            for i, (kept, _kd) in enumerate(merged):
                if kept.name == ref.name and haversine_m(kept.lat, kept.lng, ref.lat, ref.lng) <= 80.0:
                    dup = i
                    break
            if dup is None:
                merged.append((ref, d))
            else:
                kept, kd = merged[dup]
                if kept.physical_st_id is None:
                    merged[dup] = (
                        StopRef(
                            stop_id=kept.stop_id,
                            name=kept.name,
                            order=kept.order,
                            lat=kept.lat,
                            lng=kept.lng,
                            line_id=kept.line_id,
                            physical_st_id=ref.stop_id,
                        ),
                        kd,
                    )
        return merged[:limit]

    def lines_at_all_aliases(self, stop_id: str) -> list[StopRef]:
        """把一个物理站的所有别名 stopId 的线路合并返回。

        别名判定：同名且相距 80 米内（各线路对同一物理站往往给不同 stopId）。
        """
        refs = list(self.stop_index.get(stop_id, []))
        if not refs:
            return refs

        primary = refs[0]
        seen = {r.line_id for r in refs}
        for ref in self.all_stops:
            if ref.line_id in seen:
                continue
            if ref.name != primary.name:
                continue
            if haversine_m(primary.lat, primary.lng, ref.lat, ref.lng) <= 80.0:
                refs.append(ref)
                seen.add(ref.line_id)
        return refs

    def lines_at_stop(self, stop_id: str) -> list[StopRef]:
        return self.stop_index.get(stop_id, [])

    def find_stop_ref(
        self, stop_id: str | None, stop_name: str | None, lat: float | None, lng: float | None
    ) -> StopRef | None:
        if stop_id:
            refs = self.stop_index.get(stop_id)
            if refs:
                return refs[0]
        if stop_name:
            for ref in self.all_stops:
                if ref.name == stop_name:
                    return ref
        if lat is not None and lng is not None:
            cands = self.nearby_stops(lat, lng, limit=1, radius_m=800)
            if cands:
                return cands[0][0]
        return None


def fuzzy_score(query: str, text: str) -> float:
    """简单的模糊打分，用于搜索结果排序。"""
    if not query or not text:
        return 0.0
    q = query.lower()
    t = text.lower()
    if t == q:
        return 1.0
    if t.startswith(q):
        return 0.85
    if q in t:
        return 0.6 + 0.3 * (len(q) / max(len(t), 1))
    return math.nan
