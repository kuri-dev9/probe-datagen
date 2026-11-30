"""자연재해 시나리오(27번 · `natural_disaster`) — 호 폭주 + 기지국 장애 (2026-11-04 사용자 결정).

국면(장애 시작 분 기준 · 초기값): 0~13분 폭주(2분에 걸쳐 정점 6배) · 3분 지역 eNB 40% 정지 · eNB 마다 8~18분 따로 복구 · 18분 정상화.
상위 장비(SGW·PGW·MME)는 묶지 않는다.

**2026-11-26 사용자 결정으로 바뀌었다 — eNB 가 죽으면 붙어 있던 연결은 끊긴다**(전부는 아니더라도). 옆 셀이 닿는
사람만 몇 초 뒤 옆 셀에서 **새로 접속해 새 세션**을 열고, 닿지 않으면 복구까지 연결이 없다(음영). 정지 eNB 의 다운 분은
C-Plane 절단 기록도 없어(무호) 끊김은 U-Plane 의 비정상 종료(FIN·RST 없음)와 옆 셀의 새 접속으로 보인다.

**DB 를 쓰지 않는다** — `test_node_down.py` 와 같은 하니스(합성 셀 마스터를 `PemdbGen` 에 끼운다).
옛 `earthquake`(배치 `J-SC-27`)는 `test_scenarios_quake.py` 가 그대로 지킨다.
"""

from __future__ import annotations

import collections
import math
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from datagen import faults
from datagen import pemdb1 as P
from datagen import scenarios as S
from datagen import session as SE
from datagen.cells import Cell

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 4, 20, 0)
START = 5                                       # 장애 시작 분(정각 — 다운 시각은 START + 3 분의 시작)


# --------------------------------------------------------------------------
# 합성 셀 · 시나리오
# --------------------------------------------------------------------------


def _cell(enb: str, n: int, lat: float, lon: float) -> Cell:
    return Cell(
        cell_key=f"{enb}-{n}", enb_id=enb, cell_id=n, enb_seq=0, c_uid="",
        tac=100, plmn="44010", vlan_id="", latitude=lat, longitude=lon,
        adm_sido_cd="11", adm_sido_nm="", adm_sgg_cd="11200", adm_sgg_nm="",
        adm_emd_cd="11200011", adm_emd_nm="", geo_status="MAPPED",
        rat="EUTRAN", mme_id="0001", sgw_id="0037", pgw_id="0037",
        ims_pgw_id="0037", traffic_weight=1.0, display_name="")


