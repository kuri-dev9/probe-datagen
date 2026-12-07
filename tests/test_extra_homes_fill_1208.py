"""추가 가입자 셀 배정 — 기존 가입자가 적은 셀부터 채운다(`PemdbGen._extra_homes` · 2026-12-08).

사용자: 「비율로 때려서 늘리지 말고 모든 셀에 골고루 분포시켜. 특히 가입자 별로 없는 셀에 추가 가입자를 더 추가하란 말야」.
셀과 기존 가입자는 전부 합성이고 DB·생성기를 만들지 않는다(`_extra_homes` 는 `self.gen.cells` · `self.gen.subs` 만 쓴다).
"""
from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from datagen.pemdb1 import PemdbGen


def _stub(base_per_cell: list[int]):
    cells = [SimpleNamespace(cell_key=f"{1000 + i // 3}-{i % 3}") for i in range(len(base_per_cell))]
    subs = [SimpleNamespace(home_cell=i) for i, k in enumerate(base_per_cell) for _ in range(k)]
    return SimpleNamespace(gen=SimpleNamespace(cells=cells, subs=subs), _extra_home_w=None)


def _homes(base, n, line=None, boost=1.0):
    s = _stub(base)
    return s, PemdbGen._extra_homes(s, n, None, line or set(), boost)


# 셀 200개 — 기존 가입자가 0 · 3 · 30 · 300명인 셀이 섞여 있다(몰린 셀과 빈 셀)
BASE = [0] * 50 + [3] * 50 + [30] * 50 + [300] * 50


def test_cells_with_fewer_existing_subscribers_get_more():
    _, out = _homes(BASE, 8_000)
    c = Counter(out)
    per = {b: sum(c[i] for i in range(len(BASE)) if BASE[i] == b) / 50 for b in (0, 3, 30, 300)}
    assert per[0] > per[3] > per[30] > per[300]
    # 물 채우기 — 다 채운 뒤 셀마다 합(기존 + 추가)이 고르다. 기존이 그 높이보다 많은 셀은 받지 않는다
    tot = [BASE[i] + c[i] for i in range(len(BASE))]
    low = [t for i, t in enumerate(tot) if BASE[i] < 300]
    assert max(low) - min(low) <= 1
    assert all(c[i] == 0 for i in range(len(BASE)) if BASE[i] == 300)


def test_no_cell_is_left_empty():
    _, out = _homes(BASE, 2_000)
    c = Counter(out)
    assert all(BASE[i] + c[i] > 0 for i in range(len(BASE)))
    assert all(c[i] > 0 for i in range(len(BASE)) if BASE[i] == 0)


def test_larger_bar_contains_the_smaller_one():
    """막대를 8만 → 12만으로 올려도 앞 8만 명의 셀은 그대로다(크기를 줄여 같은 성질을 본다)"""
    _, small = _homes(BASE, 8_000)
    _, large = _homes(BASE, 12_000)
    assert large[:8_000] == small


def test_boost_still_lifts_line_cells_to_a_higher_level():
    line = {f"{1000 + i // 3}-{i % 3}" for i in range(0, 50)}           # 기존 0명 셀 50개가 노선 셀
    s, out = _homes(BASE, 8_000, line=line, boost=1.5)
    c = Counter(out)
    tot = [BASE[i] + c[i] for i in range(len(BASE))]
    assert min(tot[i] for i in range(50)) > max(tot[i] for i in range(50, 150))   # 노선 셀은 1.5배 높이까지


def test_without_existing_subscribers_it_is_the_old_quota_split():
    s = SimpleNamespace(gen=SimpleNamespace(cells=_stub([0] * 30).gen.cells), _extra_home_w=None)
    out = PemdbGen._extra_homes(s, 3_000, None, set(), 1.0)
    c = Counter(out)
    assert max(c.values()) - min(c.values()) <= 1
