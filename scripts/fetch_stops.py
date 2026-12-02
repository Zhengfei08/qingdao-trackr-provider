"""从公开地图服务拉取青岛公交站点坐标，生成静态线路库。

用法：
    python scripts/fetch_stops.py --out data/qingdao_lines.json

数据来源说明：
  - 站点序列（名称与顺序）来自公开的公交线路资料
  - 站点坐标通过地图服务的地理编码/POI 检索获得，属于地图服务商的公开 POI 数据
  - 该脚本只做一次性离线生成，运行时不依赖任何外部地图服务

注意：生成的坐标是 GCJ-02（国内地图服务坐标），脚本会统一转换成 WGS-84
后落盘，因为 Trackr 协议要求 WGS-84。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from engine.geo import gcj02_to_wgs84  # noqa: E402

AMAP_TEXT_URL = "https://restapi.amap.com/v3/place/text"

# 青岛几条有代表性的线路（名称与站序来自公开线路资料）
LINES = [
    {
        "lineName": "1路",
        "lineNo": "1",
        "city": "青岛",
        "startStop": "四方",
        "endStop": "湖北路",
        "firstTime": "04:40",
        "lastTime": "22:30",
        "price": "1元",
        "stops": [
            "四方", "嘉定路", "小村庄", "抚顺路", "海泊桥", "威海路", "台东",
            "延安二路", "延安路", "大连路", "齐东路", "莱芜二路", "青医附院",
            "大学路", "湖北路",
        ],
    },
    {
        "lineName": "26路",
        "lineNo": "26",
        "city": "青岛",
        "startStop": "台东",
        "endStop": "青岛火车站",
        "firstTime": "05:00",
        "lastTime": "22:00",
        "price": "1元",
        "stops": [
            "台东", "威海路", "海泊桥", "抚顺路", "小村庄", "嘉定路", "人民路",
            "四方", "沧口路", "振华路", "永平路", "书院路", "李村", "青峰路",
            "青岛火车站",
        ],
    },
    {
        "lineName": "31路",
        "lineNo": "31",
        "city": "青岛",
        "startStop": "团岛",
        "endStop": "青岛火车站",
        "firstTime": "05:10",
        "lastTime": "22:20",
        "price": "1元",
        "stops": [
            "团岛", "西镇", "云南路", "栈桥", "中山路", "安徽路",
            "湖北路", "青岛火车站",
        ],
    },
    {
        "lineName": "223路",
        "lineNo": "223",
        "city": "青岛",
        "startStop": "山东路",
        "endStop": "薛家岛公交枢纽站",
        "firstTime": "05:30",
        "lastTime": "21:30",
        "price": "1元",
        "stops": [
            "山东路", "香港中路", "福州路", "辛家庄", "麦岛", "石老人",
            "沙子口", "王哥庄", "薛家岛公交枢纽站",
        ],
    },
]

CITY_CENTER = {"青岛": (36.0671, 120.3826)}


def amap_lookup(key: str, city: str, name: str, keywords_extra: str = "公交站") -> tuple[float, float] | None:
    """在地图服务里查一个公交站，返回 GCJ-02 坐标。"""
    params = {
        "key": key,
        "keywords": f"{name}{keywords_extra}",
        "types": "150700",  # 公交车站
        "city": city,
        "citylimit": "true",
        "offset": "5",
        "page": "1",
        "extensions": "base",
    }
    url = AMAP_TEXT_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "trackr-provider-fetch/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"    ! 请求失败 {name}: {e}", file=sys.stderr)
        return None

    if data.get("status") != "1":
        print(f"    ! 接口返回异常 {name}: {data.get('info')}", file=sys.stderr)
        return None

    pois = data.get("pois") or []
    for poi in pois:
        loc = poi.get("location") or ""
        if "," in loc:
            lng_s, lat_s = loc.split(",", 1)
            try:
                return float(lat_s), float(lng_s)
            except ValueError:
                continue
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default="", help="地图服务 Web 服务 Key")
    ap.add_argument("--out", default="data/qingdao_lines.json")
    ap.add_argument("--interval", type=float, default=0.25, help="每次请求间隔秒数")
    args = ap.parse_args()

    if not args.key:
        print("需要提供 --key（地图服务 Web 服务 Key）。", file=sys.stderr)
        return 2

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    result = {
        "_meta": {
            "city": "青岛",
            "adcode": "370200",
            "coordSystem": "WGS-84",
            "generatedBy": "scripts/fetch_stops.py",
            "note": "站点顺序来自公开线路资料；坐标经地图服务 POI 检索后转换为 WGS-84",
        },
        "lines": [],
    }

    for spec in LINES:
        city = spec["city"]
        print(f"处理 {spec['lineName']} ...")
        stops = []
        for idx, stop_name in enumerate(spec["stops"], start=1):
            loc = amap_lookup(args.key, city, stop_name)
            if loc is None:
                print(f"    - 第 {idx} 站 {stop_name}: 未找到，跳过", file=sys.stderr)
                time.sleep(args.interval)
                continue
            lat_wgs, lng_wgs = gcj02_to_wgs84(loc[0], loc[1])
            stops.append(
                {
                    "stopId": f"{spec['lineNo']}-{idx}",
                    "name": stop_name,
                    "order": len(stops) + 1,
                    "lat": round(lat_wgs, 6),
                    "lng": round(lng_wgs, 6),
                }
            )
            print(f"    ✓ {idx}. {stop_name}  {lat_wgs:.5f},{lng_wgs:.5f}")
            time.sleep(args.interval)

        if len(stops) < 2:
            print(f"  {spec['lineName']} 有效站点不足，跳过", file=sys.stderr)
            continue

        direction = {
            "lineId": f"qd-{spec['lineNo']}-0",
            "name": spec["lineName"],
            "lineNo": spec["lineNo"],
            "direction": 0,
            "startStop": stops[0]["name"],
            "endStop": stops[-1]["name"],
            "firstTime": spec["firstTime"],
            "lastTime": spec["lastTime"],
            "price": spec["price"],
            "stops": stops,
        }
        result["lines"].append(direction)

    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n写入 {out_path}，共 {len(result['lines'])} 条线路")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
