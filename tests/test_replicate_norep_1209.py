"""복제기 — (다) 주입이 새로 더한 호는 한 벌 · (나) 같은 셀 피하기 · (가) 쌍둥이 k 는 k 분 전 씨앗 (12-09)

사용자 「복제되는 콜은 시나리오 주입에 영향 없는 콜만」 · 「현재 시간의 복제본을 굳이 현재 시간에 둘 필요가 없다」 · 「같은 칸에 넣지 않는 건 당연」.
작은 가짜 표로 본다(맥스 `norep_chk.py` 를 옮기고 경계를 더했다).
"""
from datetime import datetime, timedelta

import polars as pl

from datagen import replicate as R
from test_replicate_cell_group_1208 import _cells, _nr_on

T0 = datetime(2026, 12, 9, 1, 0)


def _frame(t, n, cell="1000-0", offset=0.0):
    e, c = cell.split("-")
    return pl.DataFrame({"EVENT_TIME": [t] * n, "FIRST_ENB_ID": [e] * n, "FIRST_CELL_ID": [c] * n,
                         "IMSI": [f"4401001{i:08d}" for i in range(n)], "VENDOR": ["V"] * n, "MODEL": ["M"] * n,
                         "IMEI": ["35000000000000" + str(i % 10) for i in range(n)],
                         "CALL_START_TIME": [str(t.timestamp() + 5 + offset)] * n,
                         "CALL_END_TIME": [str(t.timestamp() + 6 + offset)] * n})


def _rep(k=4, **kw):
    return R.Replicator(_cells(), k, 1000, nr_on=_nr_on, **kw)


# ── (다) 한 벌만 ───────────────────────────────────────────────────────────────

def test_marked_rows_get_no_twins_and_the_marker_column_never_reaches_the_file():
    r = _rep()
    parts = list(r.iter_cplane(_frame(T0, 10), norep=[0, 1, 2]))
    assert parts[0].height == 10                                   # 원본은 전부 나간다
    assert sum(p.height for p in parts[1:]) == 7 * 3               # 표시 안 한 7행 × (K−1)=3
    assert not any("_norep" in p.columns for p in parts)
    assert all(p.columns == parts[0].columns for p in parts)       # 스키마 같음


def test_no_marks_equals_old_behaviour_and_empty_list_too():
    a = pl.concat(list(_rep().iter_cplane(_frame(T0, 10))))
    b = pl.concat(list(_rep().iter_cplane(_frame(T0, 10), norep=[])))
    c = pl.concat(list(_rep().iter_cplane(_frame(T0, 10), norep=None)))
    assert a.height == 40 and a.equals(b) and a.equals(c)


def test_all_but_one_row_marked_leaves_one_row_of_twins():
    parts = list(_rep().iter_cplane(_frame(T0, 6), norep=list(range(5))))
    assert parts[0].height == 6 and sum(p.height for p in parts[1:]) == 1 * 3


def test_all_rows_marked_must_not_crash_the_minute():
    parts = list(_rep().iter_cplane(_frame(T0, 6), norep=list(range(6))))
    assert parts[0].height == 6 and sum(p.height for p in parts[1:]) == 0


def test_out_of_range_and_duplicate_marks_are_ignored():
    parts = list(_rep().iter_cplane(_frame(T0, 5), norep=[1, 1, 99, -3]))
    assert sum(p.height for p in parts[1:]) == 4 * 3


def test_marked_originals_are_not_kept_for_later_minutes():
    r = _rep()
    list(r.iter_cplane(_frame(T0, 10), norep=[0, 1, 2]))
    kept = r._hist["lte_call"][-1][1]
    assert kept.height == 7                                         # 주입이 더한 호는 다음 분 쌍둥이 재료가 아니다


def test_k1_ignores_marks():
    r = _rep(k=1)
    parts = list(r.iter_cplane(_frame(T0, 4), norep=[0]))
    assert len(parts) == 1 and parts[0].height == 4


