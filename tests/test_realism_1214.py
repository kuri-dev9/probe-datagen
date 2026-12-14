"""평소 값 흩뜨리기 (12-14 사용자 검토표 ④ · `pemdb1.realism_1214` · 맥스).

생성기를 돌리지 않는다 — 모듈 함수만 본다. 끄면 입력 그대로인지, 켜면 크기가 탐지 기준보다 한참 아래인지를 고정한다.
"""
from __future__ import annotations

import random
from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from datagen import realism as R
from datagen.session import CUM_PLAIN, TRAFFIC_PAIRS

ROOT = Path(__file__).resolve().parents[1]
TS = datetime(2026, 12, 14, 20, 5)


@pytest.fixture
def on():
    R.configure(True)
    yield
    R.configure(False)
    R.CLOCK["fn"] = None


@pytest.fixture
def off():
    R.configure(False)
    yield


def _traffic():
    return [100.0 * (i + 1) for i in range(len(TRAFFIC_PAIRS))], tuple(float(10 * (i + 1)) for i in range(len(CUM_PLAIN)))


def _cells(n: int, cells: int = 400) -> dict:
    return {"ENB_ID": [str(1000 + i % cells) for i in range(n)], "CELL_ID": [str(i % 3) for i in range(n)],
            "IMSI": [f"44010{i:08d}" for i in range(n)]}


# ── 스위치 ────────────────────────────────────────────────────────────────────────────────

def test_config_has_the_switch_on():
    assert "realism_1214: true" in (ROOT / "config/datagen.yaml").read_text()


def test_off_returns_everything_unchanged(off):
    t, p = _traffic()
    assert R.shape_plan(t, p, TRAFFIC_PAIRS, CUM_PLAIN, "1-1", 20, "SA") == (t, p)
    assert R.app_hour_factor("VIDEO", 22) == 1.0
    f = pl.DataFrame({**_cells(100), "REPLY_CODE": [0] * 100, "ANSWER_COUNT": [1] * 100, "QUERY_RETRY_COUNT": [0] * 100})
    assert R.apply_uplane("dns", f, TS).equals(f)


def test_configure_dict_overrides_and_can_turn_off():
    assert R.configure({"bg_rate": 0.001}) is True and R.CFG["bg_rate"] == 0.001
    assert R.configure({"on": False}) is False
    R.configure(False)


# ── ③ · ④ 처리율 · aRTT ────────────────────────────────────────────────────────────────────

def test_cell_bias_is_fixed_per_cell_and_within_spread(on):
    vals = [R.cell_bias(f"{e}-{c}") for e in range(200) for c in range(3)]
    assert all(0.85 <= v <= 1.15 for v in vals)
    assert R.cell_bias("1234-1") == R.cell_bias("1234-1")
    assert max(vals) - min(vals) > 0.2            # 실제로 흩어진다


def test_nr_call_is_faster_and_shorter_rtt_and_volume_is_kept(on):
    t, p = _traffic()
    lt, lp = R.shape_plan(list(t), p, TRAFFIC_PAIRS, CUM_PLAIN, "1-1", 12, "LTE")
    st, sp = R.shape_plan(list(t), p, TRAFFIC_PAIRS, CUM_PLAIN, "1-1", 12, "SA")
    for n, a, b, o in zip(TRAFFIC_PAIRS, lt, st, t):
        if n.endswith("ThroughputTime"):
            assert a / b == pytest.approx(1.8)    # 같은 바이트를 1.8배 빨리
        else:
            assert a == b == o                    # 바이트 · 패킷 · 재전송은 그대로
    for n, a, b, o in zip(CUM_PLAIN, lp, sp, p):
        if n.endswith("RTTTime"):
            assert b / a == pytest.approx(0.7)
        else:
            assert a == b == o                    # RTT 건수는 그대로


