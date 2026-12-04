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
"""


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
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


def init_db(seed: bool = True) -> None:
    with db_cursor(commit=True) as conn:
        conn.executescript(SCHEMA)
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
