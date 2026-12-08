"""복제기 셀 묶음(`cell_group`) — 쌍둥이는 시군구 · NR 가능 여부 · 장비가 같은 셀로만 오간다 (12-08)

복제 ×3 구간에 가짜 「NR 연결률 하락」이 열렸다 — NR 가능 여부는 eNB 에 고정인데 쌍둥이가 시군구 안 아무 셀로나 갔기 때문이다.
"""
from types import SimpleNamespace as NS

import polars as pl

from datagen import replicate as R


def _nr_on(enb: str) -> bool:
    return int(enb) % 2 == 0          # 짝수 eNB 만 NR 가능 (시험용 고정 규칙)


def _cells(n_enb=16, per=3, sgg="A", sgw="S1", base=1000):
    return [NS(enb_id=str(base + e), cell_id=str(c), tac=f"T{e % 3}", adm_sgg_cd=sgg,
               mme_id="M1", sgw_id=sgw, pgw_id="P1", ims_pgw_id="I1")
            for e in range(n_enb) for c in range(per)]


def _group_of(cells, nr_on=_nr_on):
    return {(c.enb_id, c.cell_id): R.cell_group(c, nr_on) for c in cells}


def test_every_twin_pair_stays_in_one_group():
    cells = _cells() + _cells(8, 2, sgg="B", sgw="S2", base=2000)
    r = R.Replicator(cells, 3, 1000, nr_on=_nr_on)
    g = _group_of(cells)
    m = r.cmap.to_dicts()
    assert m
    for row in m:
        assert g[(row["ENB"], row["CELL"])] == g[(row["ENB2"], row["CELL2"])], row


def test_nr_capability_is_preserved_by_every_twin_move():
    """NR 가능 셀의 쌍둥이는 NR 가능 셀로, NR 불가 셀의 쌍둥이는 NR 불가 셀로 — 5G 연결 비율이 씨앗과 같다"""
    cells = _cells()
    r = R.Replicator(cells, 3, 1000, nr_on=_nr_on)
    moved = r.cmap
    assert moved.height
    for row in moved.to_dicts():
        assert _nr_on(row["ENB"]) == _nr_on(row["ENB2"]), row
    # 씨앗 대비 쌍둥이 셀 분포 — NR 가능 셀로 들어간 쌍둥이의 몫이 씨앗의 NR 가능 몫과 같다
    seed_share = sum(_nr_on(c.enb_id) for c in cells) / len(cells)
    twin_share = sum(_nr_on(e) for e in moved["ENB2"].to_list()) / moved.height
    assert abs(seed_share - twin_share) < 1e-9


def test_without_nr_on_the_old_mixing_would_cross_nr():
    """열쇠에서 NR 을 빼면(옛 동작) 같은 데이터에서 NR 경계를 넘는 짝이 실제로 생긴다 — 위 시험이 의미가 있다는 증거"""
    cells = _cells()
    r = R.Replicator(cells, 3, 1000, nr_on=None)
    crossed = [1 for row in r.cmap.to_dicts() if _nr_on(row["ENB"]) != _nr_on(row["ENB2"])]
    assert crossed


def test_reassign_rebuilds_map_once_and_moves_cell_to_new_group():
    cells = _cells()
    r = R.Replicator(cells, 3, 1000, nr_on=_nr_on)
    assert r.refresh() is False                       # 장비가 그대로면 다시 만들지 않는다
    target = cells[0]
    target.sgw_id = "S9"                              # 재배정이 셀의 SGW 를 바꿨다
    assert r.refresh() is True
    assert r.refresh() is False                       # 한 번 더 부르면 그대로
    g = _group_of(cells)
    key = (target.enb_id, target.cell_id)
    # 새 SGW 묶음에 이 셀 하나뿐 — 제자리(자기 자신)로 남는다
    mine = r.cmap.filter((pl.col("ENB") == key[0]) & (pl.col("CELL") == key[1])).to_dicts()
    assert mine and all((x["ENB2"], x["CELL2"]) == key for x in mine)
    # 다른 셀의 쌍둥이는 이 셀(S9)로 오지 않는다
    for row in r.cmap.to_dicts():
        if (row["ENB"], row["CELL"]) != key:
            assert (row["ENB2"], row["CELL2"]) != key
            assert g[(row["ENB"], row["CELL"])] == g[(row["ENB2"], row["CELL2"])]


def test_unknown_sgg_cells_stay_in_place():
    cells = _cells(4, 2, sgg="")
    r = R.Replicator(cells, 3, 1000, nr_on=_nr_on)
    for row in r.cmap.to_dicts():
        assert (row["ENB"], row["CELL"]) == (row["ENB2"], row["CELL2"])
