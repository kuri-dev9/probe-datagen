"""2번 행사장 — 추가 가입자(TAU 만 내는 사람)도 같은 몫으로 데려온다(2026-12-07 케이 · 로컬 F-656 ×1.08).

판정(셀 체감 `ACTIVE_SUBS`)은 TAU 를 낸 사람도 센다. 有楽町 15셀은 그 사람이 약 105명이고 데이터를 쓰는 사람은 약 10명이라
기존 가입자만 더하면 사람이 거의 늘지 않았다. DB 없이 — 가짜 객체.
"""
from __future__ import annotations

from types import SimpleNamespace

from datagen import scenarios as S
from datagen.pemdb1 import PemdbGen


def _me(residents: dict[str, int], extra_n: int, others: int = 50, lvl: float = 1.0, suppress=None):
    """`residents` = 셀마다 사는 추가 가입자 수. 그 뒤로 행사장 밖에 사는 사람 ``others`` 명"""
    keys = list(residents)
    cells = {k: SimpleNamespace(cell_key=k) for k in keys + ["far"]}
    index = {k: i for i, k in enumerate(keys + ["far"])}
    subs, by = [], {}
    for k, n in residents.items():
        for _ in range(n):
            by.setdefault(index[k], []).append(len(subs))
            subs.append(SimpleNamespace(home_cell=index[k]))
    for _ in range(others):
        by.setdefault(index["far"], []).append(len(subs))
        subs.append(SimpleNamespace(home_cell=index["far"]))
    sc = SimpleNamespace(kind="event_crowd", id="F-1", intensity=lambda m: lvl)
    plan = {"stay": keys, "path": []}
    me = SimpleNamespace(CROWD_KINDS=PemdbGen.CROWD_KINDS, _crowd={"F-1": plan}, fault=S.FAULT,
                         extra_n=extra_n, extra_subs=subs, _extra_by_cell=by,
                         gen=SimpleNamespace(cell_by_key=cells, cell_index=index))
    return me, sc, plan, len(subs) - others


def test_brings_as_many_extra_subscribers_as_live_in_each_venue_cell():
    me, sc, plan, home_n = _me({"a": 10, "b": 4}, extra_n=10_000)
    out = PemdbGen._crowd_extra_now(me, 0, [sc], None)
    assert S.FAULT.crowd_add_share == 1.0
    assert sum(1 for c in out.values() if c.cell_key == "a") == 10
    assert sum(1 for c in out.values() if c.cell_key == "b") == 4
    assert all(j >= home_n for j in out), "행사장 셀에 사는 사람은 데려오지 않는다 — 밖에 사는 사람이 온다"


def test_the_same_people_stay_every_minute_and_half_intensity_brings_half():
    me, sc, _plan, _ = _me({"a": 10}, extra_n=10_000)
    first = PemdbGen._crowd_extra_now(me, 0, [sc], None)
    assert PemdbGen._crowd_extra_now(me, 1, [sc], None) == first, "같은 사람이 머문다"
    me2, sc2, _p, _ = _me({"a": 10}, extra_n=10_000, lvl=0.5)
    assert len(PemdbGen._crowd_extra_now(me2, 0, [sc2], None)) == 5


def test_only_extra_subscribers_in_use_count_and_come():
    """쓰는 순번(``extra_n``) 밖은 사는 사람으로도, 데려오는 사람으로도 쓰지 않는다"""
    me, sc, _plan, home_n = _me({"a": 10}, extra_n=6, others=50)
    out = PemdbGen._crowd_extra_now(me, 0, [sc], None)
    assert len(out) == 0, "쓰는 6명이 모두 행사장 주민이면 데려올 사람이 없다"
    me, sc, _plan, home_n = _me({"a": 10}, extra_n=10 + 30, others=50)
    out = PemdbGen._crowd_extra_now(me, 0, [sc], None)
    assert len(out) == 10 and all(home_n <= j < 40 for j in out)


def test_suppressed_cell_and_no_extras_bring_nobody():
    me, sc, _plan, _ = _me({"a": 10}, extra_n=10_000)
    assert PemdbGen._crowd_extra_now(me, 0, [sc], lambda c: True) == {}
    me, sc, _plan, _ = _me({"a": 10}, extra_n=0)
    assert PemdbGen._crowd_extra_now(me, 0, [sc], None) == {}
