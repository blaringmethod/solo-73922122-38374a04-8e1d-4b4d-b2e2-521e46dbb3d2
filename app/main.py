"""FastAPI 入口：口述史摘播额度服务。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, RedirectResponse

from . import db, schemas, service
from .errors import DomainError

DESCRIPTION = """
口述史编辑可把同一段访谈编进不同节目。本服务按「受访者同意公开的总毫秒数」控制摘播额度：

* 摘播单填写原录音上一个或多个**左闭右开**毫秒区间；
* 同一段访谈常被不同节目选用：**已实播的片段再次办单可复用占额**，受理只写单据、
  不重复占额，可直接在 /docs 演示；
* 占额分两类记账：**实播区间永久占额；待播次数只记在尚未实播的区间**。
  一段首次实播后，即使别的待播单仍覆盖它，也会清除该段的待播计数；
* 并发受理串行化，按生效先后计额，**超额整单退回并报差多少**；
* 凭单号回报实播片段（须在原批准范围内），**结单或撤单只释放仍未播、且已无待播单
  覆盖的部分**；原批准范围已全部播过的单据结单 / 撤单不写占额记录；
* 未播单据可撤，**撤单或结单后拒收播出回报**；写入失败时单据与额度一并回滚。
"""


def create_app(db_path: str | None = None, seed_demo: bool | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("DB_PATH", "/data/app.db")
    if seed_demo is None:
        seed_demo = os.environ.get("SEED_DEMO", "1") != "0"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(db_path)
        if seed_demo:
            conn = db.connect(db_path)
            try:
                service.seed_demo(conn)
            finally:
                conn.close()
        yield

    app = FastAPI(
        title="口述史摘播额度服务",
        version="1.0.0",
        description=DESCRIPTION,
        lifespan=lifespan,
    )
    app.state.db_path = db_path

    @app.exception_handler(DomainError)
    async def domain_error_handler(_, exc: DomainError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"error": exc.code, "message": exc.message, **exc.extra}},
        )

    def get_conn():
        conn = db.connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    # ------------------------------------------------------------ 访谈

    @app.post(
        "/interviews",
        status_code=201,
        response_model=schemas.InterviewStatus,
        tags=["访谈"],
        summary="登记访谈（时长与同意公开的总毫秒数）",
    )
    def create_interview(body: schemas.InterviewCreate, conn=Depends(get_conn)):
        return service.create_interview(conn, body.name, body.duration_ms, body.quota_ms)

    @app.get(
        "/interviews/{interview_id}",
        response_model=schemas.InterviewStatus,
        tags=["访谈"],
        summary="查询访谈额度（已占用 / 剩余）",
    )
    def get_interview(interview_id: int, conn=Depends(get_conn)):
        return service.get_interview(conn, interview_id)

    # ------------------------------------------------------------ 摘播单

    @app.post(
        "/orders",
        status_code=201,
        response_model=schemas.OrderOut,
        tags=["摘播单"],
        summary="申请摘播单（一个或多个左闭右开区间）",
        responses={409: {"description": "超额，整单退回并报差多少毫秒"}},
    )
    def create_order(body: schemas.OrderCreate, conn=Depends(get_conn)):
        segments = [(s.start_ms, s.end_ms) for s in body.segments]
        return service.create_order(conn, body.interview_id, segments)

    @app.get(
        "/orders/{order_id}",
        response_model=schemas.OrderOut,
        tags=["摘播单"],
        summary="查单：单据状态与访谈剩余额度",
    )
    def get_order(order_id: int, conn=Depends(get_conn)):
        return service.get_order(conn, order_id)

    @app.post(
        "/orders/{order_id}/settlement",
        response_model=schemas.OrderOut,
        tags=["摘播单"],
        summary="凭单号回报实播片段并结单（须在原批准范围内）",
        responses={
            409: {"description": "单据已结单或已撤单，拒收播出回报"},
            422: {"description": "实播片段超出原批准范围"},
        },
    )
    def settle_order(order_id: int, body: schemas.SettleRequest, conn=Depends(get_conn)):
        segments = [(s.start_ms, s.end_ms) for s in body.segments]
        return service.settle_order(conn, order_id, segments)

    @app.post(
        "/orders/{order_id}/cancellation",
        response_model=schemas.OrderOut,
        tags=["摘播单"],
        summary="撤销未播单据，释放批准额度",
        responses={409: {"description": "仅待播单据可撤销"}},
    )
    def cancel_order(order_id: int, conn=Depends(get_conn)):
        return service.cancel_order(conn, order_id)

    return app


app = create_app()