def _master() -> list[Cell]:
    """eNB 60개 × 3셀, 격자 배치(조금씩 벌린다) — 국소 25셀 · 넓은 지역 80셀이 모두 잡힌다."""
    out = []
    for e in range(60):
        lat = 35.60 + (e // 10) * 0.012
        lon = 139.60 + (e % 10) * 0.012
        out += [_cell(f"{600000 + e}", n, lat + n * 0.0015, lon + n * 0.0015) for n in range(3)]
    return out


def _row(kind="natural_disaster", start=START, dur=25, target=None, sec=0):
    return {"fault_id": 27, "kind": kind, "target": target, "start_ts": T0 + timedelta(minutes=start, seconds=sec),
            "duration_min": dur, "intensity": 1.0}


def _quake_down(monkeypatch, cells):
    """27번 하니스가 정지 eNB 를 갖게 한다 — 11-14 부터 정지는 진도 4.5 이상 eNB 에서만 생기고, 지반 표가 없으면 0곳이다
    (거리만으로는 도쿄 진도가 3.9 를 못 넘는다). 정지 이후의 동작(호 이동 · 세션 유지 · 재접속)을 시험하려고
    **시험용 지반 표**(모든 eNB ARV 3.0) · 확률 100% · 최대 6셀(2 eNB) · 규모 6.2 로 고정한다. 값 자체는 시험용이다."""
    import tempfile
    path = Path(tempfile.mkdtemp()) / "arv.csv"
    path.write_text("enb_id,arv\n" + "".join(f"{e},3.0\n" for e in sorted({c.enb_id for c in cells})), encoding="utf-8")
    monkeypatch.setattr(S.FAULT, "quake_arv_path", str(path))
    monkeypatch.setattr(S.FAULT, "quake_down_pct", 100.0)
    monkeypatch.setattr(S.FAULT, "quake_down_max_cells", 6)
    monkeypatch.setattr(S.FAULT, "quake_magnitude", (6.2, 6.2))


@pytest.fixture
def make(monkeypatch):
    def build(rate: int = 1500):
        for f in ("pemdb1/_distributions.json", "profile.json"):
            if not (ROOT / "data" / f).exists():
                pytest.fail(f"data/{f} 가 없다")
        monkeypatch.setattr(P, "load_cells", lambda *a, **k: _master())
        monkeypatch.setattr(P, "load_apps", lambda conn: None)
        g = P.PemdbGen(None, ROOT / "data", rates={"lte_call": rate, "transport": rate}, seed=11, subscriber_pool=2500)
        g.anchor = T0
        _quake_down(monkeypatch, _master())      # 생성기가 설정을 읽은 **뒤**에 덮는다(읽기 전에 덮으면 yaml 값으로 돌아간다)
        return g
    return build


def _run(g, minutes: int, rows: list[dict]):
    scs, bad = g.set_fault_rows(rows)
    assert scs and not bad, f"장애가 해석되지 않았다: {bad}"
    out = []
    for m in range(minutes):
        ts = T0 + timedelta(minutes=m)
        out.append((g.records(m, ts), g.uplane_records(m, ts)))
    return out, scs[0]


def _col(g, series, name):
    return g.gen.index[series][name]


def _area_calls(g, rows, sc):
    i = _col(g, "lte_call", "First_eNB_ID")
    enbs = {k.rsplit("-", 1)[0] for k in sc.target.cell_keys}
    return [r for r in rows if r[i] in enbs]


# --------------------------------------------------------------------------
# 1. 국면 — 폭주 배율 · 정지 집합 · 다운 시각 (단위)
# --------------------------------------------------------------------------


def _unit_sc(n_enbs=10, **kw):
    cells = _master()[: n_enbs * 3]
    spec = dict(S.KIND_SPECS["natural_disaster"])
    spec.update(kind="natural_disaster", target=S.Target(cell_keys={c.cell_key for c in cells}, **kw))
    sc = S.Scenario(id="T-27", start_minute=START, duration=25, **spec)
    sc.__dict__["_pool"] = cells
    return sc, cells


def test_surge_ramps_over_two_minutes_holds_the_peak_and_ends_at_thirteen():
    sc, _ = _unit_sc()
    mult = [S.disaster_surge_mult(sc, START + e) for e in range(-2, 16)]
    by = {e: S.disaster_surge_mult(sc, START + e) for e in range(-2, 16)}
    assert by[-2] == by[-1] == 1.0, "시작 전은 평소다"
    assert 1.0 < by[0] < by[1], "0~2분에 걸쳐 오른다"
    assert by[1] == pytest.approx(S.DISASTER_SURGE_PEAK) == by[2] == by[12], "2~13분은 정점이다"
    assert by[13] == by[14] == by[15] == 1.0, "13분부터 배율 1 이다"
    # 정점 40배 — 동일본 대지진 실측(발신 약 50배 · 착신 약 20배) 기준의 **초기값**(11-05 · 결정 대기)
    assert S.DISASTER_SURGE_PEAK == 40.0 and (S.DISASTER_SURGE_RAMP, S.DISASTER_SURGE_END) == (2, 13)
    assert by[0] == pytest.approx(20.5), "0분째는 정점과 평소의 중간(약 20.5배)이다"
    assert max(mult) <= S.DISASTER_SURGE_PEAK + 1e-9


def test_surge_scales_with_intensity_and_other_kinds_are_untouched():
    sc, _ = _unit_sc()
    half = S.Scenario(id="T", start_minute=START, duration=25, **{**dict(S.KIND_SPECS["natural_disaster"]),
                      "kind": "natural_disaster", "target": sc.target, "peak": 0.5})
    assert S.disaster_surge_mult(half, START + 5) == pytest.approx(1.0 + (S.DISASTER_SURGE_PEAK - 1.0) * 0.5)
    eq = S.Scenario(id="E", start_minute=START, duration=25, **{**dict(S.KIND_SPECS["earthquake"]),
                    "kind": "earthquake", "target": sc.target})
    assert S.disaster_surge_mult(eq, START + 5) == 1.0 and not S.disaster_dead_enbs(eq, START + 5)


def test_down_phase_is_three_to_eighteen_minutes_with_a_fixed_set_of_forty_percent_that_only_shrinks():
    """정지 집합은 3분에 고정되고(40%), eNB 마다 8~18분 사이 따로 복구돼 줄어들기만 한다(2026-11-16)"""
    sc, cells = _unit_sc(n_enbs=10)
    n = len({c.enb_id for c in cells})
    sets = {e: S.disaster_dead_enbs(sc, START + e) for e in range(-1, 26)}
    for e in (-1, 0, 1, 2):
        assert not sets[e], f"{e}분: 다운 전인데 정지 eNB 가 있다"
    for e in (18, 19, 25):
        assert not sets[e], f"{e}분: 정상화 뒤인데 정지 eNB 가 남았다"
    first = sets[3]
    assert len(first) == math.ceil(0.4 * n)
    for e in range(3, 8):
        assert sets[e] == first, f"{e}분: 복구 구간 전인데 정지 집합이 흔들렸다"
    for e in range(4, 18):
        assert sets[e] <= sets[e - 1], f"{e}분: 꺼졌던 eNB 가 다시 꺼졌다"
    up = S.disaster_up_min(sc)
    assert set(up) == first and all(S.DISASTER_UP_FROM <= u <= S.DISASTER_UP_TO for u in up.values())
    assert max(up.values()) == S.DISASTER_UP_TO == 18, "가장 늦은 eNB 는 마지막 분에 복구된다"
    assert sets[17] and sets[S.DISASTER_UP_TO - 0] == set()
    assert (S.DISASTER_DOWN_AT, S.DISASTER_DOWN_END) == (3, 18) and S.DISASTER_DOWN_RATIO == pytest.approx(0.4)


def test_recovery_minutes_are_deterministic_per_fault_id():
    sc, _ = _unit_sc(n_enbs=10)
    a = dict(S.disaster_up_min(sc))
    sc.__dict__.pop("_dis_up")
    assert S.disaster_up_min(sc) == a, "같은 장애 ID 는 같은 복구 분이다(틱·재시작마다)"
    other, _ = _unit_sc(n_enbs=10)
    other.id = "T-28"
    assert S.disaster_up_min(other) != a


def test_down_time_is_the_start_of_the_down_minute():
    sc, _ = _unit_sc()
    assert S.disaster_down_at(sc) is None, "시작 시각을 모르면 None"
    for sec in (0, 18, 59):
        sc.start_ts = (T0 + timedelta(minutes=START, seconds=sec)).timestamp()
        assert S.disaster_down_at(sc) == (T0 + timedelta(minutes=START + 3)).timestamp(), sec


def test_local_takes_the_enbs_nearest_the_center_and_wide_scatters_them():
    from datagen.geo_lite import haversine_km
    local, cells = _unit_sc(n_enbs=40, outage_mode="local")
    wide, _ = _unit_sc(n_enbs=40, outage_mode="wide")
    pos = {}
    for c in cells:
        pos.setdefault(c.enb_id, (c.latitude, c.longitude))
    # 중심은 제품과 같이 **전 셀 평균**이다(eNB 첫 셀 평균과 0.2km 쯤 다르다)
    la = sum(c.latitude for c in cells) / len(cells)
    lo = sum(c.longitude for c in cells) / len(cells)
    dist = {e: haversine_km(la, lo, *p) for e, p in pos.items()}
    dl = S.disaster_dead_enbs(local, START + 5)
    dw = S.disaster_dead_enbs(wide, START + 5)
    assert len(dl) == len(dw) == math.ceil(0.4 * 40)
    assert max(dist[e] for e in dl) <= min(dist[e] for e in set(pos) - dl) + 1e-9, "local 은 중심에 가까운 eNB 부터다"
    assert dw != dl
    assert max(dist[e] for e in dw) > max(dist[e] for e in dl), "wide 는 중심 밖까지 흩어진다"


# --------------------------------------------------------------------------
# 2. 대상 문자열 — LOCAL · WIDE · 빈 값 · BOX · 길이 하한
# --------------------------------------------------------------------------


def _build(target, dur=25):
    import random
    return faults.build({"fault_id": 27, "kind": "natural_disaster", "target": target,
                         "start_ts": T0 + timedelta(minutes=START, seconds=18), "duration_min": dur,
                         "intensity": 1.0}, _master(), T0, random.Random(5), seed=11)


def test_empty_target_is_a_local_area_of_about_twenty_five_cells():
    sc = _build(None)
    assert sc is not None and (sc.target.outage_mode or "local") == "local"
    dead = set(sc.as_truth()["down_cells"])
    assert 25 <= len(sc.target.cell_keys) <= 25 + len(dead), len(sc.target.cell_keys)   # 진앙 가까운 25셀 + 꺼진 eNB 의 셀(11-14 · 폭주는 진앙 둘레)
    assert dead <= sc.target.cell_keys and len(sc.target.cell_keys - dead) <= 25       # 꺼진 eNB 는 통째로 들어간다(eNB 단위는 정지 몫)


def test_local_and_wide_words_pick_the_mode_and_the_area_size():
    loc, wide = _build("LOCAL"), _build("WIDE")
    assert loc.target.outage_mode == "local" and wide.target.outage_mode == "wide"
    assert len(wide.target.cell_keys) > 2 * len(loc.target.cell_keys)
    assert 80 <= len(wide.target.cell_keys) <= 80 + 3 * 3


def test_wide_with_a_box_keeps_the_mode_and_uses_the_box():
    box = "WIDE:BOX:35.60,139.60,35.66,139.66"
    sc = _build(box)
    assert sc is not None and sc.target.outage_mode == "wide"
    assert sc.target.cell_keys
    # 2026-11-14 — 상자는 **가까운 진원역**만 정한다(진앙은 실제 진원역에서 난다 · 도쿄 한가운데가 아니다).
    # 폭주 지역은 진도가 높은 25셀 + 꺼진 eNB 의 셀이다
    q = sc.as_truth()["quake"]
    inside = [c for c in _master() if 35.60 <= c.latitude <= 35.66 and 139.60 <= c.longitude <= 139.66]
    la = sum(c.latitude for c in inside) / len(inside)
    lo = sum(c.longitude for c in inside) / len(inside)
    assert q["region"] == S.quake_region(la, lo)[0] == q["hypo_name"]
    dead = set(sc.as_truth()["down_cells"])
    assert len(sc.target.cell_keys - dead) <= S.DISASTER_AREA_CELLS["wide"]


@pytest.mark.parametrize("dur", [10, 1, 23])
def test_short_durations_are_stretched_to_the_full_twenty_three_minutes(dur):
    sc = _build("LOCAL", dur=dur)
    assert sc.duration >= S.DISASTER_DOWN_END, sc.duration


def test_start_ts_is_carried_to_the_scenario_with_second_precision():
    sc = _build("LOCAL")
    assert sc.start_ts == pytest.approx((T0 + timedelta(minutes=START, seconds=18)).timestamp())
    assert sc.start_minute == START


# --------------------------------------------------------------------------
# 3. 호 폭주 — 양 · 구성 · 규모 무관
# --------------------------------------------------------------------------


def _disaster_run(g, minutes=30, target="LOCAL"):
    return _run(g, minutes, [_row(target=target)])


def _baseline_area_mean(g, runs, sc, lo=0, hi=START):
    return sum(len(_area_calls(g, runs[m][0], sc)) for m in range(lo, hi)) / (hi - lo)


def test_dense_harness_surge_is_big_and_the_national_cap_holds(make):
    """셀당 평소 호가 하한보다 많은 **조밀한** 하니스 — 정점 40배는 전국 상한(더하는 호 ≤ 전국 평소의 2배)에
    먼저 걸린다. 그래서 여기서는 **상한이 걸리고 지켜지는지**와 **추가 호가 지역에만 가는지**를 잰다.
    지역 배율("10배")은 지역 크기(분모)에 따라 바뀌는 값이라 이 하니스에서는 재지 않는다 — 11-14 폭주 지역이
    진앙 25셀 + 꺼진 셀(44셀)이 되자 추가 호는 상한으로 고정인데 분모만 커져 12배 → 8.9배가 됐다(제품 결함 아님 ·
    꺼질 셀도 +1·+2분엔 호를 정상으로 내고, 꺼진 뒤 호는 `relocate` 가 옮긴다). 40배 자체는 아래 희소 하니스가 본다."""
    g = make()
    runs, sc = _disaster_run(g)
    base = _baseline_area_mean(g, runs, sc)
    assert base > 30, "지역 평소 호가 너무 적어 배율을 못 잰다"
    total_base = sum(len(runs[m][0]) for m in range(START)) / START
    for m in range(START, START + 13):
        assert len(runs[m][0]) <= 3.0 * total_base * 1.1, f"{m}분: 전국 호가 평소의 3배를 넘었다"
    # 아래 0.9 · 0.95 는 기준값이 아니라 **시험 쪽 여유**다 — 분당 호 수가 포아송으로 흔들리는 폭을 받아 준다
    from datagen import pemdb1
    for m in (START + 1, START + 2):                       # 정점이지만 다운 전(0~3분)
        extra_nat = len(runs[m][0]) - total_base
        extra_area = len(_area_calls(g, runs[m][0], sc)) - base
        assert extra_nat >= 0.9 * pemdb1.PemdbGen.SURGE_CAP * total_base, \
            f"{m}분: 전국 추가 호 {extra_nat:.0f} — 상한({pemdb1.PemdbGen.SURGE_CAP}배)을 다 쓰지 못했다(폭주가 작다)"
        assert extra_area >= 0.95 * extra_nat, f"{m}분: 추가 호 {extra_nat:.0f} 중 지역에는 {extra_area:.0f}만 갔다"
    assert len(runs[START + 14][0]) < 1.5 * total_base, "13분 뒤에는 폭주가 가라앉아야 한다"


def test_surge_ratio_is_the_same_at_a_larger_generation_volume(make):
    ratios = []
    for rate in (1500, 4500):
        g = make(rate)
        runs, sc = _disaster_run(g, minutes=START + 4)
        base = _baseline_area_mean(g, runs, sc)
        ratios.append(len(_area_calls(g, runs[START + 2][0], sc)) / base)
    assert abs(ratios[0] - ratios[1]) / ratios[0] < 0.25, ratios


def test_surge_adds_more_voice_than_data_and_more_mo_than_mt_without_touching_the_normal_mix(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 4)
    i = _col(g, "lte_call", "call_type")
    base = collections.Counter(r[i] for m in range(START) for r in _area_calls(g, runs[m][0], sc))
    base = {k: v / START for k, v in base.items()}
    during = collections.Counter(r[i] for m in (START + 1, START + 2) for r in _area_calls(g, runs[m][0], sc))
    extra = {k: during.get(k, 0) / 2 - base.get(k, 0) for k in ("3", "4", "7", "8")}
    assert extra["7"] + extra["8"] > extra["3"] + extra["4"], extra
    assert 1.8 <= (extra["3"] + extra["7"]) / max(1.0, extra["4"] + extra["8"]) <= 3.6, extra
    # 지역 밖 호의 구성은 그대로다(폭주는 경보 지역에만)
    enbs = {k.rsplit("-", 1)[0] for k in sc.target.cell_keys}
    fi = _col(g, "lte_call", "First_eNB_ID")
    out = [r for r in runs[START + 2][0] if r[fi] not in enbs]
    assert sum(1 for r in out if r[i] in ("7", "8")) < 0.02 * len(out)


def test_before_the_start_nothing_is_added(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 1)
    base = _baseline_area_mean(g, runs, sc, 0, START - 1)
    assert len(_area_calls(g, runs[START - 1][0], sc)) < 1.5 * base


# --------------------------------------------------------------------------
# 4. 정지 — 호 0건 · 이웃에 나타남 · 복귀
# --------------------------------------------------------------------------


def test_dead_enbs_have_no_calls_while_down_and_come_back_at_their_own_minute(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 21)
    fi = _col(g, "lte_call", "First_eNB_ID")
    li = _col(g, "lte_call", "Last_eNB_ID")
    up = S.disaster_up_min(sc)
    dead = set(up)
    assert dead
    before = sum(1 for m in range(START) for r in runs[m][0] if r[fi] in dead)
    assert before > 0, "정지할 eNB 에 평소 호가 있어야 한다"
    for m in range(START + 3, START + S.DISASTER_UP_TO):
        gone = {e for e in dead if m - START < up[e]}
        rows = runs[m][0]
        assert not [r for r in rows if r[fi] in gone or r[li] in gone], f"{m}분: 정지 eNB 의 호가 남았다"
    assert sum(1 for m in range(START + S.DISASTER_UP_TO + 1, START + 21) for r in runs[m][0] if r[fi] in dead) > 0, "18분 뒤 복귀하지 않았다"
    

def test_calls_of_dead_cells_move_to_live_neighbours_instead_of_vanishing(make):
    """다운만 남은 국면(13~23분)에도 지역 호 총량이 평소 근처다 — 정지 셀의 호가 이웃 셀로 옮겨 간다."""
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 22)
    base = _baseline_area_mean(g, runs, sc)
    during = [len(_area_calls(g, runs[m][0], sc)) for m in range(START + 15, START + 21)]
    mean = sum(during) / len(during)
    assert 0.8 * base <= mean <= 1.8 * base, (base, mean)


