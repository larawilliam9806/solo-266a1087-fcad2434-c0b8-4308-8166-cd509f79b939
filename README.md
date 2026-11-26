# IPv6 租约 API（园区地址池在线切换 / 分站过渡保留旧网段 / 子前缀归还）

FastAPI + SQLite 实现的 IPv6 地址池租约服务。园区更换 IPv6 地址池时，分站在
旧租约到期前可以继续使用旧网段，同时按规则领用新网段；新旧池允许重叠。机房
下线后，分站可通过归还 API 把一笔租约中的某个真子前缀交回地址池，其余地址
沿用原租约编号和到期时间继续使用。

## 功能与规则

- **在线换池**：`POST /admin/pools` 写入新版本池，旧版本及租约全部保留，立即生效。
- **分站领用**：`POST /leases/acquire` 按 `site_id` + 所需前缀长度分配网段。
- **续租**：`POST /leases/renew` 沿用该站已记录的前缀长度，请求体里的
  `prefix_len` 会被忽略。
- **子前缀归还**：`POST /leases/return` 凭 `site_id` + `lease_id`，从该站名下
  任一**有效（未到期）**租约中归还一个**真子前缀**（严格子网，不能等于持有段本身）。
  - 同一笔租约可多次归还；每次交回的前缀都必须仍由该笔租约持有，归还会把持有
    范围切成若干剩余 CIDR（碎片化存储），且**至少保留一个地址**。
  - 请求被拒（编号不存在/非本站/已到期、未持有该前缀、会清空租约、CIDR 非法）时
    事务回滚，租约保持原样。
  - 归还成功后剩余地址**沿用原租约编号和原到期时间**；归还的前缀只要落在当前池内
    即可被立即重新分配。
  - 归还状态持久化在 `lease_ranges` 表，重启后仍按归还后的范围处理；服务启动时
    会为升级前的旧租约自动回填整段持有范围。
- **归还后的续租**：
  - 原址续租只按**剩余持有地址**判断——租约当前持有的每个 CIDR 都仍完整包含在
    当前生效池内时，只延长剩余地址的有效期，不换段。
  - 否则需要换段时，沿用**最初领用的前缀长度**分配新段，旧租约中剩余的地址作为
    仍有效的 legacy 段继续用到原期限。
- **租约视图**：每个租约视图带 `lease_id`（租约编号）、`cidr`（最初领用段，留档）
  和 `cidrs`（当前仍持有的全部 CIDR，按地址序）。
- **重叠池处理**：找空位时跳过**所有站点所有未到期租约仍持有**的整段范围
  （基于 `ipaddress.IPv6Network.overlaps`，与前缀长度是否一致无关；已归还的前缀
  不在持有表中，因此立刻可再分配）。
- **无空位**：保留原租约及其原始到期时间不变，返回 HTTP 507 和当前租约信息；
  若该站没有可兜底的有效租约，同样 507 且不写入任何数据。
- **响应内容**：返回本次网段（`allocated`）、仍有效的旧段列表（`legacy`）及
  各自的到期时间（UTC ISO-8601），每个网段都带租约编号与仍持有的 CIDR 列表。
- **并发安全**：所有写操作在 `BEGIN IMMEDIATE` 事务内按 `site_id` 加站点锁，
  SQLite 全局写锁串行化全部写者；归还、领用、续租并发时同一地址只能归一笔有效
  租约，同站并发续租只会产生一个新段，不会重复分配。
- **租期可配**：环境变量 `LEASE_TTL_SECONDS`（默认 86400 秒）。

## 目录结构

