"""对照全量求解逐容量档核对补装结果，并统计选件计算次数。

归档版（改动前）领域模块用
``git show HEAD:app/domain.py > /tmp/baseline_domain.py`` 还原。
用法：PYTHONPATH=. python3 scripts/verify_tiers.py
"""

from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path

from app.domain import (
    MAX_CAPACITY,
    PieceRecord,
    plan_backfill,
    plan_backfill_tiers,
    slot_usage,
)

BASELINE = Path("/tmp/baseline_domain.py")


def load_baseline():
    spec = importlib.util.spec_from_file_location("baseline_domain_check", BASELINE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["baseline_domain_check"] = module
    spec.loader.exec_module(module)
    return module


def record(pid, slots, glaze, lo, hi, loaded=False, order=None):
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


def make_case(rng, n_loaded, n_cand):
    loaded = []
    for i in range(n_loaded):
        lo = rng.randint(1100, 1160)
        loaded.append(
            record(1000 + i, rng.randint(1, 6), rng.choice(["A", "B", "C"]),
                   lo, lo + rng.randint(20, 80), True, i + 1)
        )
    candidates = []
    for i in range(n_cand):
        lo = rng.randint(1100, 1260)
        candidates.append(
            record(2000 + i, rng.randint(1, 6), rng.choice(["A", "B", "C", "D"]),
                   lo, lo + rng.randint(0, 60))
        )
    return loaded, candidates


def key(plan):
    return (
        tuple(p.id for p in plan.pieces),
        plan.additional_slots,
        plan.new_test_tiles,
        plan.resulting_temperature,
    )


def main():
    baseline = load_baseline()
    rng = random.Random(20261128)
    cases = tiers_checked = 0
    mismatches = []
    tier_computations = 0
    per_tier_total = 0
    for _ in range(300):
        loaded, candidates = make_case(rng, rng.randint(0, 3), rng.randint(0, 10))
        usage = slot_usage(loaded)
        if loaded:
            lo = max(p.temp_min for p in loaded)
            hi = min(p.temp_max for p in loaded)
            if lo > hi:  # 已装件本身无共用温度的状态不会由 API 产生
                continue
        if usage.total > MAX_CAPACITY:
            continue
        cases += 1
        tiers = plan_backfill_tiers(loaded, candidates, MAX_CAPACITY)
        tier_computations += tiers.selection_computations
        for cap in range(usage.total, MAX_CAPACITY + 1):
            expected = baseline.plan_backfill(loaded, candidates, cap)
            tiers_checked += 1
            if key(tiers.for_capacity(cap)) != key(expected):
                mismatches.append((cap, key(tiers.for_capacity(cap)), key(expected)))
            # 单容量入口同样必须与全量求解一致
            if key(plan_backfill(loaded, candidates, cap)) != key(expected):
                mismatches.append((cap, key(plan_backfill(loaded, candidates, cap)), key(expected)))
            # 归档版每档都要把所有候选温度各算一遍
            per_tier_total += tiers.selection_computations
        assert tiers.for_capacity(usage.total).pieces == ()
    print(f"cases={cases} capacity_tiers_checked={tiers_checked} mismatches={len(mismatches)}")
    if mismatches:
        for item in mismatches[:5]:
            print("MISMATCH", item)
        raise SystemExit(1)
    print(
        f"tier_round_selection_computations={tier_computations} "
        f"same_tiers_solved_one_by_one={per_tier_total}"
    )


if __name__ == "__main__":
    main()