def test_no_uplane_session_runs_on_a_dead_enb_after_the_reconnect_window(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 12)
    dead = S.disaster_dead_enbs(sc, START + 5)
    t = g.gen.index["transport"]
    for m in range(START + 4, START + 12):                 # 재연결 지연(≤30초)이 지난 뒤
        rows = [r for r in runs[m][1].get("transport", []) if r[t["eNB_ID"]] in dead]
        assert not rows, f"{m}분: 정지 eNB 의 U-Plane 레코드 {len(rows)}건"


# --------------------------------------------------------------------------
# 5. 세션 — 정지 eNB 의 연결은 끊기고, 옆 셀이 닿는 사람은 새 세션으로 다시 접속한다(2026-11-26)
# --------------------------------------------------------------------------


def _cut_log(g):
    log = []
    orig = g._enb_down_cut

    def wrapped(s, *a, **k):
        log.append(s.sid)
        return orig(s, *a, **k)

    g._enb_down_cut = wrapped
    return log


def _reconnect_log(g):
    log = []
    orig = g._reconnect_rec

    def wrapped(out, ts, slot_start, imsi, *a, **k):
        before = len(out)
        orig(out, ts, slot_start, imsi, *a, **k)
        if len(out) > before:
            log.append((round((ts - T0).total_seconds() / 60), imsi, out[-1]))

    g._reconnect_rec = wrapped
    return log


