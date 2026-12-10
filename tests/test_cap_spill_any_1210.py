"""평소 150 미만 — 넘길 이웃이 다 차면 덜 찬 셀 전체에서(`cell_pick.cap_spill_any` · 2026-12-10). 끄면 옛 동작.

`Generator._capped_cell` 만 본다(합성 셀 · DB 없음).
"""
from __future__ import annotations

import collections
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from datagen import cellpick as CP
from datagen import generator as G


def _gen(n=100, core=20, spill=True, k=4, neighbors=3, boost=None):
    cells = [SimpleNamespace(cell_key=f"c{i}") for i in range(n)]
    g = SimpleNamespace(cells=cells, cell_index={c.cell_key: i for i, c in enumerate(cells)}, cell_cap=200, normal_cap=150,
                        cap_targets=[[(i + d) % core for d in range(1, neighbors + 1)] if i < core else [] for i in range(n)],
                        core_mask=[i < core for i in range(n)], rep_k=k, crowd_boost=boost, cap_spill_any=spill,
                        _cap_slot=None, _cap_count=None, _spill_order=None, _spill_at=0)
    g._spill_cell = lambda limit: G.Generator._spill_cell(g, limit)
    return g


def _put(g, idx, times, scenario=False, slot=0.0):
    return collections.Counter(G.Generator._capped_cell(g, g.cells[idx], slot, scenario).cell_key for _ in range(times))


def _flood(g, total=2500, core=20, seed=1):
    r, got = random.Random(seed), collections.Counter()
    for _ in range(total):
        got += _put(g, r.randrange(core), 1)
    return got


def test_switch_defaults():
    assert CP.DEFAULTS["cap_spill_any"] is True and G.Generator.cap_spill_any is False
    y = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/datagen.yaml").read_text(encoding="utf-8"))
    assert y["pemdb1"]["cell_pick"]["cap_spill_any"] is True


def test_off_piles_past_150_after_replication():
    got = _flood(_gen(spill=False))
    assert max(got.values()) * 4 > 170 and set(got) <= {f"c{i}" for i in range(20)}


def test_on_every_cell_stays_under_150_after_replication():
    got = _flood(_gen())
    assert max(got.values()) * 4 < 150 and sum(got.values()) == 2500       # 버리지 않는다


def test_on_core_cells_fill_before_outer_ones():
    got = _flood(_gen(), total=20 * 37)
    assert set(got) <= {f"c{i}" for i in range(20)}


def test_on_all_cells_full_keeps_the_call_in_place():
    g = _gen(n=2, core=2, neighbors=1)
    got = _put(g, 0, 100)
    assert got["c1"] == 37 and got["c0"] == 63


def test_on_count_and_pointer_reset_each_minute():
    g = _gen()
    _flood(g)
    assert _put(g, 0, 10, slot=60.0) == {"c0": 10} and g._spill_at == 0


def test_scenario_overflow_does_not_leak_to_unrelated_cells():
    """장애 대상 셀과 이웃이 다 찬 뒤의 장애 호는 제자리에 남아야 한다 — 옛 동작과 같다"""
    got = _put(_gen(), 0, 400, scenario=True)
    assert set(got) <= {"c0", "c1", "c2", "c3"}