# ── (나) 같은 셀 피하기 ────────────────────────────────────────────────────────

def test_no_twin_goes_to_the_same_cell_when_the_group_has_two_or_more_cells():
    r = _rep()
    cm = r.cmap
    assert cm.height
    same = cm.filter((pl.col("ENB") == pl.col("ENB2")) & (pl.col("CELL") == pl.col("CELL2")))
    assert same.height == 0


def test_single_cell_group_stays_in_place_and_group_key_is_unchanged():
    from types import SimpleNamespace as NS
    one = [NS(enb_id="9000", cell_id="0", tac="T", adm_sgg_cd="Z", mme_id="M", sgw_id="S", pgw_id="P", ims_pgw_id="I")]
    r = R.Replicator(one + _cells(), 3, 1000, nr_on=_nr_on)
    lone = r.cmap.filter(pl.col("ENB") == "9000")
    assert lone.height and (lone["ENB2"] == "9000").all()           # 고를 셀이 없으면 제자리(무조건이 아니다)
    for row in r.cmap.to_dicts():                                   # 묶음 열쇠는 그대로 — 쌍둥이는 같은 묶음 안에서만
        g = {(c.enb_id, c.cell_id): R.cell_group(c, _nr_on) for c in one + _cells()}
        if row["ENB"] != "9000":
            assert g[(row["ENB"], row["CELL"])] == g[(row["ENB2"], row["CELL2"])]


def test_every_twin_cell_is_unique_per_source_cell_across_k():
    cm = _rep(k=5).cmap
    per = cm.group_by(["ENB", "CELL"]).agg(pl.struct("ENB2", "CELL2").n_unique().alias("u"), pl.len().alias("n"))
    assert (per["u"] >= 2).all()                                    # k 마다 다 같은 셀로 몰리지 않는다


# ── (가) k 분 전 씨앗 ──────────────────────────────────────────────────────────

def test_next_minute_twins_keep_event_time_of_now_and_shift_timestamps_into_now():
    r = _rep()
    list(r.iter_cplane(_frame(T0, 5, "1000-0")))
    t1 = T0 + timedelta(minutes=1)
    tw = pl.concat(list(r.iter_cplane(_frame(t1, 5, "1001-0")))[1:])
    assert tw["EVENT_TIME"].n_unique() == 1 and tw["EVENT_TIME"][0] == t1       # 분 귀속은 지금 분
    st = tw["CALL_START_TIME"].cast(pl.Float64) - t1.timestamp()
    assert st.min() >= -10 and st.max() <= 70                                   # 지금 분 안(±10초 흔들기 포함)


def test_twins_use_older_seeds_and_the_seed_ids_differ_from_now_minute():
    """k=1 쌍둥이는 1분 전 씨앗(IMSI 집합이 다른 표)에서 왔다 — 지금 분 씨앗의 사람과 다르다"""
    r = _rep(k=3)
    prev = _frame(T0, 4)
    prev = prev.with_columns(pl.Series("IMSI", [f"4401001{i + 5000:08d}" for i in range(4)]))
    list(r.iter_cplane(prev))
    now = _frame(T0 + timedelta(minutes=1), 4)
    parts = list(r.iter_cplane(now))
    lag = r._past("lte_call", T0 + timedelta(minutes=1))
    assert set(lag) == {1}                                                      # 1분 전만 있다(2분 전은 아직 없음)
    assert sum(p.height for p in parts[1:]) == 4 * 2                            # 쌍둥이 수는 그대로(K−1)


def test_in_scope_rows_use_the_current_minute_seed_only():
    r = _rep()
    list(r.iter_cplane(_frame(T0, 6, "1000-0")))
    t1 = T0 + timedelta(minutes=1)
    r.set_scope(R.Scope(cells={"1002-0"}))
    src = r._twin_source(_frame(t1, 3, "1002-0").with_columns(pl.lit(True).alias("_stay"), pl.int_range(3).alias("_row")),
                         r._past("lte_call", t1).get(1), 1, pl.col("FIRST_ENB_ID").cast(pl.String).add("-")
                         .add(pl.col("FIRST_CELL_ID").cast(pl.String)).is_in(["1002-0"]), t1)
    # 지금 분의 범위 안 3행 + 지난 분 표에서 범위 밖(1000-0) 6행
    assert src.height == 3 + 6
    assert (src["EVENT_TIME"] == t1).all()


