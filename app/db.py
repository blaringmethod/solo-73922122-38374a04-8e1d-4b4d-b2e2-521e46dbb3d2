"""SQLite 连接、建表与旧库升级。

额度模型（实播 / 待播分开记账）：
- interviews.used_ms 是「该访谈当前被占用的去重毫秒数」的聚合列，等于
  settled_ms + pending_ms；受理新单只读这一行，不必逐张读取已结单。
- coverage 表按原录音位置保存合并后的占用区间（互不重疊），每行带三个计数：
    pending_count  尚未实播、且由待播单占用该段的次数
    settled_count  已实播、永久占用该段的单据数
    ref_count      合计 = pending_count + settled_count（>= 1）
- 一段首次实播后（settled_count 由 0 变 1），即使仍有别的待播单覆盖它，
  也清除该段的 pending_count；此后该段只算实播占额。
- 单据结单 / 撤单只释放「仍未实播且已无任何待播单覆盖」的部分。
- 单据生效先后即 orders.id 的分配顺序：受理在 BEGIN IMMEDIATE 写锁内插入单据，
  并发办单被串行化，后提交的单据 id 更大，重建时按 id 即可还原生效顺序。
"""

import sqlite3

from .intervals import normalize_segments, subtract_segments

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS interviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
    quota_ms    INTEGER NOT NULL CHECK (quota_ms >= 0),
    used_ms     INTEGER NOT NULL DEFAULT 0 CHECK (used_ms >= 0),
    settled_ms  INTEGER NOT NULL DEFAULT 0 CHECK (settled_ms >= 0),
    pending_ms  INTEGER NOT NULL DEFAULT 0 CHECK (pending_ms >= 0),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    interview_id INTEGER NOT NULL REFERENCES interviews(id),
    status       TEXT NOT NULL DEFAULT 'PENDING'
                 CHECK (status IN ('PENDING', 'SETTLED', 'CANCELLED')),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    settled_at   TEXT,
    cancelled_at TEXT
);

CREATE TABLE IF NOT EXISTS order_segments (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    kind     TEXT NOT NULL CHECK (kind IN ('APPROVED', 'ACTUAL')),
    start_ms INTEGER NOT NULL,
    end_ms   INTEGER NOT NULL,
    CHECK (start_ms < end_ms)
);
CREATE INDEX IF NOT EXISTS idx_order_segments_order ON order_segments(order_id);

