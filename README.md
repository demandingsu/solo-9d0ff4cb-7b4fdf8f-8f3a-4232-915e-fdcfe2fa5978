# 陶艺工坊装窑 API

用 FastAPI + SQLite 实现的装窑排程服务。启动后打开 <http://localhost:8000/docs> 即可交互演示。

## 快速启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

数据持久化在命名卷 `kiln-data`（容器内 `/data/kiln.db`）。停止并清空数据：

```bash
docker compose down -v
```

本地开发（无 Docker）：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload
.venv/bin/pytest
```

## 业务规则

| 规则 | 实现位置 |
| --- | --- |
| 窑容量 1–30 格，默认 30 | `app/repository.py` 表约束 + `app/models.py` 校验 |
| 每窑最多登记 60 件（单次请求最多 60） | `app/service.py::register_pieces`、`PieceBatchCreate` |
| 每件填写占格数、釉号、温区（端点含） | `PieceCreate` |
| 同釉全窑共用 1 格试片，随首件入窑 | `app/domain.py::slot_usage` |
| 已装件继续占位 | 占用按全部已装件计算，不因后续确认而变化 |
| 任选未装件确认入窑 | `POST /kiln/load`，不要求按登记顺序 |
| 并发确认也计入试片且不超容量 | SQLite `BEGIN IMMEDIATE` 写事务串行化 |
| 全窑存在共用烧成温度 | 所有陶件温区交集非空（含端点） |
| 拒绝时保留原记录 | 约束校验在事务内、写入前完成；异常整笔回滚 |
| 查询给出已装件 + 最多件数的补装名单 + 补装后共用温区 | `app/domain.py::plan_backfill_tiers` |
| 一轮计算覆盖所有合法容量档；每档直接取结果 | `app/domain.py::plan_backfill_tiers`、`app/service.py::_PlanCache` |
| 查询结果取自同一装窑快照 | `app/repository.py::snapshot`（只读事务） |

### 关键语义

- **试片**：一个釉号在本次装窑中第一次出现时，额外占 1 格，记在该釉首件名下
  （`brings_test_tile=true`）。同釉其他件复用，不重复占格。
- **共用温度**：所有已装件与拟补装件的温区交集必须非空。交集退化成单点也算
  有共用温度（端点闭区间）。
- **补装最优**：在剩余容量（含新增试片）与共用温度约束下，使「已装件 + 补装件」
  总件数最大；并列时取占用格更少，再并列按 id 序打破平局，保证同一状态结果确定。
- **容量档位**：一轮计算同时覆盖「当前已占用格 … 30」的所有合法容量档，同一组
  陶件状态下重复调容量直接取对应档结果，选件计算不随档数增加。档位各自独立：
  调小容量后上一档的建议若已装不下，直接返回该档自己的名单（可能为空），
  不会沿用上一档。登记、入窑、卸窑都会改变陶件状态，旧一轮结果整组丢弃并重算。
  只保留当前一组陶件状态的结果；回归校对脚本见 `scripts/verify_tiers.py`。
- **原子性**：一次 `POST /kiln/load` 携带多件时整批成功或整批拒绝，部分陶件不会
  被偷偷写入。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `POST` | `/pieces` | 登记陶件：单对象、`{"pieces": [...]}` 或裸数组，单次 1–60 件 |
| `GET` | `/pieces?loaded=true\|false` | 列出陶件 |
| `GET` | `/kiln` | 装窑状态 + 补装建议 + 补装后共用温区（同一快照，直接取当前容量档） |
| `GET` | `/kiln/plan-cache` | 补装计算统计：计算轮次、直接取档次数、候选温度选件计算次数 |
| `POST` | `/kiln/load` | 确认入窑 `{"piece_ids": [...]}` |
| `PUT` | `/kiln/capacity` | 调整容量 `{"capacity": n}`（不得小于当前占用） |
| `POST` | `/kiln/reset` | 卸窑：已装件恢复未装，登记保留 |

错误统一返回：

```json
{"error": {"code": "capacity_conflict", "message": "计入共用试片后超出窑容量", "details": {...}}}
```

错误码：`not_found`(404)、`capacity_conflict`、`temperature_conflict`、
`already_loaded`、`piece_limit`、`duplicate_code`（均 409）。

## 演示脚本（curl）

```bash
B=http://localhost:8000