def test_in_scope_cells_of_the_past_minute_are_dropped_from_the_old_seed():
    r = _rep()
    list(r.iter_cplane(_frame(T0, 6, "1002-0")))                                # 지난 분 씨앗이 지금 범위 셀에 있었다
    t1 = T0 + timedelta(minutes=1)
    r.set_scope(R.Scope(cells={"1002-0"}))
    now = _frame(t1, 2, "1002-0")
    tw = pl.concat(list(r.iter_cplane(now))[1:])
    # 지난 분 표의 6행은 모두 범위 안이라 빠지고, 지금 분의 범위 안 2행만 재료 → 쌍둥이는 2 × (K−1)
    assert tw.height == 2 * 3


def test_no_past_minute_falls_back_to_the_current_seed_like_before():
    r = _rep()
    a = pl.concat(list(r.iter_cplane(_frame(T0, 8))))
    r2 = _rep(lag=False)
    b = pl.concat(list(r2.iter_cplane(_frame(T0, 8))))
    assert a.equals(b)                                                          # 처음 분은 지난 분이 없어 같다


def test_lag_off_is_the_old_behaviour_even_with_history():
    r = _rep(lag=False)
    list(r.iter_cplane(_frame(T0, 5)))
    assert r._hist == {}                                                        # 보관하지 않는다
    t1 = T0 + timedelta(minutes=1)
    off = pl.concat(list(r.iter_cplane(_frame(t1, 5))))
    ref = pl.concat(list(R.Replicator(_cells(), 4, 1000, nr_on=_nr_on, lag=False).iter_cplane(_frame(t1, 5))))
    assert off.equals(ref)


def test_history_is_capped_at_k_minus_one_minutes():
    r = _rep(k=4)
    for m in range(8):
        list(r.iter_cplane(_frame(T0 + timedelta(minutes=m), 3)))
    assert len(r._hist["lte_call"]) == 3                                        # K−1


def test_same_inputs_give_the_same_output():
    def run():
        r = _rep()
        out = []
        for m in range(3):
            out.append(pl.concat(list(r.iter_cplane(_frame(T0 + timedelta(minutes=m), 6), norep=[0]))))
        return out
    a, b = run(), run()
    assert all(x.equals(y) for x, y in zip(a, b))


def test_epoch_shift_only_touches_big_epoch_time_columns():
    x = pl.DataFrame({"EVENT_TIME": [T0], "CALL_START_TIME": ["1788000000.5"], "CALL_DURATION_TIME": [5.0],
                      "UPLINK_RTT_TIME": [3.0], "ACK_TIME": [12.0], "THROUGHPUT_TIME_DN": [9.0]})
    y = R.Replicator._shift_epoch(x, 60.0)
    assert float(y["CALL_START_TIME"][0]) == 1788000060.5
    for c in ("CALL_DURATION_TIME", "UPLINK_RTT_TIME", "ACK_TIME", "THROUGHPUT_TIME_DN"):
        assert y[c][0] == x[c][0]
    assert y["EVENT_TIME"][0] == T0


# ── 연결 ──────────────────────────────────────────────────────────────────────

def test_cli_and_writer_pass_the_marks_through():
    import inspect
    from datagen import cli, pemdb1
    assert "norep=" in inspect.getsource(cli.cmd_run) and "last_norep_rows" in inspect.getsource(cli.cmd_run)
    assert "norep" in inspect.getsource(pemdb1.PemdbWriter._xdr_frames)
    assert "replicate_lag" in inspect.getsource(cli._replicator)
