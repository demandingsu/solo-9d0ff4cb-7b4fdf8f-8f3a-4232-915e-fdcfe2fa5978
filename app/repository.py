"""SQLite 持久层：所有写操作在显式事务内完成。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .domain import PieceRecord
from .exceptions import (
    AlreadyLoaded,
    DuplicateCode,
    NotFoundError,
    PieceLimit,
)

DEFAULT_DB_PATH = os.environ.get("KILN_DB_PATH", "data/kiln.db")
DEFAULT_CAPACITY = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS kiln (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    capacity INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 30),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
);

CREATE TABLE IF NOT EXISTS pieces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE,
    label TEXT,
    slots INTEGER NOT NULL CHECK (slots BETWEEN 1 AND 30),
    glaze TEXT NOT NULL CHECK (length(glaze) > 0),
    temp_min INTEGER NOT NULL,
    temp_max INTEGER NOT NULL,
    loaded INTEGER NOT NULL DEFAULT 0 CHECK (loaded IN (0, 1)),
    loaded_at TEXT,
    load_order INTEGER,
    created_at TEXT NOT NULL,
    CHECK (temp_min <= temp_max),
    CHECK (
        (loaded = 0 AND loaded_at IS NULL AND load_order IS NULL)
        OR (loaded = 1 AND loaded_at IS NOT NULL AND load_order IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_pieces_load_order
    ON pieces(load_order) WHERE loaded = 1;
CREATE INDEX IF NOT EXISTS idx_pieces_loaded ON pieces(loaded);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Database:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self.path = str(path)
        self._ready = False
        # 内存库在最后一个连接关闭时会被销毁，需要保留一条常驻连接。
        self._keeper: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        if not self._ready:
            self.initialize()
        return self._connect()

    def _connect(self) -> sqlite3.Connection:
        # 内存库：用共享缓存 URI，使每次连接看到同一个库而不是各自新建。
        uri = self.path.startswith("file:")
        target = self.path
        if target == ":memory:":
            target = "file:kiln-inmemory?mode=memory&cache=shared"
            uri = True
        conn = sqlite3.connect(target, timeout=30, isolation_level=None, uri=uri)
        conn.row_factory = sqlite3.Row
        # journal_mode 是库级持久设置，只在 initialize 里设一次；
        # 每个连接重复设置会在并发下无谓地争抢写锁。
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def initialize(self) -> None:
        """幂等建表；目录创建也延后到此，import 应用不会产生文件。"""
        if self._ready:
            return
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO kiln (id, capacity, revision) VALUES (1, ?, 0)",
                    (DEFAULT_CAPACITY,),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            if self.path == ":memory:":
                self._keeper = conn  # 常驻，防止内存库被销毁
            else:
                conn.close()
        self._ready = True

    def close_shared(self) -> None:
        """释放内存库的常驻连接；文件库无需处理。"""
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None
            self._ready = False

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """写事务：BEGIN IMMEDIATE 立即取得写锁，失败时整笔回滚。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """读事务：固定同一装窑快照，避免读到并发写入的中间状态。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def _row_to_piece(row: sqlite3.Row) -> PieceRecord:
    return PieceRecord(
        id=row["id"],
        code=row["code"],
        label=row["label"],
        slots=row["slots"],
        glaze=row["glaze"],
        temp_min=row["temp_min"],
        temp_max=row["temp_max"],
        loaded=bool(row["loaded"]),
        loaded_at=row["loaded_at"],
        load_order=row["load_order"],
    )


SELECT_COLUMNS = (
    "id, code, label, slots, glaze, temp_min, temp_max, loaded, loaded_at, load_order"
)


def read_kiln(conn: sqlite3.Connection) -> tuple[int, int]:
    row = conn.execute("SELECT capacity, revision FROM kiln WHERE id = 1").fetchone()
    if row is None:  # pragma: no cover - initialize 保证存在
        raise RuntimeError("kiln 行缺失")
    return row["capacity"], row["revision"]


def read_pieces(
    conn: sqlite3.Connection, *, loaded: bool | None = None
) -> list[PieceRecord]:
    if loaded is None:
        rows = conn.execute(
            f"SELECT {SELECT_COLUMNS} FROM pieces ORDER BY id"
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {SELECT_COLUMNS} FROM pieces WHERE loaded = ? "
            "ORDER BY CASE WHEN load_order IS NULL THEN 1 ELSE 0 END, load_order, id",
            (int(loaded),),
        ).fetchall()
    return [_row_to_piece(r) for r in rows]


def count_pieces(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM pieces").fetchone()[0])


def bump_revision(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE kiln SET revision = revision + 1 WHERE id = 1")
    return int(conn.execute("SELECT revision FROM kiln WHERE id = 1").fetchone()[0])


def create_pieces(
    conn: sqlite3.Connection,
    payloads: Sequence[dict],
    limit: int,
) -> list[PieceRecord]:
    """在已开启的写事务内批量插入，保证累计件数不超过上限。"""
    if count_pieces(conn) + len(payloads) > limit:
        raise PieceLimit(
            f"陶件登记总数不能超过 {limit} 件",
            details={"registered": count_pieces(conn), "requested": len(payloads), "limit": limit},
        )
    created_ids: list[int] = []
    now = utcnow()
    try:
        for item in payloads:
            cur = conn.execute(
                "INSERT INTO pieces (code, label, slots, glaze, temp_min, temp_max, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.get("code"),
                    item.get("label"),
                    item["slots"],
                    item["glaze"],
                    item["temp_min"],
                    item["temp_max"],
                    now,
                ),
            )
            created_ids.append(int(cur.lastrowid))
    except sqlite3.IntegrityError as exc:
        if "pieces.code" in str(exc) or "UNIQUE" in str(exc).upper():
            raise DuplicateCode("陶件编号已存在") from exc
        raise
    rows = conn.execute(
        f"SELECT {SELECT_COLUMNS} FROM pieces WHERE id IN ({','.join('?' * len(created_ids))}) "
        "ORDER BY id",
        created_ids,
    ).fetchall()
    bump_revision(conn)
    return [_row_to_piece(r) for r in rows]


def load_pieces(
    conn: sqlite3.Connection,
    requested_ids: Sequence[int],
) -> tuple[list[PieceRecord], int]:
    """把请求的未装件全部标记为已装；已装件与其它未装件保持原样。

    返回 (本次入窑的陶件, 新 revision)。调用方负责约束校验。
    """
    if not requested_ids:
        return [], read_kiln(conn)[1]
    placeholders = ",".join("?" * len(requested_ids))
    rows = conn.execute(
        f"SELECT {SELECT_COLUMNS} FROM pieces WHERE id IN ({placeholders}) ORDER BY id",
        list(requested_ids),
    ).fetchall()
    found = {r["id"]: _row_to_piece(r) for r in rows}

    missing = [pid for pid in requested_ids if pid not in found]
    if missing:
        raise NotFoundError("陶件不存在", details={"missing_ids": missing})
    already = [pid for pid in requested_ids if found[pid].loaded]
    if already:
        raise AlreadyLoaded(
            "陶件已入窑，不能重复确认；已装件继续占位",
            details={"already_loaded_ids": already},
        )

    next_order = int(
        conn.execute(
            "SELECT COALESCE(MAX(load_order), 0) FROM pieces WHERE loaded = 1"
        ).fetchone()[0]
    ) + 1
    now = utcnow()
    for pid in requested_ids:
        conn.execute(
            "UPDATE pieces SET loaded = 1, loaded_at = ?, load_order = ? WHERE id = ? AND loaded = 0",
            (now, next_order, pid),
        )
        next_order += 1

    revision = bump_revision(conn)
    updated = conn.execute(
        f"SELECT {SELECT_COLUMNS} FROM pieces WHERE id IN ({placeholders}) "
        "ORDER BY load_order",
        list(requested_ids),
    ).fetchall()
    return [_row_to_piece(r) for r in updated], revision


def set_capacity(conn: sqlite3.Connection, capacity: int) -> int:
    conn.execute("UPDATE kiln SET capacity = ? WHERE id = 1", (capacity,))
    return bump_revision(conn)


def reset_kiln(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE pieces SET loaded = 0, loaded_at = NULL, load_order = NULL WHERE loaded = 1"
    )
    return bump_revision(conn)
