"""SQLite 连接与建表。

额度模型：
- interviews.used_ms 是「该访谈当前被占用的去重毫秒数」的聚合列，
  受理新单只需读这一行，不必逐张读取已结单。
- coverage 表保存按原录音位置合并后的占用区间（互不重疊、ref_count >= 1），
  重叠片段只计一份额度；used_ms 恒等于 coverage 区间长度之和。
"""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS interviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
    quota_ms    INTEGER NOT NULL CHECK (quota_ms >= 0),
    used_ms     INTEGER NOT NULL DEFAULT 0 CHECK (used_ms >= 0),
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
    interview_id INTEGER NOT NULL REFERENCES interviews(id),
    start_ms     INTEGER NOT NULL,
    end_ms       INTEGER NOT NULL,
    ref_count    INTEGER NOT NULL CHECK (ref_count > 0),
    PRIMARY KEY (interview_id, start_ms),
    CHECK (start_ms < end_ms)
);
"""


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


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