curl -s -X POST $B/pieces -H 'content-type: application/json' -d '{"pieces":[
 {"code":"A1","slots":6,"glaze":"GLZ-A","temp_min":1180,"temp_max":1220},
 {"code":"A2","slots":4,"glaze":"GLZ-A","temp_min":1190,"temp_max":1230},
 {"code":"B1","slots":5,"glaze":"GLZ-B","temp_min":1200,"temp_max":1240},
 {"code":"B2","slots":2,"glaze":"GLZ-B","temp_min":1210,"temp_max":1250},
 {"code":"C1","slots":3,"glaze":"GLZ-C","temp_min":900,"temp_max":980}
]}'

# 入窑：A1 与 B1（各带一块 A、B 釉试片），已占 6+5+2 = 13 格
curl -s -X POST $B/kiln/load -H 'content-type: application/json' -d '{"piece_ids":[1,3]}'

# 查询：补装建议会把 A2、B2 补上（复用试片），共用温区收紧为 1210–1220
curl -s $B/kiln | python3 -m json.tool

# C1 温区 900–980 与当前 1200–1220 无交集 -> 409 temperature_conflict
curl -s -X POST $B/kiln/load -H 'content-type: application/json' -d '{"piece_ids":[5]}'

# 来回调容量：同一组陶件状态，每档直接取结果
for cap in 30 22 16 10 16 22 30; do
  curl -s -X PUT $B/kiln/capacity -H 'content-type: application/json' \
    -d "{\"capacity\":$cap}" | python3 -c \
    'import json,sys; d=json.load(sys.stdin); r=d["recommendation"]; \
     print(d["capacity"], r["piece_count"], r["additional_slots"])'
done

# 选件次数统计：轮次不因调容量增加，只有登记/入窑/卸窑后才重算
curl -s $B/kiln/plan-cache | python3 -m json.tool
```

## 测试

```bash
.venv/bin/pytest            # 37 项：领域 / API / 并发
```

- `tests/test_domain.py`：试片共用、端点交集、容量与温度校验、补装最优性
  （含 60 组与穷举的对拍），以及逐容量档与全量求解的一致性、选件次数不随档数增长。
- `tests/test_api.py`：登记上限、原子拒绝、原记录保留、补装建议可落地、
  容量调整、卸窑，以及来回调容量只取档、入窑/卸窑后建议随状态刷新。
- `tests/test_concurrency.py`：真实 uvicorn + 多线程并发确认（容量边界、同釉
  共享试片、温度冲突、重复确认、查询快照自洽，建议不得包含已装件）。

## 校对脚本

```bash
# 逐容量档对照归档版全量求解，并统计一轮计算的选件次数（无需改动数据库）
PYTHONPATH=. python3 scripts/verify_tiers.py
# 对运行中的服务做端到端实测（登记 -> 入窑 -> 来回调容量 -> 改变实装再查窑）
python3 scripts/demo_probe.py http://127.0.0.1:8000
```

## 设计说明

- **并发控制**：写路径使用 `BEGIN IMMEDIATE`，在事务一开始就拿 SQLite 写锁，
  容量/温度校验与写入处于同一事务，不存在「先查后写」竞态；失败整体回滚。
  因此容量与试片计数在并发下仍然准确。SQLite 写是串行的，容器固定
  `--workers 1`。
- **读一致性**：`GET /kiln` 在只读事务中取「容量、已装件、未装件、总件数」，
  保证返回的已装列表、占用格、补装建议互相自洽。
- **补装算法**：按釉号分组做背包 DP（每件 1 票、同釉共享 1 格试片），并枚举
  候选共用温度点（已装温区下限，或某补装件温区下限）。每个温度只做一次 DP，
  DP 预算取最大剩余格数，其结果覆盖所有容量档；容量 ≤ 30、件数 ≤ 60，
  计算量可忽略。逐档展开时按「件数 - 真实占用格 - id 序」选取，保证与逐档
  全量求解结果完全相同（`scripts/verify_tiers.py` 已对拍）。

## 已知余项

- 无鉴权与操作审计日志：任何调用方可登记/确认/卸窑。
- 单实例假设：SQLite 适合单容器；多副本需换成 PostgreSQL 并把容量约束放入
  数据库事务。
- 补装建议只保证「件数最多」，不按工人熟练度、窑内位置等做二次排序。
- 未提供陶件修改/删除接口（避免已装件被改写）。
