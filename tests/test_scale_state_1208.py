"""생성 규모 바꾸기(`cli._ScaleState` · 12-08) — 배수 서서히/바로와 판정 보류 끝 시각.

설정 저장소(`control.get_config`)는 가짜 사전으로 대신한다. 보류는 「이상 0건」이 아니라 corr 이 판정을 쉬는 표시다."""
from datetime import datetime, timedelta

from datagen import cli

T0 = datetime(2026, 12, 8, 23, 50)
SCALE = (100, 0)


def _state(monkeypatch, k0=1):
    cfg = {}
    monkeypatch.setattr(cli.control, "get_config", lambda conn, key, default=None: cfg.get(key, default))
    return cli._ScaleState(k0), cfg


def _run(st, minutes, start=T0, k_default=1):
    return [st.step(None, start + timedelta(minutes=i), k_default, SCALE) for i in range(minutes)]


def test_ramp_rises_by_whole_steps_and_never_goes_back(monkeypatch):
    st, cfg = _state(monkeypatch)
    cfg.update(replicate_k="10", replicate_ramp_min="5")
    ks = [k for k, _ in _run(st, 7)]
    assert ks[:5] == [3, 5, 6, 8, 10]                  # 5분에 걸쳐 고르게
    assert all(isinstance(k, int) for k in ks)
    assert ks == sorted(ks) and ks[4:] == [10, 10, 10]  # 단조 증가, 목표에서 멈춘다


def test_hold_ends_ten_minutes_after_the_last_change(monkeypatch):
    st, cfg = _state(monkeypatch)
    cfg.update(replicate_k="10", replicate_ramp_min="5")
    _run(st, 5)                                         # 마지막 변경 = 23:54
    assert st.hold_until == datetime(2026, 12, 9, 0, 4)
    assert st.step(None, datetime(2026, 12, 9, 0, 4), 1, SCALE)[1] is True      # 그 분까지 보류
    assert st.step(None, datetime(2026, 12, 9, 0, 5), 1, SCALE)[1] is False


def test_immediate_change_applies_on_that_minute_and_extends_hold(monkeypatch):
    st, cfg = _state(monkeypatch, k0=10)
    ts = datetime(2026, 12, 9, 0, 2)
    cfg.update(replicate_k="3", replicate_ramp_min="0")
    k, hold = st.step(None, ts, 1, SCALE)
    assert (k, hold) == (3, True)
    assert st.hold_until == ts + timedelta(minutes=10)


def test_no_change_means_no_hold(monkeypatch):
    st, _ = _state(monkeypatch, k0=10)
    assert [h for _, h in _run(st, 5, k_default=10)] == [False] * 5


def test_load_percent_change_holds_without_ramping(monkeypatch):
    st, _ = _state(monkeypatch, k0=10)
    st.step(None, T0, 10, (100, 0))
    k, hold = st.step(None, T0 + timedelta(minutes=1), 10, (150, 0))
    assert k == 10 and hold is True


def test_hold_off_never_holds(monkeypatch):
    st, cfg = _state(monkeypatch)
    cfg.update(replicate_k="5", detect_hold_on="false")
    assert all(not h for _, h in _run(st, 3))
