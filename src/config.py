"""配置加载。

优先级：环境变量 > .env 文件 > 默认值。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read_dotenv(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


@dataclass
class Settings:
    # --- 服务本身 ---
    host: str = "127.0.0.1"
    port: int = 8080
    # 访问令牌；非空时要求请求带 Authorization: Bearer <token>
    access_token: str = ""
    # 静态线路库路径
    lines_file: str = "data/qingdao_lines.json"

    # --- 青岛开放网 ---
    qd_client_id: str = ""
    qd_client_secret: str = ""
    qd_api_url: str = ""
    # 青岛开放网上报的坐标系：wgs84 或 gcj02
    qd_coord_system: str = "wgs84"
    # 上游响应缓存秒数（避免 App 轮询把上游打爆）
    upstream_cache_sec: float = 8.0

    # --- 数据模式 ---
    # live    ：真实上游数据（需要 qd_client_id 已获授权）
    # sample  ：内置示例车辆，用于联调全链路
    data_mode: str = "sample"

    # 站点坐标缺失时是否用线路中心点兜底
    allow_placeholder_coords: bool = True

    _env: dict[str, str] = field(default_factory=dict)

    @property
    def has_upstream(self) -> bool:
        return bool(self.qd_client_id and self.qd_api_url)

    def lines_path(self) -> Path:
        p = Path(self.lines_file)
        return p if p.is_absolute() else ROOT / p


def load_settings() -> Settings:
    env_file = _read_dotenv(ROOT / ".env")
    env = {**env_file, **{k: v for k, v in os.environ.items() if k.startswith(("TRACKR_", "QINGDAO_"))}}

    def g(key: str, default: str = "") -> str:
        return env.get(key, default)

    def gf(key: str, default: float) -> float:
        try:
            return float(env.get(key, default))
        except (TypeError, ValueError):
            return default

    def gb(key: str, default: bool) -> bool:
        raw = env.get(key)
        if raw is None:
            return default
        return raw.strip().lower() in ("1", "true", "yes", "on")

    return Settings(
        host=g("TRACKR_HOST", "127.0.0.1"),
        port=int(g("TRACKR_PORT", "8080") or 8080),
        access_token=g("TRACKR_ACCESS_TOKEN", ""),
        lines_file=g("TRACKR_LINES_FILE", "data/qingdao_lines.json"),
        qd_client_id=g("QINGDAO_CLIENT_ID", ""),
        qd_client_secret=g("QINGDAO_CLIENT_SECRET", ""),
        qd_api_url=g("QINGDAO_API_URL", ""),
        qd_coord_system=g("QINGDAO_COORD_SYSTEM", "wgs84").lower(),
        upstream_cache_sec=gf("TRACKR_UPSTREAM_CACHE_SEC", 8.0),
        data_mode=g("TRACKR_DATA_MODE", "sample").lower(),
        allow_placeholder_coords=gb("TRACKR_ALLOW_PLACEHOLDER_COORDS", True),
        _env=env,
    )
