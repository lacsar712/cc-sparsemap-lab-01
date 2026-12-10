# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

# 映射写路径全局串行锁：两名映射员同抢一键时，
# “读边界 -> 校验 -> 落库”整段在同一临界区里跑，杜绝双写成双份正式号。
# 可重入：同一写请求内层再取锁（如打洞挂靠区段）不会自死锁。
WRITE_LOCK = threading.RLock()


@contextmanager
def write_serialized():
    WRITE_LOCK.acquire()
    try:
        yield
    finally:
        WRITE_LOCK.release()


def data_dir() -> Path:
    raw = os.environ.get("SPARSEMAP_DATA")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "data"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS volume_book(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vol_code TEXT NOT NULL UNIQUE,
  label TEXT NOT NULL,
  sector_bytes REAL NOT NULL,
  capacity_lba REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS extent_alloc(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ext_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  start_lba REAL NOT NULL,
  length_sec REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS punch_hole(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  punch_code TEXT NOT NULL UNIQUE,
  ext_code TEXT NOT NULL,
  hole_lba REAL NOT NULL,
  hole_len REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS extent_journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  jrn_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  op_kind TEXT NOT NULL,
  payload_line TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS scrub_scan(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scrub_code TEXT NOT NULL UNIQUE,
  ext_code TEXT NOT NULL,
  expect_crc TEXT NOT NULL,
  got_crc TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS snap_pin(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  snap_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  pin_lba REAL NOT NULL,
  extent_count REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS promote_sign(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  promo_code TEXT NOT NULL UNIQUE,
  snap_code TEXT NOT NULL,
  signer TEXT NOT NULL,
  gate_note TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT,
  row_id INTEGER,
  action TEXT,
  detail TEXT,
  actor TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_extent_vol ON extent_alloc(vol_code);
CREATE INDEX IF NOT EXISTS idx_punch_ext ON punch_hole(ext_code);
CREATE INDEX IF NOT EXISTS idx_journal_vol ON extent_journal(vol_code);
CREATE INDEX IF NOT EXISTS idx_scrub_ext ON scrub_scan(ext_code);
CREATE INDEX IF NOT EXISTS idx_snap_vol ON snap_pin(vol_code);
"""


class _Conn:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type:
                self.conn.rollback()
            else:
                self.conn.commit()
        finally:
            self.conn.close()
        return False


def connect() -> _Conn:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "sparsemap.sqlite3", timeout=30)
    conn.row_factory = sqlite3.Row
    # 在线切流下多读单写更稳；busy_timeout 让锁等待而不是立刻报 database is locked。
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    return _Conn(conn)


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
