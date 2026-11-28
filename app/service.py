"""应用服务：把持久层与装窑规则组合为用例。"""

from __future__ import annotations

from . import repository
from .domain import (
    MAX_PIECES,
    BackfillPlan,
    PieceRecord,
    SlotUsage,
    common_temperature,
    plan_backfill,
    slot_usage,
    validate_load,
)
from .exceptions import CapacityConflict
from .models import (
    BatchPiecesOut,
    KilnOut,
    LoadResult,
    PieceCreate,
    PieceOut,
    PiecesOut,
    RecommendationOut,
    TemperatureRange,
    TestTileOut,
)


def _test_tiles(loaded: list[PieceRecord]) -> list[TestTileOut]:
    owners: dict[str, PieceRecord] = {}
    for piece in loaded:
        owners.setdefault(piece.glaze, piece)
    return [
        TestTileOut(
            glaze=glaze,
            slots=1,
            owner_piece_id=owner.id,
            owner_piece_code=owner.code,
        )
        for glaze, owner in owners.items()
    ]


def _piece_out(piece: PieceRecord, first_glaze_ids: set[int]) -> PieceOut:
    return PieceOut(
        id=piece.id,
        code=piece.code,
        label=piece.label,
        slots=piece.slots,
        glaze=piece.glaze,
        temp_min=piece.temp_min,
        temp_max=piece.temp_max,
        loaded=piece.loaded,
        loaded_at=piece.loaded_at,
        load_order=piece.load_order,
        brings_test_tile=piece.id in first_glaze_ids,
    )


def _first_glaze_ids(loaded: list[PieceRecord]) -> set[int]:
    """已装件中每釉首个入窑的件（按 load_order）。"""
    seen: set[str] = set()
    ids: set[int] = set()
    for piece in sorted(loaded, key=lambda p: (p.load_order or 0, p.id)):
        if piece.glaze not in seen:
            seen.add(piece.glaze)
            ids.add(piece.id)
    return ids


def _recommended_first_ids(
    loaded: list[PieceRecord], plan_pieces: tuple[PieceRecord, ...]
) -> set[int]:
    """补装后带试片的件：已出现釉号沿用已装首件；新釉号取建议名单中的首件。"""
    ids = _first_glaze_ids(loaded)
    seen = {p.glaze for p in loaded}
    for piece in plan_pieces:
        if piece.glaze not in seen:
            seen.add(piece.glaze)
            ids.add(piece.id)
    return ids


def _range(pair: tuple[int, int] | None) -> TemperatureRange | None:
    if pair is None:
        return None
    return TemperatureRange(min=pair[0], max=pair[1])