def test_nr_lost_call_follows_lte_values(on):
    # 5G 장애로 NR 을 잃은 호는 망 모드가 LTE 다(`session.net_mode_of`) — LTE 호와 똑같다
    t, p = _traffic()
    assert R.shape_plan(list(t), p, TRAFFIC_PAIRS, CUM_PLAIN, "9-1", 19, "LTE") == \
        R.shape_plan(list(t), p, TRAFFIC_PAIRS, CUM_PLAIN, "9-1", 19, "LTE")


def test_busy_hour_is_slower_than_quiet_hour(on):
    assert R.load_factor(19) > 1.0 > R.load_factor(4)
    assert 0.85 < R.load_factor(4) and R.load_factor(19) < 1.15


# ── ② HTTP 응답시간 ─────────────────────────────────────────────────────────────────────────

def test_http_latency_spreads_around_the_old_fixed_value(on):
    rng = random.Random(7)
    xs = sorted(R.http_latency(rng, "1-1", 12) for _ in range(5000))
    assert 0.12 < xs[len(xs) // 2] < 0.26          # 중앙값은 옛 고정값(0.18초) 근처
    assert xs[0] >= 0.01 and xs[-1] <= 3.0
    assert len({round(x, 3) for x in xs}) > 500    # 고정값이 아니다


def test_server_error_answers_slower(on):
    rng = random.Random(1)
    assert all(2.0 * 0.2 <= R.server_error_latency(rng, 0.2) <= 6.0 * 0.2 for _ in range(200))


# ── ⑤ 앱 비중 ──────────────────────────────────────────────────────────────────────────────

def test_app_mix_moves_a_little_by_hour(on):
    assert R.app_hour_factor("VIDEO", 22) == 1.25 and R.app_hour_factor("VIDEO", 1) == 1.25
    assert R.app_hour_factor("VIDEO", 12) == 1.0
    assert R.app_hour_factor("PAY", 12) == 1.15 and R.app_hour_factor("PAY", 22) == 1.0
    assert R.app_hour_factor("ECT", 12) == 1.0


# ── ① 배경 실패 ────────────────────────────────────────────────────────────────────────────

N = 200_000


def test_dns_background_is_about_0_2_percent_and_below_detection(on):
    f = pl.DataFrame({**_cells(N), "REPLY_CODE": [0] * N, "ANSWER_COUNT": [1] * N, "QUERY_RETRY_COUNT": [0] * N},
                     schema_overrides={"REPLY_CODE": pl.Int32, "ANSWER_COUNT": pl.Int32, "QUERY_RETRY_COUNT": pl.Int32})
    g = R.apply_uplane("dns", f, TS, hour=12)
    fail = (g["REPLY_CODE"] != 0).mean()
    retry = (g["QUERY_RETRY_COUNT"] > 0).mean()
    assert 0.001 < fail < 0.004                    # 평균 0.2% 안팎 — 탐지 기준(몇 % 단위)보다 한 자리 아래
    assert fail < retry < 2 * fail + 0.002          # 재시도는 실패보다 많다(재시도 뒤 성공이 따로 있다) — 「재시도 = 1 − 성공」이 아니다
    assert g.schema == f.schema
    assert (g.filter(pl.col("REPLY_CODE") != 0)["ANSWER_COUNT"] == 0).all()


def test_dns_rows_already_failed_by_a_fault_are_left_alone(on):
    f = pl.DataFrame({**_cells(1000), "REPLY_CODE": [3] * 1000, "ANSWER_COUNT": [0] * 1000, "QUERY_RETRY_COUNT": [2] * 1000})
    assert R.apply_uplane("dns", f, TS, hour=12).equals(f)


def test_background_is_spread_over_cells_not_one_value(on):
    f = pl.DataFrame({**_cells(N, cells=50), "REPLY_CODE": [0] * N, "ANSWER_COUNT": [1] * N, "QUERY_RETRY_COUNT": [0] * N})
    g = R.apply_uplane("dns", f, TS, hour=12)
    per = g.group_by("ENB_ID").agg((pl.col("REPLY_CODE") != 0).mean().alias("r"))["r"]
    assert per.max() > 2 * per.min()               # 셀마다 다르다
    assert per.max() < 0.01                        # 가장 높은 셀도 1% 아래(12-10 1% 오탐 자리보다 낮다)


def test_http_background_5xx_also_answers_slower(on):
    n = N
    f = pl.DataFrame({**_cells(n), "STATUS_CODE": [200] * n, "REQUEST_TIME": [99.82] * n, "RESPONSE_TIME": [100.0] * n},
                     schema_overrides={"STATUS_CODE": pl.Int32})
    g = R.apply_uplane("http", f, TS, hour=12)
    bad = g.filter(pl.col("STATUS_CODE") >= 500)
    assert 0.001 < bad.height / n < 0.004
    assert set(bad["STATUS_CODE"].unique()) <= {500, 502, 503}
    gap = bad["RESPONSE_TIME"] - bad["REQUEST_TIME"]
    assert (gap >= 0.18 * 2.0 - 1e-6).all()
    ok = g.filter(pl.col("STATUS_CODE") < 500)
    assert (ok["REQUEST_TIME"] == 99.82).all()


def test_transport_retrans_added_only_on_picked_rows_and_nulls_stay_null(on):
    pay = [100] * (N - 10) + [None] * 10
    ret = [0] * (N - 20) + [None] * 20
    f = pl.DataFrame({**_cells(N), "DLT_PAYLOAD_PKT_DN": pay, "DLT_RETRANS_PKT_DN": ret},
                     schema_overrides={"DLT_PAYLOAD_PKT_DN": pl.Int64, "DLT_RETRANS_PKT_DN": pl.Int64})
    g = R.apply_uplane("transport", f, TS, hour=12)
    hit = g.filter(pl.col("DLT_RETRANS_PKT_DN") > 0)
    assert 0.001 < hit.height / N < 0.004
    assert hit["DLT_RETRANS_PKT_DN"].max() <= 8
    assert g["DLT_RETRANS_PKT_DN"].null_count() >= 10   # 모름은 모름으로(뽑힌 줄만 바뀐다)


def test_same_frame_gives_the_same_result(on):
    f = pl.DataFrame({**_cells(5000), "REPLY_CODE": [0] * 5000, "ANSWER_COUNT": [1] * 5000, "QUERY_RETRY_COUNT": [0] * 5000})
    assert R.apply_uplane("dns", f, TS, hour=12).equals(R.apply_uplane("dns", f, TS, hour=12))


def test_hour_comes_from_the_generator_clock(on):
    seen = []
    R.CLOCK["fn"] = lambda ts: (seen.append(ts), ts)[1]
    f = pl.DataFrame({**_cells(10), "REPLY_CODE": [0] * 10, "ANSWER_COUNT": [1] * 10, "QUERY_RETRY_COUNT": [0] * 10})
    R.apply_uplane("dns", f, TS)
    assert seen == [TS]


# ── 이어 붙인 자리 ─────────────────────────────────────────────────────────────────────────

def test_hooks_are_wired_where_the_module_says():
    src = {n: (ROOT / f"src/datagen/{n}.py").read_text() for n in ("pemdb1", "session", "generator", "scenarios", "cli")}
    assert "realism.apply_uplane(series, f, ts) for f in parts" in src["pemdb1"]          # 복제 뒤 최종 조각
    assert "realism.shape_plan(traffic, plain" in src["session"]
    i = src["session"].index("realism.shape_plan(traffic, plain")
    assert i < src["session"].index("cap_us = span * 60e6") < src["session"].index("plan_mutate(call.cell, pl)")
    assert "realism.http_latency(self.rng" in src["generator"]
    assert "realism.server_error_latency(rng" in src["scenarios"]
    assert 'realism.configure(pem.get("realism_1214", True))' in src["cli"]
    assert "self.gen.app_book_at(minute)" in src["pemdb1"]
