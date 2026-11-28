"""FastAPI 入口。启动后访问 /docs 交互演示。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Body, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, repository
from .domain import MAX_PIECES
from .exceptions import DomainError
from .models import (
    BatchPiecesOut,
    CapacityUpdate,
    HealthOut,
    KilnOut,
    LoadRequest,
    LoadResult,
    PieceBatchCreate,
    PieceCreate,
    PiecesOut,
    PlanCacheStatsOut,
)
from .service import KilnService

DESCRIPTION = """
陶艺工坊装窑 API。

**规则**

- 窑容量 1–30 格，默认 30 格。
- 每窑最多登记 60 件陶件；单次登记最多 60 件。
- 每个陶件须填写占格数、釉号、烧成温区（上下限均含端点）。
- 同一釉号全窑共用一块占 1 格的试片，随该釉**首件**入窑；已装件继续占格。
- 全窑必须存在一个共用烧成温度，即所有陶件温区交集非空。
- 工人可任选未装件确认入窑；并发确认也保证「件数 + 试片」不超过容量，
  且入窑后仍有共用温度。
- 任何拒绝都会完整保留原有装窑记录。
- 查询同时给出已装件、使总件数最多的补装名单与补装后的共用温区。
- 补装建议一轮覆盖全部合法容量档（已占用格到 30）；同一组陶件状态下反复
  调整容量只取对应档结果，不重新选件。调小容量后上一档建议若已装不下，
  直接换成该档自己的名单；登记/入窑/卸窑后建议随新的陶件状态重算。

**演示步骤**：`POST /pieces` 登记 → `POST /kiln/load` 确认入窑 → `GET /kiln` 查看状态与补装建议
→ `PUT /kiln/capacity` 来回调容量 → `GET /kiln/plan-cache` 查看选件计算次数。
"""

PieceBody = PieceCreate | PieceBatchCreate | list[PieceCreate]


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("KILN_DB_PATH", repository.DEFAULT_DB_PATH)
    db = repository.Database(path)
    service = KilnService(db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 建表与初始行放在启动阶段，避免单纯 import 就生成数据库文件。
        db.initialize()
        yield
        app.state.db.close_shared()

    app = FastAPI(
        title="陶艺工坊装窑 API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "陶件", "description": "陶件登记与查询"},
            {"name": "装窑", "description": "确认入窑、容量与重置"},
            {"name": "查询", "description": "装窑状态与补装建议"},
            {"name": "系统", "description": "健康检查"},
        ],
    )
    app.state.service = service
    app.state.db = db

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.get("/health", response_model=HealthOut, tags=["系统"], summary="健康检查")
    def health() -> HealthOut:
        return HealthOut(status="ok", version=__version__)

    @app.post(
        "/pieces",
        response_model=BatchPiecesOut,
        status_code=201,
        tags=["陶件"],
        summary=f"登记陶件（单个对象、{{pieces:[...]}} 或数组，单次最多 {MAX_PIECES} 件）",
        responses={409: {"description": f"超过累计 {MAX_PIECES} 件上限或编号重复"}},
    )
    def register(
        body: Annotated[
            PieceBody,
            Body(
                openapi_examples={
                    "single": {
                        "summary": "登记单件",
                        "value": {
                            "code": "P-001",
                            "label": "青釉茶碗",
                            "slots": 2,
                            "glaze": "GLZ-A",
                            "temp_min": 1180,
                            "temp_max": 1220,
                        },
                    },
                    "batch": {
                        "summary": "批量登记两件",
                        "value": {
                            "pieces": [
                                {
                                    "code": "P-002",
                                    "slots": 1,
                                    "glaze": "GLZ-B",
                                    "temp_min": 1200,
                                    "temp_max": 1240,
                                },
                                {
                                    "code": "P-003",
                                    "slots": 3,
                                    "glaze": "GLZ-A",
                                    "temp_min": 1190,
                                    "temp_max": 1210,
                                },
                            ]
                        },
                    },
                }
            ),
        ],
    ) -> BatchPiecesOut:
        if isinstance(body, PieceBatchCreate):
            pieces = body.pieces
        elif isinstance(body, list):
            if not 1 <= len(body) <= MAX_PIECES:
                raise RequestValidationError(
                    [
                        {
                            "type": "value_error",
                            "loc": ("body",),
                            "msg": "数组长度必须在 1 到 60 之间",
                        }
                    ]
                )
            pieces = body
        else:
            pieces = [body]
        return service.register_pieces(pieces)

    @app.get(
        "/pieces",
        response_model=PiecesOut,
        tags=["陶件"],
        summary="列出陶件",
    )
    def list_pieces(
        loaded: Annotated[
            bool | None, Query(description="true 仅已装件；false 仅未装件；省略为全部")
        ] = None,
    ) -> PiecesOut:
        return service.list_pieces(loaded)

    @app.get(
        "/kiln",
        response_model=KilnOut,
        tags=["查询"],
        summary="装窑状态 + 最优补装名单 + 补装后共用温区（同一快照）",
    )
    def get_kiln() -> KilnOut:
        return service.get_kiln()

    @app.post(
        "/kiln/load",
        response_model=LoadResult,
        tags=["装窑"],
        summary="确认入窑（可多件整批提交，整批成功或整批拒绝）",
        responses={
            404: {"description": "陶件不存在"},
            409: {"description": "已装 / 容量不足 / 无共用温度，原记录不变"},
        },
    )
    def load_kiln(body: LoadRequest) -> LoadResult:
        return service.load(body.piece_ids)

    @app.get(
        "/kiln/plan-cache",
        response_model=PlanCacheStatsOut,
        tags=["查询"],
        summary="补装计算统计（轮次 / 直接取档次数 / 选件计算次数）",
    )
    def plan_cache() -> PlanCacheStatsOut:
        return PlanCacheStatsOut(**service.plan_stats())

    @app.put(
        "/kiln/capacity",
        response_model=KilnOut,
        tags=["装窑"],
        summary="调整容量（1–30；不得小于当前已占用格）",
    )
    def update_capacity(body: CapacityUpdate) -> KilnOut:
        return service.set_capacity(body.capacity)

    @app.post(
        "/kiln/reset",
        response_model=KilnOut,
        tags=["装窑"],
        summary="卸窑：所有已装件恢复为未装，登记记录保留",
    )
    def reset_kiln() -> KilnOut:
        return service.reset()

    return app


app = create_app()
