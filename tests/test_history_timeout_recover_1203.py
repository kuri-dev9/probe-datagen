"""gen 의 「시간 초과 뒤 다시 요청」(`cli._history_timeout_recover` · 2026-12-03) — 맥스 수정 `a5e241b` · 에스터 시험.

21번 F-656: 복사 도중 web 이 다시 떠 원장 `CM_HIST_COPY` 에 행이 없었는데 시간 초과는 다시 보내지 않아 빠졌다. 이제 `history.repeat_after_min` 분 뒤
원장을 보고 **행이 없거나 RUNNING 이면 한 번만** 다시 보낸다. DB 도 네트워크도 쓰지 않는다(가짜 연결 · `urlopen` · 시계).
"""
from __future__ import annotations

import json
import urllib.request
from types import SimpleNamespace

import pytest

from datagen import cli

BODY = {"fault_id": 656, "cells": ["132154-14"], "start": "2026-12-03T15:51:00", "end": "2026-12-03T16:02:00", "offsets": [1]}
PEM = {"graphio_api": "http://web:8008", "history": {"repeat_after_min": 3}}


class _Cur:
    def __init__(self, rows, log):
        self.rows, self.log = rows, log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), list(params or [])))

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows=()):
        self.rows, self.log = list(rows), []

    def cursor(self):
        return _Cur(self.rows, self.log)


class _Resp:
    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def net(monkeypatch):
    sent = []

    def fake(req, timeout=None):
        sent.append((req.full_url, json.loads(req.data)))
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return sent


def _gen(at=100.0, sent=False, fid=656, body=BODY):
    return SimpleNamespace(_history_timeout={fid: [at, body, sent]})


def _clock(monkeypatch, now):
    monkeypatch.setattr(cli.time, "monotonic", lambda: now)


def test_nothing_pending_means_nothing_to_do_and_no_query(net):
    c = _Conn()
    assert cli._history_timeout_recover(c, PEM, SimpleNamespace()) == [] and c.log == [] and net == []


def test_before_the_wait_nothing_is_checked(net, monkeypatch):
    _clock(monkeypatch, 100.0 + 179)                 # repeat_after_min 3 → 180 초
    c = _Conn()
    assert cli._history_timeout_recover(c, PEM, _gen()) == [] and c.log == [] and net == []


def test_a_missing_ledger_row_is_resent_once_with_the_same_body(net, monkeypatch):
    _clock(monkeypatch, 100.0 + 180)
    g, c = _gen(), _Conn(rows=[])
    assert cli._history_timeout_recover(c, PEM, g) == [656]
    assert net == [("http://web:8008/api/history/copy", BODY)]
    assert "FROM CM_HIST_COPY WHERE FAULT_ID IN (%s)" in c.log[0][0] and c.log[0][1] == [656]
    assert g._history_timeout[656][2] is True        # 다시 보냈다고 적는다


def test_a_row_stuck_in_running_is_resent(net, monkeypatch):
    _clock(monkeypatch, 400.0)
    assert cli._history_timeout_recover(_Conn(rows=[(656, "RUNNING")]), PEM, _gen()) == [656] and len(net) == 1


@pytest.mark.parametrize("status", ["DONE", "PARTIAL", "FAILED"])
def test_a_finished_ledger_row_drops_the_wait_without_resending(net, monkeypatch, status):
    _clock(monkeypatch, 400.0)
    g = _gen()
    assert cli._history_timeout_recover(_Conn(rows=[(656, status)]), PEM, g) == [] and net == []
    assert 656 not in g._history_timeout


def test_running_among_several_days_still_counts_as_not_finished(net, monkeypatch):
    """원장 행은 날마다 있다 — 한 날이라도 RUNNING 이면 끝난 것이 아니다"""
    _clock(monkeypatch, 400.0)
    assert cli._history_timeout_recover(_Conn(rows=[(656, "DONE"), (656, "RUNNING")]), PEM, _gen()) == [656]


def test_it_never_resends_twice(net, monkeypatch):
    _clock(monkeypatch, 9999.0)
    g = _gen(sent=True)
    assert cli._history_timeout_recover(_Conn(rows=[]), PEM, g) == [] and net == []


def test_a_failed_resend_is_not_retried_and_does_not_raise(monkeypatch):
    def boom(req, timeout=None):
        raise TimeoutError("시간 초과")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    _clock(monkeypatch, 400.0)
    g = _gen()
    assert cli._history_timeout_recover(_Conn(rows=[]), PEM, g) == [656]
    assert g._history_timeout[656][2] is True        # 실패해도 더 보내지 않는다
    assert cli._history_timeout_recover(_Conn(rows=[]), PEM, g) == []


def test_without_graphio_api_nothing_is_sent(net, monkeypatch):
    _clock(monkeypatch, 400.0)
    assert cli._history_timeout_recover(_Conn(), {"history": {"repeat_after_min": 3}}, _gen()) == [] and net == []


def test_each_fault_is_judged_on_its_own(net, monkeypatch):
    _clock(monkeypatch, 400.0)
    g = SimpleNamespace(_history_timeout={656: [100.0, BODY, False], 665: [399.0, {**BODY, "fault_id": 665}, False]})
    # 665 는 아직 3분이 안 됐다 — 656 만 본다
    assert cli._history_timeout_recover(_Conn(rows=[]), PEM, g) == [656]
    assert [b["fault_id"] for _u, b in net] == [656] and g._history_timeout[665][2] is False


def test_the_tick_loops_call_it_right_before_the_request_step():
    import inspect
    for fn in (cli.cmd_run, cli._pem_follow):
        src = inspect.getsource(fn)
        a, b = src.index("_history_timeout_recover"), src.index('"과거 데이터 요청"')
        assert a < b, fn.__name__


# ── 시간 초과가 대기를 적는다 ───────────────────────────────────

def test_a_request_timeout_records_the_body_for_the_recover_step(monkeypatch, capsys):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_history_request_1121 import PEM as HP, _gen as hgen, _sc as hsc  # noqa: E402

    def slow(req, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", slow)
    monkeypatch.setattr(cli.time, "monotonic", lambda: 55.0)
    g = hgen()
    cli._history_request(HP, g, [hsc()])
    at, body, sent = g._history_timeout[491]
    assert at == 55.0 and sent is False and body["fault_id"] == 491 and "cells" in body
    assert "3분 뒤 확인" in capsys.readouterr().out
