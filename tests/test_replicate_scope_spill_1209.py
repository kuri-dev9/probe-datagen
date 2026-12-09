"""복제기 장애 범위 — 5G 불량처럼 기록만 바꾸는 장애가 주변 셀에 콜을 쌓지 않는다 (12-09 서버 1회차 F-935)

서버 ×4 에서 5G 접속 불량을 넣자 대상 셀과 같은 자리(0m) 셀 14개의 쌍둥이가 제자리에 쌓여 부하가 135 → 195 로 뛰었고,
넣지 않은 「통화 몰림」이 잡혔다. 고친 뒤 약속은 셋이다.
 ① 기록만 바꾸는 종류의 범위는 대상 셀·대상 eNB 뿐이다(1km 이웃 없음)
 ② 그때 범위 밖 모든 셀의 복제 뒤 콜 수는 장애가 없을 때와 같다 (씨앗 콜 수를 셀마다 다르게 두고 확인)
 ③ 콜을 옮겨 놓는 종류(행사장 몰림 · 기지국 혼잡 · 지진)는 1km 이웃까지 범위로 잡는 것이 이전과 같다
"""
from types import SimpleNamespace as NS

from datagen import replicate as R
from datagen import scenarios as S

K = 4


class _Sc:
    def __init__(self, kind, keys=(), enb=None):
        self.kind = kind
        self._keys = keys
        self.target = NS(cell_pairs=None, enb_id=enb, shift_to=None, vendor_model=None,
                         app_id=None, app_group=None, app_hosts=None, domain=None)

    def covers(self, minute):
        return True

    def active_cells(self, minute):
        return self._keys


def _cell(enb, cell, sgg="A"):
    return NS(enb_id=str(enb), cell_id=str(cell), cell_key=f"{enb}-{cell}", tac="T1", adm_sgg_cd=sgg,
              mme_id="M1", sgw_id="S1", pgw_id="P1", ims_pgw_id="I1")


def _world(n=30):
    """한 묶음(같은 구·장비)에 셀 n 개 — 인덱스 0~2 가 대상, 3~14 가 1km 이웃(`near_cells`)"""
    cells = [_cell(1000 + i, 0) for i in range(n)]
    near = {i: [j for j in range(3, 15)] for i in range(3)}
    return cells, near


def _pgen(cells, near, scenarios):
    idx = {c.cell_key: i for i, c in enumerate(cells)}
    gen = NS(cell_index=idx, cells=cells, scenarios=scenarios, near_cells=lambda i: near.get(i, ()))
    return NS(gen=gen, CROWD_KINDS=frozenset(("event_crowd",)))


def _scope(kind, n=30):
    cells, near = _world(n)
    keys = [cells[i].cell_key for i in range(3)]
    return cells, R.fault_scope(_pgen(cells, near, [_Sc(kind, keys)]), 10)


# -- ① 범위 --------------------------------------------------------------------

def test_record_only_kind_scope_is_target_cells_only():
    cells, sc = _scope("nsa_nr_leg")
    assert sc.cells == {cells[i].cell_key for i in range(3)}


def test_record_only_kind_is_not_registered_as_a_mover():
    movers = R._mover_kinds(NS(CROWD_KINDS=frozenset(("event_crowd",))))
    assert "nsa_nr_leg" not in movers