def test_sessions_on_a_dead_enb_are_cut_and_some_reconnect_as_new_sessions_on_a_live_cell(make):
    g = make()
    cuts = _cut_log(g)
    g.anchor = T0
    scs, bad = g.set_fault_rows([_row()])
    assert scs and not bad
    sc = scs[0]
    dead = S.disaster_dead_enbs(sc, START + 4)
    for m in range(START + 3):                              # 다운 직전 분까지
        g.records(m, T0 + timedelta(minutes=m))
        g.uplane_records(m, T0 + timedelta(minutes=m))
    victims = [s for s in g.sessions.active if str(s.cell.enb_id) in dead]
    assert len(victims) > 5, "정지 eNB 에 열린 세션이 거의 없다"
    ids = {s.sid for s in victims}
    users = {s.user[0] for s in victims}
    seen_cut = {}                                           # 끊긴 세션 — 다운 분에 cut_t 가 서는 것을 잡는다
    orig = g.sessions.cut
    g.sessions.cut = lambda s, t: (seen_cut.setdefault(s.sid, t), orig(s, t))[1]
    for m in (START + 3, START + 4):                        # 다운 분 · 재연결이 나가는 다음 분
        g.records(m, T0 + timedelta(minutes=m))
        g.uplane_records(m, T0 + timedelta(minutes=m))
    assert set(cuts) & ids, "정지 처리(`_enb_down_cut`)가 열린 세션에 걸리지 않았다"
    cut_ids = set(seen_cut) & ids
    assert cut_ids, "정지 eNB 의 열린 세션이 끊기지 않았다"
    down_start = (T0 + timedelta(minutes=START + 3)).timestamp()
    assert all(down_start - 1e-6 <= seen_cut[sid] < down_start + 60 for sid in cut_ids), "다운 분 안에 끊어야 한다"
    now = {s.sid: s for s in g.sessions.active}
    assert not (cut_ids & set(now)), "끊긴 세션이 다음 분에도 이어진다 — 끊으면 이어지지 않아야 한다"
    for s in now.values():
        assert str(s.cell.enb_id) not in dead, "정지 eNB 에 세션이 남았거나 새로 열렸다"
    reborn = [s for s in now.values() if s.user[0] in users and s.sid not in ids]
    assert reborn, "옆 셀에서 새로 접속한 세션이 하나도 없다"
    assert len(reborn) < len(cut_ids) + len(users), "전부 다시 붙을 필요는 없다(음영이 남는다)"


