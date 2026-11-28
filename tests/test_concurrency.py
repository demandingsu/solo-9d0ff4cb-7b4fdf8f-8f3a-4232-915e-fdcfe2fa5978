"""并发装窑测试：多个并发确认请求只能有一个（组）成功越过容量/温度边界。"""

from __future__ import annotations

import concurrent.futures
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import uvicorn

from app.main import create_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def running_server(db_path):
    port = _free_port()
    config = uvicorn.Config(
        create_app(str(db_path)),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        workers=1,  # 单进程多线程，共享一个 SQLite 文件；写事务串行化
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn 启动超时")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def seed(base, pieces):
    with httpx.Client(base_url=base, timeout=30) as c:
        r = c.post("/pieces", json={"pieces": pieces})
        assert r.status_code == 201, r.text
        return [p["id"] for p in r.json()["created"]]


def add_piece(base, **kwargs):
    payload = {"slots": 1, "glaze": "A", "temp_min": 1180, "temp_max": 1220}
    payload.update(kwargs)
    with httpx.Client(base_url=base, timeout=30) as c:
        r = c.post("/pieces", json=payload)
        assert r.status_code == 201, r.text
        return r.json()["created"][0]["id"]


def fire(base, ids):
    with httpx.Client(base_url=base, timeout=60) as c:
        r = c.post("/kiln/load", json={"piece_ids": ids})
        return r.status_code, r.json()


def test_concurrent_load_never_exceeds_capacity(tmp_path):
    """容量 30，已装 10 格 + 1 试片；8 个请求各要装 3 格的新釉陶件。

    每个候选需 3+1=4 格，剩余 19 格：最多成功 4 个（占 16 格），其余必须返回 409，
    且最终占用 27 格、任何时刻不超过 30。
    """
    with running_server(tmp_path / "c1.db") as base:
        seed(base, [{"slots": 10, "glaze": "BASE", "temp_min": 1180, "temp_max": 1220}])
        assert fire(base, [1])[0] == 200  # 11 格已占
        ids = [
            add_piece(base, glaze=f"G{i}", slots=3, temp_min=1180, temp_max=1220)
            for i in range(8)
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda pid: fire(base, [pid]), ids))

        codes = [code for code, _ in results]
        assert codes.count(200) == 4, codes
        assert codes.count(409) == 4, codes
        for code, body in results:
            if code == 409:
                assert body["error"]["code"] == "capacity_conflict"
                # 拒绝时报告的是该请求提交时刻计满试片后的占用，必然 > 30
                assert body["error"]["details"]["used_slots"] > 30

        with httpx.Client(base_url=base, timeout=30) as c:
            state = c.get("/kiln").json()
        assert state["used_slots"] == 27
        assert state["remaining_slots"] == 3
        assert state["loaded_piece_count"] == 5
        assert state["test_tile_slots"] == 5


def test_concurrent_same_glaze_requests_share_one_tile(tmp_path):
    """两件同釉并发：只有首个成功者带试片；容量边界必须把试片算进去。

    容量 30，先装 24 格 + 2 试片 = 26，余 4。
    两组并发各 2 件同釉（新釉号）：若都忽略对方会 2+2+2 试片 = 6 > 4。
    """
    with running_server(tmp_path / "c2.db") as base:
        seed(
            base,
            [
                {"slots": 12, "glaze": "B1", "temp_min": 1180, "temp_max": 1220},
                {"slots": 12, "glaze": "B2", "temp_min": 1180, "temp_max": 1220},
            ],
        )
        assert fire(base, [1, 2])[0] == 200  # 26 格
        x1 = add_piece(base, glaze="NEW", slots=2, temp_min=1180, temp_max=1220)
        x2 = add_piece(base, glaze="NEW", slots=2, temp_min=1180, temp_max=1220)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pid: fire(base, [pid]), [x1, x2]))
        codes = [code for code, _ in results]
        assert sorted(codes) == [200, 409], codes

        with httpx.Client(base_url=base, timeout=30) as c:
            state = c.get("/kiln").json()
        # 第一件 NEW 成功：26 + 2 + 1 试片 = 29；第二件复用试片后 31 > 30 必被拒
        assert codes.count(200) == 1, codes
        assert state["used_slots"] == 29
        assert state["test_tile_slots"] == 3
        assert state["loaded_piece_count"] == 3


