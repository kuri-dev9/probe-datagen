"""2번 행사장 인파 — 동구 `ebd7fc5` (12-05 · 2번 F-790) · 에스터 시험.

가. 더하는 사람 몫 0.3→1.0 — 강도 1.0 에서 셀마다 평소의 ×2 (`scenarios.crowd_factor` · `pemdb1.PemdbGen._crowd_now` 올림)
나. 23번 자동 대상이 매일 부하와 **같은 동(읍면동)** 에 서지 않는다 · 다 걸리면 거르지 않는다 · `only`(운영자가 고른 역)는 거르지 않는다

**eNB·셀·역은 전부 합성**이다(PUBLIC 저장소). DB 없음.
"""
from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from datagen import faults
from datagen import scenarios as S
from datagen.pemdb1 import PemdbGen

from tests.test_venue_units_stay_1122 import _cell, _keys


# ── 가. 몫 1.0 ────────────────────────────────────────────────────────────────

def test_add_share_is_one_and_factor_is_doubling_at_full_intensity():
    assert S.FAULT.crowd_add_share == 1.0
    assert S.crowd_factor(1.0) == 2.0
    assert S.crowd_factor(0.5) == 1.5
    assert S.crowd_factor(0.0) == 1.0
    assert S.crowd_factor(-1.0) == 1.0          # 음의 강도는 배율을 낮추지 않는다


def _crowd(prev: int, lvl: float, roster=None):
    cell = SimpleNamespace(cell_key="c1")
    plan = {"take": lambda n: [f"s{i}" for i in range(n)], "stay": ["c1"], "roster": {"c1": roster if roster is not None else []},
            "path": [], "cohorts": {}}
    sc = SimpleNamespace(kind="event_crowd", id="F-1", start_minute=0, target=SimpleNamespace(cell_keys={"c1"}),
                         intensity=lambda m: lvl)
    me = SimpleNamespace(CROWD_KINDS=PemdbGen.CROWD_KINDS, _crowd={}, _people_prev={"c1": prev}, fault=S.FAULT,
                         gen=SimpleNamespace(cell_by_key={"c1": cell}), _crowd_plan=lambda s: plan)
    return PemdbGen._crowd_now(me, 0, [sc], None)


def test_crowd_now_brings_as_many_as_there_were_at_full_intensity():
    out = _crowd(37, 1.0)
    assert len(out) == 37 and {c.cell_key for _s, c in out} == {"c1"}


def test_crowd_now_rounds_up_at_partial_intensity():
    assert len(_crowd(37, 0.4)) == 15            # ceil(1.0 × 0.4 × 37) = ceil(14.8)
    assert len(_crowd(37, 0.5)) == 19            # ceil(18.5)


def test_crowd_now_is_zero_without_intensity_or_people():
    assert _crowd(37, 0.0) == []
    assert _crowd(0, 1.0) == []


def test_crowd_now_keeps_the_same_people_when_they_stay():
    roster = [f"x{i}" for i in range(10)]
    out = _crowd(6, 1.0, roster)
    assert [s for s, _c in out] == roster[:6]    # 이미 데려온 사람 앞에서부터 — 같은 사람이 머문다


# ── 나. 매일 부하와 같은 동 피하기 ────────────────────────────────────────────

def _world(same_a: bool = True, same_b: bool = False):
    """eNB 20개 일렬(3셀씩) — 역 A 는 eNB 100 · 역 B 는 eNB 119 · 매일 부하는 eNB 110.
    동: 110 과 A 쪽 행사장 후보(101~106)가 같은 동 `SAME`, 나머지는 eNB 마다 다른 동"""
    cells = []
    for i in range(20):
        enb = 100 + i
        emd = "SAME" if (same_a and 101 <= enb <= 106) or enb == 110 or (same_b and 113 <= enb <= 118) else f"E{enb}"
        cells += [_cell(enb, j, 35.60 + i * 0.01, 139.70 + j * 0.0004, emd=emd) for j in range(3)]
    return cells


def _setup(monkeypatch, cells, daily):
    monkeypatch.setattr(faults, "STATION_CELLS", {"A": _keys(cells, 100), "B": _keys(cells, 119)})
    monkeypatch.setattr(faults, "STATION_NAMES", {"A": "역A", "B": "역B"})
    monkeypatch.setattr(faults, "DAILY_TOKENS", daily)


def _picked(cells, seeds=30, **kw):
    return {faults._station_venue(cells, random.Random(s), **kw).station for s in range(seeds)}


def test_without_the_filter_the_same_emd_station_is_a_real_candidate(monkeypatch):
    cells = _world()
    _setup(monkeypatch, cells, [])
    assert {"A", "B"} <= _picked(cells)          # 비교 기준 — 매일 부하가 없으면 A 도 뽑힌다


def test_candidate_in_the_daily_emd_is_dropped(monkeypatch, capsys):
    cells = _world()
    _setup(monkeypatch, cells, ["ENB:110"])
    assert _picked(cells) == {"B"}
    assert "매일 부하 동 피함" in capsys.readouterr().out


def test_not_filtered_when_every_candidate_shares_the_daily_emd(monkeypatch, capsys):
    cells = _world(same_a=True, same_b=True)
    _setup(monkeypatch, cells, ["ENB:110"])
    got = _picked(cells)
    assert got and got <= {"A", "B"}
    assert "매일 부하 동 피함" not in capsys.readouterr().out


def test_operator_picked_station_is_not_filtered(monkeypatch):
    cells = _world()
    _setup(monkeypatch, cells, ["ENB:110"])
    assert _picked(cells, only="A") == {"A"}


def test_no_daily_load_leaves_picking_unchanged(monkeypatch, capsys):
    cells = _world()
    _setup(monkeypatch, cells, [])
    _picked(cells)
    assert "매일 부하 동 피함" not in capsys.readouterr().out