def test_the_cut_session_does_not_continue_but_the_subscriber_reappears_under_a_live_enb(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 8)
    dead = S.disaster_dead_enbs(sc, START + 5)
    t = g.gen.index["transport"]
    key = lambda r: (r[t["IMSI"]], r[t["Traffic_Total_Uplink_FirstTime"]])
    victims = {key(r) for r in runs[START + 2][1].get("transport", []) if r[t["eNB_ID"]] in dead}
    assert victims
    users = {k[0] for k in victims}
    later = [r for m in range(START + 4, START + 8) for r in runs[m][1].get("transport", [])]
    assert not [r for r in later if key(r) in victims], "끊긴 세션이 같은 세션으로 이어졌다 — 새 세션이어야 한다"
    back = [r for r in later if r[t["IMSI"]] in users]
    assert back, "정지 eNB 에서 끊긴 사람이 옆 셀에서 다시 연결되지 않았다"
    assert all(r[t["eNB_ID"]] not in dead for r in back)


def test_reconnect_service_request_is_one_successful_mo_call_per_subscriber(make):
    g = make()
    log = _reconnect_log(g)
    runs, sc = _disaster_run(g, minutes=START + 8)
    assert log, "재연결 Service Request 가 하나도 없다"
    i = g.gen.index["lte_call"]
    assert {m for m, _, _ in log} <= {START + 4}, "다운 분 다음 분에 남는다"
    dead = S.disaster_dead_enbs(sc, START + 5)
    for _m, _imsi, vals in log:
        assert vals[i["call_type"]] == "3" and vals[i["success_flag"]] in ("1", "True") and vals[i["drop_flag"]] in ("0", "False", "")
        assert vals[i["First_eNB_ID"]] not in dead, "재연결은 살아 있는 셀에서 난다"


def test_reconnect_service_request_is_one_per_subscriber(make):
    g = make()
    log = _reconnect_log(g)
    _disaster_run(g, minutes=START + 8)
    seen = collections.Counter((m, imsi) for m, imsi, _ in log)
    assert seen and max(seen.values()) == 1, f"같은 분 같은 가입자의 재연결 최대 {max(seen.values())}건"


def test_reconnect_ends_after_the_reconnect_time_and_inside_its_own_minute(make):
    g = make()
    log = _reconnect_log(g)
    _disaster_run(g, minutes=START + 6)
    i = g.gen.index["lte_call"]
    slot = (T0 + timedelta(minutes=START + 4)).timestamp()
    down_at = (T0 + timedelta(minutes=START + 3)).timestamp()
    assert log
    for _m, _imsi, vals in log:
        end = float(vals[i["call_end_time"]])
        assert down_at <= end, "재연결이 다운 시각보다 앞선다"
        assert slot - 1e-6 <= end < slot + 60 + 1e-6, f"재연결 끝 시각이 그 분 밖이다 ({end - slot:.1f}초)"


def test_no_handover_into_a_dead_enb_while_down(make):
    g = make()
    runs, sc = _disaster_run(g, minutes=START + 14)
    up = S.disaster_up_min(sc)
    li = _col(g, "lte_call", "Last_eNB_ID")
    for m in range(START + 3, START + 14):
        gone = {e for e, u in up.items() if m - START < u}      # 자기 복구 분 전까지만 정지
        assert not [r for r in runs[m][0] if r[li] in gone], f"{m}분: 정지 eNB 로 끝나는 호"


# --------------------------------------------------------------------------
# 6. SC-17 enb_s1_outage — 같은 정지 경로(붙어 있던 연결은 끊기고, C-Plane 절단 기록은 없다 · 무호)
# --------------------------------------------------------------------------


def _outage_row(enb="600025", start=START, dur=10):
    return _row(kind="enb_s1_outage", start=start, dur=dur, target=f"ENB:{enb}")


def test_enb_outage_cuts_the_sessions_and_leaves_none_on_the_dead_enb_with_no_new_calls(make):
    g = make()
    scs, bad = g.set_fault_rows([_outage_row()])
    assert scs and not bad
    sc = scs[0]
    enb = "600025"
    gate = next(m for m in range(sc.start_minute, sc.start_minute + sc.duration) if sc.intensity(m) >= S.OUTAGE_GATE)
    for m in range(gate):
        g.records(m, T0 + timedelta(minutes=m))
        g.uplane_records(m, T0 + timedelta(minutes=m))
    victims = [s for s in g.sessions.active if str(s.cell.enb_id) == enb]
    assert len(victims) > 3, "대상 eNB 에 열린 세션이 거의 없다"
    ids = {s.sid for s in victims}
    ci = _col(g, "lte_call", "First_eNB_ID")
    for m in range(gate, gate + 3):
        rows = g.records(m, T0 + timedelta(minutes=m))
        g.uplane_records(m, T0 + timedelta(minutes=m))
        assert not [r for r in rows if r[ci] == enb], f"{m}분: 다운 eNB 의 새 호가 남았다(무호여야 한다)"
    now = list(g.sessions.active)
    assert not [s for s in now if s.sid in ids], "끊겼어야 할 세션이 단절 뒤에도 이어진다"
    assert not [s for s in now if str(s.cell.enb_id) == enb], "다운 eNB 에 세션이 남았거나 새로 열렸다"


def test_enb_outage_emits_no_cplane_release_records_for_the_cut_sessions(make):
    g = make()
    runs, sc = _run(g, START + 10, [_outage_row()])
    i = g.gen.index["lte_call"]
    gate = next(m for m in range(sc.start_minute, sc.start_minute + sc.duration) if sc.intensity(m) >= S.OUTAGE_GATE)
    cuts = [r for m in range(gate, gate + 3) for r in runs[m][0]
            if r[i["drop_flag"]] in ("1", "True") and r[i["First_eNB_ID"]] == "600025"]
    assert not cuts, "eNB 다운은 C-Plane 절단 레코드를 내지 않는다(MME 의 로컬 해제 · 프로브에 남지 않는다)"


# --------------------------------------------------------------------------
# 7. 옛 earthquake — 그대로 읽힌다
# --------------------------------------------------------------------------