def test_concurrent_temperature_conflict(tmp_path):
    """并发请求各自的温区与当前窑相容，但同时入窑会破坏共用温度。

    已装件温区 1180–1220。候选 A 温区 1200–1300（与已装相容），
    候选 B 温区 1150–1190（与已装相容）。A、B 并发且同属新釉：
    同时入窑时交集 max(1200,1150)=1200 > min(1220,1190)=1190，必须只成功一个。
    """
    with running_server(tmp_path / "c3.db") as base:
        seed(base, [{"slots": 1, "glaze": "BASE", "temp_min": 1180, "temp_max": 1220}])
        assert fire(base, [1])[0] == 200
        a = add_piece(base, glaze="GA", slots=1, temp_min=1200, temp_max=1300)
        b = add_piece(base, glaze="GB", slots=1, temp_min=1150, temp_max=1190)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pid: fire(base, [pid]), [a, b]))
        codes = [code for code, _ in results]
        assert codes.count(200) == 1, codes
        rejected = next(body for code, body in results if code == 409)
        assert rejected["error"]["code"] == "temperature_conflict"

        with httpx.Client(base_url=base, timeout=30) as c:
            state = c.get("/kiln").json()
        assert state["loaded_piece_count"] == 2
        assert state["common_temperature"]["min"] <= state["common_temperature"]["max"]


def test_concurrent_duplicate_confirm_only_one_wins(tmp_path):
    with running_server(tmp_path / "c4.db") as base:
        seed(base, [{"slots": 1, "glaze": "A", "temp_min": 1180, "temp_max": 1220}])
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: fire(base, [1]), range(6)))
        codes = [code for code, _ in results]
        assert codes.count(200) == 1, codes
        assert codes.count(409) == 5
        for code, body in results:
            if code == 409:
                assert body["error"]["code"] == "already_loaded"
        with httpx.Client(base_url=base, timeout=30) as c:
            state = c.get("/kiln").json()
        assert state["used_slots"] == 2  # 1 格 + 1 试片，未重复计数


def test_concurrent_query_is_consistent(tmp_path):
    """查询与写入并发时，/kiln 内部字段必须自洽（同一快照）。"""
    with running_server(tmp_path / "c5.db") as base:
        seed(
            base,
            [
                {"slots": 1, "glaze": f"G{i}", "temp_min": 1180, "temp_max": 1220}
                for i in range(30)
            ],
        )
        errors: list[str] = []

        def load_one(pid):
            fire(base, [pid])

        def query(_):
            with httpx.Client(base_url=base, timeout=30) as c:
                for _ in range(10):
                    state = c.get("/kiln").json()
                    if state["used_slots"] != state["piece_slots"] + state["test_tile_slots"]:
                        errors.append("used != piece + tiles")
                    if state["used_slots"] + state["remaining_slots"] != state["capacity"]:
                        errors.append("used + remaining != capacity")
                    if state["loaded_piece_count"] != len(state["loaded_pieces"]):
                        errors.append("count mismatch")
                    if state["recommendation"]["resulting_used_slots"] > state["capacity"]:
                        errors.append("recommendation over capacity")
                    loaded_ids = {p["id"] for p in state["loaded_pieces"]}
                    rec_ids = {p["id"] for p in state["recommendation"]["pieces"]}
                    if loaded_ids & rec_ids:
                        errors.append("recommendation contains already-loaded piece")
                    if any(p["loaded"] for p in state["recommendation"]["pieces"]):
                        errors.append("recommendation piece marked loaded")

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(load_one, i) for i in range(1, 31)]
            futures += [pool.submit(query, i) for i in range(5)]
            for f in futures:
                f.result()
        assert not errors, errors
