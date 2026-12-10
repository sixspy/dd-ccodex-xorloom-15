"""第十五刀：温升内存越阈禁标齐套绿（乙路径：隔离待回落，回落后一次入账）。

母仓契约不变：POST /api/cuts/15/run 一律 pending、formal_mutated=False，不写正式切削册。
真正的隔离闸在 heatperf.thermal_service + spindle.formal_book；本模块提供离线诊断钩。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from xorloom.cut_registry import cut_meta, record_pending
from xorloom.heatperf.thermal_service import DEFAULT_TEMP_THRESHOLD_C, _evaluate

router = APIRouter(tags=["cuts"])


class CutPayload(BaseModel):
    sample_hex: str | None = Field(default=None, description="可选样例十六进制流")
    note: str | None = None
    loom_id: int | None = None
    buffer_cap: int | None = None
    temp_c: int | None = None
    temp_threshold_c: int | None = None
    mem_kb: int | None = None
    threshold_kb: int | None = None


@router.get("/api/cuts/15/info")
def cut_info() -> dict[str, Any]:
    meta = cut_meta(15)
    return {
        "cut": meta,
        "status": "enforced",
        "writes_formal": False,
        "path": "B-quarantine-on-recovery-once",
        "rule": "温升或内存越阈即灭灯并隔离，正式册零增；回落确认后仅一次入账",
    }


@router.post("/api/cuts/15/run")
def cut_run(body: CutPayload) -> dict[str, Any]:
    run_id = record_pending(15, body.model_dump())
    meta = cut_meta(15) or {}
    return {
        "status": "pending",
        "run_id": run_id,
        "cut_no": 15,
        "code": meta.get("code"),
        "title": meta.get("title"),
        "formal_mutated": False,
        "hint": "温升内存越阈禁标齐套绿",
    }


def diagnose_buffer(buf: bytes, *, temp_c: int = 0,
                    temp_threshold_c: int = DEFAULT_TEMP_THRESHOLD_C,
                    mem_kb: int = 0, threshold_kb: int = 1024) -> dict[str, Any]:
    """供单元测试与沙箱调用的离线诊断钩：双门控判定，pending_only 恒真。"""
    thermal_over, mem_over, reasons = _evaluate(
        temp_c, temp_threshold_c, mem_kb, threshold_kb
    )
    breach = thermal_over or mem_over
    return {
        "cut_no": 15,
        "code": "thermal_over",
        "byte_len": len(buf),
        "pending_only": True,
        "thermal_over": thermal_over,
        "mem_over": mem_over,
        "breach": breach,
        "breach_reasons": reasons,
        "kit_green": not breach,
        "formal_mutation_allowed": False if breach else None,
    }
