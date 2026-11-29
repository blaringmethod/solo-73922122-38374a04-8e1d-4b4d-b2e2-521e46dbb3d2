# 口述史摘播额度服务

口述史编辑可把同一段访谈编进不同节目。本服务用 **FastAPI + SQLite** 实现摘播单管理：
按「受访者同意公开的总毫秒数」控制每份访谈的可播出额度。

## 功能

- **访谈登记**：保存原录音时长（`duration_ms`）与受访者同意公开的总毫秒数（`quota_ms`）。
- **摘播申请**：一张摘播单填写原录音上**一个或多个左闭右开毫秒区间** `[start_ms, end_ms)`；
  区间自动规范化（排序、合并重叠与相邻段）。
- **两类占额**：同一段访谈常被不同节目选用，办新单时可复用已确认的占额。
  - **实播区间永久占额**：一旦某段播出过，就永久计入 `settled_ms`。
  - **待播次数只记在尚未实播的区间**：待播单覆盖的段计入 `pending_ms`；
    重叠只占一份（按并集计毫秒数）。
  - **一段首次实播后**，即使别的待播单仍覆盖它，也清除该段的待播计数。
  - **申请范围若已全部播过**（复用已播片段），受理**只写单据**，占额表一次不写。
- **并发不超卖**：受理在 `BEGIN IMMEDIATE` 事务内完成并复查额度，**超额则整单退回**，
  返回 409 并报 `excess_ms`（差多少毫秒）。同一访谈并发办单按生效先后计额；
  **写入失败时单据与额度整体回滚**。
- **不逐张读已结单**：受理新单只读 `interviews` 聚合行（`used_ms`）和与新区间相交的
  `coverage` 覆盖行，不扫描历史单据（有测试用 trace 断言这点）。
- **结单**：编辑凭单号回报实际播出片段，**须落在原批准范围内**（否则 422）；
  **结单只释放仍未播、且已无待播单覆盖的部分**，回报空数组表示整单未播出。
  **原批准范围已全部播过的单据，结单不写占额记录。**
- **撤单**：未播（PENDING）单据可撤，同样**只释放仍未播且无待播单覆盖的部分**；
  **原批准范围已全部播过的单据，撤单也不写占额记录。**
  **撤单或结单后拒收播出回报**（409）。
- **查单**：返回单据状态（PENDING / SETTLED / CANCELLED）与所属访谈的剩余额度，
  并分别给出已实播 / 待播占额。
- **旧库升级**：旧 SQLite 库启动时自动升级，把单一 `ref_count` 覆盖表重建成两类占额；
  升级在一个事务内完成，失败整体回滚、可从原库重试。

## 设计要点

```
interviews(id, duration_ms, quota_ms, used_ms, settled_ms, pending_ms)
orders(id, interview_id, status, 时间戳)
order_segments(order_id, kind, start_ms, end_ms)  -- kind = APPROVED / ACTUAL
coverage(interview_id, start_ms, end_ms,
         ref_count, pending_count, settled_count)
```

- `used_ms = settled_ms + pending_ms`，三者恒等于 `coverage` 区间长度之和，受理只读这一行。
- `coverage` 保存按原录音位置**去重合并**后的占用区间（互不重疊）。每行三个计数：
  - `pending_count`：尚未实播、由待播单占用该段的次数；
  - `settled_count`：已实播、永久占用该段的单据数（0/1）；
  - `ref_count = pending_count + settled_count`。
- 受理 / 结单 / 撤单都在同一事务内调整 `coverage` 并同步聚合列：
  - 受理：待播计数 `+1`；若该段已实播，计数不会再加（**纯复播只写单据**）；
  - 结单：实播段标记 `settled=1` 并清除该段待播计数；批准范围内未实播且无其他
    待播单覆盖的部分 `-1` 释放；
  - 撤单：批准范围内未实播且无其他待播单覆盖的部分 `-1` 释放。
- **不写无谓记录**：若重算出的覆盖行与现有行完全一致（纯复播、批准范围已全部播过的
  结单 / 撤单），跳过 `coverage` 的 DELETE/INSERT 和 `interviews` 的 UPDATE；
  单据本身的状态 / 实播片段照常落库。
- **并发安全**来自 SQLite 写锁：`BEGIN IMMEDIATE` 在事务开始即取写锁，把并发受理串行化；
  每个事务提交即生效，`orders.id` 的分配顺序就是生效先后。
  连接设置 `busy_timeout = 30s`，竞争者排队而非报错。WAL 模式保证读写并发。
- **旧库升级**：启动时若 `coverage` 缺 `pending_count / settled_count`，在一个
  `BEGIN IMMEDIATE` 事务内重建表并按存量单据重算：已结单实播永久占额、待播单批准区间
  扣除已实播部分；任何异常整体 `ROLLBACK`，原库不动，下次启动自动重试。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

首次启动自动播种示例访谈 `id=1`：时长 3,600,000ms（60 分钟），同意公开 600,000ms（10 分钟）。
设 `SEED_DEMO=0` 可关闭。SQLite 数据落在命名卷 `excerpt-data`（容器内 `/data/app.db`）。

## 在 /docs 演示：已播片段再次办单

1. **`POST /orders`** 交单 A：
   ```json
   {"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 300000}, {"start_ms": 600000, "end_ms": 660000}]}
   ```
   → 201，占额 360,000ms（`used_ms=360000`，`pending_ms=360000`），剩余 240,000ms。
