"""API 集成测试。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "kiln.db"))
    with TestClient(app) as c:
        yield c


def add(client, **kwargs):
    payload = {"slots": 1, "glaze": "A", "temp_min": 1180, "temp_max": 1220}
    payload.update(kwargs)
    r = client.post("/pieces", json=payload)
    assert r.status_code == 201, r.text
    return r.json()["created"][0]


def load(client, ids):
    return client.post("/kiln/load", json={"piece_ids": ids})


def test_health_and_docs(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/kiln" in spec["paths"]


def test_register_validation(client):
    assert client.post("/pieces", json={"slots": 0, "glaze": "A", "temp_min": 1, "temp_max": 2}).status_code == 422
    assert client.post("/pieces", json={"slots": 31, "glaze": "A", "temp_min": 1, "temp_max": 2}).status_code == 422
    assert client.post("/pieces", json={"slots": 1, "glaze": "A", "temp_min": 1220, "temp_max": 1180}).status_code == 422
    assert client.post("/pieces", json={"slots": 1, "glaze": "  ", "temp_min": 1, "temp_max": 2}).status_code == 422


def test_register_batch_and_limit(client):
    payload = {
        "pieces": [
            {"slots": 1, "glaze": "A", "temp_min": 1000, "temp_max": 1100} for _ in range(60)
        ]
    }
    r = client.post("/pieces", json=payload)
    assert r.status_code == 201
    assert r.json()["registered_piece_count"] == 60
    extra = client.post("/pieces", json={"slots": 1, "glaze": "A", "temp_min": 1000, "temp_max": 1100})
    assert extra.status_code == 409
    assert extra.json()["error"]["code"] == "piece_limit"
    assert client.get("/pieces").json()["registered_piece_count"] == 60


def test_register_array_body_and_duplicate_code(client):
    r = client.post(
        "/pieces",
        json=[
            {"code": "X", "slots": 1, "glaze": "A", "temp_min": 1, "temp_max": 2},
            {"code": "Y", "slots": 1, "glaze": "A", "temp_min": 1, "temp_max": 2},
        ],
    )
    assert r.status_code == 201 and len(r.json()["created"]) == 2
    dup = client.post("/pieces", json={"code": "X", "slots": 1, "glaze": "A", "temp_min": 1, "temp_max": 2})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "duplicate_code"


def test_load_shares_one_test_tile_per_glaze(client):
    a1 = add(client, code="A1", slots=2, glaze="GLZ-A")
    a2 = add(client, code="A2", slots=3, glaze="GLZ-A")
    b1 = add(client, code="B1", slots=1, glaze="GLZ-B")
    r = load(client, [a1["id"], a2["id"], b1["id"]])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["used_slots"] == 2 + 3 + 1 + 2  # 两釉，各 1 格试片
    assert body["new_test_tiles"] == ["GLZ-A", "GLZ-B"]
    assert body["common_temperature"] == {"min": 1180, "max": 1220}

    state = client.get("/kiln").json()
    assert state["test_tile_slots"] == 2
    assert state["piece_slots"] == 6
    assert {t["glaze"] for t in state["test_tiles"]} == {"GLZ-A", "GLZ-B"}
    # 试片归属该釉首件
    owner = next(t for t in state["test_tiles"] if t["glaze"] == "GLZ-A")
    assert owner["owner_piece_id"] == a1["id"]
    firsts = [p["id"] for p in state["loaded_pieces"] if p["brings_test_tile"]]
    assert sorted(firsts) == sorted([a1["id"], b1["id"]])

    # 同釉后入的件不再产生试片
    a3 = add(client, code="A3", slots=1, glaze="GLZ-A")
    r2 = load(client, [a3["id"]])
    assert r2.json()["new_test_tiles"] == []
    assert client.get("/kiln").json()["test_tile_slots"] == 2


def test_capacity_rejection_includes_test_tile_and_keeps_records(client):
    a = add(client, slots=10, glaze="A")
    assert load(client, [a["id"]]).status_code == 200  # 10 + 1 = 11
    b = add(client, slots=19, glaze="B")  # 19 + 1 新试片 = 20 -> 31
    before = client.get("/kiln").json()
    r = load(client, [b["id"]])
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "capacity_conflict"
    assert err["details"]["used_slots"] == 31
    after = client.get("/kiln").json()
    assert after["loaded_pieces"] == before["loaded_pieces"]
    assert after["revision"] == before["revision"]
    assert client.get("/pieces?loaded=false").json()["pieces"][0]["id"] == b["id"]


def test_temperature_rejection_keeps_records(client):
    a = add(client, slots=1, glaze="A", temp_min=1180, temp_max=1200)
    b = add(client, slots=1, glaze="B", temp_min=1210, temp_max=1240)
    assert load(client, [a["id"]]).status_code == 200
    r = load(client, [b["id"]])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "temperature_conflict"
    state = client.get("/kiln").json()
    assert state["loaded_piece_count"] == 1
    assert state["common_temperature"] == {"min": 1180, "max": 1200}


def test_endpoint_inclusive_temperature_is_accepted(client):
    a = add(client, slots=1, glaze="A", temp_min=1180, temp_max=1220)
    b = add(client, slots=1, glaze="B", temp_min=1220, temp_max=1260)
    assert load(client, [a["id"], b["id"]]).status_code == 200
    assert client.get("/kiln").json()["common_temperature"] == {"min": 1220, "max": 1220}


def test_already_loaded_and_missing(client):
    a = add(client, slots=1, glaze="A")
    assert load(client, [a["id"]]).status_code == 200
    again = load(client, [a["id"]])
    assert again.status_code == 409 and again.json()["error"]["code"] == "already_loaded"
    missing = load(client, [9999])
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


def test_failed_batch_is_all_or_nothing(client):
    a = add(client, slots=1, glaze="A", temp_min=1180, temp_max=1200)
    b = add(client, slots=1, glaze="B", temp_min=1300, temp_max=1400)
    r = load(client, [a["id"], b["id"]])
    assert r.status_code == 409
    assert client.get("/kiln").json()["loaded_piece_count"] == 0


def test_load_arbitrary_unloaded_subset_and_loaded_pieces_keep_slots(client):
    a = add(client, slots=5, glaze="A")
    b = add(client, slots=4, glaze="B")
    c = add(client, slots=3, glaze="C")
    assert load(client, [c["id"], a["id"]]).status_code == 200  # 任选顺序
    state = client.get("/kiln").json()
    assert [p["id"] for p in state["loaded_pieces"]] == [c["id"], a["id"]]
    assert state["used_slots"] == 3 + 5 + 2
    # 已装件继续占位：再装 b 仍计入前两件
    assert load(client, [b["id"]]).status_code == 200
    assert client.get("/kiln").json()["used_slots"] == 3 + 5 + 4 + 3


def test_recommendation_maximises_piece_count_with_temperature(client):
    base = add(client, slots=2, glaze="A", temp_min=1180, temp_max=1220)
    assert load(client, [base["id"]]).status_code == 200
    # 可补装：同釉 3 件(各 2 格)、异釉 2 件(各 1 格，共多 1 试片)、超温 1 件
    for i in range(3):
        add(client, slots=2, glaze="A", temp_min=1180, temp_max=1220)
    for i in range(2):
        add(client, slots=1, glaze="B", temp_min=1200, temp_max=1240)
    add(client, slots=1, glaze="C", temp_min=1300, temp_max=1400)

    state = client.get("/kiln").json()
    rec = state["recommendation"]
    assert rec["piece_count"] == 5  # 温度 1200 时全部 5 件可入窑
    assert rec["additional_slots"] == 2 * 3 + 1 * 2 + 1  # B 新试片
    assert rec["resulting_temperature"] == {"min": 1200, "max": 1220}
    assert rec["resulting_total_pieces"] == 1 + 5
    # 已出现釉号（A）的试片仍归已装首件；新釉号（B）由建议名单首件携带
    new_tile_carriers = [p["id"] for p in rec["pieces"] if p["brings_test_tile"]]
    b_candidates = [p for p in rec["pieces"] if p["glaze"] == "B"]
    assert new_tile_carriers == [b_candidates[0]["id"]]
    assert state["used_slots"] + rec["additional_slots"] <= state["capacity"]

    # 按建议装窑确实成功，且结果与建议一致
    ids = [p["id"] for p in rec["pieces"]]
    assert load(client, ids).status_code == 200
    after = client.get("/kiln").json()
    assert after["loaded_piece_count"] == rec["resulting_total_pieces"]
    assert after["used_slots"] == rec["resulting_used_slots"]
    assert after["common_temperature"] == rec["resulting_temperature"]


def test_empty_kiln_recommendation(client):
    for i in range(3):
        add(client, slots=1, glaze=f"G{i}", temp_min=1000 + i * 10, temp_max=1100 + i * 10)
    state = client.get("/kiln").json()
    assert state["loaded_piece_count"] == 0
    assert state["common_temperature"] is None
    assert state["recommendation"]["piece_count"] == 3
    assert state["recommendation"]["resulting_temperature"] == {"min": 1020, "max": 1100}


def test_capacity_update_and_guard(client):
    a = add(client, slots=10, glaze="A")
    load(client, [a["id"]])
    r = client.put("/kiln/capacity", json={"capacity": 10})  # 已占 11
    assert r.status_code == 409
    assert client.get("/kiln").json()["capacity"] == 30
    ok = client.put("/kiln/capacity", json={"capacity": 12})
    assert ok.status_code == 200 and ok.json()["capacity"] == 12
    assert client.get("/kiln").json()["remaining_slots"] == 1


def test_reset_releases_loaded_pieces_but_keeps_registration(client):
    a = add(client, slots=10, glaze="A")
    load(client, [a["id"]])
    r = client.post("/kiln/reset")
    assert r.status_code == 200
    body = r.json()
    assert body["loaded_piece_count"] == 0
    assert body["registered_piece_count"] == 1
    assert body["used_slots"] == 0


def _tier_scan(client, capacities):
    """依次调整容量，记录每档建议与档位。"""
    out = {}
    for cap in capacities:
        r = client.put("/kiln/capacity", json={"capacity": cap})
        assert r.status_code == 200, r.text
        body = r.json()
        rec = body["recommendation"]
        assert body["used_slots"] + rec["additional_slots"] <= body["capacity"]
        out[cap] = (
            tuple(p["id"] for p in rec["pieces"]),
            rec["additional_slots"],
            rec["resulting_temperature"],
        )
    return out


def test_capacity_switch_reuses_tiers_and_refreshes_after_load(client):
    base = add(client, code="BASE", slots=2, glaze="A", temp_min=1180, temp_max=1220)
    assert load(client, [base["id"]]).status_code == 200
    for i in range(4):
        add(client, code=f"A{i}", slots=2, glaze="A", temp_min=1180, temp_max=1220)
    for i in range(4):
        add(client, code=f"B{i}", slots=1, glaze="B", temp_min=1200, temp_max=1240)

    # 第一轮：同组陶件状态，连续调整容量只取对应档结果。
    first = _tier_scan(client, [30, 20, 12, 6, 30, 12])
    assert first[30] != first[12], "不同档位的建议应各自独立"
    # 容量 6：已占 3 格，余 3 格；两件 1 格的 B 加一块新试片恰好 3 格（2 件）。
    # 三件 2 格的 A 需 6 格，放不下；该档必须给出 2 件而不是沿用 30 格时的名单。
    assert len(first[6][0]) == 2
    assert first[6][1] == 3
    assert first[6][0] == (6, 7)  # 先登记的 B0、B1

    # 查询与调容量不改变陶件状态：同一轮结果，不应重新选件。
    stats = client.get("/kiln/plan-cache").json()
    assert stats["rounds"] == 1
    assert stats["cache_hits"] == 5  # 6 次取档中仅首次触发计算
    selections = stats["selection_computations"]
    assert selections <= 2  # 候选温度只有「已装下限 1180」和 B 的 1200

    # 入窑改变陶件状态：下一轮计算必须重算，并且建议与已装件一致。
    ids = list(first[30][0])[:2]
    assert load(client, ids).status_code == 200
    after = client.get("/kiln").json()
    stats2 = client.get("/kiln/plan-cache").json()
    assert stats2["rounds"] == 2
    loaded_ids = {p["id"] for p in after["loaded_pieces"]}
    assert set(ids) <= loaded_ids
    assert not loaded_ids & {p["id"] for p in after["recommendation"]["pieces"]}
    assert after["used_slots"] + after["recommendation"]["additional_slots"] <= after["capacity"]

    # 容量调小到刚够当前占用：上一档建议已装不下，必须给出空名单而非沿用。
    used = after["used_slots"]
    tight = client.put("/kiln/capacity", json={"capacity": used}).json()
    assert tight["recommendation"]["piece_count"] == 0
    assert tight["recommendation"]["additional_slots"] == 0
    # 再调大：直接取该档结果，且与全量求解一致。
    widened = client.put("/kiln/capacity", json={"capacity": 30}).json()
    assert widened["recommendation"]["piece_count"] >= tight["recommendation"]["piece_count"]
    stats3 = client.get("/kiln/plan-cache").json()
    assert stats3["rounds"] == 2  # 只调容量不触发新一轮计算


def test_recommendation_tracks_temperature_after_reset(client):
    a = add(client, slots=2, glaze="A", temp_min=1180, temp_max=1220)
    b = add(client, slots=2, glaze="B", temp_min=1200, temp_max=1240)
    c = add(client, slots=2, glaze="C", temp_min=1300, temp_max=1400)
    assert load(client, [a["id"]]).status_code == 200
    before = client.get("/kiln").json()["recommendation"]
    assert [p["id"] for p in before["pieces"]] == [b["id"]]
    assert client.post("/kiln/reset").status_code == 200
    after = client.get("/kiln").json()
    # 卸窑后建议必须相对新的已装集合（空窑）计算，不能沿用旧一轮结果。
    assert after["loaded_pieces"] == []
    ids = {p["id"] for p in after["recommendation"]["pieces"]}
    # a/b 温区交集 1200–1220；再加 c（1300–1400）交集为空，故最多两件。
    assert len(ids) == 2
    assert c["id"] not in ids
    assert after["recommendation"]["resulting_temperature"] == {"min": 1200, "max": 1220}
