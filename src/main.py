"""启动入口。

    python -m src.main              # 读取 .env
    python -m src.main --port 9000
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.trackr_provider.server import make_server  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Trackr 青岛公交数据源服务")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--mode", choices=["sample", "live"], default=None, help="数据模式")
    ap.add_argument("--reload", action="store_true", help="线路库变更时自动重载（实验性）")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    settings = load_settings()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    if args.mode:
        settings.data_mode = args.mode

    server = make_server(settings)
    lib = server.RequestHandlerClass.library  # type: ignore[attr-defined]

    print()
    print("  Trackr 数据源服务已启动")
    print(f"    监听      http://{settings.host}:{settings.port}")
    print(f"    数据模式  {settings.data_mode}")
    print(f"    线路数    {len(lib.lines)}  站点引用 {len(lib.all_stops)}")
    if lib.is_empty:
        print()
        print("    ⚠ 线路库为空。请先运行：")
        print("      python scripts/fetch_stops.py --key <高德Web服务Key>")
        print("      或手工按 data/qingdao_lines.example.json 的格式准备 data/qingdao_lines.json")
    print()
    print(f"    健康检查  http://{settings.host}:{settings.port}/health")
    print()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 ...")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
