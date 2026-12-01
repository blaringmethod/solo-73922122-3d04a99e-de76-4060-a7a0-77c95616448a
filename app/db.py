"""SQLite access layer.

The service works on a single review batch.  Every endpoint opens a short
lived connection; WAL mode lets the background re-assignment job hold an
immediate (write) transaction while reviewers keep claiming/returning orders.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get("REVIEW_DB_PATH", os.path.join(os.getcwd(), "data", "reviews.db"))

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS batches (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manuscripts (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    reviews_needed INTEGER NOT NULL DEFAULT 2
);

CREATE TABLE IF NOT EXISTS reviewers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    -- maximum number of *active* orders this reviewer may hold in the batch
    quota       INTEGER NOT NULL CHECK (quota >= 0)
);

-- recusal / conflict: (reviewer, manuscript) must never be paired
CREATE TABLE IF NOT EXISTS forbidden_pairs (
    reviewer_id   TEXT NOT NULL REFERENCES reviewers(id),
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    reason        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    PRIMARY KEY (reviewer_id, manuscript_id)
);

CREATE TABLE IF NOT EXISTS order_numbers (
    no           TEXT PRIMARY KEY,
    -- available | in_use | returned
    status       TEXT NOT NULL DEFAULT 'in_use',
    assignment_id INTEGER,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no      TEXT NOT NULL UNIQUE,
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    reviewer_id   TEXT NOT NULL REFERENCES reviewers(id),
    -- pending  = 未领 (original dispatch, not yet picked up)
    -- claimed  = 已领
    -- submitted= 已交回
    -- void     = 作废 (recusal void, or replaced during re-assignment)
    status        TEXT NOT NULL DEFAULT 'pending',
    -- original  = 原派单 | replacement = 补派单
    kind          TEXT NOT NULL DEFAULT 'original',
    -- id of the re-assignment job that created / voided this row
    job_id        INTEGER,
    -- the actual review text handed back together with a submitted order;
    -- only submitted orders with non-blank text become response-sheet items
    review_text   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (manuscript_id, reviewer_id)
);

-- a manuscript must never get two active orders for the same reviewer
CREATE UNIQUE INDEX IF NOT EXISTS idx_assignments_active_pair
    ON assignments(manuscript_id, reviewer_id)
    WHERE status IN ('pending', 'claimed', 'submitted');

CREATE TABLE IF NOT EXISTS recusals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reviewer_id   TEXT NOT NULL,
    manuscript_id TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    voided_order_nos TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reassignment_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    status      TEXT NOT NULL DEFAULT 'running', -- running | done | failed
    delay_ms    INTEGER NOT NULL DEFAULT 0,
    returned_baseline_json TEXT NOT NULL DEFAULT '[]',
    report_json TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);

-- 编辑按稿号发给作者的答复单（匿名外审意见 + 逐条答复回收）
CREATE TABLE IF NOT EXISTS response_sheets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no      TEXT NOT NULL UNIQUE,          -- RS-001 起的单调高水位号
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    editor_note   TEXT NOT NULL DEFAULT '',      -- 交回评阅时编辑可附的一段意见
    created_at    TEXT NOT NULL
);

-- 发单瞬间的条目快照：item_no 从 1 起，永远指向发单时的那份评阅（assignment）
CREATE TABLE IF NOT EXISTS response_sheet_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id      INTEGER NOT NULL REFERENCES response_sheets(id),
    item_no       INTEGER NOT NULL,              -- 该单内编号，从 1 起
    assignment_id INTEGER NOT NULL REFERENCES assignments(id),
    -- 发单时冻结的评阅文字；回避生效后对外不再展示，仅留存
    review_text_snapshot TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    UNIQUE (sheet_id, item_no),
    UNIQUE (sheet_id, assignment_id)
);

-- 作者答复：一条有效评阅在全库只入账一份，无论从哪张答复单递交
CREATE TABLE IF NOT EXISTS author_responses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL UNIQUE REFERENCES assignments(id),
    sheet_id      INTEGER NOT NULL REFERENCES response_sheets(id),
    item_no       INTEGER NOT NULL,              -- 递交时所在单上的条目号
    content       TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
"""

# Columns added after the first schema cut; applied on startup when missing.
MIGRATIONS = (
    "ALTER TABLE reassignment_jobs ADD COLUMN returned_baseline_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE assignments ADD COLUMN review_text TEXT",
)


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reassignment_jobs)").fetchall()}
        if "returned_baseline_json" not in cols:
            conn.execute(MIGRATIONS[0])
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(assignments)").fetchall()}
        if "review_text" not in cols:
            conn.execute(MIGRATIONS[1])
    finally:
        conn.close()


@contextmanager
def txn() -> Iterator[sqlite3.Connection]:
    """Immediate write transaction (acquires the WAL write lock up front)."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
