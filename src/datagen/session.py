"""U-Plane 세션 모델 — **C-Plane 이 열어 준 베어러 위에서만 트래픽이 흐른다.**

설계 근거는 graphio 쪽 `docs/UPLANE-SESSION-MODEL.md` 다. 이 파일은 그 문서의
구현이고, 문서가 정하지 않은 자리(분포 모수·절단 case 의 구체적 필드 조작)를
여기서 고정한다.

## 왜 생겼나

전에는 C-Plane(`_lte_call`)과 U-Plane(`_user_traffic`)이 **완전히 독립**이었다.
같은 IMSI 가 우연히 겹칠 수는 있어도 인과가 없었고, 그래서 성립하지 않는
것들이 있었다 —

* SCR-07 가입자 추적: "이 가입자가 접속해서 무엇을 했나"를 이을 수 없다.
* R-14 DNS_DEGRADATION: DNS 가 죽은 중에도 HTTP 가 멀쩡했다.
* 절단의 서비스품질 영향: C-Plane 이 끊겼는데 U-Plane 이 정상이었다.

## 계층 — TRANSPORT 가 베이스다

    성공 호 1개 (SUCCESS_FLAG='1')
     └ 세션 k개                        k = 기하분포, 평균이 시간대 곡선을 따른다
         ├ ① DNS 질의  (확률 p_dns)     → dns 레코드       선행
         ├ ② TCP 연결                   → transport 레코드  ★ 항상
         └ ③ HTTP 트랜잭션 m개 (p_http) → http 레코드       후행

**실패한 호는 U-Plane 을 만들지 않는다** — 베어러가 서지 않았으므로 흘릴
데이터가 없다. **DNS 가 실패하면 그 세션의 TCP·HTTP 가 없다** — 이름을 못
풀었으니 연결할 대상이 없다. 이 두 줄이 이 모델의 전부다.

## 레코드를 끊는 자리 — `ONGOINGFLAG`

**한 줄이 세션 하나가 아니다.** 세션 안에서 "특정 메시지까지"를 한 줄로
끊어 내고, 그 줄이 세션의 어디인지를 `ONGOINGFLAG` 가 말한다
(규격 / graphio `schema/codes.ONGOING_FLAG`). 끊는 자리가 **넷**이다 —

    세션이 열릴 때 1회 · 1분마다 1회 · 세션이 닫힐 때 1회
    그리고 **셀이 바뀔 때 1회**  ← 핸드오버가 추가한 자리

    5분 세션 (19:03 시작 → 19:07 종료 · 19:05:23 에 전환)
    19:03     0  Start      SJK-041   Traffic_Delta_* = 그 구간의 증분
    19:04     1  Interim    SJK-041          "
    19:05:23  4  H/O        SJK-041   ← **떠난** 셀. 19:05:00~23 의 Delta
    19:05:59  1  Interim    SJK-042   ← 새 셀. 19:05:23~59 의 Delta
    19:06     1  Interim    SJK-042          "
    19:07     2  End        SJK-042   Traffic_Total_* = 세션 누적 ← 집계가 센다

**핸드오버 분만 두 줄이다.** 분 경계를 기다리면 안 된다 — 한 줄에는 셀이
하나뿐이라, 전환 전후를 한 줄에 담으면 **한쪽 셀의 양이 다른 셀로 넘어간다.**
이동이 잦은 구간에서 그 오차는 상쇄되지 않고 한쪽으로 쌓인다.

세션은 끊지 않는다 — 두 줄 다 같은 `SessionID` 이고 `End` 는 한 번뿐이라
**집계가 세는 수는 변하지 않는다**(불변규칙 6).

**`4` 는 실장비에 있다**(복원 · 현업 확인 2026-11-02 사용자). 보유
규격서는 Transport·DNS 를 `0·1·2·20`, HTTP 를 `3 : Http Interim` 까지만
적지만, 실장비 U-Plane SD Corr 는 `4 H/O Interim` 을 낸다. 10-28 에
"판단이라 뺀다"고 철회했던 것을 사용자가 되돌렸다 — 경위는 graphio
`docs/jp/XDR규격-확장항목.md` §1 · `docs/HANDOVER-STATS.md`.

**집계는 `{2, 20}` 만 센다**(graphio `schema/codes.COUNTED_ONGOING_FLAGS`).
그래서 `Total` 과 `Delta` 의 뜻이 갈린다 — 종료 레코드의 `Total` 이 세션 전체를
대표하고, Interim 의 `Delta` 는 그 분의 증분이다. Interim 을 세면 **같은
바이트를 여러 번 센다.**

## 양을 어디서 가져오나 — 프로파일 값이 곧 세션 총량이다

세션의 누적 측정값은 `profile.json` 의 수치 분포에서 그대로 뽑는다. 그 분포는
실 샘플 xDR 에서 학습한 것이고, **실 xDR 의 `Traffic_Total_*` 는 원래 세션
총량이다**(종료 레코드에 실려 온다). 구 구현이 그것을 "1분 레코드 하나의 값"
으로 쓴 것이 오히려 규격과 어긋났다.

그래서 이 모델에서 **종료 레코드의 값 분포는 구 구현의 레코드 값 분포와
같다.** 집계는 종료 레코드만 세므로 `GP_KPI_U_CELL_1M` 의 카운터가 전후로
통계적으로 같다 — 달라지는 것은 세지 않는 Interim 레코드가 늘어난다는 것뿐이다.
전후 비교가 가능해야 한다는 요구(§7)를 이 선택이 지킨다.

## 레코드 수와 설정의 관계

`config/datagen.yaml` 의 `pemdb1.rates` 를 **파생 계수로 환산해** 쓴다(§1.4).
키를 지우지 않은 것은 같은 숫자를 다른 뜻으로 읽히게 하지 않으려는 것이다.

    rates.transport  →  분당 **새 세션 수**(피크 기준). 정상 상태에서
                        종료 레코드 수 = 새 세션 수이므로 집계 분모가 전과 같다.
    rates.dns        →  p_dns        = rates.dns  / rates.transport   (0.41)
    rates.http       →  세션당 HTTP 트랜잭션 기대값
                                     = rates.http / rates.transport   (0.68)

**원시 transport 레코드 수는 늘어난다** — 분당 활성 세션 수(= 새 세션 × 평균
수명)에 수렴하므로 평균 수명이 2분이면 2배다. 집계가 세는 수는 그대로다.
"""

from __future__ import annotations

import functools
import random
from dataclasses import dataclass, field
from datetime import datetime

from .cells import Cell
from .handover import HO_INTRA, HO_S1, HO_S1_MME, Topology, kind_of
from .generator import USER_FIELDS, diurnal_factor
from .scenarios import FADE_CELL_BOUND, HO_STALL_PER_HANDOVER, Plan, Rec

# --------------------------------------------------------------------------
# ONGOINGFLAG — 규격 값. graphio `schema/codes.ONGOING_FLAG` 와 같아야 한다
# --------------------------------------------------------------------------

F_START = "0"
F_INTERIM = "1"
F_END = "2"
#: **H/O Interim — 떠난 셀의 마지막 줄** (복원 · 현업 확인 2026-11-02 사용자).
#:
#: 실장비 U-Plane SD Corr 레코드에 `4` 가 있고 핸드오버 분석에 쓰인다
#: (현업 답). 보유 규격서 xlsx 에 없을 뿐이다 — 규격서가 현장보다 덜 적었다.
#: C-Plane(LTE-Call-KPI)에는 없으므로 **transport 만** 낸다. HTTP·DNS 는
#: 현업 확인 전이라 내지 않는다.
#:
#: 셀이 바뀌는 순간 레코드를 끊는 것은 그대로다 — 한 줄에 셀이 하나라
#: 전환 전후를 한 줄에 담으면 **떠나는 셀이 과소, 들어오는 셀이 과대**가
#: 된다(§1.2). 집계가 세는 수는 변하지 않는다 — `4` 는 `COUNTED` 밖이다.
#:
#: 이력: 2026-10-28 에 "`4` 는 관찰이 아니라 판단이다"라는 이유로 이 줄을
#: `1 Interim` 으로 냈다(사용자 결정). 11-02 에 현업이 실장비에 있다고
#: 확인해 사용자가 그 결정을 뒤집었다.
F_HO = "4"
F_SINGLE = "20"         #: Start/End — 1분 안에 끝난 세션(한 줄)

#: 집계가 세는 값. graphio `codes.COUNTED_ONGOING_FLAGS` = {2, 20} 와 짝이고
#: **같은 집합이어야 한다** — 어긋나면 집계가 조용히 부풀거나 빈다.
COUNTED = (F_END, F_SINGLE)

# --------------------------------------------------------------------------
# C-Plane 해제 Cause → U-Plane 절단 case (설계 §3)
# --------------------------------------------------------------------------

#: **셀이 바뀌는** 해제 Cause. D.3.1 의 정상 종료 14종 중 실제로 핸드오버·셀
#: 재배치를 뜻하는 것만 골랐다. 14종 전체를 핸드오버로 보면 `120`(User
#: inactivity, 실측 94.4%)과 `300`(Normal Release)까지 셀이 바뀌는 셈이 되어
#: 거의 모든 세션이 핸드오버가 된다 — 그 둘은 이동이 아니라 **그냥 끝난 것**
#: 이다. 정본은 graphio `codes.is_normal_release()` 이고 이 집합은 그것의
#: 부분집합이다(절단으로 세지 않는다는 판정은 그대로 저쪽이 한다).
HANDOVER_CAUSES = frozenset({
    "102",      # Successful Handover
    "104",      # Handover Cancelled
    "105",      # Partial Handover
    "117",      # Time critical handover
    "118",      # Resource optimisation handover
    "122",      # Load Balancing TAU Required — 셀 재배치다
    "133",      # S1 Intra system Handover triggered
    "134",      # S1 Inter system Handover triggered
    "135",      # X2 Handover triggered
})

#: 무선 구간이 끊어진 Cause — **즉시 끊김**이다. End 에 `RstCount>0` 이 남고
#: 그 뒤 레코드가 없다. `ran_radio`(SC-01) 뮤테이터가 `121` 을 심는다.
RAN_LOST_CAUSES = frozenset({"106", "110", "112", "121", "125", "126"})

#: 절단 case 이름. 문자열로 두는 이유는 로그·테스트가 그대로 읽기 때문이다.
OUT_NORMAL = "normal"       #: 정상 종료 — End, FIN 정상
OUT_RST = "rst"             #: 즉시 끊김 — End 에 RST, 수명 단축
OUT_STALL = "stall"         #: 한쪽만 지속 — 재전송 급증, ACK 없음, 타임아웃 End
OUT_ABORT = "abort"         #: U 에 의한 종료 — C-Plane 정상인데 HTTP 응답 없음

#: 평소 HTTP 무응답을 **세션 단위가 아니라 최종 기록 한 건마다** 정한다(2026-12-18 사용자 · 스위치
#: `pemdb1.http_noresp_per_record` · 기본 켬). 켜면 `classify` 가 `OUT_ABORT` 를 내지 않고, 같은 몫
#: (`app_abort`)을 복제가 끝난 HTTP 기록에 `realism.apply_http_noresp` 가 건마다 따로 얹는다.
#:
#: 왜: 세션 하나가 통째로 무응답이면 그 세션의 요청이 평균 3.2건 연달아 무응답이 되고, 복제(K)가 그 세션을
#: 같은 앱으로 K 벌 늘린다. 행을 독립으로 보는 이항 검정(graphio `detector._significant`)이 새벽 소트래픽
#: 앱에서 가짜 장애를 잡았다(본사 12-16~18 주입 밖 A-01 오탐 16/30). 장애 주입이 만드는 무응답(뮤테이터)은
#: 그대로다 — 서버 장애면 세션 안에서 연달아 나는 것이 실제와 같다. 모듈을 그냥 쓰면(시험) 꺼져 있다
NORESP_PER_RECORD = {"on": False}


# --------------------------------------------------------------------------
# 세션이 수명 동안 들고 가는 필드
# --------------------------------------------------------------------------

#: 호에서 **상속**하는 가입자 식별 필드는 `generator.USER_FIELDS` 다 — 한
#: 자리에 두고 양쪽이 읽는다. 목록이 갈라지면 U-Plane 레코드의 그 필드가
#: 조용히 비고, "U-Plane 의 IMSI 가 같은 분의 C-Plane 호에 있다"(§7.2 고아
#: 레코드 0)가 깨진다.

#: 세션 수명 동안 **값이 변하지 않는** transport 필드. 분마다 다시 뽑으면 같은
#: 세션의 레코드가 분마다 다른 앱·QCI·MSS·도메인을 갖는다 — 세션이라는 개념
#: 자체가 무너지고, 도메인 축 집계가 한 세션을 여러 도메인에 흩뿌린다.
#:
#: TCP 연결 설정값(`Syn*`·`AckTime`)도 여기 있다. 규격상 그 필드는 세션 전체의
#: 누적이라 **모든 분 레코드가 같은 값을 나른다** — 종료 레코드만 집계되므로
#: `U-01`(TCP 연결 성공률)의 분자·분모가 구 구현과 같아진다.
TRANSPORT_CONST = (
    "APN", "SessionQCI", "App_Group_Code", "App_ID", "App_IPv4", "App_Port",
    "Protocol", "Tethering",
    "SynMssSize", "SynAckMssSize", "SynCount", "SynAckCount", "FinCount",
    "RstCount", "UplinkWindowCloseCount", "DnlinkWindowCloseCount",
    "ICMP_Delta_Uplink_IcmpPacketCount", "ICMP_Delta_Dnlink_IcmpPacketCount",
    "ClientHelloDomain", "LastDnsQueryName", "LastDnsRequestTime",
    "SynFirstTime", "SynAckFirstTime", "AckTime",
    # 2026-11-19 — 세션마다 정하는 IP 버전(`_ip_version`)과 첫 RST 방향(규격 0 없음·1 단말 쪽·2 서버 쪽)
    "IP_Version", "RstDirection",
)

#: `Traffic_Total_*` / `Traffic_Delta_*` 가 **짝으로** 있는 측정값. 누적은
#: `Total`, 그 분의 증분은 `Delta` 다. 구 DDL 이 `Total` 만 쓴 것은 세션이 1분
#: 안에 끝나 둘이 같았기 때문이고, 이 모델에서 의미가 갈린다.
TRAFFIC_PAIRS = tuple(
    f"{d}_{f}"
    for d in ("Uplink", "Dnlink")
    for f in ("PacketCount", "PayloadPacketCount", "PayloadSize",
              "ThroughputTime", "RetransPacketCount")
)

#: 짝이 없는 누적 측정값 — RTT 는 규격에 `Delta` 구간이 없다.
CUM_PLAIN = ("UplinkRTTCount", "UplinkRTTTime",
             "DnlinkRTTCount", "DnlinkRTTTime")

#: `TRANSPORT_CONST` 안의 자리. 절단 case 가 몇 개를 덮어쓰는데 `.index()` 를
#: 그때마다 부르면 세션마다 선형 탐색이 된다(설계 §5.1 — 필드 인덱스 캐시).
_C = {f: i for i, f in enumerate(TRANSPORT_CONST)}

#: TLS 악수만 흐른 세션의 양 — `(up 패킷, up 바이트, down 패킷, down 바이트)` 범위. ClientHello 한두
#: 패킷, ServerHello·인증서 몇 패킷이다. **초기값**(실측 없음 · 일반적인 TLS 악수 크기)
TLS_HANDSHAKE = ((1, 3), (300, 900), (2, 5), (3000, 6000))


