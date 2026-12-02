"""HTTP 服务层：把协议接口挂到标准库 http.server 上。

刻意只用标准库，部署时不需要 pip install 任何东西。
生产部署建议前置 nginx/caddy 做 HTTPS 终止（Trackr 只接受 https:// 地址）。
"""

from __future__ import annotations

import hmac
import json
import logging
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..config import Settings
from ..qdopen.client import QingdaoClient
from ..store.library import LineLibrary
from .service import TransitService

log = logging.getLogger("trackr.provider")


def build_app(settings: Settings) -> tuple[TransitService, LineLibrary]:
    library = LineLibrary(settings.lines_path(), allow_placeholder=settings.allow_placeholder_coords)
    client = None
    if settings.has_upstream:
        client = QingdaoClient(
            settings.qd_client_id,
            settings.qd_client_secret,
            settings.qd_api_url,
            coord_system=settings.qd_coord_system,
            cache_sec=settings.upstream_cache_sec,
        )
    service = TransitService(library, client, settings)
    return service, library


class Handler(BaseHTTPRequestHandler):
    server_version = "TrackrQingdao/1.0"
    protocol_version = "HTTP/1.1"

    # 由 make_server 注入
    service: TransitService
    library: LineLibrary
    settings: Settings

    # ---------- 基础 ----------

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        log.info("%s - %s", self.address_string(), fmt % args)

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send(self, code: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code: int, message: str) -> None:
        self._send(code, {"error": message, "status": code})

    def _authorized(self) -> bool:
        expected = self.settings.access_token.strip()
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        given = header[len("Bearer ") :].strip()
        return hmac.compare_digest(given, expected)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- 路由 ----------

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        try:
            if path in ("/health", "/healthz"):
                return self._send(200, self._health())
            if path == "/v1/manifest":
                return self._send(200, self.service.manifest())
            if path == "/v1/cities":
                if not self._authorized():
                    return self._error(401, "未授权")
                return self._send(200, self.service.cities())
            return self._error(404, f"未知路径：{path}")
        except Exception as e:  # noqa: BLE001
            log.exception("GET %s 失败", path)
            return self._error(500, f"服务内部错误：{e}")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        body = self._body()

        if not self._authorized():
            return self._error(401, "未授权：请检查访问令牌")

        try:
            if path == "/v1/search":
                keyword = str(body.get("keyword") or "")
                return self._send(200, self.service.search(keyword))

            if path == "/v1/line":
                line_id = str(body.get("lineId") or "")
                if not line_id:
                    return self._error(400, "缺少 lineId")
                target = body.get("targetOrder")
                station = body.get("stationId")
                try:
                    payload = self.service.line_detail(
                        line_id,
                        int(target) if target not in (None, "") else None,
                        str(station) if station else None,
                    )
                except KeyError:
                    return self._error(404, f"未知线路：{line_id}")
                return self._send(200, payload)

            if path == "/v1/stop":
                return self._send(
                    200,
                    self.service.stop_detail(
                        stop_id=_s(body.get("stopId")),
                        stop_name=_s(body.get("stopName")),
                        physical_st_id=_s(body.get("physicalStId")),
                        namesake_st_id=_s(body.get("namesakeStId")),
                        station_lat=_f(body.get("stationLat")),
                        station_lng=_f(body.get("stationLng")),
                        user_lat=_f(body.get("userLat")),
                        user_lng=_f(body.get("userLng")),
                    ),
                )

            if path == "/v1/nearby":
                lat = _f(body.get("lat"))
                lng = _f(body.get("lng"))
                if lat is None or lng is None:
                    return self._error(400, "缺少 lat/lng")
                limit = body.get("limit") or 20
                try:
                    limit_i = int(limit)
                except (TypeError, ValueError):
                    limit_i = 20
                return self._send(200, self.service.nearby(lat, lng, limit_i))

            if path == "/v1/geocode":
                lat = _f(body.get("lat"))
                lng = _f(body.get("lng"))
                if lat is None or lng is None:
                    return self._error(400, "缺少 lat/lng")
                return self._send(200, self.service.geocode(lat, lng))

            if path == "/v1/timetable":
                # 本数据源不提供时刻表
                line = body.get("line") or {}
                return self._send(
                    200,
                    {
                        "lineId": line.get("lineId", ""),
                        "lineName": line.get("name", ""),
                        "depDesc": "当前数据源未提供时刻表",
                    },
                )

            if path == "/v1/lines":
                return self._send(200, self.service.list_all_lines())

            if path == "/v1/reachable":
                return self._send(200, {"reachable": True})

            return self._error(404, f"未知路径：{path}")
        except Exception as e:  # noqa: BLE001
            log.exception("POST %s 失败", path)
            return self._error(500, f"服务内部错误：{e}")

    def _health(self) -> dict:
        out = {
            "status": "ok",
            "dataMode": self.settings.data_mode,
            "lines": len(self.library.lines),
            "stops": len(self.library.all_stops),
            "libraryLoadedAt": self.library.loaded_at,
            "upstreamConfigured": self.settings.has_upstream,
            "time": time.time(),
        }
        if self.service.client is not None:
            out["upstreamLastError"] = self.service.client.last_error
        return out


def _s(v: object) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _f(v: object) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def make_server(settings: Settings) -> ThreadingHTTPServer:
    service, library = build_app(settings)

    class Bound(Handler):
        pass

    Bound.service = service
    Bound.library = library
    Bound.settings = settings

    server = ThreadingHTTPServer((settings.host, settings.port), Bound)
    server.daemon_threads = True
    return server
