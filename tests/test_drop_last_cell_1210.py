"""12-10 F-956 — 절단은 **끊긴 셀(마지막 셀)이 대상일 때만** 넣는다(`pemdb1.drop_last_cell`)

집계는 절단을 마지막 셀에 센다. 첫 셀만 보면 대상 셀에서 이웃 셀로 전환한 뒤 끊긴 호가 이웃 셀 절단이 된다.
8. 연결 끊김 증가(`_ran_drop_surge`) · 9. 무선 품질 저하의 절단 갈래(`_ran_radio`) · eNB 정지 전조(`_enb_s1_outage`).
절단·접속 실패 자체는 `callflow` 를 바꿔 끼워 어떤 원인으로 불렸는지만 센다.
"""
from types import SimpleNamespace

import pytest
import yaml
from pathlib import Path

from datagen import callflow, cli
from datagen import scenarios as S

ROOT = Path(__file__).resolve().parents[1]
CELL = SimpleNamespace(cell_key="100-1", enb_id=100)
TARGET = ["100-1", "100-2"]


@pytest.fixture(autouse=True)
def _switch():
    old = dict(S.DROP_LAST_CELL)
    S.DROP_LAST_CELL["on"] = True
    yield
    S.DROP_LAST_CELL.clear()
    S.DROP_LAST_CELL.update(old)


@pytest.fixture
def calls(monkeypatch):
    got = {"drop": [], "inject": []}
    monkeypatch.setattr(callflow, "drop", lambda rec, cause, rng, **kw: got["drop"].append(cause) or True)
    monkeypatch.setattr(callflow, "inject", lambda rec, kind, rng, **kw: got["inject"].append(kind) or True)
    return got


class _Rng:
    """`random()` 이 정한 순서대로 값을 낸다 — 다 쓰면 마지막 값"""

    def __init__(self, *vals):
        self.vals = list(vals) or [0.0]

    def random(self):
        return self.vals.pop(0) if len(self.vals) > 1 else self.vals[0]


def _rec(last_enb="100", last_cell="1", connected=True, **extra):
    d = {"Last_eNB_ID": last_enb, "Last_Cell_ID": last_cell, "success_flag": "1" if connected else "0",
         "attempt_flag": "1", "initial_access_duration": "100"}
    d.update(extra)
    return S.Rec([d[k] for k in d], {k: i for i, k in enumerate(d)})


def _sc(cells=TARGET, enb=100):
    return SimpleNamespace(active_cells_cache=set(cells), target=SimpleNamespace(enb_id=enb))


# ── 마지막 셀 열쇠 ─────────────────────────────────────────────────────────────

def test_last_cell_key_reads_the_record_and_falls_back_to_the_first_cell_when_empty():
    assert S._last_cell_key(_rec("200", "3"), CELL) == "200-3"
    assert S._last_cell_key(_rec("", "3"), CELL) == "100-1"
    assert S._last_cell_key(_rec("200", ""), CELL) == "100-1"
    assert S._last_cell_key(S.Rec([], {}), CELL) == "100-1"                     # 칸 자체가 없어도 첫 셀


def test_drops_here_is_the_last_cell_in_target_and_always_true_when_off():
    assert S._drops_here(_rec("100", "2"), _sc(), CELL) is True
    assert S._drops_here(_rec("200", "1"), _sc(), CELL) is False
    assert S._drops_here(_rec("100", "9"), _sc(), CELL) is False                # 같은 eNB 라도 대상 밖 셀
    S.DROP_LAST_CELL["on"] = False
    assert S._drops_here(_rec("200", "1"), _sc(), CELL) is True


# ── 8. 연결 끊김 증가 ──────────────────────────────────────────────────────────

def _surge(rec, calls):
    return S._ran_drop_surge(rec, _sc(), 1.0, _Rng(0.0), CELL)


def test_surge_drops_in_the_target_and_after_a_handover_inside_it(calls):
    assert _surge(_rec("100", "1"), calls) is True
    assert _surge(_rec("100", "2"), calls) is True
    assert calls["drop"] == [121, 121]


def test_surge_does_not_drop_a_call_that_left_for_a_neighbour(calls):
    assert _surge(_rec("200", "1"), calls) is False
    assert calls["drop"] == []


def test_surge_switch_off_is_the_old_behaviour(calls):
    S.DROP_LAST_CELL["on"] = False
    assert _surge(_rec("200", "1"), calls) is True
    assert calls["drop"] == [121]


def test_surge_still_ignores_calls_that_start_outside_the_target(calls):
    # 대상 밖에서 시작해 대상 셀로 들어온 호는 지금처럼 안 끊는다(pemdb1 이 첫 셀로 먼저 거른다)
    out = S._ran_drop_surge(_rec("100", "1"), _sc(), 1.0, _Rng(0.0), SimpleNamespace(cell_key="999-1", enb_id=999))
    assert out is False and calls["drop"] == []


