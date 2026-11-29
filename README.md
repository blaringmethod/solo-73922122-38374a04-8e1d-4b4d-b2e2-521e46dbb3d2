# 口述史摘播额度服务

口述史编辑可把同一段访谈编进不同节目。本服务用 **FastAPI + SQLite** 实现摘播单管理：
按「受访者同意公开的总毫秒数」控制每份访谈的可播出额度。

## 功能

- **访谈登记**：保存原录音时长（`duration_ms`）与受访者同意公开的总毫秒数（`quota_ms`）。
- **摘播申请**：一张摘播单填写原录音上**一个或多个左闭右开毫秒区间** `[start_ms, end_ms)`；
  区间自动规范化（排序、合并重叠与相邻段）。
- **额度占用**：所有待播（PENDING）与已播（SETTLED 的实播）片段都按原录音位置占用额度，
  **重叠只占一份**（按并集计毫秒数）。
- **并发不超卖**：受理在 `BEGIN IMMEDIATE` 事务内完成并复查额度，**超额则整单退回**，
  返回 409 并报 `excess_ms`（差多少毫秒）。
- **不逐张读已结单**：受理新单只读 `interviews` 聚合行（`used_ms`）和与新区间相交的
  `coverage` 覆盖行，不扫描历史单据。
- **结单**：编辑凭单号回报实际播出片段，**须落在原批准范围内**（否则 422）；
  结单后**实播永久占额，未播部分释放**。回报空数组表示整单未播出，批准额度全部释放。
- **撤单**：未播（PENDING）单据可撤，释放其占额；**撤单或结单后拒收播出回报**（409）。
- **查单**：返回单据状态（PENDING / SETTLED / CANCELLED）与所属访谈的剩余额度。

## 设计要点

```
interviews(id, duration_ms, quota_ms, used_ms)   -- used_ms：当前占用毫秒数（聚合列）
orders(id, interview_id, status, 时间戳)
order_segments(order_id, kind, start_ms, end_ms) -- kind = APPROVED（批准）/ ACTUAL（实播）
coverage(interview_id, start_ms, end_ms, ref_count) -- 合并后的占用区间，ref_count>=1
```

- `coverage` 表保存按原录音位置**去重合并**后的占用区间；`used_ms` 恒等于其区间长度之和。
  重叠片段只计一份额度即由此保证。
- 受理 / 结单 / 撤单都在同一事务内调整 `coverage` 并同步 `used_ms`：
  - 受理：批准区间 `+1`，事务内复查 `used_ms <= quota_ms`，超额整体 `ROLLBACK`；
  - 结单：批准区间 `-1`、实播区间 `+1`（实播随终态单据永久留存在 coverage 中）；
  - 撤单：批准区间 `-1`。
- 并发安全来自 SQLite 写锁：`BEGIN IMMEDIATE` 在事务开始即取写锁，把并发受理串行化；
  连接设置 `busy_timeout = 30s`，竞争者排队而非报错。WAL 模式保证读写并发。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

首次启动自动播种示例访谈 `id=1`：时长 3,600,000ms（60 分钟），同意公开 600,000ms（10 分钟）。
设 `SEED_DEMO=0` 可关闭。SQLite 数据落在命名卷 `excerpt-data`（容器内 `/data/app.db`）。

## 在 /docs 演示：两张重叠的摘播单，先结一张，再撤一张

1. **`POST /orders`** 交单 #1：
   ```json
   {"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 300000}, {"start_ms": 600000, "end_ms": 660000}]}
   ```
   → 201，占额 360,000ms，剩余 240,000ms。
2. **`POST /orders`** 交单 #2（与 #1 在 `[240000,300000)` 重叠）：
   ```json
   {"interview_id": 1, "segments": [{"start_ms": 240000, "end_ms": 540000}]}
   ```
   → 201。重叠部分只占一份：并集 `[0,540000) ∪ [600000,660000)` = 600,000ms，恰好用满额度。
3. （可选）再 `POST /orders` 申请 `{"start_ms": 540000, "end_ms": 541000}`
   → **409，`excess_ms = 1000`**，整单退回。
4. **`POST /orders/1/settlement`** 结单 #1，回报实播片段：
   ```json
   {"segments": [{"start_ms": 10000, "end_ms": 70000}]}
   ```
   → 200，状态 SETTLED。实播 60,000ms 永久占额，未播部分释放，占用降为 360,000ms。
5. **`POST /orders/2/cancellation`** 撤单 #2 → 200，状态 CANCELLED，占用降为 60,000ms。
6. 对 #2 再 `POST /orders/2/settlement` → **409 拒收**（已撤单）；对 #1 重复结单同样 409。
7. **`GET /orders/1`** → 状态 SETTLED，访谈剩余额度 540,000ms。

`scripts/demo.sh` 自动走完整流程：`./scripts/demo.sh`（可用 `BASE_URL` 指定服务地址）。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/interviews` | 登记访谈（时长、同意公开总毫秒数） |
| GET | `/interviews/{id}` | 查询访谈额度（已占用 / 剩余） |
| POST | `/orders` | 申请摘播单；409 报 `excess_ms` |
| GET | `/orders/{id}` | 查单：状态 + 访谈剩余额度 |
| POST | `/orders/{id}/settlement` | 凭单号回报实播片段并结单 |
| POST | `/orders/{id}/cancellation` | 撤销未播单据 |

错误均为结构化 JSON：`{"detail": {"error": 错误码, "message": ..., ...}}`，
错误码：`QUOTA_EXCEEDED` / `ORDER_NOT_PENDING` / `REPORT_OUT_OF_APPROVED_RANGE` /
`SEGMENT_OUT_OF_RANGE` / `INTERVIEW_NOT_FOUND` / `ORDER_NOT_FOUND`。

## 本地开发与测试

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests/ -q                 # 23 个测试
DB_PATH=/tmp/app.db uvicorn app.main:app --reload
```

## 实测结果（交付前验证）

- `pytest`：**23  passed**（区间合并、覆盖表增减、超额回滚、结单释放、撤单、
  撤单/结单后拒收回报、越界回报 422、参数校验 422、并发不超卖等）。
- 真机走单（uvicorn + curl，`scripts/demo.sh` 全流程）：交单 #1/#2 → 超额 409
  （`excess_ms=1000`）→ 结单 #1（占额 600,000→360,000）→ 撤单 #2（→60,000）→
  撤单/结单后回报均 409 → 查单返回状态与剩余额度，全部符合预期。
- 并发实测：额度 500ms 的访谈上并发提交 10 张各 100ms 互不重疊的单，
  结果 **5 张 201、5 张 409（各报 `excess_ms=100`），最终 `used_ms=500`**，未超卖；
  另测 10 张完全相同的单并发提交全部受理（并集只占 100ms）。

## 待办

- 鉴权与操作审计（编辑身份、谁交的单/谁结的单）。
- 交单幂等键，防止客户端重试产生重复单据。
- 单据列表 / 分页查询接口（当前只有按 ID 查单）。
- 结单与回报分离：支持多次部分回报后再统一结单（当前一次回报即结单）。
- 数据迁移工具（如 Alembic）；多实例部署时切换 PostgreSQL（行锁替代库级写锁）。
- 指标与追踪（受理成功率、超额率、额度水位告警）。
- coverage 区间扫描目前按相交范围线性处理，单访谈区间极多时可换平衡树/区间树优化。
