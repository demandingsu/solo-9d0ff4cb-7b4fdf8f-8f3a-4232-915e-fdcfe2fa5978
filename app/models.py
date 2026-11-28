"""请求与响应模型。温度单位为摄氏度，温区上下限均包含在温区内。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .domain import MAX_CAPACITY, MAX_PIECES


class PieceCreate(BaseModel):
    """登记一件陶件。"""

    model_config = ConfigDict(extra="forbid")

    code: str | None = Field(
        default=None,
        max_length=64,
        description="工坊自编号，可省略；若填写则必须唯一",
        examples=["P-001"],
    )
    label: str | None = Field(
        default=None, max_length=128, description="名称/备注，可省略", examples=["青釉茶碗"]
    )
    slots: int = Field(
        ge=1, le=MAX_CAPACITY, description="占用格数", examples=[2]
    )
    glaze: str = Field(
        min_length=1,
        max_length=64,
        description="釉号；同一窑内同釉号共用一块占 1 格的试片",
        examples=["GLZ-A"],
    )
    temp_min: int = Field(description="烧成温区下限（含端点，°C）", examples=[1180])
    temp_max: int = Field(description="烧成温区上限（含端点，°C）", examples=[1220])

    @field_validator("code", "label", "glaze", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        return value

    @model_validator(mode="after")
    def check_fields(self) -> PieceCreate:
        if not self.glaze:
            raise ValueError("釉号不能为空")
        if self.temp_min > self.temp_max:
            raise ValueError("温区下限不能大于上限")
        return self


class PieceBatchCreate(BaseModel):
    """批量登记；单次最多 60 件，且全库累计不超过 60 件。"""

    model_config = ConfigDict(extra="forbid")

    pieces: list[PieceCreate] = Field(min_length=1, max_length=MAX_PIECES)


class LoadRequest(BaseModel):
    """确认入窑。可一次确认多件，整批成功或整批拒绝。"""

    model_config = ConfigDict(extra="forbid")

    piece_ids: list[int] = Field(
        min_length=1, max_length=MAX_PIECES, description="待确认入窑的陶件 id，不可重复"
    )

    @field_validator("piece_ids")
    @classmethod
    def check_unique(cls, ids: list[int]) -> list[int]:
        if len(set(ids)) != len(ids):
            raise ValueError("piece_ids 不能重复")
        return ids


class CapacityUpdate(BaseModel):
    """调整窑容量，范围 1..30 格。"""

    model_config = ConfigDict(extra="forbid")

    capacity: int = Field(
        ge=1, le=MAX_CAPACITY, description="总格数，最多 30"
    )


class TemperatureRange(BaseModel):
    """共用烧成温区，含端点。"""

    min: int = Field(description="共同温区下限（含）")
    max: int = Field(description="共同温区上限（含）")


class PieceOut(BaseModel):
    id: int
    code: str | None
    label: str | None
    slots: int
    glaze: str
    temp_min: int
    temp_max: int
    loaded: bool
    loaded_at: str | None
    load_order: int | None
    brings_test_tile: bool = Field(
        description="已装件中是否为该釉首件（试片随此件入窑）"
    )


class TestTileOut(BaseModel):
    glaze: str
    slots: int
    owner_piece_id: int
    owner_piece_code: str | None


class RecommendationOut(BaseModel):
    pieces: list[PieceOut] = Field(description="建议补装的未装件（按 id 升序）")
    piece_count: int = Field(description="建议补装件数")
    additional_slots: int = Field(description="补装占用格数，含新增试片")
    additional_test_tiles: list[str] = Field(description="补装会新增的试片釉号")
    resulting_temperature: TemperatureRange | None = Field(
        description="补装后全窑共用温区；无已装件且无补装时为 null"
    )
    resulting_used_slots: int
    resulting_total_pieces: int = Field(description="补装后的已装总件数")


class KilnOut(BaseModel):
    revision: int = Field(description="装窑版本号；每次成功装窑/调整容量/重置递增，查询基于同一快照")
    capacity: int
    loaded_piece_count: int
    registered_piece_count: int
    piece_slots: int = Field(description="已装件自身占格合计")
    test_tile_slots: int = Field(description="试片占格合计，每个已出现釉号 1 格")
    used_slots: int
    remaining_slots: int
    common_temperature: TemperatureRange | None = Field(
        description="当前全窑共用温区；空窑时为 null"
    )
    test_tiles: list[TestTileOut]
    loaded_pieces: list[PieceOut] = Field(description="当前已装件，按入窑顺序")
    recommendation: RecommendationOut


class LoadResult(BaseModel):
    revision: int
    loaded_pieces: list[PieceOut] = Field(description="本次确认入窑的陶件")
    new_test_tiles: list[str] = Field(description="本次新入窑的试片釉号")
    used_slots: int
    remaining_slots: int
    common_temperature: TemperatureRange | None
    message: str


class BatchPiecesOut(BaseModel):
    created: list[PieceOut]
    registered_piece_count: int


class PiecesOut(BaseModel):
    registered_piece_count: int
    pieces: list[PieceOut]


class HealthOut(BaseModel):
    status: Annotated[str, Field(examples=["ok"])]
    version: str


class PlanCacheStatsOut(BaseModel):
    """补装计算观测值：同一组陶件状态只保留一轮计算结果。"""

    rounds: int = Field(description="实际执行补装计算的轮次（陶件状态变化才增加）")
    cache_hits: int = Field(description="直接取已有各档结果的查询/调容量次数")
    selection_computations: int = Field(
        description="累计候选温度选件计算次数；每轮每个候选温度最多一次"
    )
