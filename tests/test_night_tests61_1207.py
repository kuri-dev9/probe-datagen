"""12-07 새벽 수정의 새 시험 — 에스터 (2번 F-827 행사장 인원 · 12번 F-838 `ENB:` 대상 문구).

가. 행사장 인원 — 머무는 사람은 「직전 1분에 세션을 낸 원래 사람」 기준, 호는 「호를 낸 원래 사람」 기준(맥스 714342f · e5012a1)
    사람 · 호 · 세션이 함께 몫만큼 는다. 생성량(분당 호 수)은 그대로다.
나. `ENB:` 대상이 gen 셀 목록 밖이면 그 이유를 찍는다(맥스 3b5050a · 5c333d4) — NR 불가 문구와 섞이지 않는다.
DB 없이 — 가짜 객체 · 합성 마스터.
"""
from __future__ import annotations

import inspect
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_anchor_nr_target import _build, _master  # noqa: E402

from datagen import faults  # noqa: E402
from datagen import scenarios as S  # noqa: E402
from datagen import session as SES  # noqa: E402
from datagen.pemdb1 import PemdbGen  # noqa: E402


# ── 가. 행사장 인원 ──────────────────────────────────────────────────────────

def _crowd(calls: int, present: int | None, lvl: float, minute: int = 0):
    """`calls` = 직전 1분에 호를 낸 원래 사람, `present` = 세션을 낸 원래 사람(None 이면 아직 기록 없음)"""
    cell = SimpleNamespace(cell_key="c1")
    taken: list[str] = []

    def take(n):
        got = [f"s{len(taken) + i}" for i in range(n)]
        taken.extend(got)
        return got

    plan = {"take": take, "stay": ["c1"], "roster": {"c1": []}, "path": [], "cohorts": {}}
    sc = SimpleNamespace(kind="event_crowd", id="F-1", start_minute=0, target=SimpleNamespace(cell_keys={"c1"}),
                         intensity=lambda m: lvl)
    me = SimpleNamespace(CROWD_KINDS=PemdbGen.CROWD_KINDS, _crowd={}, _people_prev={"c1": calls}, fault=S.FAULT,
                         gen=SimpleNamespace(cell_by_key={"c1": cell}), _crowd_plan=lambda s: plan)
    if present is not None:
        me._present_prev = {"c1": present}
    out = [PemdbGen._crowd_now(me, m, [sc], None) for m in range(minute, minute + 19)]
    return out, plan


def test_calls_per_minute_stay_at_the_call_people_count_not_the_session_count():
    """F-827 — 호는 분당 12건 그대로(생성량 불변), 사람은 세션 기준 220명"""
    minutes, plan = _crowd(12, 220, 1.0)
    assert all(len(m) == 12 for m in minutes)
    assert len(plan["roster"]["c1"]) == 220


def test_everyone_present_takes_a_turn_within_the_stay():
    minutes, _plan = _crowd(12, 220, 1.0)
    seen = {s for m in minutes for s, _c in m}
    assert len(seen) == 220, "18분 안에 머무는 사람 220명이 모두 한 번씩 호를 건다"
    assert not ({s for s, _c in minutes[0]} & {s for s, _c in minutes[1]}), "0분과 1분의 사람은 겹치지 않는다"


def test_half_intensity_halves_both_the_calls_and_the_people():
    minutes, plan = _crowd(12, 220, 0.5)
    assert len(minutes[0]) == 6 and len(plan["roster"]["c1"]) == 110     # ceil(0.3→…) 이 아니라 몫 × 강도 올림


def test_without_session_records_it_falls_back_to_the_call_people():
    """데몬이 막 떠서 세션 기록이 아직 없으면 예전 방식 — 매 분 같은 12명"""
    for present in (None, 0):
        minutes, plan = _crowd(12, present, 1.0)
        assert all(len(m) == 12 for m in minutes)
        assert len(plan["roster"]["c1"]) == 12
        assert {s for m in minutes for s, _c in m} == {s for s, _c in minutes[0]}, "같은 12명이 매 분 호를 건다"


def test_session_engine_records_minute_users_per_cell_and_resets_each_minute():
    src = inspect.getsource(SES.SessionEngine)
    assert "self.minute_users = {}" in src, "분마다 비운다"
    assert "self.minute_users.setdefault((moved or s.cell).cell_key, set()).add(s.user[0])" in src, \
        "그 분 끝 셀에 세션 사용자를 모은다 — 핸드오버하면 새 셀 쪽"
    assert hasattr(SES.SessionEngine, "minute")


def test_present_prev_leaves_out_the_brought_people_and_the_extra_subscribers():
    src = inspect.getsource(PemdbGen)
    assert "self._present_prev = {k: len(v - crowd_all)" in src, "데려온 사람은 빼야 30% 가 부풀지 않는다"


# ── 나. ENB: 대상 문구 ───────────────────────────────────────────────────────

def test_enb_missing_from_the_gen_cell_list_says_so_and_not_nr(capsys):
    cells = [c for c in _master() if c.enb_id != "600003"]            # 600003 은 NR 가능이지만 gen 셀 목록에 없다
    assert _build("ENB:600003", cells=cells) is None
    out = capsys.readouterr().out
    assert "gen 셀 목록(생성 범위) 밖" in out
    assert "NR 가능 eNB 셀이 없어" not in out, "F-838 — 로그가 엉뚱한 사유를 가리켰다"


def test_non_nr_enb_still_says_nr(capsys):
    assert _build("ENB:600001") is None
    assert "NR 가능 eNB 셀이 없어" in capsys.readouterr().out


def test_nr_enb_in_the_list_is_accepted():
    sc = _build("ENB:600003")
    assert sc is not None and sc.target.enb_id == "600003"