def test_the_old_earthquake_kind_is_still_a_separate_spec_with_its_own_behavior():
    assert "earthquake" in S.KIND_SPECS and "natural_disaster" in S.KIND_SPECS
    assert S.KIND_SPECS["earthquake"]["title"] != S.KIND_SPECS["natural_disaster"]["title"]
    t = S.KIND_SPECS["natural_disaster"]["title"]          # 2026-11-14 개명 — "지진 — 통화 폭주 + 기지국 정지 + 문자 실패"
    assert "지진" in t and "기지국 정지" in t
    sc, _ = _unit_sc()
    eq = S.Scenario(id="E", start_minute=START, duration=25, **{**dict(S.KIND_SPECS["earthquake"]),
                    "kind": "earthquake", "target": sc.target})
    assert S.disaster_surge_mult(eq, START + 2) == 1.0                    # 옛 지진은 폭주가 없다


# --------------------------------------------------------------------------
# 8. 재연결은 가입자 단위 (맥스 11-05 · 11-26 `_enb_down_cut`) — 단말 하나는 Service Request 한 번으로 다시 붙는다
# --------------------------------------------------------------------------


def _cut_calls(g):
    """`_enb_down_cut` 이 끝난 직후 (가입자, 세션, 끊은 시각, 이번 호출이 `later` 에 더한 재연결 건수)를 모은다."""
    rows = []
    orig = g._enb_down_cut

    def wrapped(s, minute, slot_start, down, hit, relocate, later, seen):
        n = len(later)
        orig(s, minute, slot_start, down, hit, relocate, later, seen)
        rows.append((s.user[0], s.sid, s.cut_t, len(later) - n))

    g._enb_down_cut = wrapped
    return rows


def test_all_sessions_of_one_subscriber_are_cut_together_and_reconnect_only_once(make):
    g = make(4500)
    rows = _cut_calls(g)
    _disaster_run(g, minutes=START + 6)
    by = collections.defaultdict(list)
    for imsi, sid, cut, added in rows:
        by[imsi].append((sid, cut, added))
    multi = {k: v for k, v in by.items() if len(v) >= 2}
    assert multi, "세션이 둘 이상인 가입자가 없다 — 시나리오 규모를 키워야 한다"
    for imsi, v in multi.items():
        cuts = {round(c, 3) for _sid, c, _a in v}
        assert len(cuts) == 1, f"{imsi}: 세션마다 끊긴 시각이 다르다 {sorted(cuts)}"
        assert sum(a for _s, _c, a in v) <= 1, f"{imsi}: 재연결이 한 번보다 많다"


def test_a_cut_enb_session_reconnects_once_through_the_neighbour_and_stays_dark_without_one(make):
    g = make()
    g.anchor = T0
    for m in range(4):
        g.records(m, T0 + timedelta(minutes=m))
        g.uplane_records(m, T0 + timedelta(minutes=m))
    s = next(x for x in g.sessions.active if x.span >= 3)
    enb = str(s.cell.enb_id)
    slot = (T0 + timedelta(minutes=4)).timestamp()
    down = {"SGW": {}, "PGW": {}, "ENB": {enb: 4}, "AT": {("ENB", enb): slot + 10}}
    hit = ("ENB", enb, 4)
    neighbour = next(c for c in _master() if str(c.enb_id) != enb)
    later, seen = [], set()
    g._enb_down_cut(s, 4, slot, down, hit, lambda cell: neighbour, later, seen)
    assert s.cut_t == pytest.approx(slot + 10), "다운 시각에 끊어야 한다"
    assert len(later) == 1 and later[0][5] == "reconnect" and later[0][1] is neighbour and later[0][3] == 5
    lo, hi = S.DISASTER_RECONNECT_S
    assert slot + 10 + lo <= later[0][4] <= slot + 10 + hi, "몇 초 뒤에 새로 접속한다"
    g._enb_down_cut(s, 4, slot, down, hit, lambda cell: neighbour, later, seen)      # 같은 가입자 — 다시 더하지 않는다
    assert len(later) == 1
    other, later2 = next(x for x in g.sessions.active if x is not s and x.user[0] != s.user[0] and not x.cut_t >= 0), []
    g._enb_down_cut(other, 4, slot, {**down, "AT": {("ENB", enb): slot + 20}}, hit, None, later2, set())
    assert other.cut_t == pytest.approx(slot + 20) and later2 == [], "옆 셀이 없으면 끊고 재연결 없이 음영이다"


# --------------------------------------------------------------------------
# 9. 정답지 — 자연재해 맥락 키 (`scenarios._disaster_truth` · `as_truth`)
# --------------------------------------------------------------------------


def _truth_sc(make, kind="natural_disaster", target=None):
    g = make()
    scs, bad = g.set_fault_rows([_row(kind=kind, target=target, sec=18)])
    assert scs and not bad
    return scs[0]


def test_disaster_truth_carries_the_context_phases_and_the_dead_enb_list(make):
    sc = _truth_sc(make)
    t = sc.as_truth()
    # 11-14 사용자 결정: "자연재해"를 지진으로 바꿨다(옛 코드 NATURAL_DISASTER_SUSPECTED 는 graphio 채점 별칭)
    assert t["truth_code"] == "EARTHQUAKE_IMPACT" and t["expect_kpi"] == "C-01"
    assert t["truth_category"] == "EXTERNAL", "재해는 망 밖 원인이다"
    assert t["expect_rules"] == ["R-46"] and not t.get("rule_pending")
    assert t["expect_alternatives"] == {"R-36": "RAN_NODE_DOWN"}, "무호만 본 노드 장애는 대안으로 남는다"
    assert t["outage_mode"] == "local"
    # 11-16 — CALL_SURGE 는 폭주 셀만이다(정지 둘레 셀은 대상이지만 호를 더하지 않아 `ring_cells` 에 따로 둔다)
    surge = sc.__dict__.get("_surge_keys") or sc.target.cell_keys
    assert t["context"] == [{"code": "CALL_SURGE", "from_min": 0, "to_min": 13, "cells": sorted(surge)}]
    assert sc.target.cell_keys == set(surge) | set(t["ring_cells"] or []) and not (set(surge) & set(t["ring_cells"] or []))
    assert t["phases"] == {"surge": [0, 13], "down": [3, S.DISASTER_UP_TO]}
    assert t["down_enbs"] == sorted(S.disaster_dead_enbs(sc, sc.start_minute + 5)), "정답지의 정지 eNB 가 실제 정지 집합과 다르다"
    assert t["down_at_ts"] == S.disaster_down_at(sc) == pytest.approx((T0 + timedelta(minutes=START + 3)).timestamp())


