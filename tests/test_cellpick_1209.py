"""생성 셀 고르기(`cellpick`) 시험 — 2026-12-09 사용자 「TA 밖 · 겹친 셀 정리 · 셀당 200~400 아래」.

1단계 TA 밖 제외 · 2단계 자리당 최대 · 3단계 셀당 상한과 넘기는 순서 · 시나리오 호는 세지도 옮기지도 않음 ·
걸러진 셀은 어디서도 안 뽑힘 · 꺼 두면 그대로.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from datagen import cellpick as CP
from datagen import generator as G
from datagen import pemdb1 as P


@dataclass
class C:
    cell_key: str
    tac: int = 100
    latitude: float = 35.0
    longitude: float = 139.0
    geo_status: str = "MAPPED"
    traffic_weight: float = 1.0


def _cfg(**kw):
    base = {"enabled": True, "ta_max_km": 3.0, "max_cells_per_site": 3, "site_m": 30.0, "cell_user_cap": 200}
    base.update(kw)
    return base


def _ta_cells(extra):
    """TA 100 — 가운데 근처 5셀(서로 300m 이상 떨어져 자리가 겹치지 않음) + extra"""
    near = [C(f"n{i}", latitude=35.0 + i * 0.003, longitude=139.0) for i in range(5)]
    return near + extra


# ── 1단계: TA 밖 ────────────────────────────────────────────────────────────
def test_far_cell_from_ta_center_dropped():
    far = C("far", latitude=35.0 + 0.1)          # 약 11km
    kept, rep = CP.pick(_ta_cells([far]), _cfg(max_cells_per_site=0))
    assert "far" not in {c.cell_key for c in kept}
    assert rep.ta_out == 1 and rep.after == 5 and rep.before == 6


def test_ta_max_zero_turns_stage_off():
    far = C("far", latitude=35.1)
    kept, rep = CP.pick(_ta_cells([far]), _cfg(ta_max_km=0, max_cells_per_site=0))
    assert "far" in {c.cell_key for c in kept} and rep.ta_out == 0


def test_unmapped_and_tac0_never_touched():
    cells = _ta_cells([C("un", geo_status="UNMAPPED", latitude=0, longitude=0),
                       C("t0", tac=0, latitude=36.0)])
    kept, _ = CP.pick(cells, _cfg())
    ks = {c.cell_key for c in kept}
    assert {"un", "t0"} <= ks


def test_protected_far_cell_kept_and_counted():
    far = C("route", latitude=35.1)
    kept, rep = CP.pick(_ta_cells([far]), _cfg(max_cells_per_site=0), protect={"route"})
    assert "route" in {c.cell_key for c in kept}
    assert rep.protected_kept == 1 and rep.ta_out == 0


# ── 2단계: 자리당 최대 ──────────────────────────────────────────────────────
def _site(n, prefix="s", **kw):
    return [C(f"{prefix}{i}", latitude=35.0, longitude=139.0, **kw) for i in range(n)]


def test_site_keeps_at_most_n_by_weight():
    cells = [C(f"s{i}", traffic_weight=float(i)) for i in range(6)]
    kept, rep = CP.pick(cells, _cfg(ta_max_km=0, max_cells_per_site=3))
    assert {c.cell_key for c in kept} == {"s5", "s4", "s3"}
    assert rep.site_out == 3


def test_protected_first_then_weight():
    cells = [C(f"s{i}", traffic_weight=float(i)) for i in range(6)]
    kept, rep = CP.pick(cells, _cfg(ta_max_km=0, max_cells_per_site=3), protect={"s0"})
    ks = {c.cell_key for c in kept}
    assert "s0" in ks and ks == {"s0", "s5", "s4"}


def test_protected_beyond_allowance_all_kept():
    cells = [C(f"s{i}", traffic_weight=float(i)) for i in range(6)]
    prot = {"s0", "s1", "s2", "s3", "s4"}
    kept, rep = CP.pick(cells, _cfg(ta_max_km=0, max_cells_per_site=3), protect=prot)
    assert prot <= {c.cell_key for c in kept}
    assert rep.protected_kept == 2


def test_far_apart_sites_do_not_merge():
    cells = [C(f"a{i}", latitude=35.0) for i in range(3)] + [C(f"b{i}", latitude=35.001) for i in range(3)]
    kept, _ = CP.pick(cells, _cfg(ta_max_km=0, max_cells_per_site=3))
    assert len(kept) == 6


def test_max_cells_per_site_zero_off():
    kept, _ = CP.pick(_site(8), _cfg(ta_max_km=0, max_cells_per_site=0))
    assert len(kept) == 8


def test_pick_is_deterministic_on_tie():
    cells = _site(6)
    a = {c.cell_key for c in CP.pick(cells, _cfg(ta_max_km=0))[0]}
    b = {c.cell_key for c in CP.pick(list(reversed(cells)), _cfg(ta_max_km=0))[0]}
    assert a == b == {"s0", "s1", "s2"}


# ── 6: 꺼 두면 그대로 ──────────────────────────────────────────────────────
def test_disabled_returns_same_list():
    cells = _ta_cells([C("far", latitude=35.1)]) + _site(9)
    kept, rep = CP.pick(cells, {"enabled": False})
    assert kept == cells and rep.before == rep.after == len(cells)
    kept2, _ = CP.pick(cells, None)
    assert kept2 == cells


def test_conf_ignores_none_and_defaults_off():
    assert CP.conf(None)["enabled"] is False
    assert CP.conf({"ta_max_km": None})["ta_max_km"] == CP.DEFAULTS["ta_max_km"]


def test_conf_has_every_key_pemdb1_reads():
    """pemdb1 이 `self.cell_pick[...]` 로 읽는 키는 기본값에 다 있어야 한다 — 설정에 일부만 적어도 KeyError 가 없게"""
    src = inspect.getsource(P.PemdbGen.__init__)
    keys = set(re.findall(r'self\.cell_pick\["(\w+)"\]', src))
    missing = keys - set(CP.conf({"enabled": True}))
    assert not missing, f"기본값에 없는 키: {missing}"


# ── 3단계: 넘길 곳 순서 ─────────────────────────────────────────────────────
def test_overflow_order_same_site_then_same_ta_then_other_ta():
    cells = [
        C("me", tac=1, latitude=35.0, longitude=139.0),
        C("site", tac=1, latitude=35.0, longitude=139.0),            # 같은 자리
        C("ta_near", tac=1, latitude=35.002, longitude=139.0),        # 같은 TA 가까움
        C("ta_far", tac=1, latitude=35.01, longitude=139.0),          # 같은 TA 멀리
        C("other", tac=2, latitude=35.003, longitude=139.0),          # 이웃 TA
    ]
    t = CP.overflow_targets(cells, 30.0, 32)[0]
    names = [cells[j].cell_key for j in t]
    assert names[0] == "site"
    assert names.index("ta_near") < names.index("ta_far") < names.index("other")
    assert "me" not in names


def test_overflow_other_ta_within_about_20km_only():
    cells = [C("me", tac=1), C("far_ta", tac=2, latitude=35.3)]   # 약 33km — 너무 멀면 지어내지 않는다
    assert CP.overflow_targets(cells)[0] == []
    cells = [C("me", tac=1), C("ok_ta", tac=2, latitude=35.05)]   # 약 5.5km
    assert CP.overflow_targets(cells)[0] == [1]


def test_overflow_spill_max_limit_and_nearest_first():
    cells = [C("me", tac=1)] + [C(f"t{i}", tac=1, latitude=35.0 + 0.001 * (i + 1)) for i in range(10)]
    t = CP.overflow_targets(cells, 30.0, 4)[0]
    assert [cells[j].cell_key for j in t] == ["t0", "t1", "t2", "t3"]
    assert CP.overflow_targets(cells, 30.0, 0)[0] == []


def test_overflow_unmapped_or_no_ta_gets_empty():
    cells = [C("un", geo_status="UNMAPPED", latitude=0, longitude=0), C("t0", tac=0), C("ok", tac=1)]
    t = CP.overflow_targets(cells)
    assert t[0] == [] and t[1] == []


# ── 3단계: Generator._capped_cell ───────────────────────────────────────────
def _gen(cells, cap, targets, normal=0):
    return SimpleNamespace(cells=cells, cell_index={c.cell_key: i for i, c in enumerate(cells)},
                           cell_cap=cap, normal_cap=normal, cap_targets=targets, _cap_slot=None, _cap_count=None, crowd_boost=None)


def _cap(g, cell, slot=0.0, scenario=False):
    return G.Generator._capped_cell(g, cell, slot, scenario)


def test_under_cap_stays():
    cells = [C("a"), C("b")]
    g = _gen(cells, 3, [[1], [0]])
    assert [_cap(g, cells[0]).cell_key for _ in range(3)] == ["a"] * 3


def test_over_cap_spills_in_target_order_then_next_when_full():
    cells = [C("a"), C("b"), C("c")]
    g = _gen(cells, 2, [[1, 2], [], []])
    got = [_cap(g, cells[0]).cell_key for _ in range(6)]
    assert got == ["a", "a", "b", "b", "c", "c"]


def test_all_full_keeps_call_on_origin_no_invented_cell():
    cells = [C("a"), C("b")]
    g = _gen(cells, 1, [[1], [0]])
    got = [_cap(g, cells[0]).cell_key for _ in range(4)]
    assert got == ["a", "b", "a", "a"]


def test_no_targets_stays():
    cells = [C("a")]
    g = _gen(cells, 1, [[]])
    assert [_cap(g, cells[0]).cell_key for _ in range(3)] == ["a"] * 3


def test_count_resets_each_minute():
    cells = [C("a"), C("b")]
    g = _gen(cells, 1, [[1], []])
    assert _cap(g, cells[0], 0.0).cell_key == "a"
    assert _cap(g, cells[0], 0.0).cell_key == "b"
    assert _cap(g, cells[0], 60.0).cell_key == "a"


def test_unknown_cell_passes_through():
    g = _gen([C("a")], 1, [[]])
    x = C("zzz")
    assert _cap(g, x) is x


def test_normal_cap_is_lower_than_absolute_cap_for_plain_calls():
    """평소 호는 normal_cap 에서, 시나리오 호는 절대 상한 cell_cap 에서 넘긴다(12-09 「평시 150 미만 · 장애가 150~200 을 채움」)"""
    cells = [C("a"), C("b")]
    g = _gen(cells, 4, [[1], []], normal=2)
    assert [_cap(g, cells[0]).cell_key for _ in range(3)] == ["a", "a", "b"]      # 평소는 2 에서 넘김
    g = _gen(cells, 4, [[1], []], normal=2)
    assert [_cap(g, cells[0], scenario=True).cell_key for _ in range(5)] == ["a"] * 4 + ["b"]


def test_scenario_calls_counted_with_plain_and_moved_only_past_absolute_cap():
    """⚠ 12-09 오후 동구가 뒤집은 규칙 — 시나리오 호도 센다(앞 지시는 「세지도 옮기지도 않음」). 평소 호를 먼저 채우면
    시나리오 호는 150 위 몫만 받고, 절대 상한을 넘으면 버리지 않고 이웃으로 넘긴다"""
    cells = [C("a"), C("b")]
    g = _gen(cells, 4, [[1], []], normal=2)
    got = [_cap(g, cells[0]).cell_key for _ in range(2)]                        # 평소 2
    got += [_cap(g, cells[0], scenario=True).cell_key for _ in range(3)]       # 시나리오 2 더 받고 넘김
    assert got == ["a", "a", "a", "a", "b"]


def test_skip_and_mobility_calls_never_counted_nor_moved():
    """TAU(5)·핸드오버(10·11)와 skip 모드는 상한에 세지도 옮기지도 않는다(12-09 저녁 「셀 용량은 TAU 를 빼고」)"""
    src = inspect.getsource(G.Generator)
    assert re.search(r'if self\.cell_cap and cap != "skip" and pre_ct not in self\.MOBILITY_CALL_TYPES:\s*\n\s*cell = self\._capped_cell\(cell, slot_start, scenario=\(cap == "scenario"\)\)', src)
    assert G.Generator.MOBILITY_CALL_TYPES == frozenset({5, 10, 11})
    # 이동 TAU 는 셀을 호출 뒤에 갈아 끼우므로 세지 않는다
    assert 'self._lte_call(ts, slot_start, cap="skip")' in src
    # 상한 호출은 at 으로 셀을 정한 뒤(`cell = at`)에 있어야 한다 — 먼저면 고정 셀이 옮겨진다
    assert src.index("cell = at\n") < src.index("self._capped_cell(cell, slot_start")


def test_cap_off_when_zero():
    assert G.Generator.cell_cap == 0 and G.Generator.normal_cap == 0 and G.Generator.cap_targets is None
    assert "if self.cell_cap and cap" in inspect.getsource(G.Generator)


def _extra_src():
    return inspect.getsource(P.PemdbGen._extra_drafts) if hasattr(P.PemdbGen, "_extra_drafts") else inspect.getsource(P)


def test_extra_tau_is_not_counted_paging_answer_is_normal_crowd_is_scenario():
    """추가 가입자: TAU 는 상한에 안 센다(skip) · 페이징 응답(4)은 평소 상한(normal) · 응답 없음(6)은 안 센다 ·
    몰림 장애로 데려온 사람은 TAU 가 아니라 3·4 서비스 요청이고 시나리오 호(scenario)다"""
    src = inspect.getsource(P)
    assert re.search(r'ct = TAU_CALL_TYPE\s*\n\s*cap = "skip"', src)
    assert "ct, cap = MT_SERVICE_CALL_TYPE, \"normal\"" in src
    assert re.search(r'else:\s*\n\s*ct = PAGING_CALL_TYPE', src)         # 6 은 cap 이 skip 그대로
    assert re.search(r'if j in crowd_x:.*?ct = "3" if mr\.random\(\) < self\._mo_share\(\) else MT_SERVICE_CALL_TYPE\s*\n\s*cap = "scenario"', src, re.S)
    assert (P.MT_SERVICE_CALL_TYPE, P.PAGING_CALL_TYPE, P.TAU_CALL_TYPE) == ("4", "6", "5")


def test_crowd_calls_are_3_and_4_with_the_measured_ratio():
    class D:
        call_types = ["3", "4", "5"]
        call_type_w = [30.0, 10.0, 60.0]
    me = SimpleNamespace(dist=D())
    assert abs(P.PemdbGen._mo_share(me) - 0.75) < 1e-9
    D.call_types = ["5"]; D.call_type_w = [1.0]
    me = SimpleNamespace(dist=D())
    assert P.PemdbGen._mo_share(me) == 0.5                           # 분포에 둘 다 없으면 반반


# ── 5: 걸러진 셀은 어디서도 안 뽑힘 — 배선 ───────────────────────────────────
def test_pick_runs_before_standby_removal_and_feeds_all_lists():
    src = inspect.getsource(P.PemdbGen.__init__)
    i_pick = src.index("CP.pick(cells")
    i_off = src.index("off = set(shift.all_standby)")
    assert i_pick < i_off, "소등 eNB 를 떼기 전에 골라야 보호 목록이 맞다"
    # 고른 결과가 `cells` 를 덮어써서 이후 모든 목록의 바탕이 된다
    assert re.search(r"cells,\s*rep\s*=\s*CP\.pick\(cells", src)
    # 이후 자리가 원본 목록을 다시 읽지 않는다
    assert "self.cells" in src


def test_protect_includes_route_and_standby():
    src = inspect.getsource(P.PemdbGen.__init__)
    assert re.search(r"protect\s*=\s*\{[^}]*shift\.all_standby", src)
    assert re.search(r"protect\s*\|=\s*_route_cell_keys\(", src)
    assert hasattr(P, "_route_cell_keys")


def test_disabled_wiring_untouched():
    src = inspect.getsource(P.PemdbGen.__init__)
    assert 'if self.cell_pick["enabled"]:' in src
    assert 'self.cell_pick["enabled"] and int(self.cell_pick["cell_user_cap"] or 0) > 0' in src


def test_cli_passes_cell_pick_in_all_three_builders():
    import datagen.cli as cli
    src = inspect.getsource(cli)
    assert src.count("cell_pick=pem.get(\"cell_pick\")") == 3


def _yaml():
    import pathlib
    import yaml
    return yaml.safe_load((pathlib.Path(__file__).resolve().parents[1] / "config" / "datagen.yaml").read_text())["pemdb1"]


def test_yaml_defaults():
    cp = _yaml()["cell_pick"]
    assert cp["enabled"] is True
    # 1·2단계는 껐다 — 셀 마스터에서 이미 지웠고 켜면 2,535 가 깨진다(12-09 저녁)
    assert cp["ta_max_km"] == 0 and cp["max_cells_per_site"] == 0 and cp["site_m"] == 30
    assert cp["cell_user_cap"] == 200 and cp["normal_cap"] == 150 and cp["cap_spill_max"] > 0
    assert cp["tau_outer_share"] == 0                       # TAU 는 생성 셀 전체에 고르게
    assert cp["crowd_base_max"] == 100
    assert len(cp["core_gu"]) == 17                          # 기본 콜도 17구 전체
    assert "protect" not in cp                               # 보호 셀(길 · 소등 eNB)은 코드 고정


def test_extra_subscribers_half_tau_half_paging_once_a_minute():
    pg = _yaml()
    assert pg["extra_paging_share"] == 0.5
    assert list(pg["extra_beat_sec"]) == [60, 60]


def test_extra_paging_share_and_beat_floor_in_constructor():
    src = inspect.getsource(P.PemdbGen.__init__)
    assert re.search(r"extra_paging_share = max\(0\.0, min\(1\.0, float\(extra_paging_share", src)
    assert "_lo = max(60, int(_lo))" in src                   # 60 아래는 60 으로 — 한 분에 한 건만 꺼내므로


def _beat_self(n, lo=60, hi=60):
    subs = [SimpleNamespace(imsi=f"44010{i:010d}") for i in range(n)]
    return SimpleNamespace(extra_subs=subs, extra_beat_sec=(lo, hi), _beat=None)


def test_each_extra_subscriber_emits_exactly_one_record_every_minute():
    me = _beat_self(500)
    for m in range(5):
        got = P.PemdbGen._extra_beat(me, 1_800_000_000 + 60 * m, 500)
        assert len(got) == 500 and sorted(got) == list(range(500))


def test_old_60_to_120_gives_about_0_69_per_person():
    me = _beat_self(3000, 60, 120)
    tot = sum(len(P.PemdbGen._extra_beat(me, 1_800_000_000 + 60 * m, 3000)) for m in range(10))
    assert 0.62 < tot / 3000 / 10 < 0.76


def test_beat_is_deterministic_per_person():
    a = P.PemdbGen._extra_beat(_beat_self(200), 1_800_000_060, 200)
    b = P.PemdbGen._extra_beat(_beat_self(200), 1_800_000_060, 200)
    assert a == b


def test_replicate_aware_caps_37_and_50_at_k4():
    """복제 배수 4 에서 평시 150 → 37 · 장애 200 → 50 (복제 전 상한을 배수로 나눈다)"""
    cells = [C("a")] + [C(f"t{i}") for i in range(80)]
    tg = [list(range(1, 81))] + [[] for _ in range(80)]
    g = _gen(cells, 200, tg, normal=150)
    g.rep_k = 4
    got = [_cap(g, cells[0]).cell_key for _ in range(37)]
    assert got == ["a"] * 37
    assert _cap(g, cells[0]).cell_key != "a"                       # 38번째 평소 호는 넘어간다
    g = _gen(cells, 200, tg, normal=150)
    g.rep_k = 4
    got = [_cap(g, cells[0], scenario=True).cell_key for _ in range(50)]
    assert got == ["a"] * 50 and _cap(g, cells[0], scenario=True).cell_key != "a"


def test_replicate_k1_keeps_150_and_200_and_missing_k_means_1():
    cells = [C("a"), C("b")]
    g = _gen(cells, 200, [[1], []], normal=150)
    assert [_cap(g, cells[0]).cell_key for _ in range(150)] == ["a"] * 150 and _cap(g, cells[0]).cell_key == "b"
    assert not hasattr(g, "rep_k")                                  # 가짜 생성기에 값이 없어도 1 로 본다
    assert G.Generator.rep_k == 1


def test_cmd_run_feeds_replicate_k_each_minute():
    import datagen.cli as cli
    assert "gen.gen.rep_k = max(1, int(writer.replicator.k or 1))" in inspect.getsource(cli)
