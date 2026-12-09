"""복제기 — 앱 섞기 끄기(`pemdb1.replicate_app_mix`) · 지난 분 범위 기록 교체(`pemdb1.replicate_lag_fresh`) (12-10)

F-962(16. 특정 사이트 문제): 장애가 켜지는 분에 같은 분류의 다른 앱 세션이 1/3 로 줄고 실패율이 3배로 뛰었다(분류 고정 + 앱 섞기).
F-961(1. 퇴근길 역 앞 속도 저하): 1분 돌고 취소된 14번(기종 대상)의 접속 실패가 쌍둥이로 세 분 더 나왔다. 작은 가짜 표로 본다.
"""
from datetime import datetime, timedelta

import polars as pl

from datagen import replicate as R
from test_replicate_cell_group_1208 import _cells, _nr_on

T0 = datetime(2026, 12, 10, 4, 0)
K = 4
BIG, SMALL = "3001", ["3101", "3102", "3103", "3104", "3105"]


def _rep(k=K, **kw):
    return R.Replicator(_cells(), k, 1000, nr_on=_nr_on, **kw)


def _http(t, big=300, small=20):
    ids = [BIG] * big + [a for a in SMALL for _ in range(small)]
    n = len(ids)
    return pl.DataFrame({"EVENT_TIME": [t] * n, "ENB_ID": ["1000"] * n, "CELL_ID": ["0"] * n,
                         "APP_ID": ids, "APP_GROUP_CODE": ["G1"] * n, "SESSION_ID": [f"s{i:06d}" for i in range(n)],
                         "IMSI": [f"4401001{i:08d}" for i in range(n)], "VENDOR": ["V"] * n, "MODEL": ["M"] * n,
                         "IMEI": ["35000000000000" + str(i % 10) for i in range(n)],
                         "REQUEST_TIME": [str(t.timestamp() + 5)] * n, "RESPONSE_TIME": [str(t.timestamp() + 6)] * n})


def _minute(r, i, scope=None):
    r.set_scope(scope or R.Scope())
    return pl.concat(list(r.iter_uplane("http", _http(T0 + timedelta(minutes=i)))))


def _per_app(df):
    return {a: n for a, n in df.group_by("APP_ID").len().iter_rows()}


# ── 앱 섞기 끄기 ───────────────────────────────────────────────────────────────

def test_other_apps_keep_their_volume_when_a_target_app_fault_turns_on():
    """장애를 켠 분(분류 전체가 범위)에도 같은 분류 작은 앱의 행 수는 평소와 같다 — 씨앗 × K"""
    r = _rep()
    for i in range(2):
        normal = _per_app(_minute(r, i))
    r2 = _rep()
    for i in range(2):
        hit = _per_app(_minute(r2, i, R.Scope(apps={BIG}, groups={"G1"})) if i == 1 else _minute(r2, i))
    assert all(hit[a] == normal[a] == 20 * K for a in SMALL), (normal, hit)
    assert hit[BIG] == normal[BIG] == 300 * K


def test_twins_keep_the_seed_app_so_the_target_app_never_spreads():
    r = _rep()
    out = _per_app(_minute(r, 0))
    assert out[BIG] == 300 * K and all(out[a] == 20 * K for a in SMALL)


def test_the_old_mixing_still_exists_behind_the_switch_and_reproduces_the_drop():
    """켜면 옛 동작 — 분류 전체를 고정한 분에 작은 앱이 빌려 오던 몫을 잃는다(F-962 재현)"""
    r, r2 = _rep(app_mix=True), _rep(app_mix=True)
    normal = _per_app(_minute(r, 0))
    hit = _per_app(_minute(r2, 0, R.Scope(apps={BIG}, groups={"G1"})))
    assert sum(hit[a] for a in SMALL) < sum(normal[a] for a in SMALL)
    assert all(hit[a] == 20 * K for a in SMALL) and any(normal[a] > 20 * K for a in SMALL)


def test_normal_minute_total_is_unchanged_by_turning_mixing_off():
    a = _minute(_rep(app_mix=True), 0).height
    b = _minute(_rep(app_mix=False), 0).height
    assert a == b == (300 + 100) * K


def test_defaults_are_mix_off_and_fresh_on():
    r = R.Replicator(_cells(), K, 1000)
    assert r.app_mix is False and r.lag_fresh is True


# ── 취소 · 끝난 장애는 다음 분부터 복제되지 않는다 ─────────────────────────────

def _calls(t, fail_model_rows, fail=1):
    n_f, n = fail_model_rows, fail_model_rows + 100
    return pl.DataFrame({"EVENT_TIME": [t] * n, "FIRST_ENB_ID": ["1000"] * n, "FIRST_CELL_ID": ["0"] * n,
                         "IMSI": [f"4401001{i:08d}" for i in range(n)],
                         "VENDOR": ["V"] * n, "MODEL": ["A2HT"] * n_f + ["M"] * 100,
                         "IMEI": ["35000000000000" + str(i % 10) for i in range(n)],
                         "FAIL": [fail] * n_f + [0] * 100,
                         "CALL_START_TIME": [str(t.timestamp() + 5)] * n, "CALL_END_TIME": [str(t.timestamp() + 6)] * n})


