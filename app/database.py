"""SQLite 连接与建表。

数据库文件路径由环境变量 DELIVERY_DB 控制，默认 ./data/delivery.db。
首次启动若库为空，自动写入街道门牌对照与演示投递单（seed）。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("DELIVERY_DB", str(BASE_DIR / "data" / "delivery.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS house_mapping (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    version     TEXT NOT NULL CHECK (version IN ('old', 'new')),
    house_no    TEXT NOT NULL,
    point       TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mapping_unique
    ON house_mapping (batch_id, version, house_no);
CREATE INDEX IF NOT EXISTS idx_mapping_lookup
    ON house_mapping (batch_id, version, house_no);

CREATE TABLE IF NOT EXISTS mail_items (
    mail_no     TEXT PRIMARY KEY,
    point       TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS correction_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    status      TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
    reason      TEXT,
    applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no         TEXT NOT NULL UNIQUE,
    mail_no          TEXT NOT NULL,
    envelope_house   TEXT NOT NULL,
    version_filter   TEXT,
    point            TEXT NOT NULL,
    current_house    TEXT NOT NULL,
    batch_id         INTEGER NOT NULL,
    status           TEXT NOT NULL
        CHECK (status IN ('issued', 'confirmed', 'returned')),
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    confirmed_at     TEXT,
    return_reason    TEXT,
    FOREIGN KEY (mail_no) REFERENCES mail_items (mail_no),
    FOREIGN KEY (batch_id) REFERENCES correction_batches (id)
);
CREATE INDEX IF NOT EXISTS idx_orders_mail ON orders (mail_no);

-- ---------- 换挂牌作业（一条街一次作业） ----------

-- 工长选定一个已生效对照批次开工：old=起初实挂牌号，new=目标号
CREATE TABLE IF NOT EXISTS plate_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_no      TEXT NOT NULL UNIQUE,
    batch_id    INTEGER NOT NULL,
    street      TEXT,
    status      TEXT NOT NULL CHECK (status IN ('active', 'closed')),
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    started_at  TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at   TEXT,
    FOREIGN KEY (batch_id) REFERENCES correction_batches (id)
);

-- 各投递点的实挂牌状态：current_house 为 NULL 表示该户暂时无牌（摘牌已完工待补挂）
CREATE TABLE IF NOT EXISTS plate_state (
    job_id        INTEGER NOT NULL,
    point         TEXT NOT NULL,
    initial_house TEXT NOT NULL,   -- 旧版号：开工时起初的实挂牌号
    target_house  TEXT NOT NULL,   -- 新版号：目标
    current_house TEXT,            -- 现行实挂牌号；仅凭完工报工改变
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (job_id, point),
    FOREIGN KEY (job_id) REFERENCES plate_jobs (id)
);

-- 换挂单(swap，开工时每个变化点一张 available) / 摘牌单(removal，领用时即建即领)
CREATE TABLE IF NOT EXISTS plate_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no      TEXT NOT NULL UNIQUE,
    job_id        INTEGER NOT NULL,
    point         TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('swap', 'removal')),
    initial_house TEXT NOT NULL,    -- 该户旧版（起初实挂）号
    target_house  TEXT,             -- swap 的新版目标号；removal 为 NULL
    removed_house TEXT,             -- 摘牌完工时实际摘下的号牌
    status        TEXT NOT NULL
        CHECK (status IN ('available', 'claimed', 'completed', 'cancelled')),
    reissue_of    TEXT,             -- 撤换挂单后补发的新单指向被撤旧单号
    reason        TEXT,             -- 领单/摘牌时填写的原因
    cancel_reason TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    claimed_at    TEXT,
    completed_at  TEXT,
    cancelled_at  TEXT,
    FOREIGN KEY (job_id) REFERENCES plate_jobs (id)
);
CREATE INDEX IF NOT EXISTS idx_plate_orders_job ON plate_orders (job_id);
CREATE INDEX IF NOT EXISTS idx_plate_orders_point ON plate_orders (job_id, point);
CREATE INDEX IF NOT EXISTS idx_plate_orders_status ON plate_orders (status);
"""


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_cursor(commit: bool = False):
    conn = get_connection()
    try:
        yield conn
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def write_transaction():
    """写事务：BEGIN IMMEDIATE 立即取 SQLite 写锁。

    领单/完工/撤单的“检查占用 -> 落状态”在同一事务内完成，
    多线程或多请求并发领同一资源时由写锁串行化，避免超占。
    """
    conn = get_connection()
    conn.isolation_level = None  # 显式事务，由下面的 BEGIN/COMMIT 控制
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def init_db(seed: bool = True) -> None:
    with db_cursor(commit=True) as conn:
        conn.executescript(SCHEMA)
        # 轻量补列：兼容换牌功能早期版本已建的 plate_orders 表（Docker 命名卷持久化）
        plate_cols = {r["name"] for r in conn.execute("PRAGMA table_info(plate_orders)")}
        if plate_cols and "reason" not in plate_cols:
            conn.execute("ALTER TABLE plate_orders ADD COLUMN reason TEXT")
        if seed and conn.execute("SELECT COUNT(*) FROM house_mapping").fetchone()[0] == 0:
            _seed(conn)


def _seed(conn: sqlite3.Connection) -> None:
    """初始表：旧版 18 号与新版 18 号分属两户，制造同号歧义。"""
    cur = conn.execute(
        "INSERT INTO correction_batches (id, status, reason) VALUES (1, 'applied', '初始门牌对照表')"
    )
    batch_id = cur.lastrowid
    # (version, house_no, point)
    rows = [
        ("old", "18", "P-A"),   # 旧 18 号 = A 户
        ("old", "20", "P-B"),
        ("old", "22", "P-C"),
        ("new", "18", "P-B"),   # 改号后新 18 号 = B 户（旧 20 号）
        ("new", "20", "P-C"),
        ("new", "24", "P-A"),   # A 户现门牌 24 号
    ]
    conn.executemany(
        "INSERT INTO house_mapping (batch_id, version, house_no, point) VALUES (?, ?, ?, ?)",
        [(batch_id, v, h, p) for v, h, p in rows],
    )
    conn.executemany(
        "INSERT INTO mail_items (mail_no, point) VALUES (?, ?)",
        [
            ("M1001", "P-A"),
            ("M1002", "P-B"),
            ("M1003", "P-C"),
            ("M1004", "P-D"),   # 同版唯一但 D 户不在初始对照中的边界件
        ],
    )
