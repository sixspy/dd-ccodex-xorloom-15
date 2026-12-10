"""温升内存板 — 双门控（温升面 + 内存面）与齐套绿，乙路径隔离状态机。

不变量（xorloom-15，第15刀 thermal_over）：
* 温升或内存任一越阈 => 当次采样 kit_green 必灭，且开启/续期隔离批次，废块匣留痕；
* 隔离批次 held 期间正式切削册零增（闸在 spindle.formal_book）；
* 回落需由一次正常采样确认，确认后 held -> released，灯随正常采样转绿，越阈期间不补点亮；
* released 批次至多入账一次（formal_cuts.quarantine_id 唯一约束 + 状态机 booked）。
"""

from __future__ import annotations

import time
from typing import Any

from xorloom import db
from xorloom.comb.xor_lane import xor_lane_over_buffer
from xorloom.scrap.box_service import box_scrap

DEFAULT_TEMP_THRESHOLD_C = 85


def _evaluate(temp_c: int, temp_threshold_c: int, mem_kb: int, threshold_kb: int) -> tuple[bool, bool, list[str]]:
    thermal_over = temp_c > temp_threshold_c
    mem_over = mem_kb > threshold_kb
    reasons: list[str] = []
    if thermal_over:
        reasons.append("thermal_over")
    if mem_over:
        reasons.append("mem_over")
    return thermal_over, mem_over, reasons


def _open_quarantine(conn, *, loom_id: int, shift_id: str, trace_id: int | None,
                     thermal_over: bool, mem_over: bool, temp_c: int, mem_kb: int,
                     sample_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO quarantine_batches(loom_id, shift_id, trace_id, reason_code, state, "
        "thermal_over, mem_over, peak_temp_c, peak_mem_kb, sample_count, opened_sample_id) "
        "VALUES (?,?,?, 'thermal_over', 'held', ?,?,?,?, 1, ?)",
        (loom_id, shift_id, trace_id, 1 if thermal_over else 0, 1 if mem_over else 0,
         temp_c, mem_kb, sample_id),
    )
    return int(cur.lastrowid)


def sample_thermal(loom_id: int, mem_kb: int, threshold_kb: int, chunks: list[bytes],
                   temp_c: int = 0, temp_threshold_c: int = DEFAULT_TEMP_THRESHOLD_C,
                   shift_id: str | None = None, trace_id: int | None = None) -> dict[str, Any]:
    digest = xor_lane_over_buffer(chunks)
    thermal_over, mem_over, reasons = _evaluate(temp_c, temp_threshold_c, mem_kb, threshold_kb)
    breach = thermal_over or mem_over
    # 任一面越阈即灭灯；两面全正常才允许绿 —— 终态假绿三面同源。
    kit_green = 0 if breach else 1
    shift_key = shift_id or f"LOOM-{loom_id}"

    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO thermal_samples(loom_id, shift_id, temp_c, temp_threshold_c, mem_kb, "
            "threshold_kb, xor_digest_hex, thermal_over, mem_over, breach, kit_green) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (loom_id, shift_key, temp_c, temp_threshold_c, mem_kb, threshold_kb,
             digest.hex(), 1 if thermal_over else 0, 1 if mem_over else 0,
             1 if breach else 0, kit_green),
        )
        sample_id = int(cur.lastrowid)

        held = conn.execute(
            "SELECT * FROM quarantine_batches WHERE loom_id=? AND shift_id=? AND state='held' "
            "ORDER BY id DESC LIMIT 1",
            (loom_id, shift_key),
        ).fetchone()

        quarantine_id: int | None = None
        released_id: int | None = None
        if breach:
            if held is None:
                quarantine_id = _open_quarantine(
                    conn, loom_id=loom_id, shift_id=shift_key, trace_id=trace_id,
                    thermal_over=thermal_over, mem_over=mem_over, temp_c=temp_c,
                    mem_kb=mem_kb, sample_id=sample_id,
                )
                # 废块匣：每个越阈隔离批次留一条 thermal_over 痕。
                conn.commit()
                box_scrap(trace_id, "thermal_over",
                          detail=f"{shift_key} 越阈隔离批次#{quarantine_id}：" + "+".join(reasons))
            else:
                quarantine_id = int(held["id"])
                conn.execute(
                    "UPDATE quarantine_batches SET sample_count=sample_count+1, "
                    "peak_temp_c=MAX(peak_temp_c, ?), peak_mem_kb=MAX(peak_mem_kb, ?), "
                    "thermal_over=MAX(thermal_over, ?), mem_over=MAX(mem_over, ?) WHERE id=?",
                    (temp_c, mem_kb, 1 if thermal_over else 0, 1 if mem_over else 0, quarantine_id),
                )
        elif held is not None:
            # 一次正常采样确认回落：held -> released，灯随本次正常采样转绿。
            quarantine_id = int(held["id"])
            conn.execute(
                "UPDATE quarantine_batches SET state='released', released_at=datetime('now') WHERE id=?",
                (quarantine_id,),
            )
            released_id = quarantine_id

        conn.commit()
        return {
            "id": sample_id,
            "loom_id": loom_id,
            "shift_id": shift_key,
            "temp_c": temp_c,
            "temp_threshold_c": temp_threshold_c,
            "mem_kb": mem_kb,
            "threshold_kb": threshold_kb,
            "thermal_over": thermal_over,
            "mem_over": mem_over,
            "breach": breach,
            "breach_reasons": reasons,
            "kit_green": bool(kit_green),
            "xor_digest_hex": digest.hex(),
            "quarantine_id": quarantine_id,
            "released_id": released_id,
        }
    finally:
        conn.close()


