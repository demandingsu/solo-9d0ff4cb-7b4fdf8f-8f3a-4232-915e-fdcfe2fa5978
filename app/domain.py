"""装窑领域规则：试片共用、容量与共用温区约束、补装最优化。

本模块不依赖数据库与框架，便于单元测试。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

MAX_CAPACITY = 30
MAX_PIECES = 60


@dataclass(frozen=True)
class PieceRecord:
    id: int
    code: str | None
    label: str | None
    slots: int
    glaze: str
    temp_min: int
    temp_max: int
    loaded: bool = False
    loaded_at: str | None = None
    load_order: int | None = None


@dataclass(frozen=True)
class SlotUsage:
    piece_slots: int
    test_tile_slots: int

    @property
    def total(self) -> int:
        return self.piece_slots + self.test_tile_slots


@dataclass(frozen=True)
class BackfillPlan:
    pieces: tuple[PieceRecord, ...]
    additional_slots: int
    new_test_tiles: tuple[str, ...]
    resulting_temperature: tuple[int, int] | None


def slot_usage(loaded: Sequence[PieceRecord]) -> SlotUsage:
    """已装件占格：陶件自身格数 + 每个已出现釉号一块 1 格试片。"""
    return SlotUsage(
        piece_slots=sum(p.slots for p in loaded),
        test_tile_slots=len({p.glaze for p in loaded}),
    )


def common_temperature(pieces: Sequence[PieceRecord]) -> tuple[int, int] | None:
    """返回全部陶件的共用温区（含端点）；空集合返回 None。

    温区交集为空时返回 ``(lo, hi)`` 且 ``lo > hi``，调用方据此判定无共用温度。
    """
    if not pieces:
        return None
    return (
        max(p.temp_min for p in pieces),
        min(p.temp_max for p in pieces),
    )


def _better(a: tuple[int, int, tuple[int, ...]], b: tuple[int, int, tuple[int, ...]] | None) -> bool:
    """候选 (件数, 占用格, id 序列) 的比较规则。

    件数最多优先；件数相同占用格最少优先；再相同按 id 序列定序，保证结果确定。
    """
    if b is None:
        return True
    if a[0] != b[0]:
        return a[0] > b[0]
    if a[1] != b[1]:
        return a[1] < b[1]
    return a[2] < b[2]


def _max_count_selection(
    eligible: Sequence[PieceRecord],
    existing_glazes: set[str],
    budget: int,
) -> tuple[int, int, tuple[int, ...]]:
    """在给定候选与格数预算下，使件数最多的选择。

    同釉的 k 件共用一块试片：新釉号首次出现时额外占 1 格。
    返回 (件数, 新增占用格, 选中 id 升序元组)。
    """
    groups: dict[str, list[PieceRecord]] = {}
    for piece in eligible:
        groups.setdefault(piece.glaze, []).append(piece)

    # dp[used] = (件数, 选中 id 升序元组)，used 为精确占用格（含试片）。
    dp: list[tuple[int, tuple[int, ...]] | None] = [None] * (budget + 1)
    dp[0] = (0, ())

    for glaze in sorted(groups):
        # 同釉内按格数、id 升序，取前 k 件即为该釉取 k 件时占用最少且确定的方案。
        items = sorted(groups[glaze], key=lambda p: (p.slots, p.id))
        tile_cost = 0 if glaze in existing_glazes else 1
        next_dp = list(dp)  # k = 0
        for used, state in enumerate(dp):
            if state is None:
                continue
            count, chosen = state
            prefix_slots = 0
            picked: list[int] = []
            for k, piece in enumerate(items, start=1):
                prefix_slots += piece.slots
                picked.append(piece.id)
                new_used = used + prefix_slots + tile_cost
                if new_used > budget:
                    break
                candidate = (count + k, tuple(sorted(chosen + tuple(picked))))
                current = next_dp[new_used]
                if current is None or _better((candidate[0], new_used, candidate[1]), (current[0], new_used, current[1])):
                    next_dp[new_used] = candidate
        dp = next_dp

    best: tuple[int, int, tuple[int, ...]] | None = None
    for used, state in enumerate(dp):
        if state is None:
            continue
        candidate = (state[0], used, state[1])
        if _better(candidate, best):
            best = candidate
    assert best is not None
    return best


def plan_backfill(
    loaded: Sequence[PieceRecord],
    candidates: Sequence[PieceRecord],
    capacity: int,
) -> BackfillPlan:
    """计算补装名单：在剩余容量与共用温度约束下使总件数最多。

    温度约束等价于：存在一个温度 t，使已装件与补装件全部包含 t。最优方案中
    t 必等于已装件温区下限 ``low`` 或某件补装件的温区下限，因此只需枚举这些 t。
    """
    usage = slot_usage(loaded)
    if usage.total > capacity:
        raise ValueError("当前装窑占用已超过容量")
    budget = capacity - usage.total
    loaded_glazes = {p.glaze for p in loaded}
    loaded_temperature = common_temperature(loaded)
    if loaded_temperature is not None and loaded_temperature[0] > loaded_temperature[1]:
        raise ValueError("当前已装件不存在共用温度")

    if loaded_temperature is None:
        low, high = None, None
        lo_candidates = {p.temp_min for p in candidates}
    else:
        low, high = loaded_temperature
        lo_candidates = {low}
        lo_candidates.update(
            p.temp_min for p in candidates if low <= p.temp_min <= high
        )

    best_ids: tuple[int, ...] | None = None
    best_score: tuple[int, int, tuple[int, ...]] | None = None
    for lo in sorted(lo_candidates):
        eligible = [p for p in candidates if p.temp_min <= lo <= p.temp_max]
        if not eligible:
            continue
        count, used, ids = _max_count_selection(eligible, loaded_glazes, budget)
        score = (count, used, ids)
        if _better(score, best_score):
            best_score = score
            best_ids = ids

    if best_ids is None:
        best_ids = ()
    by_id = {p.id: p for p in candidates}
    selected = tuple(by_id[i] for i in sorted(best_ids))

    new_glazes = {p.glaze for p in selected if p.glaze not in loaded_glazes}
    # 试片随该釉首件入窑：按选中件的入窑顺序排列新增试片。
    ordered_new_glazes: list[str] = []
    for piece in selected:
        if piece.glaze in new_glazes and piece.glaze not in ordered_new_glazes:
            ordered_new_glazes.append(piece.glaze)

    additional_slots = sum(p.slots for p in selected) + len(new_glazes)
    resulting = common_temperature(list(loaded) + list(selected))
    if resulting is not None and resulting[0] > resulting[1]:  # pragma: no cover - 逻辑保证
        raise AssertionError("补装方案破坏了共用温度")
    return BackfillPlan(
        pieces=selected,
        additional_slots=additional_slots,
        new_test_tiles=tuple(ordered_new_glazes),
        resulting_temperature=resulting,
    )


def validate_load(
    loaded: Sequence[PieceRecord],
    requested: Sequence[PieceRecord],
    capacity: int,
) -> None:
    """校验一次确认入窑；不通过时抛出 :class:`~app.exceptions.DomainError` 子类。"""
    from .exceptions import CapacityConflict, TemperatureConflict

    combined = list(loaded) + list(requested)
    usage = slot_usage(combined)
    if usage.total > capacity:
        raise CapacityConflict(
            "计入共用试片后超出窑容量",
            details={
                "capacity": capacity,
                "used_piece_slots": usage.piece_slots,
                "used_test_tile_slots": usage.test_tile_slots,
                "used_slots": usage.total,
            },
        )
    temperature = common_temperature(combined)
    if temperature is not None and temperature[0] > temperature[1]:
        raise TemperatureConflict(
            "全窑不存在共用烧成温度",
            details={"common_min": temperature[0], "common_max": temperature[1]},
        )
