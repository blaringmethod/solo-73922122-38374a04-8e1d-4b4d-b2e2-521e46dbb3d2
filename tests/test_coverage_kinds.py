"""两类占额（实播 / 待播）的单元与升级测试。

覆盖需求中的关键场景：
- 已播片段再次办单：只写单据，不再增加占额；
- 一段首次实播后清除该段待播计数，即使别的待播单仍覆盖它；
- 结单 / 撤单只释放仍未播且已无待播单覆盖的部分；
- 纯复播、批准范围已全部播过的结单 / 撤单不写占额记录；
- 写入失败整单回滚，单据与额度照旧；
- 旧 SQLite 库升级后区分两类占额，升级失败可从原库重试。
"""

import sqlite3

import pytest

from app import db, service
from app.errors import QuotaExceeded


@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "unit.db")
    db.init_db(path)
    c = db.connect(path)
    yield c
    c.close()


def coverage_snapshot(conn):
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT interview_id, start_ms, end_ms, ref_count, pending_count, "
            "settled_count FROM coverage ORDER BY interview_id, start_ms"
        )
    ]


def usage(conn):
    row = service.get_interview(conn, 1)
    return row["used_ms"], row["pending_ms"], row["settled_ms"]


class TestReplayOrders:
    def test_order_fully_inside_settled_segment_writes_only_order(self, conn):
        service.create_interview(conn, "t", 10_000, 10_000)
        first = service.create_order(conn, 1, [(0, 1000)])
        service.settle_order(conn, first["id"], [(0, 1000)])
        before = coverage_snapshot(conn)

        replay = service.create_order(conn, 1, [(200, 800)])

        assert replay["status"] == "PENDING"
        assert coverage_snapshot(conn) == before  # 占额表一次都没写
        assert usage(conn) == (1000, 0, 1000)
        # 单据本身仍然落库，可在 /docs 查到
        assert service.get_order(conn, replay["id"])["approved_segments"] == [
            {"start_ms": 200, "end_ms": 800}
        ]

    def test_replay_order_settled_later_does_not_add_usage(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        first = service.create_order(conn, 1, [(0, 1000)])
        service.settle_order(conn, first["id"], [(0, 1000)])
        replay = service.create_order(conn, 1, [(100, 900)])
        before = coverage_snapshot(conn)

        service.settle_order(conn, replay["id"], [(100, 900)])

        assert coverage_snapshot(conn) == before
        assert usage(conn) == (1000, 0, 1000)

    def test_create_order_does_not_read_historical_orders(self, conn, monkeypatch):
        service.create_interview(conn, "t", 10_000, 10_000)
        first = service.create_order(conn, 1, [(0, 500)])
        service.settle_order(conn, first["id"], [(0, 500)])
        for i in range(5):
            o = service.create_order(conn, 1, [(500 + i, 600 + i)])
            service.settle_order(conn, o["id"], [(500 + i, 600 + i)])

        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        monkeypatch.setattr(service, "get_order", lambda *_a, **_k: {})
        try:
            service.create_order(conn, 1, [(6000, 7000)])
        finally:
            conn.set_trace_callback(None)
        lowered = " ".join(statements).lower()
        assert "from orders" not in lowered
        assert "from order_segments" not in lowered
        assert "status" not in lowered


class TestTwoKindCoverage:
    def test_first_broadcast_clears_pending_on_that_segment(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 1000)])
        service.create_order(conn, 1, [(0, 400)])  # 与 #1 完全重叠
        assert usage(conn) == (1000, 1000, 0)

        service.settle_order(conn, o1["id"], [(0, 100)])  # 只播出重叠段的一部分
        # [0,100) 首次实播：实播 100ms 永久占额，且该段待播计数清零；
        # [100,400) 仍有 #2 覆盖，继续算待播；#1 剩下的 [400,1000) 无待播单覆盖，
        # 结单时释放。
        assert usage(conn) == (400, 300, 100)
        row = conn.execute(
            "SELECT pending_count, settled_count FROM coverage "
            "WHERE interview_id = 1 AND start_ms = 0"
        ).fetchone()
        assert (row["pending_count"], row["settled_count"]) == (0, 1)

    def test_cancel_releases_only_unbroadcast_uncovered(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 400)])
        o2 = service.create_order(conn, 1, [(0, 1000)])
        service.settle_order(conn, o1["id"], [(0, 400)])
        # o2 的 [0,400) 已被实播，不再有待播计数；[400,1000) 仍是待播。
        assert usage(conn) == (1000, 600, 400)

        service.cancel_order(conn, o2["id"])

        assert usage(conn) == (400, 0, 400)

    def test_settle_releases_only_unbroadcast_uncovered(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 600)])
        service.create_order(conn, 1, [(300, 900)])
        assert usage(conn) == (900, 900, 0)
        # 结单 #1 只播 [0,100)：实播 100ms 永久占额；#1 剩下的 [100,600) 中
        # [300,600) 仍被 #2 覆盖保留待播，只释放 [100,300)。
        service.settle_order(conn, o1["id"], [(0, 100)])
        assert usage(conn) == (700, 600, 100)  # [0,100) 实播 + [100,900) 待播

    def test_settle_fully_already_broadcast_range_writes_nothing(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 500)])
        service.settle_order(conn, o1["id"], [(0, 500)])
        o2 = service.create_order(conn, 1, [(100, 400)])  # 纯复播单
        before = coverage_snapshot(conn)

        service.settle_order(conn, o2["id"], [(100, 400)])

        assert coverage_snapshot(conn) == before
        assert usage(conn) == (500, 0, 500)

    def test_cancel_fully_already_broadcast_range_writes_nothing(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 500)])
        service.settle_order(conn, o1["id"], [(0, 500)])
        o2 = service.create_order(conn, 1, [(100, 400)])
        before = coverage_snapshot(conn)

        service.cancel_order(conn, o2["id"])

        assert coverage_snapshot(conn) == before
        assert usage(conn) == (500, 0, 500)

    def test_empty_settlement_releases_uncovered_approved(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        o1 = service.create_order(conn, 1, [(0, 700)])
        o2 = service.create_order(conn, 1, [(500, 900)])
        assert usage(conn) == (900, 900, 0)

        service.settle_order(conn, o1["id"], [])  # 整单未播
        # [0,500) 释放；[500,700) 仍被 #2 覆盖，保留待播。
        assert usage(conn) == (400, 400, 0)
        assert service.get_interview(conn, 1)["remaining_ms"] == 600


class TestWriteFailure:
    def test_failed_coverage_write_rolls_back_order_and_quota(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        service.create_order(conn, 1, [(0, 300)])
        conn.execute(
            "CREATE TRIGGER fail_coverage BEFORE INSERT ON coverage "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        orders_before = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]

        with pytest.raises(sqlite3.IntegrityError):
            service.create_order(conn, 1, [(400, 600)])

        assert conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == orders_before
        assert usage(conn) == (300, 300, 0)

        conn.execute("DROP TRIGGER fail_coverage")
        order = service.create_order(conn, 1, [(400, 600)])
        assert order["status"] == "PENDING"
        assert usage(conn) == (500, 500, 0)

    def test_quota_exceeded_leaves_quota_untouched(self, conn):
        service.create_interview(conn, "t", 10_000, 500)
        service.create_order(conn, 1, [(0, 400)])
        with pytest.raises(QuotaExceeded):
            service.create_order(conn, 1, [(400, 700)])
        assert usage(conn) == (400, 400, 0)
        assert service.get_interview(conn, 1)["remaining_ms"] == 100


# ---------------------------------------------------------------- 旧库升级

OLD_SCHEMA = """
CREATE TABLE interviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
    quota_ms INTEGER NOT NULL CHECK (quota_ms >= 0),
    used_ms INTEGER NOT NULL DEFAULT 0 CHECK (used_ms >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    interview_id INTEGER NOT NULL REFERENCES interviews(id),
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    settled_at TEXT,
    cancelled_at TEXT
);
CREATE TABLE order_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    kind TEXT NOT NULL CHECK (kind IN ('APPROVED', 'ACTUAL')),
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    CHECK (start_ms < end_ms)
);
CREATE TABLE coverage (
    interview_id INTEGER NOT NULL REFERENCES interviews(id),
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    ref_count INTEGER NOT NULL CHECK (ref_count > 0),
    PRIMARY KEY (interview_id, start_ms),
    CHECK (start_ms < end_ms)
);
"""


def make_old_db(path):
    """构造旧库：一张已结单实播 [0,300)，一张待播批准 [0,500)，占额 500。"""
    c = sqlite3.connect(path)
    c.executescript(OLD_SCHEMA)
    c.execute("INSERT INTO interviews (name, duration_ms, quota_ms, used_ms) "
              "VALUES ('旧访谈', 10000, 1000, 500)")
    c.execute("INSERT INTO orders (interview_id, status) VALUES (1, 'SETTLED')")
    c.execute("INSERT INTO orders (interview_id, status) VALUES (1, 'PENDING')")
    c.execute("INSERT INTO order_segments (order_id, kind, start_ms, end_ms) "
              "VALUES (1, 'APPROVED', 0, 300)")
    c.execute("INSERT INTO order_segments (order_id, kind, start_ms, end_ms) "
              "VALUES (1, 'ACTUAL', 0, 300)")
    c.execute("INSERT INTO order_segments (order_id, kind, start_ms, end_ms) "
              "VALUES (2, 'APPROVED', 0, 500)")
    # 旧模型：并集 [0,500) 计一份占额
    c.execute("INSERT INTO coverage (interview_id, start_ms, end_ms, ref_count) "
              "VALUES (1, 0, 500, 2)")
    c.commit()
    c.close()


class TestLegacyMigration:
    def test_upgrade_separates_two_kinds(self, tmp_path):
        path = str(tmp_path / "legacy.db")
        make_old_db(path)

        db.init_db(path)
        conn = db.connect(path)
        try:
            assert usage(conn) == (500, 200, 300)
            rows = coverage_snapshot(conn)
            assert (1, 0, 300, 1, 0, 1) in rows  # 实播永久
            assert (1, 300, 500, 1, 1, 0) in rows  # 待播只记未实播部分
            assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
            # 升级后业务照常：再办已播片段只写单据
            before = coverage_snapshot(conn)
            service.create_order(conn, 1, [(50, 100)])
            assert coverage_snapshot(conn) == before
        finally:
            conn.close()

    def test_failed_upgrade_keeps_original_and_can_retry(self, tmp_path, monkeypatch):
        path = str(tmp_path / "legacy.db")
        make_old_db(path)
        original = sqlite3.connect(path)
        original_rows = original.execute(
            "SELECT interview_id, start_ms, end_ms, ref_count FROM coverage ORDER BY start_ms"
        ).fetchall()
        original.close()

        def boom(_conn):
            raise RuntimeError("模拟升级中断")

        monkeypatch.setattr(db, "_rebuild_coverage", boom)
        with pytest.raises(RuntimeError):
            db.init_db(path)

        # 原库保持旧模型，可再次从原库重试
        conn = db.connect(path)
        cols = db.table_columns(conn, "coverage")
        assert "pending_count" not in cols and "settled_count" not in cols
        assert [tuple(r) for r in conn.execute(
            "SELECT interview_id, start_ms, end_ms, ref_count "
            "FROM coverage ORDER BY start_ms"
        ).fetchall()] == original_rows
        conn.close()

        monkeypatch.undo()
        db.init_db(path)
        conn = db.connect(path)
        try:
            assert usage(conn) == (500, 200, 300)
        finally:
            conn.close()

    def test_migrated_usage_matches_recomputed_coverage(self, tmp_path):
        path = str(tmp_path / "legacy.db")
        make_old_db(path)
        db.init_db(path)
        conn = db.connect(path)
        try:
            settled = sum(
                e_s - s for s, e_s, st in (
                    (r["start_ms"], r["end_ms"], r["settled_count"])
                    for r in conn.execute("SELECT * FROM coverage")
                ) if st > 0
            )
            assert settled == 300
            assert usage(conn) == (500, 200, 300)
        finally:
            conn.close()


class TestConcurrentCreate:
    """同一访谈并发办单：按生效先后计额，不超卖。"""

    def test_overlapping_concurrent_orders_serialized(self, tmp_path):
        import threading

        path = str(tmp_path / "conc.db")
        db.init_db(path)
        conn = db.connect(path)
        service.create_interview(conn, "c", 10_000, 1000)
        conn.close()

        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def worker(start: int):
            c = db.connect(path)
            try:
                order = service.create_order(c, 1, [(start, start + 600)])
                with lock:
                    results.append((order["id"], "ok"))
            except QuotaExceeded:
                with lock:
                    results.append((-1, "exceeded"))
            finally:
                c.close()

        threads = [threading.Thread(target=worker, args=(s,)) for s in (0, 300, 600)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 任意两张 600ms 单并集至少 900ms，三张一起必然超额；串行化后
        # 结果应是「两张受理、一张 409」（前两张并集 ≤1000）。
        assert [r[1] for r in results].count("ok") == 2
        assert [r[1] for r in results].count("exceeded") == 1
        conn = db.connect(path)
        try:
            used = service.get_interview(conn, 1)["used_ms"]
            assert used <= 1000
            # 受理单据的 id 顺序即生效顺序，且额度等于其并集
            ids = sorted(i for i, outcome in results if outcome == "ok")
            approved = []
            for oid in ids:
                approved += service._order_segments(conn, oid, "APPROVED")
            union = service.normalize_segments(approved)
            assert used == sum(e - s for s, e in union)
        finally:
            conn.close()

    def test_settle_failure_rolls_back_usage(self, tmp_path):
        path = str(tmp_path / "unit.db")
        db.init_db(path)
        conn = db.connect(path)
        service.create_interview(conn, "t", 10_000, 1000)
        order = service.create_order(conn, 1, [(0, 500)])
        conn.execute(
            "CREATE TRIGGER fail_cov BEFORE INSERT ON coverage "
            "BEGIN SELECT RAISE(ABORT, 'write failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            service.settle_order(conn, order["id"], [(0, 100)])
        assert service.get_order(conn, order["id"])["status"] == "PENDING"
        assert usage(conn) == (500, 500, 0)
        conn.close()
