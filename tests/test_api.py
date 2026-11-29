"""HTTP 层测试：交单、结单、撤单、查单与并发不超卖。"""

import threading

import pytest
from fastapi.testclient import TestClient

from app import db, service
from app.errors import QuotaExceeded
from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "api.db"), seed_demo=False)
    with TestClient(app) as c:
        yield c


def make_interview(client, duration_ms=10_000, quota_ms=1000):
    r = client.post(
        "/interviews",
        json={"name": "测试访谈", "duration_ms": duration_ms, "quota_ms": quota_ms},
    )
    assert r.status_code == 201, r.text
    return r.json()


class TestOrders:
    def test_create_and_get_order(self, client):
        make_interview(client)
        r = client.post(
            "/orders",
            json={
                "interview_id": 1,
                "segments": [
                    {"start_ms": 500, "end_ms": 900},
                    {"start_ms": 100, "end_ms": 500},  # 与上一段相邻，应合并
                ],
            },
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["status"] == "PENDING"
        assert body["approved_segments"] == [{"start_ms": 100, "end_ms": 900}]
        assert body["interview"]["used_ms"] == 800
        assert body["interview"]["remaining_ms"] == 200

        r = client.get(f"/orders/{body['id']}")
        assert r.status_code == 200
        assert r.json()["status"] == "PENDING"
        assert r.json()["interview"]["remaining_ms"] == 200

    def test_overlapping_orders_share_quota(self, client):
        make_interview(client, quota_ms=1000)
        client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 600}]})
        r = client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 300, "end_ms": 900}]})
        assert r.status_code == 201, r.text
        # 重叠的 [300,600) 只占一份：并集 [0,900) = 900ms
        assert r.json()["interview"]["used_ms"] == 900

    def test_quota_exceeded_reports_excess(self, client):
        make_interview(client, quota_ms=1000)
        client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 900}]})
        r = client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 800, "end_ms": 1300}]})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["error"] == "QUOTA_EXCEEDED"
        assert detail["excess_ms"] == 300  # 并集 [0,1300) = 1300ms，超 1000ms 额度 300ms
        # 整单退回：额度不变
        assert client.get("/interviews/1").json()["used_ms"] == 900

    def test_validation(self, client):
        make_interview(client, duration_ms=1000)
        bad = [
            {"interview_id": 1, "segments": []},  # 至少一段
            {"interview_id": 1, "segments": [{"start_ms": 5, "end_ms": 5}]},  # 空区间
            {"interview_id": 1, "segments": [{"start_ms": 9, "end_ms": 2}]},  # 终点<=起点
            {"interview_id": 1, "segments": [{"start_ms": -1, "end_ms": 2}]},  # 负起点
        ]
        for payload in bad:
            assert client.post("/orders", json=payload).status_code == 422, payload
        # 超出原录音时长
        r = client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 1001}]})
        assert r.status_code == 422
        assert r.json()["detail"]["error"] == "SEGMENT_OUT_OF_RANGE"
        # 访谈不存在
        assert client.post("/orders", json={"interview_id": 99, "segments": [{"start_ms": 0, "end_ms": 1}]}).status_code == 404

    def test_settle_within_approved(self, client):
        make_interview(client, quota_ms=1000)
        order = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 800}]}
        ).json()
        r = client.post(
            f"/orders/{order['id']}/settlement",
            json={"segments": [{"start_ms": 100, "end_ms": 300}]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "SETTLED"
        assert body["actual_segments"] == [{"start_ms": 100, "end_ms": 300}]
        # 实播 200ms 永久占额，未播 600ms 释放
        assert body["interview"]["used_ms"] == 200

    def test_settle_outside_approved_rejected(self, client):
        make_interview(client, quota_ms=1000)
        order = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 100, "end_ms": 300}]}
        ).json()
        r = client.post(
            f"/orders/{order['id']}/settlement",
            json={"segments": [{"start_ms": 0, "end_ms": 150}]},
        )
        assert r.status_code == 422
        assert r.json()["detail"]["error"] == "REPORT_OUT_OF_APPROVED_RANGE"
        # 单据仍待播，额度未动
        assert client.get(f"/orders/{order['id']}").json()["status"] == "PENDING"
        assert client.get("/interviews/1").json()["used_ms"] == 200

    def test_report_rejected_after_settle_or_cancel(self, client):
        make_interview(client, quota_ms=1000)
        o1 = client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 100}]}).json()
        o2 = client.post("/orders", json={"interview_id": 1, "segments": [{"start_ms": 200, "end_ms": 300}]}).json()
        client.post(f"/orders/{o1['id']}/settlement", json={"segments": [{"start_ms": 0, "end_ms": 50}]})
        client.post(f"/orders/{o2['id']}/cancellation")
        for oid in (o1["id"], o2["id"]):
            r = client.post(f"/orders/{oid}/settlement", json={"segments": []})
            assert r.status_code == 409
            assert r.json()["detail"]["error"] == "ORDER_NOT_PENDING"
        # 重复撤单同样拒绝
        assert client.post(f"/orders/{o2['id']}/cancellation").status_code == 409

    def test_cancel_pending_releases(self, client):
        make_interview(client, quota_ms=1000)
        order = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 800}]}
        ).json()
        r = client.post(f"/orders/{order['id']}/cancellation")
        assert r.status_code == 200
        assert r.json()["status"] == "CANCELLED"
        assert client.get("/interviews/1").json()["used_ms"] == 0

    def test_get_missing_order_404(self, client):
        assert client.get("/orders/42").status_code == 404


