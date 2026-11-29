"""SQLite 连接与建表。所有区间为零基、含起点、不含终点，单位毫米。"""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS parent_rolls (
    roll_id   TEXT PRIMARY KEY,
    length_mm INTEGER NOT NULL CHECK (length_mm > 0)
);

CREATE TABLE IF NOT EXISTS inspected_intervals (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id  TEXT NOT NULL REFERENCES parent_rolls(roll_id) ON DELETE CASCADE,
    start_mm INTEGER NOT NULL,
    end_mm   INTEGER NOT NULL,
    CHECK (start_mm >= 0 AND start_mm < end_mm)
);
CREATE INDEX IF NOT EXISTS idx_insp_roll ON inspected_intervals(roll_id, start_mm, end_mm);

CREATE TABLE IF NOT EXISTS splice_orders (
    roll_id          TEXT PRIMARY KEY,
    version          INTEGER NOT NULL,
    total_length_mm  INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id     TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('parent', 'roll')),
    source_ref  TEXT NOT NULL,
    start_mm    INTEGER NOT NULL,
    end_mm      INTEGER NOT NULL,
    reversed    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (roll_id, seq),
    CHECK (start_mm >= 0 AND start_mm < end_mm)
);
CREATE INDEX IF NOT EXISTS idx_seg_roll ON segments(roll_id, seq);

-- 每卷未检区间覆盖（提交接卷单时预计算；改单只重算本卷，跳过下游卷）。
-- orientation: 0 = 成品卷坐标与母卷坐标同向；1 = 反向（倒卷复合结果）。
CREATE TABLE IF NOT EXISTS coverage (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id         TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
    start_mm        INTEGER NOT NULL,
    end_mm          INTEGER NOT NULL,
    parent_roll_id  TEXT NOT NULL,
    parent_start_mm INTEGER NOT NULL,
    parent_end_mm   INTEGER NOT NULL,
    orientation     INTEGER NOT NULL DEFAULT 0,
    CHECK (start_mm < end_mm AND parent_start_mm < parent_end_mm)
);
CREATE INDEX IF NOT EXISTS idx_cov_roll ON coverage(roll_id, start_mm, end_mm);
"""


def connect(db_path):
    """isolation_level=None：事务由调用方显式 BEGIN/COMMIT/ROLLBACK 控制。"""
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path):
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")  # 读写不互斥，支撑查询快照
        conn.executescript(SCHEMA)
    finally:
        conn.close()