2. **`POST /orders`** 交单 B（与 A 在 `[240000,300000)` 重叠）：
   ```json
   {"interview_id": 1, "segments": [{"start_ms": 240000, "end_ms": 540000}]}
   ```
   → 201。重叠部分只占一份：并集 `[0,540000) ∪ [600000,660000)` = 600,000ms，恰好用满额度。
3. （可选）再 `POST /orders` 申请 `{"start_ms": 540000, "end_ms": 541000}`
   → **409，`excess_ms = 1000`**，整单退回。
4. **`POST /orders/A/settlement`** 结单 A，回报实播片段：
   ```json
   {"segments": [{"start_ms": 10000, "end_ms": 70000}]}
   ```
   → 200，状态 SETTLED。实播 60,000ms 永久占额（`settled_ms=60000`）；
   未播且 B 仍覆盖的 `[240000,300000)` 保留待播，其余释放。
   占额 360,000ms，其中待播 300,000ms。
5. **`POST /orders`** 已播片段再次办单 C：`{"start_ms": 20000, "end_ms": 50000}`
   （完全落在 A 的实播 `[10000,70000)` 内）→ 201，**占额不变**（仍 360,000ms）。
6. **`POST /orders/C/settlement`** 回报 `[20000,50000)` → 200，**占额记录不写**，额度不变。
7. **`POST /orders/B/cancellation`** 撤单 B → 200。只释放仍未播且无待播单覆盖的部分：
   占额降为 60,000ms（全部为实播），剩余 540,000ms。
8. 对 B 再 `POST /orders/B/settlement` → **409 拒收**（已撤单）；对 A 重复结单同样 409。
9. **`GET /orders/C`** → 状态 SETTLED，访谈剩余额度 540,000ms。

`scripts/demo.sh` 自动走完整流程：`./scripts/demo.sh`（可用 `BASE_URL` 指定服务地址）。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/interviews` | 登记访谈（时长、同意公开总毫秒数） |
| GET | `/interviews/{id}` | 查询访谈额度（已占用 / 实播 / 待播 / 剩余） |
| POST | `/orders` | 申请摘播单；409 报 `excess_ms` |
| GET | `/orders/{id}` | 查单：状态 + 访谈额度 |
| POST | `/orders/{id}/settlement` | 凭单号回报实播片段并结单 |
| POST | `/orders/{id}/cancellation` | 撤销未播单据 |

错误均为结构化 JSON：`{"detail": {"error": 错误码, "message": ..., ...}}`，
错误码：`QUOTA_EXCEEDED` / `ORDER_NOT_PENDING` / `REPORT_OUT_OF_APPROVED_RANGE` /
`SEGMENT_OUT_OF_RANGE` / `EMPTY_SEGMENTS` / `INTERVIEW_NOT_FOUND` / `ORDER_NOT_FOUND`。

## 本地开发与测试

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests/ -q
DB_PATH=/tmp/app.db uvicorn app.main:app --reload
```

## 实测结果（交付前验证）

- `pytest`：**41 passed**。除原有区间合并、超额回滚、结单释放、撤单、并发不超卖外，新增：
  - 已播片段再次办单：受理 / 结单均不增加占额（覆盖表快照前后逐字节一致）；
  - 首次实播清除该段待播计数（`pending_count` 归零、`settled_count` 置 1）；
  - 结单 / 撤单只释放未实播且无待播单覆盖的部分；
  - 纯复播、原批准范围已全部播过的结单 / 撤单：占额表零写入；
  - 写入失败（触发器模拟）时单据与额度整体回滚；
  - 旧库升级后两类占额正确、`user_version` 升级；升级中途失败原库不变、可重试成功；
  - 受理新单不读 `orders` / `order_segments`（SQLite trace 断言）。
- 写入量实测（SQLite trace 统计）：
  - 一段首次实播的结单：5 条写（2 INSERT + 2 UPDATE + 1 DELETE），符合预期；
  - 纯复播 `POST /orders`：2 条写，均为单据 / 批准区间 INSERT，**覆盖表 0 写**；
  - 纯复播单结单：2 条写（1 条 ACTUAL INSERT + 1 条单据状态 UPDATE），**覆盖表 0 写**；
  - 纯复播单撤单：1 条写（仅单据状态 UPDATE），**覆盖表 0 写**。
- 真机走单（uvicorn + `scripts/demo.sh` 全流程）：交单 A/B → 超额 409（`excess_ms=1000`）
  → 结单 A（占额 360,000，实播 60,000、待播 300,000）→ 复播单 C 受理与结单占额不变
  → 撤单 B（降为 60,000，剩余 540,000）→ 撤单 / 结单后回报均 409 → 查单符合预期。

## 待办

- **Docker Compose 实机验证未完成**：本次开发环境无 Docker CLI / 守护进程与 root 权限，
  只能静态核对 `Dockerfile` / `compose.yaml`，并以同一应用入口的 uvicorn 完成 `/docs` 流程演示。
  需要在有 Docker 的机器上执行 `docker compose up --build` 复验。
- 鉴权与操作审计（编辑身份、谁交的单 / 谁结的单）。
- 交单幂等键，防止客户端重试产生重复单据。
- 单据列表 / 分页查询接口（当前只有按 ID 查单）。
- 结单与回报分离：支持多次部分回报后再统一结单（当前一次回报即结单）。
- 数据迁移工具（如 Alembic）；多实例部署时切换 PostgreSQL（行锁替代库级写锁）。
- 指标与追踪（受理成功率、超额率、额度水位告警）。
- coverage 区间扫描目前按相交范围线性处理，单访谈区间极多时可换平衡树 / 区间树优化。