def _tls_handshake_only(traffic: list[float], rng) -> list[float]:
    """세션 총량을 TLS 악수만 남긴 값으로 — 재전송 0 · 처리시간은 1초 안(33번 ②)."""
    (pu, bu, pd, bd) = TLS_HANDSHAKE
    out = []
    for n, v in zip(TRAFFIC_PAIRS, traffic):
        up = n.startswith("Uplink")
        if n.endswith("RetransPacketCount"):
            out.append(0.0)
        elif n.endswith("PayloadSize"):
            out.append(float(rng.randint(*(bu if up else bd))))
        elif n.endswith("PacketCount"):
            out.append(float(rng.randint(*(pu if up else pd))))
        elif n.endswith("ThroughputTime"):
            out.append(rng.uniform(0.05e6, 0.5e6))
        else:
            out.append(v)
    # 페이로드 패킷은 전체 패킷을 넘지 않는다 — 따로 뽑았으므로 맞춘다
    for d in ("Uplink", "Dnlink"):
        i_all, i_pay = TRAFFIC_PAIRS.index(f"{d}_PacketCount"), TRAFFIC_PAIRS.index(f"{d}_PayloadPacketCount")
        out[i_pay] = min(out[i_pay], out[i_all])
    return out


def _udp_no_answer(traffic: list[float], rng) -> list[float]:
    """UDP 연결 요청만 있고 답이 없는 세션 총량 — up 패킷 1~3(QUIC Initial 은 최소 1,200B · RFC 9000 §14.1) ·
    up 재전송 = 개수 − 1 · down 전부 0 · 처리 시간 0(흐른 데이터가 없다)."""
    n = rng.randint(1, 3)
    out = []
    for name in TRAFFIC_PAIRS:
        if not name.startswith("Uplink"):
            out.append(0.0)
        elif name.endswith("PayloadSize"):
            out.append(float(sum(rng.randint(1200, 1252) for _ in range(n))))
        elif name.endswith("RetransPacketCount"):
            out.append(float(n - 1))
        elif name.endswith("PacketCount"):
            out.append(float(n))
        else:
            out.append(0.0)
    return out


# --------------------------------------------------------------------------
# 설정
# --------------------------------------------------------------------------


@dataclass
class Shape:
    """세션 분포 모수. `config/datagen.yaml` 의 `pemdb1.uplane_session` 이 덮는다.

    **양을 고정하지 않는다**(§1.3). 고정 비율로 만들면 분포가 부자연스럽고,
    최소 표본 규칙(불변규칙 5)이 실제로 걸리는지 확인할 수 없다.
    """

    #: 세션 길이(분) 평균. 1 에서 잘린 기하분포라 **짧은 게 많고 가끔 길다**.
    #: 이 값이 곧 `transport` 원시 레코드의 증가 배수다(활성 = 새 세션 × 수명).
    #: Call Type 별 세션 확률 가중. **빈 dict 가 기본이고 `CT_SESSION_W` 위에
    #: 덮인다.** `None` 으로 두면 `from_cfg` 의 `type(기본값)(v)` 가
    #: `NoneType(v)` 가 되어 기동이 죽는다 — 실제로 그렇게 깨졌다.
    call_type_weight: dict = field(default_factory=dict)
    span_mean: float = 2.0
    #: 수명 상한(분). §1.3 의 "1~10분".
    span_max: int = 10
    #: 호당 세션 수 상한. 평균은 `rates` 에서 파생되고(§1.4) 이 값이 꼬리를 자른다.
    sessions_max: int = 3
    #: HTTP 트랜잭션 `m` 의 평균과 상한(§1.3 의 "1~20"). 세션당 HTTP 트랜잭션
    #: **기대값**은 `rates.http / rates.transport` 이고, 그것을 이 평균으로
    #: 나눈 값이 "HTTP 를 하는 세션의 비율"(`p_http`)이 된다.
    http_tx_mean: float = 3.5
    http_tx_max: int = 20
    #: "U 에 의한 종료" 비율 — C-Plane 은 정상인데 앱이 끊는다(§3).
    #: `U-26`(HTTP 무응답률)에만 드러난다. `U-23` 의 분모는 무응답을 빼므로
    #: (`metrics/kpi.py` 의 U-23 주석) 성공률은 흔들리지 않는다.
    app_abort: float = 0.01
    #: 수명 3분 이상인 세션이 **핸드오버를 겪을** 비율. C-Plane 해제 Cause 가
    #: `HANDOVER_CAUSES` 면 이 확률과 무관하게 겪는다.
    #:
    #: 왜 Cause 만으로 하지 않나: 세션 **도중의** 핸드오버는 호를 끝내지 않으므로
    #: 해제 Cause 에 남지 않는다. 그 증거는 `First_Cell != Last_Cell` ·
    #: `PathSwitch_count` 인데 생성기가 아직 C-Plane 에 이동성을 넣지 않는다
    #: (`_lte_call` 이 `Last_* = First_*` 로 둔다). 그래서 U-Plane 쪽에서
    #: 확률로 만든다 — 세션이 **끊기지 않고** 셀만 바뀌는 것을 검증할 수 있어야
    #: 한다(§7.6). C-Plane 이동성이 생기면 이 확률을 그쪽에서 받아야 한다.
    handover: float = 0.25
    #: 앱 그룹별 세션 트래픽 — `app_traffic()` (2026-10-29 사람 결정).
    #: 빈 dict 면 옛 동작(앱과 무관한 프로파일 총량) 그대로다.
    app_traffic: dict = field(default_factory=dict)

    @classmethod
    def from_cfg(cls, cfg: dict | None) -> "Shape":
        s = cls()
        for k, v in (cfg or {}).items():
            if not hasattr(s, k):
                # 모르는 키를 조용히 삼키면 오타가 "기본값으로 돌았다"로 끝난다
                raise RuntimeError(f"pemdb1.uplane_session 의 모르는 키: {k}")
            setattr(s, k, type(getattr(s, k))(v))
        return s


# --------------------------------------------------------------------------
# 앱 그룹별 트래픽 (2026-10-29)
# --------------------------------------------------------------------------

#: 바이트 → 패킷 환산에 쓰는 기본 패킷 크기(B). down 은 MSS 근처, up 은 ACK·
#: 작은 요청이 대부분이다. 그룹 설정의 `pkt_bytes` 가 덮는다.
_PKT_BYTES = {"Dnlink": 1400.0, "Uplink": 200.0}


def app_traffic(traffic: list[float], group: str | None, span: int,
                cfg: dict, rng) -> list[float]:
    """세션 총량(`TRAFFIC_PAIRS` 순서)을 **앱 그룹에 맞게** 다시 정한다.

    ## 왜 (2026-10-29 실측)

    전에는 총량을 앱과 무관하게 실측 프로파일 하나에서 뽑았다. 그래서 22개
    그룹이 전부 **가입자-분 1.6KB · 패킷 2개 · 활성 50ms** 로 같았다 — 동영상도
    1.6KB 다. graphio 체감 판정(활성 500ms · 패킷 10개 이상)을 넘는 가입자-분이
    3% 뿐이라 혼잡·저속 장애를 넣어도 판정할 대상이 없었다.

    배수만 곱하는 안은 버렸다 — 가입자-분의 32% 가 down 패킷 0 이라 몇 배를
    해도 통과율이 42% 에서 멈추고, 꼬리(흐름 상위 1% = 1.2만 패킷)가 함께
    부풀어 비현실이 된다.

    ## 두 갈래

    * **프로파일 그룹**(`active_s` 가 있는 것 — 동영상·게임): 분마다 활성 초
      `active_s` 와 활성 중 down 속도 `dn_mbps` 를 범위에서 뽑아 총량을 **새로
      만든다.** up 은 down 바이트 × `up_ratio`. 패킷은 바이트 ÷ `pkt_bytes`.
    * **그 외**: 프로파일 총량 × `default.scale`(처리시간 포함 — 처리율은 그대로).

    재전송·전체 패킷은 프로파일 표본이 가진 **비율을 유지**한다 — U-12 평시
    값이 이 보강 때문에 움직이지 않게 한다. 장애 훅(`plan_mutate`)보다 **앞**에서
    부른다 — 장애가 줄이고 늘리는 것은 이 새 기준선 위에서 일어나야 한다.
    """
    if not cfg:
        return traffic
    prof = cfg.get(group or "") or {}
    if "active_s" not in prof:
        k = float((cfg.get("default") or {}).get("scale", 1.0))
        return traffic if k == 1.0 else [v * k for v in traffic]

    t = dict(zip(TRAFFIC_PAIRS, traffic))
    lo, hi = prof["active_s"]
    active_us = sum(rng.uniform(lo, hi) for _ in range(span)) * 1e6
    lo, hi = prof["dn_mbps"]
    dn_bytes = rng.uniform(lo, hi) * 1e6 / 8 * active_us / 1e6
    lo, hi = prof.get("up_ratio", (0.02, 0.05))
    up_bytes = dn_bytes * rng.uniform(lo, hi)
    pkt = {**_PKT_BYTES, **(prof.get("pkt_bytes") or {})}
    out = dict(t)
    for way, size in (("Dnlink", dn_bytes), ("Uplink", up_bytes)):
        pay_old = t[f"{way}_PayloadPacketCount"]
        pay = max(1.0, size / float(pkt[way]))
        # 비율 유지 — 표본에 payload 가 없었으면 재전송 0 · 전체 = payload
        retx = t[f"{way}_RetransPacketCount"] / pay_old if pay_old > 0 else 0.0
        allp = t[f"{way}_PacketCount"] / pay_old if pay_old > 0 else 1.0
        out[f"{way}_PayloadSize"] = size
        out[f"{way}_PayloadPacketCount"] = pay
        out[f"{way}_PacketCount"] = pay * max(1.0, allp)
        out[f"{way}_RetransPacketCount"] = pay * retx
        out[f"{way}_ThroughputTime"] = active_us
    return [out[n] for n in TRAFFIC_PAIRS]


# --------------------------------------------------------------------------
# 호와 세션
# --------------------------------------------------------------------------


#: Call Type → **세션을 열 상대 확률**(`CD_CALL_TYPE` 코드).
#:
#: 전에는 모든 성공 호가 같은 확률로 세션을 열었다. `_k()` 주석은 "Paging·TAU·
#: Detach 처럼 사용자 트래픽과 무관한 절차가 있다"고 적어 두었는데 **구현이
#: 그것을 보지 않았다** — 알림만 받고 끝나는 호도 데이터 세션을 열었고, 그래서
#: U-Plane 양이 실제보다 많고 고르게 퍼졌다(2026-10-15 사람 지적).
#:
#: 값은 **상대 가중이고 총량을 바꾸지 않는다** — `session_lambda` 가 그 분
#: 호들의 가중 평균으로 정규화하므로 `rates.transport`(분당 새 세션 수)는
#: 그대로다. 바뀌는 것은 **어떤 호가 그 세션을 여는가**의 분포다.
#:
#:   SRMO(01)   발신 데이터 요청 — 데이터를 쓰려고 거는 호다. 기준 1.0
#:   SRMT(02)   착신 — **상당수가 알림만 받고 끝난다.** 낮게 둔다
#:   ESRMO/MT   VoLTE(06·07). 음성이라 데이터가 적다
#:   ATTACH     등록(00·08). 붙는 순간 약간의 트래픽은 있다
#:   TAU/PAGING/DETACH/AUTH  시그널링뿐 — **0 이다**(세션을 열지 않는다)
#:   APP(60)    앱 트래픽
#:
#: `config/datagen.yaml` 의 `pemdb1.uplane_session.call_type_weight` 로 덮는다.
#:
#: ⚠️ **키 체계를 2026-10-22 에 고쳤다.** 전에는 `"00"`~`"60"`(`CD_CALL_TYPE`
#: 2자리 체계)이었는데 레코드의 `call_type` 에 들어가는 값은 규격 체계
#: `"1"`~`"11"` 이다(`_distributions.json` 실측: 3 Service MO 51.3% ·
#: 4 Service MT 43.9% · 5 TAU 3.2% · 6 Paging 1.2% · 1 Attach MO 0.29%).
#: 키가 한 개도 맞지 않아 `_ct_weight` 가 전부 기본 1.0 을 돌려줬고 —
#: 거기에 `pemdb1.records()` 의 인덱스 버그(`idx.get("CALL_TYPE")` → 항상
#: `-1`)까지 겹쳐 **`call_type` 자체가 빈 문자열이었다.** 둘 다 고쳤다.
#:
#: **총량은 바뀌지 않는다** — `session_lambda` 가 그 분 호들의 가중 평균으로
#: 정규화한다. 바뀌는 것은 "어떤 호가 세션을 여는가"다. Service(3·4)가 95%
#: 이상이라 총량 변화는 작지만 **TAU·Paging 호의 세션이 사라져 셀별 U-Plane
#: 표본이 재분포한다.**
CT_SESSION_W: dict[str, float] = {
    "1": 0.10, "2": 0.10,            # Attach MO/MT — 붙는 순간 약간
    "3": 1.00,                       # Service MO — 발신 데이터. 기준 1.0
    "4": 0.30,                       # Service MT — 착신 알림이 많다
    "5": 0.00,                       # TAU        — 시그널링뿐
    "6": 0.00,                       # Paging     — 알림만
    "7": 0.20, "8": 0.20,            # Ext Service (VoLTE)
    "9": 0.00,                       # Detach
    "10": 0.00, "11": 0.00,          # S1 HO · Reroute
}


@dataclass(slots=True)
class Call:
    """성공 호 하나 — U-Plane 이 상속할 사실만 담는다.

    C-Plane 레코드 전체(154필드)를 들고 있지 않다. 세션은 최대 10분을 이월하는데
    그 동안 원본 행을 붙들면 분당 2만 행 × 154 필드가 메모리에 남는다. 필요한
    것은 식별자·셀·시각·결말뿐이다.
    """

    cell: Cell
    user: tuple[str, ...]       #: USER_FIELDS 순서
    apn: str
    t: float                    #: 베어러가 선 시각(epoch) — 호의 `call_end_time`
    outcome: str
    rel: str = "0"              #: UEContextRelease_Cause — 핸드오버 판정에 쓴다
    #: `CALL_TYPE` 코드(`CD_CALL_TYPE`). **세션을 몇 개 열지가 여기서 갈린다** —
    #: Paging·TAU·Detach 는 사용자 트래픽과 무관한 절차다(`CT_SESSION_W`).
    call_type: str = ""
    #: **망 모드** `LTE`·`SA` — 이름은 둘뿐이다(사용자 결정 2026-11-02).
    #: `net_mode_of` 가 정한다. U-Plane 장애가 "SA 세션만" 고르는 데 쓴다
    #: (`Plan.net_mode` · `j-sc-16`)
    net_mode: str = "LTE"


#: 망 모드 이름 — graphio `xp_agg` 와 같은 철자다
NET_LTE, NET_SA = "LTE", "SA"


