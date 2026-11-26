# IPv6 租约 API（园区地址池在线切换 / 分站过渡保留旧网段）

FastAPI + SQLite 实现的 IPv6 地址池租约服务。园区更换 IPv6 地址池时，分站在
旧租约到期前可以继续使用旧网段，同时按规则领用新网段；新旧池允许重叠。

## 功能与规则

- **在线换池**：`POST /admin/pools` 写入新版本池，旧版本及租约全部保留，立即生效。
- **分站领用**：`POST /leases/acquire` 按 `site_id` + 所需前缀长度分配网段。
- **续租**：`POST /leases/renew` 沿用该站已记录的前缀长度，请求体里的
  `prefix_len` 会被忽略。
- **原址续期**：当前租约未到期，且其网段仍完整包含在当前生效池内时，只刷新到期
  时间，不换段（`renewed_in_place=true`）。
- **迁移分配**：否则从当前池中找空闲网段分配新段，旧段作为仍有效的 legacy 段保留。
- **重叠池处理**：找空位时跳过**所有站点所有未到期租约**占用的整段范围
  （基于 `ipaddress.IPv6Network.overlaps`，与前缀长度是否一致无关）。
- **重分配即永久失效**：旧租约到期后，其地址（全部或任意一部分）被新租约
  重新分配时，该旧租约整笔永久作废：不再出现在站点查询结果中，不能原址续租，
  也不再占用地址空间。作废标记持久化在 `leases.revoked_at` 中，**宿主机时钟
  回拨或服务重启都不会让它复活**；历史行及其原始到期时间仍保留在库里。
- **时钟回拨安全**：回拨期间仍可从当前池正常领用空闲前缀；原址续租时，有效
  租约的到期时间只会保持或延后，绝不会被提前（取原到期时间与新到期时间的较大值）。
- **旧库升级**：启动时自动为早期 SQLite 库补齐 `revoked_at` 列，并根据历史
  租约的地址重叠关系回填此前发生过的重分配（早租约被晚租约重叠即视为作废），
  迁移幂等，可重复执行，历史租约与原到期时间不变。
- **无空位**：保留原租约及其原始到期时间不变，返回 HTTP 507 和当前租约信息；
  若该站没有可兜底的有效租约，同样 507 且不写入任何数据。
- **响应内容**：返回本次网段（`allocated`）、仍有效的旧段列表（`legacy`）及
  各自的到期时间（UTC ISO-8601）。
- **并发安全**：所有写操作在 `BEGIN IMMEDIATE` 事务内按 `site_id` 加站点锁；
  同站并发续租只会产生一个新段，不会重复分配。
- **租期可配**：环境变量 `LEASE_TTL_SECONDS`（默认 86400 秒）。

## 目录结构

```
app/
  config.py    环境变量配置（租期、DB 路径）
  db.py        SQLite 连接、建表、事务/站点锁
  pooling.py   IPv6 池校验与空闲子网查找（纯函数）
  models.py    Pydantic 请求/响应模型
  main.py      FastAPI 路由与分配/续租核心逻辑
tests/         pytest 端到端测试（24 个用例，含并发、换池、重分配作废与时钟回拨）
Dockerfile
docker-compose.yml
```

## docker compose 启动

```bash
docker compose up -d --build
# 服务监听 http://localhost:8000，SQLite 数据在命名卷 lease-data 内
docker compose logs -f
```

调整租期：修改 `docker-compose.yml` 中的 `LEASE_TTL_SECONDS` 后
`docker compose up -d` 重建容器即可（数据卷保留）。

## 本地开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
LEASE_TTL_SECONDS=3600 DB_PATH=./leases.db uvicorn app.main:app --reload
# 测试
pip install pytest httpx && pytest -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/pools` | 换池：`{"blocks":["2001:db8:2::/48"], "note":"..."}`，返回新池版本 |
| GET  | `/admin/pools` | 池版本历史，最新在最前，`active` 标记当前生效池 |
| GET  | `/admin/pools/current` | 当前生效池及其网段 |
| POST | `/leases/acquire` | 领用：`{"site_id":"SH-01","prefix_len":56}` |
| POST | `/leases/renew` | 续租：`{"site_id":"SH-01"}`（前缀长度沿用旧租约） |
| GET  | `/sites/{site_id}/leases` | 当前段 + 仍有效旧段及到期时间 |
| GET  | `/health` | 存活探针 |

### 典型响应

```json
{
  "site_id": "SH-01",
  "allocated": {
    "cidr": "2001:db8:2::/56",
    "prefix_len": 56,
    "pool_id": 3,
    "expires_at": "2026-11-26T18:39:22.751718+00:00",
    "current": true
  },
  "legacy": [
    {
      "cidr": "2001:db8:1::/56",
      "prefix_len": 56,
      "pool_id": 1,
      "expires_at": "2026-11-26T18:39:22.713519+00:00",
      "current": false
    }
  ],
  "renewed_in_place": false,
  "note": null
}
```

### 状态码

- `201` 换池成功；`200` 租约操作成功
- `400` 请求非法（非 IPv6、池内网段重叠、带主机位、首次领用缺前缀长度）
- `404` 无生效池 / 站点无有效租约
- `507` 池中无满足前缀长度的空闲网段（原租约与到期时间保持不变）

## 关键设计说明

1. **池版本化**：每次换池新增一行 `pools` 并写入 `pool_blocks`，租约通过
   `pool_id` 记住来源池，因此重叠换池、回退都不会破坏历史数据。
2. **分配以写入时生效的池为准**：事务内读取最新池版本，写锁保证分配决策与
   落库之间池不会变化。
3. **空闲查找**：池内块按地址序、候选子网按地址序枚举，返回第一个与全部未到期
   且未作废租约均不重叠的候选；到期租约不参与占用计算，其地址可被重新分配。
4. **重分配作废**：写入新段前，事务内把所有与新段重叠（全部或部分）的已到期
   租约盖上 `revoked_at` 时间戳。租约有效性因此不再只依赖墙钟，时钟回拨无法让
   已被重分配的旧租约复活；旧行保留且原 `expires_at` 不变，仅多了作废标记。
5. **同站并发**：`site_locks` 表 + `BEGIN IMMEDIATE` 把同站写请求串行化，后到的
   续租会读到前一个请求刚写入的新段并直接原址续期，不会再分第二个新段。
6. **SQLite 配置**：WAL 模式、`busy_timeout=30s`、外键开启；每请求独立连接，
   事务显式管理。旧库在启动时经 `_migrate_legacy_db` 原地升级并回填历史重分配。
