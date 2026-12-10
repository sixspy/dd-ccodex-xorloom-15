"""第15刀 thermal_over — 温升内存越阈禁标齐套绿（乙路径）。

覆盖：
* 温升面 / 内存面 / 齐套灯色面 三面同源（终态假绿缺一处即失败）；
* 越阈期正式册零增、废块匣留痕、隔离批次 held；
* 回落确认前灯保持灭，回落后 released 且仅一次入账；
* 双织机越阈窗口同时收班不争用双成；
* 压测循环进程不崩、采样耗时守预算；
* 母仓契约：/api/cuts/15/run 一律 pending 不写正式册。
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from xorloom.app import create_app
from xorloom.comb.parser import build_header_bytes, build_tooth_record
from xorloom.heatperf import thermal_service
from xorloom.spindle import formal_book


@pytest.fixture(scope="module")
def client():
    return TestClient(create_app())


def _token(client) -> str:
    r = client.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
    assert r.status_code == 200
    return r.json()["token"]


def _green_trace(client, token: str, label: str) -> int:
    stream = build_header_bytes(2, 48, 9011)
    stream += build_tooth_record(48, 1, 3, b"G01X12.5")
    stream += build_tooth_record(48, 2, 4, b"G02Y8.0")
    r = client.post(
        "/api/loom/feed",
        headers={"X-Xorloom-Token": token},
        json={"label": label, "raw_hex": stream.hex()},
    )
    assert r.status_code == 200 and r.json()["parse_ok"] is True
    return r.json()["trace"]["summary"] and _latest_trace(client, token)


def _latest_trace(client, token: str) -> int:
    return client.get("/api/spindle/traces", headers={"X-Xorloom-Token": token}).json()[0]["id"]


def _formal_count(client, token: str) -> int:
    return len(client.get("/api/spindle/formal", headers={"X-Xorloom-Token": token}).json())


def _sample(client, token: str, **kw):
    body = {
        "loom_id": kw.get("loom_id", 800),
        "shift_id": kw.get("shift_id", "LOOM-HEAT-UT"),
        "temp_c": kw.get("temp_c", 60),
        "temp_threshold_c": kw.get("temp_threshold_c", 85),
        "mem_kb": kw.get("mem_kb", 512),
        "threshold_kb": kw.get("threshold_kb", 1024),
        "chunk_hex": kw.get("chunk_hex", ["aa", "55"]),
    }
    return client.post("/api/heat/sample", headers={"X-Xorloom-Token": token}, json=body).json()


# ---------- 三面同源：温升面、内存面、齐套灯色面 ----------

def test_temp_breach_alone_kills_light(client):
    """仅温升越阈（内存正常）：温度面越阈，灯必须灭 —— 修复前的假绿主面。"""
    token = _token(client)
    out = _sample(client, token, loom_id=801, shift_id="LOOM-T-ONLY",
                  temp_c=97, mem_kb=512)
    assert out["thermal_over"] is True
    assert out["mem_over"] is False
    assert out["breach"] is True
    assert out["kit_green"] is False
    assert out["breach_reasons"] == ["thermal_over"]


def test_mem_breach_alone_kills_light(client):
    """仅内存越阈（温度正常）：内存面越阈，灯必须灭。"""
    token = _token(client)
    out = _sample(client, token, loom_id=802, shift_id="LOOM-M-ONLY",
                  temp_c=60, mem_kb=2048)
    assert out["thermal_over"] is False
    assert out["mem_over"] is True
    assert out["breach"] is True
    assert out["kit_green"] is False


def test_both_breach_same_sample(client):
    """LOOM-HEAT-8：温升与内存同次越阈，两面同红、灯灭、隔离批次开启。"""
    token = _token(client)
    out = _sample(client, token, loom_id=803, shift_id="LOOM-HEAT-8",
                  temp_c=97, mem_kb=2048)
    assert out["thermal_over"] is True and out["mem_over"] is True
    assert out["kit_green"] is False
    assert out["quarantine_id"] is not None
    # 板上行与采样响应同源
    board = client.get("/api/heat/board", headers={"X-Xorloom-Token": token}).json()
    row = next(r for r in board if r["id"] == out["id"])
    assert row["thermal_over"] == 1 and row["mem_over"] == 1 and row["kit_green"] == 0


def test_normal_sample_green_no_breach(client):
    token = _token(client)
    out = _sample(client, token, loom_id=804, shift_id="LOOM-OK",
                  temp_c=55, mem_kb=300)
    assert out["breach"] is False and out["kit_green"] is True
    assert out["quarantine_id"] is None


# ---------- 乙路径：隔离、零增、回落、一次入账 ----------

def test_quarantine_held_blocks_formal_and_scrap_boxed(client):
    """失败现象乙：越阈期间正式册零增，废块匣有 thermal_over，隔离 held。"""
    token = _token(client)
    trace_id = _green_trace(client, token, "UT-held")
    shift = "LOOM-Q-HELD"
    _sample(client, token, loom_id=810, shift_id=shift, temp_c=99, mem_kb=2048)

    before = _formal_count(client, token)
    prop = client.post(
        "/api/spindle/formal/propose",
        headers={"X-Xorloom-Token": token},
        json={"trace_id": trace_id, "book_no": "FC-HELD", "version": 2,
              "loom_id": 810, "shift_id": shift},
    ).json()
    after = _formal_count(client, token)
    assert prop["ok"] is False and prop["error"] == "thermal_quarantine_held"
    assert after == before  # 正式册零增

    scrap = client.get("/api/scrap/box", headers={"X-Xorloom-Token": token}).json()
    assert any(s["reason_code"] == "thermal_over" and shift in (s["detail"] or "") for s in scrap)

    q = client.get("/api/heat/quarantine", headers={"X-Xorloom-Token": token}).json()
    held = next(x for x in q if x["shift_id"] == shift)
    assert held["state"] == "held"


def test_light_stays_off_during_breach_window_no_relit(client):
    """越阈窗口连续采样，灯始终灭，不得中途补点亮。"""
    token = _token(client)
    shift = "LOOM-WINDOW"
    for i in range(4):
        out = _sample(client, token, loom_id=811, shift_id=shift,
                      temp_c=90 + i, mem_kb=1500)
        assert out["kit_green"] is False and out["breach"] is True
    # 仍是同一个 held 批次（续期而非重开）
    q = [x for x in client.get("/api/heat/quarantine",
                               headers={"X-Xorloom-Token": token}).json() if x["shift_id"] == shift]
    assert len(q) == 1 and q[0]["state"] == "held" and q[0]["sample_count"] == 4


def test_recovery_then_single_booking(client):
    """回落正常采样 -> held 转 released、灯转绿 -> 正式册恰好一次入账 -> booked，再提被拒。"""
    token = _token(client)
    trace_id = _green_trace(client, token, "UT-recover")
    shift = "LOOM-RECOVER"
    breach = _sample(client, token, loom_id=812, shift_id=shift, temp_c=98, mem_kb=2048)
    qid = breach["quarantine_id"]

    # 回落确认
    rec = _sample(client, token, loom_id=812, shift_id=shift, temp_c=60, mem_kb=512)
    assert rec["kit_green"] is True and rec["released_id"] == qid
    q = client.get("/api/heat/quarantine", headers={"X-Xorloom-Token": token}).json()
    assert next(x for x in q if x["id"] == qid)["state"] == "released"

    before = _formal_count(client, token)
    p1 = formal_book.propose_book(trace_id, "FC-REC", 2, loom_id=812, shift_id=shift)
    assert p1["ok"] is True and p1["status"] == "booked" and p1["quarantine_id"] == qid
    assert _formal_count(client, token) == before + 1

    # 第二次提案不得再入账
    p2 = formal_book.propose_book(trace_id, "FC-REC-DUP", 2, loom_id=812, shift_id=shift)
    assert p2["ok"] is False and p2["error"] == "quarantine_already_booked"
    assert _formal_count(client, token) == before + 1


def test_release_endpoint_requires_actual_recovery(client):
    token = _token(client)
    shift = "LOOM-REL-GATE"
    breach = _sample(client, token, loom_id=813, shift_id=shift, temp_c=98, mem_kb=2048)
    # 仍在越阈，显式回落确认必须被拒
    r = client.post("/api/heat/quarantine/release",
                    headers={"X-Xorloom-Token": token},
                    json={"quarantine_id": breach["quarantine_id"]})
    assert r.status_code == 409
    # 正常采样后才放行
    _sample(client, token, loom_id=813, shift_id=shift, temp_c=60, mem_kb=512)
    r2 = client.post("/api/heat/quarantine/release",
                     headers={"X-Xorloom-Token": token},
                     json={"quarantine_id": breach["quarantine_id"]})
    assert r2.status_code == 200 and r2.json()["state"] == "released"


# ---------- 争用：双织机越阈窗口同时收班 ----------

def test_concurrent_shift_close_no_double_book(client):
    """两台织机在越阈窗口同时收班：隔离批次至多入账一次，册内无双成。"""
    token = _token(client)
    trace_id = _green_trace(client, token, "UT-contention")
    shift = "LOOM-CONTEND"
    breach = _sample(client, token, loom_id=820, shift_id=shift, temp_c=97, mem_kb=2048)
    qid = breach["quarantine_id"]
    _sample(client, token, loom_id=820, shift_id=shift, temp_c=60, mem_kb=512)  # 回落放行

    results: list[dict] = []
    errors: list[Exception] = []

    def worker(book_no: str):
        try:
            results.append(formal_book.propose_book(
                trace_id, book_no, 2, loom_id=820, shift_id=shift))
        except Exception as exc:  # 进程不崩：任何异常都被捕获记录
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("FC-C1",))
    t2 = threading.Thread(target=worker, args=("FC-C2",))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert errors == []
    oks = [r for r in results if r.get("ok")]
    assert len(oks) == 1  # 恰好一次
    assert all(r.get("quarantine_id") == qid for r in results if "quarantine_id" in r)

    # 库里物理上只有一条引用该隔离批次的正式册行
    import sqlite3
    from xorloom import db
    conn = db.connect()
    try:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM formal_cuts WHERE quarantine_id=?", (qid,)
        ).fetchone()["c"]
        assert n == 1
        state = conn.execute(
            "SELECT state FROM quarantine_batches WHERE id=?", (qid,)
        ).fetchone()["state"]
        assert state == "booked"
    finally:
        conn.close()


# ---------- 压测：尖峰回落不崩、耗时守预算 ----------

def test_stress_cycle_survives_spikes_and_holds_budget(client):
    token = _token(client)
    samples = []
    for i in range(120):
        spike = i % 3 == 1
        samples.append({
            "mem_kb": 4096 if spike else 256,
            "threshold_kb": 1024,
            "temp_c": 99 if spike else 55,
            "temp_threshold_c": 85,
            "chunks": [bytes([i & 0xFF]), b"\xa5"],
            "shift_id": "LOOM-STRESS-UT",
        })
    report = thermal_service.stress_cycle(830, samples, time_budget_s=5.0)
    assert report["ok"] is True
    assert report["budget_breach"] is False
    assert report["processed"] == 120
    assert report["saw_breach"] is True and report["saw_recovery"] is True
    assert report["peak_mem_kb"] == 4096 and report["peak_temp_c"] == 99
    assert report["last_kit_green"] is True  # 末拍回落，灯恢复绿


def test_stress_endpoint_http(client):
    token = _token(client)
    r = client.post("/api/heat/stress",
                    headers={"X-Xorloom-Token": token},
                    json={"loom_id": 831, "shift_id": "LOOM-STRESS-HTTP",
                          "cycles": 30, "time_budget_s": 5})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["processed"] == 30 and body["saw_breach"] is True


def test_stress_budget_breach_is_reported_not_raised():
    """预算被压到不可能完成时：返回 budget_breach 标志而非抛异常（进程不崩）。"""
    samples = [{"mem_kb": 512, "threshold_kb": 1024, "temp_c": 60,
                "temp_threshold_c": 85, "chunks": []} for _ in range(5)]
    report = thermal_service.stress_cycle(832, samples, time_budget_s=0.0)
    # time_budget 0：deadline 立即到期，首拍前停，结构完整
    assert report["ok"] is False and report["budget_breach"] is True
    assert report["processed"] == 0


# ---------- 母仓契约 & 离线诊断 ----------

def test_cut15_run_still_pending_never_writes_formal(client):
    token = _token(client)
    before = _formal_count(client, token)
    r = client.post("/api/cuts/15/run",
                    headers={"X-Xorloom-Token": token},
                    json={"note": "LOOM-HEAT-8", "loom_id": 8, "temp_c": 99, "mem_kb": 2048})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending" and body["formal_mutated"] is False
    assert _formal_count(client, token) == before


def test_cut15_diagnose_three_faces():
    from xorloom.comb.cuts.cut_15_thermal_over import diagnose_buffer
    green = diagnose_buffer(b"COMB", temp_c=50, mem_kb=100, threshold_kb=1024)
    assert green["pending_only"] is True and green["kit_green"] is True and green["breach"] is False
    red = diagnose_buffer(b"COMB", temp_c=99, temp_threshold_c=85, mem_kb=2048, threshold_kb=1024)
    assert red["breach"] is True and red["kit_green"] is False
    assert red["thermal_over"] is True and red["mem_over"] is True
    assert red["formal_mutation_allowed"] is False


def test_kit_status_endpoint(client):
    token = _token(client)
    _sample(client, token, loom_id=840, shift_id="LOOM-KIT", temp_c=97, mem_kb=2048)
    r = client.get("/api/heat/kit/840", headers={"X-Xorloom-Token": token})
    assert r.status_code == 200
    body = r.json()
    # 终态假绿三面同源：越阈两面对应灯灭
    assert body["thermal_over"] == 1 and body["mem_over"] == 1 and body["kit_green"] == 0