class KilnService:
    def __init__(self, db: repository.Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ 写入
    def register_pieces(self, payloads: list[PieceCreate]) -> BatchPiecesOut:
        items = [p.model_dump() for p in payloads]
        with self.db.write() as conn:
            created = repository.create_pieces(conn, items, MAX_PIECES)
            total = repository.count_pieces(conn)
        # 新登记的件一律未装窑，因此不带试片。
        return BatchPiecesOut(
            created=[_piece_out(p, set()) for p in created],
            registered_piece_count=total,
        )

    def load(self, piece_ids: list[int]) -> LoadResult:
        with self.db.write() as conn:
            capacity, _ = repository.read_kiln(conn)
            loaded = repository.read_pieces(conn, loaded=True)
            all_by_id = {p.id: p for p in repository.read_pieces(conn)}
            requested = []
            missing = [pid for pid in piece_ids if pid not in all_by_id]
            if missing:
                from .exceptions import NotFoundError

                raise NotFoundError("陶件不存在", details={"missing_ids": missing})
            for pid in piece_ids:
                requested.append(all_by_id[pid])

            validate_load(loaded, requested, capacity)

            new_glazes = {p.glaze for p in requested} - {p.glaze for p in loaded}
            updated, revision = repository.load_pieces(conn, piece_ids)

            # 在一次事务内读取最终状态，保证返回数据与提交一致。
            final_loaded = repository.read_pieces(conn, loaded=True)
            usage = slot_usage(final_loaded)
            temperature = common_temperature(final_loaded)
            first_ids = _first_glaze_ids(final_loaded)

        new_glaze_order: list[str] = []
        for piece in updated:
            if piece.glaze in new_glazes and piece.glaze not in new_glaze_order:
                new_glaze_order.append(piece.glaze)

        return LoadResult(
            revision=revision,
            loaded_pieces=[_piece_out(p, first_ids) for p in updated],
            new_test_tiles=new_glaze_order,
            used_slots=usage.total,
            remaining_slots=capacity - usage.total,
            common_temperature=_range(temperature),
            message=(
                f"已确认 {len(updated)} 件入窑；"
                f"{'新增试片 ' + '、'.join(new_glaze_order) if new_glaze_order else '未新增试片'}"
            ),
        )

    def set_capacity(self, capacity: int) -> KilnOut:
        with self.db.write() as conn:
            current, _ = repository.read_kiln(conn)
            loaded = repository.read_pieces(conn, loaded=True)
            usage = slot_usage(loaded)
            if capacity < usage.total:
                raise CapacityConflict(
                    "新容量小于当前已占用格数，拒绝调整并保留原记录",
                    details={
                        "requested_capacity": capacity,
                        "used_piece_slots": usage.piece_slots,
                        "used_test_tile_slots": usage.test_tile_slots,
                        "used_slots": usage.total,
                    },
                )
            if capacity != current:
                repository.set_capacity(conn, capacity)
        return self.get_kiln()

    def reset(self) -> KilnOut:
        with self.db.write() as conn:
            repository.reset_kiln(conn)
        return self.get_kiln()

    # ------------------------------------------------------------------ 查询
    def get_kiln(self) -> KilnOut:
        with self.db.snapshot() as conn:
            capacity, revision = repository.read_kiln(conn)
            loaded = repository.read_pieces(conn, loaded=True)
            unloaded = repository.read_pieces(conn, loaded=False)
            total = repository.count_pieces(conn)
        return self._build_kiln_out(
            capacity=capacity,
            revision=revision,
            loaded=loaded,
            unloaded=unloaded,
            registered=total,
        )

    def _build_kiln_out(
        self,
        *,
        capacity: int,
        revision: int,
        loaded: list[PieceRecord],
        unloaded: list[PieceRecord],
        registered: int,
    ) -> KilnOut:
        usage: SlotUsage = slot_usage(loaded)
        temperature = common_temperature(loaded)
        plan: BackfillPlan = plan_backfill(loaded, unloaded, capacity)
        first_ids = _first_glaze_ids(loaded)
        # 补装后仍由「该釉首件」带试片：已装首件优先，其次补装顺序中的首件。
        recommended_first_ids = _recommended_first_ids(loaded, plan.pieces)
        resulting = plan.resulting_temperature

        resulting_used = usage.total + plan.additional_slots
        resulting_count = len(loaded) + len(plan.pieces)

        return KilnOut(
            revision=revision,
            capacity=capacity,
            loaded_piece_count=len(loaded),
            registered_piece_count=registered,
            piece_slots=usage.piece_slots,
            test_tile_slots=usage.test_tile_slots,
            used_slots=usage.total,
            remaining_slots=capacity - usage.total,
            common_temperature=_range(temperature),
            test_tiles=_test_tiles(loaded),
            loaded_pieces=[_piece_out(p, first_ids) for p in loaded],
            recommendation=RecommendationOut(
                pieces=[_piece_out(p, recommended_first_ids) for p in plan.pieces],
                piece_count=len(plan.pieces),
                additional_slots=plan.additional_slots,
                additional_test_tiles=list(plan.new_test_tiles),
                resulting_temperature=_range(resulting),
                resulting_used_slots=resulting_used,
                resulting_total_pieces=resulting_count,
            ),
        )

    def list_pieces(self, loaded: bool | None = None) -> PiecesOut:
        with self.db.snapshot() as conn:
            pieces = repository.read_pieces(conn, loaded=loaded)
            loaded_pieces = repository.read_pieces(conn, loaded=True)
            total = repository.count_pieces(conn)
        # 试片归属始终按全窑已装件判定，与筛选条件无关。
        first_ids = _first_glaze_ids(loaded_pieces)
        return PiecesOut(
            registered_piece_count=total,
            pieces=[_piece_out(p, first_ids) for p in pieces],
        )


def make_service(path: str | None = None) -> KilnService:
    db = repository.Database(path or repository.DEFAULT_DB_PATH)
    db.initialize()
    return KilnService(db)


__all__ = ["KilnService", "make_service"]
