"""3번 야마노테선 5G 불안정 — 정체를 **구간 셀이 낀 전환마다** 정한다 (2026-12-15 F-1068 · 사용자 「강도 올려야겠네」).

전에는 한 세션에 한 번만 정해, 구간 셀을 분마다 지나는 탑승자가 첫 전환 뒤 계속 멀쩡했다 — graphio R-40 의 전환 가입자
정체율 상승이 노선 전체 +4~5%p(기준 10%p). 스위치 `scenarios.HO_STALL_PER_HANDOVER`(`pemdb1.ho_stall_per_handover` · 기본 켬).
몫 · 정체 길이 · 구간 셀은 그대로다. DB 없이 돈다 — 합성 셀 · 노선(옆 파일의 도우미를 쓴다).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ho_stall_drop_target_1124 import (  # noqa: E402,F401
    _ho_fault_run, _stall_stats, _opened_without_stall, pre_fault_cells, gen)

from datagen import scenarios as S  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_switch_defaults_on_and_is_wired():
    assert S.HO_STALL_PER_HANDOVER["on"] is True
    cfg = yaml.safe_load((ROOT / "config" / "datagen.yaml").read_text(encoding="utf-8"))
    assert cfg["pemdb1"]["ho_stall_per_handover"] is True
    assert 'pem.get("ho_stall_per_handover", True)' in (ROOT / "src" / "datagen" / "cli.py").read_text(encoding="utf-8")
    assert S.HO_STALL_SHARE == 0.9, "몫은 그대로다 — 바꾼 것은 정하는 횟수다"


def test_per_handover_stalls_more_handovers_than_once_per_session(gen, pre_fault_cells, monkeypatch):
    T = pre_fault_cells
    monkeypatch.setitem(S.HO_STALL_PER_HANDOVER, "on", False)
    old_touch, old_other, old_per = _stall_stats(gen, _ho_fault_run(gen, (T, 0.9)), T)
    monkeypatch.setitem(S.HO_STALL_PER_HANDOVER, "on", True)
    new_touch, new_other, new_per = _stall_stats(gen, _ho_fault_run(gen, (T, 0.9)), T)
    assert old_per <= 1 < new_per, (old_per, new_per)               # 한 세션이 여러 구간 전환에서 멈춘다
    assert new_touch[1] / new_touch[0] > old_touch[1] / old_touch[0] * 1.3, (old_touch, new_touch)
    assert old_other[1] == 0 and new_other[1] == 0, (old_other, new_other)   # 구간 밖 전환은 그대로 멀쩡하다


def test_opened_without_stall_can_stall_on_a_later_target_handover(gen, pre_fault_cells):
    """열 때 몫에서 빠진 세션도 **다음** 구간 전환에서 다시 정한다 — 첫 구간 전환은 열 때 정한 몫 그대로(두 번 굴리지 않는다)."""
    T = pre_fault_cells
    touch, other, _ = _stall_stats(gen, _ho_fault_run(gen, (T, 0.9), mutate=_opened_without_stall), T)
    assert touch[0] > 100 and touch[1] > 0, touch
    assert touch[1] < touch[0], touch                               # 첫 구간 전환은 열 때 결정(정체 없음)을 따른다
    assert other[1] == 0, other


def test_share_still_scales_the_stall(gen, pre_fault_cells):
    T = pre_fault_cells
    hi = _stall_stats(gen, _ho_fault_run(gen, (T, 0.9)), T)[0]
    lo = _stall_stats(gen, _ho_fault_run(gen, (T, 0.3)), T)[0]
    assert lo[1] / lo[0] < hi[1] / hi[0] * 0.6, (lo, hi)


def test_without_a_fault_nothing_stalls(gen, pre_fault_cells):
    """평시는 바뀌지 않는다 — 장애가 없으면 다시 굴릴 일도 없다"""
    base = _stall_stats(gen, _ho_fault_run(gen, None), pre_fault_cells)
    assert base[0][1] == 0 and base[1][1] == 0, base


def test_freeze_frac_all_keeps_earlier_values_flat_regions_and_total():
    """여러 정체 구간의 누적 비율 — 새 구간 시작 전은 옛 값 그대로(이미 낸 줄), 구간마다 평평, 단조, 끝은 1(`Σ Delta == Total`)"""
    from datagen.session import _freeze_frac, _freeze_frac_all
    first, second = (0.2, 0.3), (0.5, 0.6)
    for f in (0.0, 0.1, 0.25, 0.4, 0.5):
        assert _freeze_frac_all(f, second, (first,)) == pytest.approx(_freeze_frac(f, *first))
    assert _freeze_frac_all(0.52, second, (first,)) == pytest.approx(_freeze_frac_all(0.58, second, (first,)))
    assert _freeze_frac_all(0.22, second, (first,)) == pytest.approx(_freeze_frac_all(0.28, second, (first,)))
    xs = [i / 200 for i in range(201)]
    ys = [_freeze_frac_all(x, second, (first,)) for x in xs]
    assert all(b >= a - 1e-12 for a, b in zip(ys, ys[1:]))
    assert ys[-1] == pytest.approx(1.0)
    assert _freeze_frac_all(0.7, first) == pytest.approx(_freeze_frac(0.7, *first)), "앞 구간이 없으면 옛 함수와 같다"