```
app/
  config.py    环境变量配置（租期、DB 路径）
  db.py        SQLite 连接、建表（含 lease_ranges 持有范围表）、事务/站点锁
  pooling.py   IPv6 池校验、空闲子网查找、前缀减法（纯函数）
  models.py    Pydantic 请求/响应模型
  main.py      FastAPI 路由与领用/续租/归还核心逻辑
tests/         pytest 端到端测试（含并发、换池、归还与重启持久化）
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
| POST | `/leases/return` | 归还：`{"site_id":"SH-01","lease_id":7,"cidr":"2001:db8:1::/66"}` |
| GET  | `/sites/{site_id}/leases` | 每笔租约的编号与仍持有的 CIDR、到期时间 |
| GET  | `/health` | 存活探针 |

### 归还请求与响应

请求体三要素：站点号 `site_id`、租约编号 `lease_id`、归还的真子前缀 `cidr`。
归还成功后租约编号与到期时间不变，`cidrs` 变为扣除归还前缀后的剩余 CIDR 列表：

```json
{
  "site_id": "SH-01",
  "allocated": {
    "lease_id": 7,
    "cidr": "2001:db8:1::/64",
    "cidrs": ["2001:db8:1:0:4000::/66", "2001:db8:1:0:8000::/65"],
    "prefix_len": 64,
    "pool_id": 1,
    "expires_at": "2026-11-27T12:00:00+00:00",
    "current": true
  },
  "legacy": [],
  "renewed_in_place": false,
  "note": "returned 2001:db8:1::/66 from lease 7; the lease keeps its id and expiry ..."
}
```

### 典型响应

```json
{
  "site_id": "SH-01",
  "allocated": {
    "lease_id": 12,
    "cidr": "2001:db8:2::/56",
    "cidrs": ["2001:db8:2::/56"],
    "prefix_len": 56,
    "pool_id": 3,
    "expires_at": "2026-11-26T18:39:22.751718+00:00",
    "current": true
  },
  "legacy": [
    {
      "lease_id": 7,
      "cidr": "2001:db8:1::/56",
      "cidrs": ["2001:db8:1:0:4000::/58"],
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
- `400` 请求非法（非 IPv6、池内网段重叠、带主机位、首次领用缺前缀长度、归还 CIDR 非法）
- `404` 无生效池 / 站点无有效租约 / 归还的租约编号不属于该站或已到期
- `409` 归还前缀未被该租约持有，或归还会清空租约（必须至少留一个地址）
- `507` 池中无满足前缀长度的空闲网段（原租约与到期时间保持不变）

## 关键设计说明

1. **池版本化**：每次换池新增一行 `pools` 并写入 `pool_blocks`，租约通过
   `pool_id` 记住来源池，因此重叠换池、回退都不会破坏历史数据。
2. **持有范围与归还**：`leases.cidr` 只记录最初领用段（留档）；租约当前真正
   持有的地址保存在 `lease_ranges` 表（一个租约可对应多行碎片化 CIDR）。归还
   时用前缀减法把被命中的持有段替换成剩余兄弟前缀，被归还的前缀直接从表中消失，
   因而立即恢复为可分配空间；占用计算与原址续租判断都只认这张表。
3. **分配以写入时生效的池为准**：事务内读取最新池版本，写锁保证分配决策与
   落库之间池不会变化。
4. **空闲查找**：池内块按地址序、候选子网按地址序枚举，返回第一个与全部未到期
   租约**仍持有范围**均不重叠的候选；到期租约与已归还前缀不参与占用计算，其地址
   可被重新分配。
5. **归还后续租**：原址续租要求租约持有的每个剩余 CIDR 都在当前池内，成功时只
   刷新该租约到期时间；否则按最初领用的前缀长度换段，旧租约的剩余 CIDR 原样
   保留到原期限成为 legacy 段。
6. **同站并发**：`site_locks` 表 + `BEGIN IMMEDIATE` 把写请求串行化（SQLite
   写锁本身也是进程级互斥），归还/领用/续租并发时同一地址不可能同时归两笔有效
   租约；任何归还失败都在首次写入前抛出，事务回滚后租约字节级不变。
7. **升级与重启**：新表随 `init_db` 幂等创建；启动时对没有持有范围行的旧租约
   自动回填其完整 `cidr`，归还后的范围持久化在数据卷内，重启不丢失。
8. **SQLite 配置**：WAL 模式、`busy_timeout=30s`、外键开启；每请求独立连接，
   事务显式管理。
