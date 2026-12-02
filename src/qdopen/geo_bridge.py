"""让 qdopen 包能引用到 engine.geo 里的坐标转换，同时不产生循环依赖。"""

from __future__ import annotations

from ..engine.geo import gcj02_to_wgs84, wgs84_to_gcj02

__all__ = ["gcj02_to_wgs84", "wgs84_to_gcj02"]
