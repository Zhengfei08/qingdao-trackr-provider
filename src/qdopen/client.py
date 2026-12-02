"""青岛公共数据开放网客户端。

鉴权（山东省各市开放网通用规范）：
    X-Client-Id  : 用户中心「我的令牌」里的 Client-Id
    X-Timestamp  : 当前毫秒时间戳（10 分钟内有效）
    X-Nonce      : 调用方生成的随机数
    X-Signature  : Base64(HmacSHA256(clientId + timestamp + nonce, 密钥))

字段映射（公交实时定位信息数据集）：
    上游字段       → 用途
    cph            → 车牌号
    jd / wd        → 经度 / 纬度
    线路ID          → 线路标识
    当前站点ID      → 站序交叉校验
    站点分段序号    → 站序参考
    当前车速（km/h）→ ETA 计算
    sjsbsj         → 数据上报时间（判断数据新鲜度）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field


class UpstreamError(RuntimeError):
    """上游调用失败。会带上可读原因，便于在 App 端排查。"""


@dataclass
class RawBus:
    """上游一辆车的原始状态（已做字段归一）。"""

    plate: str
    lat: float
    lng: float
    line_id: str
    speed_kmh: float = 0.0
    stop_id: str | None = None
    stop_seq: int | None = None
    reported_at: float | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class _CacheEntry:
    at: float
    payload: list[RawBus]


class QingdaoClient:
    """带鉴权、缓存与错误处理的青岛开放网客户端。"""

    def __init__(
        self,
        client_id: str,
        secret: str,
        api_url: str,
        *,
        coord_system: str = "wgs84",
        cache_sec: float = 8.0,
        timeout: float = 12.0,
    ) -> None:
        self.client_id = client_id
        self.secret = secret
        self.api_url = api_url
        self.coord_system = coord_system.lower()
        self.cache_sec = max(cache_sec, 0.0)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cache: _CacheEntry | None = None
        self._last_error: str | None = None

    # ---------- 鉴权 ----------

    def _sign_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        nonce = "".join(random.choices(string.ascii_letters + string.digits, k=16))
        raw = f"{self.client_id}{ts}{nonce}"
        sig = base64.b64encode(
            hmac.new(self.secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        headers = {
            "X-Client-Id": self.client_id,
            "X-Timestamp": ts,
            "X-Nonce": nonce,
            "X-Signature": sig,
            "Accept": "application/json",
            "User-Agent": "trackr-qingdao-provider/1.0",
        }
        if extra:
            headers.update(extra)
        return headers

    # ---------- 调用 ----------

    def fetch_buses(self, *, params: dict[str, str] | None = None, force: bool = False) -> list[RawBus]:
        """拉取全量在途车辆。带进程内缓存，避免 App 高频轮询打爆上游。"""
        with self._lock:
            now = time.time()
            if not force and self._cache and now - self._cache.at < self.cache_sec:
                return self._cache.payload

        url = self.api_url
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)

        req = urllib.request.Request(url, headers=self._sign_headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            msg = f"上游返回 HTTP {e.code}：{detail or e.reason}"
            with self._lock:
                self._last_error = msg
            raise UpstreamError(msg) from e
        except Exception as e:  # noqa: BLE001
            msg = f"上游请求失败：{e}"
            with self._lock:
                self._last_error = msg
            raise UpstreamError(msg) from e

        buses = self._parse(body)
        with self._lock:
            self._cache = _CacheEntry(at=time.time(), payload=buses)
            self._last_error = None
        return buses

    def _parse(self, body: str) -> list[RawBus]:
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise UpstreamError(f"上游返回的不是 JSON：{body[:200]}") from e

        # 山东开放网通常把数据放在 data 字段里，也可能直接给数组
        rows: object = data
        if isinstance(data, dict):
            for key in ("data", "result", "rows", "list", "records"):
                if key in data:
                    rows = data[key]
                    break
            else:
                raise UpstreamError(f"上游响应里找不到数据数组：{list(data.keys())}")

        if isinstance(rows, dict):
            for key in ("data", "rows", "list", "records"):
                if key in rows:
                    rows = rows[key]
                    break

        if not isinstance(rows, list):
            raise UpstreamError(f"上游数据不是数组，而是 {type(rows).__name__}")

        out: list[RawBus] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            bus = self._map_row(row)
            if bus is not None:
                out.append(bus)
        return out

    def _map_row(self, row: dict) -> RawBus | None:
        def pick(*names: str) -> str:
            for n in names:
                v = row.get(n)
                if v is not None and str(v).strip() not in ("", "null", "None"):
                    return str(v).strip()
            return ""

        lat_s = pick("wd", "纬度", "lat", "latitude")
        lng_s = pick("jd", "经度", "lng", "lon", "longitude")
        if not lat_s or not lng_s:
            return None
        try:
            lat = float(lat_s)
            lng = float(lng_s)
        except ValueError:
            return None
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return None
        if lat == 0.0 and lng == 0.0:
            return None

        if self.coord_system.startswith("gcj"):
            from .geo_bridge import gcj02_to_wgs84  # 延迟导入，避免循环

            lat, lng = gcj02_to_wgs84(lat, lng)

        speed_s = pick("当前车速（km/h）", "当前车速", "车速", "speed", "sudu")
        try:
            speed = float(speed_s) if speed_s else 0.0
        except ValueError:
            speed = 0.0

        seq_s = pick("站点分段序号", "序列类型标记", "stop_seq", "zdxh")
        try:
            seq = int(float(seq_s)) if seq_s else None
        except ValueError:
            seq = None

        reported_s = pick("sjsbsj", "数据上报时间", "reportTime", "gpstime")
        reported = _parse_time(reported_s)

        return RawBus(
            plate=pick("cph", "车牌号", "plate"),
            lat=lat,
            lng=lng,
            line_id=pick("线路ID", "线路id", "lineId", "line_id", "xlid"),
            speed_kmh=speed,
            stop_id=pick("当前站点ID", "站点ID", "stopId") or None,
            stop_seq=seq,
            reported_at=reported,
            raw=row,
        )

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error


def _parse_time(raw: str) -> float | None:
    """解析上游的上报时间，支持毫秒/秒时间戳与常见日期格式。"""
    if not raw:
        return None
    s = raw.strip()
    try:
        v = float(s)
        # 毫秒时间戳 vs 秒时间戳
        return v / 1000.0 if v > 1e11 else v
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y%m%d%H%M%S"):
        try:
            return time.mktime(time.strptime(s[: len(time.strftime(fmt.replace("%Y", "2000")))], fmt))
        except (ValueError, OverflowError):
            continue
    return None
