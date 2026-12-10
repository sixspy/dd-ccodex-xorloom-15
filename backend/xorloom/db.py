"""SQLite 访问 — 环境变量 XORLOOM_DB 默认 data/xorloom.sqlite。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path("data/xorloom.sqlite")


def db_path() -> Path:
    raw = os.environ.get("XORLOOM_DB", str(DEFAULT_DB))
    return Path(raw)


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def connect() -> sqlite3.Connection:
    path = db_path()
    ensure_parent(path)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comb_feeds (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    raw_hex TEXT NOT NULL,
    byte_len INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cut_traces (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER REFERENCES comb_feeds(id),
    tooth_count INTEGER NOT NULL,
    spindle_id INTEGER NOT NULL,
    summary_json TEXT NOT NULL,
    preview_ok INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS formal_cuts (
    id INTEGER PRIMARY KEY,
    trace_id INTEGER REFERENCES cut_traces(id),
    book_no TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    quarantine_id INTEGER REFERENCES quarantine_batches(id),
    promoted_at TEXT
);

CREATE TABLE IF NOT EXISTS scrap_blocks (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER,
    reason_code TEXT NOT NULL,
    detail TEXT,
    boxed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS thermal_samples (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    shift_id TEXT,
    temp_c INTEGER NOT NULL DEFAULT 0,
    temp_threshold_c INTEGER NOT NULL DEFAULT 85,
    mem_kb INTEGER NOT NULL,
    threshold_kb INTEGER NOT NULL,
    xor_digest_hex TEXT NOT NULL,
    thermal_over INTEGER NOT NULL DEFAULT 0,
    mem_over INTEGER NOT NULL DEFAULT 0,
    breach INTEGER NOT NULL DEFAULT 0,
    kit_green INTEGER NOT NULL DEFAULT 0,
    sampled_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS quarantine_batches (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    shift_id TEXT NOT NULL,
    trace_id INTEGER REFERENCES cut_traces(id),
    reason_code TEXT NOT NULL DEFAULT 'thermal_over',
    state TEXT NOT NULL DEFAULT 'held',
    thermal_over INTEGER NOT NULL DEFAULT 0,
    mem_over INTEGER NOT NULL DEFAULT 0,
    peak_temp_c INTEGER NOT NULL DEFAULT 0,
    peak_mem_kb INTEGER NOT NULL DEFAULT 0,
    sample_count INTEGER NOT NULL DEFAULT 1,
    opened_sample_id INTEGER,
    released_at TEXT,
    booked_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS weave_logs (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    block_no INTEGER NOT NULL,
    half_write INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    logged_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loom_sessions (
    id INTEGER PRIMARY KEY,
    loom_name TEXT NOT NULL,
    buffer_token TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    started_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS blackbox_versions (
    version INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    registered INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS cut_runs (
    id INTEGER PRIMARY KEY,
    cut_no INTEGER NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate(conn: sqlite3.Connection) -> None:
    """对已存在的旧库补列 — 新建表由 SCHEMA_SQL 的 IF NOT EXISTS 负责。"""
    thermal_cols = _column_names(conn, "thermal_samples")
    thermal_adds = {
        "shift_id": "TEXT",
        "temp_c": "INTEGER NOT NULL DEFAULT 0",
        "temp_threshold_c": "INTEGER NOT NULL DEFAULT 85",
        "thermal_over": "INTEGER NOT NULL DEFAULT 0",
        "mem_over": "INTEGER NOT NULL DEFAULT 0",
        "breach": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, decl in thermal_adds.items():
        if name not in thermal_cols:
            conn.execute(f"ALTER TABLE thermal_samples ADD COLUMN {name} {decl}")

    formal_cols = _column_names(conn, "formal_cuts")
    if "quarantine_id" not in formal_cols:
        conn.execute("ALTER TABLE formal_cuts ADD COLUMN quarantine_id INTEGER")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_formal_quarantine_once "
        "ON formal_cuts(quarantine_id) WHERE quarantine_id IS NOT NULL"
    )
    conn.commit()


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    c = conn or connect()
    try:
        c.executescript(SCHEMA_SQL)
        migrate(c)
        c.commit()
    finally:
        if own:
            c.close()


@contextmanager
def transaction():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()