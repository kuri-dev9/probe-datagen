"""CM_DATAGEN_FAULT 행 → Scenario 변환.

UI 가 DB 에 남기는 fault 는 "무엇을(kind)·어디에(target)·언제부터(start_ts)·
얼마나(duration·intensity)"만 담는다. 생성기가 받는 Scenario 에는 그 외에
정답 메타(truth_code·expect_rules·expect_geo)와 파형(shape·series·spreading)이
더 필요한데, 이들은 kind 가 정하는 고정 속성이다.

**그 고정 속성의 정본은 `scenarios.KIND_SPECS` 다.** 전에는 이 파일이 같은
표를 한 벌 더 들고 있었고, 한쪽만 고치면 **같은 kind 가 배치 생성과 UI 주입에서
다른 정답을 갖는다** — 에러 없이 채점만 어긋난다(2026-10-22 단일화).

대상 해석(_resolve_target)은 **결정적이어야 한다.** 같은 fault 가 틱마다 다시
와도 같은 셀 집합이 나와야 하며(데몬 재시작 포함), 그렇지 않으면 한 장애가
1분짜리 조각으로 흩어져 탐지가 성립하지 않는다. 호출자(`PemdbGen.set_fault_rows`)가
fault_id 로 시드한 rng 를 넘겨 이를 보장한다.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from datetime import datetime
from pathlib import Path

from .cells import Cell
from . import scenarios as S
from .scenarios import (
    KIND_SPECS,
    Scenario,
    Target,
    _cells_in_one_sgg,
    enb_cluster,
    _node_eq,
    area_cells,
    busy_cluster,
    corridor_cells,
    place,
    whole_enbs,
)

#: 노드 지정 target 접두사 → Cell 의 노드 필드
_NODE_FIELD = {"SGW": "sgw_id", "MME": "mme_id", "PGW": "pgw_id"}

#: kind → 자동 대상의 노드 축. `_pick_node` 로 고른 뒤 그 노드를 거치는 셀 전부를 범위로 잡는다.
_AUTO_NODE = {
    "gw_resource": "sgw_id",
    "gw_node_down": "sgw_id",
    "partial_recovery": "sgw_id",
    "gw_pgw_restart": "pgw_id",
    "pgw_uplane_degradation": "pgw_id",
    "mme_overload": "mme_id",
    "signaling_storm": "mme_id",    # 36번 — MME 하나(2026-11-21)
    "change_suspected": "mme_id",
    "nsa_policy_restrict": "mme_id",
    # ── 발생 장비 고정(2026-10-28 · `control.SCENARIOS`) ──────────────────
    # 전에는 전국(`Target()`)이었다. 지도에서 장비를 찍지 않았을 때도
    # 시나리오 목록이 말하는 장비에 건다 — 후보 안에서 주입마다 돌려 고른다.
    "auth_failure": "mme_id",       # MME–HSS 구간
    # 5번 앱 첫 연결 실패 — **DNS 는 외부망 관문(PGW) 뒤에 있다**(2026-11-23 사용자 결정 1 · 재점검 §2). 전에는 SGW 였다.
    # 이 생성기는 SGW·PGW 가 1:1(SPGW · `PM_LINK_CELL_NODE_1M` 전 행 SGW_ID = PGW_ID)이라 걸리는 셀은 같고 정답
    # `expect_node` 만 `PGW-n` 이 된다. graphio `U-29 NODE` 가 SGW 만 보므로 짝을 맞춰야 한다(`detector.py` U-29 노드 스펙)
    "dns_degradation": "pgw_id",
    # "external_server" — **자동 선택은 전국이다**(2026-11-05 · 6번 · 케이 수정안 A). 외부 서버 장애는
    # 그 도메인을 쓰는 전국 가입자에게 동시에 보인다(정답지도 `WIDE`). SGW 하나로 좁히면 도메인
    # 축(U-25 · 셀 조건 없음)에서 5xx 가 그 SGW 의 트래픽 몫만큼 묽어져 F-108 이 3.4%(임계 5%)로
    # 미탐지였고, ext1(6.07%)·ext2(4.84%)가 고른 SGW 의 몫에 따라 갈렸다 — 결과가 운이었다.
    # `SGW-n`·`ENB:`·`BOX:` 를 지정하면 지금처럼 그 범위로 좁힌다(`_resolve_target`)
    "ue_model": "sgw_id",           # SGW 아래 여러 셀에 흩어진다(R-10)
    "ims_pdn": "sgw_id",            # PGW 번호 = SGW 번호(구 SPGW)
    # 16번 동영상 서버 접속 불가 — CDN 은 PGW 출구 쪽 단위(2026-11-23 사용자 결정 1). 셀은 SGW 때와 같다(SPGW 1:1)
    "cdn_degradation": "pgw_id",
    # "pay_dns_delay" — **자동 선택은 전국이다**(2026-11-23 사용자 결정 1 · 6번 결제 앱 지연). 결제 사업자 쪽 DNS·서버
    # 문제는 그 결제 도메인을 쓰는 전국 가입자에게 보인다. 변형기가 결제 도메인(`APP_CLASS_PATTERNS["PAY"]`)으로
    # 거르므로 셀 조건이 없어도 된다. SGW 로 좁히면 15번(F-108)·26번(F-351)처럼 그 SGW 몫만큼 묽어진다.
    # `SGW-n` 을 지정하면 그 범위로 좁힌다(`_resolve_target`)
    "ipv6_path_fail": "pgw_id",     # 34번 — IPv6 경로는 PGW(사용자 평면 출구) 하나에서 끊긴다
}

#: **자동 선택이면 장비 없이 그 기종의 호 전체에 거는 시나리오 번호**(2026-11-16 사용자 결정 A · 26번).
#: 「SW 업데이트한 기종」은 어느 장비를 지나든 그 기종 전체에서 난다. SGW 아래 셀로 좁히면 기종 축(C-02)에서
#: 그 SGW 를 지나는 몫(5~7%)만큼 묽어져 실패율이 70% → 2~5% 가 됐고, 고른 SGW 에 따라 통과(F-297)와
#: 미탐지(F-351)가 갈렸다. 6번(외부 서버 5xx)과 같은 모양이다 — 장비 표시(`SGW`)와 `SGW-n` 지정 경로는
#: 남고, 지정하면 그 SGW 로 좁힌다. 같은 kind 인 8번도 아래처럼 전국이다(`scenario_no` 로 가르던 자리)
#: 8번(화면 14번 특정 기종 접속 불가)도 2026-11-23 사용자 결정 1 로 여기에 든다 — 기종 펌웨어 문제는 그 기종이 있는
#: 전국에서 난다(재점검 §2). 26번이 이 길로 통과했다(11-16 F-362)
_MODEL_WIDE_SCENARIOS = (8, 26)

#: 장비에 걸지만 **전국 축**(도메인·기종·전국 합)으로 판정하는 kind — 신호가 그 장비 몫만큼 묽어진다.
#: `pay_dns_delay`(6번 결제 앱 지연)는 2026-11-23 자동 선택이 전국이 되어 장비에 걸지 않으므로 뺐다
_WIDE_AXIS_KINDS = ("auth_failure", "dns_degradation", "ue_model", "ims_pdn",
                    "cdn_degradation")

#: 한 시군구 전 셀을 범위로 잡는 kind — 지리적으로 뭉치는 열화다
#: 셀 쌍을 대상으로 받는 kind — eNB 를 찍으면 이웃과 짝을 짓는다.
_PAIR_KINDS = ("mobility", "ho_interruption")
#: 셀 쌍을 노선 연속 구간으로 고르는 kind — 정답이 CORRIDOR 인 쌍 kind(9·15번 · B안). 노선을 못
#: 쓰면 `corridor_cells` 로 돌아간다. 구간은 fault 마다 다른 rng 로 섞어 고르므로 한 곳에 고정되지 않는다.
_ROUTE_KINDS = ("ho_interruption", "mobility")
#: 9번(이동 중 끊김 · `mobility`) 자동 대상의 철도 노선 구간 — 야마노테선 밖의 기차(사용자 11-22 「야마노테선이
#: 아니잖아. 기차 대상」). `pemdb1.Mobility.rail_routes_file` 을 생성 범위로 잘라 채운다(`handover.load_routes_in_range`).
#: 비면 종전대로 탑승자 노선(야마노테선)에서 고른다 — 15번(`ho_interruption`)은 늘 야마노테선이다
RAIL_ROUTES: list = []

#: 군중 혼잡 kind — **상위 트래픽 대역**의 가까운 셀 8개(`busy_cluster`).
#: 시군구 전체로 잡으면 한산한 셀이 섞여 ×1.8 을 해도 분모를 못 채운다.
_CROWD_KINDS = ("ran_congestion",)

#: 한 지역 셀 25개를 범위로 잡는 kind — 지진(27번). 그중 40% 가 정지하고
#: 나머지가 그 가입자를 받는다. eNB 하나로는 "받을 이웃"이 없다.
_AREA_KINDS = ("earthquake", "natural_disaster",
               # 17번 SA 폴백 — 한 지역(셀 25개)의 5G 측 장애. 정지는 없고 범위만 같은 모양이다
               "sa_fallback",
               # 32번 전송 구간 절단 — 한 지역(셀 25개)이 걸친 eNB 전부가 함께 멈춘다(`whole_enbs`)
               "transport_cut")

#: 행사장 kind — 자동 대상은 **역 하나 근처 eNB 5~6개**(2026-11-22 사용자 결정 · `_station_venue`). 전에는 eNB 하나
#: (2026-11-07 · `_venue_target`)였고 지금은 역 표가 없을 때의 대체다. `ENB:` 를 찍으면 그 eNB 하나다.
_VENUE_KINDS = ("event_crowd",)

#: **장애를 거는 단위**(2026-11-22 사용자 「표대로」) — gen-ui 주입 칸이 이 단위만 보인다(`/api/scenarios` 의 `units`).
#: 해석(`_resolve_target`)은 kind 를 보지 않고 형식만 본다 — 막는 것은 화면이다(셀·eNB 하나는 경고만 · 막지 않는다).
#: 정답지는 실제로 걸린 셀을 따른다(`expect_geo` = 그 셀의 모양). 여기 없는 kind 는 예전 칸(장비 `*_YN` · 노선 · 진원)
#:
#:   지역 무선·혼잡   셀 · eNB · 역 근처 · 읍면동 · 시군구
#:   행사장           eNB · 역 근처
#:   구역 설비        읍면동 · 시군구 · 역 근처
#:   장비 · 서비스·기종·APN  그대로(장비 · 전국)
UNIT_ALL = ("CELL", "ENB", "ST", "ADM3", "SGG")
TARGET_UNITS: dict[str, tuple[str, ...]] = {
    **{k: UNIT_ALL for k in ("ran_radio", "ran_congestion", "anchor_saturation", "sa_fallback",
                             "nsa_nr_leg", "ran_drop_surge")},
    "event_crowd": ("ENB", "ST"),
    **{k: ("ADM3", "SGG", "ST") for k in ("transport_loss", "transport_cut", "compound_causal_failure")},
}
#: 표본이 모자라 탐지되지 않을 수 있는 단위 — 화면이 경고한다(막지 않는다)
UNIT_WARN = ("CELL", "ENB")

_AUTO_SGG = ("transport_loss", "compound_causal_failure")

#: **인접 eNB 몇 곳(10~15셀)을 거는 무선 kind**(2026-11-23 사용자 결정 2 · 재점검 §2). 무선 품질·절단·NR 레그 문제는
#: 실제로 셀 몇 개·기지국 몇 곳 단위로 난다. 전에는 `_AUTO_SGG`(시군구 전 셀 · 200~1,165셀)였다. 군집은 12번이 쓰는
#: `enb_cluster`(10~15셀) 그대로다 — 새 크기가 아니다. 대상이 `floor_max_cells` 아래라 셀당 하한(`floor_per_cell`)이
#: 표본을 채운다. 화면 번호: 9번 무선 품질 저하(`ran_radio`) · 8번 통화 끊김 증가(`ran_drop_surge`) ·
#: 23번 5G 접속 불량(`nsa_nr_leg` — NR 가능 eNB 안에서만 고른다 · `build`)
_CLUSTER_KINDS = ("ran_radio", "ran_drop_surge", "nsa_nr_leg")

#: MME 집합을 범위로 잡는 kind → 상위 몇 대인가 `(건너뛸 수, 가져갈 수)`.
#:
#: **SC-14 와 SC-15 가 서로 다른 집합이어야 한다** — 같으면 "무응답 vs 3xxx
#: 거절" 쌍 비교가 대상 차이로 오염된다. SC-15b 는 SC-14 와 같은 크기이되
#: 다른 집합을 쓴다(구분 불가 쌍의 조건은 "대상만 다르다"다).
_AUTO_MME_GROUP = {
    "auc_no_response": (0, 3),
    "dra_route_failure": (3, 5),
    "s6a_undetermined": (8, 3),
}


#: 대상 순환 묶음 — 같은 후보 풀을 쓰는 kind 끼리 한 기록을 본다(2026-11-07 · 2·7번이 연달아 같은 시군구)
def _rotate_group(kind: str) -> str | None:
    if kind in _AUTO_NODE:
        # 노드 자동 대상 — 같은 종류 노드(SGW·MME·…)를 쓰는 kind 끼리 돌린다(5·12·20번이 SGW 를 나눠 쓴다)
        return f"node:{_AUTO_NODE[kind]}"
    if kind in _AUTO_SGG:
        return "sgg"
    if kind in _ROUTE_KINDS:
        return "route"
    # 창고 기반 자동 대상(2026-11-08 · 13번이 2·7번 시군구를 다시 고른 것을 보고 훑었다) — 후보 안에서
    # rng 로만 골라 연달아 같은 곳이 나올 수 있었다. 14·17번은 같은 고르기(`_congestion_target`)를 쓴다
    return _WAREHOUSE_GROUP.get(kind)


#: 창고(메시 사람 수·eNB 호율)로 후보를 좁히는 자동 대상의 순환 묶음
_WAREHOUSE_GROUP = {"natural_disaster": "disaster", "ran_congestion": "mesh", "sa_fallback": "mesh",
                    "anchor_saturation": "anchor", "enb_s1_outage": "outage", "event_crowd": "venue",
                    **{k: "cluster" for k in _CLUSTER_KINDS}}


def target_key(keys) -> str:
    """대상 셀 집합의 짧은 지문 — 순환 기록의 키다."""
    return hashlib.sha1(",".join(sorted(keys)).encode()).hexdigest()[:12]


#: 장애 메모의 시나리오 번호 — 화면 `faultScn`(ui.py)과 같은 세 모양: `#19 …` · `… 시나리오 19` · `no19-…`
_NOTE_NO = re.compile(r"^#(\d+)\b|시나리오 (\d+)|^no(\d+)-")


def note_scenario_no(note) -> int | None:
    """메모 앞의 시나리오 번호(`#19 …` · `… 시나리오 19` · `no19-…`). 없으면 None — kind 로 잇지 않는다."""
    m = _NOTE_NO.search(str(note or ""))
    return int(next(g for g in m.groups() if g)) if m else None


def scenario_no(fault: dict) -> int | None:
    """그 장애가 어느 시나리오 번호로 주입됐나 — 순환 기록을 시나리오마다 나누는 키다(2026-11-10).

    **장애 행의 `SCENARIO_NO` 칸이 먼저다**(2026-11-11 DDL). 칸이 비면(기록 전 장애) 메모 앞의
    `#<번호>` 를 읽는다. 메모에도 없으면(외부 API·옛 주입) kind 로 잇는다 — 그 kind 를 쓰는 번호가
    하나면 그 번호, 여럿이면 **원본 번호**(`same_as` 없는 쪽 · 19 → 10)다. 화면이 이름을 붙이는 규칙과 같다
    """
    if fault.get("scenario_no") is not None:
        return int(fault["scenario_no"])
    no = note_scenario_no(fault.get("note"))
    if no is not None:
        return no
    from .control import SCENARIOS

    rows = [r for r in SCENARIOS if r[2] == fault.get("kind")]
    org = [r for r in rows if r[3] is None]
    if len(rows) == 1:
        return rows[0][0]
    return org[0][0] if len(org) == 1 else None


def _own_group(fault: dict) -> str:
    """시나리오 몫 순환 기록의 묶음 이름 — 번호를 알면 `scn:<번호>`, 모르면 옛 `kind:<kind>`."""
    no = scenario_no(fault)
    return f"scn:{no}" if no is not None else f"kind:{fault['kind']}"


class TargetHistory:
    """자동 대상 기록 — **대상을 고르는 데만** 쓴다(2026-11-07 사용자 "하나로 고정하지 마라").

    `{fault_id: {"group", "key"}}` 을 파일 하나에 둔다. 한 회차는 **자기보다 앞선 회차**의 기록만
    보므로 틱마다·gen 재시작마다 같은 대상이 나온다(`resolve_active` 의 결정론). 기록은 처음 한 번만
    쓴다. 판정·정답에는 쓰지 않는다 — 시나리오는 단독으로 돈다. 못 읽거나 못 쓰면 경고하고 순환 없이
    지금처럼 고른다
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text()) if self.path.exists() else {}
        except (OSError, ValueError) as e:
            print(f"  ! 대상 기록을 못 읽었다 — 순환 없이 고른다({e})", flush=True)
            return {}

    def used(self, group: str, before: int) -> dict[str, int]:
        """그 묶음에서 `before` 보다 앞선 회차가 쓴 대상 → 마지막으로 쓴 회차 번호."""
        out: dict[str, int] = {}
        for k, row in self._load().items():
            fid = int(str(k).split(":", 1)[0])
            if row.get("group") == group and fid < before:
                out[row["key"]] = max(out.get(row["key"], 0), fid)
        return out

    def record(self, fault_id: int, group: str, key: str) -> None:
        # 회차 하나가 묶음 여럿을 쓴다(8번은 SGW 와 기종) — 키는 `회차:묶음`. 옛 기록(`회차`)도 읽는다
        data = self._load()
        slot = f"{fault_id}:{group}"
        if slot in data or data.get(str(fault_id), {}).get("group") == group:
            return
        data[slot] = {"group": group, "key": key}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, ensure_ascii=False, indent=0, sort_keys=True))
        except OSError as e:
            print(f"  ! 대상 기록을 못 썼다 — 다음 회차가 이 대상을 다시 고를 수 있다({e})", flush=True)