CREATE TABLE IF NOT EXISTS coverage (
    interview_id  INTEGER NOT NULL REFERENCES interviews(id),
    start_ms      INTEGER NOT NULL,
    end_ms        INTEGER NOT NULL,
    ref_count     INTEGER NOT NULL CHECK (ref_count > 0),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
    settled_count INTEGER NOT NULL DEFAULT 0 CHECK (settled_count >= 0),
    PRIMARY KEY (interview_id, start_ms),
    CHECK (start_ms < end_ms),
    CHECK (ref_count = pending_count + settled_count)
);
"""

NEW_COVERAGE_DDL = """
CREATE TABLE coverage (
    interview_id  INTEGER NOT NULL REFERENCES interviews(id),
    start_ms      INTEGER NOT NULL,
    end_ms        INTEGER NOT NULL,
    ref_count     INTEGER NOT NULL CHECK (ref_count > 0),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
    settled_count INTEGER NOT NULL DEFAULT 0 CHECK (settled_count >= 0),
    PRIMARY KEY (interview_id, start_ms),
    CHECK (start_ms < end_ms),
    CHECK (ref_count = pending_count + settled_count)
)
"""


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def connect(db_path: str) -> sqlite3.Connection:
    # isolation_level=None -> 自动提交，事务由 BEGIN IMMEDIATE / COMMIT / ROLLBACK 显式控制。
    # BEGIN IMMEDIATE 在事务开始即取写锁，把并发受理串行化，保证不超卖。
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


# ---------------------------------------------------------------- 旧库升级

def _is_legacy(conn: sqlite3.Connection) -> bool:
    """旧库：coverage 只有单一 ref_count，没有 pending_count / settled_count。"""
    cols = table_columns(conn, "coverage")
    return "ref_count" in cols and not ({"pending_count", "settled_count"} & cols)


def _rebuild_coverage(
    conn: sqlite3.Connection,
) -> tuple[list[tuple], dict[int, tuple[int, int]]]:
    """从存量单据重建两类占额。

    返回 (coverage 行, 各访谈的 (settled_ms, pending_ms))。
    规则：已结单的实播区间永久占额；待播单的批准区间扣除已实播部分后计待播；
    同一访谈内分别取并集（同一段有多张单覆盖也只占一份）。实播优先于待播：
    一段只要已有实播，就不再产生待播计数。
    """
    settled: dict[int, list] = {}
    approved: dict[int, list] = {}
    pending_actual: dict[int, list] = {}
    for order in conn.execute("SELECT id, interview_id, status FROM orders ORDER BY id"):
        iid = order["interview_id"]
        segments: dict[str, list] = {"APPROVED": [], "ACTUAL": []}
        for r in conn.execute(
            "SELECT kind, start_ms, end_ms FROM order_segments WHERE order_id = ?",
            (order["id"],),
        ):
            segments[r["kind"]].append((r["start_ms"], r["end_ms"]))
        if order["status"] == "SETTLED":
            settled.setdefault(iid, []).extend(segments["ACTUAL"])
        elif order["status"] == "PENDING":
            approved.setdefault(iid, []).extend(segments["APPROVED"])
            pending_actual.setdefault(iid, []).extend(segments["ACTUAL"])

    rows: list[tuple] = []
    totals: dict[int, tuple[int, int]] = {}
    for iid in [r["id"] for r in conn.execute("SELECT id FROM interviews")]:
        settled_union = normalize_segments(settled.get(iid, []))
        pending_raw: list[tuple[int, int]] = list(pending_actual.get(iid, []))
        for seg in approved.get(iid, []):
            pending_raw.extend(subtract_segments([seg], settled_union))
        # 一段已有实播就不再记待播计数：实播并集优先。
        pending_union = subtract_segments(normalize_segments(pending_raw), settled_union)
        totals[iid] = (
            sum(e - s for s, e in settled_union),
            sum(e - s for s, e in pending_union),
        )
        for s, e in settled_union:
            rows.append((iid, s, e, 1, 0, 1))
        for s, e in pending_union:
            rows.append((iid, s, e, 1, 1, 0))
    return rows, totals


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """coverage 增加两类计数列，并按存量单据重建占额。

    调用方已在 BEGIN IMMEDIATE 事务内；任何异常整体回滚，原库保持不变，
    下次启动可从原库重试。
    """
    if "settled_ms" not in table_columns(conn, "interviews"):
        conn.execute("ALTER TABLE interviews ADD COLUMN settled_ms INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE interviews ADD COLUMN pending_ms INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE coverage RENAME TO coverage_legacy")
    conn.execute(NEW_COVERAGE_DDL)
    rows, totals = _rebuild_coverage(conn)
    conn.executemany(
        "INSERT INTO coverage "
        "(interview_id, start_ms, end_ms, ref_count, pending_count, settled_count) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("DROP TABLE coverage_legacy")
    for iid, (settled_ms, pending_ms) in totals.items():
        conn.execute(
            "UPDATE interviews SET settled_ms = ?, pending_ms = ?, used_ms = ? WHERE id = ?",
            (settled_ms, pending_ms, settled_ms + pending_ms, iid),
        )


def migrate(conn: sqlite3.Connection) -> None:
    """把库升到当前模型；新库只建表，旧库做一次可整体回滚的升级。

    注意：executescript 会先提交当前事务，所以建表必须在 BEGIN 之前完成；
    随后的 ALTER / 重建都在同一个 BEGIN IMMEDIATE 事务里，失败整体回滚。
    """
    conn.executescript(SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 旧库（单一 ref_count 覆盖表）或只有旧版 interviews 的库都需要重建占额。
        if _is_legacy(conn) or "settled_ms" not in table_columns(conn, "interviews"):
            _migrate_legacy(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()