class TestConcurrency:
    """并发受理不超卖：10 个线程各申请 100ms 互不重疊区间，额度 500ms。"""

    def test_concurrent_orders_never_exceed_quota(self, tmp_path):
        path = str(tmp_path / "conc.db")
        db.init_db(path)
        conn = db.connect(path)
        service.create_interview(conn, "并发测试", 1_000_000, 500)
        conn.close()

        outcomes, lock = [], threading.Lock()

        def worker(i):
            c = db.connect(path)
            try:
                service.create_order(c, 1, [(i * 100, i * 100 + 100)])
                with lock:
                    outcomes.append("accepted")
            except QuotaExceeded:
                with lock:
                    outcomes.append("rejected")
            finally:
                c.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert outcomes.count("accepted") == 5
        assert outcomes.count("rejected") == 5
        conn = db.connect(path)
        assert service.get_interview(conn, 1)["used_ms"] == 500
        conn.close()

    def test_concurrent_identical_orders_all_fit_in_union(self, tmp_path):
        path = str(tmp_path / "conc2.db")
        db.init_db(path)
        conn = db.connect(path)
        service.create_interview(conn, "并发测试", 1_000_000, 100)
        conn.close()

        errors = []

        def worker():
            c = db.connect(path)
            try:
                service.create_order(c, 1, [(0, 100)])
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                c.close()

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors  # 同一段区间重疊只占一份，10 单全部受理
        conn = db.connect(path)
        assert service.get_interview(conn, 1)["used_ms"] == 100
        conn.close()


class TestReplayOnAiredSegment:
    """已播片段再次办单：受理只写单据，不重复占额；结单 / 撤单也不动额度。"""

    def test_replay_after_broadcast_flow(self, client):
        make_interview(client, quota_ms=1000)
        first = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 600}]}
        ).json()
        client.post(
            f"/orders/{first['id']}/settlement",
            json={"segments": [{"start_ms": 0, "end_ms": 400}]},
        )
        used_before = client.get("/interviews/1").json()

        replay = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 100, "end_ms": 300}]}
        )
        assert replay.status_code == 201
        body = replay.json()
        assert body["interview"]["used_ms"] == used_before["used_ms"] == 400
        assert body["interview"]["settled_ms"] == 400
        assert body["interview"]["pending_ms"] == 0

        # 复播单结单：只落单据，额度不动
        r = client.post(
            f"/orders/{body['id']}/settlement",
            json={"segments": [{"start_ms": 100, "end_ms": 300}]},
        )
        assert r.status_code == 200
        assert r.json()["interview"]["used_ms"] == 400
        assert r.json()["actual_segments"] == [{"start_ms": 100, "end_ms": 300}]

    def test_pending_still_covered_by_other_order_kept(self, client):
        make_interview(client, quota_ms=1000)
        o1 = client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 0, "end_ms": 600}]}
        ).json()
        client.post(
            "/orders", json={"interview_id": 1, "segments": [{"start_ms": 400, "end_ms": 800}]}
        )
        # 结单 #1 只播 [0,200)：[200,400) 释放，[400,600) 仍被待播单覆盖，保留
        r = client.post(
            f"/orders/{o1['id']}/settlement",
            json={"segments": [{"start_ms": 0, "end_ms": 200}]},
        )
        assert r.status_code == 200
        interview = r.json()["interview"]
        assert interview["used_ms"] == 600  # [0,200) 实播 + [200,800) 待播
        assert interview["settled_ms"] == 200
        assert interview["pending_ms"] == 400
