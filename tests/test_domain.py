"""领域规则单元测试。"""

from __future__ import annotations

import itertools
import random

from app.domain import (
    MAX_CAPACITY,
    PieceRecord,
    common_temperature,
    plan_backfill,
    plan_backfill_tiers,
    slot_usage,
    validate_load,
)
from app.exceptions import CapacityConflict, TemperatureConflict


def piece(pid: int, slots: int, glaze: str, lo: int, hi: int, loaded: bool = False,
          order: int | None = None) -> PieceRecord:
    return PieceRecord(
        id=pid,
        code=f"P{pid}",
        label=None,
        slots=slots,
        glaze=glaze,
        temp_min=lo,
        temp_max=hi,
        loaded=loaded,
        loaded_at="2026-01-01T00:00:00Z" if loaded else None,
        load_order=order,
    )


def brute_force_best(loaded, candidates, capacity):
    usage = slot_usage(loaded)
    budget = capacity - usage.total
    best = (0, 0)  # (count, -used)
    best_sets = []
    for r in range(len(candidates) + 1):
        for combo in itertools.combinations(candidates, r):
            combined = list(loaded) + list(combo)
            if combined:
                lo, hi = common_temperature(combined)
                if lo > hi:
                    continue
            added = sum(p.slots for p in combo) + len(
                {p.glaze for p in combo} - {p.glaze for p in loaded}
            )
            if added > budget:
                continue
            score = (len(combo), -added)
            if score > best:
                best = score
                best_sets = [combo]
            elif score == best:
                best_sets.append(combo)
    return best, best_sets


def test_slot_usage_shared_test_tile():
    loaded = [piece(1, 2, "A", 1180, 1220, True, 1), piece(2, 3, "A", 1180, 1220, True, 2)]
    usage = slot_usage(loaded)
    assert usage.piece_slots == 5
    assert usage.test_tile_slots == 1
    assert usage.total == 6


def test_common_temperature_is_intersection_with_inclusive_endpoints():
    assert common_temperature([piece(1, 1, "A", 1180, 1220), piece(2, 1, "B", 1220, 1260)]) == (
        1220,
        1220,
    )
    assert common_temperature([piece(1, 1, "A", 1180, 1219), piece(2, 1, "B", 1220, 1260)]) == (
        1220,
        1219,
    )
    assert common_temperature([]) is None


def test_validate_load_counts_test_tile():
    loaded = [piece(1, 10, "A", 1180, 1220, True, 1)]  # 10 + 1 tile = 11
    requested = [piece(2, 18, "B", 1180, 1220)]  # 18 + 1 new tile = 19 -> 30
    validate_load(loaded, requested, 30)  # 恰好装满

    requested_too_big = [piece(2, 19, "B", 1180, 1220)]  # 19 + 1 = 20 -> 31
    try:
        validate_load(loaded, requested_too_big, 30)
    except CapacityConflict as exc:
        assert exc.details["used_slots"] == 31
    else:  # pragma: no cover
        raise AssertionError("应因容量拒绝")


def test_validate_load_existing_glaze_does_not_add_tile():
    loaded = [piece(1, 10, "A", 1180, 1220, True, 1)]
    requested = [piece(2, 19, "A", 1180, 1220)]  # 19 格 + 复用试片 -> 30
    validate_load(loaded, requested, 30)


def test_validate_load_temperature_conflict():
    loaded = [piece(1, 1, "A", 1180, 1200, True, 1)]
    requested = [piece(2, 1, "B", 1210, 1240)]
    try:
        validate_load(loaded, requested, 30)
    except TemperatureConflict as exc:
        assert exc.details == {"common_min": 1210, "common_max": 1200}
    else:  # pragma: no cover
        raise AssertionError("应因温区拒绝")