# ── 9. 무선 품질 저하 ──────────────────────────────────────────────────────────

def _radio(rec, roll):
    return S._ran_radio(rec, _sc(), 1.0, _Rng(0.0, roll), CELL)               # 첫 값 = 영향 추첨 · 둘째 = 갈래


def test_radio_drop_branch_only_in_the_target(calls):
    assert _radio(_rec("100", "2"), 0.30) is True
    assert calls == {"drop": [121], "inject": []}


def test_radio_drop_branch_outside_the_target_keeps_only_the_delay(calls):
    rec = _rec("200", "1")
    assert _radio(rec, 0.30) is True                                            # 지연은 첫 셀에서 일어난 일 — 영향 있음
    assert calls == {"drop": [], "inject": []}
    assert rec.num("initial_access_duration") == 240.0                          # 1 + 1.4 × 1.0
    assert rec.get("success_flag") == "1"


def test_radio_access_failure_branch_does_not_look_at_the_last_cell(calls):
    assert _radio(_rec("200", "1"), 0.10) is True
    assert calls["inject"] == ["ctxsetup_failure"] and calls["drop"] == []


def test_radio_switch_off_drops_after_handover_as_before(calls):
    S.DROP_LAST_CELL["on"] = False
    assert _radio(_rec("200", "1"), 0.30) is True
    assert calls["drop"] == [121]


def test_radio_delay_only_roll_is_unchanged(calls):
    assert _radio(_rec("100", "1"), 0.80) is True
    assert calls == {"drop": [], "inject": []}


def test_radio_unconnected_call_is_never_dropped(calls):
    assert _radio(_rec("100", "1", connected=False), 0.30) is True
    assert calls["drop"] == []


# ── eNB 정지 전조 ──────────────────────────────────────────────────────────────

def _enb(rec, sc=None, intensity=0.3):
    return S._enb_s1_outage(rec, sc or _sc(), intensity, _Rng(0.0), CELL)


def test_enb_precursor_drops_only_when_the_call_ends_on_the_target_enb(calls):
    assert _enb(_rec("100", "7")) is True                                       # eNB 기준 — 셀은 상관없다
    assert calls["drop"] == [200]
    assert _enb(_rec("200", "1")) is False
    assert calls["drop"] == [200]


def test_enb_comparison_survives_zero_padded_ids(calls):
    assert _enb(_rec("0100", "1")) is True
    assert calls["drop"] == [200]                                              # 기록이 0 채움이어도 대상 eNB 로 본다


def test_enb_empty_last_id_falls_back_to_the_first_enb(calls):
    assert _enb(_rec("", "")) is True
    assert calls["drop"] == [200]


def test_enb_delay_stays_on_the_first_cell_even_when_the_drop_is_skipped(calls):
    rec = _rec("200", "1")
    _enb(rec)
    assert rec.num("initial_access_duration") == 250.0 and calls["drop"] == []


def test_enb_switch_off_and_outage_stage_behave_as_before(calls):
    S.DROP_LAST_CELL["on"] = False
    assert _enb(_rec("200", "1")) is True
    assert _enb(_rec("200", "1"), intensity=S.OUTAGE_GATE) is False             # 단절 구간은 돌지 않는다
    assert calls["drop"] == [200]


# ── 설정 ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pem, want", [
    ({}, True),
    ({"drop_last_cell": False}, False),
    ({"drop_last_cell": True}, True),
    ({"drop_surge_last_cell": False}, False),                                   # 옛 키만 있으면 읽는다
    ({"drop_surge_last_cell": True}, True),
    ({"drop_last_cell": True, "drop_surge_last_cell": False}, True),            # 새 키가 이긴다
    ({"drop_last_cell": False, "drop_surge_last_cell": True}, False),
])
def test_switch_is_read_from_the_settings(pem, want):
    S.DROP_LAST_CELL["on"] = not want
    cli._apply_scenario_switches(pem)
    assert S.DROP_LAST_CELL["on"] is want


def test_default_yaml_turns_it_on_and_every_startup_path_reads_it():
    y = yaml.safe_load((ROOT / "config" / "datagen.yaml").read_text(encoding="utf-8"))
    assert y["pemdb1"]["drop_last_cell"] is True
    src = (ROOT / "src" / "datagen" / "cli.py").read_text(encoding="utf-8")
    assert src.count("_apply_scenario_switches(pem)") == 3                      # 기동 세 자리(정의 줄은 `pem: dict` 라 안 센다)
    for fn in ("def cmd_cell_layout(", "def cmd_run(", "def cmd_pemfill("):
        body = src[src.index(fn):]
        body = body[:body.index("\ndef ", 10)] if "\ndef " in body[10:] else body
        assert "_apply_scenario_switches(pem)" in body, fn
