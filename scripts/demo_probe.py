#!/usr/bin/env python3
"""端到端实测：登记 60 件 -> 入窑 -> 来回调容量 -> 查窑，统计选件计算次数。

直接对运行中的服务发 HTTP 请求（默认 http://127.0.0.1:8765）。
"""

from __future__ import annotations

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"


def call(method: str, path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def stats():
    return call("GET", "/kiln/plan-cache")


def main() -> None:
    # 清空旧数据：全新数据库由脚本假设；先卸窑再登记会重复，故只针对空库运行。
    pieces = []
    for i in range(40):
        pieces.append({
            "code": f"P{i:02d}",
            "slots": 1 + (i % 3),
            "glaze": f"G{i % 6}",
            "temp_min": 1150 + (i % 5) * 10,
            "temp_max": 1230 + (i % 4) * 10,
        })
    created = call("POST", "/pieces", {"pieces": pieces})["created"]
    ids = [p["id"] for p in created]
    print("registered", len(ids))

    first = call("POST", "/kiln/load", {"piece_ids": ids[:2]})
    print("loaded", len(first["loaded_pieces"]), "used", first["used_slots"],
          "temp", first["common_temperature"])

    base = stats()
    call("GET", "/kiln")  # 首次查询触发一轮计算
    base = stats()
    print("after first query:", base)

    # 同一组陶件状态：来回调容量；每次都应直接取档，不新增选件计算。
    capacities = [30, 24, 18, 12, 8, 12, 18, 24, 30, 6, 30]
    for cap in capacities:
        body = call("PUT", "/kiln/capacity", {"capacity": cap})
        rec = body["recommendation"]
        assert body["used_slots"] + rec["additional_slots"] <= body["capacity"]
        assert all(p["loaded"] is False for p in rec["pieces"])
        print(f"cap={cap:2d} used={body['used_slots']:2d} rec={rec['piece_count']:2d} "
              f"add={rec['additional_slots']:2d} temp={rec['resulting_temperature']}")
    after_switch = stats()
    print("after capacity cycling:", after_switch)
    assert after_switch["rounds"] == base["rounds"]
    assert after_switch["cache_hits"] - base["cache_hits"] == len(capacities)
    assert after_switch["selection_computations"] == base["selection_computations"]

    # 小档建议已装不下时，直接取该档空名单。
    tight = call("PUT", "/kiln/capacity", {"capacity": 6})
    print("tight cap=6 used=", tight["used_slots"],
          "rec=", tight["recommendation"]["piece_count"])

    # 改变实装后再查窑：新一轮计算，建议必须相对新的已装集合。
    state = call("GET", "/kiln")
    extra = [p["id"] for p in state["recommendation"]["pieces"]][:1]
    if extra:
        call("POST", "/kiln/load", {"piece_ids": extra})
    call("PUT", "/kiln/capacity", {"capacity": 30})
    reloaded = call("GET", "/kiln")
    after_change = stats()
    print("after load+query:", after_change)
    assert after_change["rounds"] > after_switch["rounds"]
    loaded_ids = {p["id"] for p in reloaded["loaded_pieces"]}
    rec_ids = {p["id"] for p in reloaded["recommendation"]["pieces"]}
    assert not loaded_ids & rec_ids
    assert reloaded["used_slots"] + reloaded["recommendation"]["additional_slots"] <= 30
    # 建议可真实落地
    if rec_ids:
        applied = call("POST", "/kiln/load", {"piece_ids": sorted(rec_ids)})
        print("applied recommendation:", len(applied["loaded_pieces"]),
              applied["used_slots"], applied["common_temperature"])
        assert applied["used_slots"] == reloaded["recommendation"]["resulting_used_slots"]
    print("OK")


if __name__ == "__main__":
    main()