def test_backfill_prefers_shared_glaze_tile():
    loaded = [piece(1, 1, "A", 1180, 1220, True, 1)]
    candidates = [
        piece(2, 1, "A", 1180, 1220),
        piece(3, 1, "B", 1180, 1220),  # 新釉多 1 格
    ]
    plan = plan_backfill(loaded, candidates, capacity=30)
    assert [p.id for p in plan.pieces] == [2, 3]  # 两件都装得下
    assert plan.additional_slots == 1 + 1 + 1

    # 已占 2 格，总容量 3：仅余 1 格。候选 2 复用 A 釉试片，恰好可装；候选 3 需新试片放不下。
    tight = plan_backfill(loaded, candidates, capacity=3)
    assert [p.id for p in tight.pieces] == [2]
    assert tight.additional_slots == 1
    assert tight.new_test_tiles == ()

    full = plan_backfill(loaded, candidates, capacity=2)  # 已满，无补装
    assert full.pieces == ()


def test_backfill_temperature_constraint():
    # 空窑：可任选温区，最多件数要同时满足共同温度
    candidates = [
        piece(1, 1, "A", 1000, 1100),
        piece(2, 1, "B", 1050, 1150),
        piece(3, 1, "C", 1200, 1300),
    ]
    plan = plan_backfill([], candidates, capacity=30)
    assert {p.id for p in plan.pieces} == {1, 2}
    assert plan.resulting_temperature == (1050, 1100)


def test_backfill_within_loaded_temperature_range():
    loaded = [piece(1, 2, "A", 1000, 1100, True, 1)]
    candidates = [piece(2, 1, "B", 1050, 1200), piece(3, 1, "C", 1150, 1200)]
    plan = plan_backfill(loaded, candidates, capacity=30)
    assert [p.id for p in plan.pieces] == [2]
    assert plan.resulting_temperature == (1050, 1100)


def test_backfill_respects_capacity_including_new_tiles():
    loaded = [piece(1, 24, "A", 1180, 1220, True, 1)]  # 24 + 1 = 25
    candidates = [piece(2, 2, "A", 1180, 1220), piece(3, 2, "B", 1180, 1220)]
    # 余 5 格：选 A(2) + B(2+1 试片) = 5 -> 两件；两件 A 会占 4，但件数相同、占用更少？
    plan = plan_backfill(loaded, candidates, capacity=30)
    assert plan.additional_slots <= 5
    assert len(plan.pieces) == 2


def test_backfill_is_optimal_against_brute_force():
    rng = random.Random(20261127)
    for _ in range(60):
        n_loaded = rng.randint(0, 3)
        n_cand = rng.randint(0, 11)
        loaded = [
            piece(
                1000 + i,
                rng.randint(1, 6),
                rng.choice(["A", "B", "C"]),
                rng.randint(1100, 1200),
                0,
            )
            for i in range(n_loaded)
        ]
        loaded = [
            PieceRecord(**{**p.__dict__, "temp_max": p.temp_min + rng.randint(0, 60),
                           "loaded": True, "loaded_at": "x", "load_order": i + 1})
            for i, p in enumerate(loaded)
        ]
        candidates = []
        for i in range(n_cand):
            lo = rng.randint(1100, 1260)
            candidates.append(piece(2000 + i, rng.randint(1, 6), rng.choice(["A", "B", "C", "D"]), lo, lo + rng.randint(0, 60)))
        capacity = rng.randint(1, 30)
        usage = slot_usage(loaded)
        if usage.total > capacity:
            continue
        if loaded:
            lo, hi = common_temperature(loaded)
            if lo > hi:
                continue  # 已装件本身无共用温度的状态不会由 API 产生
        best, _sets = brute_force_best(loaded, candidates, capacity)
        plan = plan_backfill(loaded, candidates, capacity)
        assert (len(plan.pieces), -plan.additional_slots) == best, (
            loaded,
            candidates,
            capacity,
            plan,
            best,
        )
        # 方案必须真实可入窑
        validate_load(loaded, list(plan.pieces), capacity)


def test_backfill_new_test_tiles_follow_first_piece_order():
    loaded = [piece(1, 1, "A", 1180, 1220, True, 1)]
    candidates = [
        piece(3, 1, "C", 1180, 1220),
        piece(2, 1, "B", 1180, 1220),
        piece(4, 1, "A", 1180, 1220),
    ]
    plan = plan_backfill(loaded, candidates, 30)
    assert [p.id for p in plan.pieces] == [2, 3, 4]  # 按 id 升序确定
    assert plan.new_test_tiles == ("B", "C")
    assert plan.additional_slots == 1 + 1 + 1 + 2  # 三件 + B/C 两块新试片