def test_record_only_target_enb_still_covers_all_its_cells():
    cells = [_cell(1000 + i // 2, i % 2) for i in range(10)]
    out = R.fault_scope(_pgen(cells, {}, [_Sc("nsa_nr_leg", (), enb=1001)]), 10)
    assert out.cells == {"1001-0", "1001-1"}


# -- ③ 옮기는 종류는 이전과 같다 -------------------------------------------------------

def test_mover_kinds_come_from_registries_not_a_hand_list():
    movers = R._mover_kinds(NS(CROWD_KINDS=frozenset(("event_crowd",))))
    assert set(S.BOOSTERS) <= movers and set(S.RELOCATORS) <= movers and "event_crowd" in movers
    assert {"ran_congestion", "earthquake"} <= movers


def test_mover_kinds_scope_includes_near_cells_as_before():
    for kind in ("event_crowd", "ran_congestion", "earthquake"):
        cells, sc = _scope(kind)
        want = {cells[i].cell_key for i in range(15)}       # 대상 3 + 이웃 12
        assert sc.cells == want, kind


def test_mixed_faults_spread_only_from_the_mover_targets():
    cells, near = _world()
    near = {0: [5, 6], 3: [20, 21]}
    scs = [_Sc("event_crowd", ["1000-0"]), _Sc("nsa_nr_leg", ["1003-0"])]
    out = R.fault_scope(_pgen(cells, near, scs), 10)
    assert out.cells == {"1000-0", "1005-0", "1006-0", "1003-0"}        # 5G 불량 쪽 이웃 20·21 은 없다


# -- ② 범위 밖 셀의 콜 수는 장애가 없을 때와 같다 ----------------------------------------------

def _loads(r, seed, scope_cells):
    """씨앗 콜(셀마다 다른 수)을 ×K 로 펼친 뒤 셀별 콜 수 — 범위 안 셀의 쌍둥이는 제자리, 범위로 가는 쌍둥이는 막는다(`_cells`)"""
    r.scope.cells = set(scope_cells)
    load = dict(seed)                                            # k=0 원본은 제자리
    for e, c, k, e2, c2, _t in r._scoped_cmap().iter_rows():
        o, d = f"{e}-{c}", f"{e2}-{c2}"
        dst = o if o in scope_cells or d in scope_cells else d
        load[dst] += seed[o]
    return load


def test_cells_outside_scope_keep_their_normal_load():
    """씨앗 콜이 같은 셀끼리 비교 — 장애가 없을 때와 범위 밖 모든 셀의 콜 수가 같다(씨앗 1 이면 K 건씩)"""
    cells, _ = _world()
    seed = {c.cell_key: 100 for c in cells}
    r = R.Replicator(cells, K, 1000)
    normal = _loads(r, seed, set())
    scope = {cells[i].cell_key for i in range(3)}
    hit = _loads(r, seed, scope)
    out = [k for k in seed if k not in scope]
    assert out and all(hit[k] == normal[k] == K * 100 for k in out)


def test_every_outside_cell_receives_the_same_number_of_twins_as_normal():
    """씨앗이 셀마다 달라도 쌍둥이를 받는 **개수**는 평소와 같다 — 한 셀이 두 번 받거나 못 받는 일이 없다(옛 동작은 이웃에 몰렸다)"""
    cells, _ = _world()
    r = R.Replicator(cells, K, 1000)
    scope = {cells[i].cell_key for i in range(3)}
    r.scope.cells = set(scope)
    got = {c.cell_key: 0 for c in cells}
    for e, c, k, e2, c2, _t in r._scoped_cmap().iter_rows():
        o, d = f"{e}-{c}", f"{e2}-{c2}"
        got[o if o in scope else d] += 1
    assert all(got[k] == K - 1 for k in got if k not in scope)


def test_cells_outside_scope_stay_normal_for_a_wider_scope_too():
    """대상 3 + 같은 자리 이웃 12 를 범위로 잡아도(옮기는 종류) 범위 밖 셀의 몫은 K 배로 맞는다 — 합이 보존된다"""
    cells, _ = _world()
    seed = {c.cell_key: 100 + 37 * (i % 7) + i for i, c in enumerate(cells)}
    r = R.Replicator(cells, K, 1000)
    scope = {cells[i].cell_key for i in range(15)}
    hit = _loads(r, seed, scope)
    assert sum(hit.values()) == K * sum(seed.values())
    assert not any(c in scope and hit[c] < K * seed[c] for c in hit)             # 범위 안 셀은 자기 콜 ×K 이상


def test_blocked_twins_never_land_in_scope_cells():
    cells, _ = _world()
    r = R.Replicator(cells, K, 1000)
    scope = {cells[i].cell_key for i in range(3)}
    r.scope.cells = set(scope)
    for e, c, k, e2, c2, _t in r._scoped_cmap().iter_rows():
        if f"{e}-{c}" not in scope:
            assert f"{e2}-{c2}" not in scope, (e, c, k)


def test_empty_scope_map_is_identical_to_the_plain_map():
    cells, _ = _world()
    r = R.Replicator(cells, K, 1000)
    r.scope.cells = set()
    assert r._scoped_cmap().equals(r.cmap)


def test_scoped_map_does_not_move_unrelated_twins():
    """범위와 무관한 쌍둥이(원래도 범위로 안 가는 것)는 하나도 움직이지 않는다"""
    cells, _ = _world()
    r = R.Replicator(cells, K, 1000)
    scope = {cells[i].cell_key for i in range(3)}
    r.scope.cells = set(scope)
    old = {(e, c, k): (e2, c2) for e, c, k, e2, c2, _t in r.cmap.iter_rows()}
    new = {(e, c, k): (e2, c2) for e, c, k, e2, c2, _t in r._scoped_cmap().iter_rows()}
    for key, dst in old.items():
        if f"{key[0]}-{key[1]}" not in scope and f"{dst[0]}-{dst[1]}" not in scope:
            assert new[key] == dst, key


def test_scoped_map_is_cached_per_scope_and_rebuilt_when_scope_changes():
    cells, _ = _world()
    r = R.Replicator(cells, K, 1000)
    r.scope.cells = {cells[0].cell_key}
    a = r._scoped_cmap()
    assert r._scoped_cmap() is a
    r.scope.cells = {cells[1].cell_key}
    assert r._scoped_cmap() is not a


def test_whole_group_in_scope_falls_back_to_staying_in_place():
    cells = [_cell(1000 + i, 0) for i in range(3)]
    r = R.Replicator(cells, K, 1000)
    r.scope.cells = {c.cell_key for c in cells}
    for e, c, k, e2, c2, _t in r._scoped_cmap().iter_rows():
        assert f"{e2}-{c2}" in r.scope.cells          # 갈 곳이 없으면 멈추지 않고 대응표를 돌려준다(거름이 막는다)