def net_mode_of(gen, imsi: str, nr_conn_time: str) -> str:
    """호의 망 모드 — **5G 능력 단말이고 NR 연결 시각이 있으면 `SA`**.

    능력은 레코드의 `ue_dcnr` 가 아니라 **단말 속성**에서 읽는다. 레코드
    값 `-1` 은 그 절차에 IE 가 없었다는 뜻이지 능력이 없다는 뜻이 아니다
    (현업 답 2026-11-02). 가입자를 되찾지 못하면 `LTE` 다. NR 연결 시각은
    레코드 값이다 — 장애가 NR 레그를 풀었으면(`j-sc-13`·`j-sc-17`) 그 호는
    LTE 로 붙은 것이다.
    """
    si = gen.sub_by_imsi.get(imsi, -1)
    if si < 0 or gen.subs[si].dcnr != "1":
        return NET_LTE
    try:
        nr = float(nr_conn_time or 0)
    except ValueError:
        nr = 0.0
    return NET_SA if nr > 0 else NET_LTE


@dataclass(slots=True)
class Session:
    """활성 세션 하나. 분마다 레코드 한 줄을 내고 수명이 끝나면 사라진다."""

    sid: str
    cell: Cell
    user: tuple[str, ...]
    const: tuple[str, ...]      #: TRANSPORT_CONST 순서
    traffic: tuple[float, ...]  #: TRAFFIC_PAIRS 순서 — 세션 **누적**
    plain: tuple[float, ...]    #: CUM_PLAIN 순서 — 세션 **누적**
    apn: str
    t0: float                   #: 세션 시작(epoch)
    t_end: float                #: 세션 종료(epoch)
    span: int                   #: 수명(분)
    i: int                      #: 지금까지 낸 레코드 수(= 이번이 몇 번째 분인가)
    outcome: str
    ho_at: int                  #: 핸드오버가 일어나는 분 오프셋 (-1 없음)
    http_left: int              #: 남은 HTTP 트랜잭션 수
    domain: str                 #: HTTP Host — 세션 하나는 한 도메인을 본다
    #: 핸드오버가 **실제로 일어난 시각**(epoch). 분 경계가 아니다 — 그래서
    #: 그 분의 HTTP 레코드를 전후로 갈라 셀에 귀속할 수 있다. `-1.0` 은
    #: "이 분에 핸드오버가 없다". **매 분 초기화한다** — 남겨 두면 다음 분의
    #: HTTP 가 이미 떠난 셀로 들어간다.
    ho_t: float = -1.0
    #: 이번 분 전환의 종류(`handover.HO_*`). 빈 문자열은 전환 없음. 세션이
    #: `S1` 을 겪었으면 그 뒤 레코드의 `SGW_ID` 가 바뀐다 — 어느 종류였는지
    #: 모르면 그 변화가 버그처럼 보인다.
    ho_kind: str = ""
    #: 세션이 들고 다니는 코어 장비 `(MME, SGW, PGW)`. **셀에서 매번 읽지
    #: 않는다** — 그러면 X2 핸드오버(코어 재배치 없음)에서도 장비가 바뀐다.
    #: `S1`·`S1_MME` 전환에서만 갈린다.
    core: tuple[int, int, int] = (0, 0, 0)
    #: **현재 장비가 이 세션을 보기 시작한 지점**(세션 누적의 비율).
    #:
    #: XDR 은 SGW·MME 단위로 생성된다. 그래서 장비가 재배치되면 **그 장비는
    #: 이 세션을 처음 본다** — 누적(`Traffic_Total_*`)이 거기서 0 부터 다시
    #: 시작한다(사람 확인 2026-10-27).
    #:
    #: `0.0` 이면 세션 시작부터 같은 장비가 보고 있다. **SGW_ID 가 실제로
    #: 바뀐 전환**에서 그 분의 비율로 올라간다(사용자 확정 2026-11-02) —
    #: 전환 종류가 아니다. S1 이어도 SGW 가 같으면, MME 만 바뀌어도 그대로다.
    base: float = 0.0
    #: 현재 장비가 보기 시작한 **시각**(epoch). `Traffic_Total_*_FirstTime`
    #: 이 이 값이다 — 세션 시작이 아니다.
    base_t: float = 0.0
    #: 현재 레코드의 **down 첫 패킷 시각**(epoch). 보통 `base_t` 와 같고,
    #: SGW 가 바뀐 직후 정체가 걸리면 정체가 끝나는 시각이다 — FirstTime 은
    #: 방향별이다(사용자 확정 2026-11-02)
    base_t_dn: float = 0.0
    #: 가입자 인덱스. `-1` 은 **고정 가입자이거나 되찾지 못한 경우**다.
    #: 이동 가입자면 전환이 추첨이 아니라 **그 사람의 위치**를 따른다.
    sub_i: int = -1
    #: 세션이 시작된 **여정 회차**. 가입자가 재승차하면 회차가 올라가고,
    #: 그때부터 이 세션은 경로를 따르지 않는다 — 재승차는 하차 칸에서 승차
    #: 칸으로 돌아가는 것이고 그 둘은 인접하지 않다. 따라가게 두면 **인접하지
    #: 않은 셀로 순간이동한 핸드오버**가 나온다.
    trip: int = 0
    #: **down payload 가 멈추는 구간** `(a, b)` — 세션 누적 비율 좌표.
    #: `None` 은 없음. 장애가 요청한 세션만 갖는다(확정대장 §4.1 G-3·G-4)
    #: — 평시 세션은 언제나 `None` 이라 배분이 선형 그대로다.
    #:
    #: - `j-sc-14` 혼잡: 세션 한가운데 **한 분**(`_plan` 에서 정한다)
    #: - `j-sc-15` 전환 정체: **핸드오버 직후 3–8초**(`_emit` 에서 정한다)
    #:
    #: **구간 시작 전의 배분은 선형과 같다** — 그래서 핸드오버 시점에야
    #: 정해도 이미 낸 레코드와 어긋나지 않는다(`_freeze_frac`).
    freeze: tuple[float, float] | None = None
    #: **앞서 끝난 정체 구간들**(2026-12-15 · `scenarios.HO_STALL_PER_HANDOVER`) — 3번 정체를 전환마다 정하면 한 세션이 구간
    #: 전환마다 다시 멈출 수 있다. 새 정체는 앞 정체(`freeze`)가 **끝난 뒤** 전환에서만 걸고, 그때 앞 구간을 여기로 옮긴다.
    #: 누적 비율은 구간들을 차례로 겹쳐 셈한다(`_freeze_frac_all`) — 이미 낸 줄과 어긋나지 않고 `Σ Delta == Total` 이 유지된다
    freeze_done: tuple = ()
    #: 이 세션의 앱 (`apps.App`). `None` 이면 사전이 비어 옛 동작이다.
    #: HTTP 레코드도 같은 앱 필드를 싣는다 — 한 세션은 한 앱이다.
    app: object = None
    app_ip: str = ""
    #: 장애가 요청한 재시도 세션 수(`Plan.retries`) — `_open` 이 읽는다
    retries: int = 0
    #: 재시도를 **IPv4 로** 연다(`Plan.v4_retry` · 34번 IPv6 경로 실패 · 2026-11-19)
    v4_retry: bool = False
    #: **세션 내내 down 이 멎었다**(`Plan.dn_stall` · 23번 · 2026-11-21) — 모든 레코드가 정체 구간이다
    dn_stall: bool = False
    #: 핸드오버 직후 정체 **길이(초)**. `0` 은 없음. 첫 전환에서 `freeze` 로
    #: 바뀌고 0 이 된다 — 한 세션에 한 번이다.
    ho_stall_s: float = 0.0
    #: 정체를 걸 **전환 도착 셀** 키(`Plan.ho_stall_cells`). `None` 이면 어느 셀로 넘어가도 건다(옛 동작)
    ho_stall_cells: object = None
    #: 3번 정체를 이미 정했나(열 때 장애가 있었거나 · 장애 중 구간 셀을 한 번 만났다). 한 세션에 한 번만 정한다 —
    #: 열 때 정한 몫(`HO_STALL_SHARE`)을 전환마다 다시 굴리면 같은 세션이 몫보다 자주 멈춘다
    ho_decided: bool = False
    #: 장애 중 구간 셀이 낀 전환을 **이미 한 번 지났나**(2026-12-15 · `scenarios.HO_STALL_PER_HANDOVER`). 첫 구간 전환은
    #: 열 때 정한 몫을 쓰고, 그다음 구간 전환부터 전환마다 다시 정한다 — 첫 전환에서 두 번 굴리지 않으려는 표시다
    ho_seen: bool = False
    #: **노드 다운으로 끊기는 시각**(epoch · 2026-11-04). `-1` 은 끊기지 않는다. 세운 분의
    #: 레코드가 그 세션의 마지막이다 — `End` 를 그 시각에 내고 남은 양은 흐르지 않는다
    #: (`SessionEngine.cut` · `pemdb1._node_down_cuts`)
    cut_t: float = -1.0
    #: **이번 전환을 이 시각에 한다**(epoch · `-1` 은 없음) — 옛 eNB 다운 뒤 이웃 셀 재연결이 세웠다.
    #: 2026-11-26 부터 eNB 다운은 세션을 끊고 옆 셀에서 새 세션을 열어(`pemdb1._enb_down_cut`) 지금은 세우는 곳이 없다
    ho_at_t: float = -1.0
    #: **분 강도로 걷히는 망가짐**(`Plan.fade` · 2026-11-19). 시나리오와 열 때 강도, 망가지기 전
    #: 총량(`traffic`·`plain` 과 같은 순서)이다. `None` 이면 옛 동작 — 열 때 정한 총량을 선형으로 낸다
    fade_sc: object = None
    fade_i0: float = 0.0
    norm_traffic: tuple = ()
    norm_plain: tuple = ()
    #: 지난 분들의 `(누적 비율 시작, 끝, 가중)` — 가중 = 그 분 강도 / 열 때 강도(1 상한).
    #: 누적은 `평소×f + (망가짐−평소)×Σ가중×구간` 이라 분마다 늘기만 한다(`_fade_g`)
    fade_seg: list = field(default_factory=list)


#: 정체 구간에 **멈추는** 누적 필드 — down payload 만이다. 재전송·패킷 수는
#: 계속 오른다(보냈는데 안 들어간다). `ThroughputTime` 도 흐른다 — 활성인데
#: 바이트가 안 오는 것이 정체이고, 그래야 `Q-05` 도 함께 꺾인다.
STALL_FROZEN = ("Dnlink_PayloadPacketCount", "Dnlink_PayloadSize")


def _freeze_frac(f: float, a: float, b: float) -> float:
    """선형 누적 비율 `f` → `[a, b]` 동안 멈춘 비율.

    `a` 이전은 **선형 그대로**, `[a, b]` 는 평평, `b` 이후 남은 구간이
    밀린 양을 나눠 갖는다(정체가 풀리면 몰려 들어온다). 연속 함수이고
    `f=1` 이면 1 이라 `Σ Delta = Total` 이 유지된다(대장 §5 조건 10).
    """
    if f <= a:
        return f
    if f <= b:
        return a
    return a + (f - b) * (1.0 - a) / (1.0 - b)


def _freeze_frac_all(f: float, fz: tuple[float, float], done: tuple = ()) -> float:
    """정체 구간이 여럿일 때의 `_freeze_frac` (2026-12-15) — 가장 늦은 구간(`fz`)부터 앞 구간 순으로 겹친다.

    앞 구간은 모두 `fz` 시작 전에 끝났다(`_emit` 이 그럴 때만 새 구간을 건다). 그래서 `f ≤ fz[0]` 이면 앞 구간들만
    걸린 옛 값 그대로이고(이미 낸 줄과 같다), 각 구간 안은 평평하다. 단조 · 연속이고 `f=1` 이면 1 이다.
    `done` 이 비면 `_freeze_frac` 와 같다."""
    x = _freeze_frac(f, *fz)
    for a, b in reversed(done):
        x = _freeze_frac(x, a, b)
    return x


# --------------------------------------------------------------------------
# 분포
# --------------------------------------------------------------------------


@functools.lru_cache(maxsize=4096)
def geom_p(mean: float, k_max: int) -> float:
    """``sum_{k=1..k_max} p^k = mean`` 을 푸는 ``p``.

    상한에서 잘린 기하분포의 평균을 **원하는 값에 정확히** 맞추기 위한 것이다.
    그냥 `p = mean/(1+mean)` 을 쓰면 꼬리를 자른 만큼 평균이 내려가고, 그러면
    분당 세션 수가 설정(`rates.transport`)보다 적게 나온다 — 집계 분모가
    조용히 줄어드는 형태라 알아채기 어렵다.

    단조증가 함수라 이분법으로 충분하다. 분당 한 번 도는 자리다.

    **같은 인자면 같은 값이라 기억해 둔다**(2026-12-10) — 실제로는 호마다 불린다(`SessionEngine.minute` · 분당 수만 번).
    인자는 그 분의 평균 × Call Type 가중이라 종류가 몇 개뿐이다. 값은 그대로다(순수 함수)
    """
    if mean <= 0:
        return 0.0
    if mean >= k_max:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        s = term = 0.0
        term = 1.0
        for _k in range(k_max):
            term *= mid
            s += term
        if s < mean:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# --------------------------------------------------------------------------
# 엔진
# --------------------------------------------------------------------------