def _rotating(cands: list, keyf, used: dict[str, int] | None, rng: random.Random | None = None):
    """후보 중 **앞선 회차가 안 쓴 것**, 다 썼으면 **가장 오래전에 쓴 것**. ``rng`` 가 있으면 안 쓴
    것 중에서 돌려 고르고, 없으면 순서(이미 좋은 순으로 정렬)의 앞을 쓴다. 기록이 없으면 지금과 같다."""
    if not cands:
        return None
    if not used:
        return cands[rng.randrange(len(cands))] if rng else cands[0]
    fresh = [c for c in cands if keyf(c) not in used]
    if fresh:
        return fresh[rng.randrange(len(fresh))] if rng else fresh[0]
    return min(cands, key=lambda c: used[keyf(c)])


#: 자동 대상이 피할 셀 — 지금 걸려 있는 **다른 장애**의 셀(2026-11-20 사용자 결정 "자동도 어느 정도는 겹치지
#: 않게"). 27번 자동 지진이 30번 荒川区 셀 19개 위에 서서 두 시나리오가 한 사건으로 묶였다(F-461·F-460).
#: `build` 가 자동 대상일 때만 채우고 끝나면 비운다. 노드·시군구처럼 **단위 전체**를 거는 고르기는 셀을
#: 덜어내면 단위가 잘리므로 여기서 후보 단위를 거른다(`_free_units`). 나머지는 `build` 가 후보 셀을 eNB 째 덜어낸다
_AVOID: set[str] = set()

#: 단위 전체(노드·MME 묶음·시군구 전 셀)를 거는 자동 대상 — 후보 셀을 덜지 않고 단위를 거른다
_UNIT_KINDS = frozenset(set(_AUTO_NODE) | set(_AUTO_SGG) | set(_AUTO_MME_GROUP))

#: **셀 배치**(`cellpick` · 2026-12-09 사용자 「콜은 중심부 위주로 · 외곽은 신경 쓰지 말고」) — 자동 대상은 중심부 셀에서만
#: 고른다. 외곽 셀에는 평소 호가 거의 없어 걸어도 아무것도 잡히지 않는다. 몰림(행사장 · 혼잡)은 평시 호가 몰림 상한의 절반
#: 이하인 중심부 셀(`_LAYOUT_CROWD`)에서만 — graphio 몰림 판정이 평시 대비 2배라 그 위 셀은 절대 상한까지 채워도 서지 않는다.
#: 단위째 거는 kind(`_UNIT_KINDS` · 장비 · 시군구) · 노선 · 지진 · 부하 이동은 고르는 단위가 셀이 아니라 그대로 둔다.
#: ``None`` 이면 예전 동작. `PemdbGen` 이 기동 때 건다(`set_layout`)
_LAYOUT_CORE: set[str] | None = None
_LAYOUT_CROWD: set[str] | None = None
_LAYOUT_FREE_KINDS = frozenset(set(_UNIT_KINDS) | set(_ROUTE_KINDS) | {"natural_disaster", "earthquake", "capacity_shift"})


def set_layout(core: set[str] | None, crowd: set[str] | None) -> None:
    global _LAYOUT_CORE, _LAYOUT_CROWD
    _LAYOUT_CORE = set(core) if core else None
    _LAYOUT_CROWD = set(crowd) if crowd is not None else None


def _layout_pick(kind: str, pick: list[Cell]) -> list[Cell]:
    """자동 대상 후보를 배치로 좁힌다 — 좁힌 후보가 비면 그대로(걸지 못하는 것보다 낫다 · 로그를 남긴다)"""
    if _LAYOUT_CORE is None or kind in _LAYOUT_FREE_KINDS:
        return pick
    keep = (_LAYOUT_CROWD if (kind in _CROWD_KINDS or kind in _VENUE_KINDS) and _LAYOUT_CROWD is not None
            else _LAYOUT_CORE)
    out = [c for c in pick if c.cell_key in keep]
    if not out:
        print(f"  ! {kind} 자동 대상 — 배치 후보(중심부)가 없어 전체에서 고른다", flush=True)
        return pick
    return out


def _free_units(cand: list, cells_of) -> list:
    """후보 단위 중 피할 셀(`_AVOID`)에 닿지 않는 것. 하나도 없으면 후보 그대로 — 「완전히 피함, 안 되면 허용」
    두 단계뿐이다(새 기준값 없음). 겹침 허용은 `build` 가 로그에 남긴다."""
    if not _AVOID:
        return cand
    free = [k for k in cand if not (cells_of(k) & _AVOID)]
    return free or cand


def _pick_node(cells: list[Cell], attr: str, rng: random.Random, share: float,
               used: dict[str, int] | None = None):
    """가장 큰 노드 대비 셀 수 몫이 `share` 이상인 노드 중 하나 — 자동 대상(2026-11-07 사용자 결정).

    셀이 가장 많은 노드로 고정하면 SGW·MME 시나리오가 늘 한 대에서만 검증된다. 추첨은 호출부의
    rng 라 같은 fault 는 틱마다 같은 노드다. ``used`` 가 있으면 앞선 회차가 쓴 노드를 뒤로 미룬다
    (`_rotating` · 키는 그 노드 셀 집합의 지문 — `build` 가 기록하는 값과 같다).
    """
    cnt: dict = {}
    for c in cells:
        k = getattr(c, attr)
        cnt[k] = cnt.get(k, 0) + 1
    top = max(cnt.values())
    cand = sorted(k for k, n in cnt.items() if n >= top * share)
    cand = _free_units(cand, lambda n: {c.cell_key for c in cells if getattr(c, attr) == n})
    if not used:
        return cand[rng.randrange(len(cand))]
    return _rotating(cand, lambda n: target_key(c.cell_key for c in cells if getattr(c, attr) == n),
                     used, rng)


def _ranked(cells: list[Cell], attr: str) -> list:
    """노드 id 를 셀 수 내림차순으로. MME 집합 선정에 쓴다."""
    cnt: dict = {}
    for c in cells:
        k = getattr(c, attr)
        cnt[k] = cnt.get(k, 0) + 1
    return sorted(cnt, key=lambda k: -cnt[k])


def _sgg_of_shape(kind: str, cells: list[Cell], rng: random.Random,
                  used: dict[str, int] | None = None) -> str | None:
    """시군구 전 셀의 모양이 정답지 `expect_geo` 인 시군구 하나(2026-11-07 · B안 · 2·7번).

    시군구 전부를 걸면 큰 구는 반경 3km 를 넘어 SCATTER 가 된다 — 도쿄 후보 12곳 중 7곳이었고
    정답(CLUSTER)과 갈렸다. 후보 크기 기준은 `_cells_in_one_sgg`(want 60)와 같다. 맞는 곳이
    없으면 None — 호출부가 지금처럼 고르고 그 사실을 남긴다.
    """
    want = (KIND_SPECS.get(kind) or {}).get("expect_geo")
    by: dict[str, list[Cell]] = {}
    for c in cells:
        if c.geo_status == "MAPPED":
            by.setdefault(c.adm_sgg_cd, []).append(c)
    ok = sorted(k for k, v in by.items() if len(v) >= 20 and S.geo_shape(
        [c for c in cells if c.adm_sgg_cd == k]) == want)
    if not ok:
        print(f"  ! {kind} — 모양이 {want} 인 시군구가 없다 · 모양을 보지 않고 고른다", flush=True)
        return None
    ok = _free_units(ok, lambda k: _sgg_all(cells, k))
    # 앞선 회차가 쓴 시군구는 뒤로 — 후보가 5곳뿐이라 2·7번이 연달아 `11110` 을 골랐다(F-187·F-190)
    return _rotating(ok, lambda k: target_key(_sgg_all(cells, k)), used, rng)


def _sgg_all(cells: list[Cell], code: str) -> set[str]:
    """시군구 셀 **전부** — 일부만 고르면 같은 시군구의 정상 셀이 지리 롤업에서
    열화를 희석해 SGG 단위 탐지가 성립하지 않는다 (build_scenarios 와 같은 이유)."""
    return {c.cell_key for c in cells if c.adm_sgg_cd == code}


#: 시나리오 몫 순환 — 이 시나리오가 쓴 노드를 다른 시나리오가 쓴 노드보다 뒤로 미는 값(회차 번호보다 크면 된다)
OWN_ROTATE_OFFSET = 10 ** 9

#: 노선 구간 순환에서 뽑아 보는 횟수 — 앞선 회차가 안 쓴 구간을 찾는다. 초기값
ROUTE_ROTATE_DRAWS = 12


def _route_target(routes, rng: random.Random, kind: str = "ho_interruption",
                  used: dict[str, int] | None = None) -> Target | None:
    """15번 자동 대상 — 노선 연속 구간(`scenarios.route_segment`). 쌍은 이웃 칸끼리다.

    노선이 없거나(한국 locale · `routes_file` 없음) 모양을 넘는 구간이 없으면 `None` 이고, 호출부가
    `corridor_cells` 로 돌아간다. **조용히 돌아가지 않는다** — 야마노테선 시나리오가 노선 밖에
    걸린 것을 F-133 뒤에야 알았다
    """
    got = S.route_segment(routes, rng) if routes else None
    if got is not None and used:
        # 구간 후보는 13개 안팎이다(야마노테선) — 몇 번 더 뽑아 앞선 회차가 안 쓴 구간을 고른다
        seen = {target_key(c.cell_key for c in got[0]): got}
        for _ in range(ROUTE_ROTATE_DRAWS):
            if any(k not in used for k in seen):
                break
            more = S.route_segment(routes, rng)
            if more is not None:
                seen.setdefault(target_key(c.cell_key for c in more[0]), more)
        got = seen[_rotating(list(seen), lambda k: k, used)]
    if got is None:
        print(f"  ! {kind} 노선 구간을 못 골랐다 — 노선 "
              + ("모양 미달" if routes else "없음") + " · `corridor_cells` 로 돌아간다", flush=True)
        return None
    seg, info = got
    # 고르는 모양 — 정답 모양과 다른 kind 는 `select_geo` 를 둔다(25번: 구간은 CORRIDOR · 정답은 POINT)
    sp = KIND_SPECS.get(kind) or {}
    want = sp.get("select_geo") or sp.get("expect_geo")
    if want and S.geo_shape(seg) != want:
        # `route_segment` 는 CORRIDOR 문턱에 여유를 두고 고른다 — 여기 걸리면 두 식이 갈라진 것이다
        print(f"  ! {kind} 노선 구간 모양이 {S.geo_shape(seg)} 다(정답 {want}) · `corridor_cells` 로 돌아간다",
              flush=True)
        return None
    return Target(cell_keys={c.cell_key for c in seg},
                  cell_pairs=[(a.cell_key, b.cell_key) for a, b in zip(seg, seg[1:])],
                  route_seg=info)


#: 범위(%)로 대상을 고르는 kind — 지금은 15번만이다(사용자 11-09 "15번만 먼저")
ROUTE_RANGE_KINDS = ("ho_interruption",)