def _cp(r, i, fail, scope):
    r.set_scope(scope)
    return pl.concat(list(r.iter_cplane(_calls(T0 + timedelta(minutes=i), 30, fail))))


def _fails(df):
    return int(df.get_column("FAIL").sum())


_ON = R.Scope(models={("V", "A2HT")})


def test_a_cancelled_fault_does_not_replay_its_failures_from_the_next_minute():
    r = _rep(lag_fresh=True)
    _cp(r, 0, 1, _ON)                           # 1분 돈 장애
    nxt = _cp(r, 1, 0, R.Scope())               # 취소 — 범위가 비고 씨앗의 실패는 0
    assert _fails(nxt) == 0


def test_the_old_behaviour_replayed_them_behind_the_switch():
    r = _rep(lag_fresh=False)
    _cp(r, 0, 1, _ON)
    assert _fails(_cp(r, 1, 0, R.Scope())) > 0


def test_a_fault_that_turns_on_is_not_thinned_by_the_previous_minute():
    """켜진 분에 모든 쌍둥이가 장애 모습 — 지난 분(장애 전) 기록이 섞여 묽어지지 않는다"""
    r = _rep(lag_fresh=True)
    _cp(r, 0, 0, R.Scope())
    on = _cp(r, 1, 1, _ON)
    assert _fails(on) == 30 * K


def test_the_thinning_existed_before_behind_the_switch():
    r = _rep(lag_fresh=False)
    _cp(r, 0, 0, R.Scope())
    assert _fails(_cp(r, 1, 1, _ON)) < 30 * K


def test_scope_history_is_kept_only_for_k_minutes():
    r = _rep(k=3)
    for i in range(8):
        _cp(r, i, 0, R.Scope())
    assert len(r._scopes) <= 3


def test_no_fault_at_all_is_identical_with_the_switch_on_and_off():
    a, b = _rep(lag_fresh=True), _rep(lag_fresh=False)
    for i in range(3):
        x, y = _cp(a, i, 0, R.Scope()), _cp(b, i, 0, R.Scope())
        assert x.height == y.height == (130) * K
        assert sorted(x.get_column("IMSI").to_list()) == sorted(y.get_column("IMSI").to_list())


def test_scope_mask_ignores_columns_the_series_does_not_have():
    sc = R.Scope(cells={"1000-0"}, models={("V", "M")}, apps={"3001"}, groups={"G1"}, hosts={"x.example"})
    df = pl.DataFrame({"EVENT_TIME": [T0], "FOO": [1]})
    assert df.filter(R.Replicator._scope_mask(df.columns, sc)).height == 0      # 없는 칸은 건너뛴다(오류 없음)
    assert df.filter(R.Replicator._scope_mask(df.columns, None)).height == 0


# ── 범위 마스크 — 차원마다 맞는 기록만 고른다 ────────────────────────────────────

def _mask_frame():
    return pl.DataFrame({
        "ENB_ID": ["1", "2", "3", "4", "5"], "CELL_ID": ["0"] * 5,
        "VENDOR": ["V", "V", "V", "W", "V"], "MODEL": ["A", "B", "A", "A", "A"],
        "APP_ID": ["3001", "3002", "3003", "3001", "3009"], "APP_GROUP_CODE": ["G1", "G1", "G2", "G9", "G1"],
        "HOST": ["a.example", "x.test", "b.example", "c.test", "d.test"]})


def _sel(sc):
    df = _mask_frame()
    return df.filter(R.Replicator._scope_mask(df.columns, sc)).get_column("ENB_ID").to_list()


def test_scope_mask_picks_rows_by_each_dimension():
    assert _sel(R.Scope(cells={"2-0", "5-0"})) == ["2", "5"]
    assert _sel(R.Scope(models={("V", "A")})) == ["1", "3", "5"]                # 제조사까지 같아야 한다(W/A 는 아니다)
    assert _sel(R.Scope(apps={"3001"})) == ["1", "4"]
    assert _sel(R.Scope(groups={"G2"})) == ["3"]
    assert _sel(R.Scope(hosts={".example"})) == ["1", "3"]
    assert _sel(R.Scope()) == []


def test_scope_mask_is_the_union_of_dimensions():
    assert _sel(R.Scope(cells={"2-0"}, apps={"3001"})) == ["1", "2", "4"]


# ── 설정값이 복제기에 그대로 닿는다 ─────────────────────────────────────────────

def _built(pem):
    from types import SimpleNamespace as NS
    from datagen import cli
    gen = NS(gen=NS(cells=_cells(), subs=[0] * 10), extra_subs=(), _nr_on=_nr_on)
    return cli._replicator(gen, pem, 4)


def test_cli_passes_the_defaults_mix_off_and_fresh_on_when_unset():
    r = _built({})
    assert r.app_mix is False and r.lag_fresh is True


def test_cli_passes_the_switches_through():
    r = _built({"replicate_app_mix": True, "replicate_lag_fresh": False})
    assert r.app_mix is True and r.lag_fresh is False


def test_config_file_ships_the_defaults():
    import yaml
    from pathlib import Path
    c = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "datagen.yaml").read_text(encoding="utf-8"))
    assert c["pemdb1"]["replicate_app_mix"] is False and c["pemdb1"]["replicate_lag_fresh"] is True