def test_disaster_truth_outage_mode_follows_the_target_word(make):
    assert _truth_sc(make, target="WIDE").as_truth()["outage_mode"] == "wide"
    assert _truth_sc(make, target="LOCAL").as_truth()["outage_mode"] == "local"


@pytest.mark.parametrize("kind", ["gw_node_down", "enb_s1_outage", "earthquake"])
def test_other_kinds_have_no_disaster_keys_in_their_truth(make, kind):
    sc = _truth_sc(make, kind=kind)
    t = sc.as_truth()
    for k in ("outage_mode", "context", "phases", "down_enbs", "down_at_ts"):
        assert k not in t, f"{kind}: 정답지에 자연재해 키 {k} 가 있다"
    assert t["scenario_id"]


def test_disaster_truth_is_written_by_the_live_truth_path(make, tmp_path):
    """실시간 주입의 정답지 파일(`cli._live_truth` → `pemdb1.write_truth`)에도 같은 키가 실린다 — 리오가 주입 뒤 바로 본다.
    다른 종류의 문항 옆에서도 자연재해 키는 그 문항에만 붙는다."""
    import json
    sc = _truth_sc(make)
    path = tmp_path / "truth.json"
    P.write_truth(path, T0, 40, [sc])
    row = json.loads(path.read_text(encoding="utf-8"))["scenarios"][0]
    assert row["context"][0]["code"] == "CALL_SURGE" and row["context"][0]["to_min"] == 13
    assert row["down_enbs"] == sc.as_truth()["down_enbs"] and row["phases"]["down"] == [3, S.DISASTER_UP_TO]
    assert row["truth_code"] == "EARTHQUAKE_IMPACT", "채점이 읽는 주원인 키는 지진 코드다(옛 코드는 graphio 별칭)"
    assert row["truth_category"] == "EXTERNAL" and row["expect_rules"] == ["R-46"]


# --------------------------------------------------------------------------
# 10. 실운영 밀도 — 셀당 평소 호가 1건 미만 (2026-11-05 · F-111 결함)
# --------------------------------------------------------------------------
#
# F-111 에서 폭주가 "평소 × 6" 이 아니라 **하한(셀당 8호 × 25셀 = 200) × 6 = 1,200 으로 고정**됐다 — 지역
# 평소가 셀당 0.6건이라 하한 채움이 기준을 통째로 덮었다. 위 조밀한 하니스(셀당 8건 이상)는 그것을 못 본다.
# 여기서는 셀 1,800개(eNB 600) · 분당 1,500건으로 **셀당 약 0.8건**을 만든다. 정점 40배는 초기값이다.

_SPARSE = {}


def _sparse_master() -> list[Cell]:
    out = []
    for e in range(600):
        lat = 35.20 + (e // 30) * 0.012
        lon = 139.20 + (e % 30) * 0.012
        out += [_cell(f"{600000 + e}", n, lat + n * 0.0015, lon + n * 0.0015) for n in range(3)]
    return out


def _sparse(monkeypatch, target="LOCAL", kind="natural_disaster", minutes=START + 27):
    """희소 하니스 실행 — 같은 인자는 한 번만 돈다(느리다)."""
    key = (target, kind, minutes)
    if key not in _SPARSE:
        for f in ("pemdb1/_distributions.json", "profile.json"):
            if not (ROOT / "data" / f).exists():
                pytest.fail(f"data/{f} 가 없다")
        monkeypatch.setattr(P, "load_cells", lambda *a, **k: _sparse_master())
        monkeypatch.setattr(P, "load_apps", lambda conn: None)
        g = P.PemdbGen(None, ROOT / "data", rates={"lte_call": 1500, "transport": 1500}, seed=11,
                       subscriber_pool=2500)
        g.anchor = T0
        _quake_down(monkeypatch, _sparse_master())
        runs, sc = _run(g, minutes, [_row(kind=kind, target=target)])
        _SPARSE[key] = (g, runs, sc)
    return _SPARSE[key]


def _series(g, runs, sc):
    return [len(_area_calls(g, runs[m][0], sc)) for m in range(len(runs))]


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs)


def test_sparse_harness_really_is_below_the_floor(monkeypatch):
    g, runs, sc = _sparse(monkeypatch)
    per_cell = _mean(_series(g, runs, sc)[:START]) / len(sc.target.cell_keys)
    assert per_cell < 1.5, f"셀당 평소 호 {per_cell:.2f} — 실운영 밀도(1건 미만)가 아니다"


def test_peak_is_about_forty_times_normal_not_floor_times_peak(monkeypatch):
    g, runs, sc = _sparse(monkeypatch)
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    peak = _mean(s[START + 1:START + 13])
    # 폭주 배율이 셀 진도를 따른다(2026-11-23 사용자 결정 2 · `quake_surge_weight` — 진도 3 약 4배 ~ 5 이상 40배).
    # 이 하니스의 셀 진도는 5 아래라 40배가 아니라 그 사이 값이다. 지켜야 하는 것은 「하한 × 정점 배율」 고정값이 아니라는 것 —
    # 평소의 10배 이상 40배 이하
    assert 10 <= peak / base <= 45, f"정점 지역 호가 평소의 {peak / base:.1f}배 (기대 10~40배 · 셀 진도 비례)"
    # 옛 결함(하한 × 6 = 고정 1,200)은 이 범위에도 들 수 있다 — 그것을 가르는 것은 "다운만" 국면 테스트다


def test_ramp_minute_zero_is_between_normal_and_peak(monkeypatch):
    g, runs, sc = _sparse(monkeypatch)
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    peak = _mean(s[START + 1:START + 13])
    assert base * 8 <= s[START] <= peak, f"0분째 {s[START]} (평소 {base:.0f} · 정점 {peak:.0f})"
    assert s[START] / base < 30, "0분째가 이미 정점 크기다 — 차오름이 없다"


def test_down_only_phase_is_back_to_normal_without_the_floor(monkeypatch):
    g, runs, sc = _sparse(monkeypatch)
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    down_only = _mean(s[START + 13:START + 23])
    assert down_only <= 2.0 * base, f"13~22분 지역 호 {down_only:.0f} 가 평소 {base:.0f} 의 2배를 넘는다 — 하한이 남았다"
    assert down_only < 8 * len(sc.target.cell_keys) / 2, "하한(셀당 8호) 수준이 남아 있다"
    after = _mean(s[START + 24:])
    assert after <= 2.0 * base, f"정상화 뒤 {after:.0f} (평소 {base:.0f})"