def test_recommendation_when_nothing_fits():
    loaded = [piece(1, 29, "A", 1180, 1220, True, 1)]  # 29 + 1 试片 = 30
    plan = plan_backfill(loaded, [piece(2, 1, "B", 1180, 1220)], 30)
    assert plan.pieces == ()
    assert plan.additional_slots == 0
    assert plan.resulting_temperature == (1180, 1220)


def _selection_key(plan):
    return (
        tuple(p.id for p in plan.pieces),
        plan.additional_slots,
        plan.new_test_tiles,
        plan.resulting_temperature,
    )


def test_tiers_match_full_solve_on_every_capacity():
    """同一组陶件状态的所有容量档，与逐档全量求解逐项一致。"""
    rng = random.Random(20261128)
    for _ in range(40):
        loaded = [
            PieceRecord(
                **{
                    **piece(
                        1000 + i,
                        rng.randint(1, 5),
                        rng.choice(["A", "B", "C"]),
                        rng.randint(1100, 1160),
                        0,
                    ).__dict__,
                    "temp_max": rng.randint(1180, 1240),
                    "loaded": True,
                    "loaded_at": "x",
                    "load_order": i + 1,
                }
            )
            for i in range(rng.randint(0, 3))
        ]
        if loaded and common_temperature(loaded)[0] > common_temperature(loaded)[1]:
            continue
        candidates = [
            piece(
                2000 + i,
                rng.randint(1, 5),
                rng.choice(["A", "B", "C", "D"]),
                lo := rng.randint(1100, 1300),
                lo + rng.randint(0, 80),
            )
            for i in range(rng.randint(0, 10))
        ]
        usage = slot_usage(loaded).total
        tiers = plan_backfill_tiers(loaded, candidates, MAX_CAPACITY)
        assert tiers.selection_computations <= tiers.temperature_points
        for capacity in range(usage, MAX_CAPACITY + 1):
            assert _selection_key(tiers.for_capacity(capacity)) == _selection_key(
                plan_backfill(loaded, candidates, capacity)
            ), (loaded, candidates, capacity)


def test_tiers_smaller_capacity_never_reuses_larger_plan():
    loaded = [piece(1, 2, "A", 1180, 1220, True, 1)]  # 占 3 格
    candidates = [piece(2 + i, 1, "B", 1200, 1240) for i in range(6)]
    tiers = plan_backfill_tiers(loaded, candidates, MAX_CAPACITY)
    wide = tiers.for_capacity(30)
    assert wide.additional_slots == 6 + 1  # 六件 + B 试片
    tight = tiers.for_capacity(3)  # 已满：直接为空名单，不沿用宽档建议
    assert tight.pieces == () and tight.additional_slots == 0
    assert tight.resulting_temperature == (1180, 1220)
    # 中间档独立成立：余 4 格 -> 三件 B + 试片
    mid = tiers.for_capacity(7)
    assert len(mid.pieces) == 3
    assert mid.additional_slots == 4
    assert wide.pieces != mid.pieces


def test_tiers_count_selection_once_per_temperature():
    loaded = [piece(1, 2, "A", 1100, 1300, True, 1)]
    candidates = [
        piece(2, 1, "B", 1150, 1200),
        piece(3, 1, "C", 1200, 1250),
        piece(4, 1, "D", 1250, 1300),
    ]
    tiers = plan_backfill_tiers(loaded, candidates, MAX_CAPACITY)
    # 候选温度：已装下限 1100 与落在其内的 1150/1200/1250，共 4 个。
    assert tiers.temperature_points == 4
    # 1100 没有候选可装（各件下限都更高），不触发选件；其余 3 个温度各只算一次，
    # 与 28 个容量档位无关。
    assert tiers.selection_computations == 3
    assert len(tiers.plans) == MAX_CAPACITY - 3 + 1
