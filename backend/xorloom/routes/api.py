"""REST 聚合路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from xorloom import auth
from xorloom.cut_registry import list_cuts
from xorloom.heatperf import thermal_service
from xorloom.loom import buffer_lock, feed_service, weave_log
from xorloom.scrap import box_service, reason_catalog
from xorloom.spindle import formal_book, trace_service, version_gate

router = APIRouter()


def require_user(x_xorloom_token: str | None = Header(default=None, alias=auth.TOKEN_HEADER)):
    user = auth.user_from_token(x_xorloom_token)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


class LoginBody(BaseModel):
    username: str
    password: str


@router.post("/api/auth/login")
def login(body: LoginBody) -> dict[str, Any]:
    user = auth.authenticate(body.username, body.password)
    if not user:
        raise HTTPException(status_code=403, detail="账号或口令错误")
    token = auth.issue_token(user.username)
    return {"token": token, "display_name": user.display_name}


@router.get("/api/auth/me")
def me(user=Depends(require_user)) -> dict[str, Any]:
    return {"username": user.username, "display_name": user.display_name}


class FeedBody(BaseModel):
    label: str = Field(min_length=1)
    raw_hex: str = Field(min_length=2)


@router.post("/api/loom/feed")
def loom_feed(body: FeedBody, user=Depends(require_user)) -> dict[str, Any]:
    return feed_service.ingest_hex_label(body.label, body.raw_hex)


@router.get("/api/loom/feeds")
def loom_feeds(user=Depends(require_user)) -> list[dict[str, Any]]:
    return feed_service.list_feeds()


@router.get("/api/spindle/traces")
def traces(user=Depends(require_user)) -> list[dict[str, Any]]:
    return trace_service.list_traces()


@router.get("/api/spindle/traces/{trace_id}")
def trace_one(trace_id: int, user=Depends(require_user)) -> dict[str, Any]:
    row = trace_service.trace_detail(trace_id)
    if not row:
        raise HTTPException(status_code=404, detail="迹不存在")
    return row


class FormalBody(BaseModel):
    trace_id: int
    book_no: str
    version: int = 2
    loom_id: int | None = None
    shift_id: str | None = None


@router.post("/api/spindle/formal/propose")
def formal_propose(body: FormalBody, user=Depends(require_user)) -> dict[str, Any]:
    return formal_book.propose_book(
        body.trace_id, body.book_no, body.version,
        loom_id=body.loom_id, shift_id=body.shift_id,
    )


@router.get("/api/spindle/formal")
def formal_list(user=Depends(require_user)) -> list[dict[str, Any]]:
    return formal_book.list_formal_books()


@router.get("/api/scrap/box")
def scrap_list(user=Depends(require_user)) -> list[dict[str, Any]]:
    return box_service.list_scrap()


@router.get("/api/scrap/reasons")
def scrap_reasons(user=Depends(require_user)) -> list[dict[str, Any]]:
    return reason_catalog.merged_reason_table()


@router.get("/api/heat/board")
def heat_board(user=Depends(require_user)) -> list[dict[str, Any]]:
    return thermal_service.board_rows()


@router.get("/api/heat/kit/{loom_id}")
def heat_kit(loom_id: int, user=Depends(require_user)) -> dict[str, Any]:
    status = thermal_service.latest_kit_status(loom_id)
    if status is None:
        raise HTTPException(status_code=404, detail="该织机尚无采样")
    return status


class HeatSampleBody(BaseModel):
    loom_id: int
    mem_kb: int
    threshold_kb: int = 1024
    temp_c: int = 0
    temp_threshold_c: int = 85
    shift_id: str | None = None
    trace_id: int | None = None
    chunk_hex: list[str] = Field(default_factory=list)


@router.post("/api/heat/sample")
def heat_sample(body: HeatSampleBody, user=Depends(require_user)) -> dict[str, Any]:
    chunks = [bytes.fromhex(h) for h in body.chunk_hex if h]
    return thermal_service.sample_thermal(
        body.loom_id, body.mem_kb, body.threshold_kb, chunks,
        temp_c=body.temp_c, temp_threshold_c=body.temp_threshold_c,
        shift_id=body.shift_id, trace_id=body.trace_id,
    )


@router.get("/api/heat/quarantine")
def heat_quarantine(user=Depends(require_user)) -> list[dict[str, Any]]:
    return thermal_service.list_quarantine()


class ReleaseBody(BaseModel):
    quarantine_id: int


@router.post("/api/heat/quarantine/release")
def heat_release(body: ReleaseBody, user=Depends(require_user)) -> dict[str, Any]:
    result = thermal_service.release_quarantine(body.quarantine_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result)
    return result


class StressBody(BaseModel):
    loom_id: int
    shift_id: str | None = None
    cycles: int = Field(default=60, ge=1, le=2000)
    time_budget_s: float = Field(default=5.0, gt=0, le=60.0)


@router.post("/api/heat/stress")
def heat_stress(body: StressBody, user=Depends(require_user)) -> dict[str, Any]:
    """压测循环：正常-尖峰-回落波形，验证进程不崩、采样耗时守预算。"""
    samples: list[dict[str, Any]] = []
    shift_id = body.shift_id or f"LOOM-STRESS-{body.loom_id}"
    for i in range(body.cycles):
        spike = i % 3 == 1  # 正常 -> 尖峰 -> 回落 三段波形
        samples.append({
            "mem_kb": 2048 if spike else 512,
            "threshold_kb": 1024,
            "temp_c": 97 if spike else 60,
            "temp_threshold_c": 85,
            "chunks": [bytes([0xAA ^ (i & 0xFF)])],
            "shift_id": shift_id,
        })
    return thermal_service.stress_cycle(
        body.loom_id, samples, time_budget_s=body.time_budget_s
    )


@router.get("/api/versions")
def versions(user=Depends(require_user)) -> list[dict[str, Any]]:
    return version_gate.registered_versions()


@router.get("/api/cuts")
def cuts_catalog(user=Depends(require_user)) -> list[dict[str, Any]]:
    return list_cuts()


class LeaseBody(BaseModel):
    token: str
    loom_id: int
    holder: str


@router.post("/api/loom/buffer/acquire")
def buffer_acquire(body: LeaseBody, user=Depends(require_user)) -> dict[str, Any]:
    ok, reason = buffer_lock.registry.try_acquire(body.token, body.loom_id, body.holder)
    return {"ok": ok, "reason": reason, "leases": buffer_lock.registry.snapshot()}


@router.get("/api/loom/sessions")
def loom_sessions(user=Depends(require_user)) -> list[dict[str, Any]]:
    return buffer_lock.active_loom_sessions()


@router.get("/api/loom/weave-logs")
def weave_logs(user=Depends(require_user), loom_id: int | None = None) -> list[dict[str, Any]]:
    return weave_log.list_logs(loom_id=loom_id)