def _route_spread_target(routes, rng: random.Random, kind: str, pct: int | None,
                         used: dict[str, int] | None = None) -> Target | None:
    """15번 자동 대상 — 노선 위 범위(%)만큼 떨어진 조각들(`scenarios.route_spread`, 2026-11-09).

    모양을 맞춰 고르지 않으므로 `_route_target` 의 모양 검사가 없다 — 정답지가 실제 모양을 적는다.
    순환은 고른 셀 전체의 키로 본다. 노선이 없으면 `None` 이고 호출부가 예전 길로 돌아간다(경고를 남긴다).
    """
    pct = S.route_range(S.ROUTE_RANGE_DEFAULT if pct is None else pct)
    got = S.route_spread(routes, rng, pct) if routes else None
    if got is not None and used:
        seen = {target_key(c.cell_key for c in got[0]): got}
        for _ in range(ROUTE_ROTATE_DRAWS):
            if any(k not in used for k in seen):
                break
            more = S.route_spread(routes, rng, pct)
            if more is not None:
                seen.setdefault(target_key(c.cell_key for c in more[0]), more)
        got = seen[_rotating(list(seen), lambda k: k, used)]
    if got is None:
        print(f"  ! {kind} 노선이 없다 — 범위 {pct}% 를 못 쓰고 예전 대상으로 돌아간다", flush=True)
        return None
    cells_, pairs, info = got
    return Target(cell_keys={c.cell_key for c in cells_}, cell_pairs=pairs, route_seg=info)


def _auto_target(kind: str, cells: list[Cell], rng: random.Random,
                 routes=None, used: dict[str, int] | None = None) -> Target | None:
    """target 미지정 시 kind 별 기본 범위."""
    field = _AUTO_NODE.get(kind)
    if field:
        share = (S.FAULT.auto_wide_min_share if kind in _WIDE_AXIS_KINDS
                 else S.FAULT.auto_node_min_share)
        node = _pick_node(cells, field, rng, share, used)
        return Target(cell_keys={c.cell_key for c in cells
                                 if getattr(c, field) == node},
                      **{field: node})
    if kind in _AUTO_MME_GROUP:
        skip, take = _AUTO_MME_GROUP[kind]
        ranked = _ranked(cells, "mme_id")
        group = set(ranked[skip:skip + take]) or set(ranked[:take])
        return Target(cell_keys={c.cell_key for c in cells if c.mme_id in group},
                      mme_group=group)
    if kind in _AUTO_SGG:
        # _cells_in_one_sgg 는 시군구 "선정"에만 쓴다 — 표본(want개)이 아니라
        # 그 시군구 셀 전부를 가져간다 (롤업 희석 방지).
        code = _sgg_of_shape(kind, cells, rng, used)
        if code is None:
            _, code = _cells_in_one_sgg(cells, rng, 60)
        keys = _sgg_all(cells, code)
        return Target(cell_keys=keys, sgg_codes={code}) if keys else None
    if kind == "anchor_saturation":
        # **셀 50개 · 한 시군구**(`j-sc-16`) — 시나리오 정본(`build_scenarios`
        # 의 `anchor_cells`)과 같은 함수·같은 크기다. 전에는 여기 분기가 없어
        # 전국 `Target()` 으로 떨어졌고, mutator 가 `active_cells_cache` 를
        # 보므로 **대상 셀 0개 = 아무 일도 없는 주입**이 됐다(16번 카드 1절).
        # `_AUTO_SGG` 처럼 시군구 전부를 가져가지 않는다 — 판정 축이 CELL 이고
        # (U-15 셀 스펙) 정본이 50개다
        # 2026-11-03: 시군구 첫 추첨 셀을 앵커로 **인접 eNB 10~15셀 군집**
        # (`enb_cluster`) — 정본과 같은 함수다
        # 후보가 없으면(NR 가능 eNB 0개 · `build`) 추첨이 빈 목록에서 죽는다 — 호출부가 취소한다
        if not any(c.geo_status == "MAPPED" for c in cells):
            return None
        picked, code = _cells_in_one_sgg(cells, rng, 50)
        keys = {c.cell_key for c in enb_cluster(cells, picked[0])} if picked else set()
        return Target(cell_keys=keys, sgg_codes={code}) if keys else None
    if kind in _CLUSTER_KINDS:
        # 앵커 eNB 하나를 뽑고 가까운 eNB 를 통째로 더한다(`enb_cluster`). 다른 장애 셀은 `build` 가 eNB 째 덜어 낸
        # 뒤 여기로 온다(`_AVOID`). 앵커는 셀 하나를 고르게 뽑는다 — 셀이 많은 eNB 가 조금 더 자주 걸린다
        mapped = [c for c in cells if c.geo_status == "MAPPED"]
        if not mapped:
            return None
        if kind == "nsa_nr_leg":
            # **23번은 앵커를 트래픽 상위 대역에서 뽑는다**(2026-12-05 · F-756·F-772·F-776 세 번 미탐). graphio N-02 eNB 축은
            # eNB 하나의 NR 호를 5분 창까지 모아 분모 20 이상이어야 판정한다(불변규칙 5 · 확대는 5분까지 · 10-30 사용자 결정).
            # 아무 셀이나 앵커로 뽑으면 군집이 셀 1~3개짜리 한산한 eNB 들이 되어 낮에도 eNB 마다 12분에 NR 호 5~23건
            # (5분 버킷 2~10건)이었다 — 지정해서 잡힌 F-705(eNB 135481 · 12분 164건)와 달리 탐지 대상이 아니다. 대역은
            # 2번 행사장 `busy_cluster` 와 같은 식(상위 3% · 확정대장 G-1 「한산한 셀을 고르면 분모 20 을 못 채운다」)이고
            # 군집 크기(`enb_cluster` 10~15셀)는 그대로다. 대역 안에서 고르게 뽑아 같은 자리만 반복하지 않는다
            ranked = sorted(mapped, key=lambda c: -c.traffic_weight)
            band = ranked[:len(ranked) * 3 // 100] or ranked
            anchor = band[rng.randrange(len(band))]
        else:
            anchor = mapped[rng.randrange(len(mapped))]
        keys = {c.cell_key for c in enb_cluster(cells, anchor)}
        return Target(cell_keys=keys) if keys else None
    if kind == "enb_s1_outage":
        enb = _pick_node(cells, "enb_id", rng, S.FAULT.auto_node_min_share)
        return Target(cell_keys={c.cell_key for c in cells if c.enb_id == enb}, enb_id=enb)
    if kind in _CROWD_KINDS:
        keys = {c.cell_key for c in busy_cluster(cells, rng, want=8)}
        return Target(cell_keys=keys) if keys else None
    if kind in _AREA_KINDS:
        # 지진은 사이트 단위 정지 — 걸친 eNB 의 셀 전부다(`whole_enbs`)
        keys = (_disaster_area(cells, rng, 25, used) if kind == "natural_disaster"
                else {c.cell_key for c in whole_enbs(cells, area_cells(cells, rng, want=25))})
        return Target(cell_keys=keys) if keys else None
    if kind in _VENUE_KINDS:
        mapped = [c for c in cells if c.geo_status == "MAPPED"]
        if not mapped:
            return None
        enb = mapped[rng.randrange(len(mapped))].enb_id
        return Target(cell_keys={c.cell_key for c in cells if c.enb_id == enb}, enb_id=enb)
    if kind in _ROUTE_KINDS:
        # 25번은 노선 구간이었다(2026-11-07 · B안 · 25번 SON 은 2026-11-21 에 지웠다) — 정답 CORRIDOR 인데 방위각 띠(`corridor_cells`)는 도심
        # 셀 밀도에서 1km 안에 모여 10번 중 8번 POINT 였다. 노선 이웃 칸이 SON 이 손대는 전환 쌍이다.
        # 9번도 같다 — F-186 의 띠 15셀이 SCATTER 3.07km 였다(정답 CORRIDOR)
        target = _route_target(RAIL_ROUTES if kind == "mobility" and RAIL_ROUTES else routes, rng, kind, used)
        if target is not None:
            return target
    if kind in _PAIR_KINDS:
        # **방위각 ±25° 제약**을 쓴다 — `build_scenarios` 와 같은 함수다.
        # GPS 최근접 N셀은 등방 분포가 되어 `CORRIDOR` 가 아니라 `CLUSTER` 로
        # 떨어진다(`detector.geo_pattern` 의 `elong > 3.2`).
        mapped = [c for c in cells if c.geo_status == "MAPPED"]
        if not mapped:
            return None
        anchor, band = corridor_cells(cells, rng, want=18)
        if not band:
            return None
        return Target(
            cell_keys={anchor.cell_key} | {c.cell_key for c in band[:14]},
            cell_pairs=[(anchor.cell_key, c.cell_key) for c in band[:8]],
        )
    # auth_failure · ims_pdn · dns_degradation · dns_flap · external_server ·
    # external_path_latency · ue_model · apn_pdn_failure — 전국.
    # 도메인·기종·APN 은 `generator._bind_scenario_targets` 가 채운다.
    return Target()


def _resolve_target(raw: str | None, kind: str, cells: list[Cell],
                    rng: random.Random, routes=None,
                    used: dict[str, int] | None = None) -> Target | None:
    """target 문자열 → Target. 해석 불능이나 일치 셀 0개면 None (호출부가 cancelled 처리)."""
    text = (raw or "").strip()
    if not text:
        return _auto_target(kind, cells, rng, routes, used)

    if text.upper().startswith("SGG:"):
        code = text.split(":", 1)[1].strip()
        keys = _sgg_all(cells, code)
        return Target(cell_keys=keys, sgg_codes={code}) if keys else None

    if text.upper().startswith("CELL:"):
        # 셀 하나(2026-11-22 단위 표) — 표본이 적어 탐지되지 않을 수 있다(화면 경고 · `UNIT_WARN`)
        key = text.split(":", 1)[1].strip()
        return Target(cell_keys={key}) if any(c.cell_key == key for c in cells) else None

    if text.upper().startswith("ST:"):
        # 역 근처(2026-11-22 단위 표) — 23번 자동과 같은 정의(그 역에서 가까운 eNB `venue_enbs` 개의 셀 전부)
        got = _station_venue(cells, rng, None, only=station_key(text.split(":", 1)[1]))
        if got is not None and kind in _AREA_KINDS:
            got.cell_keys = {c.cell_key for c in whole_enbs(cells, [c for c in cells if c.cell_key in got.cell_keys])}
        return got

    if text.upper().startswith("ADM3:"):
        # 읍면동(`CM_CELL_GEO_MAP` ADM3 · 2026-11-22 단위 표) — 그 칸의 셀 전부. 사이트째 멈추는 kind 는 걸친 eNB 전부
        code = text.split(":", 1)[1].strip()
        have = ADM3_CELLS.get(code, set())
        mine = [c for c in cells if c.cell_key in have]
        if mine and kind in _AREA_KINDS:
            mine = whole_enbs(cells, mine)
        return Target(cell_keys={c.cell_key for c in mine}) if mine else None

    if text.upper().startswith("APN:"):
        # APN 축 시나리오(SC-19·SC-11)는 운영자가 APN 을 직접 고를 수 있어야
        # 한다. 범위는 전국이고 걸러지는 것은 그 APN 의 호다.
        apn = text.split(":", 1)[1].strip()
        return Target(apn=apn) if apn else None

    if text.upper().startswith("DOMAIN:"):
        # 도메인 축 시나리오(SC-05~06b)는 운영자가 도메인을 직접 고를 수 있어야
        # 한다(2026-10-30). 자동 선택만 있으면 소형 도메인이 걸렸을 때 다시 돌릴
        # 방법이 없다 — SC-06b 가 그랬다. 범위는 전국이고 걸러지는 것은 그
        # 도메인의 호다(`APN:` 과 같은 모양). 판정은 `scenarios._domain_hit` 의
        # 부분 문자열 규칙이다.
        dom = text.split(":", 1)[1].strip().lower()
        return Target(domain=dom) if dom else None

    if text.upper().startswith("ENB:"):
        num = text.split(":", 1)[1].strip()
        if "," in num:
            # 쉼표 목록은 받지 않는다 — eNB 하나가 뜻이다(17번 정지는 `enb_id` 하나만 끈다 · 둘을 받던 25번 SON 은
            # 2026-11-21 에 지웠다)
            print(f"  ! 대상 {text} — eNB 는 하나만 받는다", flush=True)
            return None
        mine = [c for c in cells if c.enb_id == num]
        if not mine:
            return None
        anchor0 = next((c for c in mine if c.geo_status == "MAPPED"), None)
        if kind in _PAIR_KINDS and anchor0 is not None:
            # 셀 쌍 장애(9·25번) — 그 eNB 의 셀을 앵커로 **이웃 셀과 짝을
            # 짓는다.** eNB 셀만 넣으면 짝이 없어 "옮겨 간 쪽에서 끊긴다"
            # (`_handover_failure` 의 Last 셀)가 서지 않는다.
            anchor, band = corridor_cells(cells, rng, want=18, anchor=anchor0)
            return Target(
                cell_keys={c.cell_key for c in mine} | {c.cell_key for c in band[:14]},
                enb_id=num,
                cell_pairs=[(anchor.cell_key, c.cell_key) for c in band[:8]])
        if kind in _AREA_KINDS and anchor0 is not None:
            near = whole_enbs(cells, area_cells(cells, rng, want=25, anchor=anchor0))
            return Target(cell_keys={c.cell_key for c in mine}
                          | {c.cell_key for c in near}, enb_id=num)
        if kind == "anchor_saturation" and anchor0 is not None:
            # 지도에서 찍은 eNB 를 앵커로 같은 군집 함수(2026-11-03)
            near = enb_cluster(cells, anchor0)
            return Target(cell_keys={c.cell_key for c in near},
                          sgg_codes={anchor0.adm_sgg_cd}, enb_id=num)
        if kind in _CROWD_KINDS and anchor0 is not None:
            # 군중 혼잡(14번) — 그 eNB 를 중심으로 **주변 상위 대역 셀**까지.
            # eNB 하나(3~6셀)로는 "역 일대"가 되지 않는다
            near = busy_cluster(cells, rng, want=8, anchor=anchor0)
            return Target(cell_keys={c.cell_key for c in mine}
                          | {c.cell_key for c in near}, enb_id=num)
        return Target(cell_keys={c.cell_key for c in mine}, enb_id=num)

    # ── 여러 eNB 를 한 장애로 (지도의 범위 주입 · 2026-10-28) ──────────────
    # eNB 하나는 호가 적어 최소 표본(분모 20)을 못 넘기고 묻히기 쉽다.
    # 그렇다고 eNB 마다 주입을 나누면 이력·정답이 N 건으로 쪼개져 "한
    # 장애"로 채점되지 않는다. `TARGET` 이 64자라 eNB 번호를 나열할 수도
    # 없어 **범위를 한 줄로** 받는다.
    #   TAC:<번호>                      그 TAC 의 셀 전부
    #   BOX:<남위>,<서경>,<북위>,<동경>  좌표 사각형 안의 셀 (지도 드래그)
    up = text.upper()
    if up.startswith("TAC:") or up.startswith("BOX:"):
        arg = text.split(":", 1)[1].strip()
        if up.startswith("TAC:"):
            if not arg.isdigit():
                return None
            mine = [c for c in cells if int(c.tac) == int(arg)]
        else:
            try:
                s_, w_, n_, e_ = (float(v) for v in arg.split(","))
            except ValueError:
                return None
            # 좌표가 없는 셀은 사각형 안팎을 말할 수 없다 — 넣지 않는다
            mine = [c for c in cells if c.geo_status == "MAPPED"
                    and s_ <= c.latitude <= n_ and w_ <= c.longitude <= e_]
        if not mine:
            return None
        keys = {c.cell_key for c in mine}
        anchor0 = next((c for c in mine if c.geo_status == "MAPPED"), None)
        if kind in _PAIR_KINDS and anchor0 is not None:
            # 셀 쌍 장애는 범위 안 앵커에서 이웃과 짝을 짓는다 — ENB: 와 같은 이유
            anchor, band = corridor_cells(cells, rng, want=18, anchor=anchor0)
            return Target(cell_keys=keys | {c.cell_key for c in band[:14]},
                          cell_pairs=[(anchor.cell_key, c.cell_key) for c in band[:8]])
        return Target(cell_keys=keys)

    head, _, num = text.partition("-")
    field = _NODE_FIELD.get(head.upper())
    if field and num.strip().isdigit():
        # 표기를 보존한다. 상용 노드 ID 는 0채움('0014')이고 사용자는 'SGW-14'
        # 로도 적는다 — 비교는 `_node_eq` 가 숫자로 맞추되, Target 에는 **셀
        # 마스터에 실린 표기**를 넣어야 `as_truth()` 의 expect_node 가
        # graphio 의 axis_ids 와 글자까지 같아진다.
        keys = {c.cell_key for c in cells if _node_eq(getattr(c, field), num)}
        if not keys:
            return None
        actual = next(getattr(c, field) for c in cells if _node_eq(getattr(c, field), num))
        return Target(cell_keys=keys, **{field: actual})

    return None  # 알 수 없는 형식 — 조용히 전국에 뿌리면 오히려 디버깅이 어려워진다


#: 역 → 셀(`CM_CELL_STATION_MAP` · graphio 가 만든다). 매일 부하 `DAILY:ST:<역 ID>` 가 읽는다. 해석(`build`)은 DB 를
#: 보지 않으므로 gen 이 기동·매일 부하 때 채워 둔다(`load_stations`). 역 ID 는 `STN-` 를 뗀 짧은 꼴이 키다
STATION_CELLS: dict[str, set[str]] = {}
STATION_NAMES: dict[str, str] = {}


#: 역 표시 이름 대응표(`STATION_ID → {ja, ko, …}`) — 화면 `/api/stations` 가 이 이름으로 역을 한 칸에 묶는다.
#: 매일 부하도 같은 이름으로 묶어야 「화면의 역 한 칸 = 장애 1건」이 된다(2026-11-25 · 渋谷 ID 3개가 장애 3건)
STATION_NAMES_FILE = Path(__file__).resolve().parents[2] / "config" / "station_names.json"


def station_display_names() -> dict:
    """대응표 전체. 파일이 없거나 깨졌으면 빈 표 — 이름은 DB 이름으로 남는다"""
    try:
        return json.loads(STATION_NAMES_FILE.read_text(encoding="utf-8")).get("stations", {})
    except (OSError, ValueError):
        return {}


def station_label(sid: str, db_name: str | None, names: dict) -> str:
    """역 하나의 표시 이름(일본어) — **화면(`status_api.api_stations`)과 매일 부하가 함께 쓰는 묶음 기준**"""
    return (names.get(sid) or {}).get("ja") or db_name or sid


def daily_groups(tokens: list[str]) -> list[list[str]]:
    """매일 부하 대상 토큰 → 장애 하나씩의 묶음. `ST:` 는 표시 이름(`STATION_NAMES`)이 같으면 한 묶음, 나머지는 하나씩.

    순서는 처음 나온 자리 그대로. 역 표를 아직 못 읽었으면(`STATION_NAMES` 빈 표) 이름을 몰라 ID 마다 하나다"""
    out: list[list[str]] = []
    by: dict[str, list[str]] = {}
    for tok in tokens:
        if tok.upper().startswith("ST:"):
            k = station_key(tok[3:])
            name = STATION_NAMES.get(k) or k
            if name in by:
                if tok not in by[name]:
                    by[name].append(tok)
                continue
            by[name] = [tok]
            out.append(by[name])
        else:
            out.append([tok])
    return out


def station_group(sid: str) -> list[str]:
    """역 ID → 표시 이름이 같은 역 ID 전부(화면의 역 한 칸). 역 표를 못 읽었거나 이름을 모르면 그 ID 하나"""
    k = station_key(sid)
    name = STATION_NAMES.get(k)
    return sorted(i for i, n in STATION_NAMES.items() if n == name) if name else [k]


def daily_token(group: list[str]) -> str:
    """묶음 → 대상 토큰 하나. 역 ID 가 여럿이면 `SG:<첫 ID>`(그 ID 와 표시 이름이 같은 역 전부), 하나면 예전 `ST:<id>`.

    ID 를 다 늘어놓지 않는 것은 칸 폭 때문이다 — `CM_DATAGEN_FAULT.TARGET` 이 `varchar(64)` 인데 渋谷 셋이면 74자다"""
    if len(group) > 1 and all(t.upper().startswith("ST:") for t in group):
        return "SG:" + station_key(group[0][3:])
    return group[0]


def daily_parts(text: str) -> set[str]:
    """대상(`DAILY:SG:a` · `DAILY:ST:a` · `ENB:…`) → 낱개 토큰 집합(`ST:a`, `ST:b`) — 겹침 검사용"""
    t = (text or "").strip()
    if t.upper().startswith("DAILY"):
        t = t[len("DAILY"):].lstrip(":").strip()
    head, _, val = t.partition(":")
    if head.upper() == "SG":
        return {"ST:" + i for i in station_group(val)}
    if head.upper() == "ST":
        return {"ST:" + station_key(val)}
    return {t} if t else set()


def station_key(sid: str) -> str:
    """`STN-35.68968-139.70035` · `35.68968-139.70035` → 짧은 꼴(설정·대상 칸에 적는 꼴)"""
    s = str(sid or "").strip()
    return s[4:] if s.upper().startswith("STN-") else s


#: 읍면동(ADM3) → 셀(`CM_CELL_GEO_MAP` · graphio 가 만든다 · 셀마다 한 칸). 대상 `ADM3:<코드>` 가 읽는다.
#: 역 표와 같이 gen 이 채워 둔다(`load_adm3`) — 해석은 DB 를 보지 않는다
ADM3_CELLS: dict[str, set[str]] = {}


def load_adm3(conn) -> int:
    """읍면동 → 셀 표를 다시 읽는다. 돌려준 값은 읍면동 수(표가 없으면 0 — `ADM3:` 대상은 셀 0개로 취소된다)"""
    with conn.cursor() as cur:
        cur.execute("SELECT AREA_CD, CONCAT(ENB_ID,'-',CELLNUM) FROM CM_CELL_GEO_MAP WHERE AREA_LEVEL='ADM3'")
        rows = cur.fetchall()
    cells: dict[str, set[str]] = {}
    for code, key in rows:
        cells.setdefault(str(code), set()).add(str(key))
    ADM3_CELLS.clear(); ADM3_CELLS.update(cells)
    return len(cells)


def load_stations(conn) -> int:
    """역 → 셀 표를 다시 읽는다. 돌려준 값은 역 수(표가 없거나 못 읽으면 0 — 역 대상 매일 부하는 걸리지 않는다)"""
    with conn.cursor() as cur:
        cur.execute("SELECT STATION_ID, STATION_NAME, CONCAT(ENB_ID,'-',CELLNUM) FROM CM_CELL_STATION_MAP")
        rows = cur.fetchall()
    cells: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    disp = station_display_names()
    for sid, name, key in rows:
        k = station_key(sid)
        cells.setdefault(k, set()).add(str(key))
        # 화면과 같은 표시 이름 — 장애 메모와 매일 부하 묶음(`daily_groups`)이 이것을 쓴다
        names[k] = station_label(sid, name, disp) or k
    STATION_CELLS.clear(); STATION_CELLS.update(cells)
    STATION_NAMES.clear(); STATION_NAMES.update(names)
    return len(cells)


def daily_cancel_note(raw: str | None) -> str | None:
    """매일 부하 대상이 해석 실패했을 때의 **정확한 사유** — 아니면 None(호출부의 일반 사유).

    역 ID 는 역 매핑(`CM_CELL_STATION_MAP` · 셀 마스터 전량에서 graphio 가 만든다)에 있는데 이 gen 의 셀 마스터(생성
    범위)에 그 셀이 하나도 없으면 「생성 범위 밖」이다(2026-11-21 · 阿佐ヶ谷 F-493~495). 그 역에 걸 셀이 없을 뿐 형식은
    맞다 — 「형식 오류」로 읽히면 사용자가 엉뚱한 데를 고친다
    """
    text = (raw or "").strip()
    if not text.upper().startswith("DAILY"):
        return None
    head, _, val = text[len("DAILY"):].lstrip(":").strip().partition(":")
    if head.upper() not in ("ST", "SG"):
        return None
    ids = station_group(val) if head.upper() == "SG" else [station_key(val)]
    if any(STATION_CELLS.get(i) for i in ids):
        return "생성 범위 밖 역(셀 0개) — 이 역의 셀은 생성기가 데이터를 만들지 않습니다"
    return "역 매핑에 없는 역 — CM_CELL_STATION_MAP 에 그 역 ID 가 없다"


def _daily_cells(text: str, cells: list[Cell]) -> set[str]:
    """매일 부하 대상 토큰 하나(`ST:` · `ENB:` · `CELL:`) → 그 셀(이 gen 의 셀 마스터에 있는 것만)"""
    head, _, val = text.partition(":")
    head, val = head.upper(), val.strip()
    have = {c.cell_key for c in cells}
    if head == "ST":
        return STATION_CELLS.get(station_key(val), set()) & have
    if head == "SG":
        # 역 묶음(화면의 역 한 칸 · 2026-11-25) — 표시 이름이 같은 역 ID 들의 셀을 합친다
        return set().union(*(STATION_CELLS.get(i, set()) for i in station_group(val))) & have
    if head == "ENB":
        return {c.cell_key for c in cells if str(c.enb_id) == val}
    if head == "CELL":
        return {val} & have
    return set()


def _shift_target(raw: str | None, start_ts: datetime,
                  cells: list[Cell]) -> Target | None:
    """`j-sc-24` 대상 — **설정의 자리(A·B 쌍)가 정한다.** A 는 그 자리의 `from_enb`, B 는 그 자리 안에서 순환.

    대상: 비면 첫 자리(예전 자동) · ``SITE:<이름>`` · ``ENB:<A>`` (2026-11-17 여러 자리). 화면에서 A 가 아닌
    eNB 를 골라 왔거나 모르는 자리면 받지 않는다(취소). 그 eNB 에 걸 수 있는 것처럼 보이고 실제로는
    다른 A 에 걸리면, 어디에 주입했는지를 화면과 데이터가 다르게 말한다.

    고른 A·B 는 이 장애의 `Target` 에 담긴다 — 다른 자리의 24번이 동시에 돌아도 서로의 A·B 를 쓰지 않는다.
    """
    # **매일 부하**(`DAILY` 머리 · 2026-11-21 · gen `cli._daily_load`) — 같은 A 에 부하만 걸고 B 는 고르지 않는다.
    # `shift_to` 가 비면 `scenarios.shift_split` 이 0 이라 분산·B 개통이 없다. 나머지 대상 형식은 그대로 뒤에 붙는다
    text = (raw or "").strip()
    daily = text.upper().startswith("DAILY")
    if daily:
        text = text[len("DAILY"):].lstrip(":").strip()
        if text.split(":", 1)[0].upper() in ("ST", "SG", "ENB", "CELL"):
            # 줄마다 정한 대상(2026-11-21 · 망 조작 「매일 같은 시각 부하」) — 24번 자리(A)가 아니어도 받는다.
            # 셀이 0개면 걸지 않는다(호출부가 해석 실패로 취소하고 사유를 남긴다)
            mine = _daily_cells(text, cells)
            if not mine:
                print(f"  ! 매일 부하 대상 {text} — 셀이 없다(역 매핑·셀 마스터에 없음) · 걸지 않는다", flush=True)
                return None
            enbs = sorted({k.rsplit("-", 1)[0] for k in mine})
            return Target(cell_keys=mine, enb_id=enbs[0] if len(enbs) == 1 else None)
    site = S.SHIFT.site_for(text)
    if site is None:
        return None
    a = site.from_enb
    mine = {c.cell_key for c in cells if c.enb_id == a}
    if daily:
        return Target(cell_keys=mine, enb_id=a) if mine else None
    b = S.shift_pick(int(start_ts.timestamp() // 60), site.standby_enbs)
    if not mine or b is None:
        return None
    return Target(cell_keys=mine, enb_id=a, shift_to=b)


#: **이전 fault 의 대상을 다시 쓴다** — `LIKE:<fault_id>` (2026-11-02 · 카드 15r2).
#: 같은 시나리오를 같은 셀에 다시 넣어 회차끼리 비교하려는 것이다. 셀 목록을
#: 직접 받지 않는 이유: `TARGET` 이 `varchar(64)` 라 셀 15개(약 150자)가
#: 들어가지 않고, 넓히는 것은 운영 스키마 DDL 이다. 대상은 fault_id 로 시드한
#: rng 로 정해지므로(`resolve_active`) 그 rng 를 다시 만들면 같은 대상이 나온다.
#: **원본이 자동 대상(TARGET 이 비어 있음)이었던 것만** 받는다 — 검사는
#: `control.add_fault` 가 한다(여기는 DB 를 보지 않는다).
LIKE_PREFIX = "LIKE:"


def like_fault_id(raw: str | None) -> int | None:
    """`LIKE:66` → 66. 형식이 아니면 `None`."""
    text = (raw or "").strip()
    if not text.upper().startswith(LIKE_PREFIX):
        return None
    num = text[len(LIKE_PREFIX):].strip()
    return int(num) if num.isdigit() else None


def target_rng(seed: int, fault_id: int) -> random.Random:
    """fault 한 건의 전용 rng — 대상 해석이 이것을 **처음으로** 쓴다.

    `resolve_active` 와 `LIKE:` 가 같은 식을 쓰게 한 자리에 둔다. 두 벌이면
    한쪽만 고쳐졌을 때 "같은 대상"이 조용히 다른 대상이 된다.
    """
    return random.Random(seed * 1_000_003 + fault_id)


#: 호율 없이 고를 때 모양 맞는 지역을 찾는 추첨 횟수 — 도쿄는 앵커 약 3% 가 맞는다(70/2,177). 초기값
DISASTER_SHAPE_TRIES = 300


def _disaster_area(cells: list[Cell], rng: random.Random, want: int,
                   used: dict[str, int] | None = None) -> set[str]:
    """호율을 못 읽을 때의 재해 지역 — 정답 모양(`expect_geo`)이 될 때까지 앵커를 다시 뽑는다(B안).

    못 찾으면 첫 추첨 지역을 쓰고 그 사실을 남긴다(지금과 같은 대상).
    """
    shape = (KIND_SPECS.get("natural_disaster") or {}).get("expect_geo")
    first = None
    for _ in range(DISASTER_SHAPE_TRIES):
        picked = whole_enbs(cells, area_cells(cells, rng, want=want))
        first = first if first is not None else picked
        if S.geo_shape(picked) == shape and target_key(c.cell_key for c in picked) not in (used or {}):
            return {c.cell_key for c in picked}
    print(f"  ! 자연재해 — 모양이 {shape} 인 지역을 못 찾았다 · 첫 추첨 지역을 쓴다", flush=True)
    return {c.cell_key for c in first or ()}


def _meshes(cells: list[Cell], fault: dict, load) -> list[tuple[str, float, list[Cell]]]:
    """`(메시, 평소 15분 인원, 그 메시의 셀)` 목록. 창고를 못 읽으면 빈 목록이다 — 호출부가 추첨으로 돌아간다."""
    if load is None:
        return []
    try:
        got = load(fault["start_ts"])
    except Exception as e:              # 창고 장애로 생성을 멈추지 않는다
        print(f"  ! 메시 인원 조회 실패 — 자동 대상은 군집 추첨({e})", flush=True)
        return []
    by_key = {c.cell_key: c for c in cells if c.geo_status == "MAPPED"}
    out = []
    for mesh in sorted(got or {}):
        people, keys = got[mesh]
        mine = [by_key[k] for k in sorted(keys) if k in by_key]
        if mine:
            out.append((mesh, people, mine))
    return out


def _busy_mesh(people: float, mine: list[Cell]) -> bool:
    return people >= S.FAULT.anchor_min_people and len(mine) >= S.FAULT.anchor_min_cells


def _congestion_target(cells: list[Cell], rng: random.Random, fault: dict, load,
                       used: dict[str, int] | None = None) -> Target | None:
    """14번 자동 대상 — 평소 사람이 있는 메시 하나와 가장 가까운 메시들의 **셀 전부**(2026-11-06 · F-155).

    Q-11 은 메시·정목 칸의 비율이라 칸 안 사람의 상당수가 나빠져야 선다. `busy_cluster` 의 8셀은
    메시 6칸에 흩어져 주입이 먹힌 셀(불량 51%)이 칸의 RTT 표본 1~11% 뿐이었고, 칸 비율이 0~7.9%
    에 그쳐 미탐이었다(F-129·F-155). 칸을 통째로 잡은 F-136(BOX · 776셀)은 칸 비율 40~57% 로 섰다.
    호는 늘리지 않으므로 범위가 넓어져도 생성량은 그대로다. 주입마다 후보 안에서 돌려 고른다.
    후보가 없거나 창고를 못 읽으면 None 이고 호출부가 kind 의 예전 추첨으로 돌아간다.

    17번도 쓴다 — N-01 도 칸의 비율인데 25셀은 셀이 많은 칸에서 몫이 절반 아래다(메시 셀 수로 본
    확률 61%). 칸을 통째로 잡으면 넘어오는 단말과 평소 단말의 비가 칸 크기와 상관없이 같다.
    """
    from .geo_lite import haversine_km

    meshes = _meshes(cells, fault, load)
    cand = [m for m in meshes if _busy_mesh(m[1], m[2])]
    if not cand:
        return None

    def centre(mine: list[Cell]) -> tuple[float, float]:
        return (sum(c.latitude for c in mine) / len(mine), sum(c.longitude for c in mine) / len(mine))

    def around(first) -> list:
        at = centre(first[2])
        return sorted(meshes, key=lambda m: (haversine_km(*at, *centre(m[2])), m[0]))[:S.FAULT.congestion_meshes]

    # 앞선 회차가 쓴 범위는 뒤로 — 키는 `build` 가 기록하는 대상 셀 지문과 같다
    first = _rotating(cand, lambda m: target_key(c.cell_key for n in around(m) for c in n[2]), used, rng)
    picked = around(first)
    print(f"  · 14번 대상 메시 {[m[0] for m in picked]} (후보 {len(cand)}칸)", flush=True)
    return Target(cell_keys={c.cell_key for m in picked for c in m[2]})


def _anchor_target(cells: list[Cell], rng: random.Random, fault: dict, load,
                   used: dict[str, int] | None = None) -> Target | None:
    """16번 자동 대상 — 평소 사람이 있는 1km 메시들 중에서 **주입마다 돌려** 고른다(2026-11-06).

    앵커 경합은 5G 단말이 있는 곳의 장애이고, 평소 한산한 칸에 걸면 대상 셀의 사람이 전부 장애가
    만든 사람이 된다(F-153). 가장 붐비는 칸으로 고정하지 않는다 — 바쁜 칸에서만 동작을 확인한 셈이
    되지 않게 조건을 넘는 칸 안에서 추첨한다. 군집은 그 메시 안에서만 짓는다 — 메시를 넘으면 표본이
    두 칸으로 갈려 어느 칸도 판정 표본에 닿지 못한다(F-153 · 53393575·53393584).
    후보가 없거나 창고를 못 읽으면 None 이고, 호출부가 전처럼 군집 추첨을 한다.
    """
    cand = [(mesh, mine) for mesh, people, mine in _meshes(cells, fault, load)
            if _busy_mesh(people, mine)]
    if not cand:
        print("  ! 16번 후보 메시가 없다 — 군집 추첨으로 돌아간다", flush=True)
        return None
    # 군집의 첫 셀은 메시마다 미리 정한다 — 순환 키(대상 셀 지문)를 후보마다 알아야 해서다.
    # 시드는 이 fault 의 rng 에서 한 번 뽑으므로 회차마다 다르고 같은 회차는 같다
    seed = rng.random()

    def first_of(mine: list[Cell]) -> Cell:
        return mine[random.Random(f"{seed}:{mine[0].cell_key}").randrange(len(mine))]

    mesh, mine = _rotating(cand, lambda m: target_key(c.cell_key for c in enb_cluster(m[1], first_of(m[1]))),
                           used, rng)
    first = first_of(mine)
    print(f"  · 16번 대상 메시 {mesh} (후보 {len(cand)}칸)", flush=True)
    return Target(cell_keys={c.cell_key for c in enb_cluster(mine, first)},
                  sgg_codes={first.adm_sgg_cd})


def _drop_surge_target(cells: list[Cell], rate, used: dict[str, int] | None = None) -> Target | None:
    """8번 연결 끊김 증가 자동 대상 — **판정할 수 있는 eNB 끼리** 군집을 짓는다(2026-11-24 사용자 결정 1 · 두 번째).

    * 첫 판은 앵커만 바쁜 eNB 로 고르고 군집은 `enb_cluster`(가까운 eNB 순)로 지었다. F-603 은 앵커 132433
      (C-04 분모 분당 약 234 · 셀 하나에 몰림)만 서고 붙은 이웃 eNB 두 곳(셀 8개 · 분당 0.2~1.8)은 표본이
      없어 5/13 에 멈췄다. 8번은 셀당 하한 호가 0 이라(11-23 결정 15) 원래 있던 호만큼만 분모가 나온다.
    * 그래서 군집 후보를 **C-04 분모율이 `FAULT.drop_enb_min_rate` 이상인 eNB** 로 좁힌다. 그 값은 graphio 최소
      표본 20건을 확대 창 5분으로 나눈 것이다 — 그보다 한산한 eNB 는 걸어도 판정 대상이 아니다. 판정은 eNB
      축으로 합해 한다(graphio `detection.enb_axis` · 결정 14) — 그래서 셀이 아니라 eNB 로 거른다.
    * 군집은 그 후보 셀만 넘긴 `enb_cluster`(10~15셀 · eNB 를 자르지 않음)다 — 크기 규칙은 다른 무선 kind 와 같다.
    * 앵커는 분모율이 큰 eNB 부터, 돌리기는 `_rotating` 과 같은 규칙(안 쓴 것 중 맨 앞 · 다 썼으면 가장 오래전).
      안 쓴 군집을 찾으면 멈춘다(군집을 다 지으면 한 번에 약 8초였다).
    * 분모율을 못 읽었거나 하한을 넘는 eNB 가 없으면(새벽) 하한 없이 분모율이 있는 eNB 전부를 후보로 한다 —
      그때 정답 셀 일부는 표본이 모자라 서지 않을 수 있다(설명의 「한산한 셀」).
    * 9번(`ran_radio`)·23번(`nsa_nr_leg`)은 바꾸지 않는다 — 그 판정이 흔들린다(케이 11-24).
    """
    succ = getattr(rate, "success", None) if rate else None
    if not succ:
        return None
    mapped = [c for c in cells if c.geo_status == "MAPPED"]
    floor = S.FAULT.drop_enb_min_rate
    pool = [c for c in mapped if succ.get(str(c.enb_id), 0.0) >= floor]
    note = f"C-04 분모 분당 {floor:g}건 이상 eNB"
    if not pool:
        pool = [c for c in mapped if succ.get(str(c.enb_id), 0.0) > 0.0]
        note = f"분당 {floor:g}건 넘는 eNB 가 없어 하한 없이"
    first: dict[str, Cell] = {}
    for c in sorted(pool, key=lambda c: c.cell_key):
        first.setdefault(str(c.enb_id), c)
    seen: list = []
    keys: set[str] = set()
    got = None
    for rank, enb in enumerate(sorted(first, key=lambda e: (-succ.get(e, 0.0), e)), 1):
        grp = enb_cluster(pool, first[enb])
        key = target_key(c.cell_key for c in grp)
        if not grp or key in keys:
            continue
        keys.add(key)
        seen.append((rank, key, grp))
        if not used or key not in used:
            got = seen[-1]
            break
    if got is None and seen:
        got = min(seen, key=lambda x: used[x[1]])
    if got is None:
        print("  ! 8번 연결 끊김 증가 — C-04 분모율이 있는 eNB 가 없다 · 예전 군집 추첨으로 간다", flush=True)
        return None
    rank, _, grp = got
    enbs = sorted({str(c.enb_id) for c in grp})
    per = " · ".join(f"{e} {succ.get(e, 0.0):.1f}" for e in enbs)
    print(f"  · 8번 대상 eNB {len(enbs)}곳 셀 {len(grp)} ({note} · 앵커 호 많은 순 {rank}번째) — "
          f"eNB별 C-04 분모 분당 {per}", flush=True)
    return Target(cell_keys={c.cell_key for c in grp})


def _outage_target(cells: list[Cell], rng: random.Random, rate,
                   used: dict[str, int] | None = None) -> Target | None:
    """eNB 정지 자동 대상 — 셀과 평소 호가 충분한 eNB 를 주입마다 돌려 고른다(2026-11-07).

    호가 적은 eNB 는 멈춰도 D4 가 평소의 빈 분과 가르지 못한다. 호율을 못 읽으면 None 이고
    호출부가 셀 수로만 고른다.
    """
    if not rate:
        return None
    per: dict = {}
    for c in cells:
        per.setdefault(c.enb_id, []).append(c)
    cand = sorted(e for e, mine in per.items() if len(mine) >= S.FAULT.outage_min_cells
                  and rate.get(str(e), 0.0) >= S.FAULT.outage_min_rate)
    if not cand:
        print("  ! eNB 정지 후보가 없다 — 셀 수로만 고른다", flush=True)
        return None
    enb = _rotating(cand, lambda e: target_key(c.cell_key for c in per[e]), used, rng)
    print(f"  · eNB 정지 대상 {enb} (후보 {len(cand)}개)", flush=True)
    return Target(cell_keys={c.cell_key for c in per[enb]}, enb_id=enb)


#: 지금 켜진 매일 부하 묶음의 대상 토큰(`ST:`·`ENB:`·`CELL:`) — 23번 역 고르기가 그 역을 피한다(2026-11-22).
#: gen 이 틱마다 `cli._daily_load` 에서 채운다. 해석(`build`)은 DB 를 보지 않는다
DAILY_TOKENS: list[str] = []


def walk_path(cells: list[Cell], start: Cell, goal: tuple[float, float], arrive: list[Cell],
              skip: set[str]) -> list[Cell]:
    """``start`` 셀에서 ``goal``(위도, 경도) 쪽으로 셀을 한 걸음씩 잇는 길 — 2번 행사장 사람들이 역에서 걸어오는 길.

    한 걸음은 ``goal`` 쪽으로 다가가는 셀 중 **가장 가까운 셀**이고, 그 걸음의 절반 이상은 ``goal`` 쪽으로 다가가야
    한다(옆으로 새지 않게 · 절반은 초기값). ``arrive`` 셀(행사장)이 다음 걸음보다 가까우면 도착이다. 좌표가 같은
    셀(섹터)은 한 번만 밟고, ``skip`` 셀은 밟지 않는다. 대상 고르기(`_station_venue` · 길이 조건)와 생성기
    (`pemdb1._crowd_plan`)가 **같은 함수**를 쓴다 — 두 벌이면 고를 때 3셀이던 길이 생성할 때 다른 길이가 된다
    """
    from .generator import _dist_m

    gy, gx = goal
    kx = math.cos(math.radians(gy))

    def to_g(c) -> float:
        return math.hypot((c.latitude - gy) * 111_320.0, (c.longitude - gx) * 111_320.0 * kx)

    mapped = [c for c in cells if c.latitude is not None and c.longitude is not None and c.cell_key not in skip]
    cur = start
    path = [cur]
    seen = {(cur.latitude, cur.longitude)}
    while True:
        dv = to_g(cur)
        reach = min((_dist_m(cur, c) for c in arrive), default=0.0)
        best, bd = None, None
        for c in mapped:
            if (c.latitude, c.longitude) in seen:
                continue
            d = _dist_m(cur, c)
            if to_g(c) < dv - d / 2.0 and (bd is None or (d, c.cell_key) < (bd, best.cell_key)):
                best, bd = c, d
        if best is None or bd >= reach:
            return path
        path.append(best)
        seen.add((best.latitude, best.longitude))
        cur = best


def station_start(station_cells: list[Cell], skip: set[str]) -> Cell | None:
    """역 셀 중 ``skip``(행사장) 밖이고 역 중심에 가장 가까운 셀 — 걷는 길의 출발 셀"""
    mine = [c for c in station_cells if c.latitude is not None]
    out = [c for c in mine if c.cell_key not in skip]
    if not out:
        return None
    cy = sum(c.latitude for c in mine) / len(mine)
    cx = sum(c.longitude for c in mine) / len(mine)
    k = math.cos(math.radians(cy))
    return min(out, key=lambda c: (math.hypot(c.latitude - cy, (c.longitude - cx) * k), c.cell_key))


#: 2번 행사장 자동 대상 — 역에서 행사장까지 걷는 길의 최소 셀 수(2026-11-26 케이 결정 「3셀 이상」 · 사용자 「역에서 해당 셀까지
#: 이동 동선」). 역 바로 옆 eNB 를 고르면 길이 2셀이라 걷는 모습이 보이지 않았다
VENUE_MIN_PATH = 3


def _station_venue(cells: list[Cell], rng: random.Random,
                   used: dict[str, int] | None = None, only: str | None = None,
                   load=None, fault: dict | None = None) -> Target | None:
    """23번 자동 대상 — **역 하나 근처 eNB 5~6개**(2026-11-22 사용자 결정 ① · `venue_enbs`).

    행사장은 역 앞에 모이고, eNB 하나(셀 3개 · 활성 20명 안팎)는 정체 인원이 판정 하한에 닿지 못했다(F-499·F-508).
    역은 `CM_CELL_STATION_MAP`(`STATION_CELLS`) 중 이 셀 마스터에 셀이 있는 것이다. 역 셀의 중심에서 eNB 셀
    중심까지 가까운 순으로 eNB 를 고르고 그 eNB 의 셀 전부를 건다(셀을 덜면 같은 기지국의 가입자가 갈린다).

    * 매일 부하가 걸린 역(`DAILY_TOKENS`)은 피한다 — 그 역과 같은 이름의 다른 역사도, 그 셀이 든 eNB 도, 그 셀과 같은
      동(읍면동)에 걸치는 후보도(다 빠지면 거르지 않는다 · 12-05).
    * 활성 장애 셀은 `build` 가 후보 셀(`cells`)에서 eNB 째 덜어 넘긴다 — 여기서 따로 보지 않는다.
    * 역 표를 못 읽었으면(빈 표) None — 호출부가 예전 eNB 하나 고르기로 돌아간다.
    * ``only`` — 그 역 하나(대상 `ST:<역>` · 운영자가 골랐다). 매일 부하 역도 피하지 않는다(사람이 고른 것이다)
    * **사람이 아주 많은 곳은 되도록 피한다**(2026-11-26 사용자 답 11). 창고의 평소 메시 인원(``load`` · `_meshes`)을
      후보 eNB 셀에 셀 수 비율로 나눠 더하고, 후보 평균보다 많은 후보를 뺀다(평균 이하가 하나도 없으면 빼지 않는다).
      평소 1,000명인 곳에 사람을 더해도 사람이 더 몰려 보이기는 하지만 같은 인원을 옮겨 오는 몫이 커진다.
      창고를 못 읽으면 예전처럼 고른다
    """
    from .geo_lite import haversine_km

    if not STATION_CELLS:
        return None
    mapped = [c for c in cells if c.geo_status == "MAPPED"]
    by_key = {c.cell_key: c for c in mapped}
    daily: set[str] = set()
    for tok in (() if only else DAILY_TOKENS):
        daily |= _daily_cells(tok, cells)
    daily_names = {STATION_NAMES.get(station_key(t[3:])) for t in (() if only else DAILY_TOKENS)
                   if t.upper().startswith("ST:")}
    hot_enbs = {by_key[k].enb_id for k in daily if k in by_key}
    per: dict = {}
    for c in mapped:
        if c.enb_id not in hot_enbs:
            per.setdefault(c.enb_id, []).append(c)
    if not per:
        return None
    centre = {e: (sum(c.latitude for c in m) / len(m), sum(c.longitude for c in m) / len(m))
              for e, m in per.items()}
    lo, hi = S.FAULT.venue_enbs
    n = rng.randint(lo, hi)
    cand: dict[str, tuple[str, list]] = {}
    for sid in ([only] if only else sorted(STATION_CELLS)):
        mine = [by_key[k] for k in sorted(STATION_CELLS.get(sid, ())) if k in by_key]
        if not mine or STATION_NAMES.get(sid) in daily_names or {c.cell_key for c in mine} & daily:
            continue
        at = (sum(c.latitude for c in mine) / len(mine), sum(c.longitude for c in mine) / len(mine))
        near = _venue_off_station(cells, per, centre, mine, at, n)
        if near is None:
            continue
        # 같은 eNB 묶음이 되는 역(한 역의 역사 여럿 · 붙은 두 역)은 한 후보다
        cand.setdefault(target_key(c.cell_key for e in near for c in per[e]), (sid, near))
    if not cand:
        print(f"  ! 역 {only} — 생성 범위에 셀이 없다" if only
              else "  ! 23번 후보 역이 없다 — eNB 하나 고르기로 돌아간다", flush=True)
        return None
    # **매일 부하와 같은 동(읍면동)도 피한다**(2026-12-05 · 2번 F-790). 역·eNB 만 피하니 행사장이 매일 저녁 부하(渋谷·新宿
    # 18:01~20:01)와 같은 동에 서서, 그 동의 체감 칸 조각이 칸·셀 잇기로 부하 사건에 붙어 2번이 그 안에 묻혔다. 다 빠지면
    # 거르지 않는다(붐비는 역 피하기와 같은 방식) — 새 기준값은 없다
    daily_emd = {by_key[k].adm_emd_cd for k in daily if k in by_key and by_key[k].adm_emd_cd}
    if daily_emd and len(cand) > 1:
        apart = {k: v for k, v in cand.items() if not ({c.adm_emd_cd for e in v[1] for c in per[e]} & daily_emd)}
        if apart and len(apart) < len(cand):
            print(f"  · 23번 매일 부하 동 피함 — 후보 {len(cand)}개 중 {len(cand) - len(apart)}개 뺌", flush=True)
            cand = apart
    meshes = _meshes(cells, fault, load) if (load is not None and fault is not None and not only) else []
    if meshes and len(cand) > 1:
        share: dict[str, float] = {}
        for _, people, mine in meshes:
            for c in mine:
                share[c.cell_key] = share.get(c.cell_key, 0.0) + people / len(mine)
        crowd = {k: sum(share.get(c.cell_key, 0.0) for e in near for c in per[e]) for k, (_, near) in cand.items()}
        mean = sum(crowd.values()) / len(crowd)
        calm = {k: v for k, v in cand.items() if crowd[k] <= mean}
        if calm:
            print(f"  · 23번 붐비는 역 피함 — 후보 {len(cand)}개 중 평소 인원 평균({mean:,.0f}명) 위 {len(cand) - len(calm)}개 뺌",
                  flush=True)
            cand = calm
    key = _rotating(sorted(cand), lambda k: k, used, rng)
    sid, near = cand[key]
    keys = {c.cell_key for e in near for c in per[e]}
    print(f"  · 역 근처 대상 {STATION_NAMES.get(sid, sid)} · eNB {len(near)}개 {sorted(map(str, near))}"
          f" · 셀 {len(keys)}개 (후보 역 {len(cand)}개)", flush=True)
    return Target(cell_keys=keys, enb_id=near[0] if len(near) == 1 else None, station=sid)


def _venue_off_station(cells: list[Cell], per: dict, centre: dict, station_cells: list[Cell],
                       at: tuple[float, float], n: int) -> list | None:
    """역에서 **조금 떨어진** 행사장 eNB ``n`` 개 — 역에서 걷는 길(`walk_path`)이 `VENUE_MIN_PATH` 셀 이상인 곳 중 역에
    가장 가까운 곳(2026-11-26 케이 결정). 역에서 가까운 eNB 부터 행사장 중심 후보로 보고, 그 eNB 에서 가까운 ``n`` 개를
    행사장으로 묶는다. 역 셀이 든 eNB 는 행사장에 넣지 않는다. 길이 조건을 채우는 곳이 없으면 None(그 역은 후보 아님)"""
    from .geo_lite import haversine_km

    own = {c.enb_id for c in station_cells}
    pool = [e for e in per if e not in own]
    for seed in sorted(pool, key=lambda e: (haversine_km(*at, *centre[e]), str(e))):
        c0 = centre[seed]
        near = sorted(pool, key=lambda e: (haversine_km(*c0, *centre[e]), str(e)))[:n]
        venue = [c for e in near for c in per[e]]
        keys = {c.cell_key for c in venue}
        start = station_start(station_cells, keys)
        if start is None:
            continue
        gy = sum(c.latitude for c in venue) / len(venue)
        gx = sum(c.longitude for c in venue) / len(venue)
        if len(walk_path(cells, start, (gy, gx), venue, keys)) >= VENUE_MIN_PATH:
            return near
    return None


def _venue_target(cells: list[Cell], rng: random.Random, fault: dict, load,
                  used: dict[str, int] | None = None) -> Target | None:
    """23번 자동 대상 — 평소 사람이 있는 메시의 **eNB 하나**를 주입마다 돌려 고른다(2026-11-07).

    `_ul_confirm` 은 셀·1분 안 후보의 서버 2곳을 본다. 8셀에 나눠 걸면 후보가 셀·분마다 한 줄뿐이라
    혼잡이어도 비트가 지워졌다(F-165 · 후보 36행 중 4행). 호를 적은 셀에 몰아 그 조건을 채운다.
    셀이 많은 eNB 는 같은 호가 다시 나뉘므로 `crowd_enb_cells` 안에서만 고른다.
    후보가 없거나 창고를 못 읽으면 None 이고 호출부가 무작위 eNB 로 돌아간다.
    """
    lo, hi = S.FAULT.crowd_enb_cells
    per: dict = {}
    for c in cells:
        per.setdefault(c.enb_id, []).append(c)
    busy = {c.enb_id for _, people, mine in _meshes(cells, fault, load)
            if people >= S.FAULT.anchor_min_people for c in mine}
    cand = sorted(e for e in busy if lo <= len(per[e]) <= hi)
    if not cand:
        print("  ! 23번 후보 eNB 가 없다 — 무작위 eNB 로 돌아간다", flush=True)
        return None
    enb = _rotating(cand, lambda e: target_key(c.cell_key for c in per[e]), used, rng)
    print(f"  · 23번 대상 eNB {enb} (후보 {len(cand)}개)", flush=True)
    return Target(cell_keys={c.cell_key for c in per[enb]}, enb_id=enb)


def _quake_arg(text: str) -> dict | None:
    """`QUAKE:` 뒤 → `{"region","lat","lon","magnitude","depth_km"}`. 꼴이 틀리면 None.

    * `QUAKE:<진원역>[,<규모>]` — 진원역은 `A`~`D` 또는 이름(`pemdb1.fault.quake_regions`)
    * `QUAKE:<위도>,<경도>[,<규모>[,<깊이 km>]]` — 깊이를 안 주면 가장 가까운 진원역 값이다
    2026-11-14 전에는 세 번째 값이 진도였다 — 진도는 이제 규모·깊이·거리로 계산한다
    """
    parts = [p.strip() for p in text.split(":", 1)[1].split(",") if p.strip()]
    out = {"region": None, "lat": None, "lon": None, "magnitude": None, "depth_km": None}
    try:
        if parts and not _is_num(parts[0]):
            S.quake_region(name=parts[0])  # 모르는 이름이면 ValueError
            out["region"] = parts[0]
            rest = parts[1:]
            if len(rest) > 1:
                return None
            if rest:
                out["magnitude"] = float(rest[0])
            return out
        out["lat"], out["lon"] = float(parts[0]), float(parts[1])
        rest = parts[2:]
        if len(rest) > 2:
            return None
        if rest:
            out["magnitude"] = float(rest[0])
        if len(rest) > 1:
            out["depth_km"] = float(rest[1])
    except (IndexError, ValueError):
        return None
    return out


def _is_num(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def _quake_step(fault: dict, cells: list[Cell], target: Target, given: dict | None,
                mode: str | None = None, place_names: dict | None = None,
                avoid: set[str] | None = None) -> dict | None:
    """27번 지진 한 건과 폭주 지역·정지 eNB(2026-11-14 사용자 결정 B).

    진앙은 **실제 진원역**(`S.FAULT.quake_regions` · 도쿄 한가운데가 아니다)에서 정한다 —
    `QUAKE:` 지정이면 그 값, 셀 대상(`ENB:`·`BOX:` 등)을 주면 그 셀 중심에서 **가장 가까운 진원역**,
    자동이면 장애 ID 시드로 고른다. 깊이·규모도 시드로 뽑는다 — 틱마다·gen 재시작마다 같은 지진이다.
    규모는 폭주 셀이 서는 값 이상에서 뽑는다(`S.quake_mag_floor`). 그 진원역에서 범위 끝 규모로도
    폭주 셀이 안 서거나 좌표 있는 셀이 없으면 None(취소)
    """
    fid = int(fault["fault_id"])
    qrng = random.Random(f"quake:{fid}")
    want = S.DISASTER_AREA_CELLS.get(mode or "local", S.DISASTER_AREA_CELLS["local"])
    arv = S.quake_arv()
    g = given or {}
    region = g.get("region")
    if region is None and g.get("lat") is None and target.cell_keys:
        by_key = {c.cell_key: c for c in cells}
        pts = [by_key[k] for k in target.cell_keys if k in by_key and by_key[k].geo_status == "MAPPED"]
        if pts:
            la = sum(c.latitude for c in pts) / len(pts)
            lo = sum(c.longitude for c in pts) / len(pts)
            region = S.quake_region(la, lo)[0]
            print(f"  · F-{fid} 27번 — 고른 셀 가까운 진원역 {region} 에서 진앙을 정한다", flush=True)
    # **좌표로 준 진앙은 그 자리 이름이다**(2026-11-16 사용자 "진원지가 왜 내 맘대로 안 되는데"). 전에는 가장
    # 가까운 진원역 이름을 빌려 도쿄 한가운데(35.68, 139.76)가 「千葉県北西部」로 나왔다. 셀 마스터 범위 밖
    # (바다 등)이면 가까운 진원역 이름 + 付近. 깊이는 지정하지 않으면 지금처럼 가까운 진원역 값이고, d 는 기본값
    # (`QUAKE_D_UNNAMED`)이다 — graphio·gen-ui 가 진원 지명으로 d 를 찾으므로 진원역이 아닌 이름이면 기본값을 쓴다
    named = g.get("lat") is None
    q = S.quake_new(qrng, region, g.get("lat"), g.get("lon"), g.get("magnitude"), g.get("depth_km"),
                    mag_floor=S.quake_mag_floor(cells, want, arv),
                    fault_type_d=None if named else S.QUAKE_D_UNNAMED)
    hypo = None
    if q is not None:
        hypo = q["region"] if named else (S.quake_place_name(cells, q["lat"], q["lon"], place_names)
                                          or f"{q['region']}付近")
    if q is None:
        print(f"  ! F-{fid} 27번 — 규모 범위 끝에서도 진도 {S.FAULT.quake_surge_intensity} 이상 셀이 "
              f"{want}개 서지 않는다 · 걸지 않는다", flush=True)
        return None
    area, dead, dead_cells = S.quake_plan(cells, q, qrng, want, arv)
    if avoid and region is None and not g and set(area) & avoid:
        # **자동 진원역이 다른 장애 위면 다른 진원역**(2026-11-20 사용자 결정 · F-461 이 30번 荒川区 셀 19개 위에 섰다).
        # 진원역 목록 순서로 보고 폭주 지역이 활성 장애 셀에 닿지 않는 첫 곳을 쓴다. 그 진원역의 난수는 장애 ID 와
        # 진원역 이름으로 시드한다 — 틱마다·gen 재시작마다 같은 지진이다. 모두 닿으면 처음 지진 그대로(`build` 가 남긴다)
        for reg in S.FAULT.quake_regions:
            if reg[0] == q["region"]:
                continue
            r2 = random.Random(f"quake:{fid}:{reg[0]}")
            q2 = S.quake_new(r2, reg[0], None, None, None, None,
                             mag_floor=S.quake_mag_floor(cells, want, arv))
            if q2 is None:
                continue
            a2, d2, dc2 = S.quake_plan(cells, q2, r2, want, arv)
            if a2 and not set(a2) & avoid:
                q, area, dead, dead_cells, hypo = q2, a2, d2, dc2, q2["region"]
                print(f"  · F-{fid} 27번 — 자동 진원역을 활성 장애 셀을 피해 {reg[0]} 로 옮겼다", flush=True)
                break
    if not area:
        print(f"  ! F-{fid} 27번 — 진도 {S.FAULT.quake_surge_intensity} 이상 셀이 없어 폭주 지역을 못 잡는다",
              flush=True)
        return None
    # 정지 셀 둘레(가장 가까운 살아 있는 셀) — 재배치·혼잡이 정지 셀 바로 옆에 걸리게 지역에 더한다(2026-11-16
    # 사용자 "정지 eNB 둘레 과부하"). 폭주(호 추가)는 `area` 만이다 — 둘레는 폭주 셀이 아니다
    ring = [k for k in S.quake_ring_cells(cells, dead_cells) if k not in area]
    inten = S.quake_cell_intensity([c for c in cells if c.cell_key in area or c.cell_key in ring], q, arv)
    row = {"quake_id": f"Q-F{fid}", "fault_id": fid, "source": "SCENARIO",
           # 문자열로 둔다 — 정답지(JSON)에 그대로 실리고 MySQL datetime 도 이 꼴을 받는다
           "origin_time": fault["start_ts"].strftime("%Y-%m-%d %H:%M:%S"),
           # 진원 지명 — 진원역 이름(기상청 진앙 지명처럼 진원 쪽 이름이다). 전에는 진앙에 가장 가까운 셀의
           # 시도·시군구였는데, 진앙이 바다·땅속 깊은 곳이라 그 셀은 진원과 상관없는 곳이 된다
           "hypo_name": hypo,
           **q, "down_enb_cnt": len(dead), "down_cell_cnt": len(dead_cells)}
    hi = max(inten.values()) if inten else None
    print(f"  · F-{fid} 27번 지진 {hypo} M{q['magnitude']} 깊이 {q['depth_km']}km 진앙 진도 "
          f"{q['intensity']} — 폭주 지역 셀 {len(area)} · 정지 둘레 셀 {len(ring)} · 최대 진도 "
          f"{'산출 불가' if hi is None else f'{hi:.2f}'} · 정지 eNB {len(dead)} · 셀 {len(dead_cells)}"
          f"{'' if arv else ' (지반 표 없음 · 거리만)'}", flush=True)
    return {"row": row, "area": area, "ring": ring, "dead": dead, "dead_cells": dead_cells,
            "intensity": {k: round(v, 2) for k, v in sorted(inten.items())}}


def build(fault: dict, cells: list[Cell], anchor: datetime,
          rng: random.Random, seed: int | None = None,
          enb_rate=None, routes=None, nr_on=None, mesh_load=None,
          history: TargetHistory | None = None,
          place_names: dict | None = None,
          busy: set[str] | None = None) -> Scenario | None:
    """CM_DATAGEN_FAULT 한 행을 Scenario 로 바꾼다.

    ``busy`` 는 지금 걸린 **다른** 장애의 셀이다(`resolve_active`) — 자동 대상만 이것을 피한다(`_AVOID`).

    시간창은 anchor(분 인덱스 0의 시각) 기준 분 좌표로 옮긴다 — Scenario 가
    intensity() 로 스스로 창을 자르므로, 창 밖 분에 걸려 있어도 무해하다.

    **`STEPS`·`series_offset` 시나리오의 지속시간은 fault 행이 아니라 파형이
    정한다.** `steps` 의 마지막 경과분보다 짧게 자르면 "80% → 50% → 20%" 의
    뒷 구간이 사라져 계단이 보이지 않고, `series_offset` 을 더하지 않으면 늦게
    시작한 계열이 끝에서 잘린다. UI 가 준 길이는 **하한**으로 쓴다.
    """
    spec = KIND_SPECS.get(fault["kind"])
    if spec is None:
        return None
    like = like_fault_id(fault.get("target"))
    # 16번은 NR 가능 eNB 안에서만 고른다(2026-11-05 사용자 결정) — 불가 eNB 에는 SA 세션이 없어
    # 걸어도 아무 일이 없다. 자동·`ENB:`·`BOX:`·`TAC:`·`SGG:` 가 한 길로 지나게 후보 셀을 좁힌다
    pick = cells
    # 23번 5G 접속 불량(`nsa_nr_leg`)도 같다(2026-11-23 · 인접 eNB 군집으로 바꾸며) — NR 가능 eNB 가 아니면 NR 레그
    # 시도 자체가 없어 걸어도 아무 일이 없다
    if fault["kind"] in ("anchor_saturation", "nsa_nr_leg") and nr_on is not None:
        pick = [c for c in cells if nr_on(str(c.enb_id))]
    mode = None
    raw_target = fault.get("target")
    quake_in = None
    if fault["kind"] == "natural_disaster":
        # 기지국 정지 배치 — 대상 앞머리 `LOCAL:`·`WIDE:`(또는 그 낱말만). 장애 테이블에 인자 칸이
        # 없어(DDL 없이) 대상 문자열로 받는다. 기본 ``local``. **진원 지정보다 먼저 뗀다** — `WIDE:QUAKE:B,6.2`
        # (넓은 지역 80셀 + 진원 지정 · 2026-11-15 사용자 "일단 80개로 해보자")
        mode, raw_target = _disaster_mode(raw_target)
    if fault["kind"] == "natural_disaster" and (raw_target or "").strip().upper().startswith("QUAKE:"):
        # 지진 지정(2026-11-14) — `QUAKE:<진원역>[,<규모>]` · `QUAKE:<위도>,<경도>[,<규모>[,<깊이>]]`
        quake_in = _quake_arg(raw_target)
        if quake_in is None:
            print(f"  ! 27번 대상 {raw_target} — QUAKE:<진원역 A~D>[,<규모>] 또는 "
                  f"QUAKE:<위도>,<경도>[,<규모>[,<깊이>]] 꼴이 아니다", flush=True)
            return None
        raw_target = None
    rng_pct = None
    if fault["kind"] in ROUTE_RANGE_KINDS:
        # 15번 범위(%) — 앞머리를 떼고 본다. 앞머리 없는 자동 대상(API 직접 호출)도 기본 범위다.
        # `LIKE:` 는 앞머리 **뒤**에 온다(`ROUTE%:50:LIKE:9` · `control._check_like` 가 그렇게 적는다)
        rng_pct, raw_target = route_range_of(raw_target)
        like = like_fault_id(raw_target)
    # 자동 대상 순환(`TargetHistory`) — 앞선 회차가 쓴 대상. 지정 대상·`LIKE:` 는 보지 않는다
    # (자연재해 `LOCAL:`·`WIDE:` 앞머리는 배치라 떼고 본다)
    group = _rotate_group(fault["kind"])
    auto = not (raw_target or "").strip() and like is None and quake_in is None
    if auto or like is not None:
        # 자동 대상(과 그것을 다시 쓰는 `LIKE:`)은 중심부에서 — 지정 대상은 사람이 고른 그대로다(`_layout_pick`)
        pick = _layout_pick(fault["kind"], pick)
    used = (history.used(group, int(fault["fault_id"])) if history is not None and group and auto
            else None)
    if used is not None and fault["kind"] in _AUTO_NODE:
        # **이 시나리오가 앞서 쓴 노드는 가장 최근에 쓴 것으로 친다**(2026-11-09 · 20번 F-209·F-226 이 둘 다
        # SGW-6). 순환 기록은 같은 종류 노드를 쓰는 시나리오끼리 나눠 써서, 후보가 적은 전국형(SGW 5대 ·
        # `auto_wide_min_share`)은 다른 시나리오가 나머지를 최근에 쓰면 "가장 오래전에 쓴" 자기 노드로
        # 돌아왔다. 시나리오 몫 기록의 노드를 맨 뒤로 민다 — 후보가 하나면 그대로 고른다
        # **몫은 kind 가 아니라 시나리오 번호다**(2026-11-10 · 19번 F-243 이 직전 F-216 과 같은 MME-3). 10·19번은
        # 둘 다 `mme_overload` 라 `kind:` 몫을 나눠 써서, 10번이 다른 MME 를 최근에 쓰면 19번 자기 직전 노드가
        # "가장 오래전" 이 되어 다시 골랐다. 번호 몫 기록이 아직 없으면(전환 직후) 옛 `kind:` 몫을 본다
        fid = int(fault["fault_id"])
        own = history.used(_own_group(fault), fid) or history.used(f"kind:{fault['kind']}", fid)
        used = {**used, **{k: OWN_ROTATE_OFFSET + f for k, f in own.items()}}
    def _resolve_with(pick: list[Cell]) -> Target | None:
        if fault["kind"] == "capacity_shift":
            target = _shift_target(fault.get("target"), fault["start_ts"], cells)
        elif quake_in is not None:
            # 지역은 아래 지진 단계가 진앙으로 정한다 — 여기서는 비워 둔다
            target = Target(cell_keys=set())
        elif fault["kind"] == "natural_disaster" and not (raw_target or "").strip() and like is None:
            # 자동 — 지역은 아래 지진 단계가 진원역에서 정한다(2026-11-14 · 폭주 = 진도 3 이상 셀). 전에는 정지 eNB
            # 호율이 가장 높은 지역(`_busy_disaster_area`)을 먼저 고르고 그 중심을 진앙으로 썼다 — 진앙이 도심이 됐다
            target = Target(cell_keys=set())
        elif like is not None:
            # 원본 fault 의 rng 는 **대상 해석에만** 쓴다(조이 결정). 나머지 난수
            # (`place` 의 파형·셀 순서 등)는 이 fault 의 rng 다 — 회차가 독립이다
            if seed is None:
                return None
            lrng = target_rng(seed, like)
            if fault["kind"] in ROUTE_RANGE_KINDS:
                # **원본이 고른 길을 그대로 탄다**(2026-11-09 · 에스터 발견). 원본은 자동 대상이라 순환 기록
                # (`used`)을 보고 골랐다 — 같은 rng 라도 `used` 가 다르면 다른 구간이 된다. 원본 번호의 기록을 쓴다.
                # 범위가 있으면 범위 배치, 없으면 **범위 도입 전 원본**(연속 구간 · `_route_target`)이다
                lused = history.used(group, like) if history is not None and group else None
                target = (_route_spread_target(routes, lrng, fault["kind"], rng_pct, lused)
                          if rng_pct is not None
                          else _resolve_target(None, fault["kind"], pick, lrng, routes, lused))
            else:
                target = _resolve_target(None, fault["kind"], pick, lrng, routes)
        else:
            target = None
            if not (raw_target or "").strip():
                if fault["kind"] == "anchor_saturation":
                    target = _anchor_target(pick, rng, fault, mesh_load, used)
                elif fault["kind"] in _VENUE_KINDS:
                    # 역 근처 eNB 5~6개(2026-11-22) — 역 표가 없으면 예전 eNB 하나(`_venue_target`)
                    target = (_station_venue(pick, rng, used, load=mesh_load, fault=fault)
                              or _venue_target(pick, rng, fault, mesh_load, used))
                elif fault["kind"] == "enb_s1_outage":
                    target = _outage_target(pick, rng, _rate_at(enb_rate, fault), used)
                elif fault["kind"] == "ran_drop_surge":
                    target = _drop_surge_target(pick, _rate_at(enb_rate, fault), used)
                elif fault["kind"] in _CROWD_KINDS or fault["kind"] == "sa_fallback":
                    target = _congestion_target(pick, rng, fault, mesh_load, used)
                elif fault["kind"] in ROUTE_RANGE_KINDS:
                    target = _route_spread_target(routes, rng, fault["kind"], rng_pct, used)
                elif fault["kind"] == "ue_model" and scenario_no(fault) in _MODEL_WIDE_SCENARIOS:
                    # 기종만 — 셀·장비 없이 전국(`_MODEL_WIDE_SCENARIOS`). 기종은 생성기가 고른다(`vendor_model`)
                    target = Target()
            if target is None:
                target = _resolve_target(raw_target, fault["kind"], pick, rng, routes,
                                         None if (raw_target or "").strip() else used)
        return target

    # **자동 대상은 지금 걸린 다른 장애의 셀을 피한다**(2026-11-20 사용자 결정 · `_AVOID`). 두 단계뿐이다 — 먼저
    # 지금처럼 고르고, **겹칠 때만** 피한 후보로 다시 고른다. 다시 고른 것도 겹치거나 못 고르면 처음 것을 쓰고 겹침을
    # 로그에 남긴다. 겹치지 않던 장애는 대상이 바뀌지 않는다(같은 fault 는 전과 같은 셀). 지정 대상·`LIKE:`(원본
    # 대상을 다시 쓴다)는 보지 않는다. 단위 전체를 거는 고르기(노드·시군구 · `_UNIT_KINDS`)는 셀을 덜면 단위가
    # 잘리므로 후보 단위를 거르고(`_free_units`), 나머지는 피할 셀이 걸친 eNB 를 후보 셀에서 eNB 째 덜어낸다
    global _AVOID
    avoid = set(busy or ()) if auto else set()
    pick_all = pick
    target = _resolve_with(pick)
    if avoid and target is not None and target.cell_keys & avoid:
        again = pick
        if fault["kind"] not in _UNIT_KINDS:
            hot = {c.enb_id for c in cells if c.cell_key in avoid}
            again = [c for c in pick if c.enb_id not in hot] or pick
        _AVOID = avoid
        try:
            other = _resolve_with(again)
        finally:
            _AVOID = set()
        if other is not None and not (other.cell_keys & avoid):
            print(f"  · F-{fault['fault_id']} 자동 대상 — 활성 장애 셀 {len(target.cell_keys & avoid)}개와 겹쳐 "
                  "다른 대상으로 골랐다", flush=True)
            target = other
    if target is None:
        # **왜 못 풀었는지를 가려 적는다**(2026-12-07 · 12번 F-838 `ENB:142627`). 전에는 후보를 NR 로 좁힌 시나리오면
        # 이유와 상관없이 「NR 가능 eNB 셀이 없어」를 찍었다 — 그 eNB 는 NR 가능이었고 실제 이유는 **gen 셀 목록(생성
        # 범위·섹터 상한) 밖**이었다(지도 표 `CM_CELL_GEO_MAP` 에는 있다 · 11-22 F-505 와 같은 eNB). 지정 대상만 가린다
        enb = (raw_target or "").strip()
        if enb.upper().startswith("ENB:"):
            num = enb.split(":", 1)[1].strip()
            if not any(c.enb_id == num for c in cells):
                print(f"  ! 대상 {enb} — 그 eNB 가 gen 셀 목록(생성 범위) 밖이라 걸지 않는다 "
                      "(지도 표에만 있는 eNB · 수동 대상은 생성 중인 셀에서 고른다)", flush=True)
                return None
        if len(pick_all) < len(cells):
            print(f"  ! 16번 대상 {raw_target or '자동'} — NR 가능 eNB 셀이 없어 걸지 않는다", flush=True)
        return None
    if history is not None and group and auto and target.cell_keys:
        history.record(int(fault["fault_id"]), group, target_key(target.cell_keys))
        if fault["kind"] in _AUTO_NODE:
            history.record(int(fault["fault_id"]), _own_group(fault), target_key(target.cell_keys))
    quake = None
    if fault["kind"] == "natural_disaster":
        # **지진 한 건 → 폭주 지역·정지 eNB**(2026-11-13 · 11-14 진원역·셀별 진도). 순환 기록 **뒤**다 — 셀 대상
        # (`ENB:` 등)은 진앙을 정하는 데만 쓰고(가까운 진원역) 지역은 지진이 다시 정한다
        quake = _quake_step(fault, cells, target, quake_in, mode, place_names, avoid)
        if quake is None:
            return None
        target = Target(cell_keys=set(quake["area"]) | set(quake["ring"]))
    if avoid and target.cell_keys & avoid:
        # 피할 후보가 없었다 — 지금처럼 걸고 겹침을 남긴다(정답지 기록·판정이 이 줄로 겹침을 안다)
        print(f"  ! F-{fault['fault_id']} 자동 대상이 활성 장애 셀 {len(target.cell_keys & avoid)}개와 겹친다"
              " — 피할 후보가 없어 겹침을 허용한다", flush=True)
    if mode is not None:
        target.outage_mode = mode
    if fault["kind"] == "signaling_storm" and target.mme_id and not target.mme_group:
        # 인증 단계(`scenarios._s6a_fault`)는 `mme_group` 으로 거른다 — 대상 MME 하나로 채운다
        target.mme_group = {str(target.mme_id)}
    s = dict(spec)
    s["kind"] = fault["kind"]
    s["target"] = target
    # 15번은 세기를 고정한다(2026-11-09 사용자 결정) — 강도는 범위로 바뀌었다. 옛 회차·API 가 다른 값을
    # 적어도 세션별 세기(정체 0.9 · NR 레그 0.35)는 강도 1.0 값이다
    s["peak"] = 1.0 if fault["kind"] in ROUTE_RANGE_KINDS else float(fault["intensity"])
    dur = int(fault["duration_min"])
    if fault["kind"] == "capacity_shift" and target.shift_to:
        # **길이는 시나리오가 정한다** — 상승·분산·분석 세 국면이 `SHIFT_TOTAL` 분이다.
        # 화면 기본값(10분)으로 자르면 B 가 켜지는 순간 창이 끝난다. 매일 부하(B 없음)는 줄의 길이 그대로다
        dur = S.SHIFT_TOTAL
    if fault["kind"] == "natural_disaster":
        # 국면(폭주 → 다운 → eNB 별 복구)이 `DISASTER_DOWN_END`(18분)까지다 — 짧게 주면 복구 전에 잘린다
        dur = max(dur, S.DISASTER_DOWN_END)
    steps = s.get("steps") or ()
    if steps:
        dur = max(dur, steps[-1][0])
    dur += max((s.get("series_offset") or {}).values(), default=0)
    if fault["kind"] == "signaling_storm":
        # 단계 시차 — 마지막 단계(IMS)가 늦게 서므로 그만큼 더한다(`series_offset` 과 같은 이유)
        dur += max(S.STORM_STAGE_AT.values())
    sc = place(
        f"F-{fault['fault_id']}", s,
        int((fault["start_ts"] - anchor).total_seconds() // 60), dur, rng,
    )
    # **초 단위 시작 시각** — 시작 분은 버림이라(19:07:18 → 19:07 분) 그 분 전체가 장애로
    # 보인다. 노드 다운은 이 시각 전의 호·세션을 건드리지 않는다(`scenarios.node_down_set`
    # 의 `AT` · 2026-11-04 F-110). epoch 는 레코드 시각(`slot_start = ts.timestamp()`)과 같은 기준이다
    sc.start_ts = fault["start_ts"].timestamp()
    # 정답지 `expect_geo` — 고른 대상 셀의 실제 모양(`scenarios.geo_shape` = graphio `geo_pattern` 과 같은 식 ·
    # 사용자 결정 B 2026-11-11). 셀이 없는 축 kind(APN·외부 경로)와 좌표가 없는 대상은 재지 않고 고정값을 둔다
    by_key_geo = {c.cell_key: c for c in cells}
    mine = [by_key_geo[k] for k in target.cell_keys if k in by_key_geo]
    shape = S.geo_shape(mine) if mine else "UNKNOWN"
    if shape != "UNKNOWN":
        sc._geo_shape = shape
    elif fault["kind"] == "ue_model" and not target.cell_keys:
        # 기종 호 전체(26번 A안 · `_MODEL_WIDE_SCENARIOS`)는 전국에 흩어진다 — graphio 기종 축 Incident 의 관측도
        # WIDE 다(F-362 · 정답 SCATTER 로 두니 `geo_hit` 이 거짓이었다). 8번(SGW 셀)은 위에서 잰 모양 그대로다
        sc._geo_shape = "WIDE"
    if fault["kind"] in ("natural_disaster", "earthquake"):
        # 정지 순위(`_disaster_rank` local)가 좌표를 본다 — 대상 셀을 실어 둔다
        by_key = {c.cell_key: c for c in cells}
        sc._pool = [by_key[k] for k in sorted(target.cell_keys) if k in by_key]
    if quake is not None:
        sc._quake = quake["row"]
        sc._quake_dead = quake["dead"]
        sc._quake_dead_cells = quake["dead_cells"]
        sc._quake_cell_intensity = quake["intensity"]
        # 폭주 셀(호를 더하는 셀)과 정지 둘레 셀을 가른다 — 대상(`target.cell_keys`)은 둘을 합친 정답 지역이다
        sc._surge_keys = set(quake["area"])
        sc._quake_ring = list(quake["ring"])
        # 정답 모양은 **꺼진 셀**로 잰다(2026-11-13 · 케이 지시) — 폭주 지역은 반경 전체라 모양이 다르다
        dead_cells = [by_key_geo[k] for k in quake["dead_cells"] if k in by_key_geo]
        dshape = S.geo_shape(dead_cells) if dead_cells else "UNKNOWN"
        if dshape != "UNKNOWN":
            sc._geo_shape = dshape
    if fault["kind"] in S.SURGE_KINDS:
        # 정답지의 `down_enbs_rate` — 지정 대상(ENB:·BOX:)이어도 싣는다. 못 읽으면 None.
        # 36번 신호 폭주도 같은 폭주 기준값(앞 60분 셀 기대 호)을 쓴다
        sc._enb_rate = _rate_at(enb_rate, fault)
        # 폭주 기준값 — 같은 조회의 분당 평균(`EnbRate.mean`)에서 셀 몫으로 나눈다
        # 합이 0 이면 **모름**이다 — 폭주는 그 분 평소 호로 후퇴하고(`pemdb1._surge_drafts` 의 같은
        # 판정), 정답지에도 0.0 이 아니라 null 을 싣는다(불변규칙 17 · 에스터 xfail 11-05)
        base = _surge_base(cells, sc.__dict__.get("_surge_keys") or target.cell_keys, sc._enb_rate)
        total = sum(base.values())
        sc._surge_cell_base = base if total > 0 else {}
        sc._surge_base = total if total > 0 else None
    if fault["kind"] in ("enb_s1_outage", "transport_cut"):
        # 세션을 이웃 eNB 셀로 잇는다(`scenarios._outage_relocate` · `_transport_cut_relocate`) — 이웃은 대상 밖이다
        sc._pool_all = cells
    return sc


def _surge_base(cells: list[Cell], keys, rate) -> dict[str, float]:
    """대상 셀 → **장애 시작 앞 60분의 분당 평균 호**(자연재해 폭주의 기준값 · 2026-11-05 F-112).

    창고 값은 eNB 단위(`PM_ENB_KPI_1M`)라 셀 몫은 eNB 평균을 그 eNB 의 셀 수로 나눈다. `BOX:` 처럼
    eNB 를 자른 대상이면 대상 안 셀 몫만 들어간다. 평균이 없으면(조회 실패 · 공급자가 λ 만 준다)
    빈 사전이고, 폭주는 그 분 평소 호로 돌아간다(`pemdb1._surge_drafts`)
    """
    mean = getattr(rate, "mean", None) if rate else None
    if not mean:
        return {}
    per_enb: dict[str, int] = {}
    for c in cells:
        per_enb[c.enb_id] = per_enb.get(c.enb_id, 0) + 1
    by_key = {c.cell_key: c for c in cells}
    out: dict[str, float] = {}
    for k in keys:
        c = by_key.get(k)
        if c is not None and per_enb.get(c.enb_id):
            out[k] = mean.get(str(c.enb_id), 0.0) / per_enb[c.enb_id]
    return out


def _rate_at(enb_rate, fault: dict) -> dict[str, float] | None:
    """eNB 호율 공급자(`pemdb1.enb_call_rate` 를 감싼 것)를 장애 시작 시각으로 부른다 — 한 fault 에
    한 번만(결과를 fault 사전에 들고 있는다). 공급자가 없거나 창고를 못 읽으면 None"""
    if enb_rate is None:
        return None
    if "_enb_rate" not in fault:
        try:
            fault["_enb_rate"] = enb_rate(fault["start_ts"]) or None
        except Exception as e:          # 창고 장애로 생성을 멈추지 않는다 — 무작위 지역으로 간다
            print(f"  ! eNB 호율 조회 실패 — 자동 대상은 호율 없이 고른다({e})", flush=True)
            fault["_enb_rate"] = None
    return fault["_enb_rate"]


def _disaster_mode(raw: str | None) -> tuple[str, str | None]:
    """`WIDE:BOX:…` → (``wide``, ``BOX:…``). 앞머리가 없으면 ``local``."""
    text = (raw or "").strip()
    head, sep, rest = text.partition(":")
    if head.upper() in ("LOCAL", "WIDE"):
        return head.lower(), (rest.strip() or None) if sep else None
    return "local", (text or None)


#: 15번 범위 앞머리 — `ROUTE%:50`. 장애 테이블에 인자 칸이 없어 DDL 없이 대상 문자열로 받는다
#: (`LOCAL:`·`WIDE:` 와 같은 길 · 2026-11-09)
ROUTE_RANGE_HEAD = "ROUTE%"


def route_range_of(raw: str | None) -> tuple[int | None, str | None]:
    """`ROUTE%:50` → (50, None) · `ROUTE%:50:ENB:1234` 처럼 뒤에 대상이 있으면 그 대상도. 앞머리가 없으면
    (None, 원문). 값은 `scenarios.route_range` 로 하한·상한을 맞춘다."""
    text = (raw or "").strip()
    head, sep, rest = text.partition(":")
    if sep and head.upper() == ROUTE_RANGE_HEAD:
        val, _, tail = rest.partition(":")
        return S.route_range(val.strip()), (tail.strip() or None)
    return None, (text or None)


def resolve_active(cells: list[Cell], anchor: datetime, seed: int,
                   active: list[dict],
                   cache: dict[int, tuple[tuple, Scenario]],
                   enb_rate=None, routes=None, nr_on=None, mesh_load=None,
                   history: TargetHistory | None = None,
                   place_names: dict | None = None,
                   ) -> tuple[list[Scenario], list[int]]:
    """활성 fault 행 목록 → (Scenario 목록, 해석 실패한 fault_id 목록).

    **구 창고 경로(`engine.DataGen`, 2026-10-15 삭제)와 상용 경로(`pemdb1.PemdbGen`)가 이 함수를
    공유한다.** 두 경로가 각자 해석하면 같은 fault 가 서로 다른 셀 집합에
    걸리고, 그것은 에러 없이 다른 데이터를 만든다.

    같은 fault 는 틱마다 다시 와도 **같은 대상**이어야 한다 — 대상 셀이 틱마다
    바뀌면 장애가 1분 조각으로 흩어져 탐지·채점이 성립하지 않는다. 그래서
    호출자 rng(호출 순서에 따라 상태가 흔들린다) 대신 fault_id 로 시드한 전용
    rng 로 해석하고, 결과를 `cache` 에 들고 있는다. 데몬이 재시작해도 같은
    대상이 나온다.
    """
    scs: list[Scenario] = []
    bad: list[int] = []
    live = {int(f["fault_id"]) for f in active}
    for f in active:
        fid = int(f["fault_id"])
        # UI 가 fault 를 수정하면(시간·강도·대상) 키가 바뀌어 재해석된다
        key = (f["kind"], str(f.get("target") or ""), f["start_ts"],
               int(f["duration_min"]), float(f["intensity"]), anchor)
        cached = cache.get(fid)
        if cached and cached[0] == key:
            scs.append(cached[1])
            continue
        frng = target_rng(seed, fid)
        # 지금 걸린 **다른** 장애의 셀 — 자동 대상이 피한다(`build` · 2026-11-20). 활성 목록은 FAULT_ID 순이고 장애는
        # 시작 틱에 해석되어 `cache` 에 남으므로, 먼저 걸린 장애의 대상은 이미 여기 있다. 해석은 한 번뿐이라(캐시)
        # 뒤에 다른 장애가 끝나거나 시작해도 대상이 바뀌지 않는다
        busy = {k for ofid, (_key, osc) in cache.items() if ofid != fid and ofid in live
                for k in (osc.target.cell_keys or ())}
        sc = build(f, cells, anchor, frng, seed=seed, enb_rate=enb_rate, routes=routes,
                   nr_on=nr_on, mesh_load=mesh_load, history=history, place_names=place_names,
                   busy=busy)
        if sc is None:
            bad.append(fid)
        else:
            cache[fid] = (key, sc)
            scs.append(sc)
    return scs, bad
