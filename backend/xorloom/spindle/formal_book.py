"""正式切削册 — 越阈隔离闸 + 回落批次单次入账。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from xorloom import db
from xorloom.heatperf import thermal_service


def list_formal_books(limit: int = 40) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, trace_id, book_no, version, status, quarantine_id, promoted_at "
            "FROM formal_cuts ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def propose_book(trace_id: int, book_no: str, version: int,
                 loom_id: int | None = None, shift_id: str | None = None) -> dict[str, Any]:
    """晋升正式册入口。

    乙路径闸口：
    * 该班次存在 held 隔离批次（温升/内存仍在越阈窗口）=> 拒绝，正式册零增；
    * released（回落已确认）=> 允许且仅允许一次入账，置 booked；
    * 无隔离批次 => 走原 preview_ok 草稿流程。
    """
    conn = db.connect()
    try:
        trace = conn.execute(
            "SELECT id, preview_ok FROM cut_traces WHERE id=?", (trace_id,)
        ).fetchone()
        if not trace:
            return {"ok": False, "error": "trace_missing"}
        if not trace["preview_ok"]:
            return {"ok": False, "error": "preview_not_green", "status": "pending"}

        quarantine = None
        if loom_id is not None and shift_id:
            quarantine = thermal_service.find_open_quarantine(loom_id, shift_id)

        # IMMEDIATE 立即取写锁：双织机在越阈窗口同时收班时，第二个提案阻塞后读不到可入账状态，
        # 配合 ux_formal_quarantine_once 唯一索引，保证同一隔离批次不会双成。
        conn.execute("BEGIN IMMEDIATE")
        if quarantine is not None:
            if quarantine["state"] == "held":
                conn.rollback()
                return {
                    "ok": False,
                    "error": "thermal_quarantine_held",
                    "status": "blocked",
                    "quarantine_id": quarantine["id"],
                    "reason": "温升/内存越阈批次隔离中，回落确认前正式册零增",
                }
            if quarantine["state"] == "booked":
                conn.rollback()
                return {
                    "ok": False,
                    "error": "quarantine_already_booked",
                    "status": "blocked",
                    "quarantine_id": quarantine["id"],
                }
            # released：回落确认后的唯一一次入账。
            try:
                cur = conn.execute(
                    "INSERT INTO formal_cuts(trace_id, book_no, version, status, quarantine_id) "
                    "VALUES (?,?,?, 'booked', ?)",
                    (trace_id, book_no, version, quarantine["id"]),
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "quarantine_already_booked",
                    "status": "blocked",
                    "quarantine_id": quarantine["id"],
                }
            formal_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE quarantine_batches SET state='booked', booked_at=datetime('now') WHERE id=?",
                (quarantine["id"],),
            )
            conn.commit()
            return {
                "ok": True,
                "formal_id": formal_id,
                "status": "booked",
                "quarantine_id": quarantine["id"],
                "once_only": True,
            }

        cur = conn.execute(
            "INSERT INTO formal_cuts(trace_id, book_no, version, status) VALUES (?,?,?, 'draft')",
            (trace_id, book_no, version),
        )
        conn.commit()
        return {"ok": True, "formal_id": int(cur.lastrowid), "status": "draft"}
    finally:
        conn.close()


def book_with_trace(formal_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT f.id, f.trace_id, f.book_no, f.version, f.status, f.quarantine_id, "
            "f.promoted_at, t.summary_json "
            "FROM formal_cuts f LEFT JOIN cut_traces t ON t.id=f.trace_id WHERE f.id=?",
            (formal_id,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        if row["summary_json"]:
            data["trace_summary"] = json.loads(row["summary_json"])
        data.pop("summary_json", None)
        return data
    finally:
        conn.close()
