"""몰림 배율을 대상 셀의 일반 호 전체에(`pemdb1.fault.crowd_all_calls` · 2026-12-10) — 끄면 옛 동작, 켜면 착신 배율 · 상한.

합성 셀 마스터 + 고정 시드 · DB 없음(`test_extra_equipment_down_1121` 의 하니스).
"""
from __future__ import annotations

import collections
from datetime import timedelta
from pathlib import Path

import pytest
import test_extra_equipment_down_1121 as X
import yaml

from datagen import pemdb1 as P
from datagen import scenarios as S

TARGET = "ENB:500025"
CELLS = {f"500025-{n}" for n in range(3)}        # 장애 대상 eNB — 배율이 걸리는 셀은 이것을 포함한 주변 셀이다
MINUTES = 8


def _run(on: bool, kind: str | None, mp):
    g = X._make(P, X.XN)
    mp.setattr(S.FAULT, "crowd_all_calls", on)
    g.extra_paging_share = 0.5
    if kind:
        scs, bad = g.set_fault_rows([X._fault(kind, start=1, dur=7, target=TARGET)])
        assert scs and not bad, bad
    ix = g.gen.index["lte_call"]
    i, ct, e, c = ix["IMSI"], ix["call_type"], ix["First_eNB_ID"], ix["First_Cell_ID"]
    ex, base, boost = [], [], []
    for m in range(MINUTES):
        rows = g.records(m, X.T0 + timedelta(minutes=m))
        boost.append(dict(g.gen.crowd_boost or {}))
        for r in rows:
            (ex if r[i] in g.extra_by_imsi else base).append((m, f"{r[e]}-{r[c]}", str(r[ct]), r))
    return g, ex, base, boost


def test_default_off_in_code_and_on_in_config():
    assert S.FaultCfg().crowd_all_calls is False
    f = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/datagen.yaml").read_text())["pemdb1"]["fault"]
    assert f["crowd_all_calls"] is True
    assert tuple(f["crowd_all_kinds"]) == ("ran_congestion", "anchor_saturation", "capacity_shift")
    got = S.FaultCfg.from_dict({"crowd_all_calls": False, "crowd_all_kinds": ["ran_congestion"]}) \
        if hasattr(S.FaultCfg, "from_dict") else None
    assert got is None or (got.crowd_all_calls is False and got.crowd_all_kinds == ("ran_congestion",))
    assert "transport_cut" not in S.FaultCfg().crowd_all_kinds


def test_off_sets_no_boost_even_for_a_crowd_fault(monkeypatch):
    _g, _ex, _base, boost = _run(False, "ran_congestion", monkeypatch)
    assert not any(boost)


@pytest.fixture(scope="module")
def pair():
    mp = pytest.MonkeyPatch()
    off = _run(False, "ran_congestion", mp)
    on = _run(True, "ran_congestion", mp)
    mp.undo()
    return off, on


def _calls(rows, cells, types=("3", "4"), minutes=range(1, MINUTES)):
    return sum(1 for m, k, t, _r in rows if m in minutes and k in cells and t in types)


def test_on_the_boost_covers_only_the_target_cells(pair):
    _off, (_g, _ex, _b, boost) = pair
    seen = {k for b in boost for k in b}
    assert CELLS <= seen and len(seen) < 120 and all(v > 1 for b in boost for v in b.values())


def test_on_extra_terminating_calls_in_the_crowd_cells_grow_by_about_the_boost(pair):
    (_g0, ex0, _b0, _x), (_g1, ex1, _b1, boost) = pair
    crowd = {k for b in boost for k in b}
    before, after = _calls(ex0, crowd), _calls(ex1, crowd)
    vals = [v for b in boost[1:] for v in b.values()]
    mean = sum(vals) / len(vals)
    assert before > 20, "시험 자료가 빈약하다"
    assert after > before and abs(after / before - mean) < 0.35 * mean, (before, after, mean)


def test_on_other_cells_keep_their_record_count_and_call_mix(pair):
    """다른 셀의 기록 수(분 × 셀)는 그대로다. 절차(TAU · 페이징 응답 · 응답 없음)는 방문자 추첨이 전용 난수를 함께 써서
    한 건씩은 달라질 수 있어 몫으로 본다"""
    (_g0, ex0, _b0, _x), (_g1, ex1, _b1, boost) = pair
    crowd = {k for b in boost for k in b}
    count = lambda rows: collections.Counter((m, k) for m, k, _t, _r in rows if k not in crowd)  # noqa: E731
    assert count(ex0) == count(ex1)
    for t in ("4", "5", "6"):
        a, b = (sum(1 for _m, k, tt, _r in rows if k not in crowd and tt == t) for rows in (ex0, ex1))
        assert abs(a - b) <= 0.03 * a + 30, (t, a, b)


def test_on_regular_subscriber_records_are_unchanged(pair):
    """추가 가입자 쪽 변경은 기본 가입자 기록을 흔들지 않는다 — 방문자 호는 얼린 난수 안에서 낸다"""
    (_g0, _e0, base0, _x), (_g1, _e1, base1, _y) = pair
    assert [r for *_h, r in base0] == [r for *_h, r in base1]


def test_off_by_kind_a_non_crowd_fault_gets_no_boost(monkeypatch):
    _g, _ex, _b, boost = _run(True, "ran_radio", monkeypatch)
    assert not any(boost)


# ── 평소 호 상한 ───────────────────────────────────────────────────────────

def _landed(boost, scenario=False, n=40):
    g = X._make(P, 0).gen
    g.normal_cap, g.cell_cap, g.rep_k = 10, 15, 1
    g.cap_targets = [[j for j in range(len(g.cells)) if j != i] for i in range(len(g.cells))]
    cell = g.cells[0]
    g.crowd_boost = {cell.cell_key: boost} if boost else None
    got = collections.Counter(g._capped_cell(cell, 1.0, scenario).cell_key for _ in range(n))
    return got[cell.cell_key]


@pytest.mark.parametrize("boost,kept", [(None, 10), (1.3, 13), (1.8, 15), (3.0, 15)])
def test_the_normal_cap_rises_by_the_boost_up_to_the_hard_cap(boost, kept):
    assert _landed(boost) == kept


def test_scenario_calls_keep_the_hard_cap():
    assert _landed(1.8, scenario=True) == 15 and _landed(None, scenario=True) == 15
