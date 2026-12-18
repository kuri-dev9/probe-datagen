"""상용 스키마(pemdb1) 어댑터 — 생성한 xDR 을 상용 테이블에 그대로 적재한다.

**상용이 정본이다.** 자체 창고 스키마(구 `store.py` · `aggregate.py`, 2026-10-15 삭제)를 거치지 않고
`XDR_LTE_CALL_KPI` 에 직접 쓰고, 1분 집계는 MySQL 안에서 SQL 로 돈다. 중간에
DuckDB 를 두면 컬럼 이름·타입을 두 번 번역해야 하고, 그 번역이 틀렸을 때
알아낼 방법이 없다.

구조는 셋이다.

1. **셀 마스터** — `CL_CELL_MAP` + `CM_CELL_REP_RU_LOC` 에서 읽는다. `data/cells.json`
   (자체 생성 350셀)을 쓰지 않는다. 상용 XDR 의 `FIRST_ENB_ID`·`FIRST_CELL_ID` 가
   마스터와 조인되지 않으면 eNB 집계가 통째로 비므로, 식별자는 **마스터에서
   가져온 실제 값**이어야 한다 (실측: `FIRST_CELL_ID` = `CL_CELL_MAP.CELLNUM`,
   `FIRST_ENB_ID` = `CL_CELL_MAP.ENB_ID`, 둘 다 평문 숫자).

2. **컬럼 매핑** — `fields.SERIES_FIELDS["lte_call"]`(154) 과 상용
   `XDR_LTE_CALL_KPI`(155 = EVENT_TIME + 154) 는 **순서가 1:1로 같다.** 이름만
   철자가 다른 자리가 9곳 있다(`MDN`/`mdn`, `AuthenticationInformation_*`/
   `AUTHINFORMATION_*`, `InitialUEMessage_RRC_Establishment_Cause`/
   `INITMSG_RRC_ESTABLISH_CAUSE`, `old_call_error_interface_protocol`/
   `OLD_CALL_ERROR_INF_PROTOCOL`, `RESERVED_151~154`/`RESERVED3~6`). 이름으로
   맞추면 그 9곳이 조용히 빠지므로 **위치로 맞추고 길이만 검증**한다.

3. **값 분포** — `data/pemdb1/_distributions.json` (상용 334만행 실측). CALL_TYPE ·
   APN · Vendor/Model · Release Cause 를 여기서 뽑는다. 자체 프로파일
   (`data/profile.json`)의 구성비는 상용과 다르다.

집계 규칙은 graphio 불변규칙을 따른다 — 롤업은 카운트 합산만, 정상 종료
(`UECONTEXTRELEASE_CAUSE` 14종)는 절단이 아니고, 결측은 0으로 채우지 않는다.
"""

from __future__ import annotations

import math
import hashlib
import json
import random
import collections
import threading
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path

# 대역 정의와 가중 배수의 **정본은 `topo.py` 다** — 여기 숫자를 다시
# 적으면 사본이 둘이 되고, 한쪽만 고쳐질 때 `seed-enb` 가 놓은 eNB 가
# 선택에서 조용히 빠진다. `topo` 는 `pemdb1` 을 지연 임포트하므로
# 순환이 생기지 않는다(`topo.pick_report`).
from . import topo
# 별칭으로도 받는다 — `_weight` 는 셀마다 불리고(실측 37만 회),
# 테스트가 `P._in_topo_band` 를 monkeypatch 해 대역 판정만 끈다.
from .topo import TOPO_WEIGHT, in_new_band as _in_topo_band, table_name

import polars as pl

from . import raw_parquet
from .cells import Cell
from . import handover as HO
from . import cellpick as CP
from .faults import resolve_active as resolve_active_faults
from .faults import TargetHistory
from .fields import SERIES_FIELDS
from .generator import Generator, Groups, USER_FIELDS
from .identity import synth_imei, synth_imsi, synth_mdn
from .plmn import Plmn
from .region import apn_map
from .profile import load as load_profiles
from .scenarios import (
    APP_BOOSTERS,
    BOOSTERS,
    RELOCATORS,
    PACKET_DENOM_KPIS,
    MUTATORS,
    PLAN_ANY_START,
    PLAN_MUTATORS,
    SUPPRESSORS,
    Scenario,
    set_fault_cfg,
    set_shift_cfg,
    shift_split,
    visible_level,
)
from . import scenarios as _scenarios


def _shift_cfg():
    """지금 걸린 `capacity_shift` 설정 — 모듈 전역을 매번 다시 읽는다
    (`set_shift_cfg` 가 갈아 끼우므로 import 시점 값을 붙잡으면 안 된다)."""
    return _scenarios.SHIFT
from .scenarios import build_scenarios as build_sim_scenarios
from .session import Call, SessionEngine, Shape, net_mode_of
from .apps import load as load_apps

# --------------------------------------------------------------------------
# 상수
# --------------------------------------------------------------------------

#: 핸드오버 유발 해제 — 정상 종료다 (부록 D.3.1 / graphio 불변규칙 6).
#: 절단으로 계상하면 이동이 잦은 지역의 절단률이 상시 붉게 나온다.
NORMAL_RELEASE = (
    "102", "104", "105", "117", "118", "120", "122", "123", "124",
    "133", "134", "135", "300", "302",
)

#: first_error_interface_protocol → CAUSE_TYPE. CD_IF_PROTO_CEI 의
#: IF_PROTO_CODE → PROTOCOL_NAME 이고, CAUSE_DEF.CAUSE_TYPE 이 이 이름을 쓴다.
IF_PROTO_NAME = {
    "1": "DIAM", "2": "S1AP", "3": "GTPv2C", "4": "GTPv2C",
    "5": "EMM", "6": "ESM", "7": "GTPv1C", "8": "DIAM",
}

#: 상용 추출 조건 (상용 `XDR_LTE_CALL_KPI` 테이블 코멘트: ONGOING_FLAG='2').
#: 2 = 호 종료 레코드 — 플래그가 실려 있는 유일한 레코드다.
ONGOING_END = "2"

#: TAU(Tracking Area Update) 의 `CALL_TYPE` — `CD_CALL_TYPE` 코드 5.
#: `_CT_GROUP` 에서 `"tau"` 그룹이고, SA 에서는 Mobility/Periodic
#: Registration Update 다(개발스펙 §3.4).
TAU_CALL_TYPE = "5"
#: 받는 쪽 절차(규격 `CD_CALL_TYPE` · graphio `codes.MT_CALL_TYPES`) — 페이징 뒤 서비스 요청 · 응답 없는 페이징.
#: 추가 가입자 주기 기록의 페이징 몫(`extra_drafts` · 12-09 저녁)이 쓴다
MT_SERVICE_CALL_TYPE = "4"
PAGING_CALL_TYPE = "6"

#: TA 몇 개를 한 장비가 맡나 — **장비를 TAC 에서 유도할 때의 묶음 크기.**
#:
#: 실제 망은 MME pool 이 TA 목록을 맡는다. `1` 로 두면 TA 경계마다 MME 가
#: 바뀌어 전환이 거의 다 `S1_MME` 가 되고, 크게 두면 MME 가 한두 대로 쏠려
#: 노드 축 시나리오(SC-10 MME 과부하)가 무대를 못 찾는다.
#:
#: 묶음 크기는 `handover.build_ta_lists` 의 상위 묶음(4×4)과 **맞춰야 한다** —
#: 그 함수가 `id // 16` 이 상위 묶음이 되도록 번호를 매긴다.
#:
#: ## 묶음이 **중첩돼야** 한다 — 서로 배수여야 한다
#:
#: `S1`(SGW 만 재배치)이 흔하고 `S1_MME`(MME 까지)가 드문 것이 실제다.
#: 그러려면 **SGW 경계가 MME 영역 안에 들어가야** 한다 — 즉 SGW 묶음이
#: MME 묶음의 약수여야 한다.
#:
#: 처음에 `MME=4 · SGW=3` 으로 두었더니 경계가 서로 엇갈려 뒤집혔다 —
#: 실측 `S1` 6.6% · `S1_MME` 13.8%(기대는 26.7% · 6.7%). TA 경계를 넘을
#: 때마다 MME 가 바뀐 셈이다.
#:
#: `1 | 4 | 12` 로 두면 한 MME 영역(4 목록) 안에 SGW 영역이 4개다 →
#: 목록 경계에서 SGW 가 늘 바뀌고 MME 는 1/4 → `S1` : `S1_MME` ≈ 3:1
#: (비중표는 4:1).
#:
#: ## **TAC 이 아니라 TAI List 가 기준이다**(2026-10-27)
#:
#: 전에는 `tac // N` 이었다. 실제 TAC 번호가 **지리를 느슨하게만** 반영해서
#: (실측: 번호가 4 이내인 TAC 쌍의 거리 중앙 5.8km · 임의 쌍 12.6km) 그
#: 산술이 지리와 안 맞았다. TAI List 는 좌표로 묶고 Z-order 로 번호를
#: 매기므로 번호가 가까우면 지리적으로도 가깝다.
_TA_PER_SGW = 1
#: **`build_ta_lists` 의 상위 묶음 크기(4×4 = 16)와 같아야 한다.**
#: 그 함수가 `id // 16` 이 상위 묶음이 되도록 번호를 매긴다 — 다른 값을 주면
#: 묶음이 번호와 어긋나 MME 가 목록마다 바뀐다.
_TA_PER_MME = 16
_TA_PER_PGW = 48

#: "없음" 센티널. 상용 Cause 컬럼은 NULL 이 아니라 **문자열 `'0'`** 으로
#: "없음"을 적는다(`FIRST_ERROR_CAUSE` 의 99.6%). 집계가 이것을 거르지 않으면
#: `C_02000000` 같은 **존재하지 않는 Cause 코드가 만들어진다.**
#: graphio 쪽 정본은 `store/tables.py:NONE_SENTINEL` 이고 같은 값이어야 한다.
NONE_CODE = "0"

#: **원시 xDR 은 MySQL 에 없다 — 전부 로컬 Parquet 다**(2026-10-14).
#:
#: 1차로 U-Plane 3종(`GP_RAW_TRANSPORT`·`GP_RAW_DNS`·`GP_RAW_HTTP`)을 뺐다.
#: 세 테이블에 분당 6.3만 행을 INSERT 하는 것이 전체 쓰기 I/O 의 68% 였고
#: (실측) 집계의 **입력 전용**이라 집계 후 아무도 읽지 않았다.
#:
#: 2차로 **C-Plane(`GP_RAW_LTE_CALL_KPI`)도 뺐다.** 근거가 조금 다르다 —
#: 그쪽은 SCR-06(호)·SCR-07(가입자)·RCA 증거팩이 원시 레코드를 직접 읽고
#: 있었다. 그런데 **읽는 쪽이 먼저 1차 통계(`PM_COR_*_1M`)로 옮겨 갔고**,
#: 남은 소비자가 1분 집계뿐이 되었다. 그 상태에서 154컬럼 varchar 를 분당
#: 2만 행씩 DB 에 넣을 이유가 없다.
#:
#: 설계와 레이아웃은 `raw_parquet` 머리말에 있다. 보관 기간만 평면마다
#: 다르다 — U-Plane 10분 · C-Plane 1440분(그쪽 표 참조).
#:
#: **`XDR_TABLE` 상수는 지웠다.** 이름을 남겨 두면 "테이블이 아직 있나"로
#: 읽히고, 실제로 개명 때 한 줄이 남아서 제어 화면이 조용히 빈 값을 띄운
#: 전력이 있다(`ui.api_status` 주석).
PM_ENB = "PM_ENB_KPI_1M"
PM_ENB_CAUSE = "PM_ENB_CAUSE_1M"
PM_EPC = "PM_EPC_KPI_1M_ORG"

#: 계열별 `(컬럼, 규격 필드명, 타입, 문자 폭)` — **이름으로 맞춘다.**
#:
#: **타입과 폭이 여기 적혀 있는 이유**(2026-10-14): 전에는 `uplane_mapping` 이
#: `information_schema` 에서 읽었다. 테이블을 지우면 그 원천이 없어지므로
#: 정본이 코드로 옮겨 온다. 값은 구 DDL 과 **같다** — 집계 결과가 전후 동일해야
#: 하고, 타입이 바뀌면 캐스팅 결과가 조용히 달라진다.
#:
#: 폭은 `str` 컬럼에만 있다(구 `varchar(n)`). 넘치면 잘라서 넘기고 횟수를
#: 센다 — Parquet 자체에는 길이 제한이 없지만, **자르지 않으면 DB 시절과
#: 다른 값이 집계에 들어간다.**
#:
#: `XDR_LTE_CALL_KPI` 는 154필드가 1:1 이라 위치로 맞췄지만(`xdr_mapping`),
#: 여기는 규격 415필드 중 55개만 뽑으므로 위치 대응이 아예 없다. 이름으로
#: 맞추고 **생성기에 없는 필드를 쓰라고 하면 멈춘다**(`uplane_specs`) —
#: 조용히 빠지면 그 카운터가 영원히 NULL 이고, NULL 은 "모름"으로 읽혀 KPI 가
#: 산출 불가로 내려간다. 에러가 나는 쪽이 낫다.
#:
#: `Traffic_Total_*` 만 이름을 줄였다. 그대로 펴면
#: `TRAFFIC_TOTAL_UPLINK_RETRANS_PACKET_COUNT`(42자)로 식별자 30자 상한을
#: 넘는다(상용이 Oracle 포팅이라 그 제약을 받는다). **컬럼 이름은 그대로
#: 둔다** — 집계(graphio `metrics/uplane_agg.py`)가 이 이름으로 읽는다.
#:
#: `EVENT_TIME` 은 여기 없다 — 규격 필드(`SummaryCreateTime`)는 epoch 실수지만
#: 분 귀속 컬럼은 `datetime` 이라 writer 가 분 시각을 직접 넣는다.
#: `write_xdr` 이 C-Plane 에 하는 것과 같다.
#: **`ONGOING_FLAG`·`SESSION_ID` 는 세션 모델이 추가했다**(2026-10-14). 구 DDL
#: 에는 없었다 — 그때는 U-Plane 레코드 하나가 세션 하나였고 전부 `20`
#: (Start/End) 이라 담을 뜻이 없었다. 세션이 분을 넘기면서
#:
#:   · `ONGOING_FLAG` 가 **집계 대상을 가른다.** `{2, 20}` 만 세고(graphio
#:     `codes.COUNTED_ONGOING_FLAGS`) Interim 을 세면 같은 바이트를 여러 번
#:     센다. 이 컬럼이 없으면 그 구분을 할 수 없다.
#:   · `SESSION_ID` 가 **한 세션의 레코드를 잇는다.** 핸드오버로 셀이 바뀐
#:     세션이 끊기지 않았음을 확인할 유일한 키다(설계 §7.6). 그리고 그 세션을
#:     열어 준 **호와 잇는다** — SCR-07 가입자 추적의 연결 고리다.
#:   · `MME_ID`·`SGW_ID`·`PGW_ID` 가 **장비 축 집계의 원천이다**(2026-10-14).
#:     셀 축(`GP_KPI_U_CELL_1M`)·도메인 축(`GP_KPI_DOMAIN_1M`)은 있었는데 장비
#:     축이 비어 있어서 "이 SGW 를 경유하는 트래픽의 품질"을 화면이 물을 수
#:     없었다. 생성기는 전부터 이 세 값을 레코드에 쓰고 있었고(`uplane_rec` 이
#:     셀에서 받는다) **Parquet 컬럼 목록에만 없었다.** 셀→노드를 나중에
#:     조인해 얻는 방법도 있지만, 한 레코드가 자기 경로를 이미 들고 있으므로
#:     조인은 틀릴 여지만 늘린다(0 채움 표기가 어긋나면 조용히 빈다).
UPLANE_FIELDS: dict[str, tuple[tuple[str, str, str, int | None], ...]] = {
    "transport": (
        ("ENB_ID", "eNB_ID", "str", 30),
        ("CELL_ID", "Cell_ID", "str", 10),
        ("IMSI", "IMSI", "str", 30),
        ("ONGOING_FLAG", "OngoingFlag", "i8", None),
        ("SESSION_ID", "SessionID", "str", 32),
        ("MME_ID", "MME_ID", "str", 30),
        ("SGW_ID", "SGW_ID", "str", 30),
        ("PGW_ID", "PGW_ID", "str", 30),
        ("SYN_COUNT", "SynCount", "i64", None),
        ("ACK_TIME", "AckTime", "f64", None),
        ("RST_COUNT", "RstCount", "i64", None),
        ("UPLINK_WINDOW_CLOSE_COUNT", "UplinkWindowCloseCount", "i64", None),
        ("DNLINK_WINDOW_CLOSE_COUNT", "DnlinkWindowCloseCount", "i64", None),
        ("SYN_MSS_SIZE", "SynMssSize", "i32", None),
        ("SYN_ACK_MSS_SIZE", "SynAckMssSize", "i32", None),
        ("UPLINK_RTT_TIME", "UplinkRTTTime", "i64", None),
        ("UPLINK_RTT_COUNT", "UplinkRTTCount", "i64", None),
        ("DNLINK_RTT_TIME", "DnlinkRTTTime", "i64", None),
        ("DNLINK_RTT_COUNT", "DnlinkRTTCount", "i64", None),
        ("RETRANS_PKT_UP", "Traffic_Total_Uplink_RetransPacketCount", "i64", None),
        ("PAYLOAD_PKT_UP", "Traffic_Total_Uplink_PayloadPacketCount", "i64", None),
        ("RETRANS_PKT_DN", "Traffic_Total_Dnlink_RetransPacketCount", "i64", None),
        ("PAYLOAD_PKT_DN", "Traffic_Total_Dnlink_PayloadPacketCount", "i64", None),
        ("PAYLOAD_SIZE_UP", "Traffic_Total_Uplink_PayloadSize", "i64", None),
        ("PAYLOAD_SIZE_DN", "Traffic_Total_Dnlink_PayloadSize", "i64", None),
        ("THROUGHPUT_TIME_UP", "Traffic_Total_Uplink_ThroughputTime", "f64", None),
        ("THROUGHPUT_TIME_DN", "Traffic_Total_Dnlink_ThroughputTime", "f64", None),
        ("TETHERING", "Tethering", "i8", None),
        # 앱 축 (2026-10-28 · `CM_APP_CODE`). **이름은 규격 그대로** —
        # 운영 프로브가 Protocol·IP·Port 로 매핑해 붙이는 값이다
        ("APP_ID", "App_ID", "str", 20),
        ("APP_GROUP_CODE", "App_Group_Code", "str", 50),
        ("APP_IP", "App_IPv4", "str", 45),
        ("APP_PORT", "App_Port", "i32", None),
        # 2026-11-19 (신규 33 ②) — 보안 연결 상대 이름(SNI)과 첫 RST 방향(0 없음·1 단말·2 서버 · 빈 값 = 모름)
        ("CLIENT_HELLO_DOMAIN", "ClientHelloDomain", "str", 255),
        ("RST_DIRECTION", "RstDirection", "i8", None),
    ),
    "dns": (
        ("ENB_ID", "eNB_ID", "str", 30),
        ("CELL_ID", "Cell_ID", "str", 10),
        ("IMSI", "IMSI", "str", 30),
        ("ONGOING_FLAG", "OngoingFlag", "i8", None),
        ("SESSION_ID", "SessionID", "str", 32),
        ("MME_ID", "MME_ID", "str", 30),
        ("SGW_ID", "SGW_ID", "str", 30),
        ("PGW_ID", "PGW_ID", "str", 30),
        ("QUERY_NAME", "QueryName", "str", 255),
        ("REPLY_CODE", "ReplyCode", "i32", None),
        ("ANSWER_COUNT", "AnswerCount", "i32", None),
        ("QUERY_RETRY_COUNT", "QueryRetryCount", "i32", None),
        ("DNS_RETRY_SEQUENCE", "dns_retry_sequence", "i32", None),
        ("DNS_RETRY_INTERVAL", "dns_retry_interval", "f64", None),
        ("RESPONSE_TIME", "ResponseTime", "f64", None),
        ("REQUEST_FIRST_TIME", "RequestFirstTime", "f64", None),
        ("PAYLOAD_SIZE_UP", "Traffic_Total_Uplink_PayloadSize", "i64", None),
        ("PAYLOAD_SIZE_DN", "Traffic_Total_Dnlink_PayloadSize", "i64", None),
        ("TETHERING", "Tethering", "i8", None),
        # 2026-11-19 (신규 34) — 질의 종류(1 A·28 AAAA·65 HTTPS). 세션 IP 버전과 맞춘다(`session._query_type`)
        ("QUERY_TYPE", "QueryType", "i32", None),
        # 앱 축 — transport·http 와 같은 이름(2026-10-28). DNS 는 앱 사전을
        # 타지 않아 `App_ID` 가 비고 `App_IPv4` 가 `0` 이다 — 생성기 값 그대로다
        ("APP_ID", "App_ID", "str", 20),
        ("APP_GROUP_CODE", "App_Group_Code", "str", 50),
        ("APP_IP", "App_IPv4", "str", 45),
        ("APP_PORT", "App_Port", "i32", None),
    ),
    "http": (
        ("ENB_ID", "eNB_ID", "str", 30),
        ("CELL_ID", "Cell_ID", "str", 10),
        ("IMSI", "IMSI", "str", 30),
        ("ONGOING_FLAG", "OngoingFlag", "i8", None),
        ("SESSION_ID", "SessionID", "str", 32),
        ("MME_ID", "MME_ID", "str", 30),
        ("SGW_ID", "SGW_ID", "str", 30),
        ("PGW_ID", "PGW_ID", "str", 30),
        ("HOST", "Host", "str", 255),
        ("HOST_SITE", "Host_Site", "str", 255),
        ("STATUS_CODE", "StatusCode", "i32", None),
        ("REQUEST_TIME", "RequestTime", "f64", None),
        ("RESPONSE_TIME", "ResponseTime", "f64", None),
        ("UPLINK_RTT_TIME", "UplinkRTTTime", "i64", None),
        ("UPLINK_RTT_COUNT", "UplinkRTTCount", "i64", None),
        ("DNLINK_RTT_TIME", "DnlinkRTTTime", "i64", None),
        ("DNLINK_RTT_COUNT", "DnlinkRTTCount", "i64", None),
        ("RETRANS_PKT_DN", "Traffic_Total_Dnlink_RetransPacketCount", "i64", None),
        ("PAYLOAD_PKT_DN", "Traffic_Total_Dnlink_PayloadPacketCount", "i64", None),
        ("PAYLOAD_SIZE_DN", "Traffic_Total_Dnlink_PayloadSize", "i64", None),
        ("THROUGHPUT_TIME_DN", "Traffic_Total_Dnlink_ThroughputTime", "f64", None),
        ("TETHERING", "Tethering", "i8", None),
        # 2026-11-19 (신규 35) — 응답 본문 크기(헤더 `Content-Length`)
        ("RESP_CONTENT_LENGTH", "HTTP_Total_Response_ContentLength", "i64", None),
        # 앱 축 (2026-10-28 · `CM_APP_CODE`). **이름은 규격 그대로** —
        # 운영 프로브가 Protocol·IP·Port 로 매핑해 붙이는 값이다
        ("APP_ID", "App_ID", "str", 20),
        ("APP_GROUP_CODE", "App_Group_Code", "str", 50),
        ("APP_IP", "App_IPv4", "str", 45),
        ("APP_PORT", "App_Port", "i32", None),
    ),
}

# ── 체감품질(XP) 필드 — 세 계열에 **같은 이름**으로 덧붙인다 (2026-10-28) ──
#
# **기존 파일에 컬럼을 더한다(통합).** 체감 전용 Parquet 를 따로 쓰는 안과
# 실측 비교했다 — 분당 3.7MB/0.31초(통합) vs 4.2MB/0.35초(분리). 키 6컬럼이
# 두 파일에 중복되지 않는 만큼 통합이 가볍다(사용자 결정). 기존 집계는 이름으로
# 골라 읽으므로(`graphio store/raw_parquet.scan`) 컬럼이 늘어도 값이 같다.
#
# **Delta 가 체감 판정의 기준이다.** Interim 레코드의 `Traffic_Total_*` 는 세션
# 누적이라 분에 귀속할 수 없다 — 그 분에 흐른 양은 Delta 다(개발스펙 X-3).
# 장애 훅은 세션 총량에 걸리고(`PLAN_MUTATORS`) Total 과 Delta 가 같은 총량에서
# 쪼개지므로(`session._emit`) **Delta 에도 장애가 그대로 실린다.**
#
# **Bearer 블록·`User_*`·`IP_Version` 은 생성기가 모델링하지 않는다** — 값이
# 전부 템플릿 기본값(`0`·빈칸)이다. 규격 필드라 싣되, 그 `0` 은 관측이 아니다.
#
# 이름은 30자 상한(상용 Oracle 포팅)을 지킨다 — Delta 는 `DLT_` 접두로 Total
# (접두 없음)과 가른다. `D_` 는 `DN`(down)과 헷갈린다.
_XP_SESSION: tuple[tuple[str, str, str, int | None], ...] = (
    ("SESSION_CREATED_TIME", "SessionCreatedTime", "f64", None),
    ("SESSION_QCI", "SessionQCI", "i32", None),
    ("BEARER_CREATED_TIME", "BearerCreatedTime", "f64", None),
    ("BEARER_ID", "BearerID", "str", 50),
    ("PARENT_EBI", "ParentEBI", "i32", None),
    ("EBI", "EBI", "i32", None),
    ("DEDICATED_QCI", "DedicatedQCI", "i32", None),
    ("DEDICATED_BEARER", "DedicatedBearer", "i8", None),
    ("PROTOCOL", "Protocol", "i32", None),
    ("IP_VERSION", "IP_Version", "i8", None),
    ("APP_IPV6", "App_IPv6", "str", 38),
    ("USER_IP", "User_IPv4", "str", 45),
    ("USER_IPV6", "User_IPv6", "str", 38),
    ("USER_PORT", "User_Port", "i32", None),
)
_DLT_PARTS: tuple[tuple[str, str, str], ...] = (
    ("FIRST_TIME", "FirstTime", "f64"),
    ("LAST_TIME", "LastTime", "f64"),
    ("PKT", "PacketCount", "i64"),
    ("DATA_SIZE", "DataSize", "i64"),
    ("PAYLOAD_PKT", "PayloadPacketCount", "i64"),
    ("PAYLOAD_SIZE", "PayloadSize", "i64"),
    ("RETRANS_PKT", "RetransPacketCount", "i64"),
    ("RETRANS_DATA_SIZE", "RetransDataSize", "i64"),
    ("RETRANS_PAYLOAD_SIZE", "RetransPayloadSize", "i64"),
    ("THROUGHPUT_TIME", "ThroughputTime", "f64"),
)
_XP_DELTA: tuple[tuple[str, str, str, int | None], ...] = tuple(
    (f"DLT_{col}_{d}", f"Traffic_Delta_{full}_{field}", kind, None)
    for d, full in (("UP", "Uplink"), ("DN", "Dnlink"))
    for col, field, kind in _DLT_PARTS
)
for _s in UPLANE_FIELDS:
    UPLANE_FIELDS[_s] = UPLANE_FIELDS[_s] + _XP_SESSION + _XP_DELTA
del _s

#: 분 귀속 컬럼 — **C-Plane 과 U-Plane 이 같은 이름을 쓴다**(2026-10-14).
#: 예전에는 U-Plane 만 `SUMMARY_CREATE_TIME`(규격 `SummaryCreateTime`)이고
#: C-Plane 은 `EVENT_TIME` 이었다. 한 묶음으로 묶으면서 통일했다 — 상용
#: `PM_*` 와 집계 `PM_COR_*`(`EVENT_TIME`)에 대응이 분명한 쪽이다.
#: U-Plane 이 Parquet 로 나간 뒤에도 **컬럼 이름은 그대로다** — graphio 쪽
#: 정본은 `store/tables.py:UPLANE_TIME` 이고 **같은 값이어야 한다.**
UPLANE_SLOT = "EVENT_TIME"

#: U-Plane 계열 순서. 로그·집계 보고에서 자리를 고정한다.
#: **graphio 쪽 정본은 `store/tables.py:UPLANE_SERIES` 이고 같은 값이어야
#: 한다** — 그 문자열이 `GP_KPI_U_CELL_1M.SERIES` 에 그대로 들어간다.
UPLANE_SERIES: tuple[str, ...] = ("transport", "dns", "http")

#: U-Plane Parquet 를 몇 분치 남길지. **사람이 10분으로 정했다**(2026-10-14).
#: 집계 여부를 보지 않는다 — 근거는 `raw_parquet.purge` 머리말.
#: 설정으로 덮어쓴다(`pemdb1.uplane_parquet.retain_minutes`).
UPLANE_RETAIN_MINUTES = 10

#: U-Plane Parquet 루트의 기본값. **설정이 정본이다**
#: (`pemdb1.uplane_parquet.root`) — 이 값은 설정을 빠뜨렸을 때의 폴백이고,
#: 읽는 쪽 기본값(graphio `paths.uplane_raw`)과 **같은 디렉터리를 가리켜야
#: 한다.** 어긋나면 집계가 조용히 0행이 된다.
#:
#: **데이터를 양쪽 코드 저장소 밖으로 옮겼다**(2026-10-14 저녁). 전에는
#: `../graphio-probe-rca/data/uplane_raw` 로 **읽는 쪽 git 작업 디렉터리**를
#: 가리켰다 — 쓰는 쪽이 남의 저장소에 분당 수 MB 를 쌓는 모양이었다.
#: `graphio-data-generator/` 는 git 저장소가 아니어서 그 자리에 맞고,
#: 운영의 `/DATA1/summary` 와 같은 성격이 된다.
#:
#: 상대경로는 `cli._uplane_store` 가 **`HERE`(저장소 루트) 기준**으로 푼다 —
#: cwd 와 무관하므로 어디서 띄워도 같은 디렉터리다.
UPLANE_ROOT_DEFAULT = "../graphio-data-generator/data/uplane_raw"


# --------------------------------------------------------------------------
# C-Plane 원시 Parquet — 2차 전환 (2026-10-14)
# --------------------------------------------------------------------------

#: C-Plane 계열 이름. **디렉터리 이름이 되고 `graphio` 쪽과 같아야 한다**
#: (`store/tables.py:CPLANE_SERIES`). 생성기 쪽 `SERIES_FIELDS` 의 키와도
#: 같은 값이라 한 글자만 어긋나도 집계가 조용히 0행이 된다.
CPLANE_SERIES = "lte_call"

#: 분 귀속 컬럼. U-Plane 과 **같은 이름**이고 graphio 쪽 정본은
#: `store/tables.py:XDR_TIME` 이다.
CPLANE_SLOT = "EVENT_TIME"

#: C-Plane Parquet 를 몇 분치 남길지. **1440분 = 24시간이다.**
#:
#: U-Plane(10분)보다 길게 두는 이유가 둘이다.
#:
#: 1. **구 MySQL 세대와 같은 창을 유지한다.** 파티션 보관이 `RETAIN_HOURS=24`
#:    였다. 저장소를 바꾼 것이 기능 범위를 조용히 줄이면 안 된다.
#: 2. **끊어 둔 기능을 되살릴 여지다.** SCR-06(호 조회)·SCR-07(가입자 추적)·
#:    EV-01·02·03·04c 는 "원시를 직접 조회"가 필요해서 끊었다(사람 지시).
#:    되살리기로 결정되면 **이 보관 기간 안의 구간만** 조회할 수 있다 —
#:    10분으로 두면 되살려도 쓸 수 없다.
#:
#: 설정으로 덮어쓴다(`pemdb1.cplane_parquet.retain_minutes`).
#: 디스크 비용은 실측 1분치 zstd 약 1.4MB → 24시간 약 2GB 다.
CPLANE_RETAIN_MINUTES = 1440

#: C-Plane Parquet 루트의 기본값. **설정이 정본이다**
#: (`pemdb1.cplane_parquet.root`) — 읽는 쪽 기본값(graphio
#: `paths.cplane_raw`)과 **같은 디렉터리를 가리켜야 한다.** 어긋나면 집계가
#: 조용히 0행이 된다. 저장소 밖으로 옮긴 근거는 위 `UPLANE_ROOT_DEFAULT`.
CPLANE_ROOT_DEFAULT = "../graphio-data-generator/data/cplane_raw"

#: C-Plane `(Parquet 컬럼, 규격 필드명, varchar 폭)` 153개 — **위치 대응이다.**
#:
#: ## 왜 코드에 있나
#:
#: 전에는 `xdr_mapping()` 이 `information_schema` 에서 컬럼 순서와 폭을
#: 읽었다. 테이블을 지우면 그 원천이 없어지므로 정본이 코드로 옮겨 온다 —
#: `UPLANE_FIELDS` 가 같은 이유로 그렇게 되어 있다. 값은 **삭제 직전의
#: `GP_RAW_LTE_CALL_KPI` 에서 그대로 떠 왔다**(154컬럼 중 `EVENT_TIME` 을 뺀
#: 153개). 집계 결과가 전후 동일해야 하고, 폭이 바뀌면 절단 결과가 조용히
#: 달라진다.
#:
#: ## 왜 이름이 아니라 위치로 맞추나
#:
#: U-Plane 은 규격 415필드 중 55개만 뽑으므로 위치 대응이 없어 이름으로
#: 맞췄다. C-Plane 은 생성기 필드 153개가 테이블 컬럼과 **1:1 순서 대응**이고
#: 이름이 서로 다르다(`AuthenticationInformation_Time` →
#: `AUTHINFORMATION_TIME` 처럼 8개가 줄여져 있고, `RESERVED_151` →
#: `RESERVED3` 처럼 번호도 다르다). 구 `xdr_mapping` 이 위치로 맞춘 이유가
#: 그것이고, 그 대응을 그대로 굳혔다. 두 번째 자리에 규격 필드명을 함께
#: 적어 두는 것은 **대응이 어긋났을 때 사람이 짚을 수 있게** 하려는 것이다 —
#: `cplane_spec()` 이 기동 때 생성기 필드와 대조한다.
#:
#: ## 타입이 없다 — 전부 `str` 이다
#:
#: `GP_RAW_LTE_CALL_KPI` 는 153컬럼이 전부 varchar 였고(§3 "모든 컬럼이
#: varchar 다") 집계가 그 전제로 쓰여 있다. Parquet 에서 숫자로 바꾸면
#: `'0'` 센티널·빈 문자열·`'021'` 같은 0채움이 전부 다르게 접히고,
#: **플래그 비교(`= '1'`)부터 어긋난다.** 저장소만 바꾸는 작업이므로
#: 표현은 그대로 둔다 — 숫자 판정은 읽는 쪽(graphio `metrics/cell_agg.py`)이
#: 구 SQL 과 같은 식으로 한다.
#:
#: 폭은 **0 이 "제한 없음"이 아니라 `EVENT_TIME` 뿐이고, 그것은 이 표에
#: 없다.** 153개 전부 양수다.
CPLANE_FIELDS: tuple[tuple[str, str, int], ...] = (
    ("SUMMARYCREATETIME", "SummaryCreateTime", 20),
    ("ONGOINGFLAG", "OngoingFlag", 1),
    ("IMSI", "IMSI", 30),
    ("mdn", "MDN", 30),
    ("IMEI", "IMEI", 30),
    ("SERVICECODE", "ServiceCode", 30),
    ("PAYCODE", "PayCode", 10),
    ("GENDER", "Gender", 2),
    ("AGE", "Age", 4),
    ("VENDOR", "Vendor", 6),
    ("MODEL", "Model", 4),
    ("PGW_ID", "PGW_ID", 10),
    ("IMS_PGW_ID", "ims_PGW_ID", 10),
    ("SGW_ID", "SGW_ID", 10),
    ("MME_ID", "MME_ID", 10),
    ("S6A_AUTHENTICATION_EQUIP_TYPE", "S6a_Authentication_Equip_Type", 1),
    ("S6A_AUTHENTICATION_EQUIP_ID", "S6a_Authentication_Equip_ID", 10),
    ("S6A_LOCATION_EQUIP_TYPE", "S6a_Location_Equip_Type", 1),
    ("S6A_LOCATION_EQUIP_ID", "S6a_Location_Equip_ID", 10),
    ("S13_EQUIP_TYPE", "S13_Equip_Type", 1),
    ("S13_EQUIP_ID", "S13_Equip_ID", 10),
    ("FIRST_ENB_ID", "First_eNB_ID", 30),
    ("FIRST_CELL_ID", "First_Cell_ID", 3),
    ("FIRST_ENB_VLAN_ID", "First_eNB_VLAN_ID", 30),
    ("LAST_ENB_ID", "Last_eNB_ID", 30),
    ("LAST_CELL_ID", "Last_Cell_ID", 3),
    ("LAST_ENB_VLAN_ID", "Last_eNB_VLAN_ID", 30),
    ("PDN_TYPE", "PDN_Type", 1),
    ("PDN_IPV4", "PDN_IPv4", 10),
    ("PDN_IPV6", "PDN_IPv6", 32),
    ("IMS_PDN_TYPE", "ims_PDN_Type", 1),
    ("IMS_PDN_IPV4", "ims_PDN_IPv4", 10),
    ("IMS_PDN_IPV6", "ims_PDN_IPv6", 32),
    ("OLD_CALL_TYPE", "old_call_type", 2),
    ("OLD_CALL_END_TIME", "old_call_end_time", 20),
    ("OLD_CALL_LAST_ENB_ID", "old_call_Last_eNB_ID", 30),
    ("OLD_CALL_LAST_CELL_ID", "old_call_Last_Cell_ID", 3),
    ("OLD_CALL_LAST_TAC", "old_call_Last_TAC", 10),
    ("CALL_TYPE", "call_type", 2),
    ("CALL_START_TIME", "call_start_time", 20),
    ("CALL_END_TIME", "call_end_time", 20),
    ("CALL_DURATION_TIME", "call_duration_time", 20),
    ("APN", "APN", 100),
    ("IMS_APN", "ims_APN", 100),
    ("S6A_ERROR_MESSAGE", "s6a_error_Message", 3),
    ("S6A_ERROR_TIME", "s6a_error_Time", 20),
    ("S6A_ERROR_CAUSE", "s6a_error_Cause", 10),
    ("AUTHINFORMATION_TIME", "AuthenticationInformation_Time", 20),
    ("AUTHINFORMATION_CAUSE", "AuthenticationInformation_Cause", 10),
    ("UPDATELOCATION_TIME", "UpdateLocation_Time", 20),
    ("UPDATELOCATION_CAUSE", "UpdateLocation_Cause", 10),
    ("S13_ERROR_MESSAGE", "s13_error_Message", 3),
    ("S13_ERROR_TIME", "s13_error_Time", 20),
    ("S13_ERROR_CAUSE", "s13_error_Cause", 10),
    ("MEIDENTITYCHECK_TIME", "MEIdentityCheck_Time", 20),
    ("MEIDENTITYCHECK_CAUSE", "MEIdentityCheck_Cause", 10),
    ("S1AP_ERROR_MESSAGE", "s1ap_error_Message", 10),
    ("S1AP_ERROR_TIME", "s1ap_error_Time", 20),
    ("S1AP_ERROR_CAUSE", "s1ap_error_Cause", 10),
    ("CNDOMAIN", "CNDomain", 2),
    ("INITMSG_RRC_ESTABLISH_CAUSE", "InitialUEMessage_RRC_Establishment_Cause", 2),
    ("PATHSWITCH_COUNT", "PathSwitch_count", 10),
    ("PATHSWITCHFAILURE_COUNT", "PathSwitchFailure_count", 10),
    ("UECONTEXTRELEASEREQUEST_TIME", "UEContextReleaseRequest_Time", 20),
    ("UECONTEXTRELEASEREQUEST_CAUSE", "UEContextReleaseRequest_Cause", 10),
    ("UECONTEXTRELEASE_TIME", "UEContextRelease_Time", 20),
    ("UECONTEXTRELEASE_CAUSE", "UEContextRelease_Cause", 10),
    ("EMM_ERROR_MESSAGE", "emm_error_Message", 10),
    ("EMM_ERROR_TIME", "emm_error_Time", 20),
    ("EMM_ERROR_CAUSE", "emm_error_Cause", 10),
    ("DETACHREQUEST_TIME", "DetachRequest_Time", 20),
    ("DETACHREQUEST_CAUSE", "DetachRequest_Cause", 10),
    ("DETACHREQUEST_TYPE", "DetachRequest_Type", 2),
    ("DETACHREQUEST_SWITCHOFF", "DetachRequest_Switchoff", 2),
    ("DETACHREQUEST_DIRECTION", "DetachRequest_Direction", 2),
    ("ESM_ERROR_MESSAGE", "esm_error_Message", 10),
    ("ESM_ERROR_TIME", "esm_error_Time", 20),
    ("ESM_ERROR_CAUSE", "esm_error_Cause", 10),
    ("S11_ERROR_MESSAGE", "s11_error_Message", 10),
    ("S11_ERROR_TIME", "s11_error_Time", 20),
    ("S11_ERROR_CAUSE", "s11_error_Cause", 10),
    ("S10_ERROR_MESSAGE", "s10_error_Message", 10),
    ("S10_ERROR_TIME", "s10_error_Time", 20),
    ("S10_ERROR_CAUSE", "s10_error_Cause", 10),
    ("S3_ERROR_MESSAGE", "s3_error_Message", 10),
    ("S3_ERROR_TIME", "s3_error_Time", 20),
    ("S3_ERROR_CAUSE", "s3_error_Cause", 10),
    ("SMS_MO_CP_ERROR_CAUSE", "sms_mo_cp_error_cause", 10),
    ("SMS_MO_RP_ERROR_CAUSE", "sms_mo_rp_error_cause", 10),
    ("SMS_MO_TP_ERROR_CAUSE", "sms_mo_tp_error_cause", 10),
    ("SMS_MT_CP_ERROR_CAUSE", "sms_mt_cp_error_cause", 10),
    ("SMS_MT_RP_ERROR_CAUSE", "sms_mt_rp_error_cause", 10),
    ("SMS_MT_TP_ERROR_CAUSE", "sms_mt_tp_error_cause", 10),
    ("ATTEMPT_FLAG", "attempt_flag", 1),
    ("SUCCESS_FLAG", "success_flag", 1),
    ("DATA_ATTEMPT_FLAG", "data_attempt_flag", 1),
    ("DATA_SUCCESS_FLAG", "data_success_flag", 1),
    ("IMS_ATTEMPT_FLAG", "ims_attempt_flag", 1),
    ("IMS_SUCCESS_FLAG", "ims_success_flag", 1),
    ("DROP_FLAG", "drop_flag", 1),
    ("PAGING_ATTEMPT_FLAG", "paging_attempt_flag", 1),
    ("PAGING_SUCCESS_FLAG", "paging_success_flag", 1),
    ("DETACH_FLAG", "detach_flag", 1),
    ("NPR_FLAG", "npr_flag", 1),
    ("AUTH_ATTEMPT_FLAG", "auth_attempt_flag", 1),
    ("AUTH_SUCCESS_FLAG", "auth_success_flag", 1),
    ("LOCATION_ATTEMPT_FLAG", "location_attempt_flag", 1),
    ("LOCATION_SUCCESS_FLAG", "location_success_flag", 1),
    ("MECHECK_ATTEMPT_FLAG", "mecheck_attempt_flag", 1),
    ("MECHECK_SUCCESS_FLAG", "mecheck_success_flag", 1),
    ("FIRST_ERROR_INTERFACE_PROTOCOL", "first_error_interface_protocol", 2),
    ("FIRST_ERROR_MESSAGE", "first_error_message", 3),
    ("FIRST_ERROR_TIME", "first_error_time", 20),
    ("FIRST_ERROR_CAUSE", "first_error_cause", 10),
    ("LAST_ERROR_INTERFACE_PROTOCOL", "last_error_interface_protocol", 2),
    ("LAST_ERROR_MESSAGE", "last_error_message", 3),
    ("LAST_ERROR_TIME", "last_error_time", 20),
    ("LAST_ERROR_CAUSE", "last_error_cause", 10),
    ("INTERVAL_FIRST_ENB_ID", "interval_First_eNB_ID", 30),
    ("INTERVAL_FIRST_ENB_IP", "interval_First_eNB_IP", 10),
    ("INTERVAL_FIRST_CELL_ID", "interval_First_Cell_ID", 3),
    ("INTERVAL_FIRST_TAC", "interval_First_TAC", 10),
    ("INTERVAL_FIRST_ENB_C_UID", "interval_First_eNB_C_UID", 10),
    ("INTERVAL_FIRST_ENB_VLAN_ID", "interval_First_eNB_VLAN_ID", 30),
    ("INTERVAL_CALL_START_TIME", "interval_call_start_time", 20),
    ("OLD_CALL_S1AP_RELEASE_CAUSE", "old_call_s1ap_release_cause", 10),
    ("INITIAL_ACCESS_DURATION", "initial_access_duration", 20),
    ("INITIAL_ACCESS_MSG_COUNT", "initial_access_msg_count", 10),
    ("INITIAL_CORE_DURATION", "initial_core_duration", 20),
    ("INITIAL_CORE_MSG_COUNT", "initial_core_msg_count", 10),
    ("INITIAL_PAGING_DURATION", "initial_paging_duration", 20),
    ("INITIAL_PAGING_MSG_COUNT", "initial_paging_msg_count", 10),
    ("INITIAL_PAGING_ATTEMPT_COUNT", "initial_paging_attempt_count", 10),
    ("IMSI_MCC_MNC_INFO", "imsi_mcc_mnc_info", 7),
    ("UE_DCNR", "ue_dcnr", 2),
    ("INITIAL_NR_CONN_TIME", "initial_nr_conn_time", 20),
    ("UE_USAGE_TYPE", "ue_usage_type", 3),
    ("MME_RESTRICT_DCNR", "mme_restrict_dcnr", 2),
    ("MODIFYBEARER_SUCCESS_COUNT", "ModifyBearer_success_count", 10),
    ("INITIALUEMESSAGE_TIME", "InitialUEMessage_Time", 20),
    ("EXCHANGENUMBER", "ExchangeNumber", 4),
    ("NAS_KEY_VALIDITY", "nas_key_validity", 3),
    ("EQUIP_NW", "equip_nw", 3),
    ("FIRST_ENB_PLMN", "First_eNB_PLMN", 6),
    ("LAST_ENB_PLMN", "Last_eNB_PLMN", 6),
    ("OLD_CALL_LAST_ENB_PLMN", "old_call_Last_eNB_PLMN", 6),
    ("INTERVAL_FIRST_ENB_PLMN", "interval_First_eNB_PLMN", 6),
    ("OLD_CALL_ERROR_INF_PROTOCOL", "old_call_error_interface_protocol", 2),
    ("OLD_CALL_ERROR_CAUSE", "old_call_error_cause", 10),
    ("RESERVED3", "RESERVED_151", 10),
    ("RESERVED4", "RESERVED_152", 10),
    ("RESERVED5", "RESERVED_153", 10),
    ("RESERVED6", "RESERVED_154", 10),
)

#: C-Plane Parquet 에서 **값을 비우는** 컬럼(`write_xdr`). 컬럼 자체는 남는다.
CPLANE_REDACTED: tuple[str, ...] = ("GENDER", "AGE", "EXCHANGENUMBER")


# --------------------------------------------------------------------------
# 평시 배경 — 장애가 없을 때도 분모가 있어야 한다
# --------------------------------------------------------------------------

#: Call Type(`CD_CALL_TYPE` 규격 체계 `1`~`11`) → 절차 그룹.
#:
#: 평시 배경이 그룹별로 다른 비율을 쓴다 — Attach 는 인증을 100% 하고
#: Service 는 2% 만 한다. **모르는 코드는 `"service"` 다**(불변규칙 17) —
#: 0 으로 떨어뜨리면 "그 절차는 인증을 안 한다"와 "코드를 모른다"가 섞인다.
_CT_GROUP = {
    "1": "attach", "2": "attach", "8": "attach",    # Attach MO/MT · Ext Svc MT
    "5": "tau",
    "3": "service", "4": "service", "7": "service",
    "6": "paging",
    "9": "detach", "10": "handover", "11": "handover",
}

#: 절단 사유 그룹 → S1AP Cause 후보. **전부 `S1AP_NORMAL_CAUSES` 밖이어야
#: `DROP_CNT` 가 세어진다**(불변규칙 6 · `_p_drop`).
#:
#: ⚠️ `201`·`303`·`406`·`504` 는 graphio `S1AP_UNSPECIFIED` 라
#: `DROP_TRANSPORT`/`NAS`/`PROTO`/`NODE` 가 아니라 **`DROP_UNSPEC` 으로 간다**
#: (`cell_agg._drop_group` 이 `exclude=UNSPEC_CODES`). V3 §3.4-③ 의 표가
#: `transport` 에 `201` 을, `unspec` 에도 `201` 을 둔 것은 그 사정을 반영한
#: 것이고, 결과적으로 `DROP_TRANSPORT` 실측 비중은 적어 둔 12% 의 절반이 된다.
_DROP_CAUSES = {
    # **정상 종료도 절단으로 센다** (2026-10-22 운영 실측 교정).
    #
    # 구 구현은 여섯 그룹 전부 `S1AP_NORMAL_CAUSES` **밖**이었다. 근거는
    # "정상 종료면 `DROP_CNT` 가 안 세어진다" 였는데 **그것이 틀렸다** —
    # `cell_agg.py:491` 의 `DROP_CNT` 는 `DROP_FLAG` 만 본다(Cause 무관).
    # 정상 종료는 `DROP_NORMAL`(:536)이 **따로** 세고, 상용과 대조할 때만
    # `DROP_CNT - DROP_NORMAL` 을 쓴다(그 파일 §"다른 담당자에게").
    #
    # 그 결과 `DROP_NORMAL` 이 **항상 0** 이라 한 번도 검증되지 않았다.
    # 운영 실측(`drop_flag=1` 157건)은 정반대다:
    #
    #     normal (300·302)   72건  45.9%   ← 가장 많다
    #     unspec (504)       61건  38.9%
    #     radio  (1xx)       24건  15.3%
    #     transport/node/nas/proto  0건
    #
    # **`C-04` 는 바뀌지 않는다** — `drop_rate` 가 그대로고 `DROP_CNT` 는
    # 플래그만 보므로 절단 **분류**만 달라진다.
    "normal": (300, 302),                   # S1AP_NORMAL_CAUSES → DROP_NORMAL
    "radio": (121, 125, 126, 110, 112),     # S1AP 1xx → DROP_RADIO
    "transport": (200, 201),                # 2xx → DROP_TRANSPORT
    "node": (500, 501, 502, 503),           # 5xx → DROP_NODE
    "nas": (301, 303, 304),                 # 3xx → DROP_NAS
    "proto": (400, 401, 402, 403, 404, 405, 406),   # 4xx → DROP_PROTO
    "unspec": (201, 303, 406, 504),         # S1AP_UNSPECIFIED → DROP_UNSPEC
}


@dataclass
class Baseline:
    """평시 배경의 모수 — `config/datagen.yaml` 의 `pemdb1.baseline`.

    ## 왜 필요한가

    `success_only=True` 가 "평소 전부 녹색"을 만드는데, 그것이 지나쳐 **분모까지
    0 으로 만들었다**. 실측(`cplane_raw` 194만 건) —

        P-01 인증 성공률     상시 0%   ← 분모가 장애 호뿐이었다
        P-02 가입정보 성공률  분모 0    ← `location_*_flag` 미기입
        P-03 단말식별 성공률  분모 0    ← `mecheck_*_flag` 미기입
        P-04 페이징 성공률    상시 100% ← 실패 0건
        P-07 NPR 발생률      전부 0    ← `npr_flag` 미기입
        C-04 절단률          0.0036%   ← `success_only` 가 `drop=0` 강제
        PSF  PathSwitch 실패  분모 0    ← `PathSwitch_count` 미기입

    분모가 없으면 `R-01`(P-01)·`R-01b`(P-02)·`R-25`(P-04)·`R-17`(PSF) 이
    **구조적으로 발동할 수 없고**, SC-04·14·15·09 는 주입해도 아무 일이
    일어나지 않는다. 평시 배경은 "실패를 만드는 것"이 아니라 **분모를 만드는
    것**이고, 그래서 `success_only` 와 무관하게 적용한다.

    ## 🔴 전부 PoC 기본값이다

    운영 실측이 아니다(V3 §12.1 의 1~8번). 운영 값이 들어오면 yaml 한 곳만
    고친다 — 주석·문서에 "실측"이라고 적지 않는다.
    """

    #: 절차 시도 비율 — `_CT_GROUP` 의 그룹별. 이 값이 `P-01` 의 **분모**를
    #: 정한다. 너무 낮으면 `MIN_PROCEDURE_DENOM=40` 을 못 채워 `R-01` 이
    #: 발동하지 않고, 너무 높으면 인증이 모든 호에 붙어 비현실적이 된다.
    #: 분당 6,000호 기준 Attach 0.29% + TAU 3.2%×0.35 + Service 95%×0.02
    #: ≈ 2.9% → 분당 174건이라 1분 창에서 분모 40을 넘는다.
    auth_attempt: dict = field(
        default_factory=lambda: {"attach": 1.00, "tau": 0.35, "service": 0.02})
    auth_success: float = 0.999
    location_attempt: dict = field(
        default_factory=lambda: {"attach": 1.00, "tau": 0.90, "service": 0.00})
    location_success: float = 0.9995
    mecheck_attempt: dict = field(
        default_factory=lambda: {"attach": 0.60, "tau": 0.00, "service": 0.00})
    mecheck_success: float = 0.9998
    #: `paging_attempt` 는 실측 `proc_ratio` 를 그대로 쓴다 — 여기는 성공률만
    paging_success: float = 0.98
    npr_rate: float = 0.0008
    #: 연결 **후** 절단. `success=1` 인 호에만 선다(규칙 C-2)
    drop_rate: float = 0.003
    #: 절단 사유 구성비. **합이 1.0 이어야 한다** — 아니면 멈춘다
    #: 절단 사유 구성비. **운영 실측 기반**(2026-10-22) — 근거는
    #: `_DROP_CAUSES` 머리말. 관측된 세 그룹이 0.93 이고 나머지 넷은
    #: 실측 0건이지만 **표본이 157건이라 "없다"로 단정하지 않고** 최소치만
    #: 남긴다. KPI 를 켜려고 비중을 올리지는 않는다.
    drop_cause_mix: dict = field(default_factory=lambda: {
        "normal": 0.45, "unspec": 0.33, "radio": 0.15,
        "transport": 0.03, "node": 0.02, "nas": 0.01, "proto": 0.01,
    })
    #: PathSwitch 시도 비율 — 그룹별. `PSF` 의 분모(`ps_cnt + psf_cnt`)다
    pathswitch_attempt: dict = field(
        default_factory=lambda: {"service": 0.08, "handover": 1.00})
    pathswitch_fail: float = 0.02
    #: 직전 호 기록(`old_call_*`)을 남기는 비율. **`OLD_FAIL_CNT` 의 분자가
    #: 여기서 생긴다** — 비워 두면 `PM_COR_LTE_CALL_1M.OLD_FAIL_CNT` 와
    #: `OLD_SAME_IFACE` 두 컬럼이 **구조적으로 늘 0** 이고, 0 은 "직전 호
    #: 실패가 없다"로 읽힌다(불변규칙 17). 실패한 호에만 적용된다.
    old_call_fail: float = 0.18
    #: 그중 **직전 호와 같은 구간**에서 실패한 비율 — `OLD_SAME_IFACE`.
    #: "같은 원인의 반복" 신호이고, 재시도가 같은 자리에서 또 막히는 모양이다.
    old_call_same_iface: float = 0.55

    @classmethod
    def from_cfg(cls, cfg: dict | None) -> "Baseline":
        """`Shape.from_cfg` 와 같은 모양 — **모르는 키는 멈춘다.**

        오타가 "기본값으로 돌았다"로 끝나면 평시 분모가 조용히 어긋나고,
        그것은 탐지가 안 되는 형태로만 나타난다.

        dict 필드는 **덮지 않고 합친다** — `auth_attempt: {service: 0.05}` 만
        적어도 attach·tau 가 살아 있어야 한다.
        """
        b = cls()
        for k, v in (cfg or {}).items():
            if not hasattr(b, k):
                raise RuntimeError(f"pemdb1.baseline 의 모르는 키: {k}")
            cur = getattr(b, k)
            if isinstance(cur, dict):
                unknown = set(v or {}) - set(cur)
                if unknown:
                    raise RuntimeError(
                        f"pemdb1.baseline.{k} 의 모르는 키: {sorted(unknown)}")
                cur.update({ik: float(iv) for ik, iv in (v or {}).items()})
            else:
                setattr(b, k, float(v))
        total = sum(b.drop_cause_mix.values())
        if abs(total - 1.0) > 1e-6:
            raise RuntimeError(
                f"pemdb1.baseline.drop_cause_mix 의 합이 {total:g} 다 — 1.0 이어야 "
                "한다. 합이 1 이 아니면 그룹 비율이 적어 둔 값과 달라지고, "
                "`DROP_RADIO/DROP_CNT` 통과 조건이 왜 안 맞는지 알 수 없다")
        return b


# --------------------------------------------------------------------------
# 실측 분포
# --------------------------------------------------------------------------


#: 나라별 기종 비율 파일 — 없는 나라는 실측(`_distributions.json`) 그대로다
VENDOR_SHARE_FILES = {"jp": "ue_share_jp.json"}


def _vendor_share_path(data_dir: Path, locale: str | None) -> Path | None:
    """그 나라의 기종 비율 파일 경로. 표에 없는 나라면 None, 표에는 있는데 파일이 없으면 경고하고 None."""
    name = VENDOR_SHARE_FILES.get(str(locale or ""))
    if name is None:
        return None
    path = Path(data_dir) / "pemdb1" / name
    if not path.exists():
        print(f"  ! 기종 비율 파일 {path} 이 없다 — 실측(한국) 기종 분포를 쓴다", flush=True)
        return None
    return path


def _load_home_resid(data_dir: Path, locale: str | None) -> dict[str, float]:
    """셀 키 → 그 셀의 상주 인구 몫(`tools/bake_home_resid.py` 가 굽는다 · 2026-11-26 사용자 결정 11).

    추가 가입자를 주택가 쪽으로 더 두는 데만 쓴다(`_make_extra_subs`). 파일이 없으면 경고하고 빈 표 — 지금처럼
    eNB 균등이다. `data/pemdb1/` 이 아니라 `data/` 에 두는 이유: 그 아래는 이미지에서 빠진다(`.dockerignore`)."""
    path = Path(data_dir) / f"home_resid_{locale or 'kr'}.json"
    if not path.exists():
        print(f"  ! 주거 표 {path} 이 없다 — 추가 가입자는 eNB 균등으로 둔다(tools/bake_home_resid.py)", flush=True)
        return {}
    return {str(k): float(v) for k, v in json.loads(path.read_text(encoding="utf-8"))["counts"].items()}


def _route_cell_keys(path: str) -> set[str]:
    """노선 파일(`mobility.routes_file` · 야마노테선)에 적힌 셀 키 전부. 파일이 없으면 경고하고 빈 집합.

    추가 가입자 정원(`_extra_homes`)이 「야마노테선 셀」을 고르는 데만 쓴다 — 탑승자 배치(`_seat_mobility`)는 따로 읽는다.
    여기서는 모르는 셀 키를 멈추지 않는다(생성 범위 밖 셀은 그냥 정원 대상이 아니다)"""
    if not path:
        return set()
    p = Path(path)
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[2] / p
    if not p.exists():
        print(f"  ! 노선 파일 {p} 이 없다 — 추가 가입자 정원에 야마노테선 몫을 주지 않는다", flush=True)
        return set()
    return {str(k) for r in json.loads(p.read_text(encoding="utf-8")) for k in r.get("cells", ())}


class Distributions:
    """`_distributions.json` 의 실측 구성비 샘플러.

    생성기 자체 프로파일(`data/profile.json`)은 PoC 용 합성 분포라 상용과
    구성비가 다르다. CALL_TYPE 비율이 틀리면 트래픽 구성비가 바뀌어 품질이
    그대로여도 전체 합산 소통률이 움직인다(불변규칙 3).
    """

    #: 희소 Call Type 의 **최소 비율**. 실측 그대로 뽑으면 분당 20,000호에서
    #: 어떤 절차는 1건도 안 나온다 —
    #:
    #:     2 Attach MT   0.0024% → 0.5건/분
    #:     9 Detach MO   0.0140% → 2.8건/분
    #:     7 Ext Svc MO  0.0214% → 4.3건/분
    #:
    #: 최소 표본은 분모 20건이고(불변규칙 5) 그 위에 이항검정이 한 겹 더 있다.
    #: 분당 몇 건짜리 절차는 30분 창에서도 판정이 서지 않아 **화면·탐지·RCA 가
    #: 그 절차를 한 번도 다루지 않는다** — 에러 없이 기능이 비어 있는 상태다.
    #:
    #: 0.3% 면 분당 60건이라 1분 창에서 분모 20을 넘는다. **실측 분포를 일부러
    #: 왜곡하는 것**이므로 근거를 남긴다: 사용자 지시(2026-10-14) — "에러 case
    #: 말고도 조금씩 데이터가 만들어져야 한다". 구성비 자체는 그대로다 —
    #: Service(3·4)가 여전히 95% 이상이고 Attach 는 적다(불변규칙 3 의 취지).
    CALL_TYPE_FLOOR = 0.003

    #: 바닥을 **적용하지 않는** Call Type. `codes.CALL_TYPE` 에 정의가 없는 값은
    #: 늘리면 안 된다 — 화면이 `UNKNOWN` 으로 표기하고 H-17(미정의 코드
    #: 출현률)이 오른다. 실측의 `0` 이 그렇다(6건, 규격서에 없음).
    CALL_TYPE_FLOOR_EXCLUDE = frozenset({"0"})

    def __init__(self, path: Path, rng: random.Random, success_only: bool = True,
                 call_type_floor: float | None = None,
                 baseline: "Baseline | None" = None,
                 #: APN 값 변환표(`region.apn_map`). 비면 실측(한국) 값 그대로다.
                 apn_map: dict[str, str] | None = None,
                 #: 기종 비율 파일(`ue_share_jp.json`). None 이면 실측(한국) 20쌍 그대로다
                 vendor_share: Path | None = None):
        d = json.loads(path.read_text(encoding="utf-8"))
        self.rng = rng
        self.success_only = success_only
        #: 평시 배경 모수. ``None`` 이면 절차 플래그·절단을 만들지 않는다 —
        #: 구 동작이고, 그때 `P-01`~`P-04`·`C-04`·`PSF` 의 분모가 비는 것도
        #: 그대로다(`Baseline` 머리말의 실측 표).
        self.baseline = baseline

        self.call_types = [e["v"] for e in d["call_type"]]
        self.call_type_w = self._floored_call_type_w(
            self.call_types, [e["n"] for e in d["call_type"]],
            self.CALL_TYPE_FLOOR if call_type_floor is None else call_type_floor,
        )
        #: CALL_TYPE 별 플래그 비율 — "Detach인데 소통 성공" 같은 조합을 막으려면
        #: 플래그를 주변분포로 따로 뽑지 않고 Call Type 조건부로 뽑아야 한다.
        self.flag_ratio = {
            e["v"]: {
                "att": e["att"] / e["n"],
                "suc": e["suc"] / e["n"],
                "drop": e["drop"] / e["n"],
                "detach": e["detach"] / e["n"],
            }
            for e in d["call_type"] if e["n"]
        }

        #: First Error (iface, cause) 결합분포. 주변분포로 따로 뽑으면 실제로
        #: 존재하지 않는 조합(S11 구간에 EMM Cause)이 생겨 룰이 엉뚱하게 발동한다.
        #: iface='0' 은 TIMEOUT(900/901/902) 자리다 — 실측에서 901 이 가장 많다.
        self.errors = [(e["iface"], e["cause"]) for e in d["first_error"]]
        self.error_w = [e["n"] for e in d["first_error"]]

        #: 비정상 해제 Cause — 절단 호에 붙인다. 정상 종료를 절단 호에 붙이면
        #: D-02~D-05 분류가 무의미해진다.
        ab = [e for e in d["release_cause"]
              if e["v"] not in NORMAL_RELEASE and e["v"] != "0"]
        self.abnormal = [e["v"] for e in ab] or ["500"]
        self.abnormal_w = [e["n"] for e in ab] or [1]

        # **비중은 실측 그대로, 값만 그 나라 것으로** (2026-10-30). 실측 분포는
        # 한국 SKT APN 이라 JP 로 돌려도 `*.sktelecom.com…mcc450` 이 나왔다 —
        # 시나리오 정답지(SC-11·19)와 APN 축이 한국 값을 말했다. 표에 없는 값은
        # 그대로 둔다(빈 값 · 표가 모르는 새 값).
        amap = apn_map or {}
        self.apns = [amap.get(e["v"], e["v"]) for e in d["apn"]]
        self.apn_w = [e["n"] for e in d["apn"]]

        self.vendor_models = [(e["vendor"], e["model"]) for e in d["vendor_model"]]
        self.vendor_model_w = [e["n"] for e in d["vendor_model"]]
        if vendor_share is not None:
            self._use_vendor_share(vendor_share)

        #: 부가 절차 플래그(Data/IMS/Paging)의 CALL_TYPE 조건부 비율.
        #: `d["call_type"]` 에는 주 상태 플래그(att/suc/drop/detach)만 있고
        #: 부가 플래그는 `d["flags"]["by_call_type"]` 에 따로 실려 있다 —
        #: 그걸 읽지 않아서 `IMS_ATTEMPT_FLAG`·`DATA_ATTEMPT_FLAG` 가
        #: **320,044행 전부 '0'** 이 됐다(실측). 분모가 0 이면 `C-20`·`C-21`
        #: 이 한 번도 판정되지 않고, SC-12(IMS PDN) 는 변형 조건
        #: (`ims_attempt_flag == '1'`)에 걸릴 레코드가 없어 주입 자체가
        #: 성립하지 않는다. 실측 비율(CALL_TYPE 3·4 에서 ims ~87%)을 쓴다.
        self.proc_ratio: dict[str, dict[str, float]] = {}
        for e in ((d.get("flags") or {}).get("by_call_type") or []):
            n = e.get("n") or 0
            if not n:
                continue
            self.proc_ratio[str(e["CALL_TYPE"])] = {
                k: e.get(k, 0) / n for k in
                ("data_attempt", "data_success", "ims_attempt",
                 "ims_success", "paging_attempt", "paging_success")
            }

        rel = d["release_cause"]
        if success_only:
            # 성공 전용 베이스라인에는 비정상 해제를 남기지 않는다. 실측 비율을
            # 그대로 쓰면 0.1% 가량의 비정상 Cause(504·126·101…)가 섞여
            # PM_ENB_CAUSE_1M 에 평시 잡음으로 남는다 — PoC 는 "평소 전부 녹색"이다.
            rel = [e for e in rel if e["v"] in NORMAL_RELEASE or e["v"] == "0"]
        self.releases = [e["v"] for e in rel]
        self.release_w = [e["n"] for e in rel]

    @classmethod
    def _floored_call_type_w(cls, types: list[str], weights: list[int],
                             floor: float) -> list[float]:
        """희소 Call Type 가중치를 ``floor`` 까지 끌어올린다.

        올린 몫은 **바닥 위에 있는 타입에서 비례 차감**한다. 전체 합을 그대로
        두어야 `rng.choices` 의 상대 비율이 의도한 값이 된다 — 그냥 더하면
        피크 타입(3·4)의 몫이 함께 줄어드는 양을 계산할 수 없다.

        ``floor`` 가 0 이면 실측 그대로 돌려준다(끄는 경로).
        """
        total = float(sum(weights))
        if floor <= 0 or total <= 0:
            return [float(w) for w in weights]

        target = total * floor
        out = [float(w) for w in weights]
        # ① 바닥 미만을 끌어올리고 필요한 양을 센다
        need = 0.0
        donors: list[int] = []
        for i, (v, w) in enumerate(zip(types, out)):
            if v in cls.CALL_TYPE_FLOOR_EXCLUDE:
                continue
            if w < target:
                need += target - w
                out[i] = target
            else:
                donors.append(i)
        if need <= 0 or not donors:
            return out
        # ② 바닥 위에 있는 타입에서 비례 차감. 차감해도 바닥을 깨지 않는다 —
        #    실측에서 3·4 가 95% 이므로 몇 % 를 덜어도 여유가 크다.
        pool = sum(out[i] for i in donors)
        if pool <= need:
            return out                      # 덜 수 없으면 비율만 올린 채 둔다
        for i in donors:
            out[i] -= need * (out[i] / pool)
        return out

    def _pick(self, pool: list, weights: list):
        return self.rng.choices(pool, weights=weights, k=1)[0]

    def call_type(self) -> str:
        return self._pick(self.call_types, self._ct_w_now or self.call_type_w)

    #: 이 분 호 종류 가중 — 깊은 새벽에 TAU 몫을 올린 것(`set_ct_lift`). None 이면 실측 가중 그대로
    _ct_w_now: list | None = None

    def set_ct_lift(self, lift: float, keep=frozenset({"5"})) -> None:
        """이 분 TAU(``keep``) 추첨 가중에 ``lift`` 를 곱한다(2026-12-11 · `generator.tau_lift`) — 1 이면 실측 그대로.

        콜 총수(`_volume`)는 그대로고 그 안의 몫만 바뀐다. 새벽에 실제 사용 호는 깊게 줄고 TAU 는 옛 얕은 곡선만큼만 준다"""
        if abs(lift - 1.0) < 1e-9:
            self._ct_w_now = None
            return
        self._ct_w_now = [w * lift if str(v) in keep else w for v, w in zip(self.call_types, self.call_type_w)]

    def apn(self) -> str:
        return self._pick(self.apns, self.apn_w)

    def vendor_model(self) -> tuple[str, str]:
        return self._pick(self.vendor_models, self.vendor_model_w)

    def _use_vendor_share(self, path: Path) -> None:
        """기종 비율을 나라 파일로 바꾼다(2026-11-16 · 사용자 "실제 단말 비율처럼, 임의로 지정하지 말고").

        실측 20쌍은 한국 상용 표본이고 기종 사전(`CM_UE_MODEL`)의 이름은 그 코드에 나중에 붙인 PoC 배정이라,
        일본에서 「Xiaomi 14 2.6%」처럼 시장과 맞지 않았다. **빈 값(Vendor·Model IE 부재)의 몫은 실측 그대로
        둔다** — 단말 비율이 아니라 절차의 측정 속성이다. 나머지 몫을 파일의 `models.w`(합 1)로 나눈다.
        파일을 못 읽으면 경고하고 실측 분포를 쓴다
        """
        try:
            rows = json.loads(Path(path).read_text(encoding="utf-8"))["models"]
            share = [((r["vendor"], r["model"]), float(r["w"])) for r in rows if float(r["w"]) > 0]
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"  ! 기종 비율 파일 {path} 을 못 읽었다 — 실측(한국) 기종 분포를 쓴다({e})", flush=True)
            return
        if not share:
            print(f"  ! 기종 비율 파일 {path} 이 비었다 — 실측(한국) 기종 분포를 쓴다", flush=True)
            return
        tot = sum(self.vendor_model_w)
        blank = sum(w for vm, w in zip(self.vendor_models, self.vendor_model_w) if vm == ("", ""))
        rest = (tot - blank) / sum(w for _, w in share)
        self.vendor_models = [("", "")] * bool(blank) + [vm for vm, _ in share]
        self.vendor_model_w = [blank] * bool(blank) + [w * rest for _, w in share]

    def release_cause(self) -> str:
        return self._pick(self.releases, self.release_w)

    def abnormal_release(self) -> str:
        return self._pick(self.abnormal, self.abnormal_w)

    def first_error(self) -> tuple[str, str]:
        return self._pick(self.errors, self.error_w)

    def flags(self, call_type: str) -> dict[str, int]:
        """CALL_TYPE 조건부 플래그. 성공 전용이면 성공=시도·절단=0.

        부가 절차 플래그(Data/IMS/Paging)를 함께 낸다. 주변분포로 따로 뽑지
        않는 이유는 주 상태 플래그와 같다 — `PAGING` 호에 IMS 시도가 서는
        식의 없는 조합이 생기면 `C-20`·`C-21` 교차 KPI 가 무너진다
        (불변규칙 3).
        """
        r = self.flag_ratio.get(call_type)
        if not r:
            return {"att": 0, "suc": 0, "drop": 0, "detach": 0,
                    "data_att": 0, "data_suc": 0, "ims_att": 0, "ims_suc": 0,
                    "pg_att": 0, "pg_suc": 0,
                    "auth_att": 0, "auth_suc": 0, "loc_att": 0, "loc_suc": 0,
                    "mec_att": 0, "mec_suc": 0, "npr": 0}
        rng = self.rng
        att = 1 if rng.random() < r["att"] else 0
        if self.success_only:
            suc, drop = att, 0
        else:
            suc = 1 if att and rng.random() < (r["suc"] / r["att"] if r["att"] else 0) else 0
            # **시도하지 않은 호는 절단되지 않는다** (2026-10-22 교정).
            # 구 구현은 `att` 와 독립으로 뽑아 `att=0 · drop=1` 을 만들었다 —
            # 운영 10만 행에서 `att=0` 인 조합 5종은 **전부 drop=0** 이다.
            # 드물지만(4만 건 중 1건) 분모 없는 분자라 `C-04` 를 흔든다.
            drop = 1 if att and rng.random() < r["drop"] else 0
        detach = 1 if rng.random() < r["detach"] else 0

        p = self.proc_ratio.get(call_type) or {}
        out = {"att": att, "suc": suc, "drop": drop, "detach": detach}
        for key, a_name, s_name in (
            ("data", "data_attempt", "data_success"),
            ("ims", "ims_attempt", "ims_success"),
            ("pg", "paging_attempt", "paging_success"),
        ):
            a = 1 if rng.random() < p.get(a_name, 0.0) else 0
            # **접속 시도가 없으면 Data·IMS 도 없다** (2026-10-22 운영 실측).
            #
            # 구 구현은 `att` 와 **독립 추첨**해서 "시도하지 않은 호에 데이터
            # 세션이 있는" 조합을 2% 만들었다(4만 건 중 812·779건). 운영
            # 10만 행에서 `att=0` 인 조합은 5종뿐이고 **전부 data/ims 가 0** 이다:
            #
            #     0000000000 · 0000000100(detach) · 0000001000(authA)
            #     0000010000(pgA) · 0000010100(pgA+detach)
            #
            # **`pg` 는 제외한다** — 페이징은 망이 UE 를 부르는 것이라 접속
            # 시도와 독립이고, 운영에도 `att=0 · pg_att=1` 이 16,266건 있다.
            if key in ("data", "ims") and not att:
                a = 0
            if not a:
                out[f"{key}_att"], out[f"{key}_suc"] = 0, 0
                continue
            if self.success_only:
                sv = 1
            else:
                num, den = p.get(s_name, 0.0), p.get(a_name, 0.0)
                sv = 1 if rng.random() < (num / den if den else 0.0) else 0
            out[f"{key}_att"], out[f"{key}_suc"] = a, sv

        # ── 평시 배경 (2026-10-22) ────────────────────────────────────────
        #
        # **분모를 만드는 것이지 실패를 만드는 것이 아니다.** 그래서
        # `success_only` 와 무관하게 적용한다 — 성공률은 99.9% 대이고 바뀌는
        # 것은 "그 절차를 몇 건 수행했나"다. 이것이 없으면 `P-01`·`P-02`·
        # `P-03` 의 분모가 0 이라 **그 지표가 한 번도 판정되지 않는다.**
        bl = self.baseline
        if bl is None:
            for k in ("auth_att", "auth_suc", "loc_att", "loc_suc",
                      "mec_att", "mec_suc", "npr"):
                out[k] = 0
            return out
        grp = _CT_GROUP.get(call_type, "service")
        for key, att_map, suc_p in (
            ("auth", bl.auth_attempt, bl.auth_success),
            ("loc", bl.location_attempt, bl.location_success),
            ("mec", bl.mecheck_attempt, bl.mecheck_success),
        ):
            a = 1 if rng.random() < att_map.get(grp, 0.0) else 0
            out[f"{key}_att"] = a
            # 포함 관계 — `성공 ≤ 시도`(규칙 C-4). 시도하지 않은 절차에
            # 성공을 세우면 분자가 분모를 넘는다
            out[f"{key}_suc"] = 1 if a and rng.random() < suc_p else 0
        # 페이징은 **시도 비율을 실측에서 받고**(위 `proc_ratio`) 성공률만 덮는다.
        # 실패 0건이면 `P-04` 가 상시 100% 라 `R-25` 가 발동할 수 없다.
        if out["pg_att"]:
            out["pg_suc"] = 1 if rng.random() < bl.paging_success else 0
        # NPR 은 **페이징을 했을 때만** 성립한다 — 시도가 없으면 "응답이 없다"를
        # 말할 수 없다(2026-10-22 교정). 구 구현은 `pg_att` 와 무관하게 뽑아
        # 4만 건 중 17건의 모순을 만들었다. 운영에서 `npr=1` 인 조합은
        # `1000010010`(pg_att=1) 하나뿐이다.
        out["npr"] = 1 if out["pg_att"] and rng.random() < bl.npr_rate else 0
        # 연결 **후** 절단. `success_only` 모드에서만 평시 배경이 만든다 —
        # 실측 재현 모드(`success_only=False`)는 이미 실측 비율로 절단을
        # 뽑았고(위), 그 위에 또 걸면 두 분포가 겹친다.
        if self.success_only and out["att"] and out["suc"]:
            out["drop"] = 1 if rng.random() < bl.drop_rate else 0
        return out

    def drop_cause(self) -> int:
        """평시 절단의 해제 Cause — `drop_cause_mix` 로 그룹을 뽑고 그 안에서 고른다.

        **`normal` 그룹이 있다**(2026-10-22). 구 docstring 은 *"전부
        `S1AP_NORMAL_CAUSES` 밖이다. 안에 있으면 `DROP_CNT` 가 세어지지 않아
        `C-04` 가 0 으로 남는다"* 였는데 **그 전제가 틀렸다** —
        `cell_agg.DROP_CNT` 는 `DROP_FLAG` 만 보고 Cause 를 보지 않는다.
        근거와 운영 실측은 `_DROP_CAUSES` 머리말.
        """
        bl = self.baseline
        groups = list(bl.drop_cause_mix)
        g = self.rng.choices(groups, weights=[bl.drop_cause_mix[k] for k in groups],
                             k=1)[0]
        return self.rng.choice(_DROP_CAUSES[g])


# --------------------------------------------------------------------------
# 셀 마스터 — 상용 테이블에서 읽는다
# --------------------------------------------------------------------------


def _dms(value: str | None) -> float:
    """`37:33.43/220` → 37.5620. CM_CELL_REP_RU_LOC 의 좌표 표기다.

    도:분.초/밀리초 꼴이다. 파싱 실패는 0.0 — 좌표 없는 셀은 UNMAPPED 로 남는다.
    """
    if not value:
        return 0.0
    try:
        deg, rest = value.split(":", 1)
        mnt, rest = rest.split(".", 1)
        sec, milli = rest.split("/", 1)
        return int(deg) + int(mnt) / 60 + (int(sec) + int(milli) / 1000) / 3600
    except (ValueError, TypeError):
        return 0.0


def _weight(enb_id: str, cellnum: int) -> float:
    """셀별 상대 트래픽 규모 — eNB 해시로 결정론적으로 정한다.

    도심/교외 구분 정보가 마스터에 없다. 균등하게 두면 모든 셀이 같은 표본을
    가져 최소 표본 규칙(분모 20)이 실제로 걸리는지 확인할 수 없으므로, 재현
    가능한 편중을 준다. 같은 셀은 항상 같은 가중치가 나온다.
    """
    h = int(hashlib.sha256(f"{enb_id}:{cellnum}".encode()).hexdigest()[:8], 16)
    # 0.25 ~ 4.0 의 로그 균등 — 상위 셀이 하위 셀의 16배
    w = 0.25 * (16.0 ** ((h % 10_000) / 10_000))
    # `topo` 가 놓은 커버리지용 셀은 **낮은 가중**을 받는다. 그쪽은
    # `_pick_enbs` 가 한도 밖에서 항상 포함하므로, 같은 가중을 주면 분당 호
    # 수가 나뉘어 **기존 eNB 의 1분 창 표본이 깨진다**(근거는 `topo.TOPO_WEIGHT`).
    return w * TOPO_WEIGHT if _in_topo_band(enb_id) else w


#: 시나리오 대상 셀의 `traffic_weight` 하한.
#:
#: ## 왜 필요한가
#:
#: `ground_truth.json` 의 정답 셀 40개 중 **4개가 어떤 창에서도 분모를 못
#: 채웠다**(실측 2026-10-26). SC-21 의 트리거는 `U-12`(down 재전송률)이고
#: 그 분모는 호가 아니라 **패킷**이다(`paypkt_dn` · `min_denom=800` —
#: graphio `detect/detector.py:832` · `metrics/kpi.py:178`). 그 4개는 분당
#: 5~18패킷이라 30분 창(`ESCALATION_WINDOWS` 의 상한)에서도 미달이다.
#: **관측 불가한 셀에 장애를 넣는 시나리오는 성립하지 않는다** — 채점이
#: RCA 품질이 아니라 "그 셀이 보였는가"를 재게 된다.
#:
#: ## 왜 분모를 보장하지 않고 **고르는가**
#:
#: 반대 방향(미달 셀의 분모를 `min_denom` 까지 끌어올리기)은 쓰지 않는다.
#: `detector._significant` 의 통계량이 **분모의 √에 비례**하므로
#: `4 → 800` 으로 보장하면 `√200 = 14.1배` 민감한 탐지기가 되고, 채점이
#: RCA 품질이 아니라 "보장된 분모"를 재게 된다. 이쪽은 **원래 분모가 큰
#: 셀을 고르는 것**이라 생성 규칙이 그대로다 — 그 셀의 분모는 같은 weight
#: 대의 다른 셀과 같다.
#:
#: ## 왜 창고 조회도, 사전 모의도 아닌가
#:
#: `패킷/세션` 은 **셀의 속성이 아니라 "단일 스트림에서 몇 번째로 뽑았나"**
#: 다 — `generator.py:197` 이 계열당 `Sampler` 하나를 두고
#: `profile.py:337` 의 `self.rng.random()` 에 **셀 키가 들어가지 않는다.**
#: 그래서 둘 다 안 된다 —
#:
#:   * **창고 조회** — 그 시드에만 맞는다. 시드 4개 모의에서 미달 집합이
#:     `0 / 4 / 3 / 0` 개로 바뀌고 같은 셀이 **5,100배** 흔들렸다.
#:   * **사전 모의** — 순환이다. 모의가 실제와 같은 값을 받으려면 전 셀의
#:     전 세션을 같은 순서로 뽑아야 하고(= 전체 재실행), 게다가
#:     `_bind_scenario_targets` 가 같은 `rng` 를 소비하므로 **선택을 바꾸면
#:     그 모의가 무효가 된다.**
#:
#: 반면 **`_weight(enb_id, cellnum)` 는 sha256 이라 생성 전에 계산되고
#: 시드·실행과 무관하다.** 그리고 보장해야 하는 것은 `패킷/세션` 이 아니라
#: **세션 수**이고, 그쪽은 weight 가 결정론적으로 정한다
#: (`corr(weight, 세션/분) = 0.987` · 세션합 ≈ 132 × weight — 실측 선형).
#:
#: ## 왜 1.56 인가
#:
#: 세션 **110 이상에서 30분 창 미달 확률 0.0%**(시도 2,000회)이고, 하한
#: 1.56 에서 **풀 766개**(필요 40의 19배) · **미달 0/766** · 1분 창
#: 97.9% 다. 실측 미달 4개의 weight 는 `0.26 · 0.30 · 0.31 · 0.86` 으로
#: 전부 이 아래다.
#:
#: **`1.20` 은 쓰지 않는다** — 미달 0.1% 라 40셀을 뽑으면 **4% 확률로
#: 미달이 끼고** 테스트가 간헐 실패한다. 간헐 실패는 "가끔 빨간 것"이 되어
#: 결국 아무도 보지 않는다.
WEIGHT_FLOOR = 1.56


def scenario_pool(cells: list[Cell]) -> list[Cell]:
    """셀 축 시나리오가 **대상으로 삼을 수 있는** 셀. 순서를 바꾸지 않는다.

    `_weight` 를 그대로 부른다 — 하한을 여기서 다시 계산하면 가중 산식의
    사본이 생기고, 한쪽만 고쳐질 때 "고른 셀의 분모가 작다"가 조용히
    돌아온다. 순서를 유지하는 이유는 호출부의 교체분이 목록 순서에
    의존하기 때문이다(`scenarios._cells_in_one_sgg`).
    """
    return [c for c in cells if _weight(c.enb_id, c.cell_id) >= WEIGHT_FLOOR]


def load_drawable_dongs(path: Path) -> set[str]:
    """graphio 의 행정코드 crosswalk 에서 **폴리곤이 있는 동 코드** 집합을 읽는다.

    반환 원소는 `CM_CELL_REP_RU_LOC` 의 `CITY_ID-GU_ID-DONG_ID` 를 이은 꼴
    (`"11-11110-11110003"`)이다 — graphio `metrics/kpi.py:cell_geo_exprs()` 의
    `adm_emd_cd` 와 같은 형식이라 그대로 비교된다.

    **왜 필요한가.** 번들 경계 geojson 은 **행정동**(3,504) 이고 pemdb1 은
    **법정동**(8,079) 이다. `종로1·2·3·4가동` 같은 통합 행정동은 법정동 목록에
    대응 행이 **원리상 없다** — 이름이 우연히 같은 2,868개만 crosswalk 가
    맞췄다. 그래서 셀을 아무렇게나 고르면 읍면동 지도의 절반이 회색으로 남고,
    운영자는 그것을 "그 지역 문제 없음"으로 읽는다(불변규칙 12).

    해법은 경계 데이터를 새로 구하는 것이 아니라 **그릴 수 있는 동에서 셀을
    고르는 것**이다 — 마스터에 44만 셀이 있고 그중 22만이 폴리곤 있는 동에
    속한다(실측). PoC 에서 셀 선택은 우리 재량이다.

    **파일이 없으면 멈춘다.** 없는 집합을 추측으로 만들면 지도가 또 어긋나고,
    그때는 어디서 어긋났는지 알 방법이 없다.
    """
    if not path.exists():
        raise RuntimeError(
            f"행정코드 crosswalk 가 없다: {path}\n"
            "  graphio 쪽에서 먼저 만들어라 — python -m graphio geo-xw"
        )
    with path.open(encoding="utf-8") as fh:
        xw = json.load(fh)
    emd = ((xw.get("map") or {}).get("emd") or {})
    if not emd:
        raise RuntimeError(f"crosswalk 에 map.emd 가 비어 있다: {path}")
    # 키는 geojson 코드, **값이 pemdb1 코드**다. 뒤집어 쓰면 전량 무매칭이 된다.
    return set(emd.values())


def _filter_drawable(uniq: dict, drawable: set[str] | None) -> dict:
    """폴리곤 있는 동의 셀만 남긴다. 좌표 없는 셀은 **그대로 둔다**.

    `CITY_ID IS NULL` 인 셀은 애초에 동에 닿지 않으므로 읍면동 커버리지의
    분모가 아니고, 빼면 `H-07`(미매핑 감시)과 UNMAPPED 패널이 한 번도
    검증되지 않는다(불변규칙 12). "시뮬레이션이 그 셀을 안 쓴다"와 "미매핑
    셀이 없다"는 다른 사실이다.
    """
    if not drawable:
        return uniq
    out = {}
    for key, r in uniq.items():
        city, gu, dong = r[5], r[6], r[7]
        if city is None:                       # UNMAPPED — 판정 대상이 아니다
            out[key] = r
        elif f"{city}-{gu}-{dong}" in drawable:
            out[key] = r
    return out


def _scope_sql(scope: "Scope | None") -> str:
    """`scope` 의 구·동을 SQL 조건으로. 둘 다 비면 빈 문자열.

    **합집합이다** — "이 구 또는 이 동". 교집합으로 두면 동이 구 안에 있으니
    늘 동만 남아 `gu` 가 무의미해진다.
    """
    if scope is None or (not scope.gu and not scope.dong):
        return ""
    # **노선이 함께 있으면 질의로 좁히지 않는다.** 합집합이어야 하는데
    # 질의가 먼저 좁히면 노선 셀이 그 구 밖에서 잘려 **교집합**이 된다 —
    # 실측에서 "노선 + 신주쿠구"가 10셀이었다(노선 88 · 구 1,114 인데).
    # 그때는 전량을 끌어와 파이썬에서 합친다.
    if scope.route:
        return ""
    parts = []
    if scope.gu:
        ids = ",".join(str(int(x)) for x in scope.gu)
        parts.append(f"r.GU_ID IN ({ids})")
    if scope.dong:
        ids = ",".join(str(int(x)) for x in scope.dong)
        parts.append(f"r.DONG_ID IN ({ids})")
    return " AND (" + " OR ".join(parts) + ")"


def _scope_route(cells: list[Cell], scope: "Scope") -> list[Cell]:
    """노선이 쓰는 셀(+ 반경)만 남긴다. 노선이 없으면 그대로.

    **노선 파일을 읽는다** — 그 파일이 셀 키의 목록이고, 같은 규칙을 여기서
    다시 만들면 두 벌이 된다(한쪽만 고쳐지면 "정의한 구간에 트래픽이 없다"가
    되는데 원인이 안 보인다).

    **모르는 노선 id 는 멈춘다.** 조용히 전량으로 넘어가면 범위를 좁혔다고
    믿는 채로 전 도쿄에 호가 흩어진다 — 그러면 셀당 표본이 0.12호/분이고
    탐지가 서지 않는다(불변규칙 5).
    """
    import json

    want = str(scope.route)
    path = Path(scope.lines_dir)
    found = None
    for f in sorted(path.glob("*.json")) if path.exists() else ():
        for spec in json.loads(f.read_text(encoding="utf-8")):
            if str(spec.get("id")) == want:
                found = spec
                break
        if found:
            break
    if found is None:
        have = sorted(str(spec.get("id"))
                      for f in (sorted(path.glob("*.json"))
                                if path.exists() else ())
                      for spec in json.loads(f.read_text(encoding="utf-8")))
        raise RuntimeError(
            f"scope.route 의 모르는 노선 {want!r} — {path} 에서 못 찾는다"
            f" (아는 것: {have})")

    keys = set(found["cells"])
    on = [c for c in cells if c.cell_key in keys]
    if not scope.route_radius_m:
        return on
    # 반경 — 노선 셀에서 그만큼 안의 셀을 더한다. 노선 셀만 쓰면 **이동
    # 가입자밖에 없어** 역 주변 체류가 생기지 않는다
    import math

    pts = [(c.latitude, c.longitude) for c in on if c.latitude]
    r = float(scope.route_radius_m)
    out, seen = list(on), {c.cell_key for c in on}
    for c in cells:
        if c.cell_key in seen or not c.latitude:
            continue
        k = math.cos(math.radians(c.latitude)) or 1.0
        if any(math.hypot((c.latitude - p[0]) * 111_320.0,
                          (c.longitude - p[1]) * 111_320.0 * k) <= r
               for p in pts):
            out.append(c)
            seen.add(c.cell_key)
    return out


def _pick_enbs(uniq: dict, enb_limit: int | None) -> set[str] | None:
    """생성 대상 eNB 를 결정론적으로 고른다.

    좌표가 있는 eNB 를 셀 수 많은 순으로 채우고, 마지막 5% 는 **좌표 없는
    eNB** 로 남긴다 — 미매핑 셀이 0이면 `H-07`(미매핑 감시)과 UNMAPPED 패널이
    한 번도 검증되지 않는다(불변규칙 12).

    `topo` 대역(`topo.NEW_BAND`)은 **한도와 무관하게 전부 포함한다** — 아래
    include 절의 주석에 근거가 있다.

    **다른 로케일 전용 eNB 는 여기까지 오지 않는다** — `load_cells` 가
    `uniq` 를 만들 때 이미 뺀다(그쪽 주석). 한도가 0 이면 이 함수가
    `None` 을 돌려주므로 여기서 거르면 전량 모드를 놓친다.
    """
    if not enb_limit or enb_limit <= 0:
        return None
    cnt: dict[str, int] = {}
    geo: dict[str, bool] = {}
    for (enb, _cn), r in uniq.items():
        cnt[enb] = cnt.get(enb, 0) + 1
        geo[enb] = geo.get(enb, False) or (r[5] is not None)

    # **`topo` 대역은 한도 밖에서 항상 포함한다** (2026-10-26).
    #
    # `enb_limit` 은 **규모 한도**이고 커버리지는 다른 축이다. 두 목적을 한
    # 숫자에 섞으면 규모를 조절할 때마다 커버리지가 따라 움직인다. 실측:
    # `topo seed-enb` 가 놓는 3셀 eNB 는 셀 수 내림차순에서 **22,557등**이고,
    # 한도로 끌어올리려면 **23,586** 이 필요하다 — 그것은 한도가 아니라
    # **해제**다(후보 mapped eNB 가 22,722개다). 그 사이의 어떤 값도
    # "시군구마다 장비 하나"를 주지 못하고 기존 eNB 의 분당 호 수만 깎는다
    # (330.6 → 61.5 건/분, 한도 333 실측).
    #
    # **정렬 목록에서 아예 빼고 나중에 합친다.** 대역 eNB 를 `mapped` 에
    # 남겨 두면 그것이 한도 칸을 먹어 기존 선택 집합이 바뀐다 —
    # `ground_truth.json` 의 정답 셀 키가 어긋나고, 그 어긋남은 에러가
    # 아니라 채점 점수 하락으로만 보인다.
    band = {e for e in cnt if _in_topo_band(e)}
    mapped = sorted((e for e in cnt if geo[e] and e not in band),
                    key=lambda e: (-cnt[e], e))
    unmapped = sorted((e for e in cnt if not geo[e] and e not in band),
                      key=lambda e: (-cnt[e], e))
    n_un = min(len(unmapped), max(1, enb_limit // 20))
    out = set(unmapped[:n_un])
    out.update(mapped[: max(0, enb_limit - len(out))])
    return out | band


def _load_gu_names(conn, locale: str) -> dict[str, tuple[str, str]]:
    """`CM_GU*.GU_ID` → (CITY_NAME, GU_NAME). 못 읽으면 경고하고 빈 표 — 지명은 진원역 이름으로 돌아간다."""
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT GU_ID, CITY_NAME, GU_NAME FROM {table_name('gu', locale)}")
            return {str(g): (str(c or ""), str(n or "")) for g, c, n in cur.fetchall() if n}
    except Exception as e:  # noqa: BLE001 — 지명은 보조 정보다. 생성을 멈추지 않는다
        print(f"  ! 시군구 이름 표를 못 읽었다 — 좌표 지정 지진은 진원역 이름을 쓴다({e})", flush=True)
        return {}


#: 기동 구 검사(`geo_drift`)의 동작 — `pemdb1.geo_drift_check` 설정 값
GEO_DRIFT_MODES = ("stop", "warn")


def geo_drift(conn, locale: str, sample: int = 5) -> dict | None:
    """셀 마스터의 구·시도와 `CM_CELL_GEO_MAP` ADM2·ADM1 이 다른 셀 수 — **세기만 한다** (2026-11-17).

    **왜 생성기가 보나.** 생성 범위 `scope.gu` 는 셀 마스터의 `GU_ID` 로 셀을 고른다(`load_cells` 맨 끝).
    일본 전환 때 마스터는 한국 체계·옛 구를 그대로 두고 좌표만 실제 위치로 옮겼다. 그래서 「12구」 설정을
    지켰는데도 실제로는 12구 밖 9개 구(江東·世田谷·足立 …)의 셀 약 560개가 생성되고 있었다. 11-17 12:06 에
    마스터를 맞추자(`tools/master_gu_align.py`) 섞여 있던 eNB 약 245개가 생성에서 빠지며 가짜 무호가 났다
    — 사후에 맞추면 그 부작용이 남는다. **기준이 틀린 채로 생성을 시작하지 않는다**가 이 검사의 목적이다.

    **짝짓기 규칙은 graphio `geo_coverage.master_drift` 와 같아야 한다** — 두 저장소가 서로 다른 답을 내면
    한쪽은 0 인데 다른 쪽은 어긋났다고 말한다. 규칙:

    * 셀 키: 마스터 `(ENB_ID, SECTOR)` = 셀 귀속 `(ENB_ID, CELLNUM)` · `AREA_LEVEL = 'ADM2'`
    * 견주는 값: **이름 쌍** `(CM_CITY*.CITY_NAME, CM_GU*.GU_NAME)` 대
      `(ADM2 의 부모 ADM1 AREA_NAME, ADM2 AREA_NAME)` (`CM_GEO_UNIT`). 다르면 어긋남이다.
    * 코드로 견주지 않는다 — 체계가 다르다(마스터 東京 `11` · e-Stat 東京 `13`, e-Stat `11` 은 埼玉県).
      구 이름만 보지도 않는다 — `中央区` 는 도쿄·치바·사가미하라에 다 있다.
    * 셀 귀속에 ADM2 가 없는 셀은 `no_map` 으로 따로 센다(어긋남도 일치도 아니다 — 모름은 0 이 아니다).

    ``None`` 은 **검사를 못 했다**는 뜻이다 — 표가 없거나 셀 귀속 ADM2 가 한 행도 없다. 0 과 다르다.
    """
    loc, city, gu = table_name("cell", locale), table_name("city", locale), table_name("gu", locale)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM CM_CELL_GEO_MAP WHERE AREA_LEVEL = 'ADM2'")
            if not int(cur.fetchone()[0] or 0):
                return None
            cur.execute(
                f"SELECT c.CITY_NAME, g.GU_NAME, p.AREA_NAME, u.AREA_NAME, m.AREA_CD, COUNT(*) "
                f"FROM `{loc}` l "
                f"LEFT JOIN `{city}` c ON c.CITY_ID = l.CITY_ID "
                f"LEFT JOIN `{gu}` g ON g.CITY_ID = l.CITY_ID AND g.GU_ID = l.GU_ID "
                f"LEFT JOIN CM_CELL_GEO_MAP m ON m.ENB_ID = l.ENB_ID AND m.CELLNUM = l.SECTOR "
                f"AND m.AREA_LEVEL = 'ADM2' "
                f"LEFT JOIN CM_GEO_UNIT u ON u.AREA_LEVEL = 'ADM2' AND u.AREA_CD = m.AREA_CD "
                f"LEFT JOIN CM_GEO_UNIT p ON p.AREA_LEVEL = 'ADM1' AND p.AREA_CD = u.PARENT_CD "
                f"GROUP BY c.CITY_NAME, g.GU_NAME, p.AREA_NAME, u.AREA_NAME, m.AREA_CD")
            rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001 — 표가 없는 구성(셀 귀속을 아직 안 구운 창고)이다
        print(f"  ! 구 검사 못 함 — {e}", flush=True)
        return None
    cells = no_map = differs = 0
    pairs: collections.Counter = collections.Counter()
    for c_nm, g_nm, p_nm, u_nm, cd, n in rows:
        n = int(n)
        cells += n
        if cd is None:
            no_map += n
        elif (c_nm, g_nm) != (p_nm, u_nm):
            differs += n
            pairs[(f"{c_nm or '?'} {g_nm or '?'}", f"{p_nm or '?'} {u_nm or '?'}")] += n
    return {"cells": cells, "differs": differs, "no_map": no_map,
            "top": [{"master": a, "geo_map": b, "cells": n} for (a, b), n in pairs.most_common(sample)]}


def check_geo_drift(conn, locale: str, mode: str = "stop") -> dict | None:
    """기동 구 검사 — 어긋나면 ``stop`` 은 생성을 시작하지 않고 멈추고, ``warn`` 은 알리고 진행한다.

    검사를 못 하면(``None``) 두 모드 모두 **경고만** 하고 진행한다 — 셀 귀속이 없는 창고에서 생성기가 아예
    못 뜨면 안 되고, 그렇다고 「어긋남 0」으로 적지도 않는다.
    """
    if mode not in GEO_DRIFT_MODES:
        raise RuntimeError(f"pemdb1.geo_drift_check 는 {GEO_DRIFT_MODES} 중 하나다 (받은 값 {mode!r})")
    r = geo_drift(conn, locale)
    if r is None:
        print("  ! 구 검사 — CM_CELL_GEO_MAP ADM2 가 없어 셀 마스터 구를 확인하지 못했다(모름 · 진행)",
              flush=True)
        return None
    if not r["differs"] and not r["no_map"]:
        print(f"  ✓ 구 검사 — 셀 {r['cells']:,} 모두 셀 마스터 구 = 셀 귀속 ADM2", flush=True)
        return r
    lines = [f"구 검사 — 셀 {r['cells']:,} 중 셀 마스터 구 ≠ 셀 귀속 ADM2 {r['differs']:,} · "
             f"셀 귀속 ADM2 없음 {r['no_map']:,}"]
    lines += [f"    {x['master']} → {x['geo_map']}  {x['cells']:,}" for x in r["top"]]
    lines.append("  생성 범위(scope.gu)가 틀린 구로 셀을 고른다. 고치기: "
                 "python3 tools/master_gu_align.py --dry-run → --apply --backup")
    if mode == "stop" and r["differs"]:
        lines.append("  멈춘다 — 경고만 하려면 pemdb1.geo_drift_check: warn")
        raise RuntimeError("\n".join(lines))
    print("  ! " + "\n".join(lines), flush=True)
    return r


def load_cells(conn, enb_limit: int | None = None,
               drawable: set[str] | None = None,
               ensure_coords: bool = False,
               plmn: Plmn | None = None,
               locale: str = "kr",
               tac_only: bool = False,
               sectors_per_enb: int | None = None,
               scope: "Scope | None" = None) -> list[Cell]:
    """`CL_CELL_MAP` + `CM_CELL_REP_RU_LOC` → `Cell` 목록.

    조인 키는 실측으로 확인된 것을 쓴다. `CM_CELL_REP_RU_LOC.ENB_ID` 는
    **반출 JSON 단계에서 이미 평문**이고 암호문은 `ENB_ID_ENC` 로 따로 남아
    있다(2026-10-13 반출본 통일). `SECTOR` 는 이름과 달리 `CELLNUM` 값이다.

    `XDR_LTE_CALL_KPI.FIRST_ENB_ID` 도 평문 숫자다 — 근거는 생성 데이터가
    아니라 프로브 규격서다(`docs/xdr_spec/XDR_Specification_통합.xlsx`,
    `LTE-Call-KPI` 22행: `First_eNB_ID · uint · NUMBER · 10`,
    "First ECGI에서 eNB ID 파싱"). 그래서 셀 키를 평문으로 맞춘다.

    좌표가 없는 셀도 **버리지 않는다** — 미매핑 셀을 숨기면 그 셀의 이슈가
    영원히 안 보인다(불변규칙 12). `geo_status='UNMAPPED'` 로 남긴다.
    `CL_CELL_MAP`(로컬 574,404행)에는 있지만 `CM_CELL_REP_RU_LOC`(442,689행)에
    없는 셀이 있고, 그런 셀은 좌표가 없어 지리 롤업에서 빠진다. 노드 축
    시나리오(SGW/MME 전체 셀)는 그 셀을 포함하므로 정답 셀의 약 15% 가
    미매핑이다 — **의도된 것이다**(`_pick_enbs` 가 일부러 남긴다. H-07 감시와
    UNMAPPED 패널이 한 번도 검증되지 않는 것을 막는다). 지리 패턴을 채점하는
    CLUSTER·CORRIDOR 시나리오는 `_cells_in_one_sgg` 가 `MAPPED` 만 고르므로
    영향을 받지 않는다(실측 미매핑 0%).

    `enb_limit` 은 생성 대상 eNB 수를 줄인다. 마스터 전량(eNB 32,121)에 분당
    수천 호를 흘리면 eNB 당 표본이 1건 미만이 되어 **어떤 창에서도 판정이
    서지 않는다**(최소 표본 20, 불변규칙 5). 선택은 결정론적이다 — 틱마다
    대상 eNB 가 바뀌면 시계열이 조각난다.

    `drawable` 은 `load_drawable_dongs()` 가 준 **폴리곤 있는 동 코드** 집합이다.
    주면 그 동의 셀(+좌표 없는 셀)만 후보가 되어 읍면동 지도가 전부 칠해진다.
    `None` 이면 종전대로 전량이 후보다.

    **그 집합은 로케일 전용이다.** `code_crosswalk.json` 은
    `southkorea-maps kostat 2018 → pemdb1 행정표준코드` 이고, 일본 동 코드와는
    **우연히 겹치는 것만** 맞는다 — 도쿄 셀에 그대로 걸었더니 1,192셀 중
    **434개만** 남았다(64% 탈락). 남은 것이 "폴리곤이 있는 동"이라는 보장도
    없다. 그래서 `locale != "kr"` 이면 **적용하지 않는다**(2026-10-27).

    일본 지도의 동 커버리지는 graphio 쪽 geo 데이터의 일이고, 그쪽 crosswalk
    가 생기면 여기에 그 집합을 주면 된다.

    ## 생성기는 **KR 벌을 읽는다** (2026-10-26 로케일 축 도입 뒤)

    `locale` 기본이 `"kr"` 이고 그것이 의도다. 사용자 방침은 *"원본 데이터도
    그냥 쓴다"* 이고, 트래픽 키(`(ENB_ID, CELLNUM)`)는 **나라와 무관**하므로
    창고를 다시 굽지 않는다. 나라가 갈리는 것은 graphio 가 그 키에 붙이는
    **지역·좌표 쪽**이다(`store/tables.py` 의 테이블 상수).

    이름을 `topo.table_name` 으로 받는 이유는 **접미사가 한 곳에서만
    결정되게** 하려는 것이다 — 여기 문자열로 적어 두면 로케일 축이 두 벌이
    되고, 한쪽만 고쳐질 때 생성기와 화면이 다른 벌을 본다(에러 없음).
    """
    cellmap_tbl = table_name("cellmap", "kr")   # 로케일 축이 없다 — 한 벌
    cell_tbl = table_name("cell", locale)
    if drawable is not None and locale != "kr":
        # **KR crosswalk 를 JP 셀에 걸지 않는다** — 머리말의 실측
        drawable = None
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.ENB_ID, c.CELLNUM, c.C_UID, c.MME_GRP_ID, c.EMS_ID, "
            "       r.CITY_ID, r.GU_ID, r.DONG_ID, r.LATITUDE, r.LONGITUDE, "
            "       r.TAC, r.SGW_ID, r.MME_ID, r.PGW_ID "
            f"FROM `{cellmap_tbl}` AS c "
            # **`tac_only` 면 INNER JOIN 이다.** LEFT 로 두고 뒤에서 걸러도
            # 되지만, 질의가 걸러 주는 쪽이 기동이 빠르다
            + (f"JOIN `{cell_tbl}` AS r "
               "       ON r.ENB_ID = c.ENB_ID AND r.SECTOR = c.CELLNUM "
               "      AND r.TAC IS NOT NULL "
               if tac_only else
               f"LEFT JOIN `{cell_tbl}` AS r "
               "       ON r.ENB_ID = c.ENB_ID AND r.SECTOR = c.CELLNUM ")
            + "WHERE c.ENB_ID IS NOT NULL AND c.CELLNUM IS NOT NULL"
            # **구·동은 질의가 거른다.** 파이썬에서 거르면 23,039행을 다
            # 끌어와 버리고, 좁은 범위일수록 낭비가 크다. 노선은 좌표가
            # 필요해 아래에서 거른다
            + _scope_sql(scope)
        )
        rows = cur.fetchall()
        # MME/PGW 풀 — 노드 축(EV-*, 토폴로지 화면)이 실제 장비 ID 를 보게 한다
        cur.execute("SELECT MME_ID, MME_GRP_ID FROM CL_MME WHERE OPR_STATUS='ACT'")
        mmes = cur.fetchall()
        cur.execute("SELECT PGW_ID FROM CL_PGW WHERE OPR_STATUS='ACT'")
        pgws = [r[0] for r in cur.fetchall()]

    by_grp: dict[str, list[str]] = {}
    for mid, grp in mmes:
        by_grp.setdefault(str(grp), []).append(str(mid))
    all_mme = [str(m) for m, _ in mmes] or ["0001"]
    pgws = pgws or ["0037"]

    # (ENB_ID, CELLNUM) 중복 행이 마스터에 있다 — 셀 단위로 접는다
    uniq: dict[tuple[str, int], tuple] = {}
    for r in rows:
        if r[0] is None or r[1] is None:
            continue
        uniq.setdefault((str(r[0]), int(r[1])), r)

    # **섹터 상한** — 시뮬레이션 규모 문제다(2026-10-27).
    #
    # 도쿄 JP 벌은 eNB 당 섹터가 **중앙 26개**다(다중 밴드 도심). 그대로 쓰면
    # 200 eNB 가 5,012셀이고 분당 2,000호에서 셀당 **0.4호**다 — 최소 표본
    # 20(불변규칙 5)을 30분 창에서도 못 채워 **셀 축 판정이 아예 서지 않는다.**
    # 6개면 ≈1,200셀 · 셀당 1.67호/분 · 15분 창에 25호로 찬다.
    #
    # **TA 는 상한과 무관하다** — TAC 는 eNB 속성이고 그 eNB 의 전 섹터가 같은
    # TA 다. 상한은 "그중 몇 개를 시뮬레이션에 쓰나"일 뿐이다.
    #
    # 번호가 작은 쪽을 남긴다 — 어느 섹터를 쓰는지가 실행마다 바뀌면 시계열이
    # 조각난다.
    if sectors_per_enb and sectors_per_enb > 0:
        per: dict[str, list[int]] = {}
        for enb, cellnum in uniq:
            per.setdefault(enb, []).append(cellnum)
        keep_sec = {(e, c) for e, cs in per.items()
                    for c in sorted(cs)[:sectors_per_enb]}
        uniq = {k: v for k, v in uniq.items() if k in keep_sec}

    # **다른 로케일 전용 장비를 이 로케일의 후보에서 뺀다** (2026-10-26).
    #
    # `CL_CELL_MAP` 은 로케일 축이 없는 **공유 테이블**이다. 그래서 JP 추가
    # 구역에 놓은 장비가 거기 들어 있고, 그냥 두면 KR 생성이 그것을 후보로
    # 본다 — KR 셀 벌에 좌표 행이 없으니 **미매핑 셀**이 되어 `H-07` ·
    # UNMAPPED 패널에 상시로 뜬다(불변규칙 12 가 숨기지 못하게 막아 둔 자리).
    #
    # **대역 숫자가 아니라 실제로 넣은 ID 목록으로 뺀다**(`topo.ADDED_FILE`
    # 원장). 숫자를 코드에 박으면 "그 대역이 비어 있다"는 가정이 남는데,
    # 원장은 넣을 때 세 테이블을 실측해 확인한 결과다. 같은 파일이
    # **되돌림 수단**이기도 하다 — `topo.seed_enb_jp` 머리말.
    #
    # **`enb_limit` 보다 앞에서 걸러야 한다.** 한도가 0(전량)이면
    # `_pick_enbs` 가 `None` 을 돌려주고 선택 단계가 없다 — 거기에만 두면
    # 전량 모드에서 조용히 섞인다.
    skip = topo.locale_only_enbs() if locale == "kr" else set()
    if skip:
        before = len(uniq)
        uniq = {k: v for k, v in uniq.items() if k[0] not in skip}
        if before != len(uniq):
            print(f"  · 다른 로케일 전용 eNB 제외 — 셀 {before - len(uniq):,} "
                  f"(원장 {len(skip)}대 · topo.ADDED_FILE)")

    # 폴리곤 있는 동으로 좁힌 **뒤에** eNB 를 고른다. 순서를 바꾸면 고른 eNB 의
    # 셀이 대부분 탈락해 생성 규모가 무너진다.
    uniq = _filter_drawable(uniq, drawable)
    keep = _pick_enbs(uniq, enb_limit)

    # **좌표 결손을 생성기가 채운다** (2026-10-26 · `ensure_coords`).
    #
    # 전에는 `topo fill-coords` 라는 **수동 커맨드**였다. 사람이 기억해서
    # 쳐야 했고 현장에 반출하면 아무도 치지 않는다 — 그러면 그 셀의 집계는
    # 영구히 미매핑이고 지도에 안 나온다. 지금은 셀 목록을 만드는 자리에서
    # 매번 확인한다.
    #
    # **읽기 함수가 쓰기를 하는 모양이므로 플래그로 명시한다.** 기본은
    # `False` 다 — `cmd_capacity` docstring 이 *"셀 마스터는 DB 에서
    # 읽는다. 읽기뿐이다"* 를 보증하고, UI(`ui._cells`)와
    # `topo.pick_report` 도 조회 경로다. 켜는 것은 `cmd_run`·`cmd_pemfill`
    # 둘뿐이다.
    #
    # **메모리 부여가 아니라 DB INSERT 인 이유**와 **의도된 미매핑 108셀을
    # 건드리지 않는 이유**는 `topo.ensure_sector_coords` ·
    # `topo.coord_gaps` 머리말에 있다.
    if ensure_coords:
        gaps = topo.coord_gaps(uniq, keep)
        if gaps:
            made = topo.ensure_sector_coords(conn, gaps, locale=locale)["rows"]
            # **이 틱의 셀 목록에 바로 반영한다.** 갱신하지 않으면 지금
            # 만든 좌표가 다음 틱부터만 쓰이고, 그 한 분의 집계는 미매핑으로
            # 남는다 — 에러가 아니라 지도에 한 칸이 비는 모양이다.
            for key, (city, gu, dong, lat, lon) in made.items():
                r = uniq.get(key)
                if r is not None:
                    # **길이를 지킨다** — 행이 14-tuple(끝이 TAC·SGW_ID·
                    # MME_ID·PGW_ID)이고 아래 언패킹이 그 수를 센다. 줄이면
                    # `ValueError` 로 죽는다
                    uniq[key] = r[:5] + (city, gu, dong, lat, lon) + r[10:14]
    cells: list[Cell] = []
    #: 마스터가 지정한 `(SGW_ID, MME_ID, PGW_ID)` — 셀과 **같은 순서**로 쌓는다.
    #: `Cell` 에 자리를 만들지 않는 이유: 그 값은 "마스터가 뭐라 했나"이고
    #: 최종 배정(`Cell.sgw_id`)과 뜻이 다르다. 섞으면 어느 쪽이 적용됐는지
    #: 알 수 없다.
    equip: list[tuple[str | None, str | None, str | None]] = []
    for (enb, cellnum), (_e, _c, c_uid, grp, ems,
                         city, gu, dong, lat, lon,
                         tac_raw, sgw_raw, mme_raw, pgw_raw) in sorted(uniq.items()):
        # **`NULL` 은 0 이 된다 — "TA 모름"이다.** `int(None)` 이 터지지 않게
        # 걸러 두는 것이 아니라, 아래 장비 유도가 `if tac` 로 갈리기 때문이다
        tac = int(tac_raw) if tac_raw not in (None, "", 0, "0") else 0
        if keep is not None and enb not in keep:
            continue
        # 같은 eNB 의 셀은 같은 Core 노드를 타야 한다 — 노드 축 집계가 성립하려면
        # 셀마다 노드가 흔들려서는 안 된다. eNB 해시로 고정한다.
        h = int(hashlib.sha256(enb.encode()).hexdigest()[:12], 16)
        pool = by_grp.get(str(grp)) or all_mme
        # **장비를 TAC 에서 유도한다**(2026-10-27). 전에는 eNB 해시였고
        # (`h % len(pool)`) 그래서 **인접 eNB 가 무관한 MME·SGW 를 받았다** —
        # 실측으로 경로 구간 73개 중 55개가 MME 재배치로 나왔고, 전환 종류를
        # 마스터에서 읽을 수 없어 `handover.kind_of` 가 쌍 해시를 쓰게 됐다.
        #
        # 실제 망은 **MME pool 이 TA 목록을 맡는다.** 그래서 TA 몇 개를 한
        # MME 가 보도록 묶는다 — `1` 로 두면 TA 경계마다 MME 가 바뀌어 전환이
        # 거의 다 `S1_MME` 가 된다. SGW·PGW 는 더 큰 단위다.
        #
        # **TAI List 가 기준이다**(`_TA_PER_*` 머리말). 목록이 없으면(좌표
        # 없음) 옛 경로인 eNB 해시로 떨어진다 — 위치를 모르는 셀의 장비
        # 배정을 지어낼 수 없다.
        #
        # `ta_list` 는 이 루프보다 **뒤에** 채워진다(`build_ta_lists` 가 셀을
        # 다 만든 뒤 돈다). 그래서 여기서는 쓸 수 없고, 아래에서 다시 배정한다.
        key = h
        mme = pool[key % len(pool)]
        pgw = pgws[h % len(pgws)]
        # 상용은 SPGW 합본 — 같은 풀을 쓴다
        sgw = pgws[(h // 7) % len(pgws)]
        ims = pgws[(h // 13) % len(pgws)]
        mapped = city is not None
        equip.append((str(sgw_raw) if sgw_raw else None,
                      str(mme_raw) if mme_raw else None,
                      str(pgw_raw) if pgw_raw else None))
        cells.append(Cell(
            cell_key=f"{enb}-{cellnum}",
            enb_id=enb,
            cell_id=cellnum,
            enb_seq=h % 1_000_000,
            c_uid=str(c_uid or ""),
            # **마스터가 들고 온 TA 다**(`CM_CELL_REP_RU_LOC*.TAC`).
            # 값은 **OpenCellID 도쿄 실데이터**다 —
            # `graphio-probe-rca/tools/load_opencellid_tokyo.py` 가 적재한다.
            # 합성 TA 를 만들던 코드는 걷어냈다(2026-10-27): 실제 TAC 가
            # 있으면 지어낼 이유가 없다.
            #
            # `0` 은 **"TA 모름"** 이다 — 컬럼이 비었거나 좌표가 없는 셀이다.
            # 그 셀에서는 TA 경계가 없는 것으로 읽혀 TAU 가 나지 않는다 —
            # 위치를 모르면 경계도 모르는 것이 맞다(불변규칙 12·17).
            tac=tac,
            # 전 셀이 같은 홈 PLMN 이다 — `CL_CELL_MAP` 에 그 컬럼이 없다.
            # 리터럴이 아니라 설정에서 온다(`plmn.Plmn` 머리말): 셀 PLMN 과
            # 가입자 IMSI 접두가 어긋나면 **전 가입자가 외국 가입자**가 된다.
            plmn=(plmn or Plmn()).home,
            vlan_id="",
            latitude=_dms(lat),
            longitude=_dms(lon),
            # 행정 코드는 상용 ID 를 그대로 쓴다. 이름은 CM_CITY/GU/DONG 의
            # 한글이 JSON 추출 단계에서 깨져 있어(??) 지어내지 않고 비워 둔다.
            adm_sido_cd=str(city or ""), adm_sido_nm="",
            adm_sgg_cd=str(gu or ""), adm_sgg_nm="",
            adm_emd_cd=str(dong or ""), adm_emd_nm="",
            geo_status="MAPPED" if mapped else "UNMAPPED",
            rat="EUTRAN",
            mme_id=mme, sgw_id=sgw, pgw_id=pgw, ims_pgw_id=ims,
            traffic_weight=_weight(enb, cellnum),
            display_name=f"eNB{enb}-{cellnum}",
        ))
    # ── TA 묶기 — **마스터에 TAC 가 없다** ──────────────────────────────
    #
    # 좌표가 없는 셀(`UNMAPPED`)은 묶을 수 없어 `tac=0` 으로 남는다. 그것도
    # 사실이다 — 위치를 모르는 셀의 TA 를 지어내지 않는다(불변규칙 12·17).
    # 그 셀에서는 TAU 판정이 서지 않고, `advance_routes` 가 `tac` 비교로
    # 결정하므로 **같은 0 끼리는 TA 경계가 없는 것으로 읽힌다** — 좌표를
    # 모르면 경계도 모르는 것이 맞다.
    # ── TAI List — **TA 가 바뀐다고 TAU 가 나는 것이 아니다** ──────────
    #
    # MME 가 UE 에게 TA **목록**을 주고 목록 밖으로 나갈 때만 TAU 가 난다.
    # 그 층이 없으면 도심에서 TAU 가 폭증한다 — 실측으로 신주쿠 2km 안에
    # TAC 가 49개이고 이웃 셀 쌍의 77% 가 TA 경계를 넘는다
    # (`handover.build_ta_lists` 머리말).
    #
    # **TA 는 마스터가 들고 온다**(`CM_CELL_REP_RU_LOC*.TAC`). 목록은 거기서
    # 지리로 유도한다 — 실제 TAC 번호가 지리를 느슨하게만 반영해 산술로는
    # 묶이지 않는다.
    n_list = HO.build_ta_lists([c for c in cells if c.geo_status == "MAPPED"])

    # ── 장비를 **TAI List 에서** 유도한다 ──────────────────────────────
    #
    # 셀을 만들 때는 할 수 없다 — 목록이 그때 아직 없다(위 `build_ta_lists`).
    # 그래서 여기서 다시 배정한다. 목록이 없는 셀(좌표 없음)은 **그대로
    # 둔다** — eNB 해시 배정이 남고, 위치를 모르는 셀의 장비를 지어내지
    # 않는다.
    #
    # 왜 목록 단위인가: 실제 망은 MME pool 이 TA 목록을 맡는다. eNB 해시로
    # 배정하면 **인접 eNB 가 무관한 MME 를 받아** 전환 종류를 마스터에서
    # 읽을 수 없다(`handover.kind_of` · docs/jp §1.6 의 실측).
    if n_list:
        for c in cells:
            if not c.ta_list:
                continue
            c.mme_id = all_mme[(c.ta_list // _TA_PER_MME) % len(all_mme)]
            c.sgw_id = pgws[(c.ta_list // _TA_PER_SGW) % len(pgws)]
            c.pgw_id = pgws[(c.ta_list // _TA_PER_PGW) % len(pgws)]
            c.ims_pgw_id = pgws[((c.ta_list // _TA_PER_PGW) + 1) % len(pgws)]

    # ── 마스터가 장비를 지정했으면 **그것이 이긴다** ────────────────────
    #
    # 위 유도는 마스터가 말하지 않을 때의 대안이다. `SGW_ID`·`MME_ID` 가
    # 채워져 있으면 그건 **지리 계층으로 묶은 결과**이고
    # (`graphio/tools/build_tokyo_core.py`: TAC n개 → SGW · SGW n개 → MME),
    # 산술 유도보다 사실에 가깝다.
    #
    # **양쪽이 같은 규칙을 각자 구현하지 않으려고 컬럼에 적는다** — 묶는
    # 쪽은 graphio, 읽는 쪽은 여기이고 서로 다른 저장소라 코드를 공유할 수
    # 없다. 각자 구현하면 한쪽만 고쳐질 때 에러 없이 대응이 갈린다.
    #
    # **PGW 도 마스터가 정한다**(2026-10-28 `PGW_ID` 컬럼). 전에는 위 산술
    # (`ta_list // _TA_PER_PGW`)뿐이라 범위를 좁히면 목록 번호가 앞쪽에만
    # 생겨 PGW 3702 차례가 오지 않았다. `ims_pgw_id` 는 마스터에 자리가
    # 없어 산술 그대로다.
    for c, (sg, mm, pg) in zip(cells, equip):
        if sg:
            c.sgw_id = sg
        if mm:
            c.mme_id = mm
        if pg:
            c.pgw_id = pg

    # ── 범위 — **맨 마지막이다** ──────────────────────────────────────
    #
    # 좌표가 있어야 반경을 잴 수 있고, 장비·TA 가 붙은 뒤여야 걸러낸 셀이
    # 완성된 모양이다.
    #
    # 노선이 없으면 구·동은 질의가 이미 걸렀다(`_scope_sql`). 노선이 있으면
    # 질의가 손대지 않았으므로 **여기서 합집합을 만든다.**
    if scope is not None and scope.route:
        keep = {c.cell_key for c in _scope_route(cells, scope)}
        if scope.gu:
            want = {str(int(x)) for x in scope.gu}
            keep |= {c.cell_key for c in cells if c.adm_sgg_cd in want}
        if scope.dong:
            want = {str(int(x)) for x in scope.dong}
            keep |= {c.cell_key for c in cells if c.adm_emd_cd in want}
        cells = [c for c in cells if c.cell_key in keep]
    return cells


# --------------------------------------------------------------------------
# 컬럼 매핑 — 위치로 맞춘다
# --------------------------------------------------------------------------


@dataclass
class XdrMapping:
    """C-Plane Parquet 적재 명세. **DB 를 보지 않는다**(2026-10-14).

    구 구현은 `information_schema` 에서 컬럼 순서·폭을 읽었다. 테이블을
    지우면 물어볼 곳이 없어지므로 정본이 `CPLANE_FIELDS` 로 옮겨 왔다 —
    `UplaneSpec` 이 같은 이유로 그렇게 되어 있다.

    이름(`XdrMapping`)과 필드 구성(`columns`·`widths`)은 그대로 둔다.
    `cmd_pemfill` 이 컬럼 수를 로그에 찍고 `PemdbWriter` 가 두 리스트를
    쓰므로, 이름을 바꾸면 전후 대조 때 "무엇이 바뀐 것인지" 가 흐려진다.
    """

    columns: list[str]              # EVENT_TIME 을 포함한 Parquet 컬럼 순서
    widths: list[int | None]        # varchar 최대 길이 (EVENT_TIME 은 None)
    fields: list[str]               # 규격 필드명 (widths 와 같이 EVENT_TIME 자리는 없다)


def xdr_mapping(conn=None, database: str | None = None) -> XdrMapping:
    """C-Plane Parquet 컬럼 순서·폭. **생성기 필드와 1:1 인지 검증한다.**

    인자 두 개는 **서명 호환으로 남긴다.** 호출부(`cmd_pemfill`·`cmd_run`)가
    커넥션을 들고 있고, 거기서 인자를 떼면 "DB 를 안 본다"는 변화가 호출부
    diff 에 묻힌다. 둘 다 쓰이지 않는다.

    위치로 맞추므로 **한 칸만 밀려도 153개 값이 전부 엉뚱한 컬럼에 들어가고
    에러가 나지 않는다.** 그래서 여기서 멈춘다 — 구 구현이 컬럼 수를 검증한
    것과 같은 취지이고, 지금은 **규격 필드명까지** 대조할 수 있다(그 대응이
    `CPLANE_FIELDS` 두 번째 자리에 적혀 있다).
    """
    fields = SERIES_FIELDS[CPLANE_SERIES]
    spec_fields = [f for _, f, _ in CPLANE_FIELDS]
    if len(spec_fields) != len(fields):
        raise RuntimeError(
            f"컬럼 수 불일치 — CPLANE_FIELDS {len(spec_fields)} vs 생성기 "
            f"{len(fields)}. 위치 매핑이 성립하지 않는다"
        )
    # 위치별 규격 필드명 대조. 생성기가 필드를 추가·삭제·재배치하면 여기서
    # 걸린다 — 통과하면 위치 대응이 성립한다는 뜻이다.
    if drift := [(i, a, b) for i, (a, b) in enumerate(zip(spec_fields, fields))
                 if a != b]:
        head = ", ".join(f"[{i}] {a} != {b}" for i, a, b in drift[:5])
        raise RuntimeError(
            f"C-Plane 위치 매핑이 어긋났다 ({len(drift)}자리): {head}. "
            "CPLANE_FIELDS 와 fields.SERIES_FIELDS['lte_call'] 중 "
            "무엇이 맞는지 사람이 판단해야 한다"
        )
    return XdrMapping(
        columns=[CPLANE_SLOT] + [c for c, _, _ in CPLANE_FIELDS],
        widths=[None] + [w for _, _, w in CPLANE_FIELDS],
        fields=list(spec_fields),
    )


@dataclass
class UplaneSpec:
    """계열 하나의 Parquet 적재 명세.

    구 `UplaneMapping` 의 후신이다. **테이블 이름 대신 계열 이름을 들고 있고,
    타입·폭을 `information_schema` 가 아니라 `UPLANE_FIELDS` 에서 받는다** —
    테이블을 지우면 DB 에 물어볼 곳이 없어지기 때문이다(2026-10-14).
    """

    series: str
    columns: list[str]              # UPLANE_SLOT 을 포함한 Parquet 컬럼 순서
    picks: list[int]                # 생성기 값 리스트에서 뽑을 위치 (SLOT 제외)
    kinds: list[str]                # picks 와 같은 길이 — DTYPES 의 키
    widths: list[int | None]        # picks 와 같은 길이 — str 컬럼의 문자 폭


def uplane_specs(series_on: Iterable[str] | None = None) -> dict[str, UplaneSpec]:
    """계열별 Parquet 적재 명세를 만든다.

    **생성기 필드와 이름으로 맞추고, 어긋나면 멈춘다.** 조용히 빠지면 그
    카운터가 영원히 NULL 이고, NULL 은 "모름"으로 읽혀 해당 KPI 가 산출 불가로
    내려간다 — 데이터는 들어오는데 지표만 안 서는 형태라 추적이 어렵다.

    ``series_on`` 은 켜 둔 계열(`PemdbGen.series`)이다. 주지 않으면 셋 다
    만든다. **구 `uplane_mapping` 과 달리 DB 를 보지 않는다** — 전에는 테이블
    존재 여부가 "그 계열이 살아 있는가"의 답이었고, 지금은 생성 설정
    (`pemdb1.rates`)이 그 답이다.
    """
    want = set(series_on) if series_on is not None else set(UPLANE_SERIES)
    out: dict[str, UplaneSpec] = {}
    for series in UPLANE_SERIES:
        if series not in want:
            continue
        spec = UPLANE_FIELDS[series]
        idx = {name: i for i, name in enumerate(SERIES_FIELDS[series])}
        if absent := [f for _, f, _, _ in spec if f not in idx]:
            raise RuntimeError(f"{series} 생성기에 없는 규격 필드: {absent}")
        if bad := [k for _, _, k, _ in spec if k not in raw_parquet.DTYPES]:
            raise RuntimeError(f"{series} UPLANE_FIELDS 의 모르는 타입: {bad}")
        out[series] = UplaneSpec(
            series=series,
            columns=[UPLANE_SLOT] + [c for c, _, _, _ in spec],
            picks=[idx[f] for _, f, _, _ in spec],
            kinds=[k for _, _, k, _ in spec],
            widths=[w for _, _, _, w in spec],
        )
    return out


# --------------------------------------------------------------------------
# 생성 — 기존 Generator 를 상용 분포로 덮어쓴다
# --------------------------------------------------------------------------


#: 계열별 **페이로드 바이트** 필드. 제어 화면 툴팁이 "그 분에 얼마나 흘렸나"를
#: 보여주는 데 쓴다.
#:
#: `PayloadSize` 만 센다 — `DataSize` 는 헤더를 포함하고 `RetransDataSize` 는
#: 재전송이라 **같은 바이트를 두 번 세게 된다.** 사용자가 보는 "사용량"은
#: 실제로 흘러간 페이로드다.
#:
#: **`Delta` 다. `Total` 이 아니다**(2026-10-14, 세션 모델). 세션이 분을 넘기면
#: `Total` 은 누적이라 Start·Interim·End 를 모두 더하면 같은 바이트를 여러 번
#: 센다 — 5분 세션 하나가 3배로 보고된다. 화면이 묻는 것은 "그 분에 얼마나
#: 흘렸나"이고 그게 정확히 `Delta` 다.
_BYTE_FIELDS = ("Traffic_Delta_Uplink_PayloadSize",
                "Traffic_Delta_Dnlink_PayloadSize")

#: 필드 인덱스 캐시. 분당 5만 행을 도는 자리라 매번 `.index()` 를 부르면
#: 그것만으로 틱이 눈에 띄게 느려진다.
_BYTE_IDX: dict[str, tuple[int, ...]] = {}


def series_stat(lte_rows: list, uplane_rows: dict[str, list], extra_n: int | None = None,
                k: int = 1, written: dict[str, int] | None = None, hold: bool = False) -> dict:
    """계열별 ``{n, bytes}`` — `CM_DATAGEN_HISTORY.SERIES_STAT` 에 들어간다.

    C-Plane(`lte_call`)은 건수만 센다. 시그널링 기록이라 페이로드 바이트가
    없다 — 0 으로 적지 않고 **키 자체를 두지 않는다**(불변규칙 17: 모름을
    0으로 적지 않는다). 화면은 그 계열에 바이트를 표시하지 않는다.

    **복제 중이면(`k` > 1) `n` 은 실제로 쓴 건수다**(2026-12-08 사용자 「gen-ui 에 실제 복제된 크기로」). 씨앗 행으로 세면
    화면이 디스크에 쓴 양의 K분의 1을 말한다. 실제 건수는 쓰기가 돌려준 값(`written`)이고, 씨앗 건수(`seed`)와 배수(`k`)를
    함께 남겨 화면이 「×K · 씨앗 N」을 적게 한다. 추가 몫·바이트는 씨앗 × K 다 — 쌍둥이는 정확히 K벌이고(장애 범위도 옮기지
    않을 뿐 복제한다 · `replicate` 머리말) 페이로드 크기는 흔들지 않는다(`replicate.JITTER_COLS` 밖).
    """
    k = max(1, int(k or 1))
    written = written or {}
    out: dict[str, dict] = {"lte_call": {"n": len(lte_rows)}}
    # **판정 보류 분**(2026-12-08 · `cli._scale_state`) — 생성량을 바꾼 분부터 보류 끝까지 `lte_call.hold = 1`. graphio corr 이
    # 이 분을 「통계만」으로 돈다. 보류가 아닌 분에는 키를 두지 않는다(옛 행과 같은 모양)
    if hold:
        out["lte_call"]["hold"] = 1
    # 추가 가입자 TAU 몫(2026-11-23 사용자 「분리 표기」) — `n` 에 **포함된** 건수다. 화면이 기본 몫과 나눠 그린다.
    # 모르면(옛 경로·배치) 키를 두지 않는다 — 0 으로 적으면 「추가 몫 없음」으로 읽힌다(불변규칙 17)
    if extra_n is not None:
        out["lte_call"]["extra"] = int(extra_n)
    for series, rows in (uplane_rows or {}).items():
        if series not in _BYTE_IDX:
            fields = SERIES_FIELDS.get(series) or []
            _BYTE_IDX[series] = tuple(
                fields.index(f) for f in _BYTE_FIELDS if f in fields)
        idx = _BYTE_IDX[series]
        total = 0
        for r in rows:
            for i in idx:
                v = r[i]
                if v:
                    try:
                        total += int(float(v))
                    except (TypeError, ValueError):
                        pass        # 생성값이 비정상이면 그 행만 건너뛴다
        out[series] = {"n": len(rows), "bytes": total}
    if k > 1:
        for series, v in out.items():
            seed = v["n"]
            v["n"] = int(written.get(series, seed * k))
            v["seed"], v["k"] = seed, k
            if "bytes" in v:
                v["bytes"] *= k
            if "extra" in v:
                v["extra"] *= k
    return out


@dataclass
class Scope:
    """**생성 범위** — 분당 호를 어느 지역에 흘리나.

    ## 왜 필요한가

    마스터는 넓고(도쿄 셀 17,188) 분당 호는 적다(2,000). 그대로 흘리면
    셀당 **0.12호/분**이고, 최소 표본 20(불변규칙 5)을 30분 창에서도 못
    채워 **셀 축 탐지가 한 번도 서지 않는다** — 에러가 아니라 지도가 전부
    "판정 불가" 회색이 된다.

    호를 11배로 늘리면 전 셀이 판정되지만 원시 Parquet 도 11배다. 지금
    장비에서는 그렇게 하지 않는다(사람 결정 2026-10-27) — 대신 **좁은
    지역에만** 흘린다.

        구 하나(신주쿠)      eNB 311 · 셀 1,666  →  1.2호/분 · 15분 창
        동 하나(신주쿠 11)   eNB 133 · 셀   764  →  2.6호/분 ·  5분 창
        노선 하나            eNB  88 · 셀   540  →  3.7호/분 ·  5분 창

    ## 합집합이다

    `gu` · `dong` · `route` 를 함께 주면 **합친다**. "이 구 + 이 노선"이
    자연스러운 요구이고, 교집합은 빈 결과가 되기 쉽다.

    **다 비면 제한이 없다** — 마스터 전량이다. 그게 기본이고, 좁히는 것이
    사람의 결정이다.
    """

    #: `CM_GU_JP.GU_ID` 목록 (예: `11200` 신주쿠구).
    gu: list = field(default_factory=list)
    #: `CM_DONG_JP.DONG_ID` 목록 (예: `11200011`).
    dong: list = field(default_factory=list)
    #: 노선 id (`data/lines/*.json` 의 `id`). 그 노선이 **쓰는 셀**이 들어온다.
    route: str = ""
    #: 노선에서 이 반경(m) 안의 셀까지 넓힌다. `0` 이면 노선 셀만.
    #:
    #: 노선 셀만 쓰면 **이동 가입자밖에 없다** — 역 주변에 머무는 사람이
    #: 없어 역세권 혼잡(`j-sc-14`)이 생기지 않는다. 반경을 주면 그 주변
    #: 고정 가입자가 함께 들어온다.
    route_radius_m: float = 0.0
    #: 노선 파일이 있는 디렉터리.
    lines_dir: str = "data/lines"

    @classmethod
    def from_cfg(cls, cfg: dict | None) -> "Scope":
        if not cfg:
            return cls()
        known = {f.name for f in fields(cls)}
        bad = sorted(set(cfg) - known)
        if bad:
            raise RuntimeError(
                f"scope 설정에 모르는 키: {bad} (아는 키: {sorted(known)})")
        return cls(**cfg)

    def empty(self) -> bool:
        return not (self.gu or self.dong or self.route)


@dataclass
class Mobility:
    """이동 경로 설정 — **기본값이 "아무도 움직이지 않음"이다.**

    `Shape`·`Baseline` 과 같은 모양이고 **모르는 키는 멈춘다**(`from_cfg`).
    역호환을 끄기로 두는 이유: 경로를 깔면 전환 수와 셀 쌍 분포가 바뀌므로
    기존 기준선과 전후 비교가 안 된다. **켜는 것이 사람의 결정**이어야 한다.
    """

    #: 경로 정의 파일(`routes.json`). 비우면 `build_routes` 로 자동 생성한다.
    #: **실제 노선을 쓰려면 이 파일을 적는다** — 형식은 `handover.load_routes`.
    routes_file: str = ""
    #: **9번(이동 중 끊김) 자동 대상만** 쓰는 철도 노선 구간 파일(2026-11-22 · graphio `tools/build_rail_routes.py`).
    #: 노선 탑승자는 타지 않는다(`routes_file` 이 그 몫). 비우면 9번도 `routes_file` 노선(야마노테선)에서 고른다
    rail_routes_file: str = ""
    #: 자동 생성할 경로 수와 칸 수. `routes_file` 이 있으면 무시된다
    count: int = 0
    length: int = 8
    #: 칸당 체류시간 범위(초). 세션 평균 수명(3분)보다 짧아야 **한 세션이
    #: 여러 칸을 겪는다** — 그게 "이동 중 전환"이다
    dwell_min: int = 45
    dwell_max: int = 150
    #: 순환선 비율. 순환선은 끝에서 돌고, 아니면 방향을 뒤집는다(상·하행)
    loop_share: float = 0.25
    #: 경로에 **태울 가입자** 비율
    sub_share: float = 0.0
    #: 이동 가입자를 **고를** 비율. `sub_share` 와 다른 축이다 — 움직이는
    #: 사람이 전체의 12% 라도 그들이 더 자주 통신하면 호 비중은 더 높다
    call_share: float = 0.0
    #: 여정 — `[{route, stations: [최소, 최대], share}]`(임의 역에서 n 역)
    #: 또는 `[{route, from, to, share}]`(고정 구간). 고정 구간은 전원이 같은
    #: 칸에서 출발한다 — 시연용 데이터에는 앞의 것을 쓴다.
    #: 비면 모두 끝없이 순환한다(노선 전체를 도는 사람).
    journeys: list = field(default_factory=list)
    #: 하차 후 머무는 시간(초). 그 동안 셀이 고정이고 전환이 없다 —
    #: 그게 역 주변 체류이고 역세권 혼잡이 거기서 생긴다
    off_sec_min: int = 300
    off_sec_max: int = 1800
    #: **그냥 이동**(도보·버스·차) 그룹에 넣을 가입자 비율 — 노선에 타지
    #: 않은 사람 중에서. 이웃 eNB 로 `walk_sec` 마다 옮겨 간다
    walk_share: float = 0.0
    walk_sec_min: int = 180
    walk_sec_max: int = 600
    #: 기동 때 걷는 사람을 **미리 걷게** 할 시간(분) — 0 이면 끈다(`generator._warm_walkers`)
    walk_warmup_min: int = 0
    #: **시간대별 호 그룹 비율** — `[[시작시, 끝시, 고정%, 이동%, 지하철%], …]`
    #: (`generator.Groups`). 지하철은 이동에 포함된다. 비면 종전대로
    #: `call_share` 하나로 노선 탑승자를 고른다. 있으면 `call_share` 는 안 쓴다
    hourly: list = field(default_factory=list)
    #: 지하철 운행 시각 `[시작, 끝)`. 밖에서는 지하철 몫이 0 이고 열차가 선다
    subway_hours: list = field(default_factory=lambda: [6, 24])
    #: 시간대 경계를 넘어가는 시간(분) — 경계 앞뒤 절반씩
    blend_min: int = 60
    #: 시간대 이름·특징 문구 — **gen-ui 만 읽는다**(`ui._clock_bands`). 생성기는 쓰지 않지만
    #: `from_cfg` 가 모르는 키를 거부하므로 자리를 둔다
    hourly_notes: list = field(default_factory=list)
    #: **노선을 타지 않는 가입자**를 거주지 근처에서 뽑나. 기본 끄기.
    #:
    #: 경로와 **다른 축이다.** 경로는 "이 사람이 이 구간을 다닌다"이고 이쪽은
    #: "이 사람이 여기 산다"다. 샘플 XDR 이 후자를 규정하지 않으므로
    #: (`generator._lte_call` 주석의 실측) 기본은 끄기이고, 켜면 셀·분
    #: `SUBS` 가 -22% 움직여 기존 기준선과 전후 비교가 끊긴다.
    home_locality: bool = False
    #: 거주지로 볼 주변 반경(m). `home_locality` 가 켜졌을 때만 쓴다
    home_radius_m: float = 10_000.0
    #: 그 셀 주민을 뽑는 몫(나머지는 반경 안 주변 주민 · `Generator._sub_for`). 켜졌을 때만 쓴다
    home_stay_share: float = 0.72

    @classmethod
    def from_cfg(cls, cfg: dict | None) -> "Mobility":
        if not cfg:
            return cls()
        known = {f.name for f in fields(cls)}
        bad = sorted(set(cfg) - known)
        if bad:
            raise RuntimeError(
                f"mobility 설정에 모르는 키: {bad} (아는 키: {sorted(known)})")
        return cls(**cfg)


def _fault_no(scenario_id: str) -> int | None:
    """`"F-66"` → 66. 라이브 fault 가 아니면(배치 시나리오) `None`."""
    head, _, num = str(scenario_id).partition("-")
    return int(num) if head == "F" and num.isdigit() else None


class PemdbGen:
    """상용 스키마용 생성기 — 셀 마스터는 DB, 분포는 실측 JSON."""

    def __init__(self, conn, data_dir: Path, rates: dict, seed: int = 20260903,
                 subscriber_pool: int = 20_000, success_only: bool = True,
                 enb_limit: int | None = None,
                 drawable: set[str] | None = None,
                 #: 셀 좌표 결손을 생성 시점에 채운다. **`cmd_run`·`cmd_pemfill`
                 #: 만 켠다** — `cmd_capacity` 는 읽기뿐이다(그 docstring 의 보증).
                 ensure_coords: bool = False,
                 #: 홈 PLMN · IMSI 접두(`plmn.Plmn`). `None` 이면 한국 기본값.
                 plmn: Plmn | None = None,
                 call_type_floor: float | None = None,
                 uplane_session: dict | None = None,
                 #: U-Plane 패턴 묶음(`Generator.uplane_pattern` · 12-10). ``None`` 이면 켠다(기본) · ``{"enabled": false}`` 면 옛 경로
                 uplane_pattern: dict | None = None,
                 baseline: dict | None = None,
                 fault: dict | None = None,
                 mobility: dict | None = None,
                 #: 셀 **좌표·지역 벌**을 어느 나라로 읽나(`topo.table_name`).
                 #: 기본 `kr` 이 의도다 — 바꾸는 것은 사람의 결정이고, 바꾸면
                 #: 셀 세트가 통째로 갈려 기존 기준선과 비교가 끊긴다.
                 locale: str = "kr",
                 #: `TAC` 가 있는 셀만 후보로 쓴다.
                 #:
                 #: **더는 세트를 좁히는 수단이 아니다**(2026-10-27) — 실데이터
                 #: 마스터는 전 행에 TAC 가 있다. 남는 쓸모는 "TA 를 모르는
                 #: 셀을 뺀다"이고, 그건 좌표가 없는 셀을 빼는 것과 같다.
                 tac_only: bool = False,
                 #: eNB 당 쓸 섹터 수 상한. 도쿄 JP 벌은 eNB 당 섹터가 중앙
                 #: 26개라 그대로 쓰면 셀당 호 수가 최소 표본을 못 채운다.
                 sectors_per_enb: int | None = None,
                 #: **생성 범위** — 분당 호를 어느 지역에 흘리나(`Scope`).
                 #: 비면 마스터 전량이다.
                 scope: dict | None = None,
                 #: `j-sc-24` 부하 이동 — A eNB 와 소등 eNB 목록
                 #: (`scenarios.ShiftCfg`). 비면 소등 eNB 가 없다.
                 capacity_shift: dict | None = None,
                 #: 망 모드 — `sa_device_share`(5G 능력 단말 비율, 기본 0.3).
                 #: 가입자 풀을 만들 때 한 번 쓰므로 **재시작해야 바뀐다**
                 net_mode: dict | None = None,
                 #: 기동 구 검사(`check_geo_drift`) — ``stop``(기본) 이면 셀 마스터 구가 셀 귀속과 어긋날 때
                 #: 생성을 시작하지 않는다. ``warn`` 은 알리고 진행
                 geo_drift_check: str = "stop",
                 #: **추가 가입자** 상한 — lte_call 만 만드는 가입자를 미리 이만큼 만들어 둔다(`set_extra_subs`).
                 #: 0 이면 만들지 않는다(기본 · 시험·배치 경로는 지금과 같다)
                 extra_lte_max: int = 0,
                 #: 추가 가입자 정원에서 주택가·야마노테선 셀이 받는 몫(보통 셀 1 · `_extra_homes`). 1 이면 셀 균등
                 extra_home_boost: float = 1.0,
                 #: 추가 가입자 주기 기록 중 페이징 몫(나머지 TAU · `extra_drafts` · 12-09 저녁). 0 이면 전부 TAU(예전)
                 extra_paging_share: float = 0.0,
                 #: 추가 가입자 주기 기록 간격 범위(초) — 사람마다 이 안에서 고정(`_extra_beat`). 60 미만은 60 으로 올린다
                 extra_beat_sec: tuple = (60, 120),
                 #: 생성 셀 고르기(`cellpick` · 2026-12-09) — TA 밖 셀 · 겹친 셀 제외와 셀당 평소 호 상한. 비면 꺼짐
                 cell_pick: dict | None = None):
        self.plmn = plmn or Plmn()
        #: 시군구 코드 → (시도 이름, 시군구 이름) — 좌표로 준 27번 진앙의 지명(`scenarios.quake_place_name`).
        #: 셀 마스터의 이름 칸은 비어 있다(`load_cells` · 한글 깨짐) — 이름은 지역 벌 표에서 읽는다
        self.gu_names = _load_gu_names(conn, locale)
        cells = load_cells(conn, enb_limit=enb_limit, drawable=drawable,
                           ensure_coords=ensure_coords, plmn=self.plmn,
                           locale=locale, tac_only=tac_only,
                           sectors_per_enb=sectors_per_enb,
                           scope=Scope.from_cfg(scope))
        # 셀을 읽은 직후 — 생성 범위가 믿는 마스터 구가 실제 위치(셀 귀속 ADM2)와 같은지 본다
        check_geo_drift(conn, locale, geo_drift_check)
        # ── 소등 eNB 를 **셀 목록에서 뺀다** (`j-sc-24` · 2026-10-29) ────────
        #
        # 마스터 전량을 생성하므로(`enb_limit: 0`) 그대로 두면 B 에도 평소
        # 호가 생긴다. 추첨에서만 빼면 부족하다 — 핸드오버 이웃
        # (`HO.Topology`), 다른 장애의 대상 선정(`busy_cluster`·`area_cells`
        # ·`_busiest`), 지진의 이동처가 전부 `self.cells` 에서 고른다. 목록에
        # 아예 없어야 그 길로 새지 않는다. 시나리오가 켰을 때만
        # `_shifter` 가 여기서 꺼내 호를 붙인다.
        shift = set_shift_cfg(capacity_shift)
        # ── 생성 셀 고르기 (`cellpick` · 2026-12-09 사용자 「TA 밖 · 겹친 셀 정리」) ────────────────
        #
        # 소등 eNB 를 떼기 **전에** 고른다 — 그 셀과 노선 셀은 지킨다(빠지면 24번 · `load_routes` 가 서지 않는다).
        # 이 목록이 이후 모든 자리(집 셀 · 추가 가입자 정원 · 핸드오버 이웃 · 시나리오 대상 · 정답 셀)의 바탕이라
        # 걸러진 셀은 어디서도 뽑히지 않는다. 셀 마스터 표는 그대로다(`cellpick` 머리말)
        self.cell_pick = CP.conf(cell_pick)
        self.extra_paging_share = max(0.0, min(1.0, float(extra_paging_share or 0)))
        _lo, _hi = (list(extra_beat_sec or (60, 120)) + [120])[:2]
        _lo = max(60, int(_lo))
        self.extra_beat_sec = (_lo, max(_lo, int(_hi)))
        self._mt_rng = random.Random(seed + 404)
        #: 셀 배치 파일(`cellpick.Layout`) — 있으면 고른 셀 · 중심부/외곽 · 넘길 곳을 그대로 읽는다(기동 때 계산하지 않는다)
        self.cell_layout = None
        if self.cell_pick["enabled"]:
            lf = str(self.cell_pick.get("layout_file") or "")
            if lf:
                lp = Path(lf)
                self.cell_layout = CP.load_layout(lp if lp.is_absolute() else Path(data_dir).parent / lp)
                if self.cell_layout is None:
                    print(f"  ! 셀 배치 파일 {lf} 이 없다 — 기동 때 고르고 중심부/외곽 배치는 걸지 않는다 "
                          "(`python -m datagen cell-layout` 으로 만든다)", flush=True)
            if self.cell_layout is not None:
                want = set(self.cell_layout.keys)
                cells = [c for c in cells if c.cell_key in want]
                r = self.cell_layout.report
                print(f"  셀 배치 파일 — {len(cells):,}셀 (파일 {len(want):,} · 셀 마스터에 없는 {len(want) - len(cells):,}) · "
                      f"중심부 {r.get('core', 0):,} · 외곽 {r.get('outer', 0):,} · {self.cell_layout.source}", flush=True)
            else:
                protect = {c.cell_key for c in cells if c.enb_id in set(shift.all_standby)}
                protect |= _route_cell_keys(Mobility.from_cfg(mobility).routes_file)
                cells, rep = CP.pick(cells, self.cell_pick, protect)
                print(f"  {rep.line()}", flush=True)
        # **모든 자리의 B 를 뺀다**(2026-11-17 여러 자리) — 한 자리만 빼면 다른 자리의 B 가 평소 호를 받다가
        # 그 자리의 24번이 끝나며 꺼지는 순간 무호로 잡힌다
        off = set(shift.all_standby)
        #: 소등 eNB → 그 셀들. **생성 대상이 아니다** — `_shifter` 만 쓴다
        self.standby: dict[str, list[Cell]] = {e: [] for e in shift.all_standby}
        self.cells = []
        for c in cells:
            (self.standby[c.enb_id] if c.enb_id in off else self.cells).append(c)
        missing = [e for e, v in self.standby.items() if not v]
        if missing:
            # 멈추지 않는다 — 로케일을 바꾸면(kr) 일본 eNB 가 없는 것이 맞고,
            # 그때는 24번만 해석 실패로 취소된다. 대신 크게 알린다.
            print(f"  ! 소등 eNB 가 셀 마스터(생성 범위)에 없다 — {missing}",
                  flush=True)
        if not self.cells:
            raise RuntimeError("CL_CELL_MAP 이 비어 있다 — 마스터를 먼저 적재하라")
        #: 평시 배경 모수(`pemdb1.baseline`). **장애 mutator 와 무관하다** —
        #: 분모를 만드는 자리이고 실패는 시나리오가 꽂는다.
        self.baseline = Baseline.from_cfg(baseline)
        #: 장애 공통 설정(`pemdb1.fault`) — TIMEOUT 대기시간. mutator 가
        #: 모듈 전역(`scenarios.FAULT`)으로 읽는다(서명에 설정을 받을 자리가 없다).
        self.fault = set_fault_cfg(fault)
        #: 5G 능력 가입자 번호 — `floor_sa_kinds` 의 하한이 뽑는다. 처음 쓸 때 만든다
        self._dcnr_pool: list[int] | None = None
        #: `floor_moved_kinds` 하한을 이 분에 얼마나 채우나 — `_moved_floor_calls` 가 정한다
        self._moved_scale = 1.0
        #: 하한을 채운 셀의 마지막 분과 그때의 하한 — `_floor_drafts` 의 꼬리가
        #: 읽는다. 장애가 끝나면 시나리오가 `active` 에서 빠지므로(라이브는
        #: 활성 fault 행만 걸린다) 끝난 뒤의 하한은 여기 남은 값으로만 안다.
        #: **프로세스 상태다** — gen 을 재시작하면 진행 중이던 꼬리가 사라진다
        #: 값은 `(마지막 분, 그때의 하한, fault_id)` — fault_id 는 화면에 꼬리가
        #: 끝나는 시각을 fault 별로 알리는 데 쓴다(`floor_tail_until`)
        self._floor_last: dict[str, tuple[int, float, int | None]] = {}
        #: 2번 행사장 인파 계획 — 장애 ID → `_crowd_plan` 결과. **프로세스 상태다**(재시작하면 그 분의 사람 수로 다시 짠다)
        self._crowd: dict[str, dict] = {}
        #: 직전 1분에 셀마다 기록을 낸 서로 다른 **원래** 가입자 수(데려온 사람 뺌) — 행사장이 「지금 있는 사람의 30%」를
        #: 세는 기준이다(`_crowd_now`)
        self._people_prev: dict[str, int] = {}
        #: 직전 1분에 셀마다 **세션 레코드를 낸** 서로 다른 원래 가입자 수(데려온 사람 뺌) — 행사장에 「머무는」 사람 수의
        #: 기준이다(`_crowd_now` · 2026-12-07). 위 `_people_prev` 는 그 분에 호를 낸 사람이라 훨씬 적다
        self._present_prev: dict[str, int] = {}
        #: 직전 1분 끝에 셀마다 **세션이 열려 있던** 가입자(데려온 사람 포함) — 행사장에서 이 분 호를 걸 사람을 그 셀에서
        #: 세션이 없는 사람 중에 고른다(`_crowd_now` · 2026-12-07 로컬 F-654)
        self._busy_prev: dict[str, set] = {}
        #: 직전 1분 데려온 사람 호 중 세션이 생긴 몫(행사장마다) — 이 분 호 수를 그만큼 늘린다(`_crowd_now`). 잰 값이다
        self._crowd_called: dict[str, set] = {}
        self._crowd_yield: dict[str, float] = {}
        self.dist = Distributions(
            data_dir / "pemdb1" / "_distributions.json",
            random.Random(seed + 101), success_only=success_only,
            call_type_floor=call_type_floor, baseline=self.baseline,
            # APN 은 **셀 마스터와 같은 나라축**을 따른다(`locale` — 셀 좌표·
            # 지역 벌을 고르는 그 값). `plmn` 을 따르지 않는 이유: plmn 은
            # 일부러 KR 로 남아 있고(`datagen.yaml` 의 plmn 블록 주석), 그
            # 결정과 APN 을 묶으면 APN 만 바꾸려 해도 IMSI 가 함께 바뀐다.
            apn_map=apn_map(locale),
            # 기종 비율도 같은 나라축이다 — jp 는 공개 점유 기반 파일, kr 은 실측 20쌍(`_use_vendor_share`).
            # 파일이 없으면 경고 한 줄 남기고 실측을 쓴다
            vendor_share=_vendor_share_path(data_dir, locale),
        )
        # 도메인 표본도 **같은 나라축**이다 — 위 `apn_map` 과 같은 `locale`
        profiles = load_profiles(data_dir / "profile.json", locale=locale)
        # **`lte_call` 이 반드시 첫 자리여야 한다.** `Generator.__init__` 이
        # `enumerate(profiles.items())` 로 계열별 샘플러 시드를 `seed + i` 로
        # 준다. 순서가 바뀌면 lte_call 의 시드가 달라져 **같은 seed 로 돌려도
        # C-Plane 데이터가 재현되지 않는다** — 에러 없이 과거 결과와 어긋난다.
        series_rates = {"lte_call": int(rates.get("lte_call", 2000))}
        for s in UPLANE_SERIES:
            # 비율 0 이면 그 계열을 아예 만들지 않는다. 빈 계열을 넣어 두면
            # 집계가 0행을 "값이 0" 으로 쓸 자리가 생긴다(불변규칙 17).
            if int(rates.get(s, 0)) > 0:
                series_rates[s] = int(rates[s])
        self.series: tuple[str, ...] = tuple(series_rates)
        self.gen = Generator(
            cells=self.cells,
            profiles={s: profiles[s] for s in series_rates},
            scenarios=[], rates=series_rates,
            seed=seed, diurnal=True, subscriber_pool=subscriber_pool,
            success_only=success_only,
            # 상용 적재는 `ONGOINGFLAG='2'`(호 종료)만 담는다. 생성기가
            # 프로파일에서 뽑으면 '2' 가 40% 뿐이라 **종료 레코드에만 채우는
            # 필드가 60% 에서 빈다** — `_coerce` 가 플래그는 덮지만
            # `initial_*_duration`·`initial_nr_conn_time` 은 못 덮는다.
            end_only=True,
            plmn=self.plmn,
            sa_device_share=float((net_mode or {}).get("sa_device_share", 0.3)),
        )
        # U-Plane 패턴 묶음(12-10 사용자 결정) — 끄면 옛 추첨 경로
        upc = uplane_pattern if isinstance(uplane_pattern, dict) else {}
        self.gen.uplane_pattern = bool(upc.get("enabled", True))
        # 평소 값 흩뜨리기(`realism` · 12-14)가 보는 시간대 — 쓰는 쪽은 생성기를 모르므로 시계를 넘겨 둔다
        from . import realism as _realism
        _realism.CLOCK["fn"] = self.gen.curve_time
        self.gen.up_pool_size = int(upc.get("pool_size", self.gen.up_pool_size))
        self.gen.up_pool_refresh = int(upc.get("refresh_per_minute", self.gen.up_pool_refresh))
        self.gen.up_num_block = int(upc.get("num_block", self.gen.up_num_block))
        # 셀당 호 상한(`cellpick` 3단계) — 평소 호 ``normal_cap`` · 시나리오 호까지 센 절대 상한 ``cell_user_cap``.
        # 넘는 호를 같은 자리 → 같은 TA → 이웃 TA 가까운 셀로 넘긴다(`Generator._capped_cell`)
        lay = self.cell_layout
        if self.cell_pick["enabled"] and int(self.cell_pick["cell_user_cap"] or 0) > 0:
            self.gen.cell_cap = int(self.cell_pick["cell_user_cap"])
            self.gen.normal_cap = int(self.cell_pick["normal_cap"] or 0)
            self.gen.cap_targets = (lay.target_index(self.cells) if lay is not None
                                    else CP.overflow_targets(self.cells, float(self.cell_pick["site_m"]),
                                                             int(self.cell_pick["cap_spill_max"])))
            self.gen.cap_spill_any = bool(self.cell_pick.get("cap_spill_any", True))
        # 중심부/외곽 배치 — TAU 아닌 평소 호는 중심부, 평소 TAU 는 외곽 몫(`Generator.set_layout`)
        if lay is not None:
            self.gen.pre_ct_of = {}
            self.gen.ct_draw = self.dist.call_type
            self.gen.set_layout(lay.core, float(self.cell_pick["tau_outer_share"] or 0))
        #: 추가 가입자(주기 TAU) 머무는 셀 — 배치가 있으면 외곽 몫 · 전체 몫으로 고르게(`_extra_homes`)
        self._layout_homes = ((lay.core, float(self.cell_pick["tau_outer_share"] or 0)) if lay is not None else None)
        # 자동 장애 대상은 중심부에서 — 몰림은 평시 ``crowd_base_max`` 이하 중심부(`faults.set_layout`)
        from . import faults as _faults
        _faults.set_layout(lay.core if lay is not None else None,
                           lay.crowd_ok(float(self.cell_pick["crowd_base_max"] or 0)) if lay is not None else None)
        self._reseat_subscribers(random.Random(seed + 202))
        self._make_extra_subs(int(extra_lte_max or 0), random.Random(seed + 303),
                              resid=_load_home_resid(data_dir, locale) if extra_lte_max else {},
                              line_keys=_route_cell_keys(Mobility.from_cfg(mobility).routes_file) if extra_lte_max else set(),
                              boost=float(extra_home_boost))
        # 평시 PathSwitch 는 `_coerce` 가 셀 마스터를 보고 심는다. 생성기 쪽에도
        # 걸어 두는 이유는 구 경로(`generate_minute`)가 `_coerce` 를 타지 않아
        # **평시 배경이 없다**는 것을 코드에서 읽히게 하려는 것이다.
        self.gen.baseline = self.baseline
        #: 전환 토폴로지 — `_baseline_handover` 가 쓴다. **U-Plane 과 같은
        #: 모듈이다**(`handover.Topology`). 양쪽이 각자 이웃을 고르면 같은
        #: 셀 쌍에서 C-Plane 은 전환했는데 U-Plane 은 안 한 호가 생기고,
        #: 그러면 "핸드오버 직후 정체"를 대조할 자료가 안 된다.
        #:
        #: **`self.topo` 가 아니다.** `datagen.topo`(밴드·테이블 토폴로지)라는
        #: 별 모듈이 이미 있고 `test_topo` 가 `topo.<이름>(` 호출을 스캔해
        #: 정의 존재를 검사한다 — 같은 이름을 쓰면 그 검사가 **엉뚱한 모듈에서**
        #: 함수를 찾는다 — 실제로 `test_topo` 가 "pick_kind 가 없다" 로
        #: 걸렸다. 그 검사는 **주석까지 스캔**하므로 여기에도 그 이름을 점
        #: 찍어 적지 않는다.
        self.ho_topo = HO.Topology(self.cells)
        # **생성기도 같은 토폴로지를 본다.** `_sub_for` 가 "이 셀 주변에 사는
        # 사람"을 물으므로, 두 벌을 만들면 전환 상대와 거주 분포가 서로 다른
        # 관계를 보게 된다 — "전환은 되는데 그 셀에 사는 사람이 없다".
        self.gen.ho_topo = self.ho_topo
        self._seat_mobility(Mobility.from_cfg(mobility), seed)
        #: **숨은 SA 상주 단말**(17번 `sa_fallback` · 2026-11-05). 평소 SA 에 붙어 있어 EPC 레코드를
        #: 내지 않는 5G 단말이다 — **가입자 풀(`gen.subs`) 밖의 별도 집합**이라 평소 호 추첨·생산량·
        #: 가입자 구성이 바뀌지 않는다(소등 eNB 를 셀 목록 밖에 두는 `standby` 와 같은 결). 크기는
        #: 풀 대비 비율(`net_mode.sa_resident_share` · 초기값 0.15)이고 기동 때 한 번 만든다
        #: NR 가능 eNB 비율(`net_mode.nr_enb_share`) — 현장은 호가 있는 eNB 의 41%(치우친 표본).
        #: 초기값 0.4 · 사용자 결정 대기. `_nr_fields` 가 eNB 해시로 쓴다
        self._nr_enb_share = float((net_mode or {}).get("nr_enb_share", 0.4))
        #: `net_mode.nr_by_length` 가 있으면 클래스 기본값(현장 모양)을 덮는다
        by_len = (net_mode or {}).get("nr_by_length")
        if by_len:
            self.NR_BY_LENGTH = tuple((float(lim), float(p)) for lim, p in by_len)
        self._nr_rng = random.Random(seed + 5050)
        #: 평시 절단의 요청 간격 — 본 난수 흐름을 밀지 않게 따로 둔다
        self._drop_rng = random.Random(seed + 5051)
        self.sa_hidden = self._make_sa_hidden(
            float((net_mode or {}).get("sa_resident_share", 0.15)), seed)
        #: 넘어와 있는 숨은 단말 — IMSI → [시나리오 ID, 가입자, 셀, 도착 시각, 들어옴 기록 여부, 돌아갈 시각]
        self._sa_in: dict[str, list] = {}
        # **시나리오의 APN 대상이 레코드에 실제로 있는 값이어야 한다.**
        # `_coerce` 가 `Distributions.apn()` 으로 APN 을 덮으므로 프로파일에서
        # 고르면 그 APN 이 한 건도 없을 수 있고, 그러면 SC-19·SC-11 이 주입돼도
        # 아무 일이 일어나지 않는다 — 에러 없이 조용히.
        #
        # **`_bind_scenario_targets` 를 여기서 다시 부르지 않는다** — 이 시점에
        # `gen.scenarios` 는 비어 있고, 시나리오가 걸릴 때 `set_faults` 가
        # 부른다. 그때 이 풀이 이미 서 있어야 한다는 것이 순서의 전부다.
        self.gen.apn_pool = [
            a for a, _ in sorted(zip(self.dist.apns, self.dist.apn_w),
                                 key=lambda kv: -kv[1])
        ]
        # 앱 사전 — 세션이 **이미 매핑된 앱**으로 나간다(`apps` 머리말).
        # 시나리오 대상(21·22번)이 이 사전에서 앱을 고르므로 같은 이유로
        # `set_faults` 전에 서 있어야 한다
        self.gen.app_book = load_apps(conn)
        #: U-Plane 세션 엔진 — **C-Plane 과 U-Plane 을 잇는 자리**(2026-10-14).
        #: `rates` 의 U-Plane 세 값이 여기서 파생 계수로 환산된다
        #: (`session` 머리말 §1.4). 활성 세션을 분 사이에 들고 있으므로
        #: **생성기 인스턴스 하나가 계속 살아 있어야 한다** — 틱마다 새로
        #: 만들면 세션이 매번 끊기고 종료 레코드가 나오지 않는다.
        self.sessions = SessionEngine(
            self.gen, series_rates, Shape.from_cfg(uplane_session), seed=seed)
        #: **100% 기준 요율.** `set_volume_pct` 가 여기서 곱해 쓴다 — 현재 값
        #: (`self.gen.rates`)에서 거꾸로 계산하면 반올림 오차가 누적된다
        #: (70% → 50% 를 두 번 거치면 35% 가 아니라 34.x% 가 된다).
        self._base_rates: dict[str, int] = dict(series_rates)
        self._volume_pct: float = 100.0
        #: 계열 차단 (2026-10-15). **생성 자체를 막는다** — 요율 0 으로 눌러도
        #: 되지만 그러면 `set_volume_pct` 가 기준값을 곱해 되살린다.
        #: "원래 안 쓰는 계열"(요율 0)과 "일부러 끊은 계열"은 다른 상태다.
        self._blocked: frozenset[str] = frozenset()
        #: 재배정 전 원본 노드 배치. `reassign_nodes` 가 처음 불릴 때 뜬다 —
        #: 되돌리려면 원본이 있어야 하고, 누적 적용은 되돌릴 수 없다.
        self._nodes0: dict[str, tuple] | None = None
        self._reassign: dict = {}
        #: `records()` 가 담고 `uplane_records()` 가 꺼내는 그 분의 성공 호.
        #: 두 호출 사이에 끼어 있는 이유는 **U-Plane 이 C-Plane 레코드에서
        #: 나와야** 하기 때문이다 — 분이 어긋나면 멈춘다(`uplane_records`).
        self._calls: list[Call] = []
        self._calls_at: datetime | None = None
        self.anchor: datetime | None = None
        self.seed = seed
        #: fault_id → (판별 키, Scenario). 같은 fault 가 틱마다 다시 와도 같은
        #: Scenario 를 재사용해야 generator 의 도메인·기종 바인딩이 다시 구르지
        #: 않는다 (`faults.resolve_active` 가 읽고 쓴다).
        self._fault_cache: dict[int, tuple[tuple, Scenario]] = {}

    def _make_sa_hidden(self, share: float, seed: int) -> dict[str, list]:
        """숨은 SA 상주 단말 — 셀 키 → 가입자 목록. 풀 밖이므로 `sub_by_imsi` 에 넣지 않는다.

        * **식별자는 풀 뒤 번호**(`len(subs) + k`)로 만든다 — 같은 합성 규칙이라 풀과 겹치지 않는다.
        * 기종·PLMN 등 나머지 속성은 풀의 가입자 하나를 본뜬다(실측 분포를 이미 입은 값).
        * **상주 셀은 평소 호 가중**(`gen._cum`)을 따른다 — 사람이 많은 셀에 5G 상주 단말도 많다.
        * 5G 능력은 `1` 이다(SA 에 붙어 있던 단말). 난수는 따로 쓴다 — 본 생성의 난수 흐름을
          흔들지 않는다(그래야 이 기능을 넣어도 평소 레코드가 그대로다)
        """
        import dataclasses
        from .cells import encrypt_id
        from .generator import CellRing
        gen = self.gen
        out: dict[str, list] = {}
        if share <= 0.0 or not gen.subs:
            return out
        if share > 1.0:
            raise RuntimeError(f"net_mode.sa_resident_share 는 0~1 이다: {share}")
        rng = random.Random(seed + 1717)
        base_n = len(gen.subs)
        # 상주 셀은 **셀 키 링**(평소 호 가중 `cell_weights` · 예전 `_cum` 의 기동 값과 같은 가중)으로 정한다
        # (2026-11-17 · `generator` 「셀 키로 정하는 배치」). 누적 가중 순번이면 셀이 하나만 바뀌어도 숨은 SA
        # 단말 전원의 상주 셀이 바뀌었다
        ring = CellRing(gen.cells, gen.cell_weights, f"sa_hidden:{seed}")
        # **기준은 정식 + 추가 가입자다**(2026-11-22 · F-506 미탐 · 케이 승인). 정식 풀의 15% 만 만들면 추가
        # 가입자(최대 `extra_lte_max`)가 셀의 평소 호를 늘리는 만큼 넘어오는 단말 몫이 묽어진다(풀 3만 + 추가 5만이면
        # 15% → 5.6%). 최대치 기준으로 미리 만들고, 장애 때 지금 추가 가입자 수만큼의 순번만 쓴다(`_sa_seat`).
        # 앞 `share × 정식 풀` 명은 예전과 같은 사람·같은 셀이다 — 순번·난수 흐름이 그대로다
        extra_max = len(getattr(self, "extra_subs", ()) or ())
        self._sa_share = share
        self._sa_rank: dict[str, int] = {}
        for k in range(int(share * (base_n + extra_max))):
            # 식별자 — 앞 몫은 풀 뒤 번호(`base_n + k`), 넘는 몫은 추가 가입자 번호(`2 × base_n + j`) 뒤라 겹치지 않는다
            i = base_n + k if k < base_n else 2 * base_n + extra_max + (k - base_n)
            src = gen.subs[rng.randrange(base_n)]
            ci = ring.pick(i)
            sub = dataclasses.replace(
                src, imsi=synth_imsi(src.mcc_mnc, i), mdn=synth_mdn(i, src.mcc_mnc),
                imei=synth_imei(src.vendor, src.model, i),
                service_code=encrypt_id(f"svc:{i % 40}", "sub"),
                dcnr="1", home_cell=ci, route=-1)
            sub.walk_cell = None
            self._sa_rank[sub.imsi] = k
            out.setdefault(gen.cells[ci].cell_key, []).append(sub)
        return out

    def _sa_live_n(self) -> int:
        """지금 쓰는 숨은 SA 단말 수 — `share × (정식 풀 + 지금 추가 가입자 수)`. 순번이 이 아래인 단말만 넘어온다."""
        return int(getattr(self, "_sa_share", 0.0) * (len(self.gen.subs) + int(getattr(self, "extra_n", 0) or 0)))

    def _reseat_subscribers(self, rng: random.Random) -> None:
        """가입자 풀의 Vendor/Model·PLMN 을 상용 실측 분포로 바꾼다.

        레코드 단위로 덮으면 같은 IMSI 가 분마다 다른 기종으로 보여 UE 축
        집계(R-10, 기종 쏠림)가 성립하지 않는다. 가입자에 고정해야 한다.
        """
        dist = self.dist
        for i, sub in enumerate(self.gen.subs):
            sub.vendor, sub.model = dist.vendor_model()
            # 인바운드 로머 — APN 분포에 mcc234 가 2.6% 있다 (sg1.super...).
            # **둘 다 설정에서 온다**(`plmn.Plmn`). 홈 쪽을 리터럴로 두면
            # 셀 PLMN 과 어긋나 전 가입자가 외국 가입자가 된다.
            sub.mcc_mnc = (self.plmn.roaming if rng.random() < 0.026
                           else self.plmn.imsi_prefix)
            # **식별자를 다시 만든다.** `mcc_mnc` 와 기종을 여기서 덮으므로,
            # `_make_subscribers` 가 만든 IMSI·IMEI 는 이미 어긋났다. IMSI 는
            # 규격상 `imsi_mcc_mnc_info` 로 시작해야 하고(앞 7자), IMEI 의 TAC 는
            # 기종과 묶여야 한다(R-10). 다시 만들지 않으면 둘 다 조용히 깨진다.
            # **MDN 도 다시 만든다**(2026-11-20) — 번호의 나라가 IMSI 의 MCC 를 따르게 된 뒤로는
            # `mcc_mnc` 에 의존한다. 그대로 두면 `_make_subscribers` 때의 MCC(프로파일 추첨)로 만든
            # 번호가 남아 일본 가입자 95% 가 `010`, 여기서 로머가 된 가입자가 `090` 으로 나왔다(10:42 실측)
            sub.imsi = synth_imsi(sub.mcc_mnc, i)
            sub.mdn = synth_mdn(i, sub.mcc_mnc)
            sub.imei = synth_imei(sub.vendor, sub.model, i)
        # **IMSI 역색인을 다시 만든다**(2026-10-29). `Generator.__init__` 이
        # 바꾸기 전 IMSI 로 만들어 두었고, 위에서 IMSI 를 전부 새로 썼다.
        # 그대로 두면 가입자 2,000명 중 285명(14%)만 찾혀 — **에러 없이** —
        # "같은 사람을 다른 셀로"(`j-sc-27` 재접속 · `j-sc-24` 부하 이동)가
        # 대부분 일어나지 않고, U-Plane 세션이 이동 가입자를 되찾지 못한다
        # (`session` 의 `sub_i`).
        self.gen.sub_by_imsi = {s.imsi: i for i, s in enumerate(self.gen.subs)}

    def _extra_homes(self, n: int, resid: dict[str, float] | None, line_keys: set[str], boost: float) -> list[int]:
        """추가 가입자 ``j`` 번째의 머무는 셀 인덱스 — **셀별 정원대로** 나눈다(2026-11-26 사용자 「0명 271곳은 명백한
        버그 · 상위 셀에 몰리게 하지 마 · 대부분 비슷하게 · 야마노테선과 주택가 위주」).

        셀 몫은 1, **주택가 셀**(상주 인구 몫 ``resid`` 가 생성 셀 평균보다 많은 셀)과 **야마노테선 셀**(``line_keys``)은
        ``boost``(설정 `extra_home_boost`)다. 둘 다여도 ``boost`` 한 번이다.

        **어느 앞 순번에서 잘라도 정원 비례다** — 막대(`extra_n`)가 앞에서부터 몇 명을 쓰는지 정하므로, 순번마다
        「(지금 인원 + ½) ÷ 몫」이 가장 작은 셀에 차례로 준다(Webster 순차 배정). 그래서 앞 ``k`` 명의 셀별 인원은
        ``k × 몫 / 몫 합`` 과 1명 넘게 차이 나지 않고 합은 정확히 ``k`` 다. 동률은 셀 키의 CRC 순이라 셀 목록 순서(eNB
        순)대로 몰리지 않는다. 전에는 `CellRing` 가중 추첨이라 가상 노드 반올림으로 271셀이 0명, 한 셀이 808명이었다.

        대가: 셀 목록이 바뀌면(마스터·생성 범위) 사람들의 셀이 많이 바뀐다 — 링은 빠진 셀의 사람만 옮겼다. 셀 목록은
        기동 때 한 번 정해지므로 같은 설정이면 같다.

        **기존 가입자가 적은 셀부터 채운다**(2026-12-08 사용자 「비율로 때려서 늘리지 말고 모든 셀에 골고루 · 가입자 별로
        없는 셀에 추가 가입자를 더」). 셀의 지금 인원에 그 셀에 이미 사는 기존 가입자(`gen.subs` 의 `home_cell`)를 더한다 —
        순번마다 「(기존 + 추가 + ½) ÷ 몫」이 가장 작은 셀이 받으므로, 기존 인원이 적은 셀이 먼저 차고(물 채우기) 모두가
        같은 높이(몫 배)에 닿은 뒤에는 고르게 나눈다. 새 기준값은 없다. 차례로 한 명씩 주므로 **앞 ``k`` 명의 배정은 더 큰
        ``n`` 의 앞부분과 같다** — 막대를 8만에서 12만으로 올려도 앞 8만 명의 셀은 그대로다. 기존 가입자가 없으면(시험 ·
        풀이 비었음) 예전 정원 비례 배정과 같다
        """
        import heapq

        cells = self.gen.cells
        lay = getattr(self, "_layout_homes", None)
        if lay is not None and cells:
            # **배치를 걸었으면 외곽 몫 · 전체 몫으로 고르게 돌려 준다**(사용자 12-09 「TAU 를 최대한 외곽 쪽 사람 없는 쪽에
            # · 50% 는 전체에 깔고 나머지 50% 는 외곽 30명 미만 셀에 골고루 · fix」). 추가 가입자는 주기 TAU 만 건다.
            # 순번 j 는 외곽 몫 비율대로 번갈아(앞에서 몇 명을 잘라도 비율이 맞는다) 각 줄을 셀 키 CRC 순으로 돌아가며
            # 받는다 — 난수 · 정원 계산 없이 같은 파일이면 같은 배치다
            core, share = lay
            order = sorted(range(len(cells)), key=lambda i: (zlib.crc32(cells[i].cell_key.encode()), i))
            outer = [i for i in order if cells[i].cell_key not in core]
            if not outer:
                share = 0.0
            out: list[int] = []
            a = b = 0
            for j in range(max(0, n)):
                if int((j + 1) * share) > int(j * share):
                    out.append(outer[b % len(outer)]); b += 1
                else:
                    out.append(order[a % len(order)]); a += 1
            self._extra_home_w = [1.0] * len(cells)
            self._extra_home_base = [0] * len(cells)
            return out
        r = [float((resid or {}).get(c.cell_key, 0.0)) for c in cells]
        mean_r = sum(r) / len(r) if r else 0.0
        w = [boost if ((mean_r > 0 and x > mean_r) or c.cell_key in line_keys) else 1.0 for c, x in zip(cells, r)]
        # 셀마다 이미 사는 기존 가입자 — 이 수부터 쌓는다(위 docstring · 물 채우기)
        got = [0] * len(cells)
        for sub in getattr(self.gen, "subs", None) or []:
            hc = getattr(sub, "home_cell", None)
            if hc is not None and 0 <= hc < len(cells):
                got[hc] += 1
        self._extra_home_base = list(got)
        heap = [((got[i] + 0.5) / wi, zlib.crc32(c.cell_key.encode()), i) for i, (c, wi) in enumerate(zip(cells, w))]
        heapq.heapify(heap)
        out: list[int] = []
        for _ in range(max(0, n)):
            _, tie, i = heapq.heappop(heap)
            out.append(i)
            got[i] += 1
            heapq.heappush(heap, ((got[i] + 0.5) / w[i], tie, i))
        self._extra_home_w = w
        return out

    def _make_extra_subs(self, n: int, rng: random.Random, resid: dict[str, float] | None = None,
                         line_keys: set[str] | None = None, boost: float = 1.0) -> None:
        """**추가 가입자** — lte_call 만 만드는 사람을 ``n`` 명 미리 만든다(2026-11-20 사용자 「추가 lte-call 만
        생산할 생산량」 · 최소 1만).

        U-Plane 은 성능 때문에 기존 가입자(`gen.subs`)에게서만 나오고, 추가 가입자는 C-Plane 호만 건다. 그래서
        **`gen.sub_by_imsi` 에 넣지 않는다** — U-Plane 세션이 가입자를 되찾는 색인이라, 빠져 있으면 추가
        가입자의 세션은 원리적으로 생길 수 없다. 대신 정지 셀에서 같은 사람을 이웃 셀로 옮길 때 쓰는 색인을
        따로 둔다(`extra_by_imsi` · 27번 재접속·24번 이동).

        **기존 난수 흐름을 건드리지 않는다** — 자기 난수(``rng``)로만 뽑고, 기종 분포도 `dist` 의 난수를 쓰지
        않고 그 표·가중치만 빌린다. `_make_subscribers` 를 부르면 샘플러 난수를 소비해 기존 가입자·호가 모두
        다른 값이 된다. 식별자 순번은 기존 풀·숨은 SA 단말 뒤(`2 × len(gen.subs) + j`)라 IMSI·IMEI·MDN 이 겹치지 않는다.
        나머지 칸(요금제·성별·나이·교환국)은 기존 가입자를 차례로 본뜬다 — 분포가 같다.
        이동 그룹에 넣지 않는다 — 고정 가입자다(노선·이동 시나리오 9·15 는 기존 가입자가 맡는다).

        **머무는 셀은 셀별 정원대로 나눈다**(2026-11-26 · `_extra_homes`) — 모든 셀에 사람이 있고, 주택가·야마노테선
        셀이 `extra_home_boost` 배를 받는다. 12-08 부터 기존 가입자가 적은 셀이 먼저 받는다(물 채우기).
        """
        import dataclasses

        base = self.gen.subs
        out: list = []
        # 머무는 셀 — 기존 가입자를 본뜨면 같은 순번 둘이 같은 셀에 살게 된다. 정원대로 정한다(난수를 쓰지 않는다 ·
        # 위 docstring). 머무는 셀(`home_locality`)을 껐으면 읽지 않는다
        homes = self._extra_homes(n if base else 0, resid, line_keys or set(), boost)
        share = self.gen.sa_device_share
        dist = self.dist
        for j in range(max(0, n) if base else 0):
            # **순번은 기존 풀의 두 배 뒤부터다**(2026-11-21). 숨은 SA 단말(17번 · `_make_sa_hidden`)이
            # `len(base) + k`(k < 비율 × len(base) ≤ len(base))를 쓴다 — 같은 자리에서 시작하면 IMSI·IMEI·MDN 이
            # 겹쳐 다른 두 사람이 한 IMSI 가 됐다(그 IMSI 로 NR·정지 기록을 찾으면 엉뚱한 사람이 걸린다)
            i = 2 * len(base) + j
            s = dataclasses.replace(base[j % len(base)], route=-1)
            s.vendor, s.model = rng.choices(dist.vendor_models, weights=dist.vendor_model_w, k=1)[0]
            # 로머 몫은 `_reseat_subscribers` 와 같다
            s.mcc_mnc = self.plmn.roaming if rng.random() < 0.026 else self.plmn.imsi_prefix
            # 추가 가입자 접두(`plmn.extra_msin_head` · 비면 그대로) — 난수 흐름은 위 한 번 그대로다(가입자 배치가 바뀌지 않게).
            # `imsi_mcc_mnc_info` 칸도 이 값에서 나가므로 규격 「IMSI 앞 7자」가 그대로 성립한다
            s.mcc_mnc = self.plmn.extra_of(s.mcc_mnc)
            s.imsi = synth_imsi(s.mcc_mnc, i)
            s.mdn = synth_mdn(i, s.mcc_mnc)
            s.imei = synth_imei(s.vendor, s.model, i)
            s.dcnr = "1" if rng.random() < share else "0"
            s.home_cell = homes[j]
            out.append(s)
        #: 추가 가입자 — 앞에서부터 `extra_n` 명을 쓴다. 값을 바꿔도 같은 사람이 남는다
        self.extra_subs = out
        self.extra_by_imsi = {s.imsi: j for j, s in enumerate(out)}
        #: 셀 인덱스 → 그 셀에 사는 추가 가입자 순번(오름차순 · `_extra_local` 이 `extra_n` 아래만 쓴다)
        self._extra_by_cell: dict[int, list[int]] = {}
        for j, s in enumerate(out):
            self._extra_by_cell.setdefault(s.home_cell, []).append(j)
        self.extra_n = 0
        #: 추가 호를 뽑는 난수 — 기존 호 추첨(`gen.rng`)과 섞지 않는다
        self._extra_rng = random.Random(rng.getrandbits(64))

    def _rng_pool(self) -> list[random.Random]:
        """추가 호가 닿을 수 있는 **모든 난수** — 생성기·어댑터의 속성을 한 겹(dict 값·작은 목록 원소는 두 겹) 훑는다.

        `base_lte_call` 하나가 `gen.rng`(셀·가입자 추첨) · 표본기(`samplers[*].rng`) · 어댑터의 분포 난수(`dist`) ·
        NR·절단 난수 · 장애 변형이 붙든 난수(같은 `gen.rng` 객체)를 두루 쓴다. 이름으로 고르면 하나를 빠뜨려도
        에러가 없이 U-Plane 이 어긋난다(에스터 21:05 · 둘째 분부터 행 수 +3%). 큰 목록(셀·가입자)은 건너뛴다 —
        거기에는 난수가 없다. 추가 호 전용 난수(`_extra_rng`)는 뺀다 — 그것은 흘러가야 한다"""
        out: dict[int, random.Random] = {}

        def take(v, depth: int) -> None:
            if isinstance(v, random.Random):
                out.setdefault(id(v), v)
            elif depth <= 0:
                return
            elif isinstance(v, dict):
                for x in list(v.values())[:200]:
                    take(x, depth - 1)
            elif isinstance(v, (list, tuple)):
                if len(v) <= 200:
                    for x in v:
                        take(x, depth - 1)
            elif hasattr(v, "__dict__") and not isinstance(v, type):
                for x in vars(v).values():
                    take(x, depth - 1)

        for root in (self.gen, self):
            for v in vars(root).values():
                take(v, 2)
        out.pop(id(self._extra_rng), None)
        return list(out.values())

    def _extra_local(self, cell, k: int, xr: random.Random):
        """그 셀(몫 `home_stay_share`)·주변(`Generator.near_cells`)에 사는 추가 가입자 — 기존 가입자의 `_sub_for` 와 같은
        모양이다. 머무는 셀을 껐거나, 찾아온 몫(장애 배율 · `Generator.visitor`)이거나, 주변에 쓰는 순번(``k`` 아래)의
        주민이 없으면 None(호출부가 전체에서 뽑는다). 난수는 추가 호 전용(``xr``)만 쓴다"""
        gen = self.gen
        if not gen.home_locality or gen.visitor(cell, xr):
            return None
        idx = gen.cell_index[cell.cell_key]
        by = self._extra_by_cell
        if xr.random() < gen.home_stay_share:
            mine = [j for j in by.get(idx, ()) if j < k]
            if mine:
                return self.extra_subs[mine[xr.randrange(len(mine))]]
        near = gen.near_cells(idx)
        for _ in range(4 if near else 0):
            mine = [j for j in by.get(near[xr.randrange(len(near))], ()) if j < k]
            if mine:
                return self.extra_subs[mine[xr.randrange(len(mine))]]
        mine = [j for j in by.get(idx, ()) if j < k]
        return self.extra_subs[mine[xr.randrange(len(mine))]] if mine else None

    def _extra_beat(self, slot_start: float, k: int):
        """이 분 ``[slot_start, slot_start + 60)`` 에 주기 기록을 낼 추가 가입자 순번(``k`` 아래 · 오름차순).

        사람마다 주기 ``p`` = ``extra_beat_sec`` 범위(기본 60~120초 · 12-09 부터 설정 60~60 = 분마다 1건), 위상 ``φ`` = 0~p 초를 IMSI 의 CRC 로 정한다 — 난수를 쓰지 않아 재시작·인원 변경에도
        같은 사람이 같은 박자다. 기록 시각은 절대 초 ``φ + n·p`` 이고 ``p ≥ 60`` 이라 한 분에 많아야 한 건이다"""
        import zlib

        import numpy as np
        if getattr(self, "_beat", None) is None or len(self._beat[0]) != len(self.extra_subs):
            h = np.array([zlib.crc32(s.imsi.encode()) for s in self.extra_subs], dtype=np.int64)
            # 주기 범위는 설정(`extra_beat_sec` · 12-09 사용자 「TAU 를 1분 이내에 한 번씩」 → 60~60). 60 아래로는 두지 않는다 —
            # 아래 계산이 한 분에 한 건만 꺼내므로 더 짧으면 그만큼 건수가 조용히 사라진다
            lo, hi = self.extra_beat_sec
            per = lo + (h % (hi - lo + 1))
            self._beat = (per, (h // 61) % per)
        per, ph = self._beat[0][:k], self._beat[1][:k]
        t0 = int(slot_start)
        n = -(-(t0 - ph) // per)                   # 올림 — t0 이상인 첫 박
        return np.nonzero(ph + n * per < t0 + 60)[0].tolist()

    def _mo_share(self) -> float:
        """실측 절차 분포에서 거는 쪽(3) ÷ (거는 쪽 3 + 받는 쪽 4) — 몰림으로 데려온 사람의 콜 절차(`extra_drafts`).
        분포에 둘 다 없으면 반반"""
        v = getattr(self, "_mo_share_v", None)
        if v is None:
            d = self.dist
            w = dict(zip([str(x) for x in d.call_types], d.call_type_w))
            a, b = float(w.get("3", 0) or 0), float(w.get("4", 0) or 0)
            v = self._mo_share_v = (a / (a + b)) if (a + b) > 0 else 0.5
        return v

    def set_extra_subs(self, n: int) -> int:
        """추가 가입자 수를 맞춘다 — 미리 만든 수(`extra_lte_max`)를 넘지 않는다. 적용된 값을 돌려준다.

        범위(최소 1만)는 UI·API 의 정책이다(`ui.status_api`) — 여기서는 0 도 받는다(시험·대조용)."""
        self.extra_n = max(0, min(int(n), len(self.extra_subs)))
        return self.extra_n

    # -- 분 단위 ---------------------------------------------------------

    def minute_of(self, ts: datetime) -> int:
        if self.anchor is None:
            raise RuntimeError("anchor 미설정")
        return int((ts - self.anchor).total_seconds() // 60)

    def _active(self, minute: int) -> list[Scenario]:
        """이 분에 걸리는 시나리오 + 대상 셀 캐시."""
        active = [sc for sc in self.gen.scenarios if sc.covers(minute)]
        for sc in active:
            sc.active_cells_cache = sc.active_cells(minute)  # type: ignore[attr-defined]
            # booster·shifter 는 서명에 분이 없다 — 국면을 보려면 여기서
            # 세워 둔다(`j-sc-24` 의 `shift_*`)
            sc._minute = minute
        return active

    def _mutator(self, minute: int, active: list[Scenario]):
        """계열·셀 자격을 판정해 뮤테이터를 거는 콜백.

        **시나리오 변형은 계열을 가린다.** `sc.series` 에 그 계열이 없으면
        건너뛴다 — `SC-05`(DNS)·`SC-06`(HTTP)·`SC-07`(Transport)이 각각 자기
        계열만 건드리도록 이미 선언돼 있고, 전 계열에 걸면 한 장애가 세 축을
        동시에 흔들어 원인 판정이 섞인다.

        **강도는 `intensity_for(series, …)` 로 받는다**(2026-10-22). 계열별
        시작 오프셋이 있는 시나리오(SC-21: transport 0분 → dns 2분)가 있고,
        오프셋이 없으면 `intensity()` 와 같은 값이다.
        """
        sel = [sc for sc in active if sc.kind in MUTATORS]
        if not sel:
            return None
        rng = self.gen.rng

        def mutate(series: str, rec, cell) -> None:
            for sc in sel:
                if series not in sc.series:
                    continue
                if sc.target.cell_keys and cell.cell_key not in sc.active_cells_cache:
                    continue
                sc._minute = minute     # SC-18 이 "5분 전 강도"를 본다
                MUTATORS[sc.kind](rec, sc, sc.intensity_for(series, minute),
                                  rng, cell)

        return mutate

    def _plan_mutator(self, minute: int, active: list[Scenario]):
        """U-Plane **세션 총량**에 거는 콜백 (`scenarios.PLAN_MUTATORS`).

        양(量) 필드를 분 레코드에서 고치면 `Traffic_Total_*` 의 누적이
        역전한다 — `session._plan` 단계에서만 바꾼다(V3 규칙 U-1·U-2).
        세션은 transport 계열이므로 자격 판정도 그 계열로 한다.
        """
        sel = [sc for sc in active
               if sc.kind in PLAN_MUTATORS and "transport" in sc.series]
        if not sel:
            return None
        rng = self.gen.rng

        def plan_mutate(cell, plan) -> None:
            for sc in sel:
                # 시작 셀로 거르지 않는 종류가 있다 — 효과가 전환 도착 셀에서 정해진다(`PLAN_ANY_START`)
                if (sc.target.cell_keys and sc.kind not in PLAN_ANY_START
                        and cell.cell_key not in sc.active_cells_cache):
                    continue
                sc._minute = minute
                PLAN_MUTATORS[sc.kind](
                    plan, sc, sc.intensity_for("transport", minute), rng, cell)

        return plan_mutate

    def _suppressor(self, minute: int, active: list[Scenario]):
        """호 **생성을 막는** 콜백 (`scenarios.SUPPRESSORS`) — SC-17 무호.

        mutator 로는 표현할 수 없다. 그 서명은 이미 만들어진 레코드를 받으므로
        "레코드를 안 만드는 것"을 적을 자리가 없고, `set_volume_pct` 는
        전역이라 셀·노드 단위가 아니다.
        """
        sel = [sc for sc in active if sc.kind in SUPPRESSORS]
        if not sel:
            return None
        rng = self.gen.rng

        def suppress(cell) -> bool:
            return any(SUPPRESSORS[sc.kind](sc, cell, sc.intensity(minute), rng)
                       for sc in sel)

        return suppress

    def _boost(self, minute: int, active: list[Scenario]) -> dict[str, float] | None:
        """셀 키 → 가중 배율 (`scenarios.BOOSTERS`) — `j-sc-24` 활성 가입자 증가.

        suppressor 의 대칭이다. 둘 다 "어느 셀에 호가 생기나"를 바꾸므로
        mutator(레코드를 고친다)로는 쓸 수 없다. 여러 장애가 같은 셀에 걸리면
        곱한다.
        """
        out: dict[str, float] = {}
        #: 몰림 계열 배율만(`FaultCfg.crowd_all_calls`) — 평소 호 상한 올리기와 추가 가입자 일반 호 늘리기가 본다
        crowd: dict[str, float] = {}
        on = _scenarios.FAULT.crowd_all_calls
        for sc in active:
            fn = BOOSTERS.get(sc.kind)
            if fn is None or not sc.target.cell_keys:
                continue
            f = fn(sc, sc.intensity(minute))
            for k in sc.active_cells_cache:
                out[k] = out.get(k, 1.0) * f
                if on and sc.kind in _scenarios.FAULT.crowd_all_kinds:
                    crowd[k] = crowd.get(k, 1.0) * f
        self.gen.crowd_boost = {k: v for k, v in crowd.items() if v > 1.0} or None
        return out or None

    def _relocator(self, minute: int, active: list[Scenario]):
        """정지 셀 → 이웃 셀 콜백 (`scenarios.RELOCATORS`) — `j-sc-27`.

        호(`records`)와 이어지는 세션(`SessionEngine.relocate`)이 **같은
        함수**를 쓴다. 따로 두면 새 호는 옮겨 가는데 열려 있던 세션은 죽은
        셀에서 계속 흘러, 정지 셀에 U-Plane 만 남는다.
        """
        sel = [sc for sc in active if sc.kind in RELOCATORS and sc.target.cell_keys]
        # **꺼진 소등 eNB 에 남은 세션도 떠난다**(`j-sc-24`). B 를 끄면 새 호는
        # 즉시 0 이지만 B 에서 열린 세션은 몇 분 더 흐른다 — 꺼진 기지국에
        # 사용자 트래픽이 남는다. 지금 켜져 있는 B 는 빼고, 나머지 소등 셀은
        # **그 B 자리의 A**(`ShiftCfg.home_of`)로 보낸다 — 여러 자리면 먼 역의 A 로 가면 안 된다.
        # A 가 생성 범위에 없으면 아무 데로도 보내지 않는다.
        lit = {sc.target.shift_to for sc in active
               if sc.kind == "capacity_shift" and shift_split(sc) > 0}
        cfg_s = _shift_cfg()
        dark: dict[str, str] = {c.cell_key: e for e, v in self.standby.items() if e not in lit for c in v}
        homes: dict[str, list[Cell]] = {}
        if dark:
            a_of = {e: cfg_s.home_of(e) for e in set(dark.values())}
            for c in self.cells:
                if c.enb_id in a_of.values():
                    homes.setdefault(c.enb_id, []).append(c)
            home_of_cell = {k: homes.get(a_of[e] or "") for k, e in dark.items()}
            home_of_cell = {k: v for k, v in home_of_cell.items() if v}
        else:
            home_of_cell = {}
        if not sel and not home_of_cell:
            return None
        by_key = self.gen.cell_by_key
        pools = {sc.id: [by_key[k] for k in sc.target.cell_keys if k in by_key]
                 for sc in sel}

        def relocate(cell):
            home = home_of_cell.get(cell.cell_key)
            if home:
                return home[zlib.crc32(cell.cell_key.encode()) % len(home)]
            for sc in sel:
                if cell.cell_key not in sc.active_cells_cache:
                    continue
                dst = RELOCATORS[sc.kind](sc, cell, sc.intensity(minute),
                                          pools[sc.id])
                if dst is not None:
                    return dst
            return None

        return relocate

    #: 2번 행사장(내부 23번)
    CROWD_KINDS = frozenset(("event_crowd",))

    def _crowd_now(self, minute: int, active: list[Scenario], suppress) -> list[tuple]:
        """이 분 행사장으로 **데려온 사람**의 호 `(가입자, 셀)` — 사람마다 그 분에 한 건(2026-11-26 사용자 답 11).

        「인파가 더 몰릴 뿐이야. 배수로 정하지 마 · 100명이 있다면 최소 30명」. 전에는 셀 추첨 배율(×1+2·강도)이었는데
        셀 추첨을 지나는 고정 경로 몫에만 먹어 낮 12시에 사람이 ×1.05~1.15 였다(F-632). 이제 사람 수로 정한다 —

        * **대상·인근 셀**(`_crowd_plan` 의 ``stay``): 직전 1분의 **원래 사람 수**(데려온 사람은 뺀다 · `_people_prev`) ×
          `crowd_add_share` × 강도를 올림한 만큼 명단 앞에서부터 그 셀에 둔다. 매 분 다시 재므로 「지금 있는 사람의 30%」가
          시간대를 따라간다(주입 직전 한 분으로 굳히면 그 분의 들쭉날쭉이 25분 내내 남았다 · 모의 101명 대 평소 118명).
          같은 사람이 매 분 같은 셀에 있다(머문다). 강도가 오르면 명단 뒤 사람이 더해진다.
        * **역에서 걸어오는 길**(``path``): 매 분 한 무리가 역 셀에서 출발해 분마다 길의 다음 셀로 옮긴다(같은 IMSI). 무리
          크기는 출발하는 분의 길 셀 평균 사람 수 × `crowd_path_share`(강도로 5~10%)를 확률 반올림한 값이고 걷는 동안
          그대로다(셀이 작으면 올림이 30% 를 넘겨 버린다). 걸음이 TA 경계를 넘으면 위치 갱신(TAU)을 한 건 낸다. 길 끝에
          닿은 무리는 행사장 사람에 섞인 것으로 보고 더 내지 않는다 — 행사장 사람 수는 위 몫이 정한다.

        **생성량은 그대로다** — 호출부가 이 수만큼 평소 호 추첨을 줄인다. 사람은 고정 가입자 풀에서 이 셀들에 살지 않는
        사람을 데려온다. 억제된 셀(무호 장애)에는 두지 않는다. 난수는 장애 ID 로 정한 것만 쓴다(공용 난수를 쓰지 않는다).
        """
        out: list[tuple] = []
        live: set[str] = set()
        cfg = self.fault
        prev = self._people_prev
        # 세션을 아직 한 분도 안 낸 상태(데몬 막 뜬 직후)면 비어 있다 — 그때는 호 낸 사람만큼(예전 방식)이다
        present = getattr(self, "_present_prev", None) or {}
        for sc in active:
            if sc.kind not in self.CROWD_KINDS or not sc.target.cell_keys:
                continue
            live.add(sc.id)
            plan = self._crowd.get(sc.id)
            if plan is None:
                plan = self._crowd[sc.id] = self._crowd_plan(sc)
            lvl = sc.intensity(minute)
            if lvl <= 0.0:
                continue
            take = plan["take"]
            # 가짜 객체(시험)에는 아래 둘이 없을 수 있다 — 없으면 「아직 못 쟀다」로 본다
            called = getattr(self, "_crowd_called", {}).setdefault(sc.id, set())
            q = getattr(self, "_crowd_yield", {}).get(sc.id) or 1.0
            called.clear()
            for k in plan["stay"]:
                cell = self.gen.cell_by_key.get(k)
                if cell is None or (suppress is not None and suppress(cell)):
                    continue
                # **머무는 사람과 호를 거는 사람을 나눈다**(2026-12-07 · 2번 F-827). 전에는 「직전 1분에 호를 낸 사람」만큼만
                # 데려와 매 분 같은 사람이 호를 걸었다. 그 셀에 실제로 있는(데이터를 쓰는) 사람은 그보다 훨씬 많아서 — F-827
                # 대상 14셀에 호 낸 사람 168명, 그중 한 셀만 체감 활성 가입자 분당 약 220명 — 사람이 평소의 ×1.35~1.6 에
                # 그쳤다(같은 셀 어제 같은 시각 대비 · 주입 전은 오늘·어제가 같았다). 그래서
                # * 머무는 사람 = 직전 1분에 세션을 낸 원래 사람(`_present_prev`) × 몫 × 강도 — 이 사람들이 그 셀에 있다
                # * 이 분 호를 거는 사람 = 지금처럼 직전 1분에 호를 낸 원래 사람 × 몫 × 강도 — 머무는 사람 중에서 돌아가며 건다
                # 원래 사람들과 같은 꼴(호는 가끔 · 세션이 이어진다)로 있게 되어 사람 · 호 · 세션이 함께 「몫만큼」 는다.
                # 생성량은 그대로다 — 호 수는 전과 같다. 새 값은 없다(몫 · 강도는 그대로)
                n = math.ceil(cfg.crowd_add_share * lvl * prev.get(k, 0))
                size = max(n, math.ceil(cfg.crowd_add_share * lvl * present.get(k, 0)))
                mine = plan["roster"][k]
                if len(mine) < size:
                    mine.extend(take(size - len(mine)))
                # **머무는 사람이 늘 데이터를 쓰게 한다 — 세션이 끊긴 사람만 이 분 새로 건다**(2026-12-07 · 로컬 F-654 ×1.23). 전에는
                # 직전 1분에 호를 낸 원래 사람 수(``n``)만큼 명단을 차례로 돌려 걸었다 — 호·세션 수는 원래 사람과 같았는데(하니스
                # 20분: 호 102 대 114 · 세션 246 대 256) 같은 사람이 앞 세션이 살아 있는 동안 또 걸어 세션이 몇 사람에게 겹쳤고,
                # **서로 다른 사람**이 덜 늘었다(원래 사람은 한 사람이 드물게 걸어 세션 하나가 곧 한 사람이다). 판정(셀 체감
                # `ACTIVE_SUBS`)은 사람을 센다. 그래서
                # * 머무는 사람 = ``size``(직전 1분 그 셀에 세션이 있던 원래 사람 × 몫 × 강도 · 위) — 바뀌지 않는다
                # * 이 분 호를 거는 사람 = 머무는 사람 중 **지금 그 셀에 세션이 없는 사람**만, 모자란 만큼(``size`` − 세션이 이어지는 사람)
                # 쉬는 사람이 모자라면 명단에 더 데려온다(같은 줄 · ``take``). 몫·강도는 그대로다 — 새 값이 없다. 생성량도 그대로다
                # (호출부가 이 호 수만큼 평소 호를 뺀다)
                busy = getattr(self, "_busy_prev", {}).get(k) or ()
                here = mine[:size]
                using = sum(1 for x in here if getattr(x, "imsi", x) in busy)
                # 호를 걸어도 세션이 안 생기는 사람이 있다(알림만 받는 절차 · DNS 실패 등) — 직전 1분 데려온 사람 호 중 세션이
                # 생긴 몫(잰 값 ``q``)으로 나눠 모자란 사람이 실제로 채워지게 한다. **한 분에 거는 호는 ``n / q`` 까지다** — 원래 사람이
                # 그 셀에서 거는 호와 같은 빠르기다. 모자란 사람을 한 분에 다 채우면 첫 분에 대상 셀 호가 수십 배로 튄다(호 수 불변 ·
                # 밤 시험 61). 그래서 사람은 세션 길이만큼 걸려 차오르고, 다 차면 끊긴 사람만 다시 건다
                need = min(math.ceil(max(0, size - using) / q), math.ceil(n / q))
                idle = [x for x in mine if getattr(x, "imsi", x) not in busy]
                if len(idle) < need:
                    more = take(need - len(idle))
                    mine.extend(more)
                    idle.extend(more)
                if idle and need:
                    at = ((minute - sc.start_minute) * need) % len(idle)
                    got = [idle[(at + i) % len(idle)] for i in range(min(need, len(idle)))]
                    out.extend((x, cell) for x in got)
                    called.update(getattr(x, "imsi", x) for x in got)
            path = plan["path"]
            if not path:
                continue
            rel = minute - sc.start_minute
            if rel not in plan["cohorts"]:
                lo, hi = cfg.crowd_path_share
                base = sum(prev.get(c.cell_key, 0) for c in path) / len(path)
                x = (lo + (hi - lo) * min(1.0, lvl)) * base
                n = int(x + random.Random(f"crowd:{sc.id}:{rel}").random())
                plan["cohorts"][rel] = take(n)
            for q in range(max(0, rel - len(path) + 1), rel + 1):
                cell = path[rel - q]
                if suppress is not None and suppress(cell):
                    continue
                walkers = plan["cohorts"].get(q, ())
                out.extend((sub, cell) for sub in walkers)
                # **TA 경계를 넘으면 위치 갱신(TAU) 한 건**(2026-11-26 케이 결정) — 걷는 사람(`Generator._advance_walkers`)과
                # 같은 규칙·같은 길(`tau_events` → 이 분 끝의 TAU 루프)이다. 새 기준값이 없다
                was = path[rel - q - 1] if rel - q >= 1 else None
                if was is not None and was.ta_list and cell.ta_list and was.ta_list != cell.ta_list:
                    for sub in walkers:
                        si = self.gen.sub_by_imsi.get(sub.imsi)
                        if si is not None:
                            self.gen.tau_events.append((si, was, cell))
        for gone in set(self._crowd) - live:
            del self._crowd[gone]
            self._crowd_called.pop(gone, None)
            self._crowd_yield.pop(gone, None)
        return out

    def _crowd_extra_now(self, minute: int, active: list[Scenario], suppress) -> dict[int, object]:
        """이 분 행사장에 와 있는 **추가 가입자** — 순번 → 행사장 셀(2026-12-07 케이 · 로컬 F-656 ×1.08).

        행사장 셀의 사람은 둘이다 — 데이터를 쓰는 기존 가입자(`_crowd_now` 가 데려온다)와 연결만 유지하며 1~2분에 TAU 한
        건을 내는 추가 가입자(`extra_drafts`). 판정(셀 체감 `ACTIVE_SUBS`)은 TAU 를 낸 사람도 센다(graphio `xp_agg._bake_cp`).
        `_crowd_now` 는 기존 가입자만 몫만큼 더해서, 추가 가입자가 대부분인 셀에서는 사람이 거의 늘지 않았다 — F-656
        有楽町 15셀: 호를 낸 원래 사람 5 · U-Plane 사람 약 10 · TAU 낸 추가 가입자 약 105 → 주입 중 ×1.08(F-654 ×1.28 도 같은 원인).

        그래서 추가 가입자도 같은 몫으로 데려온다 — 대상·인근 셀마다 **그 셀에 사는 추가 가입자 수**(쓰는 순번 `extra_n` 아래)
        × `crowd_add_share` × 강도를 올림한 만큼, 이 셀들에 살지 않는 추가 가입자를 장애 ID 로 섞은 줄 앞에서부터 그 셀에 둔다.
        데려온 사람은 **자기 박자 그대로** 집 셀 대신 행사장 셀에서 기록을 낸다 — 원래 주민과 같은 꼴이라 한 분에 보이는
        몫도 같다. **생성량은 그대로다**(기록이 집에서 행사장으로 옮길 뿐). 몫·강도는 `_crowd_now` 와 같은 값이다 — 새 값이 없다.
        억제된 셀(무호 장애)에는 두지 않는다(그 사람은 그 분 집에서 낸다).
        """
        k_max = getattr(self, "extra_n", 0)
        by = getattr(self, "_extra_by_cell", None)
        if not k_max or by is None:
            return {}
        out: dict[int, object] = {}
        gen = self.gen
        for sc in active:
            if sc.kind not in self.CROWD_KINDS:
                continue
            plan = self._crowd.get(sc.id)
            if not plan or not plan.get("stay"):
                continue
            lvl = sc.intensity(minute)
            if lvl <= 0.0:
                continue
            if "xroster" not in plan:
                here = {gen.cell_index[k] for k in plan["stay"] if k in gen.cell_index}
                here |= {gen.cell_index[c.cell_key] for c in plan.get("path", ()) if c.cell_key in gen.cell_index}
                pool = [j for j, s in enumerate(self.extra_subs) if s.home_cell not in here]
                random.Random(f"crowd-x:{sc.id}").shuffle(pool)
                plan["xpool"], plan["xroster"] = pool, {k: [] for k in plan["stay"]}
            pool = plan["xpool"]
            for k in plan["stay"]:
                cell = gen.cell_by_key.get(k)
                if cell is None or (suppress is not None and suppress(cell)):
                    continue
                idx = gen.cell_index.get(k)
                live = sum(1 for j in by.get(idx, ()) if j < k_max)
                size = math.ceil(self.fault.crowd_add_share * lvl * live)
                mine = plan["xroster"][k]
                # 쓰는 순번 밖(``extra_n`` 을 줄였다)은 건너뛰고 줄에서 앞에서부터 채운다 — 한 사람은 한 셀에만 쓴다
                while len([j for j in mine if j < k_max]) < size and pool:
                    j = pool.pop()
                    if j < k_max:
                        mine.append(j)
                for j in [j for j in mine if j < k_max][:size]:
                    out[j] = cell
        return out

    def _crowd_plan(self, sc: Scenario) -> dict:
        """행사장 계획 — 대상·인근 셀, 역에서 오는 길, 데려올 사람 줄. 장애 ID 로 정해 같은 주입이면 같다.

        * 인근 셀 — 대상 셀 중심에서 가까운 순으로 대상 eNB 밖 셀 `crowd_near_cells` 개(주입마다 그 범위에서 하나).
        * 길 — 자동 대상이 고른 역(`Target.station` · 역에서 3셀 이상 떨어진 행사장), 없으면 행사장 밖 셀이 있는 가장 가까운
          역의 셀에서 행사장 쪽으로 잇는다(`faults.walk_path` — 대상 고르기와 같은 함수). 한 분에 한 걸음이다.
        * 사람 줄 — 고정 가입자 중 이 셀들에 살지 않는 사람을 장애 ID 로 섞은 줄. 필요할 때 앞에서부터 꺼낸다(``take``) —
          한 사람은 한 자리(한 셀 또는 한 무리)에만 쓴다. 줄이 다 떨어지면 더 데려오지 않는다.
        """
        from . import faults as _faults

        gen = self.gen
        by_key = gen.cell_by_key
        venue = [by_key[k] for k in sorted(sc.target.cell_keys) if k in by_key and by_key[k].latitude is not None]
        plan: dict = {"stay": [], "roster": {}, "path": [], "cohorts": {}, "take": lambda n: [],
                      "venue": [], "near": [], "station": None}
        if not venue:
            return plan
        rng = random.Random(f"crowd:{sc.id}")
        vy = sum(c.latitude for c in venue) / len(venue)
        vx = sum(c.longitude for c in venue) / len(venue)
        kx = math.cos(math.radians(vy))

        def to_v(c) -> float:
            return math.hypot((c.latitude - vy) * 111_320.0, (c.longitude - vx) * 111_320.0 * kx)

        venbs = {c.enb_id for c in venue}
        mapped = [c for c in gen.cells if c.latitude is not None and c.longitude is not None]
        # 길은 **행사장만** 도착·건너뜀으로 본다 — 대상 고르기(`faults._venue_off_station`)와 같은 인자라야 고를 때 3셀이던
        # 길이 여기서도 3셀이다(인근 셀까지 도착으로 보면 2셀로 줄었다 · 11-26 모의). 인근 셀은 길을 정한 뒤 길 밖에서 고른다
        skeys = {c.cell_key for c in venue}
        # 길 — 자동 대상이 고른 역(`Target.station`), 없으면 행사장 밖 셀이 있는 가장 가까운 역에서 `faults.walk_path`
        station = getattr(sc.target, "station", None)
        if station is None or station not in _faults.STATION_CELLS:
            station, best = None, None
            for sid in sorted(_faults.STATION_CELLS):
                mine = [by_key[k] for k in sorted(_faults.STATION_CELLS[sid]) if k in by_key and by_key[k].latitude is not None]
                if not mine or _faults.station_start(mine, skeys) is None:
                    continue
                cy = sum(c.latitude for c in mine) / len(mine)
                cx = sum(c.longitude for c in mine) / len(mine)
                d = math.hypot((cy - vy) * 111_320.0, (cx - vx) * 111_320.0 * kx)
                if best is None or d < best:
                    station, best = sid, d
        path: list = []
        if station is not None:
            mine = [by_key[k] for k in sorted(_faults.STATION_CELLS[station]) if k in by_key and by_key[k].latitude is not None]
            start = _faults.station_start(mine, skeys)
            if start is not None:
                path = _faults.walk_path(gen.cells, start, (vy, vx), venue, skeys)
        on_path = {c.cell_key for c in path}
        lo, hi = self.fault.crowd_near_cells
        near = sorted((c for c in mapped if c.enb_id not in venbs and c.cell_key not in on_path),
                      key=lambda c: (to_v(c), c.cell_key))[:rng.randint(lo, hi)]
        stay = venue + near
        here = {gen.cell_index[c.cell_key] for c in stay + path}
        pool = [i for i in (gen._fixed or range(len(gen.subs))) if gen.subs[i].home_cell not in here]
        rng.shuffle(pool)
        it = iter(pool)

        def take(n: int) -> list:
            return [gen.subs[i] for i, _ in zip(it, range(max(0, n)))]

        prev = self._people_prev
        print(f"  · 행사장 인파 {sc.id} — 대상 {len(venue)}셀(직전 사람 {sum(prev.get(c.cell_key, 0) for c in venue)}) · 인근 "
              f"{len(near)}셀(직전 {sum(prev.get(c.cell_key, 0) for c in near)}) · 역 "
              f"{_faults.STATION_NAMES.get(station, station)} 길 {len(path)}셀(직전 {sum(prev.get(c.cell_key, 0) for c in path)})",
              flush=True)
        # 대상·인근 셀 목록 — 판정과 대조할 때 쓴다(2026-12-07 · 로컬 F-654 대상 셀을 찾지 못했다)
        print(f"    대상 셀 {','.join(c.cell_key for c in venue)} · 인근 셀 {','.join(c.cell_key for c in near) or '없음'}", flush=True)
        plan.update(stay=[c.cell_key for c in stay], roster={c.cell_key: [] for c in stay}, path=path, take=take,
                    venue=[c.cell_key for c in venue], near=[c.cell_key for c in near], station=station)
        return plan

    def _floor_drafts(self, minute: int, active: list[Scenario], landed,
                      suppress, ts, slot_start, force_ct: dict | None = None):
        """장애 대상 셀마다 **판정 하한까지 모자란 호**를 낸다.

        대상이 `floor_max_cells` 를 넘으면 걸지 않는다(장비 전체 대상).
        억제된 셀(무호 장애)에는 채우지 않는다 — 꺼진 셀에 호를 만들면 장애가
        지워진다. 가입자는 고정 그룹에서 뽑는다 — 이동 그룹에서 뽑으면 그
        사람의 궤적 밖 셀에 호가 생긴다.
        """
        gen, cfg = self.gen, self.fault
        by_key = gen.cell_by_key
        pool = gen._fixed or range(len(gen.subs))
        done: set[str] = set()
        for sc in active:
            sa_only = sc.kind in cfg.floor_sa_kinds
            if sa_only and self._dcnr_pool is None:
                self._dcnr_pool = [i for i in pool if gen.subs[i].dcnr == "1"]
            if sc.kind == "natural_disaster":
                # **자연재해는 하한을 채우지 않는다**(2026-11-05 · F-111 · 케이 (가)). 하한은 대상 셀을
                # 셀당 8호까지 채워 국소 25셀을 평소 14호 → 200호로 올렸다 — 폭주가 끝난 "다운만"
                # 국면도 평소의 14배로 남아 이 시나리오의 모양(급증 → 평시 복귀)을 지운다. 또 넓은
                # 지역(80셀)은 `floor_max_cells` 를 넘어 하한이 안 걸려 국소·넓은 지역의 모양이 갈린다.
                # 표본은 폭주 자체와 정지 eNB 의 0호가 준다. 옛 `earthquake` 는 과거 기록 재현을 위해 그대로다
                continue
            if sc.kind == "sa_fallback":
                # **17번 SA 폴백도 하한을 채우지 않는다**(2026-11-05 · F-115 · 케이). 이 시나리오의 신호는
                # **단말 구성의 변화**(N-01 · 5G 능력 단말 비중)다. 하한이 대상 25셀을 평소 6.3호 → 200호로
                # 채워 넘어온 단말 몇 명의 레코드가 평소 구성의 호에 묻혔다 — `dcnr=1` 비중이 지역 밖과
                # 같아졌다(리오 실측 29.9% 대 29.8%). 셀당 호를 맞추는 장치와 구성비 신호는 함께 못 간다
                continue
            if sc.kind == "nsa_nr_leg":
                # **5G 접속 불량(화면 23번)도 하한을 채우지 않는다**(2026-12-03 · F-674 · 동구 조사 · 케이). 하한이 대상 10셀에
                # 5G 단말의 데이터 호를 채워(아래 `NR_TRY_FLOOR_KINDS` · 11-26 F-638) 장애 동안 호가 평소의 6배가 됐다
                # (51 → 366). 늘어난 호 일부에 NR 이 붙어 붙은 호의 **수**는 평소와 같게 남았고(분당 8.2 → 8.5), graphio
                # R-33 이 그것을 SA 폴백(화면 13번 · 「5G 단말만 넘어왔다」)으로 읽고 물러났다 — 22:49 정답이 22:51 에 원인
                # 미정으로 뒤집혔다. 5G 단말이 몰려오는 것은 13번의 서명이지 이 장애의 것이 아니다 — 13번(`sa_fallback`)이
                # 하한을 끈 것과 같은 이유다. 평소 대상 셀 5G 단말 호가 6분에 418건으로 판정 최소 표본의 10배다
                continue
            if sc.kind == "event_crowd":
                # **23번도 하한을 채우지 않는다**(2026-11-21 · F-490·F-491). 크기는 데려온 사람(`_crowd_now` · 11-26 전에는 `_event_crowd_load` 사람 3배)
                # 하나가 정한다. 옛 하한 셀당 120호(업링크 혼잡 시절 서버 2곳 표본용)가 평소 셀당 약 7호를
                # 대신해 행사장 셀 3개의 사람이 77배·세션이 85배가 됐고, 그 셀들이 구 세션의 3분의 1을 먹어
                # 新宿区 전체 내려받기 속도(U-15 · 1,039셀)가 떨어져 보였다
                continue
            if sc.kind == "capacity_shift" and not getattr(sc.target, "shift_to", None):
                # **매일 같은 시각 부하(B 없음)도 하한을 채우지 않는다**(2026-11-22 · F-523 · 사용자 (가)). 크기는
                # `_capacity_shift_load`(평소 호의 `congestion_load` 배) 하나가 정한다 — 23번과 같은 모양. 하한(셀당
                # 8호 × 21셀 ≈ 168호)이 대상 셀 호를 평소 42 → 176으로 채워, 혼잡을 겪는 사람이 가입자 풀과 무관하게
                # 약 115명으로 고정됐다. 풀을 3만+5만 → 10만+8만으로 키우자 동네 사람만 늘어 그 몫(Q-11 불량 ÷ 활성)이
                # 하한 5% 아래로 묽어졌다(F-511 5.45% → F-523 4.73% · 동구 실측). 배율에만 맡기면 몫이 풀·생성량을 따라
                # 같이 움직인다. B 가 있는 증설 재현(`shift_to`)은 그대로 둔다 — B 개통 뒤 꼬리 처리(아래)가 하한 호를 전제로 한다
                continue
            if sc.kind == "ran_congestion":
                # **14번도 하한을 채우지 않는다**(2026-11-05 · F-129). 원래 있던 사람이 나빠지는 장애라
                # 호를 늘리지 않는다. 하한이 대상 8셀을 평소 분당 4호 → 60호로 채워 고유 가입자가
                # 약 8배가 됐다 — 판정 단위가 메시·정목이라 셀 표본을 채울 이유도 없다.
                # 2026-11-23 결정 3 부터 사람은 늘리지만(`scenarios._ran_congestion_load` · `congestion_load` 배) 그것은
                # 셀 추첨 비중이고 하한이 아니다 — 23번·매일 부하와 같은 모양이다
                continue
            keys = sc.target.cell_keys
            if not keys or len(keys) > cfg.floor_max_cells:
                continue
            want = cfg.floor_by_kind.get(sc.kind, cfg.floor_per_cell) * visible_level(sc, minute)
            if sc.kind in cfg.floor_moved_kinds:
                want *= self._moved_scale
            for k in sorted(sc.active_cells_cache):
                cell = by_key.get(k)
                if cell is None or k in done:
                    continue
                done.add(k)                     # 두 장애가 같은 셀이면 한 번만
                if suppress is not None and suppress(cell):
                    # 무호 장애 셀은 꼬리도 걸지 않는다 — 복구 뒤 호가 돌아오는
                    # 모양이 그 장애의 서명이다
                    self._floor_last.pop(k, None)
                    continue
                if sa_only:
                    # 호 수가 아니라 **5G 단말 표본**을 채운다 — 평소 호에서 옮겨 오고(`_sa_floor_calls`)
                    # 일반 호를 끼우지 않는다. NR 시각은 `_nr_fields` 가 평소 규칙대로 붙이고, 붙은 호만 SA 다. 안 붙은 호는
                    # LTE 로 세어진다. 끝나면 단말이 떠난 것이라 꼬리를 남기지 않는다 — 일반 호로 거두면
                    # 끝난 뒤 그 셀의 LTE 만 는다
                    self._floor_last.pop(k, None)
                    sa_pool = self._dcnr_pool or pool
                    for _ in range(int(want + gen.rng.random())):
                        sub = gen.subs[sa_pool[gen.rng.randrange(len(sa_pool))]]
                        yield gen.base_lte_call(ts, slot_start, at=(sub, cell))
                    continue
                if sc.kind in cfg.floor_moved_kinds:
                    # 옮겨 온 호다 — 꼬리는 전국 호에 더해지고, 하한이 커서 2시간을 끌며 그 뒤 주입을
                    # 막는다. 군중이 흩어지는 모양은 계단 마지막 구간이 이미 그린다
                    self._floor_last.pop(k, None)
                elif sc.kind == "capacity_shift" and shift_split(sc) > 0:
                    # **B 가 켜진 뒤에는 꼬리를 남기지 않는다.** 하한 호의 60% 는 B 로 가서 A 는 이미
                    # 평시 수준이고 놓아도 계단이 없다. 남기면 B 가 꺼진 뒤 셀당 8호 꼬리가 모두 A 에
                    # 떨어져 평시의 3배로 뛰었다(F-152 · 17:29 80건 · 평시 22건)
                    self._floor_last.pop(k, None)
                else:
                    self._floor_last[k] = (minute, want, _fault_no(sc.id))
                need = int(want + gen.rng.random()) - landed[k]
                nr_try = sc.kind in self.NR_TRY_FLOOR_KINDS
                if nr_try and self._dcnr_pool is None:
                    self._dcnr_pool = [i for i in pool if gen.subs[i].dcnr == "1"]
                for _ in range(max(0, need)):
                    if nr_try:
                        # **5G 를 붙이려는 데이터 호**로 채운다(2026-11-26 · 23번 F-638). 아무 단말·아무 절차로 채우면
                        # 5G 단말 호(분모)만 늘고 NR 을 붙일 호는 분당 0~5건이라 NR 레그 연결률(N-02)이 떨어진 것이
                        # 보이지 않았다. 하한 크기는 그대로 — 사람만 5G 능력 단말, 절차만 NR 이 붙는 데이터 절차다
                        dp = self._dcnr_pool or pool
                        sub = gen.subs[dp[gen.rng.randrange(len(dp))]]
                        rec, c2 = gen.base_lte_call(ts, slot_start, at=(sub, cell))
                        if force_ct is not None:
                            force_ct[id(rec)] = self.NR_TRY_CALL_TYPE
                        yield rec, c2
                        continue
                    sub = gen.subs[pool[gen.rng.randrange(len(pool))]]
                    yield gen.base_lte_call(ts, slot_start, at=(sub, cell))
        yield from self._floor_tail(minute, done, landed, suppress, ts, slot_start)

    def floor_tail_until(self) -> dict[str, str]:
        """fault 별 **하한 꼬리가 끝나는 시각** — `{"66": "2026-11-02 15:31"}`.

        꼬리는 이 프로세스의 메모리 상태라 UI 가 직접 볼 수 없다. 데몬이 틱마다
        이것을 `CM_DATAGEN_CONFIG.floor_tail` 에 쓰고 `/api/faults` 가 읽는다
        (2026-11-02 · 카드 15). 재시작하면 비어 있다 — 그것이 사실이다(꼬리가 사라졌다).

        **진행 중인 장애는 계획된 끝 분까지 간다고 보고 센다**(2026-11-11). 전에는 "지금 끝나면"의
        시각이라 주입 직후에 찍힌 값이 주입 끝보다 앞섰다(F-286 · 75분 주입에 `tail_until` 16:13, 끝 16:29).
        화면은 이 값을 "같은 셀을 다시 노려도 되는 시각"으로 쓰므로 끝 전 시각은 틀린 안내다. 끝 분의 하한은
        그 분의 `visible_level` 로 다시 잰다(끝 3분 램프다운 kind 는 끝 분 하한이 작아 꼬리가 짧다). 중간에
        취소되면 활성 목록에서 빠져 실제 마지막 분 기준으로 돌아간다. 24번은 넣지 않는다 — `visible_level`
        이 그 시나리오의 국면 상태(`_minute`)를 바꾸고, B 가 켜지면 꼬리를 남기지 않는다
        """
        if self.anchor is None:
            return {}
        cfg = self.fault
        running = {_fault_no(sc.id): sc for sc in (getattr(self.gen, "scenarios", None) or ())
                   if _fault_no(sc.id) is not None and sc.kind != "capacity_shift"}
        last_by: dict[int, int] = {}
        for last, peak, fid in self._floor_last.values():
            if fid is not None:
                end = last + self._tail_len(peak)
                sc = running.get(fid)
                fin = sc.start_minute + sc.duration - 1 if sc is not None else last
                if fin > last:
                    w = cfg.floor_by_kind.get(sc.kind, cfg.floor_per_cell) * visible_level(sc, fin)
                    end = max(end, fin + self._tail_len(w))
                last_by[fid] = max(end, last_by.get(fid, end))
        # 끝 분 + 1 이 "다시 같은 셀을 노려도 되는" 시각이다
        return {str(fid): (self.anchor + timedelta(minutes=last + 1))
                .strftime("%Y-%m-%d %H:%M")
                for fid, last in sorted(last_by.items())}

    def _tail_len(self, peak: float) -> int:
        """하한 꼬리가 몇 분 가나 — 초과분 `peak·0.5^(t/h)` 가 ε 아래로 내려오는 t.

        `floor_tail_min` 은 안전 상한이다(11-03 재설계).
        """
        cfg = self.fault
        if peak <= cfg.floor_tail_eps:
            return 0
        h = max(cfg.floor_tail_half_min, 1e-9)
        return min(int(cfg.floor_tail_min),
                   math.ceil(h * math.log2(peak / max(cfg.floor_tail_eps, 1e-9))))

    def _sa_floor_calls(self, minute: int, active: list[Scenario]) -> int:
        """이 분에 `floor_sa_kinds` 가 낼 호 수의 기대값 — 평소 호 추첨에서 그만큼 뺀다."""
        cfg = self.fault
        n = 0.0
        for sc in active:
            keys = sc.target.cell_keys
            if sc.kind in cfg.floor_sa_kinds and keys and len(keys) <= cfg.floor_max_cells:
                n += (cfg.floor_by_kind.get(sc.kind, cfg.floor_per_cell) * visible_level(sc, minute)
                      * len(sc.active_cells_cache))
        return int(n)

    def _moved_floor_calls(self, minute: int, active: list[Scenario], n_calls: int) -> int:
        """이 분에 `floor_moved_kinds` 가 옮겨 올 호 수 — 평소 호 추첨에서 그만큼 뺀다.

        전국 호의 `floor_moved_share` 를 넘으면 하한을 그 몫으로 줄인다(`_moved_scale`). 야간에는 전국
        호가 곡선으로 줄어 그대로 옮기면 다른 셀이 비고, 없는 트래픽 소멸이 된다.
        """
        cfg = self.fault
        want = sum(cfg.floor_by_kind.get(sc.kind, cfg.floor_per_cell) * visible_level(sc, minute)
                   * len(sc.active_cells_cache) for sc in active
                   if sc.kind in cfg.floor_moved_kinds and sc.target.cell_keys
                   and len(sc.target.cell_keys) <= cfg.floor_max_cells)
        self._moved_scale = min(1.0, cfg.floor_moved_share * n_calls / want) if want else 1.0
        return int(want * self._moved_scale)

    def _floor_tail(self, minute: int, done: set[str], landed, suppress,
                    ts, slot_start):
        """장애가 끝난 셀의 하한을 **평시 위 초과분으로 천천히 거둔다**.

        2026-11-02 판(카드 15)은 반감기 2분으로 셀당 1호까지 내려와 그 수준을
        붙들다 40분째 한 번에 놓았다. 놓는 순간 eNB 호율이 계단으로 꺾이고
        graphio D4 가 무호 구간을 소등으로 읽었다(11-03 C-01 201건).

        11-03 재설계: 꼬리 동안은 **모자란 만큼 채우지 않고 초과분만 얹는다**
        (`landed` 를 빼지 않는다). 채우는 식이면 평시 호가 0 인 분마다 메워
        실제 호율이 평시보다 높게 남고, 놓는 순간 다시 계단이 생긴다.
        초과분 `peak·0.5^(t/h)` 이 `floor_tail_eps` 아래로 내려오면 놓는다 —
        놓는 계단이 ε 이하다. 장애 중 회복 구간은 `visible_level` 이 강도
        (`ramp_out`)를 따라 이미 내려 둔다.

        더 만든 호는 장애가 걸리지 않은 **평시 호**다. 끝난 시나리오는
        `active` 에 없어 뮤테이터가 붙지 않는다.
        """
        gen, cfg = self.gen, self.fault
        by_key = gen.cell_by_key
        pool = gen._fixed or range(len(gen.subs))
        h = max(cfg.floor_tail_half_min, 1e-9)
        for k, (last, peak, _fid) in sorted(self._floor_last.items()):
            if k in done:
                continue
            t = minute - last
            if t <= 0:
                continue
            extra = peak * 0.5 ** (t / h)
            if extra < cfg.floor_tail_eps or t > cfg.floor_tail_min:
                del self._floor_last[k]
                continue
            cell = by_key.get(k)
            if cell is None or (suppress is not None and suppress(cell)):
                continue
            for _ in range(int(extra + gen.rng.random())):
                sub = gen.subs[pool[gen.rng.randrange(len(pool))]]
                yield gen.base_lte_call(ts, slot_start, at=(sub, cell))

    def _shifter(self, minute: int, active: list[Scenario]):
        """A 셀로 뽑힌 호 → 소등 eNB(B) 셀 콜백 — `j-sc-24` 부하 이동.

        `_relocator` 와 비슷하지만 **세션에는 걸지 않는다.** 그쪽은 "셀이
        죽었다"를 뜻해 열려 있던 세션까지 옮기고 분마다 다시 묻는다 — 살아
        있는 A 에 그 콜백을 쓰면 확률이 분마다 겹쳐 A 의 세션이 거의 다 B 로
        간다. 새 호만 나누면 그 호에서 파생되는 새 세션이 B 에서 열리고,
        A 에 열려 있던 세션은 자연히 끝난다.
        """
        sel = [sc for sc in active
               if sc.kind == "capacity_shift" and sc.target.shift_to
               and self.standby.get(sc.target.shift_to) and shift_split(sc) > 0]
        if not sel:
            return None
        rng = self.gen.rng

        def shift(cell):
            for sc in sel:
                if cell.cell_key in sc.active_cells_cache and rng.random() < shift_split(sc):
                    pool = self.standby[sc.target.shift_to]
                    return pool[rng.randrange(len(pool))]
            return None

        return shift

    def reassign_nodes(self, spec: dict | None) -> dict:
        """장비 재배정 — ``{"SGW": {"0015": "0103"}, ...}``. 적용 결과를 돌려준다.

        ## 총량은 그대로고 쏠림만 만든다

        호 수를 건드리지 않는다. 셀이 어느 노드를 거쳤다고 **기록하는지**만
        바꾸므로 분당 생성량은 유지되고, 비운 노드의 구간이 0 이 되면서 받은
        노드로 몰린다 — "장애는 아닌데 한쪽으로 몰린 것처럼" 이 그 모양이다
        (2026-10-15 사람 요청).

        **장비를 지우거나 만들지 않는다.** UI 가 "장비 추가·삭제는 미지원 —
        셀 재배정 설계가 선행되어야 한다"고 적어 둔 것은 **토폴로지 변경**
        이야기이고, 이미 있는 장비 사이에서 셀을 옮기는 것은 그 설계가 필요
        없다. 레코드 생성이 매번 `cell.sgw_id` 를 다시 읽기 때문이다
        (`generator._c_plane`·`session._emit`).

        ## 마스터(`CL_CELL_MAP`)는 건드리지 않는다

        메모리상 셀만 바꾼다. 그래서 **구성정보는 A 인데 관측은 B** 가 되는데,
        graphio 가 경로를 구성이 아니라 **관측된 호**에서 얻으므로
        (`PM_LINK_CELL_NODE_1M`) 화면은 재배정된 대로 그린다. 마스터를 고치면
        되돌릴 수 없고, PoC 에서 원하는 것은 일시적 쏠림이다.

        ``spec`` 이 비면 **원래 배치로 되돌린다** — 기동 시 스냅숏을 떠 둔다.
        """
        if self._nodes0 is None:                    # 최초 1회 원본 보관
            self._nodes0 = {c.cell_key: (c.mme_id, c.sgw_id, c.pgw_id)
                            for c in self.cells}
        # 항상 원본에서 다시 적용한다 — 누적하면 A→B→C 가 되어 되돌릴 수 없고,
        # 같은 spec 을 두 번 주면 결과가 달라진다.
        for c in self.cells:
            c.mme_id, c.sgw_id, c.pgw_id = self._nodes0[c.cell_key]
        moved: dict[str, int] = {}
        for kind, pairs in (spec or {}).items():
            attr = {"MME": "mme_id", "SGW": "sgw_id", "PGW": "pgw_id"}.get(
                str(kind).upper())
            if not attr:
                continue
            for src, dst in (pairs or {}).items():
                n = 0
                for c in self.cells:
                    # **문자열로 비교한다.** 노드 ID 는 `'0015'` 꼴 0채움이고
                    # 숫자로 접으면 `'0015'` 와 `'15'` 가 섞인다.
                    if str(getattr(c, attr)) == str(src):
                        setattr(c, attr, type(getattr(c, attr))(dst))
                        n += 1
                if n:
                    moved[f"{kind}:{src}→{dst}"] = n
        self._reassign = dict(spec or {})
        return moved

    def reassign_spec(self) -> dict:
        """지금 적용된 재배정. UI·로그가 인용한다."""
        return dict(self._reassign)

    def set_volume_pct(self, pct: float) -> float:
        """생성량을 기준의 ``pct`` %로 맞춘다. 적용된 값을 돌려준다.

        ## 왜 요율 dict 수정만으로는 부족한가

        `Generator._volume()` 은 매 분 `self.rates` 를 다시 읽으므로 C-Plane
        호 수는 dict 를 제자리에서 고치면 바로 따라온다. **그런데 U-Plane 은
        줄지 않는다** — `SessionEngine.session_lambda()` 가
        ``sessions_peak / n_calls`` 로 **호당** 세션 수를 내므로, 호가 줄면
        호당 세션이 늘어 분당 세션 총량이 그대로 유지된다. 그래서
        `sessions_peak` 도 함께 줄인다.

        **비율 계수는 건드리지 않는다.** `p_dns`·`http_per_session` 은
        `rates.dns / rates.transport` 꼴이라 분자·분모에 같은 비율을 곱하면
        값이 변하지 않는다 — 다시 계산하면 반올림만 흔들린다.

        **생성기를 다시 만들지 않는다.** `SessionEngine` 이 활성 세션을 분
        사이에 들고 있어서 새로 만들면 세션이 끊기고 종료 레코드가 나오지
        않는다(`self.sessions` 주석). 요율만 갈아 끼우면 다음 분부터 반영된다.

        0% 도 받는다 — "만들지 않는다"는 뜻이고 `_volume()` 이 0 을 돌려준다.
        그 구간은 **비어 있고 그것이 사실이다**(불변규칙 4: 0 으로 채우지
        않는다). 다만 `enabled=false` 와는 다르다 — 그쪽은 틱 자체를 건너뛴다.
        """
        # **상한을 두지 않는다.** 0~100 은 UI·API 의 정책이고(`ui.api_set_settings`
        # 가 거부한다) 이 메서드는 비율을 받아 적용하는 일만 한다 — `capacity`
        # 측정이 200%·400% 를 재야 하는데, 여기서 100 으로 자르면 **같은 값을
        # 다른 배수로 측정하고 그 결과로 기울기를 외삽한다.** 실제로 그렇게
        # 7,362% 라는 엉뚱한 한계가 나왔다(2026-10-15).
        pct = max(0.0, float(pct))
        for s, base in self._base_rates.items():
            if s in self.gen.rates:
                self.gen.rates[s] = max(0, int(round(base * pct / 100.0)))
        tp = self._base_rates.get("transport", 0)
        if tp:
            # `max(1, ...)` 은 `SessionEngine.__init__` 과 같은 규칙이다 —
            # 0 이면 나눗셈이 깨진다. 0% 에서는 호 자체가 없어 무해하다.
            self.sessions.sessions_peak = max(1, int(round(tp * pct / 100.0)))
        self._volume_pct = pct
        return pct

    def volume_pct(self) -> float:
        """현재 적용된 비율(%). 로그·UI 가 인용한다."""
        return self._volume_pct

    def set_blocked(self, series: Iterable[str] | None) -> frozenset[str]:
        """계열을 끊는다. 적용된 집합을 돌려준다.

        **요율을 0 으로 누르지 않는다.** 그러면 `set_volume_pct` 가 기준값
        (`_base_rates`)을 다시 곱해 되살리고, 더 나쁜 것은 "이 환경은 그 계열을
        원래 안 만든다"(요율 0)와 "지금 일부러 끊었다"가 **구분되지 않는다** —
        화면이 경고를 띄울 근거가 사라진다(불변규칙 17 의 취지).

        `lte_call` 을 끊으면 **U-Plane 도 함께 멈춘다.** 세션이 성공 호에서
        파생되므로(설계 §1.1) 호가 없으면 열 세션이 없다. 숨기지 않고 화면이
        그렇게 적는다 — 조용히 넷이 다 비면 "생성기가 죽었다"로 읽힌다.

        끊긴 계열은 **파일을 만들지 않는다.** 빈 Parquet 를 쓰면 집계가 0행을
        "값이 0" 으로 읽을 자리가 생긴다(불변규칙 4).
        """
        want = frozenset(str(x) for x in (series or ()) if str(x))
        bad = want - set(BLOCKABLE_SERIES)
        if bad:
            raise ValueError(f"끊을 수 없는 계열이다: {sorted(bad)}")
        self._blocked = want
        return want

    def blocked(self) -> frozenset[str]:
        """지금 끊어 둔 계열. 화면·로그가 인용한다."""
        return self._blocked

    def set_diurnal(self, on: bool) -> bool:
        """시간대 곡선 on/off. 적용값을 돌려준다.

        **플래그가 하나다.** `Generator.diurnal` 이 레코드 개수(`_volume`) ·
        레코드당 바이트(`_traffic_scale`) · 호당 세션 수
        (`SessionEngine.session_lambda`) 세 자리를 함께 가린다 — 따로 두면
        한쪽만 꺼져 총 트래픽 배수가 설계(4배)와 조용히 달라진다.

        끄면 **모든 시각이 피크(19시)와 같아진다.** 배율 1.0 이 기준이므로
        평탄화는 저점을 끌어올리는 쪽이다 — 야간에도 주간 수준이 나온다.

        **끄면 균등 모드도 함께 켠다** (2026-11-04 사용자 결정). 전에는 생성량만 평탄해지고
        시간대별 그룹 비율(`mobility.hourly` — 07~09시 호의 50% 지하철)은 그대로라, 출근
        시각에 노선 88셀이 전국 시도의 절반을 받았다(apn3 F-104 야마노테선 모양). 끄면
        그룹·이동 없이 **전체 eNB 에 골고루**(`Generator.flat_mode` · eNB 균등 추첨)다.
        장애 주입의 셀 배율(`set_weight_boost`)은 그 위에 그대로 걸린다.
        """
        self.gen.diurnal = bool(on)
        self.gen.flat_mode = not self.gen.diurnal
        self.gen.refresh_weights()
        return self.gen.diurnal

    def set_virtual_offset(self, sec: float) -> float:
        """가상 시각 오프셋(초) — 곡선 켬일 때 곡선·그룹 비율이 보는 시각만 옮긴다. 적용값을 돌려준다.

        **레코드 시각은 실제 시각 그대로다**(`Generator.curve_time`). 하루를 넘는 값은 접는다.
        """
        sec = float(sec or 0.0) % 86400.0
        if sec > 43200.0:
            sec -= 86400.0                     # ±12시간으로 — 화면 표시와 같은 뜻
        self.gen.virtual_offset = sec
        return sec

    def diurnal(self) -> bool:
        """시간대 곡선이 켜져 있나."""
        return bool(self.gen.diurnal)

    def _seat_mobility(self, mb: "Mobility", seed: int) -> None:
        """경로를 깔고 가입자를 태운다. **끄기가 기본이다.**

        `routes_file` 이 있으면 그것을 읽고, 없으면 `count` 개를 자동 생성한다.
        둘 다 없으면 아무것도 하지 않는다 — 그때 전환은 `Topology.pick` 의
        추첨이고, 경로가 없던 때와 같다.

        **파일이 있는데 읽히지 않으면 멈춘다.** 조용히 자동 생성으로 넘어가면
        "노선을 정의했는데 그 구간이 데이터에 없다"가 되고 원인이 경로 파일의
        오타다.
        """
        rng = random.Random(seed + 7717)
        # **경로와 독립이다.** 노선을 깔지 않아도 지역성만 켤 수 있다
        self.gen.home_locality = bool(mb.home_locality)
        self.gen.home_radius_m = float(mb.home_radius_m)
        if not 0.0 <= float(mb.home_stay_share) <= 1.0:
            raise RuntimeError(f"mobility.home_stay_share 는 0~1 이다: {mb.home_stay_share}")
        self.gen.home_stay_share = float(mb.home_stay_share)
        # 9번 자동 대상의 철도 구간 — 탑승자 경로와 독립이다. 파일이 있는데 읽히지 않으면 멈춘다(위 docstring 과 같은 이유)
        if mb.rail_routes_file:
            from . import faults as F
            F.RAIL_ROUTES[:] = HO.load_routes_in_range(mb.rail_routes_file, self.cells)
            print(f"  9번 철도 구간 {len(F.RAIL_ROUTES)}개 (범위 안 · {mb.rail_routes_file})", flush=True)
        if mb.routes_file:
            routes = HO.load_routes(mb.routes_file, self.cells)
        elif mb.count > 0:
            routes = HO.build_routes(
                self.ho_topo, self.cells, mb.count, rng, length=mb.length,
                dwell=(mb.dwell_min, mb.dwell_max), loop_share=mb.loop_share)
        else:
            # 노선이 없어도 그냥 이동·시간대 비율은 선다 — 둘은 노선과 다른 축이다
            self._seat_groups(mb, rng)
            return
        # **여정을 `seat_routes` 전에 걸어야 한다** — 그 안에서 배정한다
        self.gen.journeys = list(mb.journeys)
        self.gen.off_sec = (mb.off_sec_min, mb.off_sec_max)
        self.gen.seat_routes(routes, mb.sub_share, rng)
        self.gen.mobility_share = mb.call_share
        self._seat_groups(mb, rng)

    def _seat_groups(self, mb: "Mobility", rng: random.Random) -> None:
        """그냥 이동 그룹과 시간대 비율을 건다 — **노선 뒤에** 부른다(노선
        탑승자를 건너뛰고 나머지에서 고른다)."""
        self.gen.seat_walkers(mb.walk_share, rng, (mb.walk_sec_min, mb.walk_sec_max))
        self.gen.walk_warmup_min = int(mb.walk_warmup_min)
        self.gen.groups = (Groups(mb.hourly, mb.subway_hours, mb.blend_min)
                           if mb.hourly else None)

    def records(self, minute: int, ts: datetime) -> list[list[str]]:
        """한 분의 레코드(생성기 필드 순서의 값 리스트)를 만든다.

        순서가 중요하다: 기반 생성 → **상용 분포 덮기** → 시나리오 변형.
        덮기를 변형 뒤에 두면 장애가 지워진다.

        **성공 호를 모아 둔다**(2026-10-14). U-Plane 이 그 호에서 파생되므로
        (`session` 머리말) 어떤 호가 베어러를 세웠는지를 여기서만 알 수 있다.
        변형 **뒤에** 분류하는 이유는 장애가 호의 결말을 바꾸기 때문이다 —
        `ran_radio` 가 심은 `drop_flag=1`·Cause 121 이 U-Plane 의 "즉시 끊김"
        으로 이어져야 한다(설계 §3.2).
        """
        gen = self.gen
        # **이동을 먼저 전진시킨다.** 호를 만든 뒤에 옮기면 그 분의 호가
        # 한 칸 전 위치에서 생기고, 전환이 분 경계에 몰린다
        warm = gen.walk_warmup_stats
        gen.advance_routes(ts.timestamp())
        if warm is None and gen.walk_warmup_stats is not None:
            w = gen.walk_warmup_stats
            print(f"  걷는 사람 미리 걷기 — {w['minutes']}분 · {w['walkers']:,}명 · "
                  f"이동 {w['moves']:,}회 · {w['sec']}초", flush=True)
        slot_start = ts.timestamp()
        active = self._active(minute)
        mutate = self._mutator(minute, active)
        idx = gen.index["lte_call"]
        i_user = tuple(idx[f] for f in USER_FIELDS)      # 필드 인덱스 캐시
        i_apn, i_end = idx["APN"], idx["call_end_time"]
        i_rel = idx["UEContextRelease_Cause"]
        # **세션 수가 Call Type 에 따라 갈린다**(`session.CT_SESSION_W`).
        #
        # ⚠️ **키는 `call_type`(소문자)이다.** 전에 `idx.get("CALL_TYPE", -1)`
        # 로 적혀 있었는데 `CALL_TYPE` 은 **Parquet 컬럼명**이고
        # `fields.SERIES_FIELDS["lte_call"]` 의 필드명은 `call_type` 이다
        # (인덱스 38). 그래서 `i_ct` 가 항상 `-1` → `Call.call_type` 이 항상
        # `""` → `session._ct_weight()` 가 전부 1.0 을 돌려줘 **`CT_SESSION_W`
        # 가 한 번도 적용되지 않았다.** 알림만 받고 끝나는 호(Paging·TAU·
        # Detach)도 데이터 세션을 열었고, 에러는 나지 않았다.
        i_ct = idx.get("call_type", -1)
        i_nr = idx["initial_nr_conn_time"]

        out: list[list[str]] = []
        calls: list[Call] = []
        #: 이 분 `out` 에 들어간 추가 가입자 기록 수 — 화면 분리 표기용 건수만 센다(생성·난수와 무관)
        self.last_extra_n = 0
        # **끊긴 계열은 만들지 않는다**(2026-10-15). `_calls` 를 비워 두면
        # U-Plane 도 자연히 멈춘다 — 세션이 호에서 파생되므로 따로 막을 필요가
        # 없고, 그 인과를 끊어 두면 "호는 0인데 트래픽은 있다"가 된다.
        n_calls = 0 if "lte_call" in self._blocked else gen._volume("lte_call", ts)
        # 깊은 새벽(12-11 · `generator.NIGHT`) — 콜 총수는 깊은 곡선, 그 안의 TAU 몫은 옛 얕은 곡선만큼. 곡선 끔이면 실측 몫
        from .generator import NIGHT_KEEP_CALL_TYPES, tau_lift
        self.dist.set_ct_lift(tau_lift(gen.curve_time(ts).hour) if gen.diurnal else 1.0, NIGHT_KEEP_CALL_TYPES)
        # **장애가 없는 분에도 부른다** — 창이 끝난 분에 `None` 으로 되돌려야
        # 가중이 평시로 돌아온다
        gen.set_weight_boost(self._boost(minute, active))
        suppress = self._suppressor(minute, active)
        relocate = self._relocator(minute, active)
        shift = self._shifter(minute, active)
        i_imsi = idx["IMSI"]
        # **노드 다운**(2026-11-04 사용자 결정) — 그 장비로는 아무것도 들어오지 않는다.
        # 다운 집합은 활성 장애에서 매 분 다시 계산한다(`scenarios.node_down_set`)
        down = _scenarios.node_down_set(active, minute)
        any_down = any(down.values())
        # `_coerce` 의 기본 핸드오버가 다운 장비로 가지 않게 — 다운이 없는 분에는 `None`
        self._down = down if any_down else None
        # 기지국 꺼짐 단말 쪽 모양(설계 §13) — 이 분 낸 끝 기록 수(점검용)와, 옛 eNB 가 살아난 사람 정리
        self.last_enb_flow = collections.Counter()
        enb_flow = self._enb_flow()
        if enb_flow:
            self._enb_orphans_prune(down if any_down else None)
        # **꺼진 eNB 의 셀로는 상한 넘김 콜을 옮겨 놓지 않는다**(12-10 서버 F-977 「18. 케이블 단선 지역 불통」 · 에스터).
        # 억제(`suppress`)는 호를 만들기 전 셀을 보는데, 상한 넘김(`Generator._capped_cell`)은 그 뒤에 셀을 바꾼다 — 꺼진 셀은
        # 호가 0 이라 「덜 찬 셀」 맨 앞에 서서 추가 가입자 주기 호 · 넘친 평소 호를 받아, 복제 ×4 로 셀당 분당 150 남짓이
        # 들어갔다. 이 분에 꺼진 eNB 를 넘김 후보에서 뺀다. 스위치는 단말 쪽 모양과 같다(끄면 옛 동작)
        gen.cap_block = ({str(e) for e in down["ENB"]} or None) if (enb_flow and any_down) else None
        # **장애 대상 셀의 판정 하한** (2026-10-29 사람 결정 · `FaultCfg.floor_*`).
        # 사람이 위치를 찍어 장애를 넣었는데 그 셀에 호가 분당 0.3건이면
        # 열화를 걸어도 최소 표본(20)이 서지 않아 **아무 데도 안 보인다**
        # (실측: 14번 대상 8셀 합계 분당 1~6건, 이벤트 0). 그래서 평소 호를
        # 다 낸 뒤 대상 셀마다 모자란 만큼 **그 셀에 호를 더 만든다.** 더 만든
        # 호도 아래 같은 경로(이동·덮기·장애 변형·세션 파생)를 탄다.
        # 세는 것은 **이동 전 셀**이다 — 24번은 A 에 채운 뒤 60% 가 B 로 간다.
        landed: collections.Counter = collections.Counter()
        # `floor_sa_kinds` 는 호를 **더하지 않고 평소 호에서 옮긴다** — 전국 호 수가 그대로다. `n_calls`
        # 는 폭주·폴백 상한의 기준이라 그대로 두고 평소 호 추첨 횟수만 줄인다
        # 행사장으로 데려온 사람의 호(2번 · `_crowd_now`) — 평소 호에서 같은 수를 뺀다(생성량 그대로)
        crowd_now = self._crowd_now(minute, active, suppress) if n_calls else []
        # 행사장으로 데려온 **추가 가입자**(연결만 유지하는 사람) — 순번 → 행사장 셀. 주기 기록을 집 셀 대신 거기서 낸다(`_crowd_extra_now`)
        crowd_x = self._crowd_extra_now(minute, active, suppress) if n_calls else {}
        plain_calls = max(0, n_calls - self._sa_floor_calls(minute, active)
                          - self._moved_floor_calls(minute, active, n_calls) - len(crowd_now))

        def drafts():
            for _ in range(plain_calls):
                if suppress is None:
                    rec, cell = gen.base_lte_call(ts, slot_start)
                else:
                    # ── 억제된 셀의 호는 **버리지 않고 다른 셀로 재추첨한다** ──
                    #
                    # 실제 망에서 인접 셀이 흡수하는 모습이고, **전국 호 수가
                    # 유지되어 "전국 트래픽 급감"이라는 가짜 신호가 생기지
                    # 않는다** — D4 「트래픽 소멸」의 ① 결측 가드가 바로 그
                    # 구분(수집 결측 vs 특정 eNB 무호)을 본다.
                    #
                    # 상한 8회: 대상 eNB 가 전체의 1/60 이므로 8회 연속 실패
                    # 확률이 `(1/60)^8` 로 무시할 수 있다. 그래도 상한을 두는
                    # 것은 운영자가 eNB 를 하나만 남기고 억제하는 설정을 넣을 수
                    # 있어서다 — 그때 무한 루프가 되면 데몬이 멈춘다.
                    for _retry in range(8):
                        rec, cell = gen.base_lte_call(ts, slot_start)
                        if not suppress(cell):
                            break
                        # 단말 쪽 모양(설계 §13) — 옆 셀이 닿는 사람은 다시 뽑지 않고 그대로 둔다. 아래 호 루프가 같은 사람을
                        # 그 옆 셀로 옮긴다(`relocate`) — 꺼진 셀은 무호 그대로, 그 사람의 활동은 옆 셀에서 일어난다
                        if enb_flow and relocate is not None and relocate(cell) is not None:
                            break
                    else:
                        continue
                yield rec, cell
            # 평소 호를 다 낸 뒤 — `landed` 가 이 분의 대상 셀 호 수를 다 셌다
            if n_calls:
                # **하한을 채우기 전의 평소량**을 떠 둔다 — 폭주 배율의 기준이다(F-111 · 2026-11-05).
                # 하한(셀당 8호)을 채운 뒤의 `landed` 를 기준으로 삼아 국소 25셀이 평소 14호/분 →
                # 200호 기준 × 6 = 1,200호로 굳었다(84배 · 리오 실측). 자연재해는 이제 하한을 채우지
                # 않지만, 같은 셀에 다른 장애의 하한이 걸려도 배율 기준이 흔들리지 않게 남긴다
                natural = collections.Counter(landed)
                for x in self._floor_drafts(minute, active, landed, suppress,
                                            ts, slot_start, force_ct):
                    added_ids.add(id(x[0]))
                    yield x
                for sub, cell in crowd_now:
                    yield gen.base_lte_call(ts, slot_start, at=(sub, cell))
                # 자연재해 호 폭주 — 더한 호의 절차는 `force_ct` 가 정한다(음성·발신 쪽으로)
                for x in self._surge_drafts(minute, active, landed, n_calls,
                                            ts, slot_start, force_ct, natural, emergency):
                    added_ids.add(id(x[0]))
                    yield x
                # SA 폴백(17번) — 숨은 5G 단말이 들어오는 TAU·Attach 와, 들어온 단말의 호
                yield from self._sa_fallback_drafts(minute, active, n_calls, ts,
                                                    slot_start, force_ct, sa_entry)
            # **추가 가입자 호는 맨 끝이다** — 기존 호가 모두 같은 난수로 처리된 뒤에 온다. 그래서 기존 호와
            # 거기서 파생되는 U-Plane 세션(`calls`)이 추가 가입자 수와 무관하게 그대로다
            yield from extra_drafts()

        def extra_drafts():
            """추가 가입자 — **연결만 유지하는 사람의 주기 기록**(2026-11-23 사용자 확정).

            「lte-call 은 만들어야지. 실제 전화 통화나 앱 사용 같은 게 없을 뿐. 그냥 1분~2분마다 xdr 하나 만들고 있는 게
            다야」 — 한 사람이 **60~120초에 한 번, 사는 셀에서 TAU(주기 위치 갱신 · `TAU_CALL_TYPE`) 1건**을 낸다. 주기와
            위상은 IMSI 로 정해(`_extra_beat`) 매 분 고르게 나온다 — 8만 명이면 분당 약 5.5만 건(평균 60/주기 ≈ 0.69).
            통화·데이터 절차가 아니라서 Call Type 을 고정하는 지표(C-01~C-05 · 3·4번)의 분모에 들어가지 않는다(불변규칙 3).

            전에는 기존 가입자와 같은 「통화형」 호를 7분에 한 번꼴로 셀 가중 추첨으로 냈다 — 평소 통화·앱 사용과 장애 강도는
            기본 가입자 몫이다(사용자). 기록은 아래 공통 루프를 지나 **서비스가 없어지는 일**(장비 정지 거름 · 27번 재배치 ·
            정지 끊김 명부 `_xlive_note`)은 함께 받지만, **장애 변형(`mutate` — 절단·실패 Cause·지연)은 받지 않는다**
            (2026-11-24 · 8번 F-581 절단이 추가 가입자 TAU 에 실렸다). U-Plane 은 만들지 않는다.
            억제된 셀(서비스 없음)이면 그 분 기록이 없다 — 머무는 사람이라 다른 셀로 옮겨 내지 않는다"""
            k = self.extra_n
            if not (k and n_calls and gen.subs):
                return
            xr = self._extra_rng
            # **공용 난수를 얼려 둔다**(2026-11-20 에스터 21:05). 추가 호 경로(`base_lte_call`·`_coerce`·장애 변형·다운
            # 거름)가 공용 난수를 소비하면 같은 분 U-Plane 측정값과 다음 분 추첨이 달라진다. 여기서 상태를 떠 두고 각
            # 난수를 전용 난수에서 뽑은 씨로 바꿔 쓴 뒤, 호 루프가 끝나면 되돌린다(`frozen`). 추가 호는 맨 끝이라 그
            # 사이에 기존 호가 끼지 않는다 — 기존 경로가 보는 난수 흐름은 추가 가입자가 없을 때와 비트 단위로 같다
            for r in self._rng_pool():
                frozen.append((r, r.getstate()))
                r.seed(xr.getrandbits(64))
            # TAU · 페이징 가르기는 전용 난수(`_mt_rng`) — 공용 난수 흐름을 건드리지 않는다
            mr = self._mt_rng
            pg_share = float(self.extra_paging_share or 0)
            ok_p = self.baseline.paging_success if self.baseline is not None else 1.0
            for j in self._extra_beat(slot_start, k):
                sub = self.extra_subs[j]
                cell = crowd_x.get(j) or gen.cells[sub.home_cell]
                if suppress is not None and suppress(cell):
                    # 기지국 꺼짐 단말 쪽 모양(설계 §13·§17) — 옆 셀이 닿으면 그 주기 기록을 옆 셀에서 낸다(호 루프의 추가 가입자
                    # 재배치가 같은 사람을 옮긴다). 닿지 않으면 옛 동작처럼 그 분 기록이 없다. 끄면 옛 동작
                    if not (enb_flow and relocate is not None and relocate(cell) is not None):
                        continue
                # **추가 가입자 기록은 TAU 절반 · 페이징 절반**(사용자 12-09 저녁 「tau 절반에 페이징 절반 · 전체 2,500셀에 다
                # 뿌리는 걸로 · 주변 셀들도 다 부하가 생기는 걸로 보이게」). 사는 셀(`_extra_homes` · 생성 셀 전체에 고르게)에서
                # 낸다. 페이징은 응답하면 받는 쪽 서비스 요청(4 · 셀에 실제로 붙는 호라 평소 상한에 센다), 응답하지 않으면
                # 페이징만 남은 기록(6 · 신호라 세지 않는다). 응답률은 평시 배경 페이징 성공률 그대로(새 기준값 없음).
                # TAU 는 상한에 세지 않는다(「셀 용량은 TAU 를 빼고」). 행사장으로 데려온 사람은 시나리오 호로 센다(지금 설계)
                ct = TAU_CALL_TYPE
                cap = "skip"
                if mr.random() < pg_share:
                    if mr.random() < ok_p:
                        ct, cap = MT_SERVICE_CALL_TYPE, "normal"
                    else:
                        ct = PAGING_CALL_TYPE
                if j in crowd_x:
                    # **몰림 장애로 데려온 사람은 보통 콜**(12-09 케이 「TAU 를 셀 부하에서 빼면 몰림이 셀 혼잡으로 안 보인다」) —
                    # 거는 쪽(3) · 받는 쪽(4) 서비스 요청을 실측 절차 분포의 3 : 4 비율로. 시나리오 호라 절대 상한(200)에 센다
                    ct = "3" if mr.random() < self._mo_share() else MT_SERVICE_CALL_TYPE
                    cap = "scenario"
                home = cell
                rec, cell = gen.base_lte_call(ts, slot_start, at=(sub, cell), cap=cap)
                extra_ids.add(id(rec))
                force_ct[id(rec)] = ct
                yield rec, cell
                # **몰림 셀의 일반 호는 배율만큼**(`FaultCfg.crowd_all_calls` · 12-10). 기본 가입자 호는 셀 추첨 배율로 늘지만
                # 추가 가입자의 주기 호는 사는 셀에서 나와 그대로였다 — 일반 호(이 갈래 · TAU 와 응답 없는 페이징 빼고)를 같은
                # 배율로 맞춘다. 늘어난 몫은 찾아온 사람(다른 추가 가입자)의 호라 시나리오 호로 센다(절대 상한 200). 배율의
                # 소수부는 전용 난수(`_mt_rng`)로 — 공용 난수를 건드리지 않고, 몰림이 없는 분에는 하나도 뽑지 않는다
                cb = gen.crowd_boost
                b = cb.get(home.cell_key, 1.0) if (cb and cap == "normal") else 1.0
                if b > 1.0:
                    more = b - 1.0
                    for _ in range(int(more) + (1 if mr.random() < more - int(more) else 0)):
                        vis = self.extra_subs[mr.randrange(k)]
                        r2, c2 = gen.base_lte_call(ts, slot_start, at=(vis, home), cap="scenario")
                        extra_ids.add(id(r2))
                        force_ct[id(r2)] = ct
                        yield r2, c2

        #: 폭주 호의 절차 고정 — `id(rec)` → call_type. 재배치로 레코드가 바뀌기 전에 꺼낸다
        force_ct: dict[int, str] = {}
        #: 폭주 호 중 Emergency 접속 — `id(rec)`. `force_ct` 와 같은 이유로 재배치 전에 꺼낸다
        emergency: set[int] = set()
        #: SA 폴백으로 **들어오는** 레코드 — `id(rec)` → 도착 시각. 직전 호 기록을 비우고 끝 시각을 맞춘다
        sa_entry: dict[int, float] = {}
        #: 추가 가입자 호 — `id(rec)`. U-Plane 세션을 만들지 않는다(`_make_extra_subs`). 재배치로 바뀌기 전에 꺼낸다
        extra_ids: set[int] = set()
        #: 주입이 **새로 더한** 호(호 폭주 · 판정 하한 채우기) — `id(rec)`. 복제하지 않는다(2026-12-09 사용자 「복제되는 콜은
        #: 시나리오 주입에 영향 없는 콜만」 · `replicate` 머리말). 몇 번째 행인지를 `last_norep_rows` 에 남긴다
        added_ids: set[int] = set()
        self.last_norep_rows = []
        #: 추가 호 동안 바꿔 끼운 공용 난수의 원래 상태 — 호 루프가 끝나면 되돌린다(`extra_drafts`)
        frozen: list = []
        #: 이 분 셀마다 기록을 낸 **원래** 가입자 — 다음 분 행사장 사람 기준(`_people_prev`). 데려온 사람은 빼야 30% 가
        #: 데려온 사람 위에 다시 붙지 않는다
        people: dict[str, set] = collections.defaultdict(set)
        crowd_imsi = {sub.imsi for sub, _ in crowd_now}
        gen.pre_ct_of.clear()
        for rec, cell in drafts():
            fct = force_ct.pop(id(rec), None)
            # 배치 경로가 자리를 고를 때 쓴 절차(`Generator.pre_ct_of`) — 같은 절차로 적는다. 폭주 등이 정한 절차가 이긴다
            pct = gen.pre_ct_of.pop(id(rec), None)
            if fct is None:
                fct = pct
            is_added = id(rec) in added_ids
            added_ids.discard(id(rec))
            is_extra = id(rec) in extra_ids
            extra_ids.discard(id(rec))
            emg = id(rec) in emergency
            emergency.discard(id(rec))
            t_sa = sa_entry.pop(id(rec), None)
            landed[cell.cell_key] += 1
            dst = relocate(cell) if relocate is not None else None
            if dst is None and shift is not None:
                # 증설된 B 로 붙는 호(`j-sc-24`) — 아래와 같이 **같은 사람**이다
                dst = shift(cell)
            if dst is not None:
                # ── 정지 셀의 호는 **같은 사람**이 이웃 셀에서 다시 건다 ──
                #
                # 위 suppressor 처럼 다시 추첨하면 다른 가입자가 나와 "재분배"
                # 일 뿐이다. 확정대장 §11.3 조건 4 가 "정지 직전 그 셀에 있던
                # IMSI 가 주변 셀에 나타날 것"이다. 가입자를 되찾지 못하면
                # (뮤테이터가 IMSI 를 바꾼 경우는 여기 오기 전이라 없다)
                # 원래 호를 그대로 둔다
                si = gen.sub_by_imsi.get(rec.values[i_imsi], -1)
                if si >= 0:
                    rec, cell = gen.base_lte_call(ts, slot_start,
                                                  at=(gen.subs[si], dst))
                elif is_extra:
                    # 추가 가입자도 같은 사람이 옮겨 간다 — 그대로 두면 정지 셀에 호가 남는다(27번 무호)
                    xi = self.extra_by_imsi.get(rec.values[i_imsi], -1)
                    if xi >= 0:
                        rec, cell = gen.base_lte_call(ts, slot_start,
                                                      at=(self.extra_subs[xi], dst))
            self._coerce(rec, cell, force_call_type=fct)
            if emg:
                rec.set("InitialUEMessage_RRC_Establishment_Cause", "0")
            if t_sa is not None:
                self._sa_entry_fix(rec)
            # 노드 다운이 이 호를 바꾸면 끝 시각 하한(다운 시각) — **바꾸기 전 시각으로** 가른다
            lo_down = _scenarios.down_floor(rec, cell, down) if any_down else None
            if t_sa is not None:
                lo_down = t_sa if lo_down is None else max(lo_down, t_sa)
            # **추가 가입자 기록은 장애 변형을 받지 않는다**(2026-11-24 · 사용자 결정 「장애와 모든 활동은 기본 가입자가
            # 한다 · 추가 가입자는 연결만 유지」). 전에는 받았다 — 8번 연결 끊김 증가 F-581 에서 절단 45건이 추가 가입자 TAU
            # (호 유형 5)에 실리고 호 유형 3·4 에는 9건뿐이라 C-04 가 서지 않았다. 서비스가 **없어지는** 일(억제·재배치·
            # 장비 다운 거름·정지 끊김 명부)은 변형이 아니라 그 셀에 접속할 수 없다는 사실이라 그대로 받는다
            if mutate is not None and not is_extra:
                mutate("lte_call", rec, cell)
            # 다운 SGW·PGW 아래의 호 — 성공으로 두지 않는다(`scenarios.node_down_gate`)
            if any_down and not _scenarios.node_down_gate(rec, cell, down, gen.rng,
                                                           slot=slot_start):
                continue
            _scenarios.nr_settle(rec)       # 변형이 실패·절단으로 바꾼 호의 NR·Modify Bearer
            # 끝 시각을 이 분 안으로 — S11 타임아웃이 늘린 호가 다음 분으로 넘치지 않게
            # (`scenarios.fit_minute` · 장애 종류와 무관하게 모든 호에 건다 · 평시엔 0건이다)
            _scenarios.fit_minute(rec, slot_start, lo_down)
            vals = rec.values
            if enb_flow and vals[i_imsi] in self.__dict__.get("_enb_orphan_map", ()):
                n0 = len(out)
                try:
                    hi = float(vals[i_end] or 0.0) or None
                except ValueError:
                    hi = None
                self._enb_orphan_end(out, ts, slot_start, vals[i_imsi], cell, down if any_down else None, hi=hi)
                # 옛 연결 끝은 장애가 만든 기록이다 — 복제하지 않는다(`last_norep_rows`)
                self.last_norep_rows.extend(range(n0, len(out)))
            if is_added:
                self.last_norep_rows.append(len(out))
            out.append(vals)
            # 추가 가입자는 세지 않는다 — 세션을 열지 않아 데이터를 쓰는 사람이 아니고, 데려오는 사람은 세션을 연다(12-07)
            if vals[i_imsi] not in crowd_imsi and not is_extra:
                people[cell.cell_key].add(vals[i_imsi])
            if is_extra:
                self.last_extra_n += 1
            # 다운 SGW·PGW 에서 다운 시각 뒤에 끝난 호는 세션을 열지 않는다 — 절단된 호도
            # `success_flag=1` 이라 그냥 두면 죽은 SGW 로 세션이 열렸다(에스터 회귀)
            if any_down and not _scenarios.down_opens_session(rec, cell, down):
                continue
            # **추가 가입자 호는 세션을 열지 않는다.** 세션 엔진이 호당 세션을 `sessions_peak / 호 수` 로 내므로
            # 여기 넣으면 U-Plane 총량은 그대로인 채 더 많은 사람에게 흩어져 사람당 세션이 준다(체감 판정 붕괴)
            if is_extra:
                # 대신 「접속 중」 명부에만 적는다 — 장비가 멈추면 끊김·재연결 기록을 낸다(`_extra_down_cuts`).
                # 여기는 공용 난수를 얼려 둔 구간이라(`frozen`) `classify`·`_span` 이 기존 흐름을 소비하지 않는다
                self._xlive_note(rec, cell, minute)
                continue
            outcome = self.sessions.classify(rec)
            if outcome is not None:
                # **레코드에 적힌 값을 그대로 가져간다.** 생성기의 가입자
                # 객체를 다시 읽으면 뮤테이터가 바꾼 값(기종 등)과 어긋나고,
                # 그러면 U-Plane 의 IMSI 가 C-Plane 에 없는 값이 될 수 있다
                # (§7.2 고아 레코드 0).
                try:
                    t = float(vals[i_end] or slot_start)
                except ValueError:
                    t = slot_start
                calls.append(Call(
                    cell=cell, user=tuple(vals[i] for i in i_user),
                    apn=vals[i_apn], t=t, outcome=outcome, rel=vals[i_rel],
                    call_type=(vals[i_ct] if i_ct >= 0 else ""),
                    net_mode=net_mode_of(gen, vals[i_imsi], vals[i_nr])))
        # 추가 호 동안 바꿔 끼운 공용 난수를 되돌린다 — 뒤의 TAU·세션·U-Plane 은 추가 가입자가 없을 때와 같은 흐름이다
        for r, st in frozen:
            r.setstate(st)
        self._people_prev = {k: len(v) for k, v in people.items()}
        # ── TAU — **TAC 가 바뀐 전환마다 한 건** ────────────────────────
        #
        # 핸드오버 레코드와 **별개 절차**다. 이것이 없으면 "TAC 가 바뀌었는데
        # 아무 절차도 없다"가 되고, TAU 성공률·소요가 통째로 빈다 — 0 은
        # "문제 없음"으로 읽힌다(불변규칙 17).
        #
        # **`_volume` 밖이다.** 분당 호 수를 TAU 로 깎으면 이동을 켜는 것만으로
        # 다른 절차의 분모가 줄어 기존 기준선과 전후 비교가 안 된다. TAU 는
        # 실제로 **추가 절차**이므로 더해지는 것이 맞다.
        #
        # **핸드오버가 TAU 를 다시 만들지 않게** `_baseline_handover` 를 타지
        # 않는다 — TAU 레코드는 이미 전환의 결과이고, 거기에 또 셀을 바꾸면
        # 떠난 TA 기록(`old_call_Last_TAC`)과 어긋난다.
        tau = gen.tau_events
        # **TAU 도 생성량 비율을 따른다**(2026-10-29 사람 결정). 호 수는
        # `volume_pct`(현장 15%)로 줄이는데 움직이는 사람 수는 가입자 풀
        # 그대로라, TAU 만 100% 로 나와 낮에 전체 레코드의 20%(분당 ~700건)
        # 가 됐다. 이동·TA 판정은 건드리지 않고 **기록만** 같은 비율로 뽑는다
        keep = min(1.0, max(0.0, self._volume_pct / 100.0))

        def dead(c) -> bool:
            # **꺼진 셀에서는 TAU 도 없다**(2026-11-14 · 27번 F-328). 이 루프는 위 호 루프의 억제·재배치·
            # 다운 거름을 하나도 지나지 않아, 정지 eNB 두 곳에 TAU(5)가 20분간 18건 남았다 — D4 무호
            # run 이 분마다 끊겨 확정되지 않았다. 셋은 위 호 루프가 쓰는 같은 판정이다: 다운 eNB
            # (`node_down_set` · 27번·SC-17), 억제(SC-17), 재배치 대상(지진·27번·24번 소등 B).
            # 옮기지 않고 버린다 — TAU 는 TA 경계를 넘은 결과라 이웃 셀로 옮기면 TAC 가 어긋난다
            if any_down and str(c.enb_id) in down["ENB"]:
                return True
            if suppress is not None and suppress(c):
                return True
            return relocate is not None and relocate(c) is not None

        if tau and "lte_call" not in self._blocked:
            for sub_i, src, dst in tau:
                if keep < 1.0 and gen.rng.random() >= keep:
                    continue
                if dead(dst):
                    continue
                rec, cell = gen.tau_rec(ts, slot_start, gen.subs[sub_i],
                                        src, dst)
                self._coerce(rec, None, force_call_type=TAU_CALL_TYPE)
                if mutate is not None:
                    mutate("lte_call", rec, cell)
                _scenarios.nr_settle(rec)
                if enb_flow and gen.subs[sub_i].imsi in self.__dict__.get("_enb_orphan_map", ()):
                    # 위치 갱신도 다음 활동이다 — 옛 연결 끝을 먼저(설계 §13)
                    n0 = len(out)
                    try:
                        hi = float(rec.get("call_end_time") or 0.0) or None
                    except (TypeError, ValueError):
                        hi = None
                    self._enb_orphan_end(out, ts, slot_start, gen.subs[sub_i].imsi, cell,
                                         down if any_down else None, hi=hi)
                    self.last_norep_rows.extend(range(n0, len(out)))
                out.append(rec.values)
        # **매 분 비운다.** 남겨 두면 같은 전환으로 TAU 가 계속 나온다
        gen.tau_events = []
        # 이미 열린 세션 — 다운 장비를 지나면 끊는다. 이번 분 세션 엔진이 그 표식을 읽는다
        if any_down and "lte_call" not in self._blocked:
            out.extend(self._node_down_cuts(minute, ts, slot_start, down, relocate))
        # 기지국 꺼짐 단말 쪽 모양(설계 §13·§17) — 이 분에 MME 가 끊김을 알아챈 사람의 스스로 해제 기록(다음 활동이 없던 사람만)
        if enb_flow and "lte_call" not in self._blocked:
            self._enb_mme_release_due(out, ts, slot_start)
        # 정지 기지국에서 끊긴 사람이 옆 셀에서 **새로 연 연결** — 이번 분 세션 엔진이 새 세션으로 연다(`_reconnect_rec`)
        calls.extend(self.__dict__.pop("_recon_calls", ()))
        # 추가 가입자의 열린 접속 — 기존 정리가 끝난 **뒤**, 자기 난수로(추가 가입자가 0이면 들어가지 않는다)
        if self.__dict__.get("_xlive") or self.__dict__.get("_xdown_pending"):
            out.extend(self._extra_down_cuts(minute, ts, slot_start,
                                             down if any_down and "lte_call" not in self._blocked else None,
                                             relocate))

        self._calls, self._calls_at = calls, ts
        return out

    #: 노드 다운으로 끊긴 세션의 C-Plane 해제 Cause — S1AP `504 Unspecified Failure`(misc).
    #: 정상 종료(불변규칙 6 · `S1AP_NORMAL_CAUSES`)가 아니므로 절단으로 센다. 무선 유실
    #: (`RAN_LOST_CAUSES`)·전송(`200`)·과부하(`500`)는 다른 장애를 가리키는 값이라 쓰지 않는다 —
    #: 쓰면 GW 장애가 RAN·전송 장애처럼 읽힌다. **초기값**(2026-11-04 · 현업 확인 전)
    DOWN_CUT_CAUSE = 504
    #: **C-Plane 절단 기록**을 나누는 분 수 — 다운 첫 분에 절반, 다음 분에 나머지. MME 가
    #: SGW·PGW 장애를 알아차리는 시차다(경로 감시 · 한 분에 몰지 않는다). **데이터는 나누지
    #: 않는다** — SGW·PGW 세션의 U-Plane 은 다운 시각에 멈춘다(2026-11-04 사용자 지적). eNB
    #: 다운 세션의 끊기는 이 분할을 그대로 쓴다(지금 동작 유지)
    DOWN_CUT_MINUTES = 2

    #: 폭주로 더하는 호의 상한 — 그 분 평소 호 수(`n_calls`)의 배수. 전국 합이 평소의 3배를 넘지
    #: 않게(처리 용량 · corr 틱이 이미 60초 예산의 최대 80% · 리오 11-04 실측). 초기값
    SURGE_CAP = 2.0

    def _surge_drafts(self, minute: int, active: list[Scenario], landed, n_calls: int,
                      ts, slot_start: float, force_ct: dict, natural=None, emergency=None):
        """자연재해 호 폭주 — 경보 지역 셀에 **하한 전 평소량 × (배율 − 1)** 만큼 호를 더 낸다.

        세는 기준은 그 분 그 지역에 실제로 떨어진 호(`landed`)다 — 생성량(15%)이 달라도 모양이 같다.
        셀은 평소 호 수에 비례해 고른다(바쁜 셀이 더 바쁘다). 가입자는 고정 그룹이다(`_floor_drafts`
        와 같은 이유). 절차는 `DISASTER_SURGE_MIX` 에서 뽑아 `force_ct` 에 적는다. 발신 호의
        `disaster_emergency_share` 는 `emergency` 에 적는다 — 호출부가 Emergency 접속으로 찍는다.
        27번 SMS 에러 주입(2026-11-13)은 걷었다(2026-11-14 사용자 "문자 자제") — 폭주 호의 SMS 칸은 평소처럼 0 이다
        """
        gen = self.gen
        rng = gen.rng
        by_key = gen.cell_by_key
        pool = gen._fixed or range(len(gen.subs))
        budget = int(self.SURGE_CAP * n_calls)
        for sc in active:
            mult = _scenarios.disaster_surge_mult(sc, minute)
            if mult <= 1.0 or budget <= 0:
                continue
            # 절차 구성은 kind 가 정한다 — 27번은 음성·데이터 호, 36번 신호 폭주는 Attach·TAU(`surge_mix`)
            mix = _scenarios.surge_mix(sc.kind)
            cts = [c for c, _w in mix]
            wts = [w for _c, w in mix]
            # 지진은 폭주 셀만(`_surge_keys`) — 정지 둘레 셀(2026-11-16)은 대상이지만 호를 더하지 않는다
            keys = [k for k in sorted(sc.__dict__.get("_surge_keys") or sc.target.cell_keys) if k in by_key]
            # **27번은 셀 진도만큼 폭주한다**(2026-11-23 사용자 결정 2 · `scenarios.quake_surge_weight`). 셀마다
            # 더하는 몫 = 기준 × (배율 − 1) × 진도 몫. 36번 신호 폭주·진도 표가 없는 지진은 몫 1(전과 같다)
            inten = (sc.__dict__.get("_quake_cell_intensity") or {}) if sc.kind == "natural_disaster" else {}
            wq = [_scenarios.quake_surge_weight(inten.get(k)) if inten else 1.0 for k in keys]
            cell_base = sc.__dict__.get("_surge_cell_base") or {}
            if cell_base and sum(cell_base.get(k, 0.0) for k in keys) > 0:
                # **장애 시작 앞 60분의 셀 기대 호**(`faults._surge_base`)가 기준이다(2026-11-05 · F-112).
                # 그 분 평소 호(6~15건)를 기준으로 삼으면 그 출렁임이 ×39 로 커져 분당 21~62배를
                # 오갔다. 더하는 수는 `기준 × (배율 − 1)` 의 **포아송 추첨**이다 — 흔들림은 남기되
                # 평소 호의 흔들림을 곱하지 않는다
                base = [cell_base.get(k, 0.0) * w for k, w in zip(keys, wq)]
                total = sum(base)
                extra = min(budget, _poisson(rng, total * (mult - 1.0)))
            else:
                # 기준값이 없으면(창고 조회 실패 · 지정 대상 전 데이터 없음) 전처럼 **하한 전 평소량**
                # (`natural`)이고 더하는 수는 `평소 × (배율 − 1)` 이다
                nat = natural if natural is not None else landed
                base = [nat.get(k, 0) * w for k, w in zip(keys, wq)]
                total = sum(base)
                if not total:
                    continue
                extra = min(budget, int(total * (mult - 1.0) + rng.random()))
            if extra <= 0:
                continue
            budget -= extra
            # 셀 고르기 가중치도 진도 몫을 곱한 기준이다 — 센 곳일수록 더 몰린다
            picks = rng.choices(keys, weights=base, k=extra)
            for k, ct in zip(picks, rng.choices(cts, weights=wts, k=extra)):
                sub = gen.subs[pool[rng.randrange(len(pool))]]
                rec, cell = gen.base_lte_call(ts, slot_start, at=(sub, by_key[k]))
                force_ct[id(rec)] = ct
                if (emergency is not None and ct in _scenarios.DISASTER_EMERGENCY_CALL_TYPES
                        and rng.random() < self.fault.disaster_emergency_share):
                    emergency.add(id(rec))
                yield rec, cell

    #: 들어오는 레코드에서 비우는 직전 호 기록 — 프로브가 이 단말의 EPC 직전 호를 본 적이 없다
    _SA_OLD_FIELDS = ("old_call_type", "old_call_end_time", "old_call_Last_eNB_ID",
                      "old_call_Last_Cell_ID", "old_call_Last_TAC", "old_call_Last_eNB_PLMN",
                      "old_call_s1ap_release_cause", "old_call_error_interface_protocol",
                      "old_call_error_cause")

    def _sa_entry_fix(self, rec) -> None:
        """SA 폴백으로 **들어오는** TAU·Attach — 직전 호 기록(`old_call_*`)을 템플릿 기본값(빈 값)으로.

        `old_call_*` 는 프로브가 그 단말의 **직전 EPC 호**를 이어 붙인 기록이다(규격 "old call"). 이
        단말은 5GS 에서 왔으므로 이어 붙일 EPC 호가 없다 — 5GS TAI 는 EPC TAC 체계가 아니고(TS 23.003
        §19.4.2.3 매핑 GUTI), 그 값을 지어내면 "어느 LTE 셀에서 왔다"는 없는 사실이 된다.
        `_coerce` 가 실패 호에 직전 실패를 붙일 수 있어 `_coerce` **뒤**에 비운다
        """
        tpl = self.gen.templates["lte_call"]
        ix = self.gen.index["lte_call"]
        for name in self._SA_OLD_FIELDS:
            if name in ix:
                rec.set(name, tpl[ix[name]])

    def _sa_fallback_drafts(self, minute: int, active: list[Scenario], n_calls: int,
                            ts, slot_start: float, force_ct: dict, sa_entry: dict):
        """SA 폴백(17번) — 숨은 5G 단말의 **들어옴**(TAU·Attach)과 **들어온 뒤의 호**.

        * 첫 분에 대상 지역에 상주하던 숨은 단말 중 강도만큼을 고르고, 도착 시각을
          `[시작, 시작 + SA_FALLBACK_RAMP_MIN 분)` 에서 단말마다 뽑는다.
        * 도착한 분에 그 단말의 상주 셀에서 TAU(5) 또는 Attach(1) 한 건 — 절차의 성공·실패는 평소
          분포 그대로다(실패를 늘리지 않는다). 기록은 생산량 비율(`volume_pct`)로 뽑는다 — 평시
          TAU 와 같은 규칙이다(이동은 사람 수, 기록은 생산량).
        * 들어온 뒤에는 **평소 가입자 1인당 호 빈도**(`n_calls / len(subs)`)로 호를 낸다 — 생산량이
          그 빈도에 이미 들어 있다.
        * **NR 레그가 없다**(`initial_nr_conn_time` 템플릿 기본값) — 단말이 SA 에서 밀려난 것은 5G
          무선(gNB)이나 5GC 가 서비스를 못 하기 때문이고, 일본 현장 SA 는 같은 사이트 NR 을 NSA 와
          나눠 써서 gNB 가 죽으면 EN-DC 의 SgNB 도 없다. 5GC 장애면 NR 무선은 살아 있어 EN-DC 가
          붙을 수 있다 — 그 경우는 이 시나리오가 다루지 않는다(보고 · 결정 대기)
        * 장애가 끝나면(시나리오가 `active` 에서 빠지면) `[0, RAMP)` 분에 걸쳐 SA 로 돌아간다 — 그
          시각에 EPC 세션을 끊고(`sessions.cut` · FIN 없음) **C-Plane 기록은 내지 않는다**. 유휴
          단말의 EPS→5GS 이동은 5GS 등록이고(TS 23.502 §4.11.1.3.3), MME 는 N26 문맥 이전 뒤 S1 메시지
          없이 정리한다 — S1-MME 프로브에 남을 호가 없다
        """
        gen = self.gen
        mine = [sc for sc in active if sc.kind == "sa_fallback"]
        live_ids = {sc.id for sc in mine}
        rng = gen.rng
        # ── 돌아가기 — 끝난 장애의 단말 ───────────────────────────────
        if self._sa_in:
            ramp = _scenarios.SA_FALLBACK_RAMP_MIN * 60.0
            gone = []
            for imsi, st in self._sa_in.items():
                if st[0] in live_ids:
                    continue
                if st[5] is None:
                    st[5] = slot_start + rng.random() * ramp
                if st[5] < slot_start + 60.0:
                    gone.append(imsi)
            if gone:
                back = {k: self._sa_in.pop(k) for k in gone}
                for s in self.sessions.active:
                    st = back.get(s.user[0])
                    if st is not None and s.cut_t < 0:
                        self.sessions.cut(s, max(st[5], slot_start + 0.5))
        if not mine or not n_calls:
            return
        budget = int(_scenarios.SA_FALLBACK_CAP * n_calls)
        keep = min(1.0, max(0.0, self._volume_pct / 100.0))
        rate = n_calls / max(1, len(gen.subs)) * _scenarios.FAULT.sa_fallback_call_boost
        tpl = gen.templates["lte_call"]
        i_nr = gen.index["lte_call"].get("initial_nr_conn_time")
        by_key = gen.cell_by_key
        for sc in mine:
            if not sc.__dict__.get("_sa_seated"):
                self._sa_seat(sc, by_key)
            for imsi, st in self._sa_in.items():
                if st[0] != sc.id or budget <= 0:
                    continue
                _sid, sub, cell, t_at, entered, t_back = st
                if t_at >= slot_start + 60.0:
                    continue            # 아직 오지 않았다
                if not entered:
                    st[4] = True
                    if rng.random() >= keep:
                        continue
                    rec, cell2 = gen.base_lte_call(ts, slot_start, at=(sub, cell))
                    force_ct[id(rec)] = ("5" if rng.random() < _scenarios.SA_FALLBACK_TAU_SHARE
                                         else "1")
                    sa_entry[id(rec)] = max(t_at, slot_start)
                elif rng.random() < rate:
                    rec, cell2 = gen.base_lte_call(ts, slot_start, at=(sub, cell))
                else:
                    continue
                if i_nr is not None:
                    rec.values[i_nr] = tpl[i_nr]
                budget -= 1
                yield rec, cell2

    def _sa_seat(self, sc: Scenario, by_key) -> None:
        """장애 첫 분 — 대상 지역 숨은 단말 중 강도만큼을 고르고 도착 시각을 뽑는다(한 번만)."""
        sc._sa_seated = True
        t0 = sc.__dict__.get("start_ts")
        if t0 is None:
            t0 = (self.anchor.timestamp() + sc.start_minute * 60.0) if self.anchor else 0.0
        rng = random.Random(zlib.crc32(sc.id.encode()))
        # 지금 추가 가입자 수에 맞는 몫만 쓴다(`_sa_live_n` · 2026-11-22). 순번을 모르는 단말(옛 경로)은 쓴다
        live, rank = self._sa_live_n(), getattr(self, "_sa_rank", {})
        pool = [(sub, by_key[k]) for k in sorted(sc.target.cell_keys) if k in by_key
                for sub in self.sa_hidden.get(k, ()) if rank.get(sub.imsi, 0) < live]
        rng.shuffle(pool)
        n = int(round(max(0.0, min(1.0, sc.peak)) * len(pool)))
        ramp = _scenarios.SA_FALLBACK_RAMP_MIN * 60.0
        for sub, cell in pool[:n]:
            self._sa_in[sub.imsi] = [sc.id, sub, cell, t0 + rng.random() * ramp, False, None]
        sc._sa_n = n
        # 정답지 `fallback_imsis` — 넘어오기로 뽑힌 단말(합성 평문 IMSI · 불변규칙 14 의 운영 암호문이 아니다)
        sc._sa_imsis = sorted(sub.imsi for sub, _cell in pool[:n])

    def _node_down_cuts(self, minute: int, ts: datetime, slot_start: float,
                        down: dict, relocate=None) -> list[list[str]]:
        """다운 장비를 지나는 **열린 세션**을 끊고, SGW·PGW 다운이면 C-Plane 절단 레코드를 낸다.

        세션은 `core`(열 때 박은 MME·SGW·PGW)로 가린다 — 셀의 현재 장비가 아니다. 다운
        첫 분에는 세션 ID 해시로 절반, 둘째 분부터 나머지를 끊는다. 끊는 시각은 그 분 안의
        무작위 초다. eNB 다운은 다운 시각에 끊되 레코드를 내지 않는다(`_enb_down_cut`) — 기지국이 죽어 해제를
        알릴 주체가 없고, 그 셀의 호도 억제기가 이미 막는다(`enb_s1_outage` 의 "무호").
        C-Plane 레코드는 **가입자당 한 건**이다(세션이 여럿이어도 접속은 하나다).
        """
        gen = self.gen
        rng = gen.rng
        out: list[list[str]] = []
        seen: set[str] = set()
        # 미뤄 둔 C-Plane 절단 기록 — **기한이 된 것만** 낸다. 세션은 이미 끊겼다
        later: list[tuple] = []
        for item in getattr(self, "_down_pending", []):
            imsi, cell, core, due, at0 = item[:5]
            if minute < due:
                later.append(item)
            elif len(item) > 5 and item[5] == "reconnect":
                self._reconnect_rec(out, ts, slot_start, imsi, cell, core, at0, open_session=True)
            else:
                self._down_cut_rec(out, ts, slot_start, imsi, cell, core, at0)
        for s in self.sessions.active:
            if s.cut_t >= 0:
                continue
            hit = _scenarios.down_of(down, core=s.core)
            if hit is None and str(s.cell.enb_id) in down["ENB"]:
                hit = ("ENB", str(s.cell.enb_id), down["ENB"][str(s.cell.enb_id)])
            if hit is None:
                continue
            age = minute - hit[2]
            first_half = zlib.crc32(s.sid.encode()) % self.DOWN_CUT_MINUTES == 0
            if hit[0] == "ENB":
                # **eNB 다운 — 붙어 있던 연결을 끊는다**(2026-11-26 사용자 「기존 연결 끊고, 인근 셀로 이동해서
                # 연결해야지. 전부는 아니더라도」 · 11-04 「세션은 코어에 살아 있다」를 걷었다). 다운 시각에 세션을
                # 끊고, 옆 셀이 닿는 사람만 몇 초 뒤 그 셀에서 새로 접속해 새 세션을 연다 — 닿지 않으면 기지국이
                # 돌아올 때까지 연결이 없다(음영)
                if self._enb_flow():
                    self._enb_down_cut(s, minute, slot_start, down, hit, relocate, later, seen,
                                       out=out, ts=ts)
                else:
                    self._enb_down_cut(s, minute, slot_start, down, hit, relocate, later, seen)
                continue
            # **SGW·PGW 다운 — 데이터는 다운 시각에 멈춘다**(장애 기록의 초 단위 시작 ·
            # `node_down_set` 의 `AT`). 시작 분이면 그 시각에, 그 뒤 분이면 분 시작에 끊는다 —
            # 그 분 레코드는 끊긴 시각까지의 몫만 갖는 `End` 다(F-110 은 19:07:18 장애를 19:07:00
            # 에 끊으려 했다 — 18초 이르다)
            at = _scenarios.down_at(down, hit[0], hit[1])
            t_cut = at if (at is not None and at >= slot_start) else slot_start + 0.5
            self.sessions.cut(s, t_cut)
            imsi = s.user[0]
            if imsi in seen:
                continue
            seen.add(imsi)
            # **C-Plane 절단 기록은 끊은 분 다음부터 두 분에 나눈다** — MME 가 경로 장애를
            # 알아차리는 시차다. 기준은 **끊은 분**이다: 장애 시작 분을 기준으로 두면 gen 이
            # 그 분을 장애 전에 이미 만든 경우(재기동 직후 · F-110) 첫 처리 분이 "둘째 분"이 되어
            # 절반이 아니라 전부가 한 분에 나왔다. 다음 분부터라 기록 시각이 다운 시각보다
            # 앞서지 않는다
            later.append((imsi, s.cell, s.core, minute + (1 if first_half else 2), at))
        self._down_pending = later
        return out

    def _enb_down_cut(self, s, minute: int, slot_start: float, down: dict, hit,
                      relocate, later: list, seen: set, out: list | None = None,
                      ts: datetime | None = None) -> None:
        """다운 eNB 의 열린 세션 하나 — 다운 시각에 끊고, 옆 셀 재연결을 미룬다(2026-11-26).

        * 세션은 다운 시각에 끊는다(`sessions.cut` — FIN 없이 `End` · 비정상 종료).
        * **C-Plane 해제 기록은 내지 않는다.** 기지국이 죽어 S1 해제가 오가지 않고(MME 의 로컬 해제 · 프로브에
          없다), 정지 eNB 의 다운 분은 통째로 「무호」여야 정지 판정(D4)이 선다 — 그 분에 절단 기록을 한 건이라도
          내면 무호가 깨진다(`test_disaster` 의 정지 eNB 무호 시험). 끊김은 U-Plane 의 비정상 종료와 옆 셀의 새 접속으로 보인다.
        * 옆 셀(`relocate`)이 있으면 재연결 시각(`DISASTER_RECONNECT_S`)에 그 셀에서 새 접속 — 기록은 다음 분 한 건이고
          새 세션을 연다(`_reconnect_rec(open_session=True)`). 가입자당 한 번이다(TS 24.301 §5.6.1 · 접속은 하나다).
          옆 셀이 없으면 복구까지 연결이 없다
        """
        at = _scenarios.down_at(down, "ENB", hit[1])
        t_cut = at if (at is not None and at >= slot_start) else slot_start + 0.5
        self.sessions.cut(s, t_cut)
        imsi = s.user[0]
        if imsi in seen:
            return
        seen.add(imsi)
        if self._enb_flow() and out is not None and ts is not None:
            # 단말 쪽 모양(`FaultCfg.enb_down_timeout_flow` · 설계 §13) — 프로브가 닫은 끝 기록 한 건, 자동 재접속 없음.
            # 다시 붙는 것은 그 사람의 다음 활동이 옆 셀에서 일어날 때다(`_enb_orphan_end`)
            self._enb_timeout_end(out, ts, slot_start, imsi, s.cell, s.core, t_cut, "timeout")
            self._enb_orphans[imsi] = (s.cell, s.core, t_cut)
            return
        dst = relocate(s.cell) if relocate is not None else None
        if dst is not None:
            gap = self.gen.rng.uniform(*_scenarios.DISASTER_RECONNECT_S)
            later.append((imsi, dst, s.core, minute + 1, t_cut + gap, "reconnect"))

    def _enb_flow(self) -> bool:
        """`FaultCfg.enb_down_timeout_flow` — 가짜 객체(시험)에 `fault` 가 없으면 옛 동작"""
        f = self.__dict__.get("fault")
        return bool(getattr(f, "enb_down_timeout_flow", False))

    @property
    def _enb_orphans(self) -> dict:
        """꺼진 eNB 에서 연결이 닫힌 뒤 **아직 다음 활동이 없는 사람** — IMSI → (옛 셀, 코어, 닫힌 시각).

        MME 는 그 사람의 문맥을 옛 eNB 에 둔 채 아무것도 하지 않는다(사용자 §13). 다음 활동이 옆 셀에서 일어나면
        옛 연결 끝 기록을 내고 지운다(`_enb_orphan_end`). 그 전에 MME 가 끊김을 알아채면(`enb_down_mme_detect_s`) 해제 기록을
        내고 지운다(`_enb_mme_release_due`). 옛 eNB 가 살아나면 지운다 — 그 뒤 활동은 평소 접속이다
        """
        return self.__dict__.setdefault("_enb_orphan_map", {})

    def _enb_orphans_prune(self, down: dict | None) -> None:
        """옛 eNB 가 다운 집합에서 빠진(복구된) 사람은 지운다"""
        orph = self.__dict__.get("_enb_orphan_map")
        if not orph:
            return
        dead = set(down["ENB"]) if down else set()
        for k in [k for k, v in orph.items() if str(v[0].enb_id) not in dead]:
            del orph[k]

    #: 끝 기록에서 0 으로 두는 플래그 — 이름이 ``_flag`` 로 끝나는 칸 전부(`OngoingFlag` 는 끝 표시라 건드리지 않는다)
    @staticmethod
    def _flag_cols(idx: dict) -> list[str]:
        return [k for k in idx if k.endswith("_flag")]

    #: 비우는 Cause·시각 — 해제(S1 해제 요청·명령)와 오류 구간. 프로브가 닫은 기록에는 해제가 오가지 않았다
    _ENB_END_CLEAR = ("UEContextReleaseRequest", "UEContextRelease", "first_error", "last_error", "s1ap_error")

    def _enb_timeout_end(self, out: list, ts: datetime, slot_start: float, imsi: str, cell0, core,
                         t_end: float, kind: str, hi: float | None = None) -> list | None:
        """꺼진 eNB 의 연결 끝 기록 한 건(LTE_CALL) — **시도가 아니다**(설계 §13).

        ``kind`` 가 ``"timeout"`` 이면 다운 때 프로브가 닫은 기록, ``"old"`` 면 다음 활동 때 옛 연결을 닫은 기록이다.
        모양은 같다 — 셀은 꺼진 eNB, 코어는 그 세션 것, 시도·성공·절단 플래그 0, 해제·오류 Cause 비움(실패 Cause 를
        만들지 않는다). 끝 시각 하한은 ``t_end`` 이고 이 분 안이다(`fit_minute`). ``hi`` 를 주면 그 시각(다음 활동의 끝)
        보다 앞에 둔다 — 옛 연결이 닫힌 뒤 새 연결이다. 판정(D4 「무호」· 콜 수)은 시도만 세므로
        이 기록은 호로 잡히지 않는다. 낸 수는 `last_enb_flow` 에 센다(점검용)
        """
        gen = self.gen
        sub = self._person(imsi)
        if sub is None:
            return None
        rec, cell = gen.base_lte_call(ts, slot_start, at=(sub, cell0))
        self._coerce(rec, cell, force_call_type="3")
        idx = gen.index["lte_call"]
        for k in self._flag_cols(idx):
            rec.set(k, 0)
        for k in idx:
            if k.startswith(self._ENB_END_CLEAR) and (k.endswith("_Cause") or k.endswith("_Time")):
                rec.set(k, "")
        # 끝 셀도 꺼진 eNB 다 — `_coerce` 의 기본 핸드오버가 끝 셀을 옆으로 옮겨 놓을 수 있다(점검 143건 중 7건)
        for k in idx:
            if k.startswith("Last_") and ("First_" + k[5:]) in idx:
                rec.set(k, rec.values[idx["First_" + k[5:]]])
        rec.set("MME_ID", core[0]); rec.set("SGW_ID", core[1]); rec.set("PGW_ID", core[2])
        _scenarios.nr_settle(rec)
        _scenarios.fit_minute(rec, slot_start, t_end)
        if hi is not None:
            # 구간 [하한, hi − 0.1] 로 — `fit_minute` 의 위끝(slot + 59.95)을 hi 에 맞춘 가상 분으로 한 번 더 건다
            _scenarios.fit_minute(rec, min(slot_start, hi - 60.05), max(t_end, slot_start))
        if kind == "release":
            # MME 의 스스로 해제(S11 Release Access Bearers) — **끝 시각만** 알아챈 시각에 둔다(설계 §18 · 로이·베라). S1 이 끊긴 뒤라
            # S1AP 해제 메시지가 없으므로 해제 칸(`UEContextRelease_*`)은 위에서 비운 그대로다 — 채우면 프로브가 보지 못한 정상 해제를
            # 관측한 것처럼 된다. LTE_CALL 에 S11 메시지 칸은 없다. 시도 0 · 새 Cause 없음
            _scenarios.fit_minute(rec, t_end - 59.95, t_end)
        out.append(rec.values)
        cnt = self.__dict__.setdefault("last_enb_flow", collections.Counter())
        cnt[kind] += 1
        return rec.values

    def _enb_mme_release_due(self, out: list, ts: datetime, slot_start: float) -> None:
        """이 분 안에 **MME 가 끊김을 알아챈 사람** — 아직 다음 활동이 없으면 해제 기록 한 건 내고 명부에서 지운다.

        알아챈 시각 = 닫힌 시각 + `enb_down_mme_detect_s`. 그 뒤의 다음 활동은 옛 연결이 이미 정리된 평소 접속이다
        (옛 연결 끝을 다시 내지 않는다). 호 루프 **뒤**에 부른다 — 같은 분에 알아채기 전 활동이 있었으면 그쪽이 먼저 지웠다
        """
        orph = self.__dict__.get("_enb_orphan_map")
        if not orph:
            return
        det = float(getattr(self.__dict__.get("fault"), "enb_down_mme_detect_s", 63.0))
        end = slot_start + 60.0
        for imsi in [k for k, v in orph.items() if v[2] + det < end]:
            old, core, t_cut = orph.pop(imsi)
            self._enb_timeout_end(out, ts, slot_start, imsi, old, core, max(t_cut + det, slot_start), "release")

    def _enb_orphan_end(self, out: list, ts: datetime, slot_start: float, imsi: str, cell, down,
                        hi: float | None = None) -> None:
        """다음 활동이 **살아 있는 다른 eNB** 에서 일어났다 — 옛 연결 끝 기록을 먼저 내고 지운다.

        그 활동(호 · 위치 갱신)이 곧 새 연결이다 — 따로 재접속 기록을 만들지 않는다(사용자 「새로운 데이터가 올라오면 기존
        연결 종료하고 새로운쪽으로 연결」). 같은 eNB(복구 뒤)면 그냥 지운다
        """
        orph = self.__dict__.get("_enb_orphan_map")
        if not orph or imsi not in orph:
            return
        old, core, t_cut = orph[imsi]
        if str(cell.enb_id) == str(old.enb_id):
            del orph[imsi]
            return
        if down and str(cell.enb_id) in down["ENB"]:
            return
        del orph[imsi]
        det = float(getattr(self.__dict__.get("fault"), "enb_down_mme_detect_s", 63.0))
        if hi is not None and hi > t_cut + det:
            # 이 활동보다 MME 가 먼저 알아챘다(같은 분 안) — 옛 연결은 MME 해제로 끝났고 이 활동은 평소 접속이다
            self._enb_timeout_end(out, ts, slot_start, imsi, old, core, max(t_cut + det, slot_start), "release")
            return
        self._enb_timeout_end(out, ts, slot_start, imsi, old, core, max(t_cut, slot_start), "old", hi=hi)
        self.__dict__.setdefault("last_enb_flow", collections.Counter())["moved"] += 1

    def _person(self, imsi: str):
        """정지 기록을 낼 사람 — 기존 가입자, 없으면 추가 가입자(`extra_by_imsi`). 둘 다 아니면 None"""
        si = self.gen.sub_by_imsi.get(imsi, -1)
        if si >= 0:
            return self.gen.subs[si]
        xi = self.extra_by_imsi.get(imsi, -1)
        return self.extra_subs[xi] if xi >= 0 else None

    def _xlive_note(self, rec, cell, minute: int) -> None:
        """추가 가입자 호를 「접속 중」 명부에 적는다(2026-11-21 · 케이 03:00 장비 100% 장애).

        추가 가입자는 U-Plane 세션이 없어 `_node_down_cuts` 가 훑는 `sessions.active` 에 없다. 그래서 장비가
        멈춰도 이미 붙어 있던 추가 가입자는 끊김으로 남지 않았다 — 영향 가입자가 장비 사용자 전체보다 적게
        잡힌다. 세션을 열 호인지는 세션 엔진 판정(`classify`) 그대로이고, 수명도 세션 엔진의 수명 분포
        (`_span`)다 — 새 기준값이 없다. 절단으로 끝난 호는 이미 끊긴 것이라 적지 않는다. 한 사람에 한 항목이다
        (새 호가 앞 항목을 덮는다). 코어는 세션이 박는 것과 같은 셀의 장비다(`session.py` `core=`)
        """
        if self.sessions.classify(rec) is None or rec.get("drop_flag") == "1":
            return
        live = self.__dict__.setdefault("_xlive", {})
        live[rec.get("IMSI")] = (cell, (cell.mme_id, cell.sgw_id, cell.pgw_id),
                                 minute + self.sessions._span())

    def _extra_down_cuts(self, minute: int, ts: datetime, slot_start: float,
                         down: dict | None, relocate=None) -> list[list[str]]:
        """추가 가입자 명부의 정지 처리 — `_node_down_cuts` 의 규칙을 그대로 옮겼다.

        * SGW·PGW 정지 — 가입자 해시로 절반은 다음 분, 나머지는 그다음 분에 504 절단 기록(`_down_cut_rec`).
        * eNB 정지 — 끊고, 이웃 셀이 있으면 다음 분에 재연결 Service Request(`_reconnect_rec`).
        * 끊었거나 옮긴 사람, 수명이 다한 사람은 명부에서 뺀다.

        **공용 난수를 얼려 둔다** — 기록 함수(`base_lte_call`·`_coerce`·`callflow.drop`)가 공용 난수를 쓴다.
        추가 호(`extra_drafts`)와 같은 방식으로 떠 두고 전용 난수의 씨로 바꿔 쓴 뒤 되돌린다. 그래서 뒤의
        U-Plane 과 다음 분 추첨은 추가 가입자가 없을 때와 같은 흐름이다. 명부가 비었으면 불리지 않는다
        """
        out: list[list[str]] = []
        live: dict = self.__dict__.setdefault("_xlive", {})
        frozen = []
        xr = self._extra_rng
        for r in self._rng_pool():
            frozen.append((r, r.getstate()))
            r.seed(xr.getrandbits(64))
        try:
            later: list[tuple] = []
            for item in self.__dict__.get("_xdown_pending", []):
                imsi, cell, core, due, at0 = item[:5]
                if minute < due:
                    later.append(item)
                elif len(item) > 5 and item[5] == "reconnect":
                    self._reconnect_rec(out, ts, slot_start, imsi, cell, core, at0)
                else:
                    self._down_cut_rec(out, ts, slot_start, imsi, cell, core, at0)
            for imsi in sorted(live):
                cell, core, exp = live[imsi]
                if minute >= exp:
                    del live[imsi]
                    continue
                if down is None:
                    continue
                hit = _scenarios.down_of(down, core=core)
                if hit is None and str(cell.enb_id) in down["ENB"]:
                    hit = ("ENB", str(cell.enb_id), down["ENB"][str(cell.enb_id)])
                if hit is None:
                    continue
                del live[imsi]
                at = _scenarios.down_at(down, hit[0], hit[1])
                if hit[0] == "ENB":
                    # 세션 쪽 `_enb_down_cut` 와 같다 — 끊고, 옆 셀이 있으면 재연결 기록(다음 분 한 건)
                    t_cut = at if (at is not None and at >= slot_start) else slot_start + 0.5
                    if self._enb_flow():
                        # 단말 쪽 모양(설계 §13) — 끝 기록 한 건, 다음 활동 때 옛 연결 끝(`_enb_orphan_end`)
                        self._enb_timeout_end(out, ts, slot_start, imsi, cell, core, t_cut, "timeout")
                        self._enb_orphans[imsi] = (cell, core, t_cut)
                        continue
                    dst = relocate(cell) if relocate is not None else None
                    if dst is not None:
                        gap = self.gen.rng.uniform(*_scenarios.DISASTER_RECONNECT_S)
                        later.append((imsi, dst, core, minute + 1, t_cut + gap, "reconnect"))
                    continue
                first_half = zlib.crc32(imsi.encode()) % self.DOWN_CUT_MINUTES == 0
                later.append((imsi, cell, core, minute + (1 if first_half else 2), at))
            self._xdown_pending = later
        finally:
            for r, st in frozen:
                r.setstate(st)
        return out

    def _reconnect_rec(self, out: list, ts: datetime, slot_start: float,
                       imsi: str, cell0, core, t_at: float | None, open_session: bool = False) -> None:
        """다운 eNB 에서 끊긴 단말의 **옆 셀 재연결 Service Request** — 성공 호, 같은 코어.

        `Service MO(3)` 이고 끝 시각은 재연결 시각 이후, 이 분 안이다(`fit_minute` 하한). ``open_session`` 이면
        이 호로 **새 세션을 연다**(2026-11-26 · 옛 세션은 다운 때 끊겼다) — 이번 분 호 목록에 넣을 `Call` 을
        `_recon_calls` 에 둔다(`records` 가 다운 처리 뒤 받아 간다). 추가 가입자 경로는 세션이 없어 열지 않는다
        """
        gen = self.gen
        sub = self._person(imsi)
        if sub is None:
            return
        for _try in range(3):
            rec, cell = gen.base_lte_call(ts, slot_start, at=(sub, cell0))
            self._coerce(rec, cell, force_call_type="3")
            if str(rec.get("success_flag")) in ("1", "True") and str(rec.get("drop_flag")) != "1":
                break
        else:
            return
        rec.set("MME_ID", core[0]); rec.set("SGW_ID", core[1]); rec.set("PGW_ID", core[2])
        _scenarios.fit_minute(rec, slot_start, t_at)
        out.append(rec.values)
        if open_session:
            outcome = self.sessions.classify(rec)
            if outcome is not None:
                idx = gen.index["lte_call"]
                vals = rec.values
                i_ct = idx.get("call_type", -1)
                try:
                    t_end = float(vals[idx["call_end_time"]] or slot_start)
                except ValueError:
                    t_end = slot_start
                self.__dict__.setdefault("_recon_calls", []).append(Call(
                    cell=cell, user=tuple(vals[idx[f]] for f in USER_FIELDS),
                    apn=vals[idx["APN"]], t=t_end, outcome=outcome, rel=vals[idx["UEContextRelease_Cause"]],
                    call_type=(vals[i_ct] if i_ct >= 0 else ""),
                    net_mode=net_mode_of(gen, vals[idx["IMSI"]], vals[idx["initial_nr_conn_time"]])))

    def _down_cut_rec(self, out: list, ts: datetime, slot_start: float,
                      imsi: str, cell0, core, at: float | None = None) -> None:
        """C-Plane 절단 레코드 한 건 — MME 가 다운 SGW·PGW 의 세션을 정리한 기록.

        Service(3) 호를 그 가입자·그 셀로 만들고 `callflow.drop`(Cause 504)으로 끊는다.
        레코드의 코어는 **세션 것**이다 — X2 로 옮겨 간 셀의 장비가 아니다.
        """
        gen = self.gen
        rng = gen.rng
        from . import callflow
        sub = self._person(imsi)
        if sub is None:
            return
        for _try in range(3):
            rec, cell = gen.base_lte_call(ts, slot_start, at=(sub, cell0))
            self._coerce(rec, cell, force_call_type="3")
            if str(rec.get("success_flag")) in ("1", "True"):
                break
        else:
            return
        rec.set("MME_ID", core[0]); rec.set("SGW_ID", core[1]); rec.set("PGW_ID", core[2])
        if callflow.drop(rec, self.DOWN_CUT_CAUSE, rng):
            # 절단 시각은 **이 분 안**이다 — `drop` 은 호 길이의 비율로 끊어 호 시작(최대
            # 10분 앞)에 끌려 다운 시각보다 앞설 수 있었다(에스터 관찰 · 약 5%). 기록이 나오는
            # 분은 끊은 다음 분부터라 분 안이면 다운 시각 뒤다
            _scenarios.retime_drop(rec, slot_start + 0.5, slot_start + 58.0, rng)
            # 접속 절차 끝(하한)이 분 끝 너머면 `retime_drop` 이 구간을 지킬 수 없다 — 뽑은 호가
            # 분 끝 가까이 시작해 단계가 길 때다(에스터 관찰 · 60.8초 1건). 이 레코드는 `records`
            # 의 호 루프 밖(`out.extend`)이라 `fit_minute` 를 따로 건다
            # 하한은 다운 시각 — 이 기록은 끊은 다음 분부터라 실제로는 분 시작이 이긴다(두 겹)
            _scenarios.nr_settle(rec)
            _scenarios.fit_minute(rec, slot_start, at)
            out.append(rec.values)

    def uplane_records(self, minute: int, ts: datetime) -> dict[str, list[list[str]]]:
        """한 분의 U-Plane 레코드 — 계열별 값 리스트.

        **`records()` 를 먼저 불러야 한다.** U-Plane 은 그 분의 성공 호에서
        파생되므로(설계 §1.1) 호 목록 없이는 만들 것이 없다. 분이 어긋나면
        **멈춘다** — 조용히 다른 분의 호에 트래픽을 붙이면 같은 분의 C-Plane·
        U-Plane 이 다른 장애를 보게 되고, 에러가 나지 않는다.

        `records`(lte_call)와 달리 **`_coerce` 가 없다.** 덮어쓸 상용 실측
        분포가 없기 때문이다 — 상용에 원시 Transport·DNS·HTTP XDR 자체가
        없어서 `_distributions.json` 에 그 계열의 값 분포가 들어 있지 않다.
        여기서 억지로 C-Plane 분포를 가져다 쓰면 근거 없는 수치가 된다.

        켜 두지 않은 계열(`pemdb1.rates` 0)은 **목록에서 뺀다.** 빈 리스트를
        넣어 두면 적재가 0행을 "값이 0" 으로 쓸 자리가 생긴다(불변규칙 17).
        """
        if self._calls_at != ts:
            raise RuntimeError(
                f"uplane_records({ts:%Y-%m-%d %H:%M}) 앞에 records() 가 없다 "
                f"(호 목록은 {self._calls_at} 것이다). U-Plane 은 그 분의 성공 "
                "호에서 파생된다 — 순서를 바꾸면 인과가 끊어진다")
        active = self._active(minute)
        # 열려 있던 세션도 정지 셀을 떠난다 — `records` 와 같은 콜백이다
        self.sessions.relocate = self._relocator(minute, active)
        # 다운 장비로 가는 전환을 막는다 — 다운이 없는 분에는 `None` 으로 되돌린다
        down = _scenarios.node_down_set(active, minute)
        self.sessions.down = down if any(down.values()) else None
        # 장애 대상 셀의 세션은 **대상 앱을 더 자주 고른다** — 장애가 없는
        # 분에는 빈 목록으로 되돌린다
        book = self.gen.app_book_at(ts)           # 시간대로 조금 움직인 사전(12-14 · 꺼져 있으면 원본)
        self.gen.app_boosts = [
            (set(sc.active_cells_cache) if sc.target.cell_keys else None,
             book.boosted(lambda a, sc=sc, i=sc.intensity(minute):
                          APP_BOOSTERS[sc.kind](sc, i, a)))
            for sc in active if sc.kind in APP_BOOSTERS] if book else []
        # 걷히는 망가짐(`Session.fade_sc`)이 이 분의 장애 강도를 묻는다(2026-11-19 · 22번 꼬리)
        self.sessions.fade_minute = minute
        # 3번 — 장애 전에 연 세션도 구간 셀을 처음 만나는 전환에서 멈춘다(`scenarios.ho_fault_cells`)
        self.sessions.ho_fault = _scenarios.ho_fault_cells(active, minute)
        # 패턴 묶음 일부를 새로 뽑는다(꺼져 있으면 아무 일도 하지 않는다 · `Generator.uplane_pattern_tick`)
        self.gen.uplane_pattern_tick()
        got = self.sessions.minute(ts, self._calls,
                                   self._mutator(minute, active),
                                   self._plan_mutator(minute, active))
        # 2번 행사장 「머무는 사람」 기준 — 이 분 세션을 낸 원래 사람(데려온 사람 뺌 · `_crowd_now`)
        crowd_all = {sub.imsi for p in self._crowd.values() for v in p["roster"].values() for sub in v} if self._crowd else set()
        self._present_prev = {k: len(v - crowd_all) if crowd_all else len(v)
                              for k, v in self.sessions.minute_users.items()}
        if self._crowd:
            # 다음 분으로 **이어지는** 세션의 사람(셀마다) — 이 분에 끝난 세션의 사람은 다음 분 쉬는 사람이다(`_crowd_now`)
            busy: dict[str, set] = {}
            for x in self.sessions.active:
                busy.setdefault(x.cell.cell_key, set()).add(x.user[0])
            self._busy_prev = busy
            # 이 분 데려온 사람 호 중 세션이 생긴 몫 — 다음 분 호 수를 이것으로 나눈다(잰 값 · 못 쟀으면 앞 값을 둔다)
            mu = self.sessions.minute_users
            for fid, called in self._crowd_called.items():
                # 행사장 셀(대상·인근)에 세션이 생긴 사람만 센다 — 데려온 사람의 집 쪽 세션은 넣지 않는다
                plan = self._crowd.get(fid) or {}
                seen = set().union(*(mu.get(k, ()) for k in plan.get("stay", ()))) if plan else set()
                if called:
                    self._crowd_yield[fid] = (len(called & seen) / len(called)) or self._crowd_yield.get(fid, 1.0)
        else:
            self._busy_prev = {}
        # 끊긴 계열은 **목록에서 뺀다** — 빈 리스트로 두면 적재가 빈 Parquet
        # 파일을 만들고, 집계가 그 0행을 "값이 0" 으로 읽을 자리가 생긴다
        # (불변규칙 4). 파일이 없으면 그 분은 **없는 것**이고 그게 사실이다.
        return {s: rows for s, rows in got.items()
                if s in self.series and s not in self._blocked}

    def _coerce(self, rec, cell: Cell | None = None,
                force_call_type: str | None = None) -> None:
        """자체 프로파일에서 나온 값을 상용 실측값으로 바꾼다.

        ``force_call_type`` 은 절차를 **고정**한다. 평소에는 실측 분포가
        `call_type` 을 정하는데, TAU(`5`)처럼 "그 레코드가 왜 생겼는지"가
        이미 정해진 경우가 있다 — TAC 가 바뀐 전환이 그렇다.

        ``cell`` 은 **평시 PathSwitch 가 Last 셀을 정하려고** 받는다. V3 §3.5 는
        그것을 `generator._lte_call` 에 두라고 적었는데(그 함수가 셀을 안다),
        거기서는 **`call_type` 이 아직 프로파일 값이다** — `_coerce` 가 바로
        뒤에서 `d.call_type()` 으로 덮으므로 절차 그룹(`_CT_GROUP`)이 어긋난다.
        PathSwitch 시도 비율은 Service 8% / Handover 100% 로 그룹마다 다르니
        **최종 `call_type` 을 아는 자리**에 있어야 한다. 그래서 셀을 받는 쪽으로
        돌렸다 (V3 대비 변경점 — `docs` 에 기록).
        """
        d = self.dist
        # 상용 추출은 ONGOING_FLAG='2'(호 종료)만 담는다. 1(진행 중) 레코드를
        # 섞으면 플래그가 비어 분모가 조용히 줄어든다.
        rec.set("OngoingFlag", ONGOING_END)
        # **`force_call_type` 은 실측 분포를 이긴다.** TAU 레코드가 그것으로
        # 온다 — 여기서 분포로 덮으면 TAC 가 바뀐 전환에 TAU 가 아닌 절차가
        # 붙고, 그러면 그 레코드가 무엇인지 아무도 모른다.
        ct = force_call_type or d.call_type()
        rec.set("call_type", ct)
        f = d.flags(ct)
        rec.set("attempt_flag", f["att"])
        rec.set("success_flag", f["suc"])
        rec.set("drop_flag", f["drop"])
        rec.set("detach_flag", f["detach"])
        # 부가 절차 플래그 — 이걸 비워 두면 `C-20`(Data)·`C-21`(IMS) 의 분모가
        # 0 이라 그 두 지표가 **한 번도 판정되지 않는다**. 빈 값은 "이상 없음"
        # 으로 보이고 그것이 불변규칙 17 이 금지하는 형태다.
        rec.set("data_attempt_flag", f["data_att"])
        rec.set("data_success_flag", f["data_suc"])
        rec.set("ims_attempt_flag", f["ims_att"])
        rec.set("ims_success_flag", f["ims_suc"])
        rec.set("paging_attempt_flag", f["pg_att"])
        rec.set("paging_success_flag", f["pg_suc"])
        rec.set("APN", d.apn())

        # ── 평시 절차 플래그 (2026-10-22) ────────────────────────────────
        #
        # **`P-01`·`P-02`·`P-03`·`P-07` 의 분모가 여기서 생긴다.** 비워 두면
        # 그 네 지표가 한 번도 판정되지 않고, 빈 값은 "이상 없음"으로 보인다
        # (불변규칙 17). SC-04·14·15 는 `auth_attempt_flag` 가 선 호만
        # 고르므로(V3 ⑥) 이것이 없으면 **주입 자체가 성립하지 않는다.**
        if self.baseline is not None:
            self._baseline_procedures(rec, f)

        # 해제 Cause — 절단 호의 사유. **정상 종료도 포함한다**(운영 45.9%).
        #
        # 평시 배경이 있으면 `drop_cause_mix` 로 뽑는다 — **정상 종료를 포함한다**
        # (2026-10-22, `_DROP_CAUSES` 머리말). 구 주석은 "둘 다
        # `S1AP_NORMAL_CAUSES` 밖"이라 적었고 `DROP_RADIO/DROP_CNT` 통과 조건
        # [0.45, 0.65] 를 근거로 들었는데, **운영 실측이 0.153 이다** — 그
        # 조건 쪽이 운영과 맞지 않는다.
        if f["drop"]:
            rel = (str(d.drop_cause()) if self.baseline is not None
                   else d.abnormal_release())
        else:
            rel = d.release_cause()
        rec.set("UEContextRelease_Cause", rel)
        rec.set("UEContextRelease_Time",
                rec.get("call_end_time", "0.0") if rel != "0" else "0.0")

        # 플래그를 덮었으므로 오류 기록도 같이 맞춘다. 기반 생성기가 자체
        # 프로파일로 남긴 First Error 를 그대로 두면 "성공인데 오류 기록 있음"
        # 같은 모순이 남아, 룰이 증상만 보고 발동한다(불변규칙 7).
        if f["att"] and not f["suc"]:
            self._set_error(rec, *d.first_error())
        else:
            self._clear_error(rec)

        # 평시 핸드오버 — `PSF` 의 분모 + 셀·장비·TAC 변경. 셀 마스터와
        # **최종 해제 Cause** 를 둘 다 알아야 하므로 마지막이다
        if self.baseline is not None and cell is not None:
            self._baseline_handover(rec, ct, cell, rel)
            # 직전 호 — 핸드오버 **뒤**다. 핸드오버-In 호의 출발 셀을
            # `_baseline_handover` 가 정한 이웃 관계에서 고르기 때문이다
            self._baseline_old_call(rec, ct, cell, f)
        if f["drop"]:
            self._drop_request(rec)
        # NR 필드 — 호 길이와 PathSwitch 가 정해진 **뒤**다
        self._nr_fields(rec, ct, cell, f)

    def _drop_request(self, rec) -> None:
        """평시 절단의 eNB 요청 — 실측 절단은 요청이 해제에 앞서고 Cause 가 같다(`callflow.yaml` drop).

        해제만 적어 요청 시각이 `0.0` 으로 남았다(에스터 관찰 · 평시 절단 전부). `first_error_*` 는
        비운 채 둔다 — 평시 호에 오류 기록을 세우면 룰이 증상만 보고 발동한다(불변규칙 7).
        해제 Cause 는 전환이 바꿀 수 있어(`_baseline_handover`) 그 뒤의 값을 읽는다
        """
        from . import callflow
        t_rel = rec.num("UEContextRelease_Time")
        if not t_rel:
            return
        cause = int(rec.num("UEContextRelease_Cause"))
        t_req = max(rec.num("call_start_time"), t_rel - callflow.request_gap(cause, self._drop_rng))
        rec.set("UEContextReleaseRequest_Time", f"{t_req:.6f}")
        rec.set("UEContextReleaseRequest_Cause", cause)

    #: NR 을 얹는 절차 — 현장 추출의 NR 호 145건이 전부 ct 3·4 다. 7(Ext Svc MO)은 같은 서비스 호다
    NR_CALL_TYPES = frozenset(("3", "4", "7"))
    #: 하한 호를 「5G 를 붙이려는 데이터 호」로 채우는 kind 와 그 절차(`NR_CALL_TYPES` 의 서비스 요청) — `_floor_drafts`.
    #: **2026-12-03 부터 `nsa_nr_leg` 는 하한을 채우지 않는다**(`_floor_drafts` 의 건너뛰기) — 그래서 지금 이 갈래를 타는 kind 는
    #: 없다. 건너뛰기를 되돌리면 11-26 모양(5G 시도 호로 채우기)으로 돌아오게 남겨 둔다
    NR_TRY_FLOOR_KINDS = frozenset(("nsa_nr_leg",))
    NR_TRY_CALL_TYPE = "3"
    #: Modify Bearer 가 없는 절차 — 현장 ct 6 은 0. Detach 는 경로를 만들지 않는다
    NO_MB_CALL_TYPES = frozenset(("6", "9"))
    #: 호 길이(초 상한) → NR 가능 eNB 에서 NR 이 붙는 확률. **초기값.** 현장은 5G 단말 전체로 5초 미만
    #: 0% · 5~20초 19% · 20~60초 43% · 60초 이상 88% 이고, 호가 있는 eNB 의 41% 가 NR 가능이라 그 값으로
    #: 나눠 1 에서 잘랐다. 60초 이상은 eNB 비율을 곱하면 40% 까지만 나온다 — 현장의 긴 호는 여러 eNB 를
    #: 지나며 NR 을 만나는데 여기서는 호의 첫 셀만 본다
    NR_BY_LENGTH = ((5.0, 0.0), (20.0, 0.45), (60.0, 0.90), (float("inf"), 1.0))
    #: 호 길이 → NR 변화 횟수 1·2·3·4 이상의 몫. **초기값.** 현장 분포(41·20·14·25%)가 이 길이 구성에서
    #: 나오게 잡았다 — 호가 길수록 크다
    NR_CHANGE_BY_LENGTH = ((20.0, (.55, .22, .13, .10)), (60.0, (.35, .20, .15, .30)),
                           (float("inf"), (.15, .12, .15, .58)))
    #: NR 시각 — 호 시작 뒤 초의 로그정규(중앙 0.5초 · 90% 6초 · 상한 100초). 현장 값이다. 초기값
    NR_DELAY_MEDIAN_S = 0.5
    NR_DELAY_SIGMA = 1.94
    NR_DELAY_MAX_S = 100.0

    def _nr_on(self, enb_id: str) -> bool:
        """이 eNB 가 NR 을 낼 수 있나 — **eNB 에 고정**이다. 현장은 호가 3건 이상인 eNB 가 (4/4)·(0/11)
        처럼 거의 전부이거나 없음이다. 해시라 재시작해도 같다"""
        return zlib.crc32(f"nr:{enb_id}".encode()) % 1000 < self._nr_enb_share * 1000

    def _nr_fields(self, rec, ct: str, cell: Cell | None, f: dict) -> None:
        """`initial_nr_conn_time` 과 `ModifyBearer_success_count` — **현장 추출의 모양**(2026-11-05).

        NR 시각은 호 안에서 NR 이 처음 붙은 시각이고 지속 시간이 아니다. Modify Bearer 는 호당 1 +
        PathSwitch 성공 + NR 변화다(`scenarios.modify_bearer_base`). 난수는 따로 쓴다 — 쓰는 곳이
        5G 호뿐이라 본 흐름에 섞으면 `sa_device_share` 가 다른 필드의 추첨 순서를 흔든다.
        숨은 SA 단말(17번)은 풀 밖이라 여기서 NR 을 받지 않는다 — 5G 측 장애로 넘어온 단말이다
        """
        rng = self._nr_rng
        rec.set("initial_nr_conn_time", "0.0")
        change = 0
        dur = rec.num("call_duration_time") / 1e6
        if (ct in self.NR_CALL_TYPES and cell is not None and f["suc"]
                and rec.get("ue_dcnr") == "1"
                and (rec.get("IMSI") in self.gen.sub_by_imsi or rec.get("IMSI") in self.extra_by_imsi)
                and self._nr_on(str(cell.enb_id))):
            p = next(v for lim, v in self.NR_BY_LENGTH if dur < lim)
            if rng.random() < p:
                delay = min(self.NR_DELAY_MAX_S, dur * 0.9, self.NR_DELAY_MEDIAN_S
                            * math.exp(rng.gauss(0.0, self.NR_DELAY_SIGMA)))
                rec.set("initial_nr_conn_time",
                        f"{rec.num('call_start_time') + delay:.6f}")
                w = next(v for lim, v in self.NR_CHANGE_BY_LENGTH if dur < lim)
                change = rng.choices((1, 2, 3, 4), weights=w, k=1)[0]
                if change == 4:
                    change += min(20, int(rng.expovariate(1.0 / 3.0)))
        if ct in self.NO_MB_CALL_TYPES or (f["att"] and not f["suc"]):
            rec.set("ModifyBearer_success_count", 0)
        else:
            _scenarios.set_nr_change(rec, change)

    def _baseline_procedures(self, rec, f: dict) -> None:
        """인증·가입정보·단말식별·NPR 플래그와 그 실패 기록.

        **실패 호에 오류 기록을 남긴다.** 세 Cause 필드
        (`AuthenticationInformation_Cause`·`UpdateLocation_Cause`·
        `MEIdentityCheck_Cause`)는 집계·RCA 가 읽지 않는다 — 그래도 적는
        이유는 "성공률이 99.9% 인데 실패 호에 아무 기록이 없다"가 **사람이
        읽는 모순**이기 때문이고, `R-01` 의 설명문이
        `AuthenticationInformation_Cause` 를 인용한다.

        `drop_flag` 는 여기서 손대지 않는다 — `flags()` 가 정하고 호출부가
        쓴다. 한 자리에서만 정해야 `success=1 AND drop=1`(연결 후 절단)과
        `success=0 AND drop=0`(접속 실패)의 배타성이 지켜진다(규칙 C-2).
        """
        rng = self.dist.rng
        t0 = rec.num("call_start_time")
        for key, flag, cause_col, time_col, cause in (
            ("auth", "auth", "AuthenticationInformation_Cause",
             "AuthenticationInformation_Time", 5012),
            ("loc", "location", "UpdateLocation_Cause",
             "UpdateLocation_Time", 5420),
            ("mec", "mecheck", "MEIdentityCheck_Cause",
             "MEIdentityCheck_Time", 5030),
        ):
            att, suc = f[f"{key}_att"], f[f"{key}_suc"]
            rec.set(f"{flag}_attempt_flag", att)
            rec.set(f"{flag}_success_flag", suc)
            if not att:
                continue
            t = t0 + rng.uniform(0.02, 0.20)
            rec.set(time_col, f"{t:.6f}")
            if not suc:
                rec.set(cause_col, cause)
        rec.set("npr_flag", f["npr"])

    def _baseline_handover(self, rec, call_type: str, cell: Cell,
                           rel: str) -> None:
        """평시 핸드오버 — 셀·eNB·TAC·장비 ID 를 **함께** 바꾼다.

        ## 전에 무엇이 모자랐나

        이 함수는 `_baseline_pathswitch` 였고 하는 일이 둘이었다 —
        `PathSwitch_count` 를 심어 `PSF`(PathSwitch 실패율)의 분모를 만들고,
        70% 확률로 `Last_Cell_ID` 를 같은 eNB 의 다른 섹터로 바꾸는 것.
        그래서 **전환이 일어나도 바뀌지 않는 것들**이 있었다 (근거와 실측은
        `handover` 머리말) —

        * `Last_eNB_ID` 를 쓰기는 했지만 풀이 같은 eNB 라 **값이 늘 같았다.**
        * `Last_eNB_VLAN_ID`·`Last_eNB_PLMN` 은 아예 안 고쳤다 — 셀이 바뀌었는데
          그 셀의 VLAN 이 아닌 값이 남는다.
        * `interval_First_*` 가 늘 First 와 같았다. 스펙은 **Interim 구간의
          셀**을 그 필드로 보라고 하는데(§3.1.3·§4.2) 그 값이 전환을 모른다.
        * `SGW_ID`·`MME_ID`·TAC 가 영원히 그대로 → S10 재배치도 TAU 유발도
          데이터에 없다.
        * `UEContextRelease_Cause` 가 핸드오버인데 `First == Last` 인 호가
          있었다 — 해제 사유는 실측 분포에서 **독립으로** 뽑혔다.

        ## 지금

        `PathSwitch_count` 의 **확률과 값은 건드리지 않았다.** SC-09 가
        "평시 2% → 장애 25%" 로 비교하므로 그 분모가 움직이면 시나리오가
        깨진다. 바뀐 것은 **그 사건에 딸린 변경을 제대로 적는 것**이다.

        종류는 둘로 갈라 뽑는다 —

        * PathSwitch 가 뽑힌 호 → `X2` (그 메시지가 있는 전환이 X2 다)
        * 해제 Cause 가 핸드오버인 호 → 그 Cause 가 가리키는 종류
          (`REL_BY_KIND` 의 역방향)

        **이웃이 없으면 전환을 취소한다.** 종류를 적고도 셀이 그대로면 집계가
        일어나지 않은 전환을 센다.
        """
        bl = self.baseline
        rng = self.dist.rng
        grp = _CT_GROUP.get(call_type, "service")

        # ① **전환이 먼저고 `PathSwitch` 는 결과다** (2026-10-28 교정).
        #
        # 구 구현은 인과가 거꾸로였다 — `PathSwitch` 를 뽑고 그 호의 종류를
        # **`X2` 로 고정**했다. `PathSwitch_count > 0 ⟺ X2` 는 맞지만
        # **역이 아니다.** X2 가 아닌 전환(섹터 간·S1·S1_MME)도 일어나는데
        # 그 경로가 없어서 —
        #
        #     실측 141,200호   셀 변경 9,465 · 그중 eNB 간 9,456(99.9%)
        #                      PathSwitch 9,452 — **사실상 전부 X2**
        #                      섹터 간 9건(0.01%)   `KIND_W` 선언은 55%
        #
        # `S1`·`S1_MME` 가 **구조적으로 나올 수 없었다.** 그래서 MME·SGW
        # 재배치가 일어나지 않고 `s10_error_*` 구간이 데이터에 없다 —
        # `handover` 머리말이 고치려던 문제가 그대로 남아 있었다.
        #
        # 지금은 **전환 여부를 먼저 정하고 종류를 `KIND_W` 로 뽑는다.**
        # `pathswitch_attempt` 는 그대로 쓰되 의미가 "전환 시도"다 —
        # 이름은 설정 호환을 위해 두고 뜻만 이 주석이 고정한다.
        p = bl.pathswitch_attempt.get(grp, 0.0)
        kind = None
        if p > 0.0 and rng.random() < p:
            kind = self.ho_topo.pick_kind(cell, rng)

        # ①-a **전환 상대를 먼저 확보한다.** 못 구하면 전환이 **일어나지
        #      않은 것**이고, 그때 `PathSwitch` 만 적으면 "셀은 그대로인데
        #      X2 가 있는" 레코드가 된다.
        #
        # 집계가 그것을 바로 잡아냈다(2026-10-28 · 15:40~15:45 재집계) —
        #
        #     HO_CNT 506 · HO_X2_CNT 741 · HO_INTER_CNT 0
        #     → X2 가 전환보다 **많다**(146%). 파생 `S1 계열` 이 **음수**.
        #
        # 구 구현도 같은 순서였다. `PathSwitch` 가 전환의 **결과**인데
        # 원인보다 먼저 적히던 자리다.
        nb = self.ho_topo.target(cell, kind, rng) if kind else None
        if kind is not None and nb is None:
            kind = None

        if kind == HO.HO_X2:
            # **X2 에서만 `PathSwitchRequest` 가 있다.** 타겟 eNB 가 MME 로
            # 직접 보내는 절차이고, S1 은 MME 가 중개하므로 그 메시지가
            # 없다. 섹터 간은 eNB 안에서 끝난다(`handover` 머리말).
            #
            # 그 결과 `PathSwitch` 비율이 전환의 **30%**(`KIND_W[X2]`)로
            # 줄어든다 — 실측 6.69% → 약 2% 이고, SC-09 가 기준으로 삼는
            # *"평시 2%"* 와 맞는다(그 시나리오 주석).
            ps = rng.randint(1, 3)
            psf = 1 if rng.random() < bl.pathswitch_fail else 0
            rec.set("PathSwitch_count", ps)
            # 규칙 — `실패 ≤ 시도`. 넘으면 `PSF` 분모(`ps + psf`)와 분자가
            # 어긋나 100% 넘는 실패율이 나온다
            rec.set("PathSwitchFailure_count", min(psf, ps))

        # ② 해제 Cause 가 핸드오버면 **셀이 반드시 바뀐다.** PathSwitch 쪽이
        #    이미 종류를 정했으면 그것을 따른다 — Cause 를 다시 덮으면 ①의
        #    분모가 흔들린다
        if kind is None and rel in HO.HANDOVER_CAUSES:
            # 한 Cause 가 여러 종류에 걸칠 수 있다(`102` 는 섹터 간도 eNB 간도
            # 된다). 좁히지 않고 **그 후보들 사이에서 가중 추첨**한다
            kind = self.ho_topo.pick_kind(
                cell, rng, only=HO.KINDS_BY_REL.get(rel))
            nb = self.ho_topo.target(cell, kind, rng) if kind else None

        if kind is None or nb is None:
            return
        # **다운 장비로는 넘어가지 않는다**(2026-11-04 · 세션 쪽 `session._emit` 과 같은 규칙).
        # 다운 eNB 의 셀, 또는 S1 전환이 고를 SGW·PGW 가 다운이면 전환하지 않는다 — 두면
        # 살아 있는 SGW 에서 시작한 호가 다운 SGW 에서 **성공**으로 끝났다(에스터 xfail ·
        # eNB 500020 → 500019 · SGW-0016). X2 는 코어가 그대로라 상대 셀의 SGW 를 보지 않는다
        down = getattr(self, "_down", None)
        if down is not None:
            # **출발 셀이 다운 SGW·PGW 아래면 전환 시도가 없다**(2026-11-04 에스터 관찰). 그 호는
            # 곧 뮤테이터·`node_down_gate` 가 S11 실패로 바꾼다 — 세션을 열지 못한 호는 옮겨 갈
            # 베어러가 없다. 막지 않으면 이웃도 같은 다운 SGW 일 때 아래 준비 실패(106)가 먼저
            # 찍히고 실패 호에 남아, SGW 다운이 이동성 실패로 섞여 읽혔다(8분 80건)
            if _scenarios.down_of(down, core=(cell.mme_id, cell.sgw_id, cell.pgw_id)) is not None:
                return
            if str(nb.enb_id) in down["ENB"]:
                return                      # 죽은 기지국은 측정 보고에 오르지 않는다 — 시도가 없다
            if kind in (HO.HO_S1, HO.HO_S1_MME) and _scenarios.down_of(
                    down, core=(nb.mme_id, nb.sgw_id, nb.pgw_id)) is not None:
                # **전환 준비 실패로 남긴다**(2026-11-04 사용자 지적) — 단말은 출발 셀에 남고
                # 세션은 산다. 취소(아무 기록 없음)로 두면 다운 SGW 쪽 전환 시도가 관측에서
                # 사라진다. **연결된 호에만** 적는다 — 붙지 못한 호에는 옮겨 갈 베어러가 없다
                if str(rec.get("success_flag")) in ("1", "True"):
                    self._ho_prep_failure(rec, rel, rng)
                return

        self._apply_handover(rec, cell, nb, kind, rel)

    def _baseline_old_call(self, rec, call_type: str, cell: Cell,
                           f: dict) -> None:
        """직전 호 기록(`old_call_*`) — **지금까지 통째로 비어 있었다.**

        ## 왜 채우나

        둘이다.

        ① **핸드오버-In 호는 어디서 왔는지가 있어야 한다.** `call_type 10`
        (S1 Handover In)·`11` 은 이전 호가 이웃 셀에서 핸드오버 Cause 로 끝나고
        그것을 이어받은 것이다. `old_call_Last_*` 가 비면 "넘어왔다"는 말만
        있고 **어디서 넘어왔는지가 없다** — 셀 쌍 분석(`j-sc-15` 장표 9)이
        U-Plane 쪽 자료만으로 서야 한다.

        ② **`OLD_FAIL_CNT`·`OLD_SAME_IFACE` 의 분자가 여기서 생긴다.**
        graphio `cell_agg` 가 `OLD_CALL_ERROR_CAUSE` 유무로 그 둘을 세는데
        (`PM_COR_LTE_CALL_1M`), 생성기가 그 필드를 한 번도 쓰지 않아 **두
        컬럼이 구조적으로 늘 0** 이었다. 0 은 "직전 호 실패가 없다"로 읽힌다 —
        불변규칙 17 이 금지하는 형태이고, "같은 원인의 반복" 신호가 통째로
        죽어 있었다.

        ## 규칙

        * 핸드오버 그룹(`_CT_GROUP == "handover"`) → 출발 셀은 **이웃**이다.
          해제 사유는 핸드오버 Cause 이고 오류 기록은 없다(정상 전환).
        * 그 밖에 **실패한 호** → `old_call_fail` 확률로 직전 호도 실패였다고
          적는다. 그중 `old_call_same_iface` 는 **같은 구간**에서 실패한다.
        * **성공한 호에는 오류 기록을 남기지 않는다.** 남기면 "직전 호가
          실패인데 이 호는 성공"이 되고, 그건 재시도 성공이라 `OLD_FAIL_CNT`
          의 뜻(실패 반복)과 어긋난다 — `cell_agg` 도 `SUCCESS_FLAG != 1` 을
          조건에 달고 있다.
        """
        bl = self.baseline
        rng = self.dist.rng
        t0 = float(rec.get("call_start_time", "0.0") or 0.0)
        grp = _CT_GROUP.get(call_type, "service")

        if grp == "handover":
            got = self.ho_topo.pick(cell, rng)
            if got is None:
                return
            src, kind = got
            rec.set("old_call_type", rng.choice(("3", "3", "3", "1", "5")))
            rec.set("old_call_end_time", f"{t0 - rng.uniform(0.05, 0.6):.6f}")
            rec.set("old_call_Last_eNB_ID", src.enb_id)
            rec.set("old_call_Last_Cell_ID", src.cell_id)
            rec.set("old_call_Last_TAC", src.tac)
            rec.set("old_call_Last_eNB_PLMN", src.plmn)
            rec.set("old_call_s1ap_release_cause",
                    HO.REL_BY_KIND[kind][0])
            # 정상 전환이다 — 오류가 아니다(불변규칙 6·7)
            rec.set("old_call_error_interface_protocol", "0")
            rec.set("old_call_error_cause", "0")
            return

        if not (f["att"] and not f["suc"]):
            return
        if rng.random() >= bl.old_call_fail:
            return
        iface, cause = self.dist.first_error()
        if rng.random() < bl.old_call_same_iface:
            # 같은 자리에서 또 막혔다 — `OLD_SAME_IFACE` 의 분자
            iface = rec.get("first_error_interface_protocol") or iface
        rec.set("old_call_type", call_type)
        rec.set("old_call_end_time", f"{t0 - rng.uniform(0.2, 8.0):.6f}")
        rec.set("old_call_Last_eNB_ID", cell.enb_id)
        rec.set("old_call_Last_Cell_ID", cell.cell_id)
        rec.set("old_call_Last_TAC", cell.tac)
        rec.set("old_call_Last_eNB_PLMN", cell.plmn)
        rec.set("old_call_error_interface_protocol", iface)
        rec.set("old_call_error_cause", cause)

    #: 다운 SGW·PGW 로 가는 S1 전환 준비 실패 — S1AP `106 Handover Failure In Target EPC/eNB`,
    #: 메시지 `0 HandoverPreparation`(graphio `codes.S1AP_MESSAGE`). 목표 쪽 EPC(SGW)가 자원을
    #: 못 세운 실패라 이 Cause 가 뜻에 맞는다. `S1AP_MOBILITY_CAUSES` 에 들어 이동성 실패로
    #: 세어진다. **절단(`callflow.drop`)은 하지 않는다** — 준비 단계 실패는 출발 셀 연결을 건드리지
    #: 않는다(TS 36.413 §8.4.1.3 Handover Preparation Failure). 기존 `_handover_failure`(SC-09)
    #: 의 106 은 실행 단계 실패라 끊기고, 이것은 준비 단계라 끊기지 않는다
    HO_PREP_FAIL_CAUSE = 106
    HO_PREP_FAIL_MESSAGE = 0

    def _ho_prep_failure(self, rec, rel: str, rng) -> None:
        """S1 전환 준비 실패를 레코드에 적는다 — 셀·장비는 그대로(출발 셀)."""
        t0 = float(rec.get("call_start_time", "0.0") or 0.0)
        t1 = float(rec.get("call_end_time", "0.0") or 0.0)
        t = t0 + max(0.01, (t1 - t0) * rng.uniform(0.2, 0.8))
        # **구간 필드(`s1ap_error_*`)에만 적는다.** 호는 성공이다 — `first/last_error_*` 에
        # 적으면 "성공인데 오류 기록 있음"이 되어 룰이 증상만 보고 발동한다(`_coerce` 의
        # `_clear_error` 주석 · 불변규칙 7). S1AP 구간 기록은 그 구간의 마지막 오류다
        rec.set("s1ap_error_Cause", self.HO_PREP_FAIL_CAUSE)
        rec.set("s1ap_error_Message", self.HO_PREP_FAIL_MESSAGE)
        rec.set("s1ap_error_Time", f"{t:.6f}")
        # 해제가 "전환으로 끝났다"(핸드오버 Cause)면 사실이 아니게 됐다 — 전환은 실패했고
        # 단말은 남았다. 출발 셀에서 쉬다가 풀린 것으로 적는다(`120 User inactivity` · 정상 종료)
        if rel in HO.HANDOVER_CAUSES:
            rec.set("UEContextRelease_Cause", "120")
            rec.set("UEContextReleaseRequest_Cause", "120")

    def _apply_handover(self, rec, src: Cell, dst: Cell, kind: str,
                        rel: str) -> None:
        """전환의 결과를 레코드에 적는다 — **한 자리에서 전부.**

        흩어 두면 한쪽만 고쳐져 "셀은 바뀌었는데 VLAN 은 옛 셀" 같은 레코드가
        남는다. 그건 에러가 아니라 조용히 틀린 값이다.

        `Last_*` 가 전환 **후**다. 실 XDR 은 레코드에 장비 필드가 한 벌뿐이라
        마지막 값이 남는다 — 그래서 `SGW_ID`·`MME_ID` 도 전환 후 값이다.
        **셀 귀속이 First 냐 Last 냐는 집계가 정한다**(graphio
        `cell_agg._cell_specs`) — 생성기는 둘을 다르게 적는 것까지가 일이다.
        """
        rng = self.dist.rng
        rec.set("Last_eNB_ID", dst.enb_id)
        rec.set("Last_Cell_ID", dst.cell_id)
        rec.set("Last_eNB_VLAN_ID", dst.vlan_id)
        rec.set("Last_eNB_PLMN", dst.plmn)

        # `interval_First_*` — **그 Interim 구간이 시작된 셀**이다(§3.1.3).
        # 이 레코드는 종료 레코드(`ONGOING_FLAG='2'`)이므로 마지막 구간이고,
        # 전환이 그 구간 **안**에서 일어났으면 구간은 옛 셀에서 시작했다.
        # 늘 First 로 두면 그 필드가 전환을 모르고, 늘 Last 로 두면
        # Interim 셀 귀속을 검증할 자료가 안 된다.
        t0 = float(rec.get("call_start_time", "0.0") or 0.0)
        t1 = float(rec.get("call_end_time", "0.0") or 0.0)
        iv_start = max(t0, t1 - 60.0)          # 마지막 1분 구간
        t_ho = t0 + (t1 - t0) * rng.random()
        iv = src if t_ho > iv_start else dst
        rec.set("interval_First_eNB_ID", iv.enb_id)
        rec.set("interval_First_Cell_ID", iv.cell_id)
        rec.set("interval_First_eNB_C_UID", iv.c_uid)
        rec.set("interval_First_TAC", iv.tac)
        rec.set("interval_First_eNB_VLAN_ID", iv.vlan_id)
        rec.set("interval_First_eNB_PLMN", iv.plmn)
        rec.set("interval_call_start_time", f"{max(t0, iv_start):.6f}")

        # 장비 재배치 — 종류가 정한다. `INTRA_ENB`·`X2` 는 코어가 그대로다
        if kind in (HO.HO_S1, HO.HO_S1_MME):
            rec.set("SGW_ID", dst.sgw_id)
            rec.set("PGW_ID", dst.pgw_id)
        if kind == HO.HO_S1_MME:
            rec.set("MME_ID", dst.mme_id)
            # MME 재배치는 S10 을 탄다. **오류가 아니라 절차다** — Cause 를
            # 심지 않는다. 심으면 "성공인데 오류 기록 있음"이 되어 룰이
            # 증상만 보고 발동한다(불변규칙 7)

        # 해제 Cause 가 핸드오버가 아니면 손대지 않는다. **거꾸로 덮으면
        # 안 된다** — 절단 호(`drop_flag=1`)의 Cause 를 정상 종료로 바꾸면
        # 절단율이 조용히 내려간다
        if rel not in HO.HANDOVER_CAUSES:
            return
        want = HO.REL_BY_KIND.get(kind)
        if want and rel not in want:
            # Cause 와 종류가 어긋났다 — Cause 를 종류에 맞춘다. 종류 쪽이
            # 셀·장비 변경을 이미 레코드에 적었으므로 그쪽이 사실이다
            rec.set("UEContextRelease_Cause", want[0])

    #: first_error_interface_protocol → 구간별 Cause 컬럼 접두어 (CD_IF_PROTO_CEI).
    _ERR_PREFIX = {"1": "s6a", "2": "s1ap", "3": "s11", "4": "s10",
                   "5": "emm", "6": "esm", "8": "s13"}

    @staticmethod
    def _clear_error(rec) -> None:
        """'없음' 은 NULL 이 아니라 문자열 '0' 이다 (실측: FIRST_ERROR_CAUSE 99.6%)."""
        for side in ("first", "last"):
            rec.set(f"{side}_error_interface_protocol", "0")
            rec.set(f"{side}_error_message", "0")
            rec.set(f"{side}_error_cause", "0")
            rec.set(f"{side}_error_time", "0.0")

    def _set_error(self, rec, iface: str, cause: str) -> None:
        t = rec.get("call_start_time", "0.0")
        for side in ("first", "last"):
            rec.set(f"{side}_error_interface_protocol", iface)
            rec.set(f"{side}_error_cause", cause)
            rec.set(f"{side}_error_time", t)
        prefix = self._ERR_PREFIX.get(iface)
        if prefix:
            # 구간별 Cause 컬럼에도 남긴다 — 룰이 First Error 구간을 교차
            # 확인한다(R-27). 한쪽만 채우면 그 확인이 항상 실패한다.
            rec.set(f"{prefix}_error_Cause", cause)
            rec.set(f"{prefix}_error_Time", t)

    # -- fault ------------------------------------------------------------

    def set_faults(self, scenarios: list[Scenario]) -> None:
        self.gen.scenarios = scenarios
        self.gen._bind_scenario_targets()

    def set_fault_rows(self, active: list[dict], enb_rate=None, mesh_load=None
                       ) -> tuple[list[Scenario], list[int]]:
        """`CM_DATAGEN_FAULT` 활성 행 목록을 걸어 둔다 — 실시간 틱(`cli.cmd_run`)용.

        해석은 `faults.resolve_active` 가 한다. 구 창고 경로(`engine.DataGen`, 삭제됨)와
        **같은 함수**를 쓴다 — 두 경로가 각자 해석하면 같은 fault 가 서로 다른
        셀 집합에 걸리고, 그 차이는 에러 없이 다른 데이터로 나타난다.
        """
        if self.anchor is None:
            raise RuntimeError("anchor 미설정 — set_fault_rows 전에 anchor 를 정해야 한다")
        # 자동 대상 순환 기록은 정답지 옆에 둔다(같은 마운트) — 경로가 없으면 순환 없이 고른다
        tp = getattr(self, "truth_path", None)
        history = TargetHistory(Path(tp).parent / "target_history.json") if tp else None
        # 기종·APN 은 생성기가 프로파일로 채운다(`_bind_scenario_targets`) — 같은 기록을 넘긴다
        self.gen.target_history = history
        scs, bad = resolve_active_faults(
            self.cells, self.anchor, self.seed, active, self._fault_cache, enb_rate=enb_rate,
            routes=self.gen.routes, nr_on=self._nr_on, mesh_load=mesh_load, history=history,
            place_names=getattr(self, "gu_names", None))
        self.set_faults(scs)
        return scs, bad


# --------------------------------------------------------------------------
# 적재
# --------------------------------------------------------------------------


def _poisson(rng: random.Random, lam: float) -> int:
    """포아송 추첨 — 작으면 곱셈법, 크면 정규 근사(분당 수백 건이라 차이가 없다)."""
    if lam <= 0.0:
        return 0
    if lam > 50.0:
        return max(0, int(round(rng.gauss(lam, math.sqrt(lam)))))
    lim, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= lim:
            return k
        k += 1


def enb_call_rate(conn, end: datetime, minutes: int = 60) -> dict[str, float]:
    """eNB → **평소 호율 λ**(분당 시도) — `[end − minutes, end)` 의 `PM_ENB_KPI_1M`.

    graphio D4 의 λ 와 같은 결로 센다 — 분당 시도 평균과 무호 분 비율로 본 값(`−ln(무호 분 비율)`)
    중 **낮은 쪽**. 평균은 몰린 몇 분에 부풀고, 무호 분 비율이 실제 확정 속도를 정한다. 창은 장애
    시작 시각 앞이라 **gen 이 다시 떠도 같은 값**이다(1분 통계는 백필 없음). 정답지 `down_enbs_rate` 가
    쓴다(27번 자동 지역 고르기는 2026-11-14 부터 지진이 정한다 — 호율을 보지 않는다)
    """
    lo = end - timedelta(minutes=minutes)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT ENB_ID, COUNT(DISTINCT CASE WHEN ATTEMPT_CNT > 0 THEN EVENT_TIME END), "
            f"SUM(ATTEMPT_CNT) FROM {PM_ENB} WHERE EVENT_TIME >= %s AND EVENT_TIME < %s "
            f"GROUP BY ENB_ID", (lo, end))
        rows = cur.fetchall()
    # **창 안의 다른 폭주 장애 분은 뺀다**(2026-11-23 · 4번 지진 발생 F-550 기준 호 854 = 평소 약 300 의 3배).
    # 같은 지역에 F-548 지진을 37분 앞에 넣어 그 폭주 13분(분당 약 3,000건)이 「평소」 평균에 들어갔다 — 결정 2
    # 「장애 없는 평소 × 진도 배율」이 아니게 된다. 분은 생성기 원장(`CM_DATAGEN_FAULT`)의 장애 시간이고 새 값은 없다
    skip = _surge_minutes(conn, lo, end)
    cut: dict[str, tuple[int, float]] = {}
    if skip and len(skip) < minutes:
        cut = _enb_counts_in(conn, sorted(skip))
    else:
        skip = set()                       # 남는 분이 없으면 그대로 — 0 으로 만들지 않는다(불변규칙 4)
    span = minutes - len(skip)
    out = EnbRate()
    for enb, busy, att in rows:
        busy, att = int(busy or 0), float(att or 0)
        b2, a2 = cut.get(str(enb), (0, 0.0))
        busy = min(max(busy - b2, 0), span)
        mean = max(att - a2, 0.0) / span
        idle = (span - busy) / span
        lam = -math.log(idle) if idle > 0 else mean
        out[str(enb)] = min(mean, lam)
        out.mean[str(enb)] = mean
    # 8번 연결 끊김 증가 자동 대상이 보는 **C-04 분모율**(2026-11-24 사용자 결정 1 · `faults._drop_surge_target`). 같은 창·같은
    # 뺄 분이다. C-04 는 호 유형 3·4 를 따로 판정하므로(graphio `detection.call_type_kpis`) 유형별 분당 성공 평균 중 큰 쪽이다
    try:
        out.success = _enb_success_rate(conn, lo, end, skip, span)
    except Exception as e:  # noqa: BLE001 — 못 읽으면 8번은 예전 군집 추첨으로 간다
        print(f"  ! eNB C-04 분모율 조회 실패 — {e}", flush=True)
    return out


def _enb_success_rate(conn, lo: datetime, end: datetime, skip: set[datetime], span: int) -> dict[str, float]:
    """eNB → 호 유형 3·4 의 **분당 성공 평균 중 큰 쪽**(C-04 분모 · `kpi.py` C-04 `success`). 뺄 분(`skip`)은 뺀다"""
    cond, args = "", [lo, end]
    if skip:
        cond = f" AND EVENT_TIME NOT IN ({', '.join(['%s'] * len(skip))})"
        args += sorted(skip)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT ENB_ID, CALL_TYPE, SUM(SUCCESS_CNT) FROM {PM_ENB} WHERE EVENT_TIME >= %s AND EVENT_TIME < %s "
            f"AND CALL_TYPE IN ('3', '4'){cond} GROUP BY ENB_ID, CALL_TYPE", tuple(args))
        rows = cur.fetchall()
    out: dict[str, float] = {}
    for enb, _ct, suc in rows:
        v = float(suc or 0) / max(1, span)
        out[str(enb)] = max(out.get(str(enb), 0.0), v)
    return out


def _surge_minutes(conn, lo: datetime, end: datetime) -> set[datetime]:
    """``[lo, end)`` 안에서 **호를 직접 올리는 장애**(`scenarios.SURGE_KINDS` — 지진·신호 폭주)가 활성이던 분.

    생성기 원장(`CM_DATAGEN_FAULT`)의 `START_TIME`·`DURATION_MIN` 이다(취소된 장애는 빼지 않는다 — 돌지 않았다).
    매일 부하(`capacity_shift`) 같은 배경 부하는 평소의 일부라 넣지 않는다. 원장은 장애마다 대상 eNB 를 남기지
    않으므로(`RESOLVED_TARGET` 은 「셀 80개」 요약) **모든 eNB 에서** 그 분을 뺀다 — 겹치지 않는 eNB 는 평소 분이
    조금 줄 뿐 평균이 치우치지 않는다. 원장을 못 읽으면 빈 집합(지금까지의 동작)"""
    from .control import T_FAULT
    kinds = tuple(_scenarios.SURGE_KINDS)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT START_TIME, DURATION_MIN FROM {T_FAULT} WHERE FAULT_KIND IN "
                f"({', '.join(['%s'] * len(kinds))}) AND STATUS IN ('active', 'done') "
                f"AND START_TIME < %s AND START_TIME >= %s", (*kinds, end, lo - timedelta(days=1)))
            got = cur.fetchall()
    except Exception:  # noqa: BLE001 — 원장을 못 읽으면 빼지 않는다
        return set()
    out: set[datetime] = set()
    for row in got or ():
        if len(row) != 2 or not isinstance(row[0], datetime):
            continue                       # 원장 행 모양이 아니다
        t0 = row[0].replace(second=0, microsecond=0)
        t1 = t0 + timedelta(minutes=int(row[1] or 0))
        t = max(t0, lo)
        while t < min(t1, end):
            out.add(t)
            t += timedelta(minutes=1)
    return out


def _enb_counts_in(conn, mins: list[datetime]) -> dict[str, tuple[int, float]]:
    """eNB → (호가 있던 분 수, 시도 합) — 뺄 분(`_surge_minutes`)만. `enb_call_rate` 본 질의와 같은 식"""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT ENB_ID, COUNT(DISTINCT CASE WHEN ATTEMPT_CNT > 0 THEN EVENT_TIME END), "
            f"SUM(ATTEMPT_CNT) FROM {PM_ENB} WHERE EVENT_TIME IN ({', '.join(['%s'] * len(mins))}) "
            f"GROUP BY ENB_ID", tuple(mins))
        rows = cur.fetchall()
    return {str(e): (int(b or 0), float(a or 0)) for e, b, a in rows}


def mesh_people(conn, end: datetime, minutes: int = 60) -> dict[str, tuple[float, list[str]]]:
    """1km 메시 → `(평소 15분 VIDEO 고유 인원 평균, 셀 키 목록)` — `[end − minutes, end)`.

    16번 자동 대상(`faults._anchor_target`)이 쓴다. 셀은 graphio 판정과 같은 **주 메시 하나**
    (`WEIGHT` 최대)에 넣는다. `IMSI` 는 이 질의 밖으로 나가지 않는다. 창이 장애 시작 앞이라 gen 이
    다시 떠도 같은 값이다(`enb_call_rate` 와 같다). 체감 표는 graphio 가 쓴다 — 없으면 예외이고
    호출부가 군집 추첨으로 돌아간다
    """
    lo = end - timedelta(minutes=minutes)
    primary = """(SELECT ENB_ID, CELLNUM, AREA_CD FROM (
        SELECT ENB_ID, CELLNUM, AREA_CD, ROW_NUMBER() OVER (
                 PARTITION BY ENB_ID, CELLNUM ORDER BY WEIGHT DESC, AREA_CD) AS rn
        FROM CM_CELL_GEO_MAP WHERE AREA_LEVEL = 'MESH1K') AS m WHERE m.rn = 1)"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT ENB_ID, CELLNUM, AREA_CD FROM {primary} AS g")
        cells: dict[str, list[str]] = {}
        for enb, cellnum, mesh in cur.fetchall():
            cells.setdefault(str(mesh), []).append(f"{enb}-{cellnum}")
        cur.execute(
            f"SELECT t.AREA_CD, COUNT(*) FROM (SELECT g.AREA_CD, "
            f"FLOOR(UNIX_TIMESTAMP(k.EVENT_TIME) / 900) AS b, k.IMSI "
            f"FROM PM_COR_XP_SUB_1M k JOIN {primary} AS g "
            f"ON g.ENB_ID = k.ENB_ID AND g.CELLNUM = k.CELLNUM "
            # 사용자 행(2026-11-20 graphio `xp_agg.SUB_COLS`) — 동영상 판정은 `CLS_JUDGED` 의 비트 4
            # (`xp_agg.CLS_BIT["VIDEO"]`). 셀은 그 분 끝 셀이라 탐지 표결과 같은 귀속이다
            f"WHERE k.EVENT_TIME >= %s AND k.EVENT_TIME < %s AND (k.CLS_JUDGED & 4) > 0 "
            f"GROUP BY 1, 2, 3) AS t GROUP BY 1", (lo, end))
        rows = cur.fetchall()
    per = max(1.0, minutes / 15.0)
    return {str(m): (float(n) / per, cells.get(str(m), [])) for m, n in rows}


class EnbRate(dict):
    """`enb_call_rate` 의 결과 — 값은 D4 결의 λ, **`.mean` 은 분당 시도 평균**(같은 조회 · 같은 창).

    λ 는 지역 고르기에, 평균은 자연재해 폭주의 기준값(`faults._surge_base`)에 쓴다 — λ 는 무호 분
    비율로 깎인 값이라 "평소 몇 호인가"가 아니다. dict 그대로 비교·직렬화된다
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.mean: dict[str, float] = {}
        #: eNB → C-04 분모율(호 유형 3·4 분당 성공 평균 중 큰 쪽 · `_enb_success_rate`). 못 읽었으면 비어 있다
        self.success: dict[str, float] = {}


class PemdbWriter:
    """원시 xDR 적재 — 구간 멱등. **전부 로컬 Parquet 다**(2026-10-14).

    처음에는 C-Plane 만 MySQL 이었다(`GP_RAW_LTE_CALL_KPI`). 화면 SCR-06·07 과
    RCA 증거팩이 그 원시 레코드를 직접 조회해서 DB 에 둘 이유가 있었다.
    **그 조회가 1차 통계(`PM_COR_*_1M`)로 옮겨 가면서 이유가 없어졌다** —
    남은 소비자는 1분 집계뿐이고, 그것은 파일에서 더 빠르게 돈다.

    그래서 두 평면이 같은 모양이 되었다. 다른 것은 **보관 기간**뿐이다
    (`raw_parquet` 머리말의 표: U-Plane 10분 · C-Plane 1440분).

    `conn` 은 **여전히 받는다.** 1분 집계 `PM_ENB_KPI_1M`·`PM_ENB_CAUSE_1M`·
    `PM_EPC_KPI_1M_ORG` 가 MySQL 로 가고(`aggregate_all`) 호출부가 같은
    커넥션을 쓴다 — "MySQL 에는 통계만 올라간다".
    """

    def __init__(self, conn, mapping: XdrMapping,
                 uplane_root: Path | None = None,
                 uplane_retain_minutes: int = UPLANE_RETAIN_MINUTES,
                 cplane_root: Path | None = None,
                 cplane_retain_minutes: int = CPLANE_RETAIN_MINUTES):
        self.conn = conn
        self.map = mapping
        #: U-Plane Parquet 루트. **없으면 쓰지 않는다** — `write_uplane` 을
        #: 부르면 멈춘다. 경로를 기본값으로 숨기면 설정을 빠뜨린 실행이
        #: 엉뚱한 디렉터리에 쌓고, 집계는 그것을 못 찾아 0행이 된다.
        self.uplane_root = uplane_root
        self.uplane_retain_minutes = uplane_retain_minutes
        #: C-Plane Parquet 루트. 같은 이유로 **없으면 `write_xdr` 이 멈춘다.**
        self.cplane_root = cplane_root
        self.cplane_retain_minutes = cplane_retain_minutes
        #: 복제기(`replicate.Replicator`) — 있으면 쓰기 직전에 씨앗 한 분을 K배로. None 이면 그대로(기본)
        self.replicator = None
        #: 절단 · NULL 치환 횟수를 여러 스레드가 더한다(`start_xdr` · `write_uplane_all` 의 계열 동시 쓰기)
        self._count_lock = threading.Lock()
        self.clamped = 0
        #: 숫자 컬럼에 온 빈 문자열을 NULL 로 바꾼 횟수. **조용히 바꾸지
        #: 않는다** — 실측 분포가 내는 "모름"이라 정상이지만, 갑자기 늘면
        #: 생성 쪽이 바뀐 것이다.
        self.nulled = 0

    def write_xdr(self, ts: datetime, rows: list[list[str]], norep=None) -> int:
        """C-Plane 한 분을 **Parquet 파일로** 쓴다 — 구간 멱등이다.

        구 구현은 `DELETE` + `INSERT` 로 멱등을 얻었다. 지금은 그 분의 파일을
        덮어쓴다 — 임시 이름으로 쓴 뒤 `os.replace` 라 **읽는 쪽이 반쯤 쓰인
        파일을 보지 않는다**(같은 머신의 `corr` 가 그 분을 집계하러 들어온다).

        ## 153컬럼 전부 `pl.String` 이다

        `GP_RAW_LTE_CALL_KPI` 가 전부 varchar 였고 집계가 그 전제로 쓰여 있다
        (플래그는 문자열 `'1'`, "없음"은 센티널 `'0'`). 숫자로 접으면
        `'021'`·`'0'`·`''` 이 전부 다르게 접히고 **플래그 비교부터 어긋난다.**
        저장소만 바꾸는 작업이므로 표현은 그대로 둔다 — 근거는
        `CPLANE_FIELDS` 주석.

        ## 길이 절단은 유지한다

        Parquet 에는 길이 제한이 없다. 그래도 `varchar(n)` 폭으로 자르는 이유는
        **자르지 않으면 DB 시절과 다른 값이 집계에 들어가기 때문이다** —
        전후 동일성이 이 작업의 판정 기준이다(`write_uplane` 과 같은 태도).
        횟수는 세어서 보고한다. 조용히 자르면 값이 틀린 것을 모른다.

        ## 행 루프를 돌지 않는다

        구 `_row()` 는 행마다 Python 루프로 튜플을 만들며 폭을 쟀다 — 분당
        2만 행 × 153컬럼 = 306만 번의 비교다. 여기서는 프레임을 한 번에 세우고
        절단·계수를 polars 식으로 컬럼당 한 번 돌린다(`write_uplane` 이 같은
        이유로 그렇게 바뀌었다).
        """
        frames = self._xdr_frames(ts, rows, norep)
        if self.replicator is not None and self.replicator.k > 1:
            # 복제 — 쌍둥이 묶음마다 조각으로 이어 쓴다(K배 표를 한 번에 모으지 않는다 · `write_minute_parts`)
            n = raw_parquet.write_minute_parts(self.cplane_root, CPLANE_SERIES, ts, frames)
        else:
            n = raw_parquet.write_minute(self.cplane_root, CPLANE_SERIES, ts, frames)
        self._purge_cplane()
        return n

    def start_xdr(self, ts: datetime, rows: list[list[str]], norep=None):
        """C-Plane 한 분을 **뒤에서** 임시 파일까지 쓰기 시작한다 — `finish_xdr` 가 기다렸다가 제 이름으로 바꾼다(2026-12-09).

        분당 100만 콜(×8)에서 gen 한 분이 47~56초였다. 그중 C-Plane 복제 · 쓰기는 polars · pyarrow 가 하고 GIL 을 놓으므로,
        그동안 주 스레드가 U-Plane 을 생성(순수 Python)하게 겹친다. **바뀌는 것은 시간뿐이다** — 같은 행을 같은 순서로
        같은 파일에 쓰고, 파일이 제 이름으로 나타나는 때는 전처럼 U-Plane 다음이다(corr 의 분 완료 표식). 복제기는
        C-Plane 복제만 `_devices` 를 고치고 U-Plane 은 그것을 읽지 않는다(U-Plane 계열에 `IMEI` 가 없다) — 겹쳐도 값이 같다."""
        from concurrent.futures import ThreadPoolExecutor
        if self.cplane_root is None:                  # 뒤가 아니라 여기서 멈춘다 — 설정 결함은 바로 보여야 한다
            self._xdr_frames(ts, [])
        ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cplane-write")
        fut = ex.submit(lambda: raw_parquet.stage_minute(self.cplane_root, CPLANE_SERIES, ts,
                                                         self._xdr_frames(ts, rows, norep)))
        ex.shutdown(wait=False)
        return fut

    def finish_xdr(self, fut, discard: bool = False) -> int:
        """`start_xdr` 를 기다려 분 파일을 제 이름으로 바꾼다. ``discard`` 면 임시 파일을 지우고 끝낸다(U-Plane 쓰기가 실패한 분)"""
        n, tmp, path = fut.result()
        if discard:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            return n
        raw_parquet.commit_minute(tmp, path)
        self._purge_cplane()
        return n

    def _purge_cplane(self) -> None:
        # **쓴 뒤에 보존 정리를 돌린다** — 지우는 주체를 쓰는 쪽에 둔 것은
        # 그쪽이 "방금 어느 분을 썼는가"를 알기 때문이다(`write_uplane_all`
        # 과 같다). 기준은 벽시계가 아니라 디스크의 가장 늦은 분이다
        # (`raw_parquet.purge` 머리말 — 백필이 쓰는 즉시 지워지지 않게).
        if self.cplane_retain_minutes > 0:
            raw_parquet.purge(self.cplane_root, CPLANE_SERIES,
                              self.cplane_retain_minutes)

    def _xdr_frames(self, ts: datetime, rows: list[list[str]], norep=None):
        """C-Plane 한 분의 프레임(복제 전) — 절단 · 민감 필드 비우기 · 분 귀속 컬럼까지. 복제가 켜져 있으면 조각 반복자"""
        if self.cplane_root is None:
            raise RuntimeError(
                "C-Plane Parquet 루트가 없다 — PemdbWriter(cplane_root=...) 로 "
                "주거나 설정 pemdb1.cplane_parquet.root 를 채워라")
        names = self.map.columns[1:]            # EVENT_TIME 제외
        widths = self.map.widths[1:]
        # **열 지향으로 한 번에 세운다.** `orient="row"` 는 polars 쪽에서
        # 전치하므로 Python 루프가 없다. 생성기 값은 전부 `str` 이다.
        frame = pl.DataFrame(
            rows, schema={n: pl.String for n in names}, orient="row")
        if frame.height:
            # 절단 횟수를 **먼저 센다.** 자른 뒤에 세면 전부 폭 이하라 0 이
            # 나온다 — 구 구현이 자르면서 셌던 자리다.
            over = frame.select([
                (pl.col(n).str.len_chars() > w).sum().alias(n)
                for n, w in zip(names, widths) if w is not None
            ])
            with self._count_lock:
                self.clamped += int(sum(over.row(0)))
            frame = frame.with_columns([
                pl.col(n).str.slice(0, w)
                for n, w in zip(names, widths) if w is not None
            ])
        # **민감 필드는 컬럼을 남기고 값을 비운다**(2026-10-28 사용자 결정).
        # 일본은 `通信の秘密` 로 보관 자체를 문제로 본다 — API 경계에서 막는
        # 것(불변규칙 13)보다 한 단계 앞이다. 컬럼을 지우지 않는 이유는
        # `xdr_mapping` 이 154필드를 **위치로** 맞추기 때문이다 — 하나를 빼면
        # 뒤 필드가 전부 한 칸씩 밀린다. 읽는 쪽(graphio)은 이 셋을 고르지 않는다.
        frame = frame.with_columns([
            pl.lit("", dtype=pl.String).alias(n)
            for n in CPLANE_REDACTED if n in frame.columns
        ])
        frame = frame.with_columns(
            # 분 귀속 컬럼. **마이크로초 해상도**다 — 읽는 쪽이 `[lo, hi)`
            # 비교를 하므로 해상도가 달라지면 경계에서 어긋난다
            # (`write_uplane` 과 같은 처리).
            pl.lit(ts).cast(pl.Datetime("us")).alias(CPLANE_SLOT)
        ).select(self.map.columns)
        # 평소 배경 실패(`bgfail` · 12-10 사용자) — **복제가 끝난 최종 조각마다** 기록 한 건씩 따로 정한다. 씨앗에서 정하면
        # 쌍둥이가 같이 실패해 한 셀에 뭉친다(`bgfail` 머리말). 꺼져 있으면(비율 모두 0) 지금과 같다
        from . import bgfail
        if self.replicator is not None and self.replicator.k > 1:
            # ``norep`` — 주입이 새로 더한 호(`PemdbGen.last_norep_rows`)는 복제하지 않는다
            parts = self.replicator.iter_cplane(frame, norep=norep)
            if not bgfail.active():
                return parts
            return (bgfail.apply(f, self.map.fields, ts, self.map.widths) for f in parts)
        return bgfail.apply(frame, self.map.fields, ts, self.map.widths)

    def write_uplane(self, ts: datetime, series: str, rows: list[list[str]],
                     spec: UplaneSpec) -> int:
        """한 계열의 한 분을 **Parquet 파일로** 쓴다 — `write_xdr` 과 같은 구간
        멱등이다(같은 분을 다시 돌리면 그 파일을 덮어쓴다).

        `EVENT_TIME` 에는 **분 시각을 넣는다.** 규격 필드(`SummaryCreateTime`)는
        epoch 실수지만 분 귀속 컬럼은 `datetime` 이어야 하고, 1분 집계에 분 안의
        초는 쓰이지 않는다. `write_xdr` 이 C-Plane 에 하는 것과 같은 처리다 —
        같은 분의 C-Plane·U-Plane 이 한 Incident 로 상관되려면 분 귀속이 같아야
        한다. 파일 이름에도 그 분이 들어가지만 **컬럼을 지우지 않는다**: 읽는
        쪽이 파일 이름이 아니라 데이터로 분을 판정할 수 있어야 한다(이름과
        내용이 어긋나도 집계가 조용히 틀리지 않는다).

        응답시간 계열(`RESPONSE_TIME`·`REQUEST_TIME`·`REQUEST_FIRST_TIME`)은
        **원래의 epoch 값을 그대로 둔다.** 집계가 둘의 차이를 쓰므로 분 시각으로
        덮으면 모든 응답시간이 0 이 된다.

        ## 값을 컬럼 단위로 세운다

        구 구현은 행마다 Python 루프를 돌며 튜플을 만들었다. 여기서는 문자열
        컬럼을 먼저 세우고 캐스팅·절단을 polars 식으로 한 번에 돌린다 — 분당
        4.6만 행을 도는 자리라 행 루프가 틱 시간의 대부분이었다.

        **빈 문자열은 "모름"이고 숫자 컬럼에서 그 표현은 NULL 이다**(불변규칙
        17). 0 으로 채우면 `REPLY_CODE` 에서는 NOERROR(성공)가 되고
        `ANSWER_COUNT` 에서는 "응답 0건"이 되어, 모르는 것이 사실처럼 집계된다.
        실측 분포가 0.385% 확률로 그런 값을 낸다 — `data/profile.json` 의
        `dns.categorical` 에서 `ReplyCode`·`AnswerCount`·`QueryRetryCount` 가
        그렇다(원본 .dat 에 그렇게 들어 있었다).

        **캐스팅 실패는 막지 않는다.** DB 시절 `STRICT_TRANS_TABLES` 가
        `ERROR 1366` 으로 적재를 멈춘 자리이고, 조용히 NULL 로 삼키면 그
        카운터만 비어 추적할 수 없게 된다 — 에러가 나는 쪽이 낫다.
        """
        if self.uplane_root is None:
            raise RuntimeError(
                "U-Plane Parquet 루트가 없다 — PemdbWriter(uplane_root=...) 로 "
                "주거나 설정 pemdb1.uplane_parquet.root 를 채워라")
        cols: dict[str, pl.Series] = {}
        exprs: list[pl.Expr] = []
        for name, pos, kind, width in zip(spec.columns[1:], spec.picks,
                                          spec.kinds, spec.widths):
            cols[name] = pl.Series(name, [r[pos] for r in rows], dtype=pl.String)
            e = pl.col(name)
            if kind == "str":
                if width is not None:
                    # 폭을 넘기면 자른다 — DB 의 `varchar(n)` 과 같은 값이
                    # 집계에 들어가야 전후 결과가 같다. 횟수는 아래에서 센다.
                    e = e.str.slice(0, width)
            else:
                # 빈 문자열(공백만 있는 것까지) → NULL. 그 뒤 캐스팅한다.
                e = (pl.when(e.str.strip_chars() == "")
                       .then(None)
                       .otherwise(e)
                       .cast(raw_parquet.DTYPES[kind]))
            exprs.append(e.alias(name))

        frame = pl.DataFrame(cols)
        # 절단·NULL 치환 횟수를 **세어서 보고한다.** 조용히 바꾸면 값이 틀린
        # 것을 모른다. 벡터 연산이라 비용은 컬럼당 한 번이다.
        clamped = nulled = 0
        for name, kind, width in zip(spec.columns[1:], spec.kinds, spec.widths):
            if kind == "str":
                if width is not None and frame.height:
                    clamped += int(
                        frame.select(
                            (pl.col(name).str.len_chars() > width).sum()
                        ).item() or 0)
            elif frame.height:
                nulled += int(
                    frame.select(
                        (pl.col(name).str.strip_chars() == "").sum()
                    ).item() or 0)
        with self._count_lock:
            self.clamped += clamped
            self.nulled += nulled

        frame = frame.with_columns(exprs).with_columns(
            # 분 귀속 컬럼. `datetime` 이고 **마이크로초 해상도**다 — 분으로
            # 내린 값만 들어가지만, 읽는 쪽이 `[lo, hi)` 비교를 하므로
            # 해상도가 달라지면 경계에서 어긋난다.
            pl.lit(ts).cast(pl.Datetime("us")).alias(UPLANE_SLOT)
        ).select(spec.columns)
        # 평소 배경 실패(12-14 검토표 ④ · `realism`) — **복제가 끝난 최종 조각마다** 기록 한 건씩 따로 정한다(C-Plane `bgfail` 과
        # 같은 이유 · 씨앗에서 정하면 쌍둥이가 같이 실패해 한 셀에 뭉친다). 꺼져 있으면 지금과 같다
        from . import realism
        # 평소 HTTP 무응답도 같은 자리에서 기록 한 건마다(12-18 · `session.NORESP_PER_RECORD`) — 5xx 다음에 얹어 겹치지 않게
        noresp = series == "http"
        if self.replicator is not None and self.replicator.k > 1:
            parts = self.replicator.iter_uplane(series, frame)
            if realism.active():
                parts = (realism.apply_uplane(series, f, ts) for f in parts)
            if noresp:
                parts = (realism.apply_http_noresp(f, ts) for f in parts)
            return raw_parquet.write_minute_parts(self.uplane_root, series, ts, parts)
        out = realism.apply_uplane(series, frame, ts)
        if noresp:
            out = realism.apply_http_noresp(out, ts)
        return raw_parquet.write_minute(self.uplane_root, series, ts, out)

    def write_uplane_all(self, ts: datetime, batches: dict[str, list[list[str]]],
                         specs: dict[str, UplaneSpec]) -> dict[str, int]:
        """계열별 적재를 한 번에. 명세가 없는 계열은 **건너뛴다.**

        `uplane_specs` 가 꺼 둔 계열을 명세에서 빼므로, 여기서 그 계열의
        레코드는 버려진다. 생성은 했는데 적재되지 않는 상태를 조용히 두면
        "왜 비어 있나"를 추적할 수 없으니 호출부가 반환값으로 센다.

        **쓴 뒤에 보존 정리를 돌린다.** 10분치만 남긴다(사람 지시,
        2026-10-14) — 집계 여부를 보지 않는 이유는 `raw_parquet.purge`
        머리말에 있다. 지우는 주체를 쓰는 쪽에 둔 것은 그쪽이 "방금 어느 분을
        썼는가"를 알기 때문이다.
        """
        todo = [(s, rows) for s, rows in batches.items() if s in specs]
        if self.replicator is not None and self.replicator.k > 1 and len(todo) > 1:
            # **계열을 동시에 쓴다**(2026-12-09 · 분당 100만 콜). 계열마다 파일이 다르고 복제기는 읽기만 한다
            # (`replicate._expand` — 범위 · 셀 대응 · 앱 표). 복제 · 압축은 polars · pyarrow 가 GIL 을 놓고 한다.
            # 배수 1 은 전처럼 차례로 — 가벼워서 스레드를 띄울 값이 없다. 돌려주는 순서는 계열 순서 그대로다
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix="uplane-write") as ex:
                futs = {s: ex.submit(self.write_uplane, ts, s, rows, specs[s]) for s, rows in todo}
                out = {s: f.result() for s, f in futs.items()}
        else:
            out = {s: self.write_uplane(ts, s, rows, specs[s]) for s, rows in todo}
        if self.uplane_retain_minutes > 0:
            for series in out:
                raw_parquet.purge(self.uplane_root, series,
                                     self.uplane_retain_minutes)
        return out

    def last_event_time(self, series: str = CPLANE_SERIES) -> datetime | None:
        """마지막으로 쓴 분. 없으면 ``None`` — **epoch 로 떨어지지 않는다.**

        구 구현은 `SELECT MAX(EVENT_TIME)` 이었다. 원시가 파일로 나가면서
        디렉터리를 훑는다 — 파일 이름이 분이고, 이름이 있으면 그 분은 완성된
        것이다(근거는 `raw_parquet.minutes` 머리말).

        인자 이름이 `table` 에서 `series` 로 바뀌었다. **기본값으로 받던
        호출부는 그대로 돈다**(실제로 전부 기본값이다).
        """
        return raw_parquet.last_minute(self.cplane_root, series)


# --------------------------------------------------------------------------
# 1분 집계 — **원시는 Parquet, 산출물은 MySQL**
#
# 전에는 `INSERT INTO PM_* SELECT ... FROM GP_RAW_LTE_CALL_KPI` 로 MySQL 이
# 혼자 했다. 원시가 DB 를 떠나면서(2026-10-14) 집계 엔진을 polars 로 옮겼다 —
# graphio 쪽 `metrics/uplane_agg.py` 가 U-Plane 에서 먼저 밟은 길이고 같은
# 모양이다.
#
# **산출물은 그대로 MySQL 이다.** 이 세 테이블은 상용 `PM_*` 를 재현하는
# 것이고, 운영에서는 다른 주체가 넣어 준다 — PoC 가 그 자리를 대신 메운다.
# 원칙은 "MySQL 에는 통계만 올라간다".
#
# ## 조건식이 SQL 문자열에서 `pl.Expr` 로 바뀌었다
#
# Parquet 컬럼이 **여전히 전부 문자열**이므로(`CPLANE_FIELDS` 주석) 판정은
# 구 SQL 과 같다 — 플래그는 `= '1'`, "없음"은 센티널 `'0'`. 달라진 것은
# 표현형뿐이다. 식을 손으로 다시 쓰지 않고 헬퍼를 한 벌 두고 재사용한다.
# --------------------------------------------------------------------------

#: eNB 단위 대표 속성. CL_CELL_MAP 은 (ENB_ID, CELLNUM) 단위라 eNB 하나에
#: 여러 행이 있다. C_UID·MME_GRP_ID 는 eNB 당 유일(215/215 실측)하지만
#: EMS_ID 는 셀마다 다를 수 있어(855쌍) 대표값 하나를 고른다.
#:
#: **여전히 MySQL 질의다.** 마스터는 원시가 아니라 다른 주체가 관리하는
#: 테이블이고 파일로 나가지 않았다. 결과(약 3.2만 행)를 polars 로 받아
#: 조인한다 — LEFT JOIN 의 의미를 그대로 보존한다.
#: 테이블 이름은 `topo.table_name` 에서 받는다 — `CL_CELL_MAP` 은 로케일
#: 축이 없는 한 벌이고, 그 사실을 여기서 문자열로 다시 적으면 축이 두 벌이
#: 된다(한쪽만 고쳐질 때 조용히 갈라진다).
_ENB_MASTER_SQL = (
    "SELECT ENB_ID, MIN(C_UID) AS C_UID, MIN(MME_GRP_ID) AS MME_GRP_ID, "
    "       MIN(EMS_ID) AS EMS_ID "
    f"  FROM `{table_name('cellmap', 'kr')}` "
    "WHERE ENB_ID IS NOT NULL GROUP BY ENB_ID"
)

#: MySQL 에 한 번에 보낼 행 수. 너무 크면 `max_allowed_packet` 에 걸린다.
_AGG_BATCH = 2000


def _s(col: str) -> pl.Expr:
    return pl.col(col)


def _p_flag(col: str) -> pl.Expr:
    """플래그 1건. 상용 플래그는 `varchar(1)` 의 `'1'`/`'0'` 이다.

    구 `_flag()` 의 `COUNT(CASE WHEN x.col='1' THEN 1 END)` 와 같은 판정이다.
    `SUM(CASE..)` 를 쓰지 않은 이유(0행 그룹에서 NULL)는 polars 에서는
    해당되지 않지만, **값이 같아야 하므로 식 자체를 바꾸지 않는다.**
    """
    return pl.when(_s(col) == "1").then(1).otherwise(0)


def _p_drop() -> pl.Expr:
    """절단 — `DROP_FLAG` 가 섰고 해제 Cause 가 정상 종료가 **아닌** 것만.

    정상 종료를 절단으로 세면 이동이 잦은 지역이 상시 붉어진다(불변규칙 6).
    구 `_DROP` 과 같은 식이다.
    """
    return pl.when(
        (_s("DROP_FLAG") == "1")
        & ~_s("UECONTEXTRELEASE_CAUSE").is_in(list(NORMAL_RELEASE))
    ).then(1).otherwise(0)


def _p_end_only(lf: pl.LazyFrame) -> pl.LazyFrame:
    """완결 호만 — `ONGOINGFLAG = '2'`.

    **문자열로 비교한다.** Parquet 컬럼이 문자열이라 숫자로 비교하면 전량이
    탈락하고 집계가 0행이 된다 — 에러가 나지 않는 종류다(graphio
    `uplane_agg._counted` 가 반대 방향으로 같은 함정을 적어 두고 있다).
    """
    return lf.filter(_s("ONGOINGFLAG") == ONGOING_END)


def _p_derived() -> list[pl.Expr]:
    """`PM_*` 관례의 유도 컬럼. `EVENT_TIME` 에서 나온다 — 저장하는 값이지
    산식이 아니다. 구 SQL 의 `DATE_FORMAT` 세 개와 같다."""
    t = pl.col(CPLANE_SLOT)
    return [
        t.dt.strftime("%Y%m%d").alias("CDATE"),
        t.dt.strftime("%H").alias("CHOUR"),
        t.dt.strftime("%H%M").alias("CTIME"),
    ]


#: `_enb_master` 캐시 (2026-10-29). 전에는 1분마다 두 번(`aggregate_enb` ·
#: `aggregate_enb_cause`) `CL_CELL_MAP` 을 GROUP BY 로 다시 읽었다.
#:
#: **프로세스당 한 번 읽는다.** 생성기는 셀 목록을 기동 때 한 번 읽으므로
#: (`load_cells`) 마스터를 고쳐도 재기동 전에는 그 셀의 트래픽이 생기지 않는다
#: — 집계 쪽만 매분 새로 읽을 이유가 없다. 다시 읽는 것은 **처음 보는 eNB 가
#: 데이터에 나타났을 때**뿐이다.
#:
#: `absent` 는 다시 읽고도 마스터에 없던 eNB 다. 마스터에 없는 eNB 는 정상
#: 경로이고(LEFT JOIN 인 이유 · 불변규칙 12) 그것을 "처음 본다"로 세면 매분
#: 다시 읽게 되어 캐시가 무의미해진다.
_ENB_CACHE: dict = {"frame": None, "known": frozenset(), "absent": set()}


def _enb_master(conn, need: Iterable[str] = ()) -> pl.DataFrame:
    """eNB 대표 속성. ``need`` 는 이번 집계에 나온 eNB — 모르는 것이 있으면 다시 읽는다."""
    c = _ENB_CACHE
    unseen = {e for e in need if e is not None} - c["known"] - c["absent"]
    if c["frame"] is None or unseen:
        c["frame"] = _load_enb_master(conn)
        c["known"] = frozenset(c["frame"]["ENB_ID"].to_list())
        c["absent"] |= unseen - c["known"]
    return c["frame"]


def _load_enb_master(conn) -> pl.DataFrame:
    """eNB 대표 속성을 polars 프레임으로. 조인 키는 **평문 문자열**이다."""
    with conn.cursor() as cur:
        cur.execute(_ENB_MASTER_SQL)
        rows = cur.fetchall()
    schema = {"ENB_ID": pl.String, "C_UID": pl.String,
              "MME_GRP_ID": pl.String, "EMS_ID": pl.String}
    if not rows:
        return pl.DataFrame(schema=schema)
    # 값이 숫자로 올 수 있다(`C_UID` 가 int 인 스키마). 전부 문자열로 세운다 —
    # MySQL 에 되넣을 때 varchar 컬럼이라 표기가 같아야 한다.
    return pl.DataFrame(
        [[None if v is None else str(v) for v in r] for r in rows],
        schema=schema, orient="row")


def _scan_cplane(root: Path | None, lo: datetime,
                 hi: datetime) -> pl.LazyFrame | None:
    """`[lo, hi)` 구간의 C-Plane 원시. 파일이 없으면 ``None``.

    **``None`` 과 0행은 다른 사실이다** — 파일이 없으면 그 구간에 원천이 안 온
    것이고, 0행이면 원천은 왔는데 레코드가 없는 것이다(불변규칙 17).

    파일 선택은 프루닝이고 구간 판정은 **데이터가 한다** — 이름과 내용이
    어긋나도 집계가 조용히 틀리지 않게 `EVENT_TIME` 으로 한 번 더 거른다
    (graphio `raw_parquet.scan` 과 같은 태도).
    """
    if root is None:
        return None
    mins = raw_parquet.minutes(root, CPLANE_SERIES, lo, hi)
    if not mins:
        return None
    files = [raw_parquet.minute_path(root, CPLANE_SERIES, m) for m in mins]
    col = pl.col(CPLANE_SLOT)
    return (pl.scan_parquet(files)
              .filter((col >= pl.lit(lo)) & (col < pl.lit(hi))))


def _wipe_insert(conn, table: str, time_col: str, cols: list[str],
                 frame: pl.DataFrame, lo: datetime, hi: datetime) -> int:
    """`[lo, hi)` 를 지우고 다시 넣는다 — 구 `DELETE` + `INSERT` 와 같다.

    **범위 DELETE 다.** U-Plane 쪽(`uplane_agg._wipe`)이 "파일이 있는 분만"
    지우는 것과 다른데, 이유는 보관 기간이다 — 거기는 원시가 10분뿐이라
    범위를 통째로 지우면 되살릴 수 없는 과거 집계가 날아간다. 여기는 호출부가
    항상 **방금 쓴 분**(또는 백필 구간)만 넘기므로 범위와 재생 가능 구간이
    같다.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"DELETE FROM `{table}` WHERE {time_col} >= %s AND {time_col} < %s",
            [lo, hi])
        n = 0
        if frame.height:
            names = ",".join(f"`{c}`" for c in cols)
            marks = ",".join(["%s"] * len(cols))
            sql = f"INSERT INTO `{table}` ({names}) VALUES ({marks})"
            rows = frame.select(cols).rows()
            for i in range(0, len(rows), _AGG_BATCH):
                cur.executemany(sql, rows[i:i + _AGG_BATCH])
            n = len(rows)
    conn.commit()
    return n


def aggregate_enb(conn, lo: datetime, hi: datetime,
                  cplane_root: Path | None = None) -> int:
    """C-Plane Parquet → `PM_ENB_KPI_1M`.

    키는 (EVENT_TIME, FIRST_ENB_ID, CALL_TYPE) 다. CALL_TYPE 을 섞으면 트래픽
    구성비가 바뀔 때 품질이 그대로여도 소통률이 움직인다(불변규칙 3).

    비율은 저장하지 않는다 — 분자·분모만 담고 상위 계층이 `SUM()` 후 나눈다
    (불변규칙 2). 레코드가 없는 (분, eNB) 조합은 **행을 만들지 않는다**
    (불변규칙 4 — 결측을 0으로 채우지 않는다).

    채우지 못한 컬럼은 NULL 로 둔다. 모름을 0으로 적으면 운영자가 무해하다는
    뜻으로 읽는다(불변규칙 17):
      · BTS_NAME        — CM_CELL_REP_RU_LOC.RU_NAME 의 한글이 깨져 있다
      · COMPANY/REGION/BRANCH/OPTEAM/PART_ID — eNB→조직 매핑 테이블이 없다
      · MNO · EX_*      — 상용 산출 정의를 확인하지 못했다 (README 참조)

    ## `UNIQ_IMSI_CNT` 가 MySQL 과 갈릴 수 있고, polars 가 맞다

    구 `COUNT(DISTINCT x.IMSI)` 는 컬럼 collation(`utf8mb3_general_ci`)을
    따라 **대소문자를 무시**했다. polars 는 바이트 비교다 — 운영에서 IMSI 가
    암호문으로 오면 `A` 와 `a` 는 다른 가입자이므로 이쪽이 옳다(불변규칙 14).
    로컬 합성 평문에서는 실측 차이가 0 이다(distinct 20,000 양쪽 동일).
    """
    lf = _scan_cplane(cplane_root, lo, hi)
    cols = ["EVENT_TIME", "CDATE", "CHOUR", "CTIME", "ENB_ID", "CALL_TYPE",
            "C_UID", "MME_GRP_ID", "EMS_ID",
            "ATTEMPT_CNT", "SUCCESS_CNT", "DROP_CNT",
            "DATA_ATTEMPT_CNT", "DATA_SUCESS_CNT",
            "IMS_ATTEMPT_CNT", "IMS_SUCESS_CNT",
            "UNIQ_IMSI_CNT", "DETACH_CNT"]
    if lf is None:
        # 원천이 없다. **지우기만 하고 0 을 넣지 않는다** — 0 행을 쓰면
        # "값이 0" 과 "원천이 없음" 이 구분되지 않는다(불변규칙 17).
        return _wipe_insert(conn, PM_ENB, "EVENT_TIME", cols,
                            pl.DataFrame(), lo, hi)
    enb = _s("FIRST_ENB_ID")
    frame = (
        _p_end_only(lf)
        # 노드·셀 ID 가 없는 레코드는 그 축에 계상할 수 없다. 0 으로 채우면
        # 존재하지 않는 eNB 0 번의 장애가 만들어진다(불변규칙 4).
        .filter(enb.is_not_null() & (enb != ""))
        .group_by([CPLANE_SLOT, "FIRST_ENB_ID", "CALL_TYPE"])
        .agg([
            _p_flag("ATTEMPT_FLAG").sum().alias("ATTEMPT_CNT"),
            _p_flag("SUCCESS_FLAG").sum().alias("SUCCESS_CNT"),
            _p_drop().sum().alias("DROP_CNT"),
            _p_flag("DATA_ATTEMPT_FLAG").sum().alias("DATA_ATTEMPT_CNT"),
            _p_flag("DATA_SUCCESS_FLAG").sum().alias("DATA_SUCESS_CNT"),
            _p_flag("IMS_ATTEMPT_FLAG").sum().alias("IMS_ATTEMPT_CNT"),
            _p_flag("IMS_SUCCESS_FLAG").sum().alias("IMS_SUCESS_CNT"),
            # `COUNT(DISTINCT)` 는 NULL 을 세지 않는다. polars `n_unique()` 는
            # NULL 을 하나의 값으로 세므로 먼저 버린다.
            _s("IMSI").drop_nulls().n_unique().alias("UNIQ_IMSI_CNT"),
            _p_flag("DETACH_FLAG").sum().alias("DETACH_CNT"),
        ])
        .rename({"FIRST_ENB_ID": "ENB_ID"})
        .with_columns(_p_derived())
        .collect()
    )
    # LEFT JOIN 이다 — 마스터에 없는 eNB 도 행이 남아야 한다. `how="left"` 가
    # 그 의미이고, 없으면 그 eNB 의 트래픽이 통째로 사라진다(불변규칙 12).
    frame = frame.join(_enb_master(conn, frame["ENB_ID"].unique().to_list()),
                       on="ENB_ID", how="left")
    return _wipe_insert(conn, PM_ENB, "EVENT_TIME", cols, frame, lo, hi)


def aggregate_enb_cause(conn, lo: datetime, hi: datetime,
                        cplane_root: Path | None = None) -> int:
    """C-Plane Parquet → `PM_ENB_CAUSE_1M`.

    CAUSE 표기는 CAUSE_DEF·CD_CAUSE 를 따른다 — `C_<IF_PROTO 2자리><Cause 6자리>`
    (실측: `C_02000504` = S1MME_S1AP + Cause 504).

    **First Error 구간이 원인이고 하류 Cause 는 증상이다**(불변규칙 7). 그래서
    First Error 쪽을 주로 담고, S1AP 해제 Cause 는 정상 종료를 뺀 비정상만
    따로 담는다. 두 갈래를 구 SQL 이 `UNION ALL` 로 합쳤고 여기서는
    `pl.concat` 이다.

    `LPAD` 의 polars 판이 `str.pad_start` 다. **`'0'` 센티널을 걸러낸 뒤**
    채우므로 `C_02000000` 같은 가짜 코드가 생기지 않는다 — 구 SQL 의
    `NOT IN ('', '0')` 조건과 같은 자리다.
    """
    cols = ["EVENT_TIME", "CDATE", "CHOUR", "CTIME", "ENB_ID", "CALL_TYPE",
            "C_UID", "MME_GRP_ID", "EMS_ID", "CAUSE_TYPE", "CAUSE", "CAUSE_CNT"]
    lf = _scan_cplane(cplane_root, lo, hi)
    if lf is None:
        return _wipe_insert(conn, PM_ENB_CAUSE, "EVENT_TIME", cols,
                            pl.DataFrame(), lo, hi)
    enb = _s("FIRST_ENB_ID")
    base = _p_end_only(lf).filter(enb.is_not_null() & (enb != ""))

    def code(proto: pl.Expr, cause: pl.Expr) -> pl.Expr:
        """`C_<proto 2자리><cause 6자리>`. 구 `CONCAT('C_', LPAD(..), LPAD(..))`."""
        return pl.concat_str([
            pl.lit("C_"),
            proto.str.pad_start(2, "0"),
            cause.str.pad_start(6, "0"),
        ])

    # ① First Error 갈래. `IF_PROTO_NAME` 으로 CAUSE_TYPE 을 붙이고, 표에 없는
    #    구간은 `'NONE'` 이다 — 구 SQL 의 `CASE ... ELSE 'NONE'` 과 같다.
    proto = _s("FIRST_ERROR_INTERFACE_PROTOCOL")
    ctype = proto
    for k, v in IF_PROTO_NAME.items():
        ctype = pl.when(proto == k).then(pl.lit(v)).otherwise(ctype)
    first = (
        base.filter(~_s("FIRST_ERROR_CAUSE").is_in(["", NONE_CODE]))
            .with_columns([
                pl.when(proto.is_in(list(IF_PROTO_NAME)))
                  .then(ctype).otherwise(pl.lit("NONE")).alias("CAUSE_TYPE"),
                code(proto, _s("FIRST_ERROR_CAUSE")).alias("CAUSE"),
            ])
    )
    # ② S1AP 해제 Cause 갈래 — 정상 종료 14종은 뺀다(불변규칙 6).
    rel = (
        base.filter(~_s("UECONTEXTRELEASE_CAUSE")
                    .is_in(["", NONE_CODE, *NORMAL_RELEASE]))
            .with_columns([
                pl.lit("S1AP").alias("CAUSE_TYPE"),
                code(pl.lit("02"), _s("UECONTEXTRELEASE_CAUSE")).alias("CAUSE"),
            ])
    )
    keys = [CPLANE_SLOT, "FIRST_ENB_ID", "CALL_TYPE", "CAUSE_TYPE", "CAUSE"]
    frame = (
        pl.concat([first.select(keys), rel.select(keys)])
          .group_by(keys)
          .agg(pl.len().alias("CAUSE_CNT"))
          .rename({"FIRST_ENB_ID": "ENB_ID"})
          .with_columns(_p_derived())
          .collect()
    )
    frame = frame.join(_enb_master(conn, frame["ENB_ID"].unique().to_list()),
                       on="ENB_ID", how="left")
    return _wipe_insert(conn, PM_ENB_CAUSE, "EVENT_TIME", cols, frame, lo, hi)


def aggregate_epc(conn, lo: datetime, hi: datetime,
                  cplane_root: Path | None = None) -> int:
    """C-Plane Parquet → `PM_EPC_KPI_1M_ORG` (MME/SGW/PGW 노드 축).

    한 레코드가 세 노드에 **모두** 계상된다 — 노드마다 따로 보는 지표이므로
    중복이 아니다. 그래서 이 테이블의 `ATTEMPT_CNT` 총합은 eNB 테이블의 약
    3배가 된다. **이것을 롤업에서 더하면 안 된다.**

    MCC/MNC/MNO 는 가입자 차원이라 노드·분 단위 집계에 단일 값이 없다. 임의로
    고르면 없는 사실을 만들므로 NULL 로 둔다(불변규칙 17).
    """
    cols = ["EVENT_TIME", "CDATE", "CHOUR", "CTIME", "NODE_TYPE", "NODE_ID",
            "CALL_TYPE", "ATTEMPT_CNT", "SUCCESS_CNT", "DROP_CNT",
            "DATA_ATTEMPT_CNT", "DATA_SUCESS_CNT",
            "IMS_ATTEMPT_CNT", "IMS_SUCESS_CNT",
            "UNIQ_IMSI_CNT", "DETACH_CNT"]
    lf = _scan_cplane(cplane_root, lo, hi)
    if lf is None:
        return _wipe_insert(conn, PM_EPC, "EVENT_TIME", cols,
                            pl.DataFrame(), lo, hi)
    base = _p_end_only(lf)
    legs = []
    for kind, col in (("MME", "MME_ID"), ("SGW", "SGW_ID"), ("PGW", "PGW_ID")):
        c = _s(col)
        legs.append(
            base.filter(c.is_not_null() & (c != ""))
                .with_columns([pl.lit(kind).alias("NODE_TYPE"),
                               c.alias("NODE_ID")])
                .group_by([CPLANE_SLOT, "NODE_TYPE", "NODE_ID", "CALL_TYPE"])
                .agg([
                    _p_flag("ATTEMPT_FLAG").sum().alias("ATTEMPT_CNT"),
                    _p_flag("SUCCESS_FLAG").sum().alias("SUCCESS_CNT"),
                    _p_drop().sum().alias("DROP_CNT"),
                    _p_flag("DATA_ATTEMPT_FLAG").sum().alias("DATA_ATTEMPT_CNT"),
                    _p_flag("DATA_SUCCESS_FLAG").sum().alias("DATA_SUCESS_CNT"),
                    _p_flag("IMS_ATTEMPT_FLAG").sum().alias("IMS_ATTEMPT_CNT"),
                    _p_flag("IMS_SUCCESS_FLAG").sum().alias("IMS_SUCESS_CNT"),
                    _s("IMSI").drop_nulls().n_unique().alias("UNIQ_IMSI_CNT"),
                    _p_flag("DETACH_FLAG").sum().alias("DETACH_CNT"),
                ])
        )
    # 세 축을 한 프레임으로 모은다. `NODE_TYPE` 이 키에 있으므로 섞이지
    # 않는다 — 축별로 따로 INSERT 하면 멱등 삭제 범위를 세 번 계산해야 한다.
    frame = pl.concat(legs).with_columns(_p_derived()).collect()
    return _wipe_insert(conn, PM_EPC, "EVENT_TIME", cols, frame, lo, hi)


def aggregate_all(conn, lo: datetime, hi: datetime,
                  cplane_root: Path | None = None) -> dict[str, int]:
    """[lo, hi) 구간의 1분 집계 전부. 구간 멱등이다.

    ``cplane_root`` 가 ``None`` 이면 세 테이블의 그 구간을 **비우기만** 한다 —
    원천이 없는 것을 0 으로 적지 않는다(불변규칙 17).
    """
    return {
        PM_ENB: aggregate_enb(conn, lo, hi, cplane_root),
        PM_ENB_CAUSE: aggregate_enb_cause(conn, lo, hi, cplane_root),
        PM_EPC: aggregate_epc(conn, lo, hi, cplane_root),
    }

# --------------------------------------------------------------------------
# 보존 정리 — 파티션 단위로 버린다
# --------------------------------------------------------------------------

#: 생성기가 **쓰는** 테이블과 그 시각 컬럼 — 보존 정리의 대상이다.
#:
#: **기준은 접두가 아니라 쓰기 주체다.** `GP_RAW_LTE_CALL_KPI` 는 이름이 `GP_`
#: 지만 **생성기가 쓰는 원시 XDR** 이므로 여기 들어간다. 빼면 두 가지가 같이
#: 깨진다 — 디스크가 무한히 자라고, `ensure_partitions` 가 앞을 늘려 주지
#: 않아 범위를 벗어난 분이 전부 `pmax` 한 칸에 몰려 프루닝이 죽는다(에러 없이
#: 느려진다).
#:
#: **원시 xDR 4종이 전부 여기 없다**(2026-10-14). U-Plane 3종이 먼저,
#: C-Plane(`lte_call`)이 뒤이어 MySQL 을 떠나 로컬 Parquet 가 됐다. 보존은
#: 파티션 드롭이 아니라 파일 삭제다(`raw_parquet.purge` — U-Plane 10분 ·
#: C-Plane 1440분). 그래서 **남은 것은 1분 집계 세 테이블뿐이고**, 이름은
#: `WRITTEN_TABLES` 그대로 둔다(쓰기 주체 기준이라는 뜻이 변하지 않았다).
#:
#: **`GP_KPI_*`·`GP_INCIDENT` 류 분석 산출물은 넣지 않는다.** 그것은 graphio 가
#: 쓰고 (`graphio/store/tables.py:RESETTABLE_TABLES`), 남의 산출물을 생성기가
#: 지우면 두 주체가 같은 행을 다툰다. graphio 가 Incident 를 쓰는 중에 생성기가
#: 그 파티션을 떨어뜨리면 분석 결과만 사라지고 에러는 나지 않는다 — 운영자
#: 화면에서는 "장애 없음"으로 보인다(불변규칙 17 이 금지하는 형태).
#: `CL_*`·`CM_*` 마스터도 대상이 아니다 — 다른 주체가 관리하고 시각 컬럼이 없다.
WRITTEN_TABLES: tuple[tuple[str, str], ...] = (
    (PM_ENB, "EVENT_TIME"),
    (PM_ENB_CAUSE, "EVENT_TIME"),
    (PM_EPC, "EVENT_TIME"),
)


#: 시간 파티션의 보관 시간. **지금 이 입도의 테이블이 없다**(2026-10-14).
#:
#: 원시 xDR 4종만 시간 파티션이었고 전부 로컬 Parquet 로 나갔다. 남은
#: `PM_*` 셋은 일 파티션이라 `retain_days` 를 따른다.
#:
#: **상수를 지우지 않는 이유**: `purge_partitions` 가 입도별로 분기하고
#: (`_GRAIN_BY_LEN`) 호출부가 이 값을 로그에 찍는다. 시간 파티션 테이블이
#: 다시 생기면 그때 쓸 값이고, 지우면 분기 자체가 없어져 그런 테이블이
#: 생겼을 때 **아무것도 지우지 않는다** — 에러 없이 디스크가 자란다.
#:
#: C-Plane Parquet 보관(`CPLANE_RETAIN_MINUTES` = 1440분)이 이 값과 같은
#: 창인 것은 **일부러 맞춘 것이다** — 저장소를 바꾼 것이 조회 가능 범위를
#: 조용히 줄이지 않게 하려는 것이다.
RETAIN_HOURS = 24

#: 끊을 수 있는 계열. **`UPLANE_SERIES` + `lte_call` 이다.**
#:
#: 목록을 따로 적지 않고 거기서 유도한다 — 계열이 늘 때 한쪽만 고쳐지면
#: "끊었는데 계속 나온다"가 되고, 에러는 나지 않는다.
#:
#: `lte_call` 을 넣는 이유는 **그것만 끊는 상황이 실제로 있다** — 상용에서
#: C-Plane 프로브와 U-Plane 프로브가 따로 붙으므로 한쪽만 미연동일 수 있다.
#: 다만 여기서는 그 역이 성립하지 않는다: 호가 없으면 세션이 없으므로
#: `lte_call` 차단은 U-Plane 까지 멈춘다(`PemdbGen.set_blocked`).
BLOCKABLE_SERIES: tuple[str, ...] = ("lte_call",) + tuple(UPLANE_SERIES)

#: 파티션 이름 → 입도. **이름 길이로 판정한다.**
#:
#: `pYYYYMMDD`(9자)는 일, `pYYYYMMDDHH`(11자)는 시간이다. 입도를 코드에
#: 적어 두지 않는 이유: 테이블마다 다르고(원시 4종은 시간, `PM_*` 는 일),
#: DDL 을 바꿀 때 한쪽만 고쳐지면 **조용히 안 지워진다.** DB 가 정본이다.
_GRAIN_BY_LEN: dict[int, str] = {9: "day", 11: "hour"}

#: 입도별 파티션 이름 포맷. 이름은 그 구간의 **시작** 시각이고 상한은 +1단위다.
_GRAIN_FMT: dict[str, str] = {"day": "%Y%m%d", "hour": "%Y%m%d%H"}

#: 입도별 한 칸의 길이.
_GRAIN_STEP: dict[str, timedelta] = {
    "day": timedelta(days=1),
    "hour": timedelta(hours=1),
}


def _table_partitions(conn, database: str, table: str
                      ) -> tuple[str | None, list[tuple[str, datetime]]]:
    """`(입도, [(이름, 상한)])`. `pmax`(MAXVALUE)는 제외한다.

    입도는 파티션 **이름 길이**로 읽는다(`_GRAIN_BY_LEN`). 테이블이 섞여
    있기 때문이다 — 원시 4종은 시간 파티션이고 `PM_*` 는 일 파티션이다.
    이름이 규칙을 벗어나면 입도를 `None` 으로 돌려주고, 호출부는 그 테이블을
    건드리지 않는다(상용 원본이 다른 표기를 쓸 수 있다).

    `PARTITION_DESCRIPTION` 은 `'2026-10-14 00:00:00'`(따옴표 포함) 꼴이다 —
    RANGE COLUMNS 의 상한이고, 그 값 **미만**이 그 파티션에 들어간다.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT PARTITION_NAME, PARTITION_DESCRIPTION FROM information_schema.PARTITIONS "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND PARTITION_NAME IS NOT NULL "
            "ORDER BY PARTITION_ORDINAL_POSITION",
            [database, table],
        )
        rows = cur.fetchall()
    out: list[tuple[str, datetime]] = []
    grains: set[str] = set()
    for name, desc in rows:
        text = (desc or "").strip().strip("'")
        if text.upper() == "MAXVALUE":
            continue
        g = _GRAIN_BY_LEN.get(len(name))
        if g is None or not name[1:].isdigit():
            continue        # 상용 원본의 다른 표기 — 손대지 않는다
        try:
            out.append((name, datetime.fromisoformat(text)))
        except ValueError:
            continue
        grains.add(g)
    # 한 테이블에 두 입도가 섞이면 판정할 수 없다. 건드리지 않는 쪽이 안전하다.
    grain = grains.pop() if len(grains) == 1 else None
    return grain, out


def ensure_partitions(conn, database: str, ahead_hours: int = 48,
                      ahead_days: int = 3) -> dict[str, list[str]]:
    """앞으로 쓸 파티션을 `pmax` 에서 떼어 미리 만든다. **입도별로 다르게.**

    **드롭만 하고 추가하지 않으면 파티션 체계가 조용히 죽는다.** 범위를 벗어난
    분은 전부 `pmax` 한 칸에 들어가고, 그러면 시각 범위 조건으로 프루닝이
    안 돼 질의마다 전체 스캔이 된다 — 에러는 나지 않고 느려질 뿐이라 알아채기
    어렵다.

    **생성기가 꺼져 있는 동안은 아무것도 하지 않아도 된다** — 쓰지 않으면
    담을 그릇도 필요 없다. 대신 **다시 켤 때 적재보다 먼저 돌아야 한다.**
    오래 쉬었으면 마지막 상한이 과거일 수 있고, 그 상태로 적재하면 그 분이
    `pmax` 로 흘러간다. 그래서 `want` 는 "오늘+N"이 아니라 **현재 시각 기준**
    이다 — 구 구현은 전자여서, 상한이 이미 더 뒤면 `new` 가 빈 리스트가 되고
    조용히 아무것도 하지 않았다.

    공백 구간은 따로 메우지 않는다. RANGE 파티션은 앞 칸의 상한 이상을 다음
    칸이 받으므로, 쉬는 동안의 빈 구간은 현재 칸이 흡수한다. 그 구간에 데이터가
    없으니 프루닝 효율만 미미하게 떨어진다.

    `pmax` 가 비어 있으면 REORGANIZE 는 메타데이터 변경에 가깝다(실측 수십 ms).
    """
    out: dict[str, list[str]] = {}
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    for table, _col in WRITTEN_TABLES:
        grain, parts = _table_partitions(conn, database, table)
        if grain is None or not parts:
            continue            # 파티션이 없거나 이름 규칙이 다르다
        step = _GRAIN_STEP[grain]
        fmt = _GRAIN_FMT[grain]
        if grain == "hour":
            base = now
            span = ahead_hours
        else:
            base = now.replace(hour=0)
            span = ahead_days
        have = {u for _n, u in parts}
        last = max(have)
        # **현재 칸부터** 센다. 쉬다 켠 경우 여기가 과거보다 뒤라 공백을 넘는다.
        want = [base + step * (i + 1) for i in range(span + 1)]
        new = [u for u in want if u not in have and u > last]
        if not new:
            continue
        spec = ", ".join(
            f"PARTITION p{(u - step):{fmt}} "
            f"VALUES LESS THAN ('{u:%Y-%m-%d %H:%M:%S}') ENGINE = InnoDB"
            for u in new)
        with conn.cursor() as cur:
            cur.execute(
                f"ALTER TABLE `{table}` REORGANIZE PARTITION pmax INTO "
                f"({spec}, PARTITION pmax VALUES LESS THAN (MAXVALUE) ENGINE = InnoDB)")
        out[table] = [f"p{(u - step):{fmt}}" for u in new]
    return out


def pmax_rows(conn, database: str) -> dict[str, int]:
    """`pmax` 에 쌓인 행 수. **0 이 아니면 파티션 관리가 멈춘 것이다.**

    범위를 벗어난 분이 거기 모이고, 그 상태는 에러를 내지 않는다 — 질의가
    느려질 뿐이다. 그래서 호출부가 이것을 보고 경고한다.
    """
    out: dict[str, int] = {}
    with conn.cursor() as cur:
        for table, _col in WRITTEN_TABLES:
            cur.execute(
                "SELECT TABLE_ROWS FROM information_schema.PARTITIONS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND PARTITION_NAME='pmax'",
                [database, table],
            )
            row = cur.fetchone()
            if not row or not row[0]:
                continue
            # 추정치라 정확한 수를 세려면 COUNT(*) 가 필요하다. 여기서는
            # "0 인가 아닌가"만 쓰므로 추정으로 충분하다 — 매 틱 전수 집계를
            # 하면 그게 더 비싸다.
            cur.execute(f"SELECT COUNT(*) FROM `{table}` PARTITION (pmax)")
            n = int(cur.fetchone()[0])
            if n:
                out[table] = n
    return out


def purge_partitions(conn, database: str, retain_hours: int = 24,
                     retain_days: int = 1) -> dict[str, int]:
    """보관 기간을 지난 파티션을 떨어뜨린다. **입도별로 다른 기간을 쓴다.**

    원시 xDR 4종은 시간 파티션이라 24시간 입도로 자른다. 일 파티션(`PM_*`)은
    `retain_days` 다.

    **이름을 문자열로 비교하지 않는다.** 구 구현은
    `name[1:] < cutoff.strftime('%Y%m%d')` 였고, 시간 파티션 이름은 10자라
    자릿수가 어긋나 비교가 틀렸다 — `'2026101400' < '20261013'` 이 거짓이
    되어 **에러 없이 아무것도 지우지 않았다.** 지금은 상한을 `datetime` 으로
    파싱해 비교한다.

    `DELETE` 를 쓰지 않는 이유는 비용이다. 분당 2만 호면 하루가 1,000만 행이
    넘고, 그만큼을 `DELETE` 로 지우면 모든 행이 undo log·바이너리 로그를 타며
    인덱스를 갱신한다. `DROP PARTITION` 은 테이블스페이스 파일을 지우는 일이라
    행 수와 거의 무관하다.

    **상한이 cutoff 이하인 칸만** 떨어뜨린다. 상한은 "그 값 미만"이 들어 있다는
    뜻이므로, 상한 ≤ cutoff 면 그 칸의 모든 행이 보관 기간 밖이다.
    """
    now = datetime.now()
    cut = {"hour": now - timedelta(hours=retain_hours),
           "day": now - timedelta(days=retain_days)}
    out: dict[str, int] = {}
    for table, _col in WRITTEN_TABLES:
        grain, parts = _table_partitions(conn, database, table)
        if grain is None or not parts:
            continue
        cutoff = cut[grain]
        drop = [n for n, upper in parts if upper <= cutoff]
        # **전부 떨어뜨리지 않는다.** 파티션이 하나도 없는 테이블은 RANGE
        # 정의가 `pmax` 만 남아, 그 뒤 모든 적재가 거기로 몰린다.
        if len(drop) >= len(parts):
            drop = drop[:-1]
        if not drop:
            continue
        with conn.cursor() as cur:
            for name in drop:
                cur.execute(f"ALTER TABLE `{table}` DROP PARTITION `{name}`")
        out[table] = len(drop)
    return out


# --------------------------------------------------------------------------
# 장애 주입 — 시나리오 배치와 정답(ground truth)
# --------------------------------------------------------------------------

#: pemdb1 에서 돌릴 수 없는 시나리오와 그 이유.
#: **억지로 만들지 않는다.** 원천 XDR 이 없는데 값을 지어내면 PoC 가 거짓말을
#: 한다 — 룰은 발동하고 채점은 올라가지만 운영에서는 아무것도 재현되지 않는다.
#: 미연동으로 남기고 보고하는 것이 불변규칙 17 의 취지다.
#: 지금은 비어 있다. **U-Plane 세 종(SC-05·06·07)이 2026-10-13 에 풀렸다** —
#: `GP_RAW_TRANSPORT`·`GP_RAW_DNS`·`GP_RAW_HTTP` 를 만들고 적재 경로를
#: 붙였다(`UPLANE_FIELDS` · `PemdbWriter.write_uplane`).
#:
#: 풀기 전에 **변조기가 건드리는 필드가 실제로 적재되는지** 대조했다. 규격
#: 415필드 중 55개만 적재하므로, 변조는 됐는데 그 컬럼이 안 실리면 **장애가
#: 주입되지 않고 채점만 0% 로 나온다** — 에러가 없는 종류다.
#:
#:   SC-05 `_dns_degradation`   6/7 적재 (`ResolvedIP` 만 빠짐)
#:   SC-06 `_external_server`   3/4 적재 (`HTTP_Total_Response_PayloadSize` 빠짐)
#:   SC-07 `_transport_loss`    4/4 적재
#:
#: 빠진 둘은 **1분 집계가 읽지 않는다**(`graphio/metrics/cell_agg.py` 의
#: `_u_cell_specs`). 판정 신호는 각각 `ReplyCode=2`/`ResponseTime=0` →
#: `DNS_FAIL`·`DNS_NORESP`, `StatusCode` 5xx → `HTTP_5XX`,
#: down 재전송·`DnlinkRTTTime` → `RETRANS_DN`·`RTT_DN_TIME` 이라 전부 살아 있다.
UNSUPPORTED: dict[str, str] = {}

#: 돌아가는 전부 — **22 시나리오 + 하위 변형 2 = 24**(2026-10-22, V3).
#:
#: 구 벤치마크에서 SC-05·SC-06 은 C-Plane 이벤트가 0건이어서 탐지 자체가
#: 불가능했고, 그것이 탐지율 저하가 아니라 **채점 상한**이었다. 지금은 24종
#: 전부가 Incident 를 만들 경로를 갖는다 — 신규 축 둘(`U-12 NODE`·D4)은
#: graphio 쪽에 함께 들어갔다.
#:
#: **순서가 배치 순서다**(`build_scenarios` 가 이 순서로 구간을 나눈다).
#: 하위 변형(`SC-03b` 등)을 원본 바로 뒤에 두어, 짧은 구간을 돌릴 때
#: 쌍 비교(V3 §10.3)의 양쪽이 함께 들어가거나 함께 빠지게 한다.
SUPPORTED: tuple[str, ...] = (
    "SC-01", "SC-02", "SC-03", "SC-03b", "SC-04", "SC-05",
    "SC-06", "SC-06b", "SC-07", "SC-08", "SC-09", "SC-10",
    "SC-11", "SC-12", "SC-13", "SC-13b", "SC-14", "SC-15",
    "SC-15b", "SC-16", "SC-17", "SC-18", "SC-19", "SC-20", "SC-21",
    # 일본 시연 시나리오. **접두를 `J-` 로 가른다** — `g-sc` 25종은
    # 기존 채점의 기준선이고(확정대장 §14.7) 번호를 이어 붙이면 둘이
    # 섞여 "어느 쪽 회귀인지" 를 가를 수 없다.
    "J-SC-14", "J-SC-15", "J-SC-16", "J-SC-21", "J-SC-22", "J-SC-23",
    "J-SC-25", "J-SC-27",
)


def build_scenarios(gen: "PemdbGen", minutes: int, selected: str = "all",
                    lead_minutes: int | None = None,
                    seed: int | None = None) -> tuple[list[Scenario], list[str]]:
    """시나리오를 구간에 배치한다. 반환은 (배치된 것, 건너뛴 사유).

    `scenarios.build_scenarios` 를 **그대로** 쓴다. 변형은 필드명 기반이고
    `fields.SERIES_FIELDS["lte_call"]` 과 상용 155컬럼은 위치가 1:1 이므로
    (`xdr_mapping` 이 검증한다) 포팅할 것이 없다. 바꿔야 했던 것은 노드 ID
    표기 비교 하나였다(`scenarios._node_eq`).

    대상 선정은 **셀 마스터에 실린 실제 ID** 로 돈다. `load_cells` 가
    `Cell.sgw_id`·`mme_id` 에 `CL_PGW`·`CL_MME` 의 0채움 varchar 를 넣으므로
    `Target(sgw_id='0037')` 이 되고, `as_truth()` 의 `expect_node` 가
    `"SGW-0037"` 로 나와 graphio `GP_INCIDENT.DETAIL.axis_ids` 와 글자까지
    같아진다 (`detector._node_key` = `node_type || '-' || node_id`).
    """
    # **대문자로 올리지 않는다.** 하위 변형 ID 는 `SC-03b` 처럼 소문자 접미가
    # 붙어 있어서 `.upper()` 를 걸면 `SC-03B` 가 되고 `SUPPORTED` 와 어긋난다 —
    # 교집합에서 조용히 빠져 "구간이 짧아 배치되지 않았다"로 보고된다.
    _norm = {sid.upper(): sid for sid in SUPPORTED}
    wanted = set(SUPPORTED) if selected in ("all", None, "") else {
        _norm.get(t.strip().upper(), t.strip())
        for t in selected.split(",") if t.strip()}
    skipped = [f"{sid}: {why}" for sid, why in sorted(UNSUPPORTED.items())
               if sid in wanted]
    wanted &= set(SUPPORTED)
    if not wanted:
        return [], skipped

    base_seed = (seed if seed is not None else gen.seed) + 777
    scs = build_sim_scenarios(
        gen.cells, minutes, random.Random(base_seed),
        selected=sorted(wanted), lead_minutes=lead_minutes, nr_on=gen._nr_on,
    )

    # ── 관측 불가한 셀을 뺀다 ───────────────────────────────────────────
    #
    # 셀 축 시나리오의 대상은 **`WEIGHT_FLOOR` 를 넘는 셀**만 쓴다. 근거는
    # 그 상수의 주석에 있다(창고 조회도 사전 모의도 쓰지 않는 이유 포함).
    #
    # **추첨 자체는 건드리지 않는다** — `_cells_in_one_sgg` 가 고른 뒤
    # 미달 셀만 교체한다. 후보 풀을 좁히면 시군구별 셀 수가 달라져
    # `rng.choice` 가 다른 시군구를 고르고, 정답 셀이 통째로 바뀐다
    # (실측으로 40개 중 유지 0개였다).
    pool = {c.cell_key for c in scenario_pool(gen.cells)}
    if pool and len(pool) < len(gen.cells):
        scs = build_sim_scenarios(
            gen.cells, minutes, random.Random(base_seed),
            selected=sorted(wanted), lead_minutes=lead_minutes,
            eligible=pool,
        )
    # **빠진 것을 정답 파일에 적는다.** 하한을 걸면 "분모가 얇은 셀에서
    # 탐지가 서는가"가 측정 대상에서 사라지고, 그러면 탐지율 100% 는
    # *"분모가 충분할 때의 100%"* 를 뜻한다. 재지 못한 것을 수치처럼
    # 읽히게 두지 않는다(불변규칙 17). graphio `score` 가 이 값을 읽어
    # 표 앞 경고로 낸다 — **문구에 숫자를 박지 않으려고 값을 넘긴다.**
    floored = sorted({sc.expect_kpi for sc in scs
                      if sc.scope_kind == "CELL"
                      and sc.expect_kpi in PACKET_DENOM_KPIS})
    gen.cell_selection = {
        "weight_floor": WEIGHT_FLOOR,
        "applies_to_kpi": floored,
        "cells_total": len(gen.cells),
        "cells_eligible": len(pool),
    }
    skipped.append(f"셀 축 대상 후보 — 셀 {len(gen.cells)} 중 {len(pool)}개 "
                   f"(traffic_weight >= {WEIGHT_FLOOR}) · 적용 지표 "
                   f"{', '.join(floored) or '없음'}")

    placed = {sc.id for sc in scs}
    skipped += [f"{sid}: 구간이 짧아 배치되지 않았다 (minutes={minutes})"
                for sid in sorted(wanted - placed)]
    gen.set_faults(scs)
    return scs, skipped


#: 채점하지 않는 회차의 판정용 기록 — `ground_truth.json` 옆에 둔다(2026-11-15 · 24번 F-343)
UNSCORED_TRUTH_FILE = "unscored_truth.json"


def write_unscored_truth(path: Path, anchor: datetime, scenarios: list[Scenario],
                         standby: dict | None = None) -> dict:
    """채점하지 않는 회차(`scored=False`)의 **판정용 기록** — 무엇을 어디에 언제 넣었나.

    **채점 파일과 가른다.** `ground_truth.json` 에 넣으면 정답 원인이 빈 문항이 생겨 graphio `score` 가
    그 창의 판정을 오답으로 센다(`write_truth` 주석). 그래서 이 파일은 `score` 가 읽지 않는다. 대신
    없으면 사람이 판정할 근거(대상 셀·국면 시각)가 남지 않는다 — F-343 은 gen `/api/status` 의 활성 행을
    손으로 옮겨 적었다.

    24번(`capacity_shift`)은 사용자 기준(11-15) 세 가지를 판정한다 — 원인 이름은 보지 않는다. 그래서
    A·B 셀과 국면 시각을 적고 `judge` 에 볼 것을 적는다. **회차별로 쌓는다**(키 = fault ID) — 채점 파일처럼
    활성 집합으로 덮으면 앞 회차 기록이 사라진다. 시각은 실시각이다(생성기 가상 시각은 `+offset`).
    """
    from . import scenarios as S

    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        doc = {}
    runs = doc.setdefault("runs", {})
    for sc in scenarios:
        if sc.scored:
            continue
        t0 = anchor + timedelta(minutes=sc.start_minute)
        at = lambda m: (t0 + timedelta(minutes=m)).isoformat(sep=" ")   # noqa: E731
        row = {**sc.as_truth(), "scored": False, "start": at(0), "end": at(sc.duration)}
        if sc.kind == "capacity_shift":
            b = sc.target.shift_to
            row.update({
                "a_enb": sc.target.enb_id, "a_cells": sorted(sc.target.cell_keys),
                "b_enb": b, "b_cells": sorted(c.cell_key for c in (standby or {}).get(b, ())),
                # 국면 — `scenarios.SHIFT_*` 와 같은 상수로 낸다(따로 적으면 상수를 바꿀 때 갈린다)
                "phases": {"start": at(0), "peak": at(S.SHIFT_RAMP), "b_open": at(S.SHIFT_RISE),
                           "a_recovered": at(S.SHIFT_RISE + S.SHIFT_RECOVER), "end": at(S.SHIFT_TOTAL)},
                "judge": ["① 여러 셀 동시 이상징후 — a_cells 를 덮는 조각(칸 조각 Q-* 포함)이 b_open 전에 섰나",
                          "② 셀마다 저장 — a_cells·b_cells 의 셀별 1분 행",
                          "③ 한 장애로 묶임 — a_cells 를 덮는 L1 묶음 하나",
                          "원인 이름은 판정하지 않는다(사용자 결정 2026-11-15)"],
            })
        runs[sc.id] = row
    doc["_note"] = ("채점하지 않는 회차의 판정용 기록 — graphio score 가 읽지 않는다. "
                    "pemdb1.write_unscored_truth 가 쓴다")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return doc


def write_truth(path: Path, start: datetime, minutes: int,
                scenarios: list[Scenario],
                cell_selection: dict | None = None) -> dict:
    """`ground_truth.json` — graphio `pipeline.score_against_truth` 가 읽는다.

    포맷을 바꾸지 않는다. 바뀐 것은 **셀 키의 내용**이다 — 구 파일은 자체
    난수 base64 암호문(`'SRmZzsHOGQXR6XVpRFPM2A==-1'`)이었고 지금은 상용
    평문 `"{ENB_ID}-{CELLNUM}"`(`'157837-21'`)이다. graphio 쪽
    `store/tables.py:cell_key()` 와 같은 모양이어야 `GP_INCIDENT_SCOPE` 와
    교집합이 잡힌다. 모양이 어긋나면 **에러 없이 0%** 가 나온다.

    생성과 같은 호출에서 쓴다. 따로 돌리면 시나리오 배치에 쓰인 rng 상태가
    달라져 셀 집합이 바뀌고, 정답이 데이터와 다른 세대가 된다.
    """
    doc = {
        "start": start.isoformat(),
        "minutes": minutes,
        # **채점 문항이 아닌 재현은 넣지 않는다**(`Scenario.scored` ·
        # `j-sc-24` 증설). 넣으면 "맞혀야 할 원인"이 빈 문자열인 문항이
        # 생기고, 그 창의 A 혼잡을 RCA 가 맞혀도 오답으로 센다.
        "scenarios": [sc.as_truth() for sc in scenarios if sc.scored],
        # 미연동을 정답에 넣지 않는다. 넣으면 분모가 13이 되어 탐지하지
        # 못한 것이 아니라 **원천이 없는 것**까지 실패로 세게 된다.
        "unsupported": UNSUPPORTED,
    }
    # **대상 셀을 어떻게 골랐는지 함께 적는다.** 없으면 채점이 "탐지율
    # 100%" 를 무조건으로 읽는다 — 하한을 걸었으면 그것은 *"분모가 충분할
    # 때의 100%"* 다. graphio `pipeline._truth_diagnostics` 가 이 블록을
    # 읽어 경고 한 줄로 낸다. **값을 넘기므로 그쪽 문구에 숫자가 없다.**
    if cell_selection:
        doc["cell_selection"] = dict(cell_selection)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    archive_truth(path.parent / TRUTH_BY_FAULT_FILE, start, doc["scenarios"])
    return doc


#: 주입별 정답 원장 — `ground_truth.json` 은 **그때 걸린 주입만** 담고 매번 덮어써서, 지난 주입의 정답 셀이
#: 사라졌다. 지도 재생(gen-ui `replay_api`)이 한 통합장애에 묶인 두 주입(2026-11-25 · 9번 F-612·8번 F-613)을
#: 정답 셀로 가르려면 지난 주입 것이 남아 있어야 한다. 채점은 이 파일을 읽지 않는다(형식·동작 그대로)
TRUTH_BY_FAULT_FILE = "truth_by_fault.json"
#: 원장에 남길 주입 수 — 번호가 큰(최근) 것부터. 한 건 수 KB 라 500건이면 수 MB 다. **초기값이다**
TRUTH_BY_FAULT_KEEP = 500


def archive_truth(path: Path, start: datetime, scenarios: list[dict]) -> None:
    """정답 항목을 `scenario_id`(`F-<번호>`)별로 원장에 쌓는다 — 같은 번호는 새 것으로 덮는다.

    시작 시각은 상대 분(`start_minute`)이라 절대 시각(`start_ts`)을 함께 적는다. 임시 파일에 쓴 뒤 rename —
    gen-ui 가 읽는 도중에 반쪽 파일을 보지 않게. **실패해도 정답 기록을 막지 않는다**(경고만)."""
    rows = [sc for sc in scenarios if str(sc.get("scenario_id") or "").startswith("F-")]
    if not rows:
        return
    try:
        try:
            book = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            book = {}
        faults = book.get("faults") if isinstance(book.get("faults"), dict) else {}
        for sc in rows:
            faults[sc["scenario_id"]] = {
                **sc, "start_ts": (start + timedelta(minutes=int(sc.get("start_minute") or 0))).isoformat(),
                "archived_at": datetime.now().isoformat(timespec="seconds")}
        keep = sorted(faults, key=_fault_num, reverse=True)[:TRUTH_BY_FAULT_KEEP]
        out = {"note": "주입별 정답 원장 — pemdb1.archive_truth. 채점은 ground_truth.json 을 본다",
               "faults": {k: faults[k] for k in sorted(keep, key=_fault_num)}}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        print(f"  ! 주입별 정답 원장을 못 썼다 — 정답 기록은 그대로다({e})", flush=True)


def _fault_num(key: str) -> int:
    """`F-612` → 612. 모양이 다르면 -1(맨 뒤로 밀려 먼저 떨어진다)"""
    try:
        return int(str(key).split("-", 1)[1])
    except (IndexError, ValueError):
        return -1
