"""区间工具与覆盖表的单元测试。"""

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


class TestNormalize:
    def test_merges_overlapping_and_adjacent(self):
        assert service.normalize_segments([(10, 20), (0, 10), (5, 8), (30, 40)]) == [
            (0, 20),
            (30, 40),
        ]

    def test_disjoint_kept(self):
        assert service.normalize_segments([(0, 5), (10, 20)]) == [(0, 5), (10, 20)]


class TestCoveredBy:
    def test_inside(self):
        assert service.covered_by([(5, 8), (12, 15)], [(0, 10), (10, 20)])

    def test_outside(self):
        assert not service.covered_by([(8, 12)], [(0, 10)])
        assert not service.covered_by([(0, 5)], [(10, 20)])
        assert not service.covered_by([(0, 5)], [])


class TestCoverage:
    def test_overlap_counts_once(self, conn):
        service.create_interview(conn, "t", 1000, 10_000)
        service.adjust_coverage(conn, 1, [(0, 500)], +1)
        service.adjust_coverage(conn, 1, [(250, 750)], +1)
        assert service.get_interview(conn, 1)["used_ms"] == 750  # 并集 [0,750)

    def test_add_remove_roundtrip(self, conn):
        service.create_interview(conn, "t", 1000, 10_000)
        service.adjust_coverage(conn, 1, [(0, 500)], +1)
        service.adjust_coverage(conn, 1, [(250, 750)], +1)
        service.adjust_coverage(conn, 1, [(0, 500)], -1)
        assert service.get_interview(conn, 1)["used_ms"] == 500  # 只剩 [250,750)
        service.adjust_coverage(conn, 1, [(250, 750)], -1)
        assert service.get_interview(conn, 1)["used_ms"] == 0
        rows = conn.execute("SELECT COUNT(*) AS n FROM coverage").fetchone()
        assert rows["n"] == 0

    def test_partial_release_keeps_remainder(self, conn):
        service.create_interview(conn, "t", 1000, 10_000)
        service.adjust_coverage(conn, 1, [(100, 900)], +1)
        service.adjust_coverage(conn, 1, [(300, 600)], -1)
        assert service.get_interview(conn, 1)["used_ms"] == 500  # [100,300)+[600,900)


class TestOrderFlow:
    def test_quota_exceeded_rolls_back_and_reports_excess(self, conn):
        service.create_interview(conn, "t", 10_000, 500)
        service.create_order(conn, 1, [(0, 400)])
        with pytest.raises(QuotaExceeded) as exc:
            service.create_order(conn, 1, [(400, 700)])  # 400+300=700 > 500
        assert exc.value.extra["excess_ms"] == 200
        # 整单退回：额度未变，单据未残留
        assert service.get_interview(conn, 1)["used_ms"] == 400
        assert conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 1

    def test_fully_overlapping_order_is_free(self, conn):
        service.create_interview(conn, "t", 10_000, 500)
        service.create_order(conn, 1, [(0, 500)])
        service.create_order(conn, 1, [(100, 200)])  # 完全落在已有占用内
        assert service.get_interview(conn, 1)["used_ms"] == 500

    def test_settle_releases_unbroadcast(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        order = service.create_order(conn, 1, [(0, 800)])
        service.settle_order(conn, order["id"], [(100, 300)])
        assert service.get_interview(conn, 1)["used_ms"] == 200  # 实播永久占额

    def test_settle_empty_releases_everything(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        order = service.create_order(conn, 1, [(0, 800)])
        service.settle_order(conn, order["id"], [])
        assert service.get_interview(conn, 1)["used_ms"] == 0

    def test_cancel_releases(self, conn):
        service.create_interview(conn, "t", 10_000, 1000)
        order = service.create_order(conn, 1, [(0, 800)])
        service.cancel_order(conn, order["id"])
        assert service.get_interview(conn, 1)["used_ms"] == 0
