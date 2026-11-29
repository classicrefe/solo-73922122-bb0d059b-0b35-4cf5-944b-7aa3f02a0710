"""SQLite 连接管理与建表脚本。

图片以 BLOB 直接入库，保证补拍单上的原图/新图不依赖外部文件，
重启后仍可逐张核对；帧条替换与交件结论在同一个事务里提交。
"""
import os
import sqlite3
from contextlib import contextmanager

from flask import current_app
from flask import g

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS shot (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        name       TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS frame (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        shot_id    INTEGER NOT NULL REFERENCES shot(id),
        position   INTEGER NOT NULL,
        content    BLOB NOT NULL,
        sha256     TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_frame_shot_pos ON frame(shot_id, position)",
    """
    CREATE TABLE IF NOT EXISTS reshoot_order (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        shot_id         INTEGER NOT NULL REFERENCES shot(id),
        target_position INTEGER NOT NULL,
        status          TEXT NOT NULL DEFAULT 'open'
            CHECK (status IN ('open', 'matched', 'mismatch')),
        detail          TEXT,
        new_content     BLOB,
        new_sha256      TEXT,
        created_at      TEXT NOT NULL DEFAULT (datetime('now')),
        submitted_at    TEXT,
        decided_at      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_snapshot (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id  INTEGER NOT NULL REFERENCES reshoot_order(id) ON DELETE CASCADE,
        slot      TEXT NOT NULL CHECK (slot IN ('prev', 'target', 'next')),
        frame_id  INTEGER NOT NULL,
        position  INTEGER NOT NULL,
        content   BLOB NOT NULL,
        sha256    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cut_staging (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        shot_id          INTEGER NOT NULL UNIQUE REFERENCES shot(id),
        left_frame_id    INTEGER NOT NULL,
        right_frame_id   INTEGER NOT NULL,
        created_at       TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS staged_frame (
        id          INTEGER PRIMARY KEY,
        staging_id  INTEGER NOT NULL REFERENCES cut_staging(id) ON DELETE CASCADE,
        seq         INTEGER NOT NULL,
        position    INTEGER NOT NULL,
        content     BLOB NOT NULL,
        sha256      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_staged_frame_staging ON staged_frame(staging_id, seq)",
]


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DB_PATH"], detect_types=sqlite3.PARSE_DECLTYPES
        )
        conn.row_factory = sqlite3.Row
        #  autocommit 模式，事务边界全部手写，避免 Python sqlite3 的隐式事务干扰
        conn.isolation_level = None
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        g.db = conn
    return g.db


def close_db(_err=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        for stmt in SCHEMA:
            conn.execute(stmt)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def immediate_transaction(db):
    """BEGIN IMMEDIATE：写事务串行化，帧条改动与交件判定互不覆盖。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
