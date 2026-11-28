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


@dataclass(frozen=True)
class BackfillPlanTiers:
    """同一组陶件状态在一轮计算中得到的全部合法容量档位方案。

    ``plans`` 以容量为键；``selection_computations`` 是本轮实际执行的
    候选温度选件次数（每个候选温度至多一次，与容量档数无关）。
    """

    plans: dict[int, BackfillPlan]
    selection_computations: int
    temperature_points: int = 0

    def for_capacity(self, capacity: int) -> BackfillPlan:
        try:
            return self.plans[capacity]
        except KeyError:
            raise ValueError(f"容量 {capacity} 不在可计算范围内") from None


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


def _max_count_selections(
    eligible: Sequence[PieceRecord],
    existing_glazes: set[str],
    budget: int,
) -> list[tuple[int, int, tuple[int, ...]] | None]:
    """一次背包 DP 求出 0..budget 每一档格数的「件数最多」选择。

    返回列表下标为**精确**占用格（含试片）；``None`` 表示该格数不可达。
    每个元素为 ``(件数, 占用格, 选中 id 升序元组)``。同釉的 k 件共用一块
    试片：新釉号首次出现时额外占 1 格。DP 与预算无关，结果可覆盖所有容量档。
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

    return [
        None if state is None else (state[0], used, state[1])
        for used, state in enumerate(dp)
    ]


def _temperature_candidates(
    loaded_temperature: tuple[int, int] | None,
    candidates: Sequence[PieceRecord],
) -> list[int]:
    """候选共用温度点：空窑取补装件温区下限；否则取已装下限与落在其内的补装下限。"""
    if loaded_temperature is None:
        return sorted({p.temp_min for p in candidates})
    low, high = loaded_temperature
    points = {low}
    points.update(p.temp_min for p in candidates if low <= p.temp_min <= high)
    return sorted(points)


def plan_backfill_tiers(
    loaded: Sequence[PieceRecord],
    candidates: Sequence[PieceRecord],
    max_capacity: int,
) -> BackfillPlanTiers:
    """一轮计算覆盖 0..max_capacity 全部合法容量档位。

    候选温度只枚举一次、每个温度的选件计算也只做一次；随后按占用格把
    每个温度的最优结果展开成每个容量对应的方案，再逐档按原有并列规则选出
    最优名单。只改容量时可直接取对应档结果，即使上一档的建议已装不下。
    """
    usage = slot_usage(loaded)
    if usage.total > max_capacity:
        raise ValueError("当前装窑占用已超过容量")
    max_budget = max_capacity - usage.total
    loaded_glazes = {p.glaze for p in loaded}
    loaded_temperature = common_temperature(loaded)
    if loaded_temperature is not None and loaded_temperature[0] > loaded_temperature[1]:
        raise ValueError("当前已装件不存在共用温度")

    # 每个候选温度只算一次（DP 预算取全部档位中最大的剩余格数），其结果
    # 覆盖所有容量：对任一预算 b，只需在「精确占用 <= b」的结果里取最优。
    # finalists[b] 收集各温度在预算 b 下的最优 (件数, 占用格, id 序列)。
    finalists: list[list[tuple[int, int, tuple[int, ...]]]] = [
        [] for _ in range(max_budget + 1)
    ]
    computations = 0
    points = _temperature_candidates(loaded_temperature, candidates)
    for lo in points:
        eligible = [p for p in candidates if p.temp_min <= lo <= p.temp_max]
        if not eligible:  # pragma: no cover - 已装温区下限必落在已装件自身温区内
            continue
        computations += 1
        by_used = _max_count_selections(eligible, loaded_glazes, max_budget)
        best_so_far: tuple[int, int, tuple[int, ...]] | None = None
        best_count = -1
        # used 递增；只在件数严格更多时替换，等价于原实现「件数优先、再取占用更少」。
        for used, state in enumerate(by_used):
            if state is None:
                continue
            count, _, ids = state
            if count > best_count:
                best_count = count
                best_so_far = (count, used, ids)
            if best_so_far is not None:
                finalists[used].append(best_so_far)

    by_id = {p.id: p for p in candidates}
    plans: dict[int, BackfillPlan] = {}
    # 同一份选中名单只组装一次方案（不同容量档常取到同名单）。
    plan_cache: dict[tuple[int, ...], BackfillPlan] = {}
    best_score: tuple[int, int, tuple[int, ...]] | None = None
    for budget in range(max_budget + 1):
        # 该预算新并入的是「精确占用 = budget」的各温度结果；此前并入的已比较过，
        # 故只需比较新增项即可得到「占用 <= budget」下的最优。
        # 件数相同则比较真实占用格，再按 id 序列定序，与全量求解胜负规则一致。
        for score in finalists[budget]:
            if _better(score, best_score):
                best_score = score
        best_ids = () if best_score is None else best_score[2]
        plan = plan_cache.get(best_ids)
        if plan is None:
            selected = tuple(by_id[i] for i in sorted(best_ids))
            plan = _make_plan(loaded, loaded_glazes, selected)
            plan_cache[best_ids] = plan
        plans[usage.total + budget] = plan
    return BackfillPlanTiers(
        plans=plans,
        selection_computations=computations,
        temperature_points=len(points),
    )


def _make_plan(
    loaded: Sequence[PieceRecord],
    loaded_glazes: set[str],
    selected: tuple[PieceRecord, ...],
) -> BackfillPlan:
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


def plan_backfill(
    loaded: Sequence[PieceRecord],
    candidates: Sequence[PieceRecord],
    capacity: int,
) -> BackfillPlan:
    """单个容量的补装名单；与 :func:`plan_backfill_tiers` 同档结果完全一致。"""
    return plan_backfill_tiers(loaded, candidates, capacity).for_capacity(capacity)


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
