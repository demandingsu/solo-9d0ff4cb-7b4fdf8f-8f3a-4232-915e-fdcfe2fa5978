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
