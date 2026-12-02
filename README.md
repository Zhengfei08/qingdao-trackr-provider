# Trackr 青岛公交数据源服务

为 [追客 Trackr](https://github.com/5151561/Trackr)（v0.2.0 起已移除全部第三方实时公交源）
提供**自己部署**的 Trackr 数据源协议服务，数据来自**青岛市公共数据开放网**的官方
「公交实时定位信息」数据集。

> 本服务只用于个人及少数亲友自用。青岛市公共数据开放网使用许可规定：不得有偿或无偿
> 转让获取的数据资源，不得超出授权范围使用。请勿将其作为面向公众的公交查询服务开放。

---

## 它解决什么问题

青岛开放网给的是**车载 GPS 原始报文**：车牌、经纬度、线路 ID、当前站点 ID、站点分段序号、车速、
上报时间。Trackr 要的是「正在开往第几站 + 区间进度 + 还有几秒」。

本服务中间做了三层工作：

```
青岛开放网 (原始 GPS)
      │  HMAC-SHA256 鉴权、字段归一、坐标转 WGS-84、缓存
      ▼
到站推算引擎 (src/engine/arrival.py)
      │  折线投影 → 沿线里程 → (order, segmentProgress) → ETA
      ▼
Trackr 数据源协议 v1 (8 个接口)
      │
      ▼
Trackr App「我的 → 数据源」
```

**核心是到站推算**：把车辆坐标投影到线路折线上，用沿线里程判断它在第几站和第几站之间、
区间进度多少，再结合车速与站间停靠时长估算到站剩余时间。同时处理了线网自交、
往返共线导致的投影跳站，以及 GPS 漂移。

---

## 快速开始

### 1. 启动（示例数据模式）

不需要任何凭据，也不需要安装依赖（纯 Python 标准库，Python 3.10+）：

```bash
cd qingdao-trackr-provider
cp .env.example .env          # Windows: copy .env.example .env
python -m src.main --port 8080
```

打开 <http://127.0.0.1:8080/health> 应返回：

```json
{"status":"ok","dataMode":"sample","lines":3,"stops":38,...}
```

此时用的是 `data/qingdao_lines.json` 里的 3 条示例线路 + 沿线匀速跑的模拟车辆，
**不是真实数据**，用于把 App 的页面链路先跑通。

### 2. 接入真实数据

1. 在 <https://data.qingdao.gov.cn> 注册个人账号
2. 搜索数据目录 **「公交实时定位信息」**（来源：青岛市交通运输局）
3. 点「目录申请」提交申请，用途填「个人学习/自用，配合开源 App 查看公交到站」
4. 审核通过后，在用户中心「我的令牌」拿到 Client-Id 和密钥
5. 在数据集详情页的「调用说明」里复制接口地址
6. 填进 `.env`：

```ini
TRACKR_DATA_MODE=live
QINGDAO_CLIENT_ID=你的Client-Id
QINGDAO_CLIENT_SECRET=你的密钥
QINGDAO_API_URL=调用说明里的接口地址
QINGDAO_COORD_SYSTEM=wgs84     # 先按 wgs84；若地图上整体偏移 300-600 米，改成 gcj02
```

7. 重启服务，`/health` 里 `upstreamConfigured` 应为 `true`

### 3. 准备真实线路数据

示例线路只用于联调。真实使用需要把青岛的线路站点填进 `data/qingdao_lines.json`。

**方式一：脚本自动采集站点坐标**（需要高德 Web 服务 Key）

```bash
python scripts/fetch_stops.py --key 你的高德Web服务Key --out data/qingdao_lines.json
```

脚本会按公开线路资料里的站点顺序，逐站检索坐标，转换成 WGS-84 后落盘。
线路清单在 `scripts/fetch_stops.py` 顶部的 `LINES` 里，按需增删。

**方式二：手工整理**

格式见 `data/qingdao_lines.json`，最小结构：

```json
{
  "lines": [
    {
      "lineId": "qd-1-0",
      "name": "1路",
      "lineNo": "1",
      "direction": 0,
      "stops": [
        {"stopId": "1-01", "name": "四方", "order": 1, "lat": 36.0968, "lng": 120.3602}
      ]
    }
  ]
}
```

注意：
- `order` 必须从 1 开始连续递增
- `lat`/`lng` 必须是 **WGS-84**
- `lineId` 只要全局唯一即可；上游线路 ID 的对应关系在 `_same_line()` 里做匹配，
  支持上游直接给线路号（如 `"1"`、`"1路"`）或给完整 `lineId`

---

## 部署到公网

Trackr **只接受 `https://` 地址**（Android 网络安全配置与 iOS ATS 都不放行明文 HTTP）。
所以必须有个域名 + 证书。

### 方案 A：云主机 + Caddy（最简单，自动证书）

```bash
# 1. 上传代码
scp -r qingdao-trackr-provider user@your-server:/opt/

# 2. 配 systemd
sudo tee /etc/systemd/system/trackr-qd.service > /dev/null <<'EOF'
[Unit]
Description=Trackr Qingdao Provider
After=network.target

[Service]
WorkingDirectory=/opt/qingdao-trackr-provider
ExecStart=/usr/bin/python3 -m src.main
Restart=always
RestartSec=5
User=www-data

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now trackr-qd
```

`.env` 里改：

```ini
TRACKR_HOST=127.0.0.1
TRACKR_PORT=8080
TRACKR_ACCESS_TOKEN=生成的随机令牌
```

Caddy（自动申请 Let's Encrypt 证书）：

```caddyfile
trackr.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

生成访问令牌：

```bash
python3 -c "import secrets;print(secrets.token_urlsafe(24))"
```

### 方案 B：已有域名 + nginx

```nginx
server {
    listen 443 ssl;
    server_name trackr.example.com;

    ssl_certificate     /etc/letsencrypt/live/trackr.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/trackr.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### 填进 App

打开 Trackr →「我的」→「数据源」：

| 字段 | 填什么 |
|---|---|
| 服务地址 | `https://trackr.example.com`（末尾不要加 `/v1`） |
| 访问令牌 | `.env` 里 `TRACKR_ACCESS_TOKEN` 的值（没设就留空） |

保存后首页会立即按新数据源加载城市、附近站和收藏。

---

## 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/manifest` | 能力声明（免鉴权） |
| GET | `/v1/cities` | 返回 `["370200"]`，App 按国标 adcode 自动补城市名 |
| POST | `/v1/search` | 按线路号/站名搜索 |
| POST | `/v1/line` | 线路详情 + 在途车辆 + 到站预测 |
| POST | `/v1/stop` | 站点详情（合并同一物理站的多个站台） |
| POST | `/v1/nearby` | 附近站点 |
| POST | `/v1/geocode` | 逆地理（只用经纬度判断是否在青岛范围内） |
| POST | `/v1/timetable` | 恒返回「未提供时刻表」 |
| GET | `/health` | 健康检查（免鉴权） |

`manifest` 与 `health` 不校验令牌，方便反代/监控探活。

---

## 已知限制

- **数据更新频率**：青岛开放网该目录标注「不定期」更新，实时性不保证，可能比商业 App 慢
- **静态数据**：该数据集只有车辆定位，没有线路/站点表，线路数据需要自己整理（见上）
- **不发车判断**：上游只给在途车，无法区分「等待发车」和「未开通实时」
- **环线**：往返共用道路且坐标几乎重合的线路，投影可能仍有歧义，`prev_along` 的时序约束
  能缓解大部分情况，但不是万无一失
- **单一城市**：当前只声明青岛（370200）。要扩展到县级市，需要在 `cities()` 里追加
  adcode（370281 胶州、370283 平度、370285 莱西），并确认上游数据确实覆盖

---

## 目录结构

```
src/
├── main.py                   启动入口
├── config.py                 配置加载（环境变量 > .env）
├── engine/
│   ├── geo.py                距离、折线投影、WGS-84 ↔ GCJ-02
│   └── arrival.py            到站推算（投影 → 站序 → ETA）★核心
├── qdopen/
│   └── client.py             青岛开放网客户端（签名、字段映射、缓存）
├── store/
│   ├── library.py            线路库、空间检索、物理站合并
│   └── sample.py             示例车辆数据源
└── trackr_provider/
    ├── service.py            协议业务逻辑
    └── server.py             HTTP 路由与鉴权

data/qingdao_lines.json       线路站点库（当前为示例数据）
scripts/fetch_stops.py        站点坐标采集脚本
tests/                        59 个单元测试
```

## 测试

```bash
python tests/run_all.py
```

覆盖：几何计算、坐标转换、到站判定、ETA 单调性、GPS 漂移容忍、离线路剔除、
协议字段合法性、站序连续性、物理站合并、鉴权、错误码、上游字段映射、签名正确性。

---

## 数据来源与合规

- 数据来源：青岛市公共数据开放网「公交实时定位信息」（青岛市交通运输局），依申请开放
- 使用条款：<http://data.qingdao.gov.cn>
- 使用限制：不得转让数据资源，不得超出授权范围使用，须注明数据来源
- 本服务不内置、不代理任何第三方商业公交数据源

## 许可

MIT