class SessionEngine:
    """활성 세션을 이월하며 분마다 U-Plane 레코드를 낸다.

    ## 데몬이 재시작되면 활성 세션이 사라진다

    그때는 진행 중이던 세션의 `End` 가 영영 나오지 않는다(설계 §2.1). 기동 시
    활성 세션 없음으로 시작하고 그 분부터 새 세션만 만든다 — **누락분은 그
    세션들의 누적뿐이고, 집계는 `End` 만 세므로 "그 분에 종료된 세션이 적었다"
    로 나타난다.** 0 으로 채우지 않는다(불변규칙 4·17). 기동 직후 몇 분은
    종료 레코드가 정상 상태보다 적고, 평균 수명만큼 지나면 찬다.
    """

    def __init__(self, gen, rates: dict, shape: Shape | None = None,
                 seed: int = 20260903):
        self.gen = gen
        self.shape = shape or Shape()
        self.rng = random.Random(seed + 909)
        self.active: list[Session] = []
        self._sid_n = 0
        #: 이번 분에 세션 레코드를 낸 사람(IMSI) — 셀 키별, 그 분 끝 셀. 2번 행사장이 「지금 그 셀에 있는 사람」을 센다
        #: (`pemdb1._crowd_now` · 2026-12-07). 화면 체감 통계의 활성 가입자(`ACTIVE_SUBS`)와 같은 사람들이다
        self.minute_users: dict[str, set] = {}
        #: 정지 셀 → 이웃 셀 (`j-sc-27`). `pemdb1` 이 **분마다** 넣는다 —
        #: 장애가 없는 분에는 `None` 이고 그때는 아무 일도 하지 않는다.
        self.relocate = None
        #: 다운 장비 집합(`scenarios.node_down_set`) — `pemdb1` 이 분마다 넣는다. 그 장비로
        #: 가는 핸드오버를 막는다(2026-11-04). `None` 이면 다운이 없다
        self.down = None
        #: 이번 분의 시나리오 분 번호 — `pemdb1` 이 분마다 넣는다. 걷히는 망가짐(`Session.fade_sc`)이
        #: 그 분의 강도를 묻는 데 쓴다. `None` 이면 걷지 않는다(옛 동작)
        self.fade_minute = None
        #: 이 분 활성 3번 장애의 (구간 셀, 멈출 몫) — `pemdb1` 이 분마다 넣는다(`scenarios.ho_fault_cells`). None 이면 없다
        self.ho_fault = None

        #: Call Type 가중 — 설정이 있으면 기본표 위에 덮는다(키만 바꿀 수 있게).
        self._ctw = dict(CT_SESSION_W)
        self._ctw.update({str(k): float(v)
                          for k, v in (self.shape.call_type_weight or {}).items()})

        base = max(1, int(rates.get("transport", 0) or 0))
        #: 분당 **새 세션 수**(피크). `rates.transport` 를 그대로 쓴다 — 정상
        #: 상태에서 종료 레코드 수가 이 값이므로 집계 분모가 전과 같다.
        self.sessions_peak = base
        #: DNS 질의를 하는 세션 비율. 나머지는 캐시 히트다(§1.4).
        self.p_dns = min(1.0, (rates.get("dns", 0) or 0) / base)
        #: 세션당 HTTP 트랜잭션 **기대값**. `p_http × E[m]` 이 이 값이어야
        #: 분당 HTTP 레코드 수가 `rates.http` 가 된다.
        self.http_per_session = (rates.get("http", 0) or 0) / base
        self.p_http = min(1.0, self.http_per_session
                          / max(1.0, self.shape.http_tx_mean))
        #: 수명 분포의 모수. 평균을 `span_mean` 에 맞춘다.
        #:
        #: **`-1` 이 핵심이다.** `_span` 은 1 에서 시작해 더 가므로
        #: `E[span] = 1 + sum_{k=1..max-1} p^k` 이고, 그 합이 `span_mean - 1`
        #: 이어야 한다. `-1` 을 빼먹으면 평균이 1 만큼 커지고 — 실측에서
        #: transport 원시가 66,000/분(= 22,000 × 3.0)으로 나왔다. 집계가 세는
        #: 수는 그대로라 **에러도 집계 차이도 없이 파일만 1.5배** 커진다.
        self._span_p = geom_p(self.shape.span_mean - 1.0,
                              self.shape.span_max - 1)
        #: 전환 토폴로지 — 섹터 간 + **인접 eNB**. 전에는 같은 eNB 안에서만
        #: 골랐고, 그러면 장비 ID 와 TAC 가 **구조적으로** 바뀔 수 없었다
        #: (셀 마스터 실측: 같은 eNB 안 장비 갈림 0 · TAC 갈림 0). 노드 축이
        #: 세션 안에서 갈리는 것은 `S1`·`S1_MME` 뿐이고, 실 XDR 도 레코드에
        #: 장비 필드가 한 벌뿐이라 전환 후 값이 남는다 — `handover` 머리말.
        self.ho_topo = Topology(gen.cells)

        #: 필드 인덱스 캐시. 분당 수만 레코드를 도는 자리에서 이름으로 쓰면
        #: 호출마다 dict 조회가 붙는다(설계 §5.1).
        idx = gen.index["transport"]
        self._i_user = tuple(idx[f] for f in USER_FIELDS)
        self._i_const = tuple(idx[f] for f in TRANSPORT_CONST)
        self._i_head = tuple(idx[f] for f in (
            "SummaryCreateTime", "OngoingFlag", "SessionID",
            "SessionCreatedTime", "SGW_ID", "PGW_ID", "MME_ID",
            "eNB_ID", "Cell_ID"))
        self._i_traffic = tuple(
            (idx[f"Traffic_Total_{n}"], idx[f"Traffic_Delta_{n}"])
            for n in TRAFFIC_PAIRS)
        self._i_plain = tuple(idx[f] for f in CUM_PLAIN)
        self._i_times = tuple(
            tuple(idx[f"Traffic_{g}_{d}_{w}"] for w in ("FirstTime", "LastTime"))
            for g in ("Total", "Delta") for d in ("Uplink", "Dnlink"))

    # -- 호 → 세션 ------------------------------------------------------

    def classify(self, rec: Rec) -> str | None:
        """C-Plane 레코드의 결말. ``None`` 이면 U-Plane 을 만들지 않는다.

        판정 순서가 중요하다. 절단(`drop_flag`)이 선 호는 Cause 를 봐야 하고,
        **핸드오버 유발 해제는 절단이 아니므로**(불변규칙 6) 절단 분기에
        들어오지 않는다 — `_coerce` 가 절단 호에는 비정상 Cause 만 붙이고
        뮤테이터도 `121`·`500` 처럼 비정상만 심는다.
        """
        if rec.get("success_flag") != "1":
            return None                 # 베어러가 서지 않았다 — 흘릴 것이 없다
        if rec.get("drop_flag") == "1":
            rel = rec.get("UEContextRelease_Cause")
            return OUT_RST if rel in RAN_LOST_CAUSES else OUT_STALL
        if self.rng.random() < self.shape.app_abort:
            # 무응답을 기록 한 건마다 정하면(`realism.NORESP` · 12-18) 세션째 끊지 않는다. 수는 그대로 뽑아
            # 뒤따르는 난수 흐름은 옛 동작과 같다
            if NORESP_PER_RECORD["on"]:
                return OUT_NORMAL
            return OUT_ABORT            # C-Plane 정상인데 앱이 끊었다
        return OUT_NORMAL

    def session_lambda(self, ts: datetime, n_calls: int) -> float:
        """이번 분의 **호당 세션 수** 평균.

        `rates.transport × f_call(h) × f_sess(h)` 개의 세션을 `n_calls` 개의
        성공 호에 나눠 담는다. 호 수가 이미 `f_call` 을 타고 있으므로
        `n_calls` 로 나누면 그 성분이 상쇄되고, 결과적으로 분당 새 세션 수가
        **설정값 × 두 곡선의 곱**이 된다.

        시간대 곡선을 호 수·호당 세션 수·세션당 바이트 **셋에** 걸어 총 트래픽
        4배를 유지한다(설계 §4):

            04시  호 1/1.14 × 호당 세션 1/1.75 × 세션 바이트 1/2 = 총 1/4
            19시     1      ×        1        ×       1        = 총 1
        """
        if n_calls <= 0:
            return 0.0
        if not self.gen.diurnal:
            return self.sessions_peak / n_calls
        hour = self.gen.curve_time(ts).hour        # 가상 시각(곡선만) — 레코드 시각이 아니다
        f_call = diurnal_factor(hour, "lte_call")
        f_sess = diurnal_factor(hour, "uplane_sessions")
        return self.sessions_peak * f_call * f_sess / n_calls

    def _ct_weight(self, call: Call) -> float:
        """그 호가 세션을 열 상대 가중. 모르는 코드는 1.0(기준)이다.

        **0 으로 떨어뜨리지 않는다** — 코드 테이블에 없는 Call Type 이 오면
        그 호의 트래픽이 통째로 사라지고, 그것은 "그 절차는 데이터를 안
        쓴다"와 구분되지 않는다(불변규칙 17).
        """
        return self._ctw.get(str(call.call_type or ""), 1.0)

    def _k(self, p: float) -> int:
        """호 하나가 여는 세션 수 — 상한에서 잘린 기하분포.

        **0 이 나올 수 있다.** 성공 호인데 데이터를 안 쓰는 경우가 있다 —
        Paging·TAU·Detach 처럼 사용자 트래픽과 무관한 절차가 그렇고, 야간에는
        호당 세션 수 평균 자체가 1 아래로 내려간다(위 `session_lambda`).
        """
        rng = self.rng
        k = 0
        kmax = self.shape.sessions_max
        while k < kmax and rng.random() < p:
            k += 1
        return k

    def _span(self) -> int:
        """세션 수명(분) — 1 에서 시작해 잘린 기하분포. 짧은 게 많다."""
        rng = self.rng
        n = 1
        p = self._span_p
        while n < self.shape.span_max and rng.random() < p:
            n += 1
        return n

    # -- 분 단위 ---------------------------------------------------------

    def minute(self, ts: datetime, calls: list[Call],
               mutate=None, plan_mutate=None) -> dict[str, list[list[str]]]:
        """한 분의 U-Plane 레코드를 계열별로 낸다.

        ``mutate(series, rec, cell)`` 는 활성 시나리오의 뮤테이터를 거는
        콜백이다. **DNS 를 먼저 만들고 거기에 뮤테이터를 걸어 본 뒤** TCP·HTTP
        를 만든다 — `SC-05`(DNS 열화)가 심은 실패가 그 세션의 연결을 실제로
        막아야 한다(§1.2). 순서를 뒤집으면 "DNS 장애 중에도 HTTP 가 정상"인
        지금의 문제가 그대로 남는다.

        ``plan_mutate(cell, plan)`` 는 **세션 총량**에 거는 콜백이다
        (`scenarios.PLAN_MUTATORS`). 양(量) 필드를 분 레코드에서 고치면
        `Traffic_Total_*` 의 누적이 역전하므로 — `_emit` 의 분 쪼개기를 통과해야
        단조성이 원리적으로 보장된다 — 총량 단계에서만 바꾼다(V3 규칙 U-1·U-2).
        **이월 세션에는 걸지 않는다**: 세션이 열릴 때 한 번 정해지고, 분마다 다시
        걸면 같은 세션의 누적이 분 경계에서 점프한다.
        """
        slot = ts.timestamp()
        out: dict[str, list[list[str]]] = {"transport": [], "dns": [], "http": []}
        # 세션당 바이트에 걸리는 시간대 배율. 세션을 **열 때 한 번** 쓴다 —
        # 분마다 다시 걸면 한 세션의 누적이 분 경계에서 점프한다.
        tf = self.gen._traffic_scale("transport", ts)

        # 이월분을 먼저 떼어 둔다. `self.active` 에 새 세션이 쌓이므로 같은
        # 리스트를 돌면 **새 세션이 두 번 나온다.**
        carried = self.active
        self.active = []
        self.minute_users = {}

        # ① 새 세션 — 성공 호에서 파생된다.
        #
        # **Call Type 마다 확률이 다르다**(2026-10-15). 알림만 받고 끝나는
        # 호(PAGING·TAU·DETACH)는 데이터 세션을 열지 않는다. 총량은 그대로
        # 유지하려고 **그 분 호들의 가중 평균으로 정규화**한다 — 안 하면
        # `rates.transport`(분당 새 세션 수)가 가중치에 끌려 조용히 줄어든다.
        w_of = self._ct_weight
        wsum = sum(w_of(c) for c in calls)
        lam = self.session_lambda(ts, len(calls))
        # 가중 평균이 0 이면 그 분은 트래픽을 낼 호가 하나도 없다는 뜻이다 —
        # 0 으로 나누지 않고 세션을 만들지 않는다(불변규칙 4: 비어 있는 것이
        # 사실이다).
        norm = (len(calls) / wsum) if wsum > 0 else 0.0
        for call in calls:
            w = w_of(call) * norm
            if w <= 0:
                continue
            p = geom_p(min(lam * w, float(self.shape.sessions_max)),
                       self.shape.sessions_max)
            for _ in range(self._k(p)):
                self._open(ts, slot, tf, call, out, mutate, plan_mutate)

        # ② 이월 세션 — 이번 분의 레코드를 낸다. 끊긴 세션(`cut_t`)은 이 분이 마지막이다
        for s in carried:
            self._emit(ts, slot, s, out, mutate)
            if s.i < s.span and s.cut_t < 0:
                self.active.append(s)
        return out

    def cut(self, s: Session, t: float) -> None:
        """노드 다운 — 이 세션을 ``t`` 에 끊는다(2026-11-04 사용자 결정).

        이번 분 레코드가 `End`(첫 분이면 `Single`)가 되고 누적은 **거기까지만** 오른다
        (`_emit` 의 `now`) — 남은 양을 이 분에 몰아 내지 않는다. 정상 종료가 아니므로
        FIN 을 지운다. RST 도 달지 않는다 — 장비가 죽어 끝을 알리는 패킷이 없다. 남은
        HTTP 도 없다. 정체 증거(창 닫힘)는 원래 값 그대로다
        """
        if s.cut_t >= 0:
            return
        s.cut_t = t
        s.http_left = 0
        pos = {f: i for i, f in enumerate(TRANSPORT_CONST)}
        const = list(s.const)
        const[pos["FinCount"]] = "0"
        s.const = tuple(const)

    def _open(self, ts: datetime, slot: float, tf: float, call: Call,
              out: dict, mutate, plan_mutate=None, retry_of=None,
              ipv: str | None = None) -> None:
        """세션 하나를 열고 그 분의 레코드를 낸다.

        순서는 실제 call flow 다 — 도메인을 풀고(DNS), 연결하고(TCP), 요청한다
        (HTTP). **DNS 가 실패하면 여기서 끝난다** — transport 도 http 도 없다.
        """
        rng = self.rng
        gen = self.gen
        # 세션 시작은 호가 베어러를 세운 시각 이후다. 분 안에 남은 시간이 거의
        # 없으면 분 끝에 붙인다 — 분 경계를 넘겨 다음 분으로 미루지 않는 이유는
        # 그 호의 U-Plane 이 **같은 분**에 보여야 시나리오 강도가 어긋나지
        # 않기 때문이다(`cli.cmd_run` 의 "같은 분 좌표" 주석).
        t0 = min(max(call.t, slot), slot + 58.0)
        if retry_of is not None:
            # 재시도는 **조금 뒤**다 — 실패를 보고 다시 누르기까지.
            # **34번 IPv4 되붙기는 사람이 아니라 단말이 한다**(2026-11-26 검수 · 사용자 승인) — Happy Eyeballs
            # (RFC 8305 §5)는 v6 시도 뒤 Connection Attempt Delay(기본 250ms · 권장 상한 2초)만 기다리고 v4 를 연다.
            # 전에는 사람의 재시도와 같은 1~8초라 「몇 초 기다림」으로 보였다. 값은 그 RFC 의 기본·상한이다
            gap = rng.uniform(0.25, 2.0) if ipv == "1" else rng.uniform(1.0, 8.0)
            t0 = min(t0 + gap, slot + 59.0)
        # **다운 SGW·PGW 로는 다운 시각 뒤에 세션을 열지 않는다**(2026-11-04 · 두 번째 겹).
        # 첫 겹은 `pemdb1.records` 의 `down_opens_session` 이다 — 거기서 빠진 경로(재시도 세션 등)를
        # 여기서 막는다. 다운 시각을 모르면(분 단위) 그 분부터 막는다
        if self.down is not None:
            from .scenarios import down_at, down_of
            hit = down_of(self.down, core=(call.cell.mme_id, call.cell.sgw_id, call.cell.pgw_id))
            if hit is not None:
                at = down_at(self.down, hit[0], hit[1])
                if at is None or t0 >= at:
                    return

        self._sid_n += 1
        sid = f"{int(slot):x}{self._sid_n:05x}"

        # ⓪ 앱 — **이미 매핑된 것처럼** 사전의 엔드포인트 하나를 고른다
        # (`apps` 머리말). DNS 질의명·TCP 상대·HTTP Host 가 전부 이 앱이다
        # 장애 대상 셀이면 **대상 앱이 더 자주 나오는 사전**이다(22번 결제 등)
        if retry_of is not None:
            app, host = retry_of      # **같은 앱**을 다시 시도한다
        else:
            app = gen.app_book_for(call.cell).pick(rng) if gen.app_book else None
            host = app.host(rng) if app is not None else None
        #: 서버 주소는 **세션 하나에 하나**다 — CIDR 이 넓으면 레코드마다
        #: 다시 뽑지 않게 여기서 정한다
        app_ip = app.ip_out(rng) if app is not None else ""
        # IP 버전도 **세션 하나에 하나**다 — DNS 질의 종류·TCP·HTTP 가 같은 값을 갖는다
        # 34번 IPv4 재시도는 **이미 받아 둔 A 로** 다시 붙는다(Happy Eyeballs) — 분포에서 다시 뽑지 않는다
        v4_fallback = retry_of is not None and ipv == "1"
        ipv = ipv or self._ip_version()

        # ① DNS — 선행. 확률 p_dns 로만 일어난다(나머지는 캐시 히트)
        if rng.random() < self.p_dns:
            rec = gen.uplane_rec("dns", ts, tf, call.cell, t0 - 0.02,
                                 call.user, call.apn, F_SINGLE, sid)
            rec.set("IP_Version", ipv)
            rec.set("QueryType", "1" if v4_fallback else self._query_type(ipv))
            if host is not None:
                rec.set("QueryName", "." + host)
                # **앱 식별은 질의 도메인으로 붙인다**(2026-10-28 사용자 결정).
                # 운영 프로브도 DNS 는 질의명을 `DOMAIN_PATTERN` 에 맞춰 앱을
                # 판정한다. 없으면 결제 DNS 지연(`j-sc-22`)이 PAY 등급에 안
                # 보이고 프로파일 라벨(`T-Service`)로 묻힌다.
                # `App_IPv4`·`App_Port` 는 **그대로 둔다** — 그 상대는 앱
                # 서버가 아니라 DNS 서버다.
                rec.set("App_ID", app.idx)
                rec.set("App_Group_Code", app.group)
            if mutate is not None:
                mutate("dns", rec, call.cell)
            out["dns"].append(rec.values)
            if self._dns_failed(rec):
                # 이름을 못 풀었다 — 연결할 대상이 없다(§1.2). 세션이 없다.
                return

        # ② TCP — 세션이 있으면 **반드시** 생긴다
        span = self._span()
        if call.outcome == OUT_RST:
            # 즉시 끊김 — 무선이 끊어졌으므로 길게 못 간다
            span = 1 if rng.random() < 0.7 else 2
        sess = self._plan(ts, tf, call, t0, span, sid, plan_mutate, app, host,
                          app_ip, ipv, retry=retry_of is not None)
        # **다운 장비를 코어로 열린 세션** — 다운 시각 전에 붙은 호에서 열렸다(시작 분 안).
        # 그 시각에 끊는다 — 안 끊으면 다음 분까지 죽은 SGW 로 데이터가 흐른다(2026-11-04).
        # 다운 시각 **뒤**에 시작하는 세션은 위(`_open` 머리)에서 이미 열지 않았다
        if self.down is not None:
            from .scenarios import down_at, down_of
            hit = down_of(self.down, core=sess.core)
            if hit is not None:
                at = down_at(self.down, hit[0], hit[1])
                self.cut(sess, max(at if at is not None else slot, sess.t0))
        self._emit(ts, slot, sess, out, mutate)
        if sess.i < sess.span:
            self.active.append(sess)
        # 장애가 재시도를 요청했으면 **같은 앱으로 새 세션**을 연다. 재시도의
        # 재시도는 없다 — 끝없이 불어나면 분당 레코드 수가 폭주한다
        if retry_of is None and app is not None:
            for _ in range(sess.retries):
                self._open(ts, slot, tf, call, out, mutate, plan_mutate,
                           retry_of=(app, host), ipv="1" if sess.v4_retry else None)

    def _ip_version(self) -> str:
        """세션의 IP 버전 — transport 실측 분포(`IP_Version` · jp 프로파일 v6 80.7%)에서 뽑는다.

        전에는 칸이 템플릿 기본값(빈 값)이었다(2026-11-19 · 신규 34번 IPv6 경로 실패의 전제). 분포가
        없으면 비운다 — 지어 넣지 않는다(불변규칙 17)
        """
        smp = self.gen.samplers.get("transport")
        v = smp.categorical("IP_Version", "", rng=getattr(self.gen, "aux_rng", None)) if smp is not None else ""
        return v if v in ("1", "2") else ""

    def _observed_handshake(self, const: list) -> None:
        """악수를 못 본 세션 상수를 **관측된 악수**로 채운다 — 33번 ② 보안 연결 실패 전용.

        새 값을 두지 않는다. 시각은 평소 레코드가 악수를 채우는 식(`generator.uplane_rec` 의
        `SynFirstTime` +0.06 · +0.10초)이고, 횟수는 1(관측된 악수의 최빈값), MSS 는 실측 분포를
        0(미관측) 밖에서 다시 뽑는다(`_query_type` 과 같은 조건부 추첨)
        """
        try:
            ack = float(const[_C["AckTime"]] or 0)
        except ValueError:
            ack = 0.0
        if const[_C["SynCount"]] not in ("0", "") and ack > 0:
            return
        const[_C["SynCount"]] = "1"
        const[_C["SynAckCount"]] = "1"
        try:
            t = float(const[_C["SynFirstTime"]])
        except ValueError:
            return                          # 기준 시각을 모르면 지어 넣지 않는다(불변규칙 17)
        const[_C["SynAckFirstTime"]] = f"{t + 0.06:.6f}"
        const[_C["AckTime"]] = f"{t + 0.10:.6f}"
        smp = self.gen.samplers.get("transport")
        for f in ("SynMssSize", "SynAckMssSize"):
            if const[_C[f]] not in ("0", "") or smp is None:
                continue
            for _ in range(8):
                v = smp.categorical(f, "0", rng=getattr(self.gen, "aux_rng", None))
                if v != "0":
                    const[_C[f]] = v
                    break

    #: IP 버전과 맞는 DNS 질의 종류 — v4 는 A(1), v6 는 AAAA(28). HTTPS(65)는 둘 다 묻는다
    QTYPE_OK = {"1": frozenset({"1", "65"}), "2": frozenset({"28", "65"})}

    def _query_type(self, ipv: str) -> str:
        """DNS `QueryType` — 실측 분포를 **그 IP 버전에 맞는 값으로만** 다시 뽑는다(조건부 추첨).

        새 비율을 두지 않는다 — 허용 집합 밖이 나오면 다시 뽑아 실측의 상대 비율을 지킨다. 한계: 세션
        하나에 질의 하나라 실측의 A·AAAA 동시 질의(Happy Eyeballs)는 없다 — v6 세션이 80% 라 A 비중이
        실측(46%)보다 낮게 나온다
        """
        smp = self.gen.samplers.get("dns")
        ok = self.QTYPE_OK.get(ipv)
        if smp is None:
            return ""
        v = smp.categorical("QueryType", "", rng=getattr(self.gen, "aux_rng", None))
        if ok is None:
            return v
        for _ in range(8):
            if v in ok:
                return v
            v = smp.categorical("QueryType", "", rng=getattr(self.gen, "aux_rng", None))
        return "28" if ipv == "2" else "1"

    @staticmethod
    def _dns_failed(rec: Rec) -> bool:
        """DNS 질의가 실패했는가 — 응답 코드·응답 유무·답 개수로 본다.

        `0`(NOERROR)인데 답이 0건인 질의도 **실패다**. 성공으로 보면 연결할 IP
        가 없는데 TCP 가 서는 모순이 생긴다(graphio `uplane_agg` 의 `DNS_OK` 와
        같은 판정).

        **빈 값은 "모름"이고, 모름을 실패로 단정하지 않는다**(불변규칙 17).
        실측 분포가 0.385% 확률로 빈 `ReplyCode`·`AnswerCount` 를 낸다
        (원본 .dat 에 그렇게 들어 있었다). 그것을 실패로 읽으면 **근거 없이
        세션을 죽이고** 분당 수십 건의 transport 가 사라진다 — 에러는 나지
        않고 집계 분모만 줄어든다. `"" or 0` 꼴로 쓰면 빈 값이 0 으로 접혀
        바로 그 함정에 빠진다.
        """
        def num(name: str) -> float | None:
            v = rec.get(name, "").strip()
            if not v:
                return None
            try:
                return float(v)
            except ValueError:
                return None

        code = rec.get("ReplyCode", "").strip()
        if code and code != "0":
            return True                 # 명시적 에러 rcode (SERVFAIL·NXDOMAIN…)
        rt = num("ResponseTime")
        if rt is not None and rt <= 0:
            return True                 # 무응답 — 경로가 끊겼다
        ans = num("AnswerCount")
        return ans is not None and ans <= 0

    def _plan(self, ts: datetime, tf: float, call: Call, t0: float,
              span: int, sid: str, plan_mutate=None,
              app=None, host: str | None = None, app_ip: str = "",
              ipv: str = "", retry: bool = False) -> Session:
        """세션 하나의 수명치를 **한 번에** 정한다.

        짧은 단위로 레코드 하나씩 만들지 않는 이유는 성능이다(설계 §5.1) —
        분당 수만 세션을 돌면서 세션마다 프로파일 샘플링을 여러 번 하면 그것만
        으로 틱이 눈에 띄게 느려진다. 여기서 한 번 뽑고 분마다 쪼갠다.
        """
        rng = self.rng
        gen = self.gen
        # 세션 **총량**을 담은 레코드를 한 번 만든다. 프로파일의 수치 분포가
        # 곧 세션 총량의 분포다(머리말). 이 레코드 자체는 내보내지 않고
        # 상수·누적값만 뽑아 쓴다 — 분 레코드는 `_emit` 이 만든다.
        rec = gen.uplane_rec("transport", ts, tf, call.cell, t0,
                             call.user, call.apn, F_END, sid)
        idx = gen.index["transport"]
        vals = rec.values

        # 길이와 **느슨하게** 연동한다(§1.3) — 긴 세션이 더 많이 흘린다.
        # 평균 1 인 계수라 총량의 기댓값은 그대로다.
        size_f = 0.5 + 0.5 * span / max(1.0, self.shape.span_mean)

        traffic = [float(vals[idx[f"Traffic_Total_{n}"]] or 0) * size_f
                   for n in TRAFFIC_PAIRS]
        plain = tuple(float(vals[idx[n]] or 0) * size_f for n in CUM_PLAIN)
        # 앱 그룹별로 총량을 다시 정한다 — `app_traffic` 머리말. 처리시간 상한
        # (아래 `cap_us`)과 장애 훅보다 **앞**이다
        traffic = app_traffic(traffic, app.group if app is not None else None,
                              span, self.shape.app_traffic, rng)
        # 셀마다 · 시간대마다 · 망 모드(5G NR)마다 처리율 · aRTT 가 다르게(12-14 검토표 ④ · `realism.shape_plan`). 바이트 · 건수는
        # 그대로 두고 처리 시간 · RTT 합만 고친다. 아래 처리 시간 상한과 장애 훅보다 **앞**이다 — 장애는 이 바탕 위에서 일어난다.
        # 5G 장애가 NR 을 풀면 그 호의 망 모드가 LTE 라 NR 배율이 붙지 않는다. 꺼져 있으면 그대로
        from . import realism
        if realism.active():
            traffic, plain = realism.shape_plan(traffic, plain, TRAFFIC_PAIRS, CUM_PLAIN, call.cell.cell_key,
                                                gen.curve_time(ts).hour, call.net_mode)

        # **처리시간은 세션 길이를 넘을 수 없다**(2026-10-28). 총량을 실측 분포
        # (몇 시간짜리 세션이 섞여 있다)에서 뽑아 몇 분짜리 세션에 쪼개 넣으면
        # 1분 레코드의 `Delta.ThroughputTime` 이 1분을 넘는다 — 실측 상위 1% 가
        # 분당 16,524초였다. 그러면 큰 전송일수록 처리율이 0 에 붙어 체감 저속
        # 판정이 전원에게 켜지고, 장애 셀과 평시 셀이 구분되지 않는다.
        # 분 쪼개기가 균등(`_emit` 의 `(i+1)/span`)이라 총량 상한 `span × 60초`
        # 가 곧 분당 60초 상한이다. **장애 훅보다 먼저 건다** — 장애가 늘린
        # 처리시간(저속 시나리오)은 그대로 살아야 한다.
        cap_us = span * 60e6
        for i, n in enumerate(TRAFFIC_PAIRS):
            if n.endswith("ThroughputTime"):
                traffic[i] = min(traffic[i], cap_us)

        if call.outcome == OUT_STALL:
            # 한쪽만 지속 — 재전송이 급증하고 ACK 이 안 온다. `U-12`(down
            # 재전송률)가 이것을 집는다(§3.2). 분모(Payload 패킷)는 그대로 두고
            # 분자만 올린다 — 비율이 실제로 움직여야 탐지가 성립한다.
            for i, n in enumerate(TRAFFIC_PAIRS):
                if n.endswith("RetransPacketCount"):
                    traffic[i] = max(1.0, traffic[i]) * rng.uniform(8.0, 20.0)

        const = [vals[idx[f]] for f in TRANSPORT_CONST]
        if app is not None:
            # **장애 훅보다 먼저 덮는다** — `plan.const` 로 앱을 보고 고르는
            # 장애(21·22번)가 덮이기 전 값(프로파일 추첨)을 보면 안 된다
            for f, v in (("App_ID", app.idx), ("App_Group_Code", app.group),
                         ("App_IPv4", app_ip), ("App_Port", app.port_out),
                         ("Protocol", app.protocol),
                         ("ClientHelloDomain", "." + host),
                         ("LastDnsQueryName", "." + host)):
                const[_C[f]] = v
        const[_C["IP_Version"]] = ipv
        # 첫 RST 방향 — 프로파일 RST 는 방향을 모른다(빈 값 · 불변규칙 17). RST 가 없으면 0(none)
        const[_C["RstDirection"]] = "0" if const[_C["RstCount"]] in ("0", "") else ""
        freeze: tuple[float, float] | None = None
        ho_stall_s = 0.0
        ho_stall_cells = None
        ho_stall_here = False
        reset = syn_fail = tls_fail = v4_retry = dn_stall = False
        retries = 0
        fade_sc, fade_i0 = None, 0.0
        norm_traffic: list[float] = []
        norm_plain: tuple = ()

        # ── 장애 훅 (V3 규칙 U-1) ─────────────────────────────────────
        #
        # **여기가 양(量) 필드를 바꾸는 유일한 자리다.** `_emit` 의
        # `now = 1.0 if last else (i+1)/span` 쪼개기를 통과하므로 `Total` 역전이
        # 원리적으로 불가능하다. 분 레코드에서 직접 고치면 같은 세션의 누적이
        # 분 경계에서 거꾸로 갈 수 있고, 그것은 에러 없이 `U-12` 를 음수로
        # 만든다. `Traffic_Delta_*` 는 Parquet 에 없으므로 건드리지 않는다.
        #
        # **`size_f` 를 곱한 뒤에 건다**(규칙 U-5). 순서를 바꾸면 긴 세션만
        # 과도하게 나빠진다 — 길이와 양의 느슨한 연동이 장애 배율에 증폭된다.
        if plan_mutate is not None:
            totals = {f"Traffic_Total_{n}": traffic[i]
                      for i, n in enumerate(TRAFFIC_PAIRS)}
            totals.update({n: plain[i] for i, n in enumerate(CUM_PLAIN)})
            pl = Plan(totals, dict(zip(TRANSPORT_CONST, const)),
                      call.outcome, span)
            pl.net_mode = call.net_mode
            pl.imsi = call.user[0]
            pl.retry = retry
            plan_mutate(call.cell, pl)
            traffic = [totals[f"Traffic_Total_{n}"] for n in TRAFFIC_PAIRS]
            plain = tuple(totals[n] for n in CUM_PLAIN)
            if pl.fade is not None:
                fade_sc, fade_i0, base = pl.fade
                norm_traffic = [base[f"Traffic_Total_{n}"] for n in TRAFFIC_PAIRS]
                norm_plain = tuple(base[n] for n in CUM_PLAIN)
            # **C-Plane 정상 정체**(G-3) — 장애가 명시로 요청했을 때만이다.
            # `classify()` 의 `drop_flag → OUT_STALL` 은 손대지 않는다. 처음·
            # 마지막 분은 비우지 않는다 — 열린 적 없는 세션처럼 보인다
            if pl.stall and span >= 3 and call.outcome != OUT_STALL:
                k = rng.randint(1, span - 2)
                freeze = (k / span, (k + 1) / span)
            if pl.ho_stall and call.outcome != OUT_STALL:
                ho_stall_s = rng.uniform(3.0, 8.0)
                ho_stall_cells = pl.ho_stall_cells
                ho_stall_here = pl.ho_stall_here
            reset, syn_fail, retries = pl.reset, pl.syn_fail, pl.retries
            tls_fail, v4_retry = pl.tls_fail, pl.v4_retry
            dn_stall = pl.dn_stall and call.outcome != OUT_STALL

        # 규칙 U-4 — **재전송은 페이로드 패킷을 넘지 않는다.** 배율이 겹치면
        # (`OUT_STALL` 의 8~20배 × 장애 훅) 넘을 수 있다. 장애가 없는 분에도
        # 적용한다 — 조건부로 두면 "장애 중에만 규칙이 지켜진다"가 되고,
        # 그 차이는 음수·100% 넘는 재전송률로 조용히 나타난다.
        for _d in ("Uplink", "Dnlink"):
            _ir = TRAFFIC_PAIRS.index(f"{_d}_RetransPacketCount")
            _ip = TRAFFIC_PAIRS.index(f"{_d}_PayloadPacketCount")
            traffic[_ir] = max(0.0, min(traffic[_ir], traffic[_ip]))
            if norm_traffic:
                # 평소 총량도 같은 규칙 — 두 총량 사이를 잇는 값이 규칙 안에 있으려면 양 끝이 안이어야 한다
                norm_traffic[_ir] = max(0.0, min(norm_traffic[_ir], norm_traffic[_ip]))

        if call.outcome == OUT_RST:
            const[_C["RstCount"]] = "1"
            const[_C["FinCount"]] = "0"
            const[_C["RstDirection"]] = ""     # 무선 유실 뒤 누가 먼저 RST 를 보냈는지 모른다
        elif call.outcome == OUT_STALL:
            # ACK 이 안 왔다 → `TCP_OK` 가 세어지지 않아 `U-01` 이 내려간다
            const[_C["AckTime"]] = "0.0"
            const[_C["DnlinkWindowCloseCount"]] = str(rng.randint(1, 4))
        elif freeze is not None or dn_stall or ho_stall_here:
            # 전환 직후 정체는 **코리도 셀에서 연 세션**만 여기서 단다 — 그 셀에서 NR 레그를 붙이는 순간이 전환이다
            # (`scenarios._ho_interruption`). 다른 셀에서 넘어오는 세션은 넘어온 뒤 레코드부터 단다(`_emit` 전환 분기)
            # 수신 창이 닫혔다 — 정체(bad_mask 16)의 증거 필드다. `AckTime`
            # 은 그대로 둔다: 연결은 섰고(`U-01` 정상) 도중에 막힌 것이다.
            # `dn_stall`(23번 · 2026-11-21)은 세션 내내 down 이 오지 않는다 — 양은 변형기가 0 으로 두었다
            const[_C["DnlinkWindowCloseCount"]] = str(rng.randint(1, 4))

        tcp = app is None or app.protocol != "17"
        if tcp and syn_fail:
            # **연결이 서지 않았다** — SYN 을 몇 번 보내고 ACK 를 못 받았다.
            # 흐른 데이터가 없고 1분 안에 끝난다. `U-01` 의 분모에는 들고
            # (`SYN_COUNT>0`) 분자에서는 빠진다(`ACK_TIME=0`)
            const[_C["SynCount"]] = str(rng.randint(2, 4))
            const[_C["SynAckCount"]] = "0"
            const[_C["AckTime"]] = "0.0"
            const[_C["FinCount"]] = "0"
            traffic = [0.0] * len(traffic)
            plain = tuple(0.0 for _ in plain)
            span = 1
            freeze, ho_stall_s = None, 0.0
            fade_sc = None                  # 흐른 양이 없다 — 걷을 것도 없다
        elif syn_fail:
            # **UDP(QUIC) 연결 요청에 답이 없다**(2026-11-23 · 16번 동영상 서버 접속 불가 · 설계 §7-4). TCP 처럼 SYN 칸은
            # 없다(UDP 는 아래에서 비운다) — 단말이 연결 요청(Initial)을 1~3번 보내고 서버가 한 번도 답하지 않는다.
            # down 은 전부 0, RTT 를 잴 왕복이 없어 RTT 도 0 이다. 1분 안에 끝난다
            traffic = _udp_no_answer(traffic, rng)
            plain = tuple(0.0 for _ in plain)
            span = 1
            freeze, ho_stall_s = None, 0.0
            fade_sc = None
        elif tcp and tls_fail:
            # **보안 연결이 서지 않았다**(33번 ② · 2026-11-19) — TCP 는 섰고(악수 그대로 · `U-01` 성공)
            # 인증서 검증에 실패한 단말이 **곧바로 RST** 로 끊는다. 흐른 것은 TLS 악수 몇 패킷뿐이고
            # 1분 안에 끝난다. 평문 요청이 없으니 HTTP 기록도 없다
            const[_C["RstCount"]] = "1"
            const[_C["FinCount"]] = "0"
            const[_C["RstDirection"]] = "1"
            # 막 연 세션이라 TCP 악수가 **관측된다** — 실측 레코드의 절반(`SynCount` 0)은 프로브가
            # 악수를 못 본 장수 세션인데, 곧바로 끊기는 세션은 그럴 수 없다(에스터 11-19 · 54% 가 ACK 없음)
            self._observed_handshake(const)
            traffic = _tls_handshake_only(traffic, rng)
            plain = tuple(min(v, 2.0) if n.endswith("Count") else min(v, 2.0e4)
                          for n, v in zip(CUM_PLAIN, plain))
            span = 1
            freeze, ho_stall_s = None, 0.0
            fade_sc = None
        elif tcp and reset:
            # 도중에 끊겼다 — 정상 종료(FIN) 대신 RST. 끊은 쪽은 서버·망이다
            const[_C["RstCount"]] = "1"
            const[_C["FinCount"]] = "0"
            const[_C["RstDirection"]] = "2"
        elif reset:
            # **UDP 에는 RST 가 없다** — 끊김은 흐름이 일찍 멎는 것으로만
            # 보인다(QUIC 이 타임아웃으로 닫힌다). 수명을 1~2분으로 자른다
            span = min(span, rng.randint(1, 2))
            if freeze is not None and freeze[1] >= 1.0 - 1.0 / span:
                freeze = None
        if app is not None and app.protocol == "17":
            # **UDP 에는 TCP 핸드셰이크가 없다**(QUIC·게임·통화). 남기면
            # `U-01`(TCP 연결 성공률)이 UDP 세션을 시도로 센다 — graphio 는
            # `SYN_COUNT`·`ACK_TIME` 이 0 보다 클 때만 센다(`uplane_agg`)
            for f, v in (("SynCount", "0"), ("SynAckCount", "0"),
                         ("AckTime", "0.0"), ("SynFirstTime", ""),
                         ("SynAckFirstTime", ""), ("FinCount", "0"),
                         ("RstCount", "0"), ("UplinkWindowCloseCount", "0"),
                         ("DnlinkWindowCloseCount", "0"), ("RstDirection", "0")):
                const[_C[f]] = v

        # 핸드오버는 **수명 3분 이상**에서만 관측된다. 1~2분 세션에 끼우면
        # `H/O Interim` 이 `End` 자리를 차지해 "열리면 닫힌다"가 깨진다(§7.3).
        ho = -1
        if span >= 3 and (call.rel in HANDOVER_CAUSES
                          or rng.random() < self.shape.handover):
            ho = rng.randint(1, span - 2)

        m = 0
        # 연결이 안 섰으면 요청도 없다 — 보안 연결이 안 선 세션도 요청이 없다
        if not (syn_fail or (tcp and tls_fail)) and rng.random() < self.p_http:
            # 긴 세션이 더 많이 요청한다(§1.3). 평균은 `http_tx_mean` 이고
            # 그것이 `p_http` 와 짝이라 분당 HTTP 레코드 수가 설정을 재현한다.
            scale = span / max(1.0, self.shape.span_mean)
            m = max(1, min(self.shape.http_tx_max,
                           int(round(self.shape.http_tx_mean * scale
                                     * rng.uniform(0.4, 1.6)))))

        smp = gen.samplers.get("http")
        return Session(
            sid=sid, cell=call.cell, user=call.user, const=tuple(const),
            traffic=tuple(traffic), plain=plain, apn=call.apn,
            core=(call.cell.mme_id, call.cell.sgw_id, call.cell.pgw_id),
            base_t=t0,
            # IMSI 로 되찾는다 — `Call` 은 가입자 객체를 들고 오지 않는다
            # (메모리 이유, `Call` 머리말). 뮤테이터가 IMSI 를 바꿨으면
            # 못 찾고 `-1` 이 되는데, 그때는 고정 가입자처럼 돈다
            sub_i=(si := gen.sub_by_imsi.get(call.user[0], -1)),
            trip=(gen.subs[si].trip if si >= 0 else 0),
            t0=t0, t_end=t0 + (span - 1) * 60.0 + rng.random() * 55.0,
            span=span, i=0, outcome=call.outcome, ho_at=ho, http_left=m,
            domain=(host if host is not None
                    else smp.domain() if smp is not None else ""),
            freeze=freeze, ho_stall_s=ho_stall_s, ho_stall_cells=ho_stall_cells,
            # 열 때 3번 장애가 있었으면 `plan_mutate` 가 이미 몫을 굴렸다(`PLAN_ANY_START` — 시작 셀과 무관)
            ho_decided=self.ho_fault is not None and plan_mutate is not None, app=app, app_ip=app_ip,
            retries=retries, v4_retry=v4_retry, dn_stall=dn_stall,
            fade_sc=fade_sc, fade_i0=fade_i0,
            norm_traffic=tuple(norm_traffic) if fade_sc is not None else (),
            norm_plain=norm_plain if fade_sc is not None else (),
        )

    # -- 레코드 ----------------------------------------------------------

    def _slice(self, s: Session, flag: str, t: float,
               cell: Cell | None = None) -> list[str]:
        """세션의 한 분 transport 레코드 — **프로파일을 다시 뽑지 않는다.**

        같은 세션의 레코드는 앱·QCI·MSS·도메인이 같아야 하고(`TRANSPORT_CONST`),
        분마다 다시 뽑으면 그 값들이 흔들려 세션이라는 개념이 무너진다. 성능
        이유도 같다 — 분당 수만 레코드를 도는 자리라 범주형 샘플링을 레코드마다
        돌리면 그것만으로 틱이 눈에 띄게 느려진다(설계 §5.1).

        **이름이 아니라 인덱스로 쓴다.** `Rec.set` 은 호출마다 dict 조회를
        하는데, 여기서는 쓸 자리가 고정이므로 `__init__` 때 캐시한 인덱스
        튜플을 그대로 쓴다(같은 이유로 `pemdb1._BYTE_IDX` 가 캐시한다).
        """
        vals = self.gen.templates["transport"].copy()
        for i, v in zip(self._i_user, s.user):
            vals[i] = v
        for i, v in zip(self._i_const, s.const):
            vals[i] = v
        if cell is None:
            cell = s.cell
        (i_time, i_flag, i_sid, i_created, i_sgw, i_pgw, i_mme,
         i_enb, i_cell) = self._i_head
        vals[i_time] = f"{t:.6f}"
        vals[i_flag] = flag
        vals[i_sid] = s.sid
        vals[i_created] = f"{s.t0:.6f}"
        # 코어는 세션 것이다 — `s.core` 머리말
        vals[i_mme], vals[i_sgw], vals[i_pgw] = s.core
        vals[i_enb] = cell.enb_id
        vals[i_cell] = str(cell.cell_id)
        return vals

    def _emit(self, ts: datetime, slot: float, s: Session,
              out: dict, mutate) -> None:
        """세션의 이번 분 레코드를 낸다 — transport 1~2줄 + HTTP 0~m줄.

        **핸드오버 분만 transport 가 두 줄이다.** 셀이 바뀌는 순간 거기까지를
        한 줄로 닫고(이전 셀) 나머지를 새 셀로 잇는다. 세션은 끊지 않는다 —
        같은 `SessionID` 이고 `End` 는 여전히 한 번이다. 근거는 그 분기의 주석.
        """
        gen = self.gen
        rng = self.rng
        i = s.i
        s.i += 1
        cut = s.cut_t >= 0
        last = s.i >= s.span or cut

        # **이동 가입자는 전환을 추첨하지 않는다.** 그 사람이 지금 있는 셀이
        # 세션이 쓰던 셀과 다르면 **움직인 것이고, 그래서 전환이 일어난다.**
        # 추첨으로 두면 같은 사람이 한 분에는 A→B, 다음 분에는 B→A 반대쪽
        # 으로 가 궤적이 이어지지 않는다(`handover` 의 Route 머리말).
        # 끊기는 분에는 전환하지 않는다 — 죽은 장비의 세션이 다른 셀로 이어지면 안 된다
        here, mobile = (self._route_cell(s) if 0 < i < s.span and not cut
                        else (None, False))
        moved = here if (here is not None and here is not s.cell) else None
        # 이 분 끝에 이 세션이 있는 셀 — 옮겨 가면 새 셀이다(`minute_users`)
        self.minute_users.setdefault((moved or s.cell).cell_key, set()).add(s.user[0])

        if s.span == 1:
            flag = F_SINGLE
        elif i == 0:
            flag = F_START
        elif last and moved is None:
            flag = F_END
        elif moved is not None or (not mobile and i == s.ho_at):
            # **이동 중이면 `ho_at` 을 보지 않는다.** `ho_at` 은 해제 Cause 가
            # 핸드오버면 `Shape.handover` 와 무관하게 켜지는데, 그때 추첨으로
            # 상대를 고르면 **경로 밖 셀로 간다** — 실측으로 26,452건 중 4건이
            # 그렇게 궤적을 벗어났다. 움직이는 사람의 전환 근거는 경로 하나다.
            flag = F_HO
        else:
            flag = F_INTERIM

        t = s.t_end if last else min(slot + 59.0, s.t_end)
        prev = i / s.span
        now = 1.0 if last else (i + 1) / s.span
        if cut:
            # 끊긴 자리까지만 — 누적은 **끊긴 시각까지의 몫**만 오른다(분 안 비율). SGW 다운은
            # 분 시작에 끊으므로 그 분 레코드는 거의 0 이다 — 다운 뒤 데이터가 흐르지 않는다
            t = max(min(s.cut_t, s.t_end), max(s.t0, slot) + 0.1)
            frac = min(1.0, max(0.0, (t - max(s.t0, slot)) / 60.0))
            now = min(1.0, prev + frac / s.span)
        if s.fade_sc is not None:
            # 이 분의 망가짐 가중 — 이 분을 여는 셀(`s.cell`)로 낸다. 분 안에서 전환하면 아래 핸드오버 분기가
            # 전환 시각(`mid`)에서 구간을 쪼개 뒤 몫에 새 셀의 가중을 준다
            s.fade_seg.append((prev, now, self._fade_w(s, s.cell)))
        # **매 분 초기화한다.** 남겨 두면 다음 분의 HTTP 가 이미 떠난 셀로
        # 들어가고, 그것은 에러가 아니라 틀린 셀 귀속으로만 나타난다.
        s.ho_t = -1.0
        s.ho_kind = ""
        before = s.cell

        if flag != F_HO:
            self._put(out, mutate, s, flag, t, prev, now, slot, s.cell)
        else:
            # 핸드오버 — **분 경계가 아니라 사건 시각에 레코드를 끊는다.**
            #
            # XDR 은 "세션 안에서 특정 메시지까지"를 한 줄로 낸다. 그 끊는
            # 자리가 지금까지 셋이었다(시작 · 분 경계 · 종료). 핸드오버가
            # **넷째 끊는 자리**다 — 셀이 바뀌는 순간 거기까지를 한 줄로
            # 닫아야 그 양이 **어느 셀에서 흘렀는지**가 정해진다.
            #
            # 분 경계로 미루면 전환 전후의 트래픽이 한 줄에 섞이고, 그 줄은
            # 셀이 하나뿐이므로 **한쪽 셀의 양이 다른 셀로 넘어간다.** 이동이
            # 잦은 구간에서 그 오차가 체계적으로 쌓인다.
            #
            # 세션은 **끊지 않는다.** 두 줄 다 같은 `SessionID` 이고 뒤 줄이
            # 이어받는다(불변규칙 6). `End` 는 여전히 한 번뿐이다.
            # **이웃이 없으면 핸드오버가 아니다.** 그걸 무시하고 같은 셀로
            # `flag=4` 를 내면 집계가 **일어나지 않은 전환**을 센다 — Q-08 이
            # 부푼다(옛 구현 실측: 4,754건 중 509건 = 10.7%).
            # 경로가 말한 셀이 있으면 그것이 상대다. 종류는 **셀 마스터가
            # 정한다**(`kind_of`) — 같은 쌍의 전환이 호마다 다른 종류로
            # 나오면 셀 쌍 표가 "이 쌍은 이런 전환"이라고 말할 수 없다
            got = ((moved, kind_of(before, moved)) if moved is not None
                   else self._neighbour(before))
            # **정지한 셀로는 넘어가지 않는다**(`j-sc-27`). 추첨 상대가 죽은
            # 셀이면 그 셀이 넘겨줄 이웃으로 바꾸고, 그게 원래 셀이면 전환을
            # 취소한다 — 두면 정지 셀에 U-Plane 이 남는다
            if got is not None and self.relocate is not None:
                dst = self.relocate(got[0])
                if dst is not None:
                    got = None if dst is before else (dst, kind_of(before, dst))
            if got is None:
                self._put(out, mutate, s, F_INTERIM, t, prev, now,
                          slot, before)
                return
            # **다운 장비로는 넘어가지 않는다**(2026-11-04) — 다운 eNB 의 셀, 또는 S1 전환이
            # 고를 SGW·PGW 가 다운이면 전환을 취소한다. X2 는 코어가 그대로라 상대 셀의
            # SGW 를 보지 않는다
            if self.down is not None:
                from .scenarios import down_of
                c2 = got[0]
                enb_dead = str(c2.enb_id) in self.down["ENB"]
                core_dead = (got[1] in (HO_S1, HO_S1_MME) and down_of(
                    self.down, core=(c2.mme_id, c2.sgw_id, c2.pgw_id)) is not None)
                if enb_dead or core_dead:
                    self._put(out, mutate, s, F_INTERIM, t, prev, now,
                              slot, before)
                    return
            after, s.ho_kind = got

            t_ho = max(s.t0 + 0.1,
                       min(slot + rng.uniform(5.0, 54.0), t))
            if s.ho_at_t > 0:
                t_ho = max(s.t0 + 0.1, min(max(s.ho_at_t, slot + 0.1), t))
                s.ho_at_t = -1.0
            mid = prev + (now - prev) * ((t_ho - max(s.t0, slot))
                                         / max(1e-6, t - max(s.t0, slot)))
            mid = min(max(mid, prev), now)

            # 코어는 **종류가 정한다.** 새 셀의 마스터 값을 무조건 쓰면 X2
            # 에서도 MME·SGW 가 바뀐다 — 그렇게 두었을 때 전환 4,773건 중
            # 1,634건이 MME 를 갈았다(틀린 쪽. X2 는 코어 재배치가 없다).
            core = s.core
            if s.ho_kind == HO_S1:
                core = (s.core[0], after.sgw_id, after.pgw_id)
            elif s.ho_kind == HO_S1_MME:
                core = (after.mme_id, after.sgw_id, after.pgw_id)
            # **U-Plane 레코드는 SGW 가 만든다**(사용자 확정 2026-11-02).
            # 레코드를 다시 여는 계기는 전환 종류가 아니라 **SGW_ID 가 실제로
            # 바뀐 것**이다. S1 이어도 SGW 가 같으면 이어지고, MME 만 바뀐
            # 경우도 이어진다 — U-Plane 은 MME 를 보지 않는다
            sgw_change = core[1] != s.core[1]

            # ① 전환 **이전** 셀. 스펙 §4.2 가 그렇게 정했다 — 끊긴 자리는
            #    떠난 셀이고, 새 셀에 적으면 원인이 한 칸 뒤로 밀린다.
            #    **코어는 옛 것을 싣는다** — 여기서 갈면 두 줄이 같은 값을
            #    갖고, 재배치가 일어났는지 알 수 없어진다.
            #
            #    같은 SGW 면 **`4 H/O Interim`** 이다(복원 · 현업 확인
            #    2026-11-02). SGW 가 바뀌면 옛 SGW 는 그 세션을 놓친 것이라
            #    자기 레코드를 **`2 End`** 로 닫는다 — `4` 는 나오지 않는다.
            #    세션 끝의 사건(FIN·RST)은 이 줄에 없다. 정체 증거(창 닫힘)는
            #    그 구간에 정체가 있었을 때만 남긴다(`_split_const`)
            if sgw_change:
                self._put(out, mutate, s, F_END, t_ho, prev, mid, slot, before,
                          over=self._old_end_over(s, mid))
            else:
                self._put(out, mutate, s, F_HO, t_ho, prev, mid, slot, before)

            # **전환 직후 정체**(`j-sc-15` · 확정대장 §7.0 "H/O 직후 3–8초").
            # 앞 줄을 낸 **뒤에** 정한다 — 구간 시작(`mid`) 이전의 배분은
            # 선형과 같으므로 이미 낸 줄과 어긋나지 않는다. 길이는 초를 이
            # 분 남은 시간의 비율로 옮긴 것이다. 같은 SGW·SGW 변경 두 경로
            # 모두에서 걸린다
            #
            # **마지막 분이면 걸지 않는다** — 밀린 양을 받을 뒤 구간이 없어
            # `Total` 이 모자란 채 끝난다(`b < 1` 이 `_freeze_frac` 의 전제)
            #
            # **장애 셀이 낀 전환에만 건다**(2026-11-24 · 3번 야마노테선 5G 불안정). 장애는 그 구간 셀의 전환 처리에
            # 있다 — 구간 밖끼리의 전환에는 정체가 없고, 요청(`ho_stall_s`)은 남겨 두었다가 구간 셀이 낀 전환에 쓴다.
            # **떠나는 쪽도 낀다**(같은 날 F-604) — 전환은 떠나는 셀이 명령을 내리고 밀린 down 을 넘겨야 끝난다. 들어올
            # 때만 걸자 구간 셀을 떠나는 전환(graphio EV-04g 분모의 41%)이 늘 멀쩡해 전환 가입자 정체율이 F-600 17.8%
            # → 7.1% 로 묽어졌다(EV-04g 는 전환을 떠난 셀에 귀속한다).
            # 창 닫힘은 **구간 셀로 들어갈 때만** 단다 — 정체가 난 **뒤** 레코드부터이고 앞 줄(떠난 셀)은 위에서 이미 0 으로
            # 냈다. 떠나며 멈춘 세션은 밖 셀에서 레코드가 끝나 그 셀 U-07 을 올린다(장애가 없는 셀). down 공백 자체는
            # 새 SGW 레코드의 첫 down 시각(`base_t_dn`)으로 남는다. UDP 는 창이 없다
            stall_end = None
            hf = self.ho_fault
            hf_in = hf is not None and (before.cell_key in hf[0] or after.cell_key in hf[0])
            # **장애 전에 연 세션** — 장애 중 구간 셀을 처음 만나는 전환에서 열 때와 같은 몫으로 정한다.
            # **전환마다**(`HO_STALL_PER_HANDOVER` · 12-15) — 첫 구간 전환 뒤의 구간 전환도 같은 몫으로 다시 정한다
            if hf_in and (not s.ho_decided or (HO_STALL_PER_HANDOVER["on"] and s.ho_seen)):
                s.ho_decided = True
                if s.ho_stall_s <= 0 and s.outcome != OUT_STALL and rng.random() < hf[1]:
                    s.ho_stall_s = rng.uniform(3.0, 8.0)
                    s.ho_stall_cells = hf[0]
            if hf_in:
                s.ho_seen = True
            in_c = s.ho_stall_cells is None or after.cell_key in s.ho_stall_cells
            # 앞 정체가 **이 전환 전에 끝났으면** 다시 멈출 수 있다(`HO_STALL_PER_HANDOVER` · 12-15) — 끄면 세션당 한 번
            refreeze = (HO_STALL_PER_HANDOVER["on"] and s.freeze is not None and s.freeze[1] <= mid
                        and s.outcome != OUT_STALL and not s.dn_stall)
            # **마지막 분도 정체가 그 분 안에서 끝나면 건다**(같은 스위치) — 밀린 양을 받을 뒤 구간(`b < 1`)이 남는다. 옛 동작은
            # 마지막 분을 통째로 뺐고, 세션 평균이 3분이라 구간 전환의 약 절반이 몫과 무관하게 멀쩡했다(합성 시험 몫 1.0 에서 50%)
            left = max(1e-6, t - t_ho)
            last_ok = now < 1.0 or (HO_STALL_PER_HANDOVER["on"] and 0 < s.ho_stall_s < left)
            if (s.ho_stall_s > 0 and (s.freeze is None or refreeze) and last_ok
                    and (in_c or before.cell_key in s.ho_stall_cells)):
                if s.freeze is not None:
                    s.freeze_done = (*s.freeze_done, s.freeze)
                s.freeze = (mid, mid + (now - mid) * min(1.0, s.ho_stall_s / left))
                stall_end = t_ho + min(s.ho_stall_s, left)
                s.ho_stall_s = 0.0
                if in_c and (s.app is None or s.app.protocol != "17"):
                    const = list(s.const)
                    const[_C["DnlinkWindowCloseCount"]] = str(rng.randint(1, 4))
                    s.const = tuple(const)

            # ② 새 셀로 이어진다.
            s.core = core
            if sgw_change:
                # **새 SGW 는 이 세션을 처음 본다.** 누적이 0 부터 다시
                # 시작하고(`Session.base`) `FirstTime` 은 그 SGW 에서 방향별
                # 첫 패킷 시각이다. 정체가 걸렸으면 down 첫 패킷은 정체가
                # 끝난 뒤다 — up 은 전환 시각 그대로다(`STALL_FROZEN` 은 down
                # 만). 같은 SGW 전환은 `FirstTime` 을 건드리지 않는다
                s.base, s.base_t = mid, t_ho
                s.base_t_dn = stall_end if stall_end is not None else t_ho
                # 새 레코드는 TCP 악수를 보지 못했다(`_new_record_const`)
                s.const = self._new_record_const(s, mid)
                if stall_end is not None and not in_c:
                    # **떠나며 멈춘 정체는 창 닫힘을 새 레코드로 들고 가지 않는다**(F-604 다음 · 에스터 시험 6.2%).
                    # `_new_record_const` 는 구간에 정체(`freeze`)가 있으면 세션 상수의 창 닫힘을 남기는데, 코리도에서
                    # 연 세션(`ho_stall_here`)은 상수에 이미 창 닫힘이 있어 밖 셀 레코드에 실렸다. 이 수정 전에는
                    # 떠나는 전환에 정체가 없어 여기서 0 이 됐다 — 그 동작으로 되돌린다
                    const = list(s.const)
                    for f in self.WINDOW_CLOSE:
                        const[_C[f]] = "0"
                    s.const = tuple(const)
                flag2 = F_SINGLE if last else F_START
            else:
                flag2 = F_END if last else F_INTERIM
            s.cell = after
            # **전환 뒤 몫은 새 셀의 가중이다**(2026-11-23 · 22번 F-536). 위에서 붙인 이 분 구간은 옛 셀 가중이라,
            # 대상 셀을 떠난 세션이 그 분 남은 몫의 망가짐을 이웃 셀로 들고 갔다 — 정답 밖 115셀이 셀마다 1~2분씩
            # 손실을 냈다. 앞 줄(`prev`~`mid`)은 이미 냈고 `_fade_g` 가 `mid` 까지만 읽어 쪼개도 어긋나지 않는다
            if s.fade_sc is not None and s.fade_seg and s.fade_seg[-1][:2] == (prev, now):
                w_old = s.fade_seg[-1][2]
                w_new = self._fade_w(s, after)
                if w_new != w_old and prev < mid < now:
                    s.fade_seg[-1:] = [(prev, mid, w_old), (mid, now, w_new)]
            self._put(out, mutate, s, flag2, t, mid, now, t_ho, s.cell)
            s.ho_t = t_ho

        # HTTP — 남은 트랜잭션을 남은 분에 나눠 흘린다
        if s.http_left:
            left_min = s.span - i
            n = s.http_left if left_min <= 1 else min(
                s.http_left,
                1 + int(rng.random() * (2.0 * s.http_left / left_min)))
            s.http_left -= n
            for _ in range(n):
                # TCP 가 선 **뒤**에 요청한다 — 순서가 뒤집히면 call flow 가
                # 아니다. 분 안에서는 무작위로 흩뿌린다.
                th = max(s.t0 + 0.25, min(slot + rng.random() * 59.0, t))
                # 핸드오버가 있던 분이면 **그 시각 전의 요청은 떠난 셀**이다.
                # `s.cell` 하나로 다 적으면 전환 전 트래픽이 새 셀로 넘어간다.
                hc = before if (s.ho_t > 0 and th < s.ho_t) else s.cell
                h = gen.uplane_rec("http", ts, 1.0, hc, th, s.user,
                                   s.apn, F_SINGLE, s.sid, domain=s.domain,
                                   core=s.core)
                if s.app is not None:
                    a = s.app
                    for f, v in (("App_ID", a.idx), ("App_Group_Code", a.group),
                                 ("App_IPv4", s.app_ip), ("App_Port", a.port_out)):
                        h.set(f, v)
                h.set("IP_Version", s.const[_C["IP_Version"]])
                if s.outcome == OUT_ABORT:
                    # U 에 의한 종료 — 요청은 갔는데 응답이 없다(§3).
                    # `U-26`(HTTP 무응답률)이 이것을 집는다. `U-23` 의 분모는
                    # 무응답을 빼므로 성공률은 흔들리지 않는다(kpi.py U-23).
                    h.set("ResponseTime", "0.0")
                    h.set("StatusCode", "0")
                if mutate is not None:
                    mutate("http", h, hc)
                out["http"].append(h.values)

    #: SGW 가 바뀌어 **새 레코드가 보지 못한** TCP 악수 필드 → 빈 값.
    #: 표기는 UDP 경로(`_plan`)와 같다 — graphio 는 `SYN_COUNT`·`ACK_TIME`
    #: 이 0 보다 클 때만 센다(`uplane_agg._u_pos`). **모든 행**을 비운다 —
    #: 새 레코드의 `End` 가 악수를 가지면 `U-01` 시도가 두 번 세어진다
    NEW_RECORD_BLANK = (("SynCount", "0"), ("SynAckCount", "0"),
                        ("AckTime", "0.0"), ("SynMssSize", "0"),
                        ("SynAckMssSize", "0"), ("SynFirstTime", ""),
                        ("SynAckFirstTime", ""))
    #: 정체 증거 카운터 — 그 구간에 정체가 있던 레코드만 갖는다
    WINDOW_CLOSE = ("UplinkWindowCloseCount", "DnlinkWindowCloseCount")

    def _stalled(self, s: Session, a: float, b: float) -> bool:
        """누적 비율 `[a, b)` 구간에 정체가 있었나 — 창 닫힘 카운터의 귀속."""
        if s.outcome == OUT_STALL or s.dn_stall:
            return True                     # 세션 전체가 막혔다
        fz = s.freeze
        return fz is not None and any(z[0] < b and z[1] > a for z in (*s.freeze_done, fz))

    def _old_end_over(self, s: Session, mid: float) -> dict[int, str]:
        """SGW 가 바뀌어 닫히는 옛 레코드 `End` 에만 덮는 값.

        **FIN·RST 를 달지 않는다**(조이 J-3) — 세션 끝의 사건이고 세션은
        새 SGW 에서 계속된다. 달면 `U-04`(RST 종료율) 분자가 전환 수만큼
        늘어 없던 장애가 생긴다. 창 닫힘은 이 레코드 구간에 정체가 있었을
        때만 남긴다.
        """
        idx = self.gen.index["transport"]
        over = {idx["FinCount"]: "0", idx["RstCount"]: "0", idx["RstDirection"]: "0"}
        if not self._stalled(s, s.base, mid):
            for f in self.WINDOW_CLOSE:
                over[idx[f]] = "0"
        return over

    def _new_record_const(self, s: Session, mid: float) -> tuple:
        """새 SGW 레코드의 세션 상수 — 악수 필드를 비우고 창 닫힘을 가른다."""
        const = list(s.const)
        pos = {f: i for i, f in enumerate(TRANSPORT_CONST)}
        for f, v in self.NEW_RECORD_BLANK:
            const[pos[f]] = v
        if not self._stalled(s, mid, 1.0):
            for f in self.WINDOW_CLOSE:
                const[pos[f]] = "0"
        return tuple(const)

    def _put(self, out: dict, mutate, s: Session, flag: str, t: float,
             f_prev: float, f_now: float, d_start: float, cell: Cell,
             over: dict[int, str] | None = None) -> None:
        """transport 한 줄을 낸다 — 누적 비율 `f_prev`→`f_now` 구간.

        **`_emit` 에서 떼어낸 이유는 핸드오버 분에 두 번 불러야 하기
        때문이다.** 전에는 "한 분 = 한 줄"이라 이 계산이 `_emit` 안에 있었다.

        `f_prev`·`f_now` 는 세션 누적의 비율이다. 분 경계에서는
        `i/span`→`(i+1)/span` 이고, 핸드오버로 쪼갠 분에서는 그 사이의
        `mid` 가 들어온다. **두 줄의 Delta 합이 쪼개기 전의 한 줄과 같다.**

        `Total` 은 **`s.base` 부터** 센다. XDR 은 SGW·MME 단위로 생성되므로
        장비가 재배치되면 그 장비는 이 세션을 처음 보고, 누적이 0 부터 다시
        시작한다(`Session.base`). 그래서 **장비가 바뀐 세션의 종료 레코드
        `Total` 은 세션 전체가 아니다** — 재배치 뒤 구간만이다. 집계가 그
        조각을 이어 붙이는 것은 통계 쪽 일이다(사람 결정 2026-10-27).

        `d_start` 는 이 줄이 덮는 구간의 시작이다(분 시작 또는 전환 시각).
        **`FirstTime` 에는 쓰지 않는다** — `Traffic_*_FirstTime` 은 그 SGW
        레코드에서 그 방향의 첫 패킷 시각이고 레코드 안에서 행마다 같다
        (사용자 확정 2026-11-02). Total·Delta 가 같은 값이다.

        `over` 는 이 줄에만 덮는 필드(인덱스 → 값)다 — SGW 가 바뀌어 닫히는
        옛 레코드의 `End` 가 쓴다(`_old_end_over`).
        """
        vals = self._slice(s, flag, t, cell)
        # **누적은 `base` 부터다** — 현재 장비가 보기 시작한 지점. Delta 는
        # 구간 증분이라 `base` 와 무관하다(앞뒤 차이로 구한다)
        if s.fade_sc is not None:
            self._put_faded(vals, s, f_prev, f_now)
        else:
            self._put_linear(vals, s, f_prev, f_now)
        self._put_tail(out, mutate, s, vals, t, cell, over)

    def _put_linear(self, vals: list[str], s: Session, f_prev: float, f_now: float) -> None:
        """열 때 정한 총량을 누적 비율대로 — 옛 동작."""
        b = s.base
        fz = s.freeze
        for n, (i_tot, i_del), v in zip(TRAFFIC_PAIRS, self._i_traffic, s.traffic):
            # **둘을 같은 절단 급수의 차이로 구한다.** `int(v*(f-b))` 와
            # `int(v*f) - int(v*b)` 는 최대 1 씩 어긋나고, 그 오차가 레코드
            # 수만큼 쌓여 `Σ Delta == Total` 이 깨진다(실측 0.96%).
            if fz is not None and n in STALL_FROZEN:
                fp, fn_, fb = (_freeze_frac_all(x, fz, s.freeze_done)
                               for x in (f_prev, f_now, b))
            else:
                fp, fn_, fb = f_prev, f_now, b
            cum = int(v * fn_)
            vals[i_tot] = str(cum - int(v * fb))
            vals[i_del] = str(cum - int(v * fp))
        for j, v in zip(self._i_plain, s.plain):
            vals[j] = str(int(v * f_now) - int(v * b))

    def _fade_w(self, s: Session, cell) -> float:
        """이 분 ``cell`` 에서의 망가짐 가중(0~1) — 그 장애의 이 분 강도 / 열 때 강도. 장애 창 밖이면 0 이라 평소 양이
        흐른다. **대상 셀 밖이면 0 이다**(2026-11-23 · `scenarios.FADE_CELL_BOUND`) — 대상 셀이 없는 장애(전국)는 셀로
        거르지 않는다. 분 번호를 모르면(`fade_minute` 없음) 1 이다(옛 동작)."""
        if self.fade_minute is None:
            return 1.0
        fsc = s.fade_sc
        w = fsc.intensity_for("transport", self.fade_minute) / s.fade_i0
        if (fsc.kind in FADE_CELL_BOUND and fsc.target.cell_keys
                and cell.cell_key not in fsc.active_cells_cache):
            w = 0.0
        return min(1.0, max(0.0, w))

    @staticmethod
    def _fade_g(s: Session, x: float) -> float:
        """누적 비율 ``x`` 까지의 망가짐 몫 — `Σ 가중 × 구간 길이`. 아직 안 낸 구간은 마지막 가중이다."""
        g = 0.0
        last_w = 1.0
        for lo, hi, w in s.fade_seg:
            if x <= lo:
                return g
            g += w * (min(x, hi) - lo)
            last_w = w
            if x <= hi:
                return g
        hi_all = s.fade_seg[-1][1] if s.fade_seg else 0.0
        return g + last_w * max(0.0, x - hi_all)

    def _put_faded(self, vals: list[str], s: Session, f_prev: float, f_now: float) -> None:
        """평소 총량과 망가진 총량 사이를 **분 강도로** 잇는다(`Session.fade_sc` · 2026-11-19).

        누적 `C(f) = 평소×f + (망가짐−평소)×g(f)` · `g` 의 기울기는 그 분 가중(0~1)이라 `C` 의 기울기는
        두 총량의 기울기 사이 — 둘 다 0 이상이므로 **누적이 줄지 않는다**(V3 규칙 U-1·U-3). 같은 절단
        급수의 차이로 Total·Delta 를 내는 것은 `_put_linear` 와 같다(`Σ Delta == Total`). 정체 구간
        (`freeze`)이 겹친 세션의 정체 필드는 옛 방식이다 — 정체가 비우는 비율 좌표와 섞지 않는다.
        """
        b = s.base
        fz = s.freeze
        gp, gn, gb = (self._fade_g(s, x) for x in (f_prev, f_now, b))
        for n, (i_tot, i_del), v, nv in zip(TRAFFIC_PAIRS, self._i_traffic, s.traffic,
                                            s.norm_traffic):
            if fz is not None and n in STALL_FROZEN:
                fp, fn_, fb = (_freeze_frac_all(x, fz, s.freeze_done) for x in (f_prev, f_now, b))
                cum, c_b, c_p = int(v * fn_), int(v * fb), int(v * fp)
            else:
                d = v - nv
                cum = int(nv * f_now + d * gn)
                c_b = int(nv * b + d * gb)
                c_p = int(nv * f_prev + d * gp)
            vals[i_tot] = str(cum - c_b)
            vals[i_del] = str(cum - c_p)
        for j, v, nv in zip(self._i_plain, s.plain, s.norm_plain):
            d = v - nv
            vals[j] = str(int(nv * f_now + d * gn) - int(nv * b + d * gb))

    def _put_tail(self, out: dict, mutate, s: Session, vals: list[str], t: float,
                  cell: Cell, over: dict[int, str] | None) -> None:
        # 첫·마지막 패킷 시각. 첫 시각은 **방향별 레코드 시작**이다 —
        # Total·Delta 가 같다. `_i_times` 는 (Total,Up)(Total,Dn)(Delta,Up)
        # (Delta,Dn) 순이다(`__init__` 의 생성식)
        t_up = f"{max(s.t0, s.base_t):.6f}"
        t_dn = f"{max(s.t0, s.base_t, s.base_t_dn):.6f}"
        t_now = f"{t:.6f}"
        for k, (i_first, i_last) in enumerate(self._i_times):
            vals[i_first] = t_dn if k % 2 else t_up
            vals[i_last] = t_now
        if over:
            for j, v in over.items():
                vals[j] = v
        if mutate is not None:
            mutate("transport",
                   Rec(vals, self.gen.index["transport"], "transport"), cell)
        out["transport"].append(vals)

    def _route_cell(self, s: Session) -> tuple[Cell | None, bool]:
        """`(따를 셀, 이동 가입자인가)`.

        둘을 함께 돌려주는 이유: "따를 셀이 없다"에 **두 가지 뜻**이 있다.

        | 셀 | 이동 | 뜻 | 전환 |
        | --- | --- | --- | --- |
        | 있음 | True | 경로 위에 있다 | 그 셀로 |
        | None | False | 고정 가입자이거나 IMSI 미해결 | 추첨 허용 |
        | None | **True** | **지난 회차의 세션** | **금지** |

        셋째를 둘째와 같이 다루면 그 세션이 추첨 전환을 하고, 상대가 하필
        경로 위의 먼 칸이면 **인접하지 않은 셀로 순간이동한 레코드**가 남는다
        (실측 4만 전이 중 1건이 그렇게 새어 나갔다). 그 세션은 마지막 셀에
        머문 채 끝나야 한다 — 소유자는 이미 다음 통행을 시작했다.
        """
        # **정지한 셀에 있던 세션은 이웃 셀로 넘어간다**(`j-sc-27`). 경로보다
        # 앞선다 — 셀이 죽으면 이동 중이든 아니든 그 셀에 머물 수 없다.
        # 이동 가입자 표시(`False`)는 경로 판정과 무관하게 "추첨 허용" 쪽이다
        if self.relocate is not None:
            dst = self.relocate(s.cell)
            if dst is not None:
                return dst, False
        if s.sub_i < 0:
            return None, False
        sub = self.gen.subs[s.sub_i]
        if sub.route < 0:
            # **그냥 이동**(`seat_walkers`)이면 그 사람이 지금 있는 셀을
            # 따른다. 이동은 늘 이웃 eNB 로 한 칸이라 순간이동이 없다 —
            # 회차(`trip`)를 볼 필요가 없다
            here = sub.walk_cell
            if here is None:
                return None, False
            if self.relocate is not None:
                here = self.relocate(here) or here
            return here, True
        if sub.trip != s.trip:
            return None, True
        here = self.gen.cell_of(sub)
        if here is not None and self.relocate is not None:
            # 경로의 다음 칸이 정지 셀이면 그 이웃에 붙는다
            here = self.relocate(here) or here
        return here, True

    def _neighbour(self, cell: Cell) -> tuple[Cell, str] | None:
        """전환 상대와 종류. **없으면 `None` — 호출부가 전환을 취소한다.**

        전에는 상대가 없으면 **같은 셀을 돌려줬다.** 그러면 셀이 그대로인
        `flag=4` 레코드가 생기고(실측 10.7%) 집계가 그것을 일어나지 않은
        전환으로 센다 — Q-08 이 부푼다. 그래서 "없음"을 값으로 말한다.

        종류에 따라 `Cell` 이 들고 있는 `mme_id`·`sgw_id`·`pgw_id`·`tac` 가
        함께 바뀌고, `_slice` 가 그것을 레코드에 싣는다. **장비 ID 변경이
        따로 구현되는 것이 아니라 셀을 바꾸면 따라온다.**

        ## 노선을 타지 않는 가입자는 **섹터 전환만** 한다

        `INTRA_ENB` 로 제한한다 — 같은 사이트의 다른 섹터다. 그래서 eNB·TAC·
        MME·SGW 가 **바뀌지 않는다**(셀 마스터 실측: 같은 eNB 안 장비 갈림 0 ·
        TAC 갈림 0 · §1.6).

        왜: 그 사람은 움직이고 있지 않다. 집·사무실에서 통신하는 중이고,
        전환이 난다면 섹터 경계에 걸쳐 있기 때문이다. 거기에 eNB 간 전환을
        주면 **장비가 옮겨 가고 TAU 까지 따라붙는다** — 이동하지 않는 사람에게
        그건 사실이 아니고, 그 TAU 가 TAU 성공률의 분모를 채워 "이동이 많은
        망"으로 보이게 한다(2026-10-27 사람 결정).

        eNB 간 전환과 코어 재배치는 **경로를 타는 가입자**의 것이다
        (`_route_cell` 쪽 갈래). 노선을 타지 않는 사람의 장거리 이동이
        필요해지면 그때 별 기능으로 둔다 — 지금 섞으면 둘을 가를 수 없다.
        """
        return self.ho_topo.pick(cell, self.rng, only=(HO_INTRA,))
