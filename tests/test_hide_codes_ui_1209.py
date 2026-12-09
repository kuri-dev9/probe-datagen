"""gen-ui 화면 글에서 근거 · 단계 코드를 뺀 것(2026-12-09 사용자 「코드는 다 삭제」 · 동구 `wt-nocode`) — 새 말마다 **그 말을 쓰는 화면**의 일본어가 있는지, 옛 코드 글자가 되돌아오지 않았는지.

번역은 페이지마다 따로 끼운다(`pages._page` — `_JA_COMMON` + 그 페이지 사전 + `_JA_SHELL`). 한 화면의 사전에만 넣으면 다른 화면의 일본어는 한국어로 남는다.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from datagen.ui import pages as PG

STATIC = Path(PG.__file__).parent / "static"
MAP_SRC = (STATIC / "map.html").read_text(encoding="utf-8")
SCEN_SRC = (STATIC / "scenarios.html").read_text(encoding="utf-8")
SCX = json.loads((STATIC / "scx_ja.json").read_text(encoding="utf-8"))

#: (쓰는 화면, 한국어 새 말, 일본어)
NEW_WORDS = [
    ("map", "노드 편향(graphio 판정)", "ノード偏り(graphio 判定)"),
    ("map", "장애 열림", "障害の開始"),
    ("map", "장애 원인 판정", "障害の原因判定"),
    ("map", "이상징후 열림", "異常兆候の開始"),
    ("map", "이상징후 원인 판정", "異常兆候の原因判定"),
    ("scen", "이상징후 검출", "異常兆候検出"),
    ("scen", "통합장애까지", "統合障害まで"),
    ("scen", "AI까지 모두 정상인 것은 {a}건이고, {b}건은 이상징후 단계부터 막혔습니다.", "AI まですべて正常なのは"),
]
_SRC = {"map": MAP_SRC, "scen": SCEN_SRC}
_PAGE = {"map": PG._HTML_MAP, "scen": PG._HTML_SCEN}


@pytest.mark.parametrize("page,ko,ja", NEW_WORDS, ids=[w[1][:14] for w in NEW_WORDS])
def test_each_new_word_is_used_by_its_screen(page, ko, ja):
    key = ko.split("{")[0] if "{" in ko else ko
    assert key in _SRC[page], (page, ko)


@pytest.mark.parametrize("page,ko,ja", NEW_WORDS, ids=[w[1][:14] for w in NEW_WORDS])
def test_each_new_word_has_its_japanese_in_the_screen_that_uses_it(page, ko, ja):
    assert ja in _PAGE[page], (page, ko)


def test_the_old_code_words_are_gone_from_the_visible_texts_of_both_screens():
    assert "graphio EV-12 노드 편향')}" not in MAP_SRC
    assert "'L1 묶음 열림'" not in MAP_SRC and "'L1 원인 판정'" not in MAP_SRC
    assert "'조각 열림'" not in MAP_SRC and "'조각 원인 판정'" not in MAP_SRC
    assert "D 이상징후 검출" not in SCEN_SRC and "D 단계부터" not in SCEN_SRC and "'L2까지'" not in SCEN_SRC
    assert "C-20 정상" not in SCEN_SRC


def test_stage_labels_keep_their_internal_keys_so_the_data_keys_did_not_change():
    """화면 글자만 바꿨다 — `STAGES` · `SG_SHORT` · `REACHED` 의 열쇠(D · L1 · L2 · L3)는 자료와 맞추는 값이라 그대로다"""
    assert "const STAGES=[['D','이상징후 검출'],['L1','장애 판정'],['L2','통합장애 판정'],['L3','AI 검증']];" in SCEN_SRC
    assert "const SG_SHORT={D:'이상징후',L1:'장애',L2:'통합',L3:'AI'};" in SCEN_SRC
    assert "['none','도달 없음'],['D','이상징후'],['L1','장애'],['L2','통합장애'],['L3','AI 검증']" in SCEN_SRC
    assert "'open:L1_BUNDLE':'장애 열림'" in MAP_SRC and "'verdict:PIECE':'이상징후 원인 판정'" in MAP_SRC     # 이벤트 열쇠는 그대로


def test_the_old_japanese_keys_are_kept_for_old_page_copies():
    from datagen.ui.i18n_ja import _JA_MAP
    assert "graphio EV-12 노드 편향" in _JA_MAP


def test_the_data_connection_normal_figure_has_a_japanese_text_and_the_old_code_text_is_gone():
    assert SCX.get("데이터 접속 정상") == "データ接続 正常"
    assert "データ接続 正常" in PG._HTML_SCEN


def test_scenario_glossary_json_is_untouched():
    import hashlib
    p = Path(PG.__file__).resolve().parents[3] / "config" / "scenario_glossary.json"
    assert hashlib.md5(p.read_bytes()).hexdigest() == "77bf6d7324d953f7528a6886414b95ac"