def release_quarantine(quarantine_id: int) -> dict[str, Any]:
    """显式回落确认（正常采样已自动放行，此接口供人工/复核兜底）。"""
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM quarantine_batches WHERE id=?", (quarantine_id,)
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "quarantine_missing"}
        if row["state"] == "released":
            # 回落采样已自动放行：幂等返回，不报错。
            return {"ok": True, "quarantine_id": quarantine_id, "state": "released", "idempotent": True}
        if row["state"] != "held":
            return {"ok": False, "error": "not_held", "state": row["state"]}
        latest = conn.execute(
            "SELECT thermal_over, mem_over FROM thermal_samples "
            "WHERE loom_id=? AND shift_id=? ORDER BY id DESC LIMIT 1",
            (row["loom_id"], row["shift_id"]),
        ).fetchone()
        if latest is None or latest["thermal_over"] or latest["mem_over"]:
            return {"ok": False, "error": "not_recovered", "state": "held"}
        conn.execute(
            "UPDATE quarantine_batches SET state='released', released_at=datetime('now') WHERE id=?",
            (quarantine_id,),
        )
        conn.commit()
        return {"ok": True, "quarantine_id": quarantine_id, "state": "released"}
    finally:
        conn.close()


def list_quarantine(limit: int = 80) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM quarantine_batches ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_quarantine(quarantine_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM quarantine_batches WHERE id=?", (quarantine_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def find_open_quarantine(loom_id: int, shift_id: str) -> dict[str, Any] | None:
    """正式册闸口：该班次最近一个隔离批次（held/released/booked 都要拦住）。"""
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM quarantine_batches WHERE loom_id=? AND shift_id=? "
            "ORDER BY id DESC LIMIT 1",
            (loom_id, shift_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def mark_booked(quarantine_id: int) -> bool:
    conn = db.connect()
    try:
        cur = conn.execute(
            "UPDATE quarantine_batches SET state='booked', booked_at=datetime('now') "
            "WHERE id=? AND state='released'",
            (quarantine_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def board_rows(limit: int = 60) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, loom_id, shift_id, temp_c, temp_threshold_c, mem_kb, threshold_kb, "
            "xor_digest_hex, thermal_over, mem_over, breach, kit_green, sampled_at "
            "FROM thermal_samples ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def latest_kit_status(loom_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT shift_id, temp_c, temp_threshold_c, mem_kb, threshold_kb, thermal_over, "
            "mem_over, breach, kit_green, sampled_at FROM thermal_samples "
            "WHERE loom_id=? ORDER BY id DESC LIMIT 1",
            (loom_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def stress_cycle(loom_id: int, samples: list[dict[str, Any]], *, time_budget_s: float = 5.0) -> dict[str, Any]:
    """压测循环：内存尖峰回落全过程不崩、采样耗时守住预算。

    每个 sample 形如 {mem_kb, threshold_kb, temp_c, temp_threshold_c, chunks, shift_id, trace_id}。
    硬预算：deadline 到时立即停止并标记 budget_breach，已完成采样保持一致，不抛异常（进程不崩）。
    """
    started = time.perf_counter()
    deadline = started + time_budget_s
    peak_mem = 0
    peak_temp = 0
    saw_breach = False
    saw_recovery = False
    last_kit_green = True
    processed = 0
    for spec in samples:
        if time.perf_counter() >= deadline:
            elapsed = time.perf_counter() - started
            return {
                "ok": False,
                "budget_breach": True,
                "time_budget_s": time_budget_s,
                "elapsed_s": elapsed,
                "processed": processed,
                "requested": len(samples),
                "peak_mem_kb": peak_mem,
                "peak_temp_c": peak_temp,
                "saw_breach": saw_breach,
                "saw_recovery": saw_recovery,
                "last_kit_green": last_kit_green,
            }
        out = sample_thermal(
            loom_id=loom_id,
            mem_kb=spec["mem_kb"],
            threshold_kb=spec.get("threshold_kb", 1024),
            chunks=spec.get("chunks", []),
            temp_c=spec.get("temp_c", 0),
            temp_threshold_c=spec.get("temp_threshold_c", DEFAULT_TEMP_THRESHOLD_C),
            shift_id=spec.get("shift_id"),
            trace_id=spec.get("trace_id"),
        )
        processed += 1
        peak_mem = max(peak_mem, out["mem_kb"])
        peak_temp = max(peak_temp, out["temp_c"])
        if out["breach"]:
            saw_breach = True
        elif saw_breach and out["kit_green"]:
            saw_recovery = True
        last_kit_green = out["kit_green"]

    elapsed = time.perf_counter() - started
    within_budget = elapsed <= time_budget_s
    return {
        "ok": within_budget,
        "budget_breach": not within_budget,
        "time_budget_s": time_budget_s,
        "elapsed_s": elapsed,
        "processed": processed,
        "requested": len(samples),
        "peak_mem_kb": peak_mem,
        "peak_temp_c": peak_temp,
        "saw_breach": saw_breach,
        "saw_recovery": saw_recovery,
        "last_kit_green": last_kit_green,
    }