def test_dead_enbs_stay_at_zero_in_the_down_only_phase(monkeypatch):
    g, runs, sc = _sparse(monkeypatch)
    up = S.disaster_up_min(sc)
    assert up
    i = _col(g, "lte_call", "First_eNB_ID")
    for m in range(START + 4, START + S.DISASTER_UP_TO):
        gone = {e for e, u in up.items() if m - START < u}      # eNB 마다 자기 복구 분 전까지 0
        assert not [r for r in runs[m][0] if r[i] in gone], f"{m}분: 정지 eNB 의 호가 있다"


def test_surge_composition_on_the_area_is_voice_heavy_and_mo_heavy(monkeypatch):
    """정점 분에는 지역 호의 대부분이 더한 호라 지역 전체로 세어도 음성 약 60% · 발신:착신 약 2.5:1 근처다."""
    g, runs, sc = _sparse(monkeypatch)
    i = _col(g, "lte_call", "call_type")
    rows = [r for m in range(START + 2, START + 13) for r in _area_calls(g, runs[m][0], sc)]
    c = collections.Counter(r[i] for r in rows)
    n = len(rows)
    assert n > 3000
    voice = (c["7"] + c["8"]) / n
    mo_mt = (c["3"] + c["7"]) / max(1, c["4"] + c["8"])
    assert 0.5 <= voice <= 0.7, f"음성 몫 {voice:.2f} (기대 약 0.6)"
    assert 2.0 <= mo_mt <= 3.1, f"발신:착신 {mo_mt:.2f} (기대 약 2.5)"


def test_national_total_stays_under_three_times_for_local_and_wide(monkeypatch):
    for target in ("LOCAL", "WIDE"):
        g, runs, sc = _sparse(monkeypatch, target=target)
        total = [len(runs[m][0]) for m in range(len(runs))]
        base = _mean(total[:START])
        assert max(total[START:START + 13]) <= 3.0 * base * 1.1, f"{target}: 전국 호가 평소의 3배를 넘었다"
        assert _mean(total[START + 14:START + 23]) <= 1.3 * base, f"{target}: 폭주가 끝난 뒤에도 전국이 높다"


def test_wide_area_has_the_same_shape_as_local(monkeypatch):
    """넓은 지역(80셀)은 `floor_max_cells`(60)를 넘어 하한이 안 걸린다 — 하한을 뺀 뒤에는 국소와 모양이 같아야 한다."""
    g, runs, sc = _sparse(monkeypatch, target="WIDE")
    assert len(sc.target.cell_keys) > 60
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    assert 25 <= _mean(s[START + 1:START + 13]) / base <= 65
    assert _mean(s[START + 13:START + 23]) <= 2.0 * base


def test_natural_disaster_leaves_no_floor_tail(monkeypatch):
    g, _runs, _sc = _sparse(monkeypatch)
    assert not g._floor_last, f"자연재해가 하한 꼬리를 남겼다: {list(g._floor_last)[:3]}"


# 14번(ran_congestion)은 11-05 F-129 에서 하한을 끄도록 바뀌었다 — 아래 별도 테스트가 그 사실을 고정한다
@pytest.mark.parametrize("kind", ["earthquake"])
def test_other_kinds_keep_the_floor_on_the_same_harness(monkeypatch, kind):
    """같은 희소 하니스에서 옛 지진·혼잡은 하한이 그대로 걸린다(과거 기록 재현 · 다른 시나리오 불변)."""
    g, runs, sc = _sparse(monkeypatch, target=None, kind=kind, minutes=START + 8)
    assert g._floor_last, f"{kind}: 하한이 걸리지 않았다"
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    assert _mean(s[START + 1:START + 6]) >= 3 * max(base, 1), f"{kind}: 하한 채움이 보이지 않는다 (평소 {base:.0f})"

def test_congestion_14_no_longer_gets_the_floor(monkeypatch):
    """14번은 하한을 채우지 않는다(11-05 F-129 · 맥스) — 부하는 `congestion_load` 배율이 곧 주입이다.
    같은 희소 하니스에서 하한이 대상 셀을 평소 3배 이상으로 채우면 안 된다."""
    g, runs, sc = _sparse(monkeypatch, target=None, kind="ran_congestion", minutes=START + 8)
    assert not g._floor_last, "14번에 하한 꼬리가 생겼다"
    s = _series(g, runs, sc)
    base = _mean(s[:START])
    peak = _mean(s[START + 1:START + 6])
    assert peak < 3 * max(base, 1), f"하한 채움이 보인다 (평소 {base:.0f} → {peak:.0f})"


def test_504_share_outside_dead_enbs_is_unchanged_by_the_surge(make):
    """정지 eNB 밖 지역 셀의 504 ÷ 호 비율이 장애 전과 같다 — 폭주가 평소 절단 비율을 바꾸지 않는다
    (F-111 에서 보인 분당 0~2건은 평소 절단이 호와 함께 늘어난 것이다). 조밀 하니스(표본이 많다)."""
    g = make(rate=4500)
    runs, sc = _disaster_run(g, minutes=START + 14)
    dead = S.disaster_dead_enbs(sc, START + 5)
    fe, rc = _col(g, "lte_call", "First_eNB_ID"), _col(g, "lte_call", "UEContextRelease_Cause")

    def share(minutes):
        rows = [r for m in minutes for r in _area_calls(g, runs[m][0], sc) if r[fe] not in dead]
        return sum(1 for r in rows if r[rc] == "504") / max(1, len(rows)), len(rows)

    before, nb = share(range(START))
    during, nd = share(range(START + 4, START + 13))
    assert nb >= 300 and nd >= 3000
    assert abs(during - before) <= 0.01 + 0.5 * before, f"504 비율 평소 {before:.4f} → 폭주 중 {during:.4f}"


def test_27_injects_no_sms_error_causes_at_all(make):
    """2026-11-14 사용자 "문자 자제" — 27번의 SMS 에러 주입(폭주 호의 8% · 정지 뒤 15%)을 걷었다. 여섯 칸이 평소 값(0)뿐이다."""
    g = make()
    runs, _sc = _disaster_run(g, minutes=START + 26)
    for name in ("sms_mo_cp_error_cause", "sms_mo_rp_error_cause", "sms_mo_tp_error_cause",
                 "sms_mt_cp_error_cause", "sms_mt_rp_error_cause", "sms_mt_tp_error_cause"):
        i = _col(g, "lte_call", name)
        assert {r[i] for m in range(len(runs)) for r in runs[m][0]} == {"0"}, name
