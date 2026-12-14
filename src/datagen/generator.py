"""1분 XDR 파일 생성기.

파일 규약은 §2.3.1을 따른다 — 계열별 1분 파일, ``.tmp`` 로 쓰고 rename, 그리고
``.done`` 마커. 부록 A-24가 "부분 파일 읽기를 막는 필수 합의 사항"으로 남겨둔
항목을 시뮬레이터 쪽에서 확정해 두는 셈이다. 집계기가 쓰는 중인 파일을 읽으면
그 분의 KPI가 과소 집계되고, 이는 **없는 장애를 만들어낸다.**

레코드는 프로파일(실 샘플 분포) × 셀 마스터 × 시나리오 변형의 합성이다.
구성비(call_type·APN·Cause·기종·도메인)는 실데이터에서, 품질 수준(소통률·절단률)은
정상 구간의 관측값에서 가져오고, 장애는 시나리오가 레코드를 변형해 만든다.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .fields import SERIES_FIELDS
from .cells import Cell, encrypt_id
from .plmn import Plmn
from .profile import Sampler, SeriesProfile
from .identity import synth_imei, synth_imsi, synth_mdn
from .scenarios import Rec, MUTATORS, Scenario, host_site
from .apps import AppBook

SEP = "\x1e"

SERIES_FILE_PREFIX = {
    "lte_call": "LTE-CALL-KPI",
    "transport": "TRANSPORT",
    "http": "HTTP",
    "dns": "DNS",
}
SERIES_DIR = {"lte_call": "lte-call", "transport": "transport", "http": "http", "dns": "dns"}

#: 평시 1회 RTT 상한(µs) — 1000ms (사용자 결정 2026-11-03). `*RTTTime` 의
#: 규격 단위가 µs 이고 graphio 는 /1000 해 ms 로 읽는다. 장애의 혼잡 RTT
#: (`FAULT.congestion_rtt`)는 이 상한을 받지 않는다 — `Generator._normal_rtt`
NORMAL_RTT_MAX_US = 1_000_000

#: 시간대별 트래픽 곡선 (0~23시 상대 배율).
#:
#: **04시가 최저, 19시가 최고다** (2026-10-14 사용자 지정). 07~24 가 높고
#: 01~06 이 낮으며, 사이를 계단 없이 오르내린다 — 시간이 바뀌는 자리에서 값이
#: 점프하면 1분 집계 그래프에 수직선이 생기고, 그것이 장애처럼 보인다.
#:
#: **진폭이 2배(0.50~1.00)인 이유.** 이 곡선을 두 곳에 쓴다 —
#: 레코드 **개수**(`_volume`)와 레코드당 **트래픽 크기**(`_traffic_scale`).
#: 총 트래픽은 둘의 곱이므로 `0.50² = 0.25` ~ `1.00² = 1.00`, 즉 **4배**가
#: 된다. 사용자가 지정한 "많고 적은 차이 약 4배"가 총 트래픽 기준이다.
#:
#: 야간 저트래픽 셀에서 최소 표본 규칙(§4.8.4)이 실제로 필요한지 확인할 수
#: 있어야 한다는 원래 목적도 그대로다 — 04시 셀당 표본이 1분 창에서 모자라
#: `ESCALATION_WINDOWS` 확대를 밟는다.
#:
#: **정본은 설정 `pemdb1.clock.curve` 다** (2026-11-04). 여기 값은 설정 없이 생성기를
#: 만드는 자리(테스트·`callflow`)의 기본값이고, 데몬·gen-ui 는 기동 때 `set_curve` 로
#: 덮는다. 둘을 같게 둔다 — 아침 출근 봉우리(08~09시 > 10~11시)는 11-04 사용자 지적이다.
DIURNAL = [
    # 0     1     2     3     4     5     6     7     8     9    10    11
    0.62, 0.56, 0.52, 0.51, 0.50, 0.54, 0.64, 0.80, 0.94, 0.95, 0.90, 0.89,
    #12    13    14    15    16    17    18    19    20    21    22    23
    0.90, 0.88, 0.88, 0.90, 0.93, 0.96, 0.99, 1.00, 0.98, 0.92, 0.82, 0.71,
]


def set_curve(values) -> None:
    """설정의 시간대 곡선으로 `DIURNAL` 을 **제자리에서** 바꾼다 — `diurnal_factor` 를
    import 해 간 자리(gen-ui 포함)가 같은 리스트를 보게 하려는 것이다.

    24칸 · 0 초과 1 이하 · 최댓값 1.0 이어야 한다. 최댓값이 1 이 아니면 "피크 = 설정
    생성량"이라는 기준점(`volume_pct`)이 조용히 어긋난다. 비면 기본값을 그대로 둔다.
    """
    if not values:
        return
    v = [float(x) for x in values]
    if len(v) != 24 or not all(0 < x <= 1 for x in v) or max(v) != 1.0:
        raise RuntimeError(f"pemdb1.clock.curve 는 0~23시 24칸, 0<값≤1, 최댓값 1.0 이어야 한다: {values}")
    DIURNAL[:] = v

#: 계열별 **진폭 축소**. `1.0` 이면 곡선 그대로, `0.0` 이면 평탄하다.
#: 적용식은 `1 - w·(1 - DIURNAL[h])` — 기준점이 1.0 이므로 피크는 그대로
#: 두고 저점만 끌어올린다.
#:
#: **`lte_call` 은 0.25 다.** C-Plane xDR 은 호 하나하나의 시그널링 기록이고
#: 사용량(바이트)과 직접 묶이지 않는다 — 데이터를 많이 쓰는 시간대라고 호
#: 수가 그만큼 늘지는 않는다(사용자 판단: "시그널 데이터는 호 자체만 판단").
#: 04시↔19시 **1.14배**가 된다. 0 으로 두지 않는 것은 완전히 평탄한 호 수가
#: 더 비현실적이기 때문이고, 크게 두지 않는 것은 **셀 축 최소 표본**이 야간에
#: 무너지면 탐지가 통째로 서지 않기 때문이다(불변규칙 5).
#:
#: **U-Plane 세 항목의 뜻이 바뀌었다** (2026-10-14, 세션 모델). 더는 계열별
#: 레코드 **개수**에 걸리지 않는다 — U-Plane 레코드 수는 이제 성공 호에서
#: 파생되므로(`session.SessionEngine`) 개수 쪽 곡선은 `lte_call` 과
#: `uplane_sessions` 가 함께 만든다. 이 셋이 남아서 하는 일은 **세션당 바이트**
#: 뿐이다(`_traffic_scale`). 지우지 않은 것은 "U-Plane 트래픽 크기 곡선"이라는
#: 역할이 그대로 있고, 계열별로 다르게 두고 싶을 자리이기 때문이다.
#:
#: `uplane_sessions` 가 **호당 세션 수**에 걸리는 새 항목이다. 0.857 이면
#: 04시 배율이 `1 - 0.857×0.5 = 0.571` = 1/1.75 이고, 총 트래픽이
#:
#:     호 1/1.14  ×  호당 세션 1/1.75  ×  세션 바이트 1/2  =  총 1/4
#:
#: 가 되어 사용자가 지정한 4배를 유지한다(설계 §4). 곡선을 세 자리에 나눠
#: 거는 이유는 하나에 몰면 그 축만 비현실적으로 출렁이기 때문이다 — 실제로는
#: 피크에 "쓰는 사람이 늘고, 더 자주 쓰고, 한 번에 더 많이 쓴다".
DIURNAL_WEIGHT: dict[str, float] = {
    "lte_call": 0.25,
    "uplane_sessions": 0.857,
    "transport": 1.0,
    "dns": 1.0,
    "http": 1.0,
}


#: **깊은 새벽**(2026-12-11 사용자 「기본 16만 콜이면 6~18만 정도로 차이가 많이 나야 해 · 새벽에는 TRANSPORT · HTTP · DNS 같은
#: 사용은 확 줄고 추가 사용자처럼 TAU 가 많은 게 맞다」). 옛 값은 콜 수에 곡선의 25%만 걸려(`lte_call` 0.25) 04시가 피크의
#: 0.875배였다 — 서버 실측 13~18만. 켜면
#:
#: * 곡선 **모양**(`DIURNAL` · 설정 `pemdb1.clock.curve`)은 그대로 두고 깊이만 바꾼다 — ``DIURNAL[h] ** k``. ``k`` 는
#:   곡선 최저칸이 ``call_floor``(사용자 6/18 = 1/3)가 되게 정한다. 피크(1.0)는 그대로라 「피크 = 설정 생성량」이 안 깨진다
#: * 콜 수는 그 깊은 곡선을 그대로 탄다(`lte_call` 가중 1.0). 호당 세션 · 세션당 바이트는 옛 가중 그대로 같은 깊은 곡선에
#:   걸리므로 U-Plane(TRANSPORT · HTTP · DNS 세션 수 · 바이트)은 콜보다 크게 준다(04시 세션 ≈ 1/7 · 바이트 ≈ 1/21)
#: * TAU(`call_type` 5)는 옛 얕은 콜 곡선만큼만 준다 — 콜 총수는 깊은 곡선 그대로 두고 그 안의 TAU 몫을 올린다(`tau_lift`)
#:
#: 끄면(`pemdb1.clock.night.on: false`) 옛 동작 그대로다. 모듈 기본은 꺼짐 — 데몬 · gen-ui 가 설정에서 켠다(`set_night`)
NIGHT: dict = {"on": False, "call_floor": 1.0 / 3.0}
#: 깊은 곡선에서 계열별 진폭 — 없는 계열은 `DIURNAL_WEIGHT` 그대로다
NIGHT_WEIGHT: dict[str, float] = {"lte_call": 1.0}
#: 새벽에도 덜 줄이는 호 종류 — TAU. 옛 얕은 콜 곡선(`DIURNAL_WEIGHT["lte_call"]`)만큼 준다
NIGHT_KEEP_CALL_TYPES = frozenset({"5"})


def set_night(cfg) -> None:
    """설정 `pemdb1.clock.night`(``{on, call_floor}`` 또는 bool)로 깊은 새벽을 켜고 끈다. 비면 **켬**(12-11 기본)."""
    if isinstance(cfg, bool):
        cfg = {"on": cfg}
    cfg = cfg if isinstance(cfg, dict) else {}
    floor = float(cfg.get("call_floor", 1.0 / 3.0) or 1.0 / 3.0)
    if not 0 < floor <= 1:
        raise RuntimeError(f"pemdb1.clock.night.call_floor 는 0 초과 1 이하여야 한다: {floor}")
    NIGHT.update({"on": bool(cfg.get("on", True)), "call_floor": floor})


def _night_k() -> float:
    """깊이 지수 — 곡선 최저칸 ``m`` 이 ``call_floor`` 가 되게(``m ** k = floor``). 곡선이 평탄하거나 이미 더 깊으면 1(그대로)."""
    m = min(DIURNAL)
    f = float(NIGHT["call_floor"])
    if m >= 1.0 or m <= 0 or f >= m:
        return 1.0
    return math.log(f) / math.log(m)


def diurnal_factor(hour: int, series: str = "", weight: float | None = None) -> float:
    """시간대 배율. ``series`` 의 진폭 축소를 반영한다.

    `_volume`(개수)과 `_traffic_scale`(크기)이 **같은 함수**를 쓴다 — 두 자리가
    따로 계산하면 한쪽만 고쳐질 때 총 트래픽 배수가 조용히 달라진다.
    깊은 새벽(`NIGHT`)이면 곡선 칸을 ``DIURNAL[h] ** k`` 로 깊게 하고 `lte_call` 은 그 곡선을 그대로 탄다.
    """
    c = DIURNAL[hour % 24]
    if NIGHT["on"]:
        c = c ** _night_k()
        w = NIGHT_WEIGHT.get(series, DIURNAL_WEIGHT.get(series, 1.0)) if weight is None else weight
    else:
        w = DIURNAL_WEIGHT.get(series, 1.0) if weight is None else weight
    return 1.0 - w * (1.0 - c)


def tau_lift(hour: int) -> float:
    """깊은 새벽에서 TAU 추첨 가중에 곱할 배율 — 옛 얕은 콜 곡선 ÷ 깊은 콜 곡선(피크 1 · 04시 ≈ 2.6). 꺼짐이면 1."""
    if not NIGHT["on"]:
        return 1.0
    c = DIURNAL[hour % 24]
    shallow = 1.0 - DIURNAL_WEIGHT.get("lte_call", 1.0) * (1.0 - c)
    deep = diurnal_factor(hour, "lte_call")
    return shallow / deep if deep > 0 else 1.0

_STRINGY = (
    "IMSI", "MDN", "IMEI", "ServiceCode", "PayCode", "Gender", "Age", "Vendor",
    "Model", "APN", "ims_APN", "VLAN", "IPv6", "SessionID", "QueryName", "Host",
    "Referer", "UserAgent", "ContentType", "ResolvedIP", "ClientHelloDomain",
    "URI", "Method", "eNB_ID", "PLMN", "ExchangeNumber", "Domain", "Cell_ID",
)


def _default_for(name: str) -> str:
    if name.startswith("RESERVED"):
        return ""
    if "Time" in name or name.endswith("_time") or name.endswith("time"):
        return "0.0"
    if any(tok in name for tok in _STRINGY):
        return ""
    return "0"


def _template(series: str) -> list[str]:
    return [_default_for(f) for f in SERIES_FIELDS[series]]


def _index(series: str) -> dict[str, int]:
    return {f: i for i, f in enumerate(SERIES_FIELDS[series])}


#: 가입자 식별 필드 — C-Plane·U-Plane 이 **같은 목록·같은 순서**로 쓴다.
#:
#: U-Plane 세션 모델이 호에서 이 값들을 상속하므로(`session.Call.user`) 한쪽만
#: 늘어나면 U-Plane 레코드의 그 필드가 조용히 빈다. 그래서 목록을 한 자리에
#: 두고 `_common_user` 와 `session.USER_FIELDS` 가 함께 읽는다.
USER_FIELDS = (
    "IMSI", "MDN", "IMEI", "ServiceCode", "PayCode", "Gender", "Age",
    "Vendor", "Model", "imsi_mcc_mnc_info", "ExchangeNumber",
)


#: 스마트폰 기본 인터넷 APN 의 NI(망 식별 부분) — docomo spモード(`region.py` APN 변환표 · 5G/4G 기본)
DEFAULT_INTERNET_APN_NI = ("spmode.ne.jp",)


def _is_default_internet_apn(apn: str) -> bool:
    """기본 인터넷 APN 인가 — NI 앞부분으로 본다(`spmode.ne.jp.mnc010.mcc440.gprs`)."""
    a = (apn or "").lower()
    return any(a == ni or a.startswith(ni + ".") for ni in DEFAULT_INTERNET_APN_NI)


@dataclass
class Subscriber:
    imsi: str
    mdn: str
    imei: str
    service_code: str
    pay_code: str
    gender: str
    age: str
    vendor: str
    model: str
    mcc_mnc: str
    exchange: str
    dcnr: str
    home_cell: int
    #: 이 가입자가 타는 경로 인덱스. `-1` 은 **고정 가입자**다.
    #:
    #: 이동을 가입자 속성으로 두는 이유: 호마다 추첨하면 같은 가입자가
    #: 어떤 호에서는 움직이고 어떤 호에서는 안 움직인다. 그러면 궤적이
    #: 가입자 단위로 이어지지 않아 **일별 체감(S-01)·민원 조회(SCR-07')가
    #: "이 사람이 어디를 다녔나"를 말할 수 없다.**
    route: int = -1
    #: 경로 위의 현재 칸.
    route_pos: int = 0
    #: 진행 방향. 순환선이 아니면 끝에서 뒤집힌다(상행/하행).
    route_fwd: bool = True
    #: 이 칸에 들어온 시각(epoch). 체류시간이 지나면 다음 칸으로 간다.
    route_t: float = 0.0
    #: **하차 칸.** `-1` 은 끝없이 순환(노선 전체를 도는 사람).
    #:
    #: 여정을 두는 이유: 실제 승객은 노선을 영원히 돌지 않는다. 타고,
    #: 내리고, 머물고, 다시 탄다. 영원히 돌게 두면 **역 주변 체류가 없어**
    #: 역세권 혼잡(`j-sc-14` 도심 역 저녁 러시)이 생기지 않는다 — 모든
    #: 가입자가 늘 이동 중이다.
    route_to: int = -1
    #: **승차 칸.** 여정이 끝나면 여기서 다시 시작한다.
    route_from: int = -1
    #: 여정 회차. 하차 후 다시 탈 때 늘어난다.
    #:
    #: **세션이 여정 경계를 넘지 않게 하는 수단이다.** 재승차는 하차 칸에서
    #: 승차 칸으로 돌아가는 것이고 그 둘은 인접하지 않다 — 그때 열려 있던
    #: 세션이 경로를 계속 따르면 **인접하지 않은 셀로 순간이동한 핸드오버**가
    #: 나온다. 세션은 자기가 시작한 회차를 기억하고, 회차가 바뀌면 경로
    #: 추종을 멈춘다(`session._route_cell`).
    trip: int = 0
    #: 하차 후 **다시 탈 시각**(epoch). `0` 은 승차 중이다. **음수는 "첫
    #: 틱 기준 상대 초"** — 기동 때는 벽시계를 몰라서 `advance_routes` 가
    #: 처음 볼 때 절대 시각으로 바꾼다(`_assign_journeys` 의 초기 분산).
    route_wait: float = 0.0
    #: **몇 역을 타고 내리나** `(최소, 최대)`. `None` 이면 고정 구간
    #: (`route_from`→`route_to`)을 되풀이한다. 값이 있으면 내린 역에서 다시
    #: 타고 새로 뽑은 n 역 뒤에 내린다 — 원형 노선 위의 임의 구간이다.
    route_hops: tuple[int, int] | None = None
    #: **그냥 이동**(도보·버스·차) 중인 셀. `None` 이면 걷지 않는다.
    #: 노선(`route`)과 배타다 — 한 사람은 한 그룹이다(`seat_walkers`).
    walk_cell: Cell | None = None
    #: 이 셀에 들어온 시각과 머물 시간(초). 음수 시각은 `route_t` 와 같은
    #: 뜻이다 — 첫 틱에서 벽시계에 붙인다
    walk_t: float = 0.0
    walk_dwell: float = 0.0


#: `_assign_journeys` 의 spec 에서 "n 역 여정"을 고정 구간과 가르는 표시
_HOPS = -1


class Groups:
    """시간대별 **호 그룹 비율** — 고정 / 그냥 이동 / 지하철.

    표의 한 줄은 `[시작시, 끝시, 고정%, 이동%, 지하철%]` 이고 **지하철은 이동에
    포함된다**(사람 결정 2026-10-29) — 그냥 이동 = 이동 − 지하철. 지하철은
    운행 시간(`subway_hours`) 밖에서 0 이고 그 몫은 그냥 이동이 가져간다
    (이동하는 사람의 총량은 표대로다).

    경계는 `blend_min` 분에 걸쳐 **선형으로** 넘어간다. 정시에 계단으로
    바꾸면 그 분에 전환·TAU 가 뚝 끊기거나 몰린다.
    """

    def __init__(self, rows: list, subway_hours=(6, 24), blend_min: int = 60):
        bands = []
        for r in rows:
            if len(r) != 5:
                raise RuntimeError(f"mobility.hourly 의 줄은 [시작,끝,고정,이동,지하철] 이다: {r}")
            h0, h1, fx, mv, sw = (float(v) for v in r)
            if not (0 <= h0 < h1 <= 24):
                raise RuntimeError(f"mobility.hourly 시각 범위가 틀렸다: {r}")
            if abs(fx + mv - 100) > 1e-6 or not (0 <= sw <= mv):
                raise RuntimeError(f"mobility.hourly — 고정+이동=100, 0≤지하철≤이동 이어야 한다: {r}")
            bands.append((h0, h1, mv / 100.0, sw / 100.0))
        bands.sort()
        cover = 0.0
        for h0, h1, *_ in bands:
            if h0 != cover:
                raise RuntimeError(f"mobility.hourly 가 {cover}시부터 비어 있거나 겹친다")
            cover = h1
        if cover != 24:
            raise RuntimeError("mobility.hourly 는 0시부터 24시까지 빈틈없이 덮어야 한다")
        self.bands = bands
        self.sub_h = (float(subway_hours[0]), float(subway_hours[1]))
        self.blend_h = max(0.0, float(blend_min)) / 60.0

    def _band(self, h: float) -> tuple[float, float]:
        h %= 24
        for h0, h1, mv, sw in self.bands:
            if h0 <= h < h1:
                return mv, sw
        return self.bands[-1][2], self.bands[-1][3]

    def _hour(self, ts) -> float:
        if isinstance(ts, (int, float)):
            ts = datetime.fromtimestamp(ts)
        return ts.hour + ts.minute / 60.0 + ts.second / 3600.0

    def subway_running(self, ts) -> bool:
        a, b = self.sub_h
        h = self._hour(ts)
        return a <= h < b

    def walk_pace(self, ts) -> float:
        """걷는 속도 배율 0~1 — 지금 그냥 이동 몫 ÷ 하루 중 가장 큰 몫."""
        _, wk = self.shares(ts)
        if not hasattr(self, "_wk_max"):
            # 운행 시각 안팎이 섞이도록 하루를 10분 간격으로 훑는다
            day = datetime(2000, 1, 1)
            self._wk_max = max(self.shares(day.replace(hour=h, minute=m))[1]
                               for h in range(24) for m in range(0, 60, 10)) or 1.0
        return min(1.0, wk / self._wk_max)

    def shares(self, ts) -> tuple[float, float]:
        """`(지하철, 그냥 이동)` 비율 — 나머지가 고정이다."""
        h = self._hour(ts)
        mv, sw = self._band(h)
        if self.blend_h > 0:
            # 가장 가까운 경계를 찾아 그 앞뒤 반 창 안이면 섞는다
            half = self.blend_h / 2
            for h0, *_ in self.bands:
                for edge in (h0, h0 + 24, h0 - 24):
                    d = h - edge
                    if -half <= d < half:
                        w = (d + half) / self.blend_h          # 0 → 1
                        pm, ps = self._band(edge - 1e-6)
                        nm, ns = self._band(edge + 1e-6)
                        mv = pm + (nm - pm) * w
                        sw = ps + (ns - ps) * w
                        break
        sw *= self.subway_ramp(ts)
        return sw, mv - sw

    def subway_ramp(self, ts) -> float:
        """운행 시작·끝 섞기 계수 0~1 — 운행 밖 0, 시작부터 `blend_min` 동안 0 → 1, 끝 `blend_min` 전부터 1 → 0.

        **운행 시작·끝도 `blend_min` 에 걸쳐 선형으로** (2026-11-12 · graphio 27번 F-303). 정시에 0 → 10% 로
        켜자 06:00~06:02 노선(야마노테선) eNB 13곳의 분당 호가 1분 만에 5~24배가 되어 D5 호 폭주(C-24)가
        매일 같은 시각에 섰고(11-11·11-12), 27번 재해 사건에 섞였다. 시간대 경계와 같은 이유다(머리말).
        빠진 몫은 그냥 이동이 가져간다.

        **호 비율(`shares`)과 노선 이동(`Generator.advance_routes`)이 같이 부른다** (2026-11-18 · F-391). 호 비율만
        섞고 이동은 06:00 에 전원을 풀어, 밤새 서 있던 탑승자가 첫 분에 일제히 칸을 옮겼다 — 역 eNB 10곳의 TAU 가
        분당 0 → 122 로 튀어 C-24 가 다시 섰다(오프셋 0 으로 맞는 첫 새벽에 드러남). 한쪽만 고치면 또 갈린다
        """
        if not self.subway_running(ts):
            return 0.0
        if self.blend_h > 0 and self.sub_h[1] - self.sub_h[0] < 24:
            h = self._hour(ts)
            a, b = self.sub_h
            return max(0.0, min(1.0, (h - a) / self.blend_h, (b - h) / self.blend_h))
        return 1.0

#: 거주지 격자 한 칸(도). 0.05도 ≈ 5.5km — `home_radius_m`(10km)보다 작아야
#: 고리 하나로 반경을 덮는 데 두 칸이면 충분하다.
_GRID_DEG = 0.05


def _dist_m(a: Cell, b: Cell) -> float:
    """두 셀 사이 거리(m). 경도는 위도에 따라 줄어들므로 보정한다.

    `handover._dist2` 와 **다른 함수인 이유**: 저쪽은 정렬용이라 제곱 거리
    (도 단위)를 쓰고 루트를 안 씌운다. 여기는 **미터로 자르는** 자리라
    실제 거리가 필요하다.
    """
    k = math.cos(math.radians(a.latitude)) or 1.0
    return math.hypot((a.latitude - b.latitude) * 111_320.0,
                      (a.longitude - b.longitude) * 111_320.0 * k)


def user_values(sub: Subscriber) -> tuple[str, ...]:
    """`USER_FIELDS` 순서의 값. 순서를 바꾸면 U-Plane 상속이 어긋난다."""
    return (sub.imsi, sub.mdn, sub.imei, sub.service_code, sub.pay_code,
            sub.gender, sub.age, sub.vendor, sub.model, sub.mcc_mnc,
            sub.exchange)


# --------------------------------------------------------------------------
# 셀 키로 정하는 배치 (2026-11-17)
# --------------------------------------------------------------------------
#
# **왜.** 가입자의 집 셀·걷는 사람 출발 셀·숨은 SA 단말 상주 셀을 셀 목록의 **순번**(`randrange(len(cells))`·
# 누적 가중 `_cum` 의 bisect)으로 정했다. 순번은 목록 전체에 걸린 값이라 셀이 **하나만** 빠지거나 들어와도
# 그 뒤 모든 셀의 몫이 밀리고, 공용 난수(`self.rng`·`seed+7717`)의 소비 개수도 바뀌어 **가입자 배치가 통째로
# 다시 뽑혔다.** 11-17 12:25(구 맞춤으로 생성 범위 셀이 바뀜)·15:10(24번 소등 eNB 추가) 재시작 뒤 주입하지 않은
# 「5G 단말 유입 급증」(N-01)이 약 2시간 섰다 — 지역마다 5G 단말 몫이 기준선과 갈라진 것이다.
#
# **셀 키에 묶는다.** 가중 해시 링(가상 노드 · consistent hashing)으로 고르면 빠진 셀의 몫만 이웃 가상 노드로
# 옮겨 가고 나머지 가입자는 그대로다. 가입자별 결정(탈지·출발 시차·걷기 한 걸음)은 **그 가입자 번호로 씨를 낸
# 난수**를 써서 공용 난수의 소비 개수가 셀 수에 따라 흔들리지 않게 한다. 같은 시드·같은 셀 목록이면 결과가 같다.


def _key_int(*parts) -> int:
    """부분들 → 64비트 정수. 파이썬 `hash()` 는 프로세스마다 달라(PYTHONHASHSEED) 쓰지 않는다."""
    import hashlib
    return int.from_bytes(hashlib.blake2b("\x1f".join(map(str, parts)).encode(), digest_size=8).digest(), "big")


def _keyed_rng(*parts) -> random.Random:
    """그 키만의 난수 — 다른 가입자·다른 셀의 추첨 개수에 흔들리지 않는다."""
    return random.Random(_key_int(*parts))


class CellRing:
    """셀 키 기반 가중 추첨표 — 셀 하나가 빠지면 **그 셀을 고른 키만** 다른 셀로 간다.

    셀마다 가상 노드를 `가중 / 평균 × VNODES` 개(소수부는 셀 키로 정한 확률 반올림) 링 위에 셀 키 해시로 놓고,
    키를 해시한 자리의 **다음 가상 노드**의 셀을 고른다. 가중 0 인 셀은 고르지 않는다.

    대가: 링 구간 길이가 고르지 않아 셀별 몫이 가중에서 벗어난다(가상 노드 32개면 변동계수 약 18%). 출발 셀·
    상주 셀은 어차피 셀당 수 명 수준의 추첨이고, 걷는 사람은 미리 걷기(`_warm_walkers`)로 다시 퍼진다.
    만드는 비용은 셀 × 32 번 해시다(6,900셀 약 0.3초) — 가입자 × 셀(1억 번대)을 도는 rendezvous 를 쓰지 않은 이유.
    """

    VNODES = 32

    def __init__(self, cells: list[Cell], weights: list[float], salt: str):
        import bisect  # noqa: F401 — pick 에서 쓴다
        tot = sum(w for w in weights if w > 0)
        n = sum(1 for w in weights if w > 0)
        pts: list[tuple[int, int]] = []
        if tot > 0:
            # 기준을 **평균을 2^(1/4) 눈금에 맞춘 값**으로 둔다 — 평균을 그대로 쓰면 셀 하나가 빠질 때 평균이
            # 조금 움직여 다른 셀들의 가상 노드 수(반올림 경계)까지 바뀌었다(실측 6셀 빼면 이웃 아닌 키 3개가 옮겨 감)
            mean = 2.0 ** (round(4 * math.log2(tot / n)) / 4)
            for idx, (c, w) in enumerate(zip(cells, weights)):
                if w <= 0:
                    continue
                x = w / mean * self.VNODES
                k = int(x)
                if _keyed_rng(salt, "frac", c.cell_key).random() < x - k:
                    k += 1
                pts += [(_key_int(salt, "v", c.cell_key, j), idx) for j in range(k)]
        if not pts and cells:
            # 가중이 모두 0 이거나 가상 노드가 하나도 안 섰다 — 셀마다 하나씩(고르게)
            pts = [(_key_int(salt, "v", c.cell_key, 0), i) for i, c in enumerate(cells)]
        pts.sort()
        self.salt = salt
        self._pos = [p for p, _ in pts]
        self._idx = [i for _, i in pts]

    def pick(self, *key) -> int:
        """키 → 셀 순번(`cells` 기준)."""
        import bisect
        j = bisect.bisect_left(self._pos, _key_int(self.salt, "k", *key))
        return self._idx[j if j < len(self._idx) else 0]



class _UpNumStream:
    """U-Plane 양(量) 값을 옛 추첨과 같은 식으로 numpy 로 한꺼번에 뽑아 두고 레코드마다 한 줄씩 내준다(2026-12-10 · 패턴 묶음).

    옛 본문(`Generator._uplane_rec_draw`)의 양 칸과 같은 규칙이다 —
    * `Traffic_Total_{방향}_{PacketCount · PayloadPacketCount · RetransPacketCount}` 는 각자 분위수, `PayloadSize` ·
      `ThroughputTime` 은 **같은 분위수**(처리율 U-15 가 그 둘의 비). 모두 × 시간대 배율 ``tf`` 후 정수, `Delta` 도 같은 값
    * RTT 는 `_normal_rtt` — 건수 최소 1, 1회 RTT 는 같은 분위수의 시간 ÷ 건수(건수 0 분위수는 다시 뽑음), 상한 `NORMAL_RTT_MAX_US`
    * `success_only` 면 재전송을 페이로드 패킷의 0.5% 로 누른다
    * HTTP 크기 셋 × ``tf``
    값의 분포는 같고 난수 흐름만 다르다(numpy · 씨는 생성기 난수에서 받는다)."""

    def __init__(self, gen: "Generator", series: str):
        import numpy as np
        self.np = np
        self.gen = gen
        self.series = series
        self.smp = gen.samplers[series]
        self.ix = gen.index[series]
        self.cols: list = []        # [(칸 자리들, 값 목록, tf 곱하나)]
        self.n = 0
        self.i = 0

    def _num(self, field: str, u):
        np = self.np
        dec = self.smp.p.numeric.get(field)
        if not dec or len(dec) < 2:
            return np.zeros(len(u))
        d = np.asarray(dec, dtype=float)
        i = np.minimum(9, u.astype(int))
        frac = u - i
        a, b = d[i], d[i + 1]
        out = a + (b - a) * frac
        if d[9] > 0 and d[10] > d[9]:
            tail = i == 9
            out[tail] = d[9] * (d[10] / d[9]) ** (frac[tail] ** self.smp.TAIL_K)
        return out

    def _refill(self) -> None:
        np = self.np
        g = self.gen
        n = max(1024, int(g.up_num_block))
        rs = np.random.default_rng(g.rng.getrandbits(64))
        ix = self.ix
        cols = []

        def put(fields, arr, scaled):
            ks = tuple(ix[f] for f in fields if f in ix)
            if ks:
                cols.append((ks, arr, scaled))
        for d in ("Uplink", "Dnlink"):
            u = rs.random(n) * 10
            vals = {}
            for f in ("PacketCount", "PayloadPacketCount", "PayloadSize", "ThroughputTime", "RetransPacketCount"):
                vals[f] = self._num(f"Traffic_Total_{d}_{f}",
                                    u if f in ("PayloadSize", "ThroughputTime") else rs.random(n) * 10)
            for f, arr in vals.items():
                put((f"Traffic_Total_{d}_{f}", f"Traffic_Delta_{d}_{f}"), arr, True)
        for way in ("Uplink", "Dnlink"):
            c_name, t_name = f"{way}RTTCount", f"{way}RTTTime"
            c_dec = self.smp.p.numeric.get(c_name)
            if not c_dec or not self.smp.p.numeric.get(t_name) or c_dec[-1] <= 0:
                cnt = np.floor(self._num(c_name, rs.random(n) * 10))
                tot = np.floor(self._num(t_name, rs.random(n) * 10))
            else:
                cnt = np.maximum(1, np.floor(self._num(c_name, rs.random(n) * 10)))
                u = rs.random(n) * 10
                c_u = self._num(c_name, u)
                bad = c_u <= 0
                while bad.any():
                    u[bad] = rs.random(int(bad.sum())) * 10
                    c_u[bad] = self._num(c_name, u[bad])
                    bad = c_u <= 0
                per = np.minimum(NORMAL_RTT_MAX_US, self._num(t_name, u) / c_u)
                tot = np.floor(cnt * per)
            put((c_name,), cnt, False)
            put((t_name,), tot, False)
        if self.series == "http":
            for f in Generator._UP_HTTP_Q:
                put((f,), self._num(f, rs.random(n) * 10), True)
        self.cols = [(ks, arr.tolist(), sc) for ks, arr, sc in cols]
        self.n, self.i = n, 0
        # 재전송 상한(success_only) — 방향마다 (페이로드 패킷 칸, 재전송 칸들)
        self.caps = []
        if g.success_only:
            for d in ("Uplink", "Dnlink"):
                kp, kr = ix.get(f"Traffic_Total_{d}_PayloadPacketCount"), ix.get(f"Traffic_Total_{d}_RetransPacketCount")
                if kp is not None and kr is not None:
                    self.caps.append((kp, kr, ix.get(f"Traffic_Delta_{d}_RetransPacketCount")))

    def fill(self, values: list, tf: float) -> None:
        if self.i >= self.n:
            self._refill()
        i = self.i
        self.i = i + 1
        for ks, arr, scaled in self.cols:
            x = str(int(arr[i] * tf)) if scaled else str(int(arr[i]))
            for k in ks:
                values[k] = x
        for kp, kr, kd in self.caps:
            cap = max(0, int(int(values[kp]) * 0.005))
            if int(values[kr]) > cap:
                values[kr] = str(cap)
                if kd is not None:
                    values[kd] = str(cap)



def _cap_blocked(g, j: int) -> bool:
    """셀 j 가 이 분 꺼진 eNB 의 셀인가(`Generator.cap_block`) — 상한 넘김의 받는 쪽에서 뺀다. 속성이 없는 객체(시험의
    가짜 생성기)면 거르지 않는다(옛 동작)"""
    b = getattr(g, "cap_block", None)
    return bool(b) and str(g.cells[j].enb_id) in b

class Generator:
    """셀 마스터 + 프로파일 + 시나리오로 1분치 XDR 레코드를 만든다."""

    def __init__(
        self,
        cells: list[Cell],
        profiles: dict[str, SeriesProfile],
        scenarios: list[Scenario],
        rates: dict[str, int],
        seed: int = 20260903,
        diurnal: bool = True,
        subscriber_pool: int = 0,
        success_only: bool = True,
        end_only: bool = False,
        #: 홈 PLMN · IMSI 접두. `None` 이면 한국 기본값(현 동작)이다.
        plmn: "Plmn | None" = None,
        #: **5G 능력 단말 비율**(`pemdb1.net_mode.sa_device_share`). 단말에
        #: 고정이다 — 가입자 풀을 만들 때 한 번 정하므로 **재시작해야 바뀐다.**
        sa_device_share: float = 0.3,
    ):
        self.cells = cells
        self.profiles = profiles
        self.scenarios = scenarios
        self.rates = rates
        self.diurnal = diurnal
        # 성공 전용 베이스라인 (2026-10-12 결정). 실측 분포를 그대로 쓰면 평시
        # 소수 실패·절단·First Error 가 섞인다 — PoC 는 "평소 전부 녹색"이 기본이고
        # 실패는 시나리오 주입으로만 만든다. 끄면(False) 원본의 실측 재현 동작.
        self.success_only = success_only
        # 호 종료 레코드만 만든다. `OngoingFlag` 를 프로파일에서 뽑으면 '2'(종료)가
        # 40% 뿐이고, 종료 레코드에만 채우는 필드(initial_*_duration ·
        # UEContextRelease_* · initial_nr_conn_time)가 나머지 60% 에서 빈다.
        # 상용 적재는 추출 조건이 `ONGOINGFLAG='2'` 라서 전 레코드를 '2' 로
        # 올려 쓰는데, 그러면 **"호 종료인데 지표가 비어 있는" 레코드**가 된다.
        # 실측 결과 N-02(NR 레그 연결률)가 96.5% 대신 38% 로 나와 셀 184건이
        # 허위 Critical 이 됐다 — 없는 장애를 만든 것이다(불변규칙 4·17).
        self.end_only = end_only
        self.rng = random.Random(seed)
        #: 셀 키 배치(`CellRing`)·가입자별 난수의 씨 — 공용 난수 흐름과 따로 둔다
        self.seed = seed
        #: 홈 PLMN · IMSI 접두 (`plmn.Plmn`). `None` 이면 한국 기본값이고
        #: 그것이 현 동작이다 — 구 경로(`generate_minute`)가 설정을 모른다.
        self.plmn = plmn or Plmn()
        self.samplers = {
            s: Sampler(p, random.Random(seed + i)) for i, (s, p) in enumerate(profiles.items())
        }
        #: 11-19 에 새로 모델링한 칸(IP 버전·DNS 질의 종류·관측 악수 MSS)의 난수 — 공용·계열 흐름과 따로 둔다.
        #: 같은 흐름에서 뽑으면 그 뒤 모든 추첨이 한 칸씩 밀려, 장애와 무관한 기존 시험의 통계가 흔들렸다
        self.aux_rng = random.Random(seed + 1_000_003)
        self.templates = {s: _template(s) for s in SERIES_FIELDS}
        self.index = {s: _index(s) for s in SERIES_FIELDS}

        #: 앱 사전 (`apps.AppBook`). 비어 있으면 앱 필드를 프로파일에서 각자
        #: 뽑는 옛 동작이다 — `PemdbGen` 이 `CM_APP_CODE` 를 읽어 채운다.
        self.app_book = AppBook([])
        #: 장애 중 앱 비중을 바꾼 사전 — `[(대상 셀 키 | None=전국, 사전)]`.
        #: `PemdbGen` 이 분마다 채운다(`scenarios.APP_BOOSTERS`)
        self.app_boosts: list[tuple[set[str] | None, AppBook]] = []
        self.cell_weights = [c.traffic_weight for c in cells]
        #: **곡선 끔(평탄)일 때의 기본 가중 — eNB 균등** (2026-11-04 사용자 결정 "전체 eNB 에
        #: 골고루"). eNB 마다 같은 몫을 받고 그 eNB 의 셀들이 몫을 나눈다. 셀 균등으로 두면
        #: 섹터가 많은 eNB 가 더 받는다 — 사용자 말이 eNB 단위다. 셀 마스터의
        #: `traffic_weight`(도심 편중)는 곡선을 켰을 때만 쓴다(`_base_weights`)
        per_enb: dict[str, int] = {}
        for c in cells:
            per_enb[c.enb_id] = per_enb.get(c.enb_id, 0) + 1
        self.flat_weights = [1.0 / per_enb[c.enb_id] for c in cells]
        self._cum = self._cumulative(self.cell_weights)
        #: 지금 `_cum` 에 걸린 가중 배율(`set_weight_boost`). `None` 이면 평시.
        self._boost_key: tuple | None = None
        self._boost: dict[str, float] | None = None
        #: **가상 시각 오프셋(초)** — 시간대 곡선·그룹 비율·운행 시각·걷는 속도만 이 만큼
        #: 옮긴 시각으로 계산한다(`curve_time`). **레코드 시각은 실제 시각 그대로다** —
        #: 옮기면 1분 집계·워터마크·corr 실시간 흐름이 깨진다(1분 통계는 백필 없음).
        #: 0 이면 지금 시각이다. gen-ui 가 정하고 데몬이 매 틱 읽는다(`virtual_offset_sec`)
        self.virtual_offset = 0.0
        #: **균등 모드** — 운영 데몬이 곡선을 끄면 켠다(`PemdbGen.set_diurnal`). 그룹·이동 없이
        #: eNB 균등 추첨. `diurnal` 과 따로 둔 것은 `diurnal=False` 로 만드는 자리(테스트·
        #: `callflow` 데이터셋)가 셀 마스터 가중을 전제하기 때문이다 — 그쪽 결과를 바꾸지 않는다
        self.flat_mode = False
        self.cell_by_key = {c.cell_key: c for c in cells}
        #: 셀 키 → `cells` 인덱스. `_sub_for` 가 인덱스를 받으므로 필요하다 —
        #: `_pick_cell` 은 `Cell` 을 돌려주고 `_subs_by_cell` 은 인덱스로
        #: 색인돼 있다.
        self.cell_index = {c.cell_key: i for i, c in enumerate(cells)}
        #: 전환 토폴로지. `PemdbGen` 이 걸어 준다.
        #:
        #: **거주지 판정에는 쓰지 않는다**(2026-10-27). 전환 상대는 k-최근접
        #: 이어야 하고(이웃이 없는 셀이 없어야 한다) 그래서 희소 지역에서
        #: 수십 km 를 잡는다 — 거주지로는 "주변"이 아니다. 거주지는
        #: `_cells_around` 가 **거리로** 찾는다.
        self.ho_topo = None
        self._near_cell_cache: dict[int, list[int]] = {}
        self._far_cache: dict[int, list[int]] = {}
        self._grid: dict[tuple[int, int], list[int]] | None = None
        #: 거주지로 볼 **주변 반경**(m). 전환 토폴로지의 k-최근접과 다른
        #: 값이다 — 전환은 "이웃이 없는 셀이 없어야" 하므로 거리를 안 자르고,
        #: 거주는 "주변이어야" 하므로 자른다.
        #:
        #: 10km 는 도심 생활권이다. 실측에서 자르지 않으면 90km 가 나왔고,
        #: 2km 로 조이면 희소 지역 셀이 자기 주민만 보게 되어 꼬리가 사라진다.
        self.home_radius_m = 10_000.0
        #: 그 셀 주민을 뽑는 몫 — 나머지는 반경 안 주변 주민이다(`_sub_for`). 0.72 는 2026-10-27 사람 결정의 값이다
        self.home_stay_share = 0.72
        #: 가입자를 **거주지 근처에서 뽑나.** 기본은 끄기다.
        #:
        #: **샘플 XDR 이 이 축을 규정하지 않는다** — 분포에 가입자↔셀 관계가
        #: 없다(호출부 주석의 실측 목록). 규정하지 않는 축에 모델을 넣는 것은
        #: 사람의 결정이어야 하고, 켜면 셀·분 `SUBS` 가 -22% 움직여 기존
        #: 기준선과 전후 비교가 끊긴다.
        #:
        #: 켜야 하는 때: 일별 체감(S-01)·민원 조회(SCR-07' "이 가입자가 어디를
        #: 다녔나")를 검증할 때. 끄면 한 가입자가 60분에 서로 다른 셀 25개
        #: (전체 348개 중)에 나타난다 — 그 화면이 성립하지 않는다.
        self.home_locality = False
        #: eNB 별 셀 목록 — **평시 PathSwitch 의 Last 셀**이 같은 eNB 의 다른
        #: 셀이어야 한다(`session._by_enb` 와 같은 이유). 다른 eNB 로 보내면
        #: 한 호가 두 노드를 탄 것처럼 되어 노드 축 집계가 호 안에서 갈린다.
        self.cells_by_enb: dict[str, list[Cell]] = {}
        for c in cells:
            self.cells_by_enb.setdefault(c.enb_id, []).append(c)
        #: `pemdb1.Baseline` — 평시 배경(절차 플래그·절단·PathSwitch)의 모수.
        #: `PemdbGen.__init__` 이 걸어 준다. 구 경로(`generate_minute`)는
        #: `None` 이고 그때는 평시 배경이 **없다** — 그 경로는 상용 분포를
        #: 덮지 않으므로 분모 자체를 프로파일이 들고 있다.
        self.baseline = None
        #: 상용 APN 풀(실측 빈도순). `PemdbGen` 이 걸어 준다 — 시나리오의 APN
        #: 대상이 레코드에 실제로 존재하는 값이어야 한다.
        self.apn_pool: list[str] = []

        #: 이동 가입자가 **호를 만들 비율**. 태운 비율(`seat_routes(share)`)과
        #: 다른 축이다 — 움직이는 사람이 전체의 12% 라도 그들이 더 자주
        #: 통신하면 호 비중은 더 높다. 기본 0 이라 **경로를 깔아도
        #: `mobility_share` 를 올리지 않으면 호는 평소와 같다.**
        self.mobility_share = 0.0
        #: 이동 경로. `seat_routes` 가 채운다 — 비어 있으면 아무도 움직이지
        #: 않고, 그때 동작은 이 기능이 없던 때와 같다.
        self.routes: list = []
        #: 여정 명세 — `[{route, from, to, share}]`. 역 코드로 적는다.
        #: `seat_routes` **전에** 걸어 둔다. 비면 모두 끝없이 순환한다
        self.journeys: list = []
        #: 하차 후 머무는 시간 범위(초). 그 동안 셀이 고정이고 전환이 없다
        self.off_sec: tuple[int, int] = (300, 1800)
        #: **TAC 가 바뀐 전환** — `[(가입자 index, 이전 셀, 새 셀)]`.
        #:
        #: TA 경계를 넘으면 단말이 Tracking Area Update 를 한다. 그건 핸드오버
        #: 레코드와 **별개의 C-Plane 절차**이고(`call_type 5`), 그 레코드가
        #: 없으면 "TAC 가 바뀌었는데 아무 절차도 없다"가 된다 — TAU 성공률·
        #: 소요(C-01~05 의 TAU 갈래)가 통째로 비고, 0 은 "문제 없음"으로
        #: 읽힌다(불변규칙 17).
        #:
        #: `records()` 가 매 분 비운다. 비우지 않으면 같은 전환으로 TAU 가
        #: 계속 나온다.
        self.tau_events: list[tuple[int, object, object]] = []
        #: 이동 가입자 인덱스. `seat_routes` 가 채운다
        self._mobile: list[int] = []
        #: 그냥 이동 가입자 인덱스(`seat_walkers`)와 셀 체류 범위(초)
        self._walkers: list[int] = []
        #: 걷는 사람 난수의 씨와 사람별 걸음 번호(`seat_walkers` · `_advance_walkers` · 2026-11-17)
        self._walk_base: int = 0
        self._walk_n: dict[int, int] = {}
        #: 노선 탑승 난수의 씨(`seat_routes`) — 운행 시작·끝에 깨는 순서(`advance_routes`)도 이 씨로 정한다
        self._route_base: int = 0
        self.walk_sec: tuple[int, int] = (180, 600)
        #: 걷는 사람 **미리 걷기**(분) — 첫 `advance_routes` 에서 한 번 돈다(`_warm_walkers`)
        self.walk_warmup_min: int = 0
        #: 미리 걷기를 한 기동 지연(초)·움직인 횟수 — 기동 로그·보고용
        self.walk_warmup_stats: dict | None = None
        #: **고정 가입자** 인덱스 — 노선도 걷기도 아닌 사람. 시간대 표가
        #: 있을 때 고정 호는 여기서만 뽑는다(아래 `groups`)
        self._fixed: list[int] = []
        #: 시간대별 그룹 비율(`Groups`). `None` 이면 종전대로 `mobility_share`
        #: 하나로 노선 탑승자를 고른다
        self.groups = None
        if not 0.0 <= float(sa_device_share) <= 1.0:
            raise RuntimeError(f"net_mode.sa_device_share 는 0~1 이다: {sa_device_share}")
        self.sa_device_share = float(sa_device_share)
        pool = subscriber_pool or max(2000, len(cells) * 60)
        self.subs = self._make_subscribers(pool)
        #: IMSI → 가입자 인덱스. **U-Plane 세션이 이것으로 되찾는다** —
        #: `Call` 은 가입자 객체가 아니라 `USER_FIELDS` 값만 들고 가므로
        #: (메모리 이유, `Call` 머리말) 이동 상태를 보려면 역색인이 있어야 한다.
        self.sub_by_imsi = {s.imsi: i for i, s in enumerate(self.subs)}
        self._subs_by_cell: dict[int, list[int]] = {}
        for i, s in enumerate(self.subs):
            self._subs_by_cell.setdefault(s.home_cell, []).append(i)

        self._bind_scenario_targets()

    # -- setup -----------------------------------------------------------

    @staticmethod
    def _cumulative(weights: list[float]) -> list[float]:
        out, acc = [], 0.0
        for w in weights:
            acc += w
            out.append(acc)
        return out

    # -- 이동 -------------------------------------------------------------

    def seat_routes(self, routes: list, share: float, rng) -> None:
        """경로를 깔고 가입자 일부를 태운다.

        **호출하지 않으면 아무도 움직이지 않는다** — `route = -1` 이 기본이고
        그때 동작은 이 기능이 없던 때와 같다. 역호환을 그렇게 둔다.

        출발 칸을 흩뿌린다. 전부 0번 칸에서 시작하면 **모두 같은 타이밍에
        같은 구간을 전환해** 셀 쌍 표가 파도처럼 움직인다 — 그건 노선이
        아니라 단체 행진이다.
        """
        # **먼저 전원 내린다.** 빈 목록으로 부르는 것이 "이동을 끄는" 길이고,
        # 내리지 않으면 이미 태운 가입자가 사라진 경로를 가리킨다 — 테스트가
        # 그 상태를 물려받아 뒤 테스트가 알 수 없는 이유로 깨진다.
        for sub in self.subs:
            sub.route = -1
            sub.route_pos = 0
            sub.route_fwd = True
            sub.route_t = 0.0
        self.routes = routes
        self._mobile = []
        if not routes or share <= 0.0:
            return
        # **가입자마다 자기 난수다**(2026-11-17 · 위 「셀 키로 정하는 배치」). 공용 `rng` 는 씨 하나만 꺼낸다 —
        # 노선 칸 수(`randrange(len(route))`)에 따라 소비 개수가 바뀌면 뒤 가입자가 모두 다른 사람이 됐다
        base = rng.getrandbits(64)
        self._route_base = base
        for i, sub in enumerate(self.subs):
            r = _keyed_rng(base, "route", i)
            if r.random() >= share:
                continue
            ri = r.randrange(len(routes))
            sub.route = ri
            sub.route_pos = r.randrange(len(routes[ri]))
            sub.route_fwd = r.random() < 0.5
            # 체류시간 안의 임의 지점에서 시작한다 — 전진 타이밍을 흩는다
            sub.route_t = -r.random() * routes[ri].dwell_sec[sub.route_pos]
        self._mobile = [i for i, s in enumerate(self.subs) if s.route >= 0]
        if self.journeys:
            self._assign_journeys(base)

    @staticmethod
    def _journey_pos(rt, v, where: str) -> int:
        """`from`/`to` 값을 **칸 번호**로 바꾼다.

        **모델은 칸 번호다.** 정수를 그대로 받고, 문자열이면 노선이 들고 온
        역 색인(`station_pos`)으로 푼다 — 설정을 사람이 읽기 좋게 적을 수
        있게 하는 **입력 편의**일 뿐이고, 이 아래로는 역이 무엇인지 아무도
        모른다.

        **범위를 벗어나거나 모르는 이름이면 멈춘다.** 조용히 자르면 여정이
        엉뚱한 구간이 되고, "정의한 구간에 가입자가 없다"는 결과가 나오는데
        원인이 설정 오타다.
        """
        if isinstance(v, bool):
            raise RuntimeError(f"journey {where} 가 불린이다: {v!r}")
        if isinstance(v, int):
            if not (0 <= v < len(rt)):
                raise RuntimeError(
                    f"journey {where}={v} 가 노선 {rt.id} 의 칸 범위"
                    f" 0~{len(rt)-1} 를 벗어난다")
            return v
        pos = rt.pos_of(str(v))
        if pos is None:
            raise RuntimeError(
                f"journey {where}={v!r} 를 노선 {rt.id} 에서 못 찾는다"
                f" (아는 이름: {sorted(rt.station_pos)})")
        return pos

    def _assign_journeys(self, base) -> None:
        """가입자에게 **승차 칸 → 하차 칸**을 준다.

        ## 한쪽 방향만이다

        한 가입자는 `5→9` 또는 `21→19` 처럼 **한 방향으로만** 간다. 하차하면
        머물고, 다시 탈 때도 **같은 방향으로 같은 구간**을 간다.

        전에는 왕복으로 두었다(내린 칸에서 타고 온 칸으로). 그러면 한 가입자가
        두 방향을 다 겪어 **그 사람의 전환 구간이 양방향으로 섞인다** — 장애를
        한 방향 구간에 주입했을 때 영향 가입자가 반대 방향 통행자까지 포함해
        버린다.

        `share` 합이 1 보다 작으면 나머지는 끝없이 순환한다 — 노선을 도는
        사람도 있어야 전 구간에 트래픽이 깔린다.
        """
        by_id = {r.id: (i, r) for i, r in enumerate(self.routes)}
        spec = []
        for j in self.journeys:
            got = by_id.get(j["route"])
            if got is None:
                raise RuntimeError(
                    f"journey 의 모르는 노선 {j['route']!r} "
                    f"(아는 것: {sorted(by_id)})")
            ri, rt = got
            if "stations" in j:
                # **임의 역에서 타서 n 역 뒤에 내린다** (2026-10-29 사람 의도).
                # `from`/`to` 고정 구간은 전원을 같은 칸에 세워 단체 행진을
                # 만들었다 — 2,500명이 한 칸에 타고 1분에 한 칸씩 같이 움직여
                # eNB 하나가 전국 호의 25% 를 받았다.
                if "from" in j or "to" in j:
                    raise RuntimeError(f"journey {j['route']}: `stations` 와 "
                                       "`from`/`to` 를 함께 줄 수 없다")
                lo, hi = (int(v) for v in j["stations"])
                n_st = len(rt.station_pos)
                if not (1 <= lo <= hi) or (n_st and hi >= n_st):
                    raise RuntimeError(
                        f"journey {j['route']} 의 stations={j['stations']} — "
                        f"1 ≤ 최소 ≤ 최대 < 역 수({n_st}) 여야 한다")
                if n_st < 2:
                    raise RuntimeError(f"journey {j['route']}: 역 정보가 없다 "
                                       "(`station_pos`) — `stations` 를 쓸 수 없다")
                spec.append((float(j.get("share", 0.0)), ri, _HOPS, (lo, hi)))
                continue
            a = self._journey_pos(rt, j["from"], "from")
            b = self._journey_pos(rt, j["to"], "to")
            if a == b:
                raise RuntimeError(
                    f"journey {j['route']} 의 from·to 가 같은 칸({a})이다 —"
                    f" 이동이 0 이고 하차 판정이 즉시 선다")
            spec.append((float(j.get("share", 0.0)), ri, a, b))
        for i in self._mobile:
            sub = self.subs[i]
            # 가입자마다 자기 난수(`seat_routes` 와 같은 이유). 예전 호출(공용 `rng` 를 넘김)도 받는다
            rng = base if isinstance(base, random.Random) else _keyed_rng(base, "journey", i)
            x = rng.random()
            for share, ri, a, b in spec:
                x -= share
                if x <= 0 and a == _HOPS:
                    self._seat_hops(sub, ri, b, rng)
                    break
                if x <= 0:
                    sub.route, sub.route_pos = ri, a
                    sub.route_from, sub.route_to = a, b
                    # 방향은 칸 번호로 정한다. 외선·내선이 **별 노선**이라
                    # 칸 번호가 늘어나는 쪽이 그 노선의 진행 방향이고,
                    # 순환선에서 반대로 돌면 같은 두 역 사이인데 지나는
                    # 구간이 전혀 다르다
                    sub.route_fwd = b > a
                    sub.route_t = -rng.random() * self.routes[ri].dwell_sec[a]
                    sub.route_wait = 0.0
                    break

    def _stations_of(self, ri: int) -> list[int]:
        """노선의 역 칸 번호 — **진행 순서**로. 외선·내선이 별 노선이라
        칸 번호가 늘어나는 쪽이 그 노선의 진행 방향이다."""
        return sorted(self.routes[ri].station_pos.values())

    @staticmethod
    def _station_idx(st: list[int], pos: int, loop: bool) -> int:
        """`pos` 칸의 역 순번 — 역 칸이 아니면 **진행 방향으로 다음 역**(끝을 넘으면 순환은 처음 역, 아니면 마지막 역).

        머무는 중인 탑승자는 역 칸에 있어야 하지만, 이동 상태 이어 받기(`seat_from_cells`)는 역이 아닌 경로
        칸으로도 되돌린다. 그때 `st.index(pos)` 가 `ValueError` 로 gen 을 죽였다 — 곡선을 켠 11-24 07:52 뒤
        1시간에 8번, 매번 컨테이너가 다시 뜨는 동안 분이 비었다. 곡선 끔(균등 모드)에는 아무도 움직이지 않아 드러나지 않았다
        """
        if pos in st:
            return st.index(pos)
        nxt = next((k for k, p in enumerate(st) if p > pos), None)
        if nxt is None:
            return 0 if loop else len(st) - 1
        return nxt

    def _next_hop(self, sub: Subscriber, ri: int, at_idx: int, rng) -> None:
        """`at_idx` 번째 역에서 타서 n 역 뒤를 하차 칸으로 정한다."""
        st = self._stations_of(ri)
        lo, hi = sub.route_hops
        n = rng.randint(lo, hi)
        if self.routes[ri].loop:
            to_idx = (at_idx + n) % len(st)
        else:
            # 순환이 아니면 끝을 넘지 않는다 — 넘으면 `step` 이 방향을 뒤집어
            # "한 방향" 이 깨진다
            to_idx = min(at_idx + n, len(st) - 1)
            if to_idx == at_idx:
                to_idx = max(0, at_idx - n)
        sub.route_from, sub.route_to = st[at_idx], st[to_idx]
        sub.route_fwd = True if self.routes[ri].loop else st[to_idx] > st[at_idx]

    def _seat_hops(self, sub: Subscriber, ri: int, hops: tuple[int, int],
                   rng) -> None:
        """임의 역·임의 n 역 여정에 태우고 **처음 상태를 흩는다.**

        전원을 승차 역에 세우면 같은 순간에 출발해 같은 칸으로 몰린다. 그래서
        구간 위의 임의 칸에서 이미 타고 있거나(대부분), 하차 역에서 머무는
        중인 상태로 시작한다. 머무는 비율은 평균 승차 시간과 평균 체류의
        비로 정한다 — 정상 상태에서 그 비율이 그렇게 된다.
        """
        rt = self.routes[ri]
        sub.route, sub.route_hops = ri, hops
        st = self._stations_of(ri)
        self._next_hop(sub, ri, rng.randrange(len(st)), rng)
        n = len(rt.cells)
        span = ((sub.route_to - sub.route_from) % n if rt.loop
                else abs(sub.route_to - sub.route_from)) or 1
        ride = span * (sum(rt.dwell_sec) / max(1, n))
        a, b = self.off_sec
        stay = (a + b) / 2
        if rng.random() < stay / (ride + stay):
            sub.route_pos = sub.route_to
            sub.route_wait = -float(rng.randint(a, b))   # 첫 틱에 절대 시각으로
        else:
            k = rng.randrange(span)
            sub.route_pos = ((sub.route_from + k) % n if rt.loop
                             else sub.route_from + (k if sub.route_fwd else -k))
            sub.route_wait = 0.0
        sub.route_t = -rng.random() * rt.dwell_sec[sub.route_pos]

    def curve_time(self, ts):
        """시간대 곡선·그룹 비율이 보는 시각 — 실제 시각 + `virtual_offset`. 레코드 시각이 아니다."""
        if not self.virtual_offset:
            return ts
        if isinstance(ts, (int, float)):
            return ts + self.virtual_offset
        return ts + timedelta(seconds=self.virtual_offset)

    def advance_routes(self, now: float) -> int:
        """체류시간이 지난 이동 가입자를 다음 칸으로. **매 분 한 번 부른다.**

        반환은 움직인 가입자 수다 — 0 이면 이동이 멈춘 것이고, 그건 보통
        `seat_routes` 를 안 불렀거나 체류시간이 분보다 긴 경우다.

        한 번에 **한 칸만** 간다. 밀린 만큼 여러 칸 보내면 중간 칸을 건너뛰어
        그 구간의 전환이 데이터에 없다 — 체류시간이 분보다 짧으면 그만큼
        천천히 진행하는 것이 낫다(한 세션이 여러 칸을 겪는 것이 목적이다).
        """
        if self.flat_mode:
            # **곡선 끔 — 이동하지 않는다** (2026-11-04 사용자 결정). 노선·걷기 그룹이 서 있으면
            # 노선 셀·이웃 셀에 TAU·전환이 몰려 "특별한 이벤트 없이 골고루"가 아니다. 위치는
            # 그대로 얼려 두었다가 곡선을 다시 켜면 거기서부터 움직인다
            return 0
        if self.walk_warmup_min > 0 and self.walk_warmup_stats is None:
            self._warm_walkers(now)
        moved = self._advance_walkers(now)
        # **운행 시간 밖에는 열차가 서 있다** — 새벽에 노선 탑승자가 계속
        # 칸을 옮기면 아무도 통화하지 않는 시각에 TAU 만 쏟아진다.
        # **운행 시작·끝은 사람마다 깨고 잠든다** (2026-11-18 · F-391) — 계수(`Groups.subway_ramp`)가 호 비율과
        # 같다. 자기 키 난수가 계수보다 작은 탑승자만 움직인다(결정론 · 먼저 깬 사람이 나중에 잠든다).
        # 전원을 한 분에 풀면 밤새 체류 시간을 넘긴 사람이 일제히 칸을 옮겨 06:00 에 TAU 계단이 섰다
        ramp = 1.0 if self.groups is None else self.groups.subway_ramp(self.curve_time(now))
        if ramp <= 0.0:
            return moved
        wake = getattr(self, "_route_base", 0)
        for i, sub in enumerate(self.subs):
            if sub.route < 0:
                continue
            if ramp < 1.0 and _keyed_rng(wake, "wake", i).random() >= ramp:
                continue
            rt = self.routes[sub.route]
            if sub.route_wait < 0.0:
                # 기동 때 흩어 둔 "머무는 중" — 첫 틱에서 벽시계에 붙인다
                sub.route_wait = now - sub.route_wait
            if sub.route_t < 0.0:
                sub.route_t = now + sub.route_t
            if sub.route_wait > 0.0:
                # **하차해서 머무는 중이다.** 셀은 그대로이고 전환이 없다 —
                # 그게 역 주변 체류이고, 역세권 혼잡이 거기서 생긴다
                if now < sub.route_wait:
                    continue
                sub.route_wait = 0.0
                sub.route_t = now
                if sub.route_hops is not None:
                    # **내린 역에서 다시 탄다** — 순간이동이 없으므로 회차를
                    # 올리지 않아도 셀이 이어진다. 다음 n 역을 새로 뽑는다
                    st = self._stations_of(sub.route)
                    self._next_hop(sub, sub.route, self._station_idx(st, sub.route_pos, rt.loop),
                                   rng=self.rng)
                    continue
                if sub.route_to >= 0:
                    # **같은 구간을 같은 방향으로 다시 간다.** 왕복이 아니다 —
                    # 한 가입자의 통행은 한 방향이다(`_assign_journeys`).
                    #
                    # 승차 칸으로 되돌리는 것은 셀의 불연속이다. 그래서 회차를
                    # 올려 **그 전에 열린 세션이 따라오지 못하게** 한다 —
                    # 따라오면 인접하지 않은 셀로 순간이동한 핸드오버가 된다.
                    sub.route_pos = sub.route_from
                    sub.trip += 1
                continue
            if now - sub.route_t < rt.dwell_sec[sub.route_pos]:
                continue
            was = rt.cells[sub.route_pos]
            sub.route_pos, sub.route_fwd = rt.step(sub.route_pos, sub.route_fwd)
            sub.route_t = now
            moved += 1
            # **TAI List 밖으로 나갔을 때만 TAU 다.** TA 경계가 아니다 —
            # MME 가 UE 에게 TA **목록**을 주고 목록 밖에 들어갈 때만 TAU 가
            # 난다(`handover.build_ta_lists` 머리말).
            #
            # `tac` 으로 판정했더니 도심에서 폭증했다 — 실측으로 신주쿠 2km
            # 안에 TAC 가 49개이고 이웃 셀 쌍의 77% 가 TA 경계를 넘는다.
            #
            # **목록이 `0`(미정)이면 판정하지 않는다.** 위치를 몰라 묶지 못한
            # 셀이고, 경계를 지어내지 않는다(불변규칙 12·17).
            now_c = rt.cells[sub.route_pos]
            if (now_c is not was and was.ta_list and now_c.ta_list
                    and now_c.ta_list != was.ta_list):
                self.tau_events.append((i, was, now_c))
            if sub.route_to >= 0 and sub.route_pos == sub.route_to:
                a, b = self.off_sec
                sub.route_wait = now + self.rng.randint(a, b)
        return moved

    # -- 이동 상태 이어 받기 (2026-11-23) -------------------------------------
    #
    # gen 을 다시 띄우면 걷는 사람·노선 탑승자가 기동 배치(`seat_walkers`·`seat_routes`)로 돌아간다. 미리 걷기
    # (`_warm_walkers` 180분)는 며칠 돌던 분포를 되살리지 못한다 — 11-14 05:17 재시작 뒤 머무는 걷는 사람 33명에게서
    # 통화가 나오던 외곽 셀(184701-84)이 47분 무호였고 그것이 지진(F-329) 근거에 섞였다(야간-보고-1114 §3). 그래서
    # **종료할 때 한 번** 움직이는 몫만 파일로 남기고(`mobility_state`) 기동 때 그대로 되돌린다(`restore_mobility`).
    # 덤프가 없으면(강제 종료·크래시) 최근 5분 통계의 마지막 셀로 앉힌다(`seat_from_cells`).
    # 기동 배치가 같아야 되돌릴 수 있다 — 셀·노선·가입자·씨앗이 같은지 지문(`mobility_fingerprint`)으로 본다.

    #: 가입자마다 남기는 칸 — 기동 배치가 정하는 것(노선 번호·걷기 여부)은 지문이 지킨다
    _MOB_FIELDS = ("route_pos", "route_fwd", "route_t", "route_to", "route_from", "trip", "route_wait",
                   "walk_t", "walk_dwell")

    def mobility_fingerprint(self) -> str:
        """기동 배치의 지문 — 셀 목록·노선 칸·가입자(IMSI)·걷기/노선 씨앗·걷는 사람 몫. 하나라도 다르면 이어 받지 않는다"""
        import hashlib
        h = hashlib.blake2b(digest_size=16)
        for part in ([c.cell_key for c in self.cells],
                     [[c.cell_key for c in rt.cells] for rt in self.routes],
                     [s.imsi for s in self.subs],
                     [getattr(self, "_walk_base", 0), getattr(self, "_route_base", 0), list(self.walk_sec)],
                     [s.route for s in self.subs], self._walkers):
            h.update(repr(part).encode())
            h.update(b"\x1e")
        return h.hexdigest()

    def mobility_state(self) -> dict:
        """움직이는 가입자(노선·걷기)의 지금 상태 — JSON 으로 쓸 수 있는 모양. 고정 가입자는 싣지 않는다"""
        subs = {}
        for i, sub in enumerate(self.subs):
            if sub.route < 0 and sub.walk_cell is None:
                continue
            row = [getattr(sub, f) for f in self._MOB_FIELDS]
            row.append(None if sub.walk_cell is None else sub.walk_cell.cell_key)
            row.append(list(sub.route_hops) if sub.route_hops is not None else None)
            subs[sub.imsi] = row
        return {"fingerprint": self.mobility_fingerprint(), "fields": [*self._MOB_FIELDS, "walk_cell", "route_hops"],
                "subs": subs, "walk_n": {self.subs[i].imsi: n for i, n in self._walk_n.items()}}

    def restore_mobility(self, state: dict) -> tuple[bool, str]:
        """`mobility_state` 를 되돌린다 — ``(되돌렸나, 이유)``. 지문이 다르거나 모양이 틀리면 아무것도 바꾸지 않는다"""
        if not isinstance(state, dict) or state.get("fingerprint") != self.mobility_fingerprint():
            return False, "기동 배치가 다르다(셀·노선·가입자·씨앗 중 하나가 바뀜)"
        if list(state.get("fields") or ()) != [*self._MOB_FIELDS, "walk_cell", "route_hops"]:
            return False, "저장 형식이 다르다"
        by_key = {c.cell_key: c for c in self.cells}
        idx = self.sub_by_imsi
        todo = []
        for imsi, row in (state.get("subs") or {}).items():
            i = idx.get(imsi)
            if i is None or len(row) != len(self._MOB_FIELDS) + 2:
                return False, f"가입자 {imsi!r} 를 되돌릴 수 없다"
            wc = row[len(self._MOB_FIELDS)]
            if wc is not None and wc not in by_key:
                return False, f"셀 {wc!r} 이 셀 목록에 없다"
            todo.append((i, row, None if wc is None else by_key[wc]))
        # 다 읽은 뒤에 쓴다 — 중간에 멈추면 반쯤 되돌린 상태가 남는다
        for i, row, cell in todo:
            sub = self.subs[i]
            for f, v in zip(self._MOB_FIELDS, row):
                setattr(sub, f, v)
            if sub.walk_cell is not None and cell is not None:
                sub.walk_cell = cell
            hops = row[len(self._MOB_FIELDS) + 1]
            sub.route_hops = tuple(hops) if hops is not None else None
        self._walk_n = {idx[k]: int(n) for k, n in (state.get("walk_n") or {}).items() if k in idx}
        # 미리 걷기는 하지 않는다 — 이어 받은 위치가 이미 평시 분포다
        self.walk_warmup_stats = {"minutes": 0, "walkers": len(self._walkers), "moves": 0, "sec": 0.0,
                                  "restored": len(todo)}
        return True, f"가입자 {len(todo):,}명 위치를 이어 받음"

    def seat_from_cells(self, last: dict[str, tuple[str, bool]]) -> int:
        """덤프가 없을 때 최근 통계의 **마지막 셀·이동 여부**(``IMSI → (cell_key, moving)``)로 앉힌다 (2026-11-23 사용자).

        * 걷는 사람 — 그 셀에 앉힌다.
        * 노선 탑승자 — 여정 위에 그 셀이 있을 때만 그 칸에 앉힌다. 그 분에 셀을 옮겼으면(이동 중) 하차 대기를 푼다.
        * 셀 목록·여정에 없는 셀이면 기동 배치 그대로다.

        앉힌 걷는 사람은 미리 걷기(`_warm_walkers`)에서 뺀다 — 걸리면 되살린 위치가 흩어진다. 반환은 앉힌 사람 수다.
        """
        by_key = self.cell_by_key
        seated_w: set[int] = set()
        n = 0
        for i, sub in enumerate(self.subs):
            got = last.get(sub.imsi)
            cell = by_key.get(got[0]) if got else None
            if cell is None:
                continue
            if sub.route < 0:
                if sub.walk_cell is not None:
                    sub.walk_cell = cell
                    seated_w.add(i)
                    n += 1
                continue
            rt = self.routes[sub.route]
            pos = next((p for p in self._journey_cells(sub, rt) if rt.cells[p] is cell), None)
            if pos is None:
                continue
            sub.route_pos = pos
            if got[1] or pos not in rt.station_pos.values():
                # 역이 아닌 칸이면 머무는 중일 수 없다 — 타고 있는 중으로 둔다(`_station_idx` 머리말)
                sub.route_wait = 0.0
            n += 1
        if seated_w:
            self._warm_skip = seated_w
        return n

    @staticmethod
    def _journey_cells(sub: Subscriber, rt) -> list[int]:
        """그 가입자 여정이 지나는 칸 — 승차 칸에서 방향대로 하차 칸까지. 여정이 없으면 노선 전체"""
        if sub.route_to < 0 or sub.route_from < 0:
            return list(range(len(rt)))
        out, p, fwd = [sub.route_from], sub.route_from, sub.route_fwd
        for _ in range(2 * len(rt)):
            if p == sub.route_to:
                break
            p, fwd = rt.step(p, fwd)
            out.append(p)
        return out

    def cell_of(self, sub: Subscriber) -> Cell | None:
        """이동 가입자의 **현재 위치 셀**. 고정 가입자는 `None`."""
        if sub.route < 0:
            return sub.walk_cell
        return self.routes[sub.route].cells[sub.route_pos]

    def seat_walkers(self, share: float, rng, dwell: tuple[int, int] | None = None) -> None:
        """노선에 타지 않은 가입자 중 `share` 를 **그냥 이동** 그룹에 넣는다.

        출발 셀은 고정 호와 같은 가중 추첨(`_pick_cell`)이다 — 걷는 사람이
        사는 곳의 분포가 따로 정해져 있지 않으므로 호 분포를 따른다. 머무는
        시간과 출발 시차를 흩는다 — 전원이 같은 분에 움직이면 노선의
        단체 행진과 같은 파도가 된다.

        `seat_routes` **뒤에** 부른다 — 노선 탑승자는 건너뛴다.
        """
        if dwell:
            self.walk_sec = (int(dwell[0]), int(dwell[1]))
        a, b = self.walk_sec
        self._walkers = []
        # 출발 셀은 **셀 키 링**(호 추첨과 같은 가중 `_base_weights`), 탈지·체류·시차는 **가입자마다 자기 난수**다
        # (2026-11-17 · 위 「셀 키로 정하는 배치」). 예전 `_pick_cell` 은 공용 난수 × 누적 가중 순번이라 셀이
        # 하나만 바뀌어도 걷는 사람 전원의 출발 셀이 바뀌었다
        base = rng.getrandbits(64)
        self._walk_base = base
        self._walk_n = {}
        ring = CellRing(self.cells, self._base_weights(), f"walk:{base}")
        for i, sub in enumerate(self.subs):
            sub.walk_cell = None
            r = _keyed_rng(base, "walker", i)
            if sub.route >= 0 or share <= 0.0 or r.random() >= share:
                continue
            sub.walk_cell = self.cells[ring.pick(i)]
            sub.walk_dwell = float(r.randint(a, b))
            sub.walk_t = -r.random() * sub.walk_dwell
            self._walkers.append(i)
        self._fixed = [i for i, s in enumerate(self.subs)
                       if s.route < 0 and s.walk_cell is None]

    def _warm_walkers(self, now: float) -> None:
        """기동 때 걷는 사람을 **XDR 없이 미리 걷게** 해 평시 분포에 놓는다 (2026-11-03 사용자 결정).

        `seat_walkers` 는 출발 셀을 고정 호와 같은 가중 추첨으로 정한다 — 그 순간
        걷는 사람이 고가중 셀에 몰린다. 평시에는 `_advance_walkers` 가 이웃 eNB 로
        퍼뜨려 저가중 외곽 셀의 호 대부분이 그 몫인데, 재시작하면 그 확산이 사라져
        외곽 셀 수십 개가 몇 시간 "호 급감"이 된다(16:52 재시작: 0호 23셀 · 80%↓ 186셀,
        대조 0 · 14 — 히나 실측). graphio 가 그것을 D4 C-01 로 잡았다(F-86).

        **이동 규칙을 그대로 쓴다** — 같은 함수(`_advance_walkers`)를 지난
        `walk_warmup_min` 분의 매 분 시각으로 부른다. 그래서 걷는 속도의 시간대
        배율(`walk_pace`)도 그 시각대로 걸린다. 레코드를 만들지 않고, 그 사이 TAU 는
        버린다(지나간 시각의 절차다). 난수는 따로 쓴다 — 본 생성의 난수 흐름을
        미리 걷기 길이에 따라 바꾸지 않으려는 것이다.
        """
        import time as _time

        t0 = _time.monotonic()
        keep, self.rng = self.rng, random.Random(self.rng.random())
        # 통계 위치로 앉힌 사람(`seat_from_cells`)은 걷지 않는다 — 되살린 위치가 흩어진다
        skip = getattr(self, "_warm_skip", None) or set()
        walkers = self._walkers
        if skip:
            self._walkers = [i for i in walkers if i not in skip]
        moved = 0
        try:
            start = now - 60.0 * self.walk_warmup_min
            for k in range(self.walk_warmup_min):
                moved += self._advance_walkers(start + 60.0 * k)
        finally:
            self.rng = keep
            self._walkers = walkers
            self.tau_events.clear()
        self.walk_warmup_stats = {"minutes": self.walk_warmup_min, "walkers": len(self._walkers),
                                  "moves": moved, "sec": round(_time.monotonic() - t0, 2), "skipped": len(skip)}

    def _advance_walkers(self, now: float) -> int:
        """머문 시간이 지난 걷는 사람을 **이웃 eNB 의 셀**로 옮긴다.

        상대는 핸드오버 토폴로지(`ho_topo`)의 이웃이다 — 같은 모듈이 C-Plane
        전환과 U-Plane 세션 전환을 고르므로, 걷는 사람의 이동이 그 두 쪽과
        같은 이웃 관계를 따른다. 이웃이 없으면 그 자리에 머문다.
        TA 목록이 바뀌면 TAU 를 낸다 — 노선과 같은 규칙이다.
        """
        topo = getattr(self, "ho_topo", None)
        if topo is None or not self._walkers:
            return 0
        a, b = self.walk_sec
        # **걷는 속도는 그 시각의 "그냥 이동" 몫에 비례한다.** 새벽에 낮과
        # 같은 속도로 걸으면 아무도 통화하지 않는 시각에 TAU 만 분당 300건이
        # 났다(실측). 몫이 가장 큰 시각이 기준 속도다
        pace = self.groups.walk_pace(self.curve_time(now)) if self.groups is not None else 1.0
        moved = 0
        for i in self._walkers:
            sub = self.subs[i]
            if sub.walk_t < 0.0:
                sub.walk_t = now + sub.walk_t
            if now - sub.walk_t < sub.walk_dwell:
                continue
            was = sub.walk_cell
            pool = topo.inter.get(was.cell_key) or topo.intra.get(was.cell_key) or ()
            sub.walk_t = now
            # **한 걸음마다 그 사람·그 걸음 번호의 난수**(2026-11-17). 공용 난수면 어느 셀의 이웃 수가 바뀌는 것만으로
            # 그 뒤 모든 사람의 걸음이 달라져, 미리 걷기(`_warm_walkers` 180분)가 끝나면 전원이 다른 곳에 있었다
            step = self._walk_n.get(i, 0)
            self._walk_n[i] = step + 1
            r = _keyed_rng(self._walk_base, "step", i, step)
            sub.walk_dwell = float(r.randint(a, b))
            if not pool or r.random() >= pace:
                continue
            now_c = pool[r.randrange(len(pool))]
            sub.walk_cell = now_c
            moved += 1
            if (was.ta_list and now_c.ta_list and now_c.ta_list != was.ta_list):
                self.tau_events.append((i, was, now_c))
        return moved

    def pick_walker(self):
        """걷는 사람 하나와 그 위치 셀. 없으면 `None`."""
        if not self._walkers:
            return None
        sub = self.subs[self._walkers[self.rng.randrange(len(self._walkers))]]
        return sub, sub.walk_cell

    def pick_mobile(self):
        """이동 가입자 하나와 그 위치 셀. 태운 가입자가 없으면 `None`.

        호 생성이 **셀을 먼저 고르고 가입자를 나중에** 고르는 구조라
        (`_pick_cell` → `_sub_for`), 이동 가입자는 그 순서를 뒤집어야 한다 —
        그 사람이 지금 **어디 있는지**가 먼저다.
        """
        if not self._mobile:
            return None
        sub = self.subs[self._mobile[self.rng.randrange(len(self._mobile))]]
        return sub, self.routes[sub.route].cells[sub.route_pos]

    def tau_rec(self, ts, slot_start: float, sub: Subscriber,
                src: "Cell", dst: "Cell"):
        """TAC 경계를 넘은 단말의 **Tracking Area Update** 레코드.

        `_lte_call` 을 복사하지 않고 그것을 불러 쓴 뒤 갈아 끼운다 — 복사하면
        154필드 중 한쪽만 고쳐지는 자리가 생긴다. 바꾸는 것은 **가입자·셀·
        절차**뿐이다.

        `call_type` 은 호출부가 `_coerce(force_call_type=...)` 로 지켜야 한다 —
        `_coerce` 가 실측 분포로 덮기 때문이다. 여기서 세워도 거기서 지워진다.

        **`old_call_Last_TAC` 에 떠난 TAC 를 적는다.** TAU 가 왜 일어났는지는
        그 값과 `interval_First_TAC` 의 차이로만 읽힌다 — 같은 값이면
        "TA 가 안 바뀌었는데 TAU 를 했다"가 된다.
        """
        rec, _cell = self._lte_call(ts, slot_start, cap="skip")   # 셀은 아래에서 dst 로 갈아 끼운다 — 상한에 세지 않는다
        self._common_user(rec, sub)
        # **5G 필드도 당사자 것으로 바꾼다.** `_lte_call` 이 임의의 다른
        # 가입자 X 로 레코드를 만들고 `_common_user` 가 신원만 바꾸므로,
        # 두면 X 의 `ue_dcnr`·NR 연결 시각이 남는다 — 같은 IMSI 가 호마다
        # 다른 5G 능력을 가진 원인이었다(히나 실측 2026-11-02: TAU 6,809행)
        rec.set("ue_dcnr", self._ue_dcnr(sub))
        if rec.get("initial_nr_conn_time") and sub.dcnr != "1":
            rec.set("initial_nr_conn_time", self.templates["lte_call"][
                self.index["lte_call"]["initial_nr_conn_time"]])
        # 새 TA 에서 수행한다 — 셀은 전환 **후**다
        rec.set("First_eNB_ID", dst.enb_id)
        rec.set("First_Cell_ID", dst.cell_id)
        rec.set("First_eNB_VLAN_ID", dst.vlan_id)
        rec.set("First_eNB_PLMN", dst.plmn)
        rec.set("Last_eNB_ID", dst.enb_id)
        rec.set("Last_Cell_ID", dst.cell_id)
        rec.set("Last_eNB_VLAN_ID", dst.vlan_id)
        rec.set("Last_eNB_PLMN", dst.plmn)
        rec.set("interval_First_eNB_ID", dst.enb_id)
        rec.set("interval_First_Cell_ID", dst.cell_id)
        rec.set("interval_First_eNB_C_UID", dst.c_uid)
        rec.set("interval_First_TAC", dst.tac)
        rec.set("interval_First_eNB_VLAN_ID", dst.vlan_id)
        rec.set("interval_First_eNB_PLMN", dst.plmn)
        rec.set("MME_ID", dst.mme_id)
        rec.set("SGW_ID", dst.sgw_id)
        rec.set("PGW_ID", dst.pgw_id)
        rec.set("ims_PGW_ID", dst.ims_pgw_id)
        # 떠난 TA — TAU 의 사유다
        rec.set("old_call_Last_eNB_ID", src.enb_id)
        rec.set("old_call_Last_Cell_ID", src.cell_id)
        rec.set("old_call_Last_TAC", src.tac)
        rec.set("old_call_Last_eNB_PLMN", src.plmn)
        return rec, dst

    def app_book_for(self, cell: Cell) -> AppBook:
        """이 셀의 세션이 쓸 사전 — 장애 대상 셀이면 비중을 바꾼 사본."""
        for keys, book in self.app_boosts:
            if keys is None or cell.cell_key in keys:
                return book
        # 시간대로 조금 움직인 사전(12-14 검토표 ④ · `app_book_at`) — 없으면 원본
        return self.__dict__.get("_app_book_now") or self.app_book

    def app_book_at(self, minute) -> AppBook:
        """이 분의 앱 사전 — 시간대마다 그룹 비중을 조금 움직인 사본(12-14 검토표 ④ · `realism.app_hour_factor` · 밤 동영상 ·
        낮 결제 …). 시간마다 한 번 만든다. 장애가 대상 앱을 더 자주 고르는 사전(`app_boosts`)도 이것을 바탕으로 한다.
        꺼져 있거나 사전이 비면 원본 그대로"""
        from . import realism
        book = self.app_book
        if not realism.active() or not book:
            self.__dict__["_app_book_now"] = None
            return book
        h = self.curve_time(minute).hour
        key = (id(book), h)
        if self.__dict__.get("_app_book_key") != key:
            self.__dict__["_app_book_key"] = key
            self.__dict__["_app_book_now"] = book.boosted(lambda a, h=h: realism.app_hour_factor(a.group, h))
        return self.__dict__["_app_book_now"]

    def set_weight_boost(self, boost: dict[str, float] | None) -> None:
        """셀 키 → 가중 배율. **분마다 부른다** — 장애 창이 끝나면 `None`.

        `traffic_weight`·셀 마스터는 그대로 두고 추첨 누적표만 다시 만든다
        (확정대장 §3.3 "셀 마스터와 `_pick_cell` 은 손대지 않는다"). 전국 호
        수는 `_volume` 이 정하므로 그대로다 — 대상이 더 받는 만큼 나머지가
        조금씩 덜 받는다. 같은 배율이면 다시 만들지 않는다.
        """
        key = tuple(sorted(boost.items())) if boost else None
        if key == self._boost_key:
            return
        self._boost_key = key
        self._boost = dict(boost) if boost else None
        self._rebuild_cum()

    def _base_weights(self) -> list[float]:
        """셀 추첨 기본 가중 — 곡선 켬이면 셀 마스터 `traffic_weight`, 끔이면 eNB 균등."""
        return self.flat_weights if self.flat_mode else self.cell_weights

    def refresh_weights(self) -> None:
        """곡선 on/off 가 바뀌면 누적표를 다시 만든다 — 장애 배율(boost)은 그대로 얹는다."""
        self._rebuild_cum()

    def _rebuild_cum(self) -> None:
        boost = self._boost
        w = self._base_weights()
        if boost:
            w = [x * boost.get(c.cell_key, 1.0) for c, x in zip(self.cells, w)]
        self._cum = self._cumulative(w)
        if self.core_mask is not None:
            # 중심부 전용 누적표 — 외곽 셀 가중 0(`set_layout`). 장애 배율은 위와 같이 얹는다
            wc = [x if m else 0.0 for x, m in zip(w, self.core_mask)]
            self._cum_core = self._cumulative(wc) if any(wc) else None

    #: 셀당 1분 호 상한(`cellpick` 3단계 · 0 이면 끔) — 두 단계다(사용자 12-09 「상한 200 · 평시는 150 미만 · 폭주나 인원
    #: 추가되면 그때 몰리는 거」). ``normal_cap`` 은 평소 호(기본 · 추가 가입자 주기 호)의 상한, ``cell_cap`` 은 시나리오가
    #: 셀을 정해 거는 호까지 센 절대 상한이다. 150~200 사이는 장애 주입이 채우는 몫이다. ``cap_targets`` 는 셀 인덱스마다
    #: 넘길 곳(`cellpick` 배치 파일)
    cell_cap: int = 0
    normal_cap: int = 0
    #: 이 분의 복제 배수(`cli.cmd_run` 이 분마다 넣는다 · 1 = 복제 없음). 상한을 이 수로 나눈다(`_capped_cell`)
    rep_k: int = 1
    #: 배치 경로가 절차를 먼저 뽑을 때 쓰는 실측 분포 추첨(`pemdb1.Distributions.call_type`)과, 그렇게 정한 절차
    #: ``id(rec)`` → call_type. `pemdb1` 이 `_coerce` 에 그대로 넘긴다(분마다 비운다)
    ct_draw = None
    pre_ct_of: dict = {}
    #: 상한에 세지 않는 이동 절차(graphio `codes.MOBILITY_CALL_TYPES` 와 같은 번호 · `_lte_call`)
    MOBILITY_CALL_TYPES = frozenset({5, 10, 11})
    cap_targets: list[list[int]] | None = None
    #: 넘길 곳(``cap_targets``)이 다 찼을 때 덜 찬 셀 전체에서 찾는다(`_capped_cell` · 12-10 · `cell_pick.cap_spill_any`).
    #: 찾는 순서는 중심부 셀 → 외곽 셀(`_spill_order`), 분마다 앞에서부터 — 분 안에서는 세는 수가 늘기만 하므로 한 번 찬
    #: 셀로 돌아가지 않는다(가리키는 자리 ``_spill_at`` 만 앞으로 간다)
    cap_spill_any: bool = False
    _spill_order: list[int] | None = None
    _spill_at: int = 0
    #: 이 분 꺼진 eNB(문자열 ID · `pemdb1` 이 분마다 넣는다 · `fault.enb_down_timeout_flow`) — 상한 넘김이 이 eNB 의 셀로
    #: 옮겨 놓지 않는다(`_capped_cell` · `_spill_cell`). ``None`` 이면 거르지 않는다(옛 동작)
    cap_block: set[str] | None = None
    #: 이 분 몰림 계열 셀 배율(`pemdb1._boost` 가 분마다 넣는다 · `FaultCfg.crowd_all_calls`) — 없으면 None
    crowd_boost: dict | None = None
    _cap_slot: float | None = None
    _cap_count: dict[int, int] | None = None
    #: 중심부 · 외곽 배치(`cellpick` 배치 파일 · `set_layout`). ``None`` 이면 예전 추첨이다
    core_mask: list[bool] | None = None
    outer_idx: list[int] | None = None
    tau_outer_share: float = 0.0
    _cum_core: list[float] | None = None

    def set_layout(self, core_keys: set[str], tau_outer_share: float) -> None:
        """중심부 · 외곽 배치를 건다(사용자 12-09 「콜은 중심부 위주로 · 외곽 셀은 대부분 신경 쓰지 말고 · TAU 는
        50% 전체에 깔고 50% 외곽 30명 미만 셀에 골고루」). 셀 목록에 없는 키는 무시한다.

        **TAU 가 아닌 평소 호**는 중심부 셀만 추첨한다(`_cum_core` · 외곽 가중 0). 외곽에 0 이 되지는 않는다 — 이동
        · 걷는 사람이 외곽 셀에 있으면 그 자리에서 건다(궤적을 깨지 않는다). **평소 TAU** 는 ``tau_outer_share`` 만큼
        외곽 셀에서 고르게, 나머지는 고른 셀 전체에서 고르게 뽑는다(`_tau_cell`)"""
        self.core_mask = [c.cell_key in core_keys for c in self.cells]
        self.outer_idx = [i for i, m in enumerate(self.core_mask) if not m]
        self.tau_outer_share = max(0.0, min(1.0, float(tau_outer_share)))
        self._rebuild_cum()

    def _is_core(self, cell: Cell) -> bool:
        """배치의 중심부 셀인가 — 배치가 없거나 목록에 없는 셀이면 참(막지 않는다)"""
        if self.core_mask is None:
            return True
        i = self.cell_index.get(cell.cell_key)
        return True if i is None else self.core_mask[i]

    def _tau_cell(self) -> Cell:
        """평소 TAU 의 셀 — ``tau_outer_share`` 는 외곽에서, 나머지는 전체에서 고르게(`set_layout`)."""
        rng = self.rng
        if self.outer_idx and rng.random() < self.tau_outer_share:
            return self.cells[self.outer_idx[rng.randrange(len(self.outer_idx))]]
        return self.cells[rng.randrange(len(self.cells))]

    def _capped_cell(self, cell: Cell, slot_start: float, scenario: bool = False) -> Cell:
        """한 셀이 이 분에 받은 호가 상한에 닿았으면 넘길 곳 중 아직 덜 찬 첫 셀로 — 다 찼거나 넘길 곳이 없으면 그대로.

        세는 단위는 이 분(``slot_start``)에 그 셀로 간 호다 — 평소 호와 시나리오 호를 함께 센다. 평소 호는 ``normal_cap``
        (없으면 ``cell_cap``)에서, 시나리오 호(``scenario`` · 셀을 정해 부른 호)는 절대 상한 ``cell_cap`` 에서 넘긴다.
        평소 호를 먼저 다 낸 뒤 시나리오 호가 오므로(`pemdb1` 분 순서) 평시 150 위의 몫을 장애가 채운다.

        **200 을 넘는 시나리오 호는 버리지 않고 넘긴다** — 버리면 장애 쪽 호 수가 줄어 하한 · 배율이 깨지고, 넘기면
        대상 셀은 200 에 머문 채 넘친 몫이 이웃 셀에 실린다(실제 망의 부하 분산 모양). 넘길 곳이 다 찼으면 그대로 둔다
        — 셀을 지어내지도, 호를 버리지도 않는다"""
        if self._cap_slot != slot_start:
            self._cap_slot, self._cap_count = slot_start, {}
            self._spill_at = 0
        cnt = self._cap_count
        i = self.cell_index.get(cell.cell_key)
        if i is None:
            return cell
        limit = self.cell_cap if scenario or not self.normal_cap else min(self.normal_cap, self.cell_cap)
        base_limit = limit
        if not scenario and self.normal_cap and self.crowd_boost:
            # **몰림 셀은 평소 상한도 배율만큼**(`FaultCfg.crowd_all_calls` · 12-10). 늘어난 사람의 호가 평소 호로 뽑혀 150 에서
            # 옆 셀로 밀려나면 몰림이 대상 셀에 보이지 않는다. 절대 상한은 그대로다(150~200 은 장애 몫 — 위 docstring)
            b = self.crowd_boost.get(cell.cell_key, 1.0)
            if b > 1.0:
                limit = min(self.cell_cap, int(self.normal_cap * b))
        # **복제 배수로 나눈다**(12-09 케이 「서버 4배 복제는 상한을 건 뒤에 콜을 다른 셀로 옮겨 놓는다」) — 복제기는 이 분의
        # 기록을 배수만큼 펼쳐 같은 묶음의 다른 셀(묶음에 셀이 하나면 제자리 · 장애 범위도 제자리)에 놓는다. 셀 i 가 받는 것은
        # 자기 기록 1벌 + 다른 셀 기록 (배수−1)벌이라, 복제 전 상한을 「상한 ÷ 배수」로 두면 복제 뒤에도 셀마다 상한을
        # 넘지 않는다(제자리로 쌓이는 경우도 배수 × 상한/배수 = 상한). 배수 1(로컬)이면 그대로다
        k = max(1, int(getattr(self, "rep_k", 1) or 1))
        if k > 1:
            limit = max(1, limit // k)
            base_limit = max(1, base_limit // k)
        if cnt.get(i, 0) >= limit:
            targets = self.cap_targets[i] if self.cap_targets and i < len(self.cap_targets) else ()
            for j in targets:
                if cnt.get(j, 0) < limit and not _cap_blocked(self, j):
                    i = j
                    cell = self.cells[j]
                    break
            else:
                # **이웃이 다 찼으면 덜 찬 셀 전체에서**(12-10 · 조사-오판안닫힘 · 로이 답 「평시 150 미만을 복제 · 추가 콜 ·
                # 이웃 포화 뒤에도 지킨다」). 전에는 제자리에 남았다 — 서버(복제 4배 · 추가 콜)는 중심부 12구 셀만으로 평소 콜을
                # 다 받지 못해 170 이상인 셀이 평소 122개였고(최대 273), graphio 가 그것을 「셀 혼잡」으로 잡았다. 넘기는 셀의
                # 상한은 **배율을 얹지 않은 평소 상한**이다(몰림은 그 셀의 일이지 받는 셀의 일이 아니다). 그래도 다 찼으면
                # 그대로 둔다 — 셀을 지어내지도 호를 버리지도 않는다
                # **평소 콜만**이다(12-10 에스터 시험3) — 장애(시나리오) 콜까지 넘기면 장애와 무관한 셀이 200 까지 찬다.
                # 시나리오 콜은 옛 동작대로 이웃에서만 찾고, 다 찼으면 제자리다
                spill = (self._spill_cell(base_limit)
                         if getattr(self, "cap_spill_any", False) and not scenario else None)
                if spill is not None:
                    i, cell = spill, self.cells[spill]
        cnt[i] = cnt.get(i, 0) + 1
        return cell

    def _spill_cell(self, limit: int) -> int | None:
        """덜 찬 셀 하나(`cap_spill_any`) — 없거나 꺼져 있으면 None. 순서는 중심부 → 외곽(배치가 없으면 셀 목록 순서)"""
        if not self.cap_spill_any:
            return None
        if self._spill_order is None or len(self._spill_order) != len(self.cells):
            mask = self.core_mask or [True] * len(self.cells)
            r = random.Random(len(self.cells))       # 순서는 셀 목록에만 기댄다 — 재시작해도 같다
            core = [j for j, m in enumerate(mask) if m]
            outer = [j for j, m in enumerate(mask) if not m]
            r.shuffle(core)
            r.shuffle(outer)
            self._spill_order = core + outer
        cnt, order = self._cap_count, self._spill_order
        while self._spill_at < len(order):
            j = order[self._spill_at]
            # 꺼진 eNB 의 셀은 건너뛴다 — 분 안에서 꺼짐이 바뀌지 않으므로(`pemdb1` 이 분 시작에 넣는다) 가리키는 자리를 넘겨도 된다
            if cnt.get(j, 0) < limit and not _cap_blocked(self, j):
                return j
            self._spill_at += 1
        return None

    def _pick_cell(self, core: bool = False) -> Cell:
        import bisect

        cum = self._cum_core if core and self._cum_core else self._cum
        x = self.rng.random() * cum[-1]
        return self.cells[bisect.bisect_left(cum, x)]

    def _make_subscribers(self, n: int) -> list[Subscriber]:
        smp = self.samplers.get("lte_call")
        rng = random.Random(self.rng.randrange(1 << 30))
        cap_rng = random.Random(0x5A_5A + n)
        subs: list[Subscriber] = []
        # 집 셀 — 셀 키 링(고르게 · 예전 `randrange(len(cells))` 와 같은 균등 몫). 순번으로 뽑으면 셀이 하나만
        # 바뀌어도 모두의 집이 밀리고, 이 난수의 소비 개수도 셀 수에 따라 바뀌어 나이·교환국까지 흔들렸다
        # **가중은 eNB 균등**(`flat_weights` · 2026-11-22) — 머무는 셀(`home_locality`)을 켜면 셀의 호가 대부분 그 셀
        # 주민에게서 나온다. 곡선 끔(운영)의 호 추첨이 eNB 균등이라 주민도 같은 몫이어야 셀 하나짜리 eNB 의 호가 소수
        # 주민에게 몰리지 않는다. 셀 균등이던 예전 값은 머무는 셀을 끈 동안 아무도 읽지 않았다(`_subs_by_cell` 만)
        home = CellRing(self.cells, self.flat_weights, f"home:{self.seed}")
        for i in range(n):
            vendor = smp.categorical("Vendor", "100SS") if smp else "100SS"
            model = smp.categorical("Model", "A1DE") if smp else "A1DE"
            # `mcc_mnc` 를 먼저 정한다 — 규격이 `imsi_mcc_mnc_info` 를 "first 7
            # characters of imsi" 로 못 박았으므로 IMSI 가 그것에서 파생돼야
            # 한다. 거꾸로 하면 두 컬럼이 어긋나고 에러는 나지 않는다.
            # **설정이 프로파일을 이긴다.** `data/profile.json` 의
            # `imsi_mcc_mnc_info` 분포는 상용 실측이라 전부 한국 값이다 —
            # 그대로 쓰면 `plmn.home` 을 일본으로 바꿔도 가입자 IMSI 가
            # `450` 으로 나오고 **에러가 없다.** `normalize` 가 분포 모양
            # (끝 2자 = 사업자 하위 버킷)은 유지하고 앞 5자만 바꾼다.
            # 7자가 아닌 값(`""` 1.2% · `"__other__"` 0.6%)도 그쪽이
            # 대표값으로 채운다 — 빈 값이면 IMSI 를 만들 수 없다.
            mcc_mnc = self.plmn.normalize(
                smp.categorical("imsi_mcc_mnc_info", "") if smp else "")
            subs.append(
                Subscriber(
                    # 합성 평문이다 — 암호문을 만들지 않는다(`identity` 머리말).
                    # 인덱스 `i` 로 만들어 같은 seed 면 같은 식별자가 나온다.
                    imsi=synth_imsi(mcc_mnc, i),
                    mdn=synth_mdn(i, mcc_mnc),
                    imei=synth_imei(vendor, model, i),
                    # **ServiceCode 는 손대지 않는다.** 40종 암호문인데 대응하는
                    # 코드 테이블이 없어 체계를 알 수 없다 — 모르는 것을
                    # 지어내지 않는다.
                    service_code=encrypt_id(f"svc:{i % 40}", "sub"),
                    pay_code=smp.categorical("PayCode", "NA00006538") if smp else "NA00006538",
                    gender=smp.categorical("Gender", "1") if smp else "1",
                    age=f"{rng.randint(12, 88):03d}",
                    vendor=vendor,
                    model=model,
                    mcc_mnc=mcc_mnc,
                    exchange=f"{rng.randint(1000, 9999)}",
                    # **5G 능력은 단말(IMEI) 속성이다** — 0/1 만 갖는다. `-1`
                    # 은 단말이 아니라 **그 절차에 IE 가 없었다**는 호 단위
                    # 사건이다(현업 답 2026-11-02) — `_ue_dcnr` 가 호마다 정한다.
                    # 기종별 5G 규칙은 원천이 없어(`mobilemodels_100.csv` 에
                    # 그런 컬럼이 없다) 모든 단말을 같은 비율로 추첨한다.
                    # 난수원을 따로 둔다 — 다른 필드의 추첨 순서를 흔들지 않는다
                    dcnr="1" if cap_rng.random() < self.sa_device_share else "0",
                    home_cell=home.pick(i),
                )
            )
        return subs

    #: 도메인을 프로파일에서 받아야 하는 kind — 둘 다 한 Host 에 집중시킨다
    _DOMAIN_KINDS = ("external_server", "external_path_latency")
    #: 도메인이 아니라 **호스트 사이트**로 거는 kind (`j-sc-21`)
    _SITE_KINDS = ("cdn_degradation",)
    #: 결제 그룹 앱으로 거는 kind (`j-sc-22`)
    _PAY_KINDS = ("pay_dns_delay",)
    #: 게임 앱 하나로 거는 kind(`j-sc-23` · 2026-11-21 「이상 밀집 품질 저하」)
    _GAME_KINDS = ("event_crowd",)
    #: **결제·스트리밍 밖의 서비스 앱 하나**로 거는 kind(2026-11-19 · 28 ②·33). 22번(결제)·21번(스트리밍)과
    #: 대상이 겹치지 않게 그 두 그룹을 뺀다. 33 ② 는 TLS 를 TCP 위에서 보므로 TCP 앱만 고른다
    _SERVICE_KINDS = ("dns_nxdomain", "service_4xx", "service_tls_fail")
    _SERVICE_SKIP_GROUPS = frozenset({"PAY", "STREAMING"})
    #: 서비스 후보 수 — 비중 상위 몇 앱 안에서 회차마다 돌린다. 표본이 서는 큰 앱이어야 한다. **초기값**
    SERVICE_POOL = 4
    #: 업데이트 배포 서비스 kind(35번) — 앱 이름에 이 낱말이 든 앱 중 비중 상위에서 돌린다. OS·게임 패치
    #: 배포처다. **초기값**(사전에 「업데이트」 표시가 없어 이름으로 고른다)
    _UPDATE_KINDS = ("update_surge",)
    UPDATE_NAMES = ("apple", "microsoft", "nintendo", "playstation", "steam", "android")

    def _top_video_site(self) -> str:
        """http·transport **양쪽**에 나오는 동영상 등급 사이트 중 트래픽 상위.

        한쪽에만 있으면 HTTP 는 느려지는데 처리율(transport)은 그대로이거나
        그 반대가 된다 — 두 계열의 도메인 표본이 따로 뽑히기 때문이다.
        """
        from .scenarios import app_class_hit, host_site

        def weight(series: str) -> dict[str, float]:
            # `SeriesProfile.domain()` 의 Zipf 가중과 같은 식 — 실제로 뽑히는 비중
            doms = self.profiles.get(series, SeriesProfile()).domains
            out: dict[str, float] = {}
            for i, d in enumerate(doms):
                if app_class_hit(d, "VIDEO"):
                    site = host_site(d)
                    out[site] = out.get(site, 0.0) + 1.0 / (i + 1) ** 0.85
            return out

        http, tr = weight("http"), weight("transport")
        # **약한 쪽이 큰 사이트**를 고른다 — 곱이나 합으로 고르면 한쪽에만
        # 큰 사이트가 이겨 다른 계열의 표본이 비는 처음 문제가 돌아온다
        both = {k: min(http[k], tr[k]) for k in http if k in tr}
        pick = both or http
        return max(pick, key=pick.get) if pick else "cdn"
    #: APN 을 프로파일에서 받아야 하는 kind.
    #:
    #: **상위 트래픽 APN 을 고른다**(V3 §SC-19 권장안). 그래야 그 APN 의 실패가
    #: `C-02 CELL/SGG` 를 임계 아래로 끌어내려 Incident 가 생기고, 그 위에서
    #: `R-07` 이 APN 을 지목한다 — APN 축 `DetectSpec` 을 새로 만들지 않아도
    #: 된다. 꼬리 APN 을 고르면 희석되어 **Incident 가 아예 생기지 않는다.**
    _APN_KINDS = ("apn_pdn_failure", "change_suspected")

    def _bind_scenario_targets(self) -> None:
        """프로파일에 의존하는 시나리오 대상(도메인·기종·APN)을 실제 값으로 채운다."""
        for sc in self.scenarios:
            if sc.kind in self._SITE_KINDS and not (sc.target.domain or sc.target.app_id):
                # 사전이 있으면 **스트리밍 그룹에서 비중이 가장 큰 앱**이다 —
                # 원래 요구("특정 App_IP 대역")에 가장 가까운 단위
                a = self.app_book.first_of("STREAMING") if self.app_book else None
                if a is not None:
                    sc.target.app_id, sc.target.app_group = a.idx, a.group
                else:
                    sc.target.domain = self._top_video_site()
            if sc.kind in self._GAME_KINDS and not sc.target.app_id and self.app_book:
                # **23번 — 게임 그룹에서 비중이 가장 큰 TCP 앱**(2026-11-21). TCP 인 것은 정체의 증거(수신 창 닫힘)가
                # TCP 에만 있기 때문이다 — UDP 세션은 그 칸을 비운다(`session._plan`). TCP 게임이 없으면 그룹 1위다
                game = [x for x in self.app_book.apps if x.group == "GAME"]
                a = max([x for x in game if x.protocol == "6"] or game, key=lambda x: x.weight, default=None)
                if a is not None:
                    sc.target.app_id, sc.target.app_group = a.idx, a.group
            if sc.kind in self._GAME_KINDS and sc.target.app_id and self.app_book:
                # 대상 앱의 원래 몫 — 행사장 배율(`scenarios._event_app_load`)이 사람 몫으로 푼다
                tot = sum(x.weight for x in self.app_book.apps)
                w = sum(x.weight for x in self.app_book.apps if x.idx == sc.target.app_id)
                sc._app_share = (w / tot) if tot > 0 else None
            if sc.kind in self._PAY_KINDS and not sc.target.app_hosts and self.app_book:
                hosts = self.app_book.domains_of("PAY")
                if hosts:
                    sc.target.app_group, sc.target.app_hosts = "PAY", hosts
            if sc.kind in self._DOMAIN_KINDS and not sc.target.domain and self.app_book:
                # **사전이 있으면 사전의 도메인이다** — 세션이 사전의 앱으로만
                # 나가므로 프로파일 도메인(한국 실측)은 레코드에 한 건도 없다.
                # 거기서 고르면 주입해도 아무 일이 없고 에러도 없다
                # **기대 트래픽 1위 도메인**이다 (2026-10-30). 전에는 비중 상위
                # 행 4개 중 하나를 무작위로 골랐다. 사전의 `weight` 는 엔드포인트
                # **한 행**의 비중이고 그 행의 도메인들이 나눠 가지므로, 행 순위는
                # 도메인 트래픽 순위가 아니다 — SC-06b 가 분당 ~20건짜리
                # `facebook.com` 을 골라 탐지 표본(`U-27 min_denom=60`)에 못 미쳐
                # 미탐지가 났다(같은 시각 google 은 113~150건). 아래 주석의
                # "상위 트래픽 도메인이어야 분모가 확보된다"가 원래 의도다.
                dom = self._top_traffic_domain()
                if dom:
                    sc.target.domain = dom
            if sc.kind in self._DOMAIN_KINDS and not sc.target.domain:
                doms = self.profiles.get("http", SeriesProfile()).domains
                # 상위 트래픽 도메인이어야 도메인 차원 탐지의 분모가 확보된다.
                # 프로파일은 이미 트래픽 순이므로 1위로 고정한다(무작위 금지 —
                # 위 사전 경로와 같은 이유)
                sc.target.domain = doms[0] if doms else "cdn.example.com"
            if sc.kind == "ue_model" and sc.target.vendor_model is None:
                cnt: dict[tuple[str, str], int] = {}
                for s in self.subs:
                    if s.vendor and s.model:
                        cnt[(s.vendor, s.model)] = cnt.get((s.vendor, s.model), 0) + 1
                if cnt:
                    ranked = [vm for vm, _n in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))]
                    # 실시간 주입이면 3위부터 `UE_MODEL_POOL` 개를 돌린다(2026-11-08 · 8번 F-195 와 26번
                    # F-145 가 둘 다 `100SS/A3VU`). 3위부터인 것은 지금 기준(`ranked[2]`)을 지킨 것이다 —
                    # 표본이 넉넉한 상위 기종이다. 기록이 없으면(배치) 지금처럼 3위다
                    pool = ranked[2:2 + self.UE_MODEL_POOL] or ranked[-1:]
                    sc.target.vendor_model = self._rotate_pick(
                        sc, "ue_model", pool, lambda vm: f"UE:{vm[0]}/{vm[1]}") or pool[0]
            if sc.kind in self._SERVICE_KINDS and not sc.target.app_id and self.app_book:
                tcp = sc.kind == "service_tls_fail"
                pool = self._service_pool(tcp)
                a = (self._rotate_pick(sc, "service", pool, lambda x: f"APP:{x.idx}")
                     if pool else None) or (pool[0] if pool else None)
                if a is not None:
                    sc.target.app_id, sc.target.app_group = a.idx, a.group
            if sc.kind in self._UPDATE_KINDS and not sc.target.app_id and self.app_book:
                pool = self._update_pool()
                a = (self._rotate_pick(sc, "update", pool, lambda x: f"APP:{x.idx}")
                     if pool else None) or (pool[0] if pool else None)
                if a is not None:
                    sc.target.app_id, sc.target.app_group = a.idx, a.group
            if sc.kind in self._APN_KINDS and sc.target.apn is None:
                pool = self._apn_pool_top()
                if sc.kind == "apn_pdn_failure":
                    # **29번은 데이터 APN 만**(2026-11-19 사용자 결정) — IMS(음성) APN 은 20번의 자리다
                    pool = [a for a in pool if "ims" not in a.lower()]
                    # **스마트폰 기본 인터넷 APN(spモード)도 뺀다**(2026-11-26 검수 · 사용자 승인). 17번은 「특정 서비스망만
                    # 안 되고 인터넷은 정상」인데, 기본 APN 이 뽑히면 대부분의 사용자가 인터넷이 끊긴다(F-592 영향 3.4만 명).
                    # 남는 후보가 없으면 전처럼 둔다 — 주입이 성립하지 않는 것보다 낫다
                    pool = [a for a in pool if not _is_default_internet_apn(a)] or pool
                sc.target.apn = (self._rotate_pick(sc, "apn", pool, lambda a: f"APN:{a}")
                                 if pool else None) or (pool[0] if pool and sc.kind == "apn_pdn_failure"
                                                        else self._top_apn())

    def _service_pool(self, tcp_only: bool = False) -> list:
        """28 ②·33 의 후보 — 결제·스트리밍 밖에서 **비중 상위 앱**(`SERVICE_POOL` 개)."""
        apps = [a for a in self.app_book.apps
                if a.group not in self._SERVICE_SKIP_GROUPS and (not tcp_only or a.protocol != "17")]
        agg: dict[str, tuple[float, object]] = {}
        for a in apps:                      # 엔드포인트 여러 행 = 앱 하나 — 비중을 더한다
            w, first = agg.get(a.idx, (0.0, a))
            agg[a.idx] = (w + a.weight, first)
        ranked = sorted(agg.values(), key=lambda t: (-t[0], t[1].idx))
        return [a for _w, a in ranked[:self.SERVICE_POOL]]

    def _update_pool(self) -> list:
        """35번 후보 — 이름에 `UPDATE_NAMES` 낱말이 든 TCP 앱, 비중 순."""
        hit = [a for a in self.app_book.apps if a.protocol != "17"
               and any(k in a.name.lower() for k in self.UPDATE_NAMES)]
        agg: dict[str, tuple[float, object]] = {}
        for a in hit:
            w, first = agg.get(a.idx, (0.0, a))
            agg[a.idx] = (w + a.weight, first)
        return [a for _w, a in sorted(agg.values(), key=lambda t: (-t[0], t[1].idx))[:self.SERVICE_POOL]]

    def _top_traffic_domain(self) -> str | None:
        """사전에서 **기대 트래픽이 가장 큰 대표 도메인**.

        각 행의 비중을 그 행 도메인 수로 나눠(호스트는 행 안에서 균등 추첨 —
        `App.host`) 도메인별로 더한다. 후보는 행의 대표 도메인(`domains[0]`)이고,
        후보의 트래픽은 **주입 판정과 같은 부분 문자열 규칙**(`scenarios._domain_hit`
        — `target in host`)으로 센다. 그래야 고른 값이 실제로 걸리는 양과 맞는다.
        """
        share: dict[str, float] = {}
        for a in self.app_book.apps:
            for d in a.domains:
                share[d.lower()] = share.get(d.lower(), 0.0) + a.weight / len(a.domains)
        cand = {a.domains[0].lower() for a in self.app_book.apps if a.domains}
        if not cand:
            return None
        hit = {c: sum(w for h, w in share.items() if c in h) for c in cand}
        return max(sorted(hit), key=lambda c: hit[c])

    #: 기종 자동 대상 후보 수 — 기종 순위 3위부터. 초기값
    UE_MODEL_POOL = 5

    def _rotate_pick(self, sc, group: str, cands: list, keyf):
        """실시간 주입의 자동 대상 순환 — `faults.TargetHistory` 가 있을 때만(2026-11-08).

        앞선 회차가 쓴 후보를 뒤로 미룬다. 같은 회차는 같은 값이다(rng 를 회차 번호로 시드). 기록이
        없으면 None — 호출부가 지금 규칙으로 고른다. 판정에는 쓰지 않는다
        """
        from . import faults as F

        hist = getattr(self, "target_history", None)
        fid = str(sc.id)[2:] if str(sc.id).startswith("F-") else ""
        if hist is None or not fid.isdigit() or not cands:
            return None
        used = hist.used(group, int(fid))
        pick = F._rotating(cands, lambda c: F.target_key([keyf(c)]), used,
                           random.Random(f"{sc.id}:{group}"))
        if pick is not None:
            hist.record(int(fid), group, F.target_key([keyf(pick)]))
        return pick

    def _apn_pool_top(self) -> list[str]:
        """`_top_apn` 과 같은 후보(트래픽 상위 3) — 순환이 그 안에서 돈다."""
        pool = getattr(self, "apn_pool", None)
        if pool:
            return list(pool[:3])
        return list((self.profiles.get("lte_call", SeriesProfile()).extras.get("apn_top") or [])[:3])

    def _top_apn(self) -> str | None:
        """트래픽 상위 3위 안의 APN 하나.

        **프로파일이 아니라 `apn_pool` 을 본다**(있으면). 상용 경로는
        `pemdb1._coerce` 가 `Distributions.apn()` 으로 APN 을 덮으므로
        프로파일 분포와 레코드의 분포가 다르다 — 프로파일에서 고르면 그 APN 이
        레코드에 **한 건도 없을 수 있고**, 그러면 주입이 성립하지 않는다.
        """
        pool = getattr(self, "apn_pool", None)
        if pool:
            return pool[self.rng.randrange(min(3, len(pool)))]
        apns = self.profiles.get("lte_call", SeriesProfile()).extras.get("apn_top")
        if apns:
            return apns[self.rng.randrange(min(3, len(apns)))]
        return None

    # -- volume ----------------------------------------------------------

    def _volume(self, series: str, ts: datetime) -> int:
        base = self.rates.get(series, 0)
        if not base:
            return 0
        factor = diurnal_factor(self.curve_time(ts).hour, series) if self.diurnal else 1.0
        factor *= 1.0 + self.rng.uniform(-0.06, 0.06)
        return max(0, int(base * factor))

    def _traffic_scale(self, series: str, ts: datetime) -> float:
        """**세션당** 트래픽 크기 배율.

        세션 모델(2026-10-14) 이후 이 곡선은 곱해지는 자리가 셋 중 하나다 —
        호 수(`lte_call`) × 호당 세션 수(`uplane_sessions`) × 여기. 셋의 곱이
        총 트래픽 4배를 만든다(`DIURNAL_WEIGHT` 주석). 전에는 개수(`_volume`)와
        여기 둘뿐이라 제곱이었다.

        **C-Plane 에는 적용하지 않는다.** U-Plane 전용이고, `lte_call` 의
        측정값은 지속시간·메시지 수라 바이트가 아니다.
        """
        if not self.diurnal:
            return 1.0
        # 분 단위 흔들림은 개수 쪽에만 준다. 크기까지 흔들면 같은 분의 처리율이
        # 이유 없이 출렁여 변화점 탐지(D2)가 그것을 집는다.
        return diurnal_factor(self.curve_time(ts).hour, series)

    # -- record builders -------------------------------------------------

    def _sub_for(self, cell_idx: int) -> Subscriber:
        """그 셀에 사는 가입자 하나. 없으면 전체에서 뽑는다.

        **꼬리는 `주변 셀`이다 — 전국이 아니다**(2026-10-27 사람 결정).
        전부 home 으로 묶으면 셀마다 가입자 집합이 완전히 갈려 "옆 셀에서도
        통신한다"가 사라진다. 그래서 28% 는 다른 사람을 뽑는데, 그 사람도
        **이 셀 주변에 사는 사람**이어야 한다.

        전에는 그 자리가 전체 균일 추첨이었다. 그러면 한 가입자가 60분에
        서로 다른 셀 9개에 나타나고(home 적중률은 99% 인데도) 그중 대부분이
        **전국에 흩어진 셀**이다 — 노선을 타지 않는 사람의 이동은 그런
        모양이 아니다. 장비가 옮겨 가는 것이 아니면 **그 셀 또는 그 주변**에
        있어야 한다.

        주변은 `handover.Topology` 가 안다 — 전환 상대를 고르는 데 쓰는 그
        관계를 그대로 쓴다. 두 벌로 두면 "전환은 되는데 그 셀에 사는 사람이
        없다"가 생긴다.

        **`_lte_call` 이 이것을 부른다**(2026-10-27). 그 전에는 전체 균일
        추첨이었고 이 함수가 죽은 코드였다 — 근거는 호출부 주석.
        """
        rng = self.rng
        pool = self._subs_by_cell.get(cell_idx)
        if pool and rng.random() < self.home_stay_share:
            return self.subs[rng.choice(pool)]
        # 주변은 **셀을 먼저 고르고 그 셀 주민**이다(2026-11-22). 전에는 반경 안 주민 전부를 셀마다 목록으로 들고
        # 있었다(`_near_subs`) — 도쿄 도심은 1km 에 셀 250개라 가입자 4.5만이면 셀당 1,600명 × 6,900셀이고, 반경
        # 10km 면 셀마다 거의 전원이라 수억 칸이 됐다. 주민이 없는 셀을 고르면 몇 번 다시 고른다
        near = self.near_cells(cell_idx)
        for _ in range(4 if near else 0):
            mine = self._subs_by_cell.get(near[rng.randrange(len(near))])
            if mine:
                return self.subs[rng.choice(mine)]
        # **주변에 없으면 그 셀 사람으로 되돌린다.** 꼬리를 뽑으려다 전국에서
        # 뽑으면 지역성이 거기서 깨진다 — 실측에서 그 경로가 home 에서
        # 90km 떨어진 셀까지 만들었다.
        if pool:
            return self.subs[rng.choice(pool)]
        # **그 셀에 아무도 살지 않는다.** 셀 수가 가입자 수에 비해 많으면
        # 일어난다(실측 348셀 중 1개). 전에는 여기서 전체 추첨이었고, 그
        # 한 셀 때문에 **제주 가입자가 서울 셀에 나타났다**(471km · 관측의
        # 2.94%). 가장 가까운 주민으로 바꾼다 — 반경을 넘더라도 그것이
        # 가능한 선택 중 가장 지역적이다.
        nearest = self._nearest_subs(cell_idx)
        return self.subs[nearest[rng.randrange(len(nearest))]]

    def near_cells(self, cell_idx: int) -> list[int]:
        """반경(`home_radius_m`) 안 다른 셀의 인덱스. 한 번 구해 캐시한다(셀당 셀 수백 개 — 매 호 격자를 되짚지 않는다).

        `_sub_for` 와 추가 가입자(`pemdb1` 의 `_extra_local`)가 같은 주변을 쓴다. 두 벌이면 기존 가입자와 추가
        가입자의 「주변」이 갈린다"""
        got = self._near_cell_cache.get(cell_idx)
        if got is None:
            here = self.cells[cell_idx]
            got = [i for i in self._cells_around(cell_idx) if _dist_m(here, self.cells[i]) <= self.home_radius_m]
            self._near_cell_cache[cell_idx] = got
        return got

    def visitor(self, cell: Cell, rng) -> bool:
        """이 호가 **찾아온 사람**의 호인가 — 장애 배율(`set_weight_boost`)로 늘어난 몫이다(2026-11-22).

        머무는 셀을 켜면 셀의 호가 그 셀·주변 주민에게서 나온다. 그대로 두면 행사장·러시(23·14번 · 배율 ×3·×1.8)의
        늘어난 호가 **같은 주민이 더 자주 건 호**가 되어 사람 수가 늘지 않는다 — 몰려온 사람이 없는 군중이 된다.
        배율 ``b`` 인 셀에서 ``1 − 1/b`` 몫은 예전처럼 전체에서 뽑는다(평시 몫 ``1/b`` 만 주민이다)
        """
        b = self._boost.get(cell.cell_key, 1.0) if self._boost else 1.0
        return b > 1.0 and rng.random() < 1.0 - 1.0 / b

    def _local_sub(self, cell: Cell, ok=None) -> Subscriber | None:
        """머무는 셀(`home_locality`)의 사람 — 찾아온 몫이거나 ``ok`` 를 넘는 사람이 없으면 None(호출부의 예전 추첨)"""
        if self.visitor(cell, self.rng):
            return None
        idx = self.cell_index[cell.cell_key]
        for _ in range(4):
            sub = self._sub_for(idx)
            if ok is None or ok(sub):
                return sub
        return None

    def _nearest_subs(self, cell_idx: int) -> list[int]:
        """**가장 가까운** 주민이 있는 셀의 가입자들. 반경을 넘어도 돌려준다.

        그 셀에 아무도 살지 않을 때의 마지막 수단이다. 반경 안에 없으면
        고리를 넓혀 가며 찾으므로 **빈 목록을 돌려주지 않는다** — 돌려주면
        호출부가 전체 추첨으로 떨어지고 거기서 지역성이 깨진다.
        """
        got = self._far_cache.get(cell_idx)
        if got is not None:
            return got
        here = self.cells[cell_idx]
        best: list[int] = []
        r = self.home_radius_m
        while not best and r < 4e7:            # 지구 둘레면 더 넓힐 데가 없다
            cand = [(_dist_m(here, self.cells[i]), i)
                    for i in self._cells_around(cell_idx, r)
                    if self._subs_by_cell.get(i)]
            if cand:
                best = list(self._subs_by_cell[min(cand)[1]])
            r *= 4
        self._far_cache[cell_idx] = best or list(range(len(self.subs)))
        return self._far_cache[cell_idx]

    def _cells_around(self, cell_idx: int, radius: float | None = None):
        """반경 안의 셀 인덱스 — 격자 버킷으로 후보를 줄인다.

        **전수 비교를 피한다.** 운영 셀 마스터는 수십만 행이고(`enb_limit`
        으로 줄이지만) 셀마다 전수를 돌면 기동이 멈춘다. 격자는 한 번만
        만든다.
        """
        if self._grid is None:
            self._grid = {}
            for i, c in enumerate(self.cells):
                self._grid.setdefault(
                    (int(c.latitude / _GRID_DEG),
                     int(c.longitude / _GRID_DEG)), []).append(i)
        here = self.cells[cell_idx]
        rad = self.home_radius_m if radius is None else radius
        span = max(1, int(rad / (_GRID_DEG * 111_320.0)) + 1)
        gy = int(here.latitude / _GRID_DEG)
        gx = int(here.longitude / _GRID_DEG)
        for dy in range(-span, span + 1):
            for dx in range(-span, span + 1):
                for i in self._grid.get((gy + dy, gx + dx), ()):
                    if i != cell_idx:
                        yield i

    def _ue_dcnr(self, sub: Subscriber) -> str:
        """이 호의 `ue_dcnr` — 단말 능력(0/1)이거나 **IE 부재 `-1`**.

        `-1` 의 비율은 프로파일 그대로다(`lte_call` 의 `ue_dcnr` 분포에서
        `-1` 의 몫). 전에는 가입자 단위로 `-1/0/1` 을 뽑아 `-1` 이 단말
        속성처럼 굳었다 — 현업 답(2026-11-02)은 그것이 절차의 IE 부재다.

        **End 기록에는 `-1` 이 없다**(2026-11-05 현장 추출 1,249행). `-1` 은 Start·Interim 기록의
        값이고, 프로파일의 `-1` 약 61% 는 그 몫이다. 상용 경로는 End 만 만드므로(`end_only`) 단말
        능력을 그대로 적는다 — `-1` 을 섞으면 5G 호의 약 60% 가 N-02 분모에서 빠졌다
        """
        if self.end_only:
            return sub.dcnr
        p = self._p_dcnr_absent
        if p is None:
            smp = self.samplers.get("lte_call")
            dist = (smp.p.categorical.get("ue_dcnr") or {}) if smp else {}
            tot = sum(v for k, v in dist.items() if k != "__other__")
            p = (dist.get("-1", 0.0) / tot) if tot > 0 else 0.0
            self._p_dcnr_absent = p
        return "-1" if self.rng.random() < p else sub.dcnr

    _p_dcnr_absent: float | None = None

    def _common_user(self, rec: Rec, sub: Subscriber) -> None:
        for name, value in zip(USER_FIELDS, user_values(sub)):
            rec.set(name, value)

    def _lte_call(self, ts: datetime, slot_start: float,
                  at: tuple[Subscriber, Cell] | None = None, cap: str | None = None) -> tuple[Rec, Cell]:
        """``cap`` — 상한에서 어떻게 세나(`_capped_cell`). ``None`` 이면 셀을 정하지 않은 호는 평소 호, 정한 호는
        시나리오 호다. ``"normal"`` 은 셀을 정했어도 평소 호로 센다(추가 가입자 주기 호), ``"skip"`` 은 세지도 옮기지도
        않는다(이동 TAU · 호출부가 셀을 갈아 끼운다)"""
        smp = self.samplers["lte_call"]
        rng = self.rng
        # **이동 가입자는 순서가 뒤집힌다.** 평소에는 셀을 가중 추첨하고
        # 가입자를 따로 뽑는데, 움직이는 사람은 "지금 어디 있는지"가 먼저다.
        # 그러지 않으면 궤적이 호에 반영되지 않아 **경로를 깔아도 전환이
        # 추첨으로 돌아간다.**
        # **`at` 은 가입자와 셀을 정해서 부르는 자리다**(`j-sc-27` 재접속).
        # 정지한 셀에 있던 **그 사람**이 이웃 셀에 다시 붙어야 하므로 추첨을
        # 건너뛴다 — 다시 뽑으면 다른 가입자가 되어 "재분배" 일 뿐이다
        fixed_only = False
        flat = self.flat_mode
        plain = at is None
        if cap is None:
            cap = "normal" if plain else "scenario"
        # **배치(`set_layout`)를 걸었으면 절차를 먼저 뽑는다** — 평소 TAU 와 나머지가 셀을 다르게 고른다. 표본기 난수는
        # 따로라(`samplers`) 아래에서 뽑던 같은 값이 앞에서 나온다(`end_only` 면 그 사이에 다른 추첨이 없다)
        pre_ct = None
        layout = plain and cap != "skip" and self.core_mask is not None
        if layout:
            # 상용 경로(`pemdb1`)는 최종 절차를 실측 분포(`ct_draw`)로 정한다 — 그 값으로 뽑아 두고 `pre_ct_of` 로 넘겨
            # 같은 값을 쓰게 한다(12-09 저녁). 전에는 여기서 표본기로 뽑고 `_coerce` 가 실측 분포로 다시 뽑아, 자리를
            # 고른 절차와 기록된 절차가 따로 놀았다(외곽에 둔 「TAU」가 다른 절차로 적혔다)
            pre_ct = int(self.ct_draw() if self.ct_draw is not None else (smp.categorical("call_type", "3") or 3))
        tau_place = layout and pre_ct == 5
        if at is not None:
            got = at
        elif tau_place:
            # 평소 TAU — 이동 · 걷는 사람의 TAU 는 `tau_rec` 이 따로 낸다. 여기는 자리 배치만 한다
            got = None
            fixed_only = True
        elif flat:
            # **곡선 끔 — 그룹 없이 전원 고정** (2026-11-04 사용자 결정). 지하철·이동 몫이
            # 시간대 표를 따라 노선 셀에 몰리지 않게 한다. 셀은 eNB 균등 추첨(`_base_weights`)
            got = None
            fixed_only = True
        elif self.groups is not None:
            # **시간대별 그룹 비율** (2026-10-29 사람 결정). 고르는 순서는
            # 지하철 → 그냥 이동 → 고정이고, 그룹이 비어 있으면 고정으로 간다
            sw, wk = self.groups.shares(self.curve_time(ts))
            x = rng.random()
            got = (self.pick_mobile() if x < sw
                   else self.pick_walker() if x < sw + wk else None)
            fixed_only = got is None
        else:
            got = (self.pick_mobile() if rng.random() < self.mobility_share
                   else None)
        if got is not None and layout and not self._is_core(got[1]):
            # **배치를 걸었으면 TAU 아닌 평소 호는 중심부(12구)에서만**(사용자 12-09 저녁 「16만 콜은 12구 안에서만」) —
            # 집이 12구 밖인 이동 · 걷는 사람이 그 자리에서 거는 호가 2.6% 새어 나갔다(로컬 19:13). 그 호는 고정 호로
            # 중심부에서 다시 고른다(그 사람의 궤적은 다음에 12구 안에 있을 때 이어진다)
            got = None
            fixed_only = True
        if got is not None:
            sub, cell = got
        else:
            cell = self._tau_cell() if tau_place else self._pick_cell(core=layout)
            # **기본은 전체 균일 추첨이다 — 샘플 XDR 이 그렇게 말한다.**
            #
            # 정확히는 **말하지 않는다.** 샘플 분포(`_distributions.json`)에
            # 있는 축은 call_type · flags · release_cause · first_error ·
            # durations · apn · vendor_model 이고, `profile.json` 의
            # `lte_call` 범주형 51개 중 셀·가입자를 잇는 것은 없다
            # (`First_eNB_PLMN`·`imsi_mcc_mnc_info` 는 PLMN 접두어다).
            # **가입자↔셀 관계는 샘플이 규정하지 않는 축**이고, 그러면
            # 기본값은 모델을 넣지 않는 쪽이어야 한다.
            #
            # `home_locality` 를 켜면 `home_cell` 근처에서 뽑는다. 그건
            # 사람이 더하는 것이다 — 지하철 노선(`mobility.journeys`)과 같은
            # 층이고, 켜면 셀·분 `SUBS` 가 **-22%** 움직여(8.7 → 6.8)
            # 기존 기준선과 전후 비교가 끊긴다.
            # **머무는 셀**(`home_locality` · 2026-11-22 사용자 「무작위로 움직이는 게 더 이상하다 · 무조건 ①」) — 셀을
            # 먼저 가중 추첨하고(셀별 호 몫은 그대로) 그 셀·주변 주민을 고른다. 곡선 끔(운영)에서도 켠다 — 전에는
            # 아래 `flat` 갈래가 이 설정을 보지 않아 켜도 무작위였다. 찾아온 몫(장애 배율)·조건에 맞는 주민이 없으면
            # 예전 추첨이다(`_local_sub`)
            local = None
            if self.home_locality:
                if flat or not (fixed_only and self._fixed):
                    local = self._local_sub(cell)
                else:
                    # 그룹을 나눈 고정 호 — 이동 중인 주민은 건너뛴다(아래 `cell_of` 가 셀을 옮겨 고정 몫이 샌다)
                    local = self._local_sub(cell, ok=lambda s: self.cell_of(s) is None)
            if local is not None:
                sub = local
            elif flat:
                # 고정 가입자가 있으면 그 안에서, 없으면 전체에서 — 이동 중인 사람을 뽑아도
                # 그 사람 위치(`cell_of`)로 옮기지 않는다(아래). 추첨한 셀에 둔다
                pool = self._fixed or None
                sub = (self.subs[pool[rng.randrange(len(pool))]] if pool
                       else self.subs[rng.randrange(len(self.subs))])
            elif fixed_only and self._fixed:
                # 그룹을 나눴으면 **고정 호는 고정 가입자**다. 전체에서 뽑으면
                # 아래 `cell_of` 가 이동 중인 사람의 위치로 셀을 바꿔, 고정
                # 몫이 이동 몫으로 새어 나간다
                sub = self.subs[self._fixed[rng.randrange(len(self._fixed))]]
            else:
                sub = self.subs[rng.randrange(len(self.subs))]
            # **고른 사람이 이동 중이면 셀을 그 사람 위치로 옮긴다.**
            # `mobility_share` 는 "이동 가입자를 얼마나 자주 고르나"일 뿐이고,
            # 한 번 고른 뒤에 임의 셀에 두면 **그 사람이 경로를 벗어난다** —
            # 실측으로 이동 가입자 925명 중 863명이 그렇게 경로 밖 셀에
            # 나타났다. 궤적이 깨지면 경로를 깐 의미가 없다.
            at = None if (flat or tau_place) else self.cell_of(sub)
            if at is not None and layout and not self._is_core(at):
                at = None                          # 위와 같은 이유 — 12구 밖에 있는 사람이면 고른 중심부 셀에 둔다
            if at is not None:
                cell = at

        # **이동 절차(TAU 5 · 핸드오버 10 · 11)는 상한에 세지 않는다**(사용자 12-09 저녁 「셀 용량은 TAU 를 빼고 센다」) —
        # 셀에 붙어 있는 사람이 아니라 위치만 알리고 끊는 신호라 셀을 옮기지도 세지도 않는다. graphio 셀 부하가
        # `codes.MOBILITY_CALL_TYPES` 를 빼고 세는 것과 같은 묶음이다. 절차를 먼저 뽑는 배치 경로에서만 안다(`pre_ct`)
        if self.cell_cap and cap != "skip" and pre_ct not in self.MOBILITY_CALL_TYPES:
            cell = self._capped_cell(cell, slot_start, scenario=(cap == "scenario"))

        values = self.templates["lte_call"].copy()
        rec = Rec(values, self.index["lte_call"], "lte_call")
        t = slot_start + rng.random() * 60
        rec.set("SummaryCreateTime", f"{t + 0.05:.6f}")

        ongoing = "2" if self.end_only else smp.categorical("OngoingFlag", "2")
        rec.set("OngoingFlag", ongoing)
        self._common_user(rec, sub)

        rec.set("PGW_ID", cell.pgw_id)
        rec.set("ims_PGW_ID", cell.ims_pgw_id)
        rec.set("SGW_ID", cell.sgw_id)
        rec.set("MME_ID", cell.mme_id)
        rec.set("First_eNB_ID", cell.enb_id)
        rec.set("First_Cell_ID", cell.cell_id)
        rec.set("First_eNB_VLAN_ID", cell.vlan_id)
        rec.set("Last_eNB_ID", cell.enb_id)
        rec.set("Last_Cell_ID", cell.cell_id)
        rec.set("Last_eNB_VLAN_ID", cell.vlan_id)
        rec.set("First_eNB_PLMN", cell.plmn)
        rec.set("Last_eNB_PLMN", cell.plmn)
        rec.set("interval_First_eNB_PLMN", cell.plmn)
        rec.set("interval_First_eNB_ID", cell.enb_id)
        rec.set("interval_First_Cell_ID", cell.cell_id)
        rec.set("interval_First_eNB_C_UID", cell.c_uid)
        rec.set("interval_First_TAC", cell.tac)
        rec.set("interval_First_eNB_VLAN_ID", cell.vlan_id)

        call_type = pre_ct if pre_ct is not None else int(smp.categorical("call_type", "3") or 3)
        rec.set("call_type", call_type)
        if pre_ct is not None and self.ct_draw is not None:
            self.pre_ct_of[id(rec)] = str(pre_ct)
        rec.set("APN", smp.categorical("APN", ""))
        rec.set("PDN_Type", smp.categorical("PDN_Type", "2"))
        rec.set("ims_PDN_Type", smp.categorical("ims_PDN_Type", "0"))
        rec.set("CNDomain", smp.categorical("CNDomain", "-1"))
        rec.set(
            "InitialUEMessage_RRC_Establishment_Cause",
            smp.categorical("InitialUEMessage_RRC_Establishment_Cause", "4"),
        )
        rec.set("ue_dcnr", self._ue_dcnr(sub))
        rec.set("equip_nw", smp.categorical("equip_nw", ""))
        rec.set("nas_key_validity", smp.categorical("nas_key_validity", "1"))

        dur = min(smp.numeric("call_duration_time", 0.0), 6e8)
        start = t - dur / 1e6
        rec.set("call_start_time", f"{start:.6f}")
        rec.set("call_end_time", f"{t:.6f}")
        rec.set("call_duration_time", int(dur))
        rec.set("InitialUEMessage_Time", f"{start:.6f}")
        rec.set("interval_call_start_time", f"{start:.6f}")

        if ongoing == "2":
            self._apply_flags(rec, smp, call_type)
            rec.set("initial_access_duration", int(smp.numeric("initial_access_duration")))
            rec.set("initial_core_duration", int(smp.numeric("initial_core_duration")))
            rec.set("initial_paging_duration", int(smp.numeric("initial_paging_duration")))
            rec.set("initial_access_msg_count", int(smp.numeric("initial_access_msg_count")))
            rec.set("initial_core_msg_count", int(smp.numeric("initial_core_msg_count")))
            rec.set("initial_paging_msg_count", int(smp.numeric("initial_paging_msg_count")))
            rec.set(
                "initial_paging_attempt_count",
                int(smp.numeric("initial_paging_attempt_count")),
            )
            rel = smp.categorical("UEContextRelease_Cause", "0")
            rec.set("UEContextRelease_Cause", rel)
            if rel != "0":
                rec.set("UEContextRelease_Time", f"{t:.6f}")
            if rec.get("drop_flag") == "1" and rel in ("0", "120", "300"):
                # 절단 호인데 정상 Cause가 붙으면 D-02~D-05 분류가 무의미해진다
                rec.set("UEContextRelease_Cause", self.rng.choice([121, 125, 200, 500]))
                rec.set("UEContextRelease_Time", f"{t:.6f}")
            self._maybe_baseline_error(rec, smp, start)
            if sub.dcnr == "1" and self.rng.random() < 0.965:
                rec.set("initial_nr_conn_time", f"{start + 0.35:.6f}")
        return rec, cell

    def _apply_flags(self, rec: Rec, smp: Sampler, call_type: int) -> None:
        """Call Type 조건부 Flag 결합분포에서 뽑는다 (§3.2.5).

        주변분포로 각 플래그를 따로 뽑으면 "Detach인데 소통 성공" 같은 조합이
        생겨 Call Type × Flag 교차 KPI가 무너진다.
        """
        if self.success_only:
            # 성공 전용: 시도=1·성공=1·절단=0. 부가 절차 플래그는 Call Type 에
            # 해당하는 것만 성공으로 — 시나리오가 이 깨끗한 바탕 위에 실패를 꽂는다.
            rec.set("attempt_flag", 1)
            rec.set("success_flag", 1)
            rec.set("drop_flag", 0)
            return
        extras = smp.p.extras
        names: list[str] = extras.get("flag_names", [])  # type: ignore[assignment]
        joint: dict = extras.get("flag_joint", {})  # type: ignore[assignment]
        dist = joint.get(str(call_type)) or joint.get("3") or {}
        keys = [k for k in dist if k != "__other__" and len(k) == len(names)]
        if not (names and keys):
            rec.set("attempt_flag", 1)
            rec.set("success_flag", 1)
            return
        weights = [dist[k] for k in keys]
        pattern = self.rng.choices(keys, weights=weights, k=1)[0]
        for name, ch in zip(names, pattern):
            rec.set(name, ch)
        if rec.get("attempt_flag") == "0" and rec.get("success_flag") == "0":
            # H-11(Flag 결측률) 표본 — End 레코드인데 전 플래그가 0인 경우
            if self.rng.random() < 0.85:
                rec.set("attempt_flag", 1)
                rec.set("success_flag", 1)

    def _maybe_baseline_error(self, rec: Rec, smp: Sampler, start: float) -> None:
        if self.success_only:
            return  # 성공 전용 베이스라인에는 평시 오류를 남기지 않는다
        """평시에도 존재하는 소수 오류. 정상 구간의 Cause 구성비를 유지한다.

        소통 실패 호에는 원칙적으로 First Error 가 남아야 한다. 실패인데
        ``first_error_cause = 0`` 인 비율이 H-15(First Error 미기록률)이며,
        그 값이 0이면 지표가 한 번도 검증되지 않으므로 소수는 남겨 둔다.
        """
        failed = rec.get("attempt_flag") == "1" and rec.get("success_flag") == "0"
        iface = smp.categorical("first_error_interface_protocol", "0")
        if iface == "0":
            if not (failed and self.rng.random() < 0.93):
                return
            iface = self.rng.choices(
                ["2", "3", "5", "6", "1"], weights=[4, 3, 2, 2, 1], k=1
            )[0]
        cause = smp.categorical("first_error_cause", "0")
        if cause == "0":
            if not failed:
                return
            cause = {
                "1": "3004", "2": "504", "3": "87", "5": "17", "6": "31",
            }[iface]
        rec.set("first_error_interface_protocol", iface)
        rec.set("first_error_cause", cause)
        rec.set("first_error_message", smp.categorical("s1ap_error_Message", "0"))
        rec.set("first_error_time", f"{start:.6f}")
        rec.set("last_error_interface_protocol", iface)
        rec.set("last_error_cause", cause)
        prefix = {"1": "s6a", "2": "s1ap", "3": "s11", "4": "s10", "5": "emm", "6": "esm"}.get(iface)
        if prefix:
            rec.set(f"{prefix}_error_Cause", cause)
        if self.rng.random() < 0.55:
            rec.set("success_flag", 0)

    def _normal_rtt(self, smp, way: str) -> tuple[int, int]:
        """평시 RTT `(건수, 시간 합)` — **건수를 먼저 뽑고 합은 건수 × 1회 RTT**.

        전에는 `*RTTCount` 와 `*RTTTime` 을 각자 독립으로 뽑았다. 합계 꼬리
        (p100 이 수백억)가 건수 0~1 과 짝지어지면 1회 평균이 수십 초가 되고,
        건수 0 에 합계만 남는 레코드도 생긴다. 그러면 평시에도 graphio 의
        대기 불량(`xp.judge.rtt_ms`)이 켜져 장애 셀과 구분되지 않는다
        (사용자 결정 2026-11-03).

        * 건수는 프로파일에서 뽑고 **최소 1** 이다.
        * 1회 RTT 는 같은 분위수의 `시간 ÷ 건수` 다 — 두 필드를 같은 분위수로
          읽어야 짝이 맞는다(`profile.numeric` 의 ``u`` 머리말과 같은 이유).
          그 분위수에서 건수가 0 이면 비율이 없으므로 분위수를 다시 뽑는다.
        * 1회 RTT 상한은 `NORMAL_RTT_MAX_US`(1000ms)다.

        장애가 RTT 를 올리는 경로(`scenarios._congested_rtt`)는 이 뒤에 합계를
        덮으므로 그대로다. 프로파일에 RTT 가 없는 계열(dns)은 0 을 준다 —
        전과 같다.
        """
        c_name, t_name = f"{way}RTTCount", f"{way}RTTTime"
        c_dec = smp.p.numeric.get(c_name)
        if not c_dec or not smp.p.numeric.get(t_name) or c_dec[-1] <= 0:
            return int(smp.numeric(c_name)), int(smp.numeric(t_name))
        cnt = max(1, int(smp.numeric(c_name)))
        while True:
            u = self.rng.random() * 10
            c_u = smp.numeric(c_name, u=u)
            if c_u > 0:
                break
        per = min(NORMAL_RTT_MAX_US, smp.numeric(t_name, u=u) / c_u)
        return cnt, int(cnt * per)

    # ── U-Plane 패턴 묶음 (2026-12-10 사용자 결정 · `pemdb1.uplane_pattern`) ─────────────────────────
    #
    # 「바뀌는 값 몇 개만 패턴 형태로 · 숫자는 난수 몇 개로 연산해 가감」. 레코드 하나마다 프로파일에서 필드 수십 개를 한 칸씩
    # 뽑던 것이 U-Plane 생성의 약 73% 였다(프로파일 실측 · `uplane_rec` 51,705회 5.5초 / 7.5초). 둘로 나눈다 —
    #
    # * **범주 값**(QCI · 프로토콜 · 도메인 · 상태 코드 · 악수 횟수 · DNS 응답 …)은 같은 추첨(`_uplane_rec_draw` = 옛 본문)으로
    #   **미리 뽑은 행 묶음**에서 레코드마다 한 행을 복사한다. 묶음은 분마다 일부를 새로 뽑는다(`uplane_pattern_tick`).
    # * **양(量)**(바이트 · 시간 · 패킷 · 재전송 · RTT · HTTP 크기)은 묶음에서 가져오지 않는다. 꼬리가 길어(p90 → p100 다섯 자리)
    #   같은 행을 여러 번 쓰면 분 합계가 몇 행에 끌려간다 — 처음 시험에서 처리율 평균 0.93 → 0.75 · 분당 흔들림 2배였다.
    #   그래서 옛 추첨과 **같은 식**(`profile.Sampler.numeric` 의 백분위 보간 · 꼬리 가중 · 크기와 시간 같은 분위수 ·
    #   `_normal_rtt`)을 numpy 로 한꺼번에 뽑아 두고(`_UpNumStream`) 레코드마다 **한 번씩만** 쓴다.
    # 레코드에만 속하는 값 — 시각 · 세션 · 사람 · 셀 · 장비 · APN · HTTP 호스트 — 은 호출부 값으로 갈아 끼운다.
    # 세션 · 장애 경로(`session.SessionEngine` · 뮤테이터)는 그대로다 — 장애 값은 이 레코드 위에 전처럼 덮인다.
    #: 켜면 패턴 묶음(`PemdbGen` 이 설정에서 채운다). 끄면 옛 경로
    uplane_pattern: bool = False
    #: 범주 묶음 행 수 · 분마다 새로 뽑는 행 수 · 양 값을 한 번에 뽑는 수
    up_pool_size: int = 8192
    up_pool_refresh: int = 1024
    up_num_block: int = 65536

    #: 레코드 시각에서 떨어진 자리(초) — 옛 본문이 ``t`` 로 적는 칸. 묶음 행에 값이 있던 칸만 다시 적는다(조건부 칸: SynAck · Ack)
    _UP_TIMED = {
        "transport": (("SynFirstTime", -4.0), ("SynAckFirstTime", -3.94), ("AckTime", -3.90),
                      ("LastDnsRequestTime", -20.0)),
        "dns": (("RequestFirstTime", -0.02), ("RequestLastTime", -0.02), ("ResponseTime", 0.0)),
        "http": (("RequestTime", -0.18), ("ResponseTime", 0.0)),
    }
    _UP_HTTP_Q = ("HTTP_Total_Response_PayloadSize", "HTTP_Total_Request_ContentLength",
                  "HTTP_Total_Response_ContentLength")
    _UP_T_REF = 1_000_000_000.0

    def _up_pool_row(self, series: str) -> tuple:
        """범주 묶음 행 하나 — 옛 추첨을 기준 시각으로 한 번 돌려 값과 「시각」 칸 자리를 떼어 둔다(양 칸은 쓸 때 덮인다)"""
        ix = self.index[series]
        rec = self._uplane_rec_draw(series, None, 1.0, self.cells[0], self._UP_T_REF,
                                    tuple("" for _ in USER_FIELDS), None, "", "", None, None)
        v = rec.values
        tmpl = self.templates[series]
        timed = tuple((ix[f], off) for f, off in self._UP_TIMED.get(series, ())
                      if f in ix and v[ix[f]] != tmpl[ix[f]])
        return v, timed

    def uplane_pattern_tick(self) -> None:
        """분마다 묶음 일부를 새로 뽑는다 — 처음이면 묶음 전체를 만든다. 같은 행이 오래 반복되면 평소 값에 무늬가 생긴다"""
        if not self.uplane_pattern:
            return
        pools = self.__dict__.setdefault("_up_pools", {})
        n = max(1, int(self.up_pool_size))
        for series in ("transport", "dns", "http"):
            if series not in self.index or series not in self.samplers:
                continue
            pool = pools.get(series)
            if pool is None or len(pool) != n:
                pools[series] = [self._up_pool_row(series) for _ in range(n)]
                continue
            for _ in range(min(n, max(0, int(self.up_pool_refresh)))):
                pool[self.rng.randrange(n)] = self._up_pool_row(series)

    def _up_stream(self, series: str) -> "_UpNumStream":
        st = self.__dict__.setdefault("_up_streams", {})
        got = st.get(series)
        if got is None:
            got = st[series] = _UpNumStream(self, series)
        return got

    def _up_slots(self, series: str) -> tuple:
        """계열별 칸 자리 — 레코드마다 이름으로 찾지 않게 한 번만 잡는다. 없는 칸은 None(옛 `Rec.set` 처럼 건너뛴다)"""
        cache = self.__dict__.setdefault("_up_slot_cache", {})
        got = cache.get(series)
        if got is None:
            ix = self.index[series]
            g = ix.get
            got = (
                tuple(g(f) for f in ("SummaryCreateTime", "SessionCreatedTime")),
                g("OngoingFlag"), g("SessionID"),
                tuple(g(f) for f in USER_FIELDS),
                tuple(g(f) for f in ("SGW_ID", "PGW_ID", "MME_ID", "eNB_ID", "Cell_ID")),
                g("APN"),
                tuple(g(f"Traffic_{w}_{d}_FirstTime") for d in ("Uplink", "Dnlink") for w in ("Total", "Delta")),
                tuple(g(f"Traffic_{w}_{d}_LastTime") for d in ("Uplink", "Dnlink") for w in ("Total", "Delta")),
                (g("Host"), g("Host_Site"), g("Host_Prefix")),
            )
            cache[series] = got
        return got

    def _uplane_rec_pattern(self, series, tf, cell, t, user, apn, ongoing, sid, domain, core) -> Rec:
        pools = self.__dict__.get("_up_pools") or {}
        pool = pools.get(series)
        if pool is None:
            self.uplane_pattern_tick()
            pool = self._up_pools[series]
        v0, timed = pool[self.rng.randrange(len(pool))]
        values = v0.copy()
        (k_ts, k_og, k_sid, k_user, k_core, k_apn, k_first, k_last, k_host) = self._up_slots(series)
        ts_s = f"{t:.6f}"
        first = f"{t - 3.0:.6f}"
        for k in k_ts:
            if k is not None:
                values[k] = ts_s
        if k_og is not None:
            values[k_og] = ongoing
        if k_sid is not None:
            values[k_sid] = sid
        for k, value in zip(k_user, user):
            if k is not None:
                values[k] = value if value.__class__ is str else str(value)
        mme, sgw, pgw = ((cell.mme_id, cell.sgw_id, cell.pgw_id) if core is None else core)
        for k, value in zip(k_core, (sgw, pgw, mme, cell.enb_id, cell.cell_id)):
            if k is not None:
                values[k] = value if value.__class__ is str else str(value)
        if apn is not None and k_apn is not None:
            values[k_apn] = apn if apn.__class__ is str else str(apn)
        for k in k_first:
            if k is not None:
                values[k] = first
        for k in k_last:
            if k is not None:
                values[k] = ts_s
        for k, off in timed:
            values[k] = f"{t + off:.6f}"
        self._up_stream(series).fill(values, tf)
        if domain is not None:
            kh, ks, kp = k_host
            if kh is not None:
                values[kh] = domain
            if ks is not None:
                values[ks] = host_site(domain)
            if kp is not None:
                values[kp] = domain.split(".")[0]
        return Rec(values, self.index[series], series)

    def uplane_rec(self, series: str, ts: datetime, tf: float,
                   cell: Cell, t: float, user: tuple[str, ...],
                   apn: str | None, ongoing: str, sid: str,
                   domain: str | None = None,
                   core: tuple[int, int, int] | None = None) -> Rec:
        """U-Plane 레코드 하나. 패턴 묶음이 켜져 있으면(`uplane_pattern`) 묶음 행에서, 아니면 옛 추첨(`_uplane_rec_draw`)으로"""
        if self.uplane_pattern and series in ("transport", "dns", "http"):
            rec = self._uplane_rec_pattern(series, tf, cell, t, user, apn, ongoing, sid, domain, core)
        else:
            rec = self._uplane_rec_draw(series, ts, tf, cell, t, user, apn, ongoing, sid, domain, core)
        if series == "http" and ts is not None:
            # HTTP 요청 → 응답을 분포에서(12-14 검토표 ④ · `realism.http_latency`) — 전에는 응답 −0.18초 고정이었다. 장애 훅(경로 지연 ·
            # 서버 오류)은 이 뒤에 덮는다. 꺼져 있으면 옛 고정값 그대로
            from . import realism
            if realism.active():
                resp = rec.num("ResponseTime")
                if resp > 0:
                    rec.set("RequestTime", f"{resp - realism.http_latency(self.rng, cell.cell_key, self.curve_time(ts).hour):.6f}")
        return rec

    def _uplane_rec_draw(self, series: str, ts: datetime, tf: float,
                         cell: Cell, t: float, user: tuple[str, ...],
                         apn: str | None, ongoing: str, sid: str,
                         domain: str | None = None,
                         core: tuple[int, int, int] | None = None) -> Rec:
        """U-Plane 레코드 하나(옛 추첨 경로) — **식별자·셀·시각을 호출부가 준다.**

        구 `_user_traffic` 의 본문이고, 달라진 것은 셀·가입자·시각을 스스로
        고르지 않는다는 점뿐이다. 세션 모델에서 그 셋은 **성공 호에서
        상속**되어야 하고(`session.Call`), 여기서 다시 뽑으면 인과가 끊어진다.

        * ``tf`` — 트래픽 **크기** 배율(시간대 곡선). 한 번 구해 이 레코드의
          모든 양(量) 필드에 같은 값을 쓴다 — 필드마다 다시 구하면 패킷 수와
          바이트가 서로 다른 배율을 받아 **평균 패킷 크기가 시간대마다
          달라진다.**
        * ``apn`` — ``None`` 이면 프로파일에서 뽑는다. 세션 모델은 호의 APN 을
          그대로 넘긴다(한 베어러의 APN 이 계열마다 다를 수 없다).
        * ``domain`` — ``None`` 이면 계열 프로파일에서 뽑는다. 세션 모델은
          HTTP 에만 넘긴다. **계열마다 도메인 풀이 다르다**(실측 교집합
          dns∩http 18/400) — 한 풀로 통일하면 다른 계열의 도메인 축 구성비가
          바뀐다. DNS→HTTP 인과는 이름이 아니라 **세션 단위 게이트**로
          성립한다(`SessionEngine._open`).
        """
        smp = self.samplers[series]
        rng = self.rng
        values = self.templates[series].copy()
        rec = Rec(values, self.index[series], series)
        rec.set("SummaryCreateTime", f"{t:.6f}")
        rec.set("OngoingFlag", ongoing)
        rec.set("SessionID", sid)
        rec.set("SessionCreatedTime", f"{t:.6f}")
        for name, value in zip(USER_FIELDS, user):
            rec.set(name, value)
        # 코어 장비는 **세션이 들고 다닌다.** 셀 마스터 값을 그대로 쓰면
        # 핸드오버로 셀이 바뀔 때마다 MME·SGW 가 함께 바뀐다 — X2 핸드오버는
        # 코어 재배치가 없으므로 그건 틀린 모양이다(`handover` 머리말의 표).
        # 재배치가 있는 종류(`S1`·`S1_MME`)에서만 호출부가 이 값을 갈아 준다.
        mme, sgw, pgw = ((cell.mme_id, cell.sgw_id, cell.pgw_id)
                         if core is None else core)
        rec.set("SGW_ID", sgw)
        rec.set("PGW_ID", pgw)
        rec.set("MME_ID", mme)
        rec.set("eNB_ID", cell.enb_id)
        rec.set("Cell_ID", cell.cell_id)
        rec.set("APN", smp.categorical("APN", "") if apn is None else apn)
        rec.set("SessionQCI", smp.categorical("SessionQCI", "6"))
        rec.set("App_Group_Code", smp.categorical("App_Group_Code", "Other"))
        rec.set("App_ID", smp.categorical("App_ID", ""))
        rec.set("Protocol", smp.categorical("Protocol", "6"))
        rec.set("Tethering", smp.categorical("Tethering", "0"))
        rec.set("SynMssSize", smp.categorical("SynMssSize", "1372"))
        rec.set("SynAckMssSize", smp.categorical("SynAckMssSize", "1380"))

        for way in ("Uplink", "Dnlink"):
            cnt, tot = self._normal_rtt(smp, way)
            rec.set(f"{way}RTTCount", cnt)
            rec.set(f"{way}RTTTime", tot)
        for direction in ("Uplink", "Dnlink"):
            # **`PayloadSize` 와 `ThroughputTime` 은 같은 분위수에서 뽑는다**
            # (2026-10-28). 처리율 `U-15` 가 그 둘의 비(比)이므로 독립으로
            # 뽑으면 레코드마다 처리율이 **무작위**가 된다. 실측에서 셀·분
            # `U-15` 의 84.2% 가 `0.01 Mbps` 미만이고 최대가 228 Mbps,
            # 셀별 변동계수가 **평균 3.51** 이었다 — 그 분산 위에서는 D1
            # 절대 임계도 `EV-08` 의 30% 하락 판정도 서지 않고, 그래서
            # `j-sc-16`(앵커 고착)의 주 신호가 통째로 막혔다(확정대장 §9.8.9).
            #
            # **주변분포는 그대로다** — 각 필드는 여전히 자기 실측 백분위에서
            # 뽑힌다. 생기는 것은 둘 사이의 **상관**뿐이고, 그것이 "큰 전송은
            # 시간도 길다" 는 물리에 맞는다.
            #
            # **나머지 셋은 묶지 않는다.** `RetransPacketCount` 를 묶으면
            # 재전송률이 상수에 가까워져 `U-12` 탐지가 죽는다. 패킷 수 두 개는
            # `U-15` 와 무관하고, 묶으면 평균 패킷 크기가 고정된다.
            u_thr = rng.random() * 10
            for f in (
                "PacketCount", "PayloadPacketCount", "PayloadSize",
                "ThroughputTime", "RetransPacketCount",
            ):
                key = f"Traffic_Total_{direction}_{f}"
                # **`ThroughputTime` 도 같이 곱한다.** 처리율은
                # `PayloadSize / ThroughputTime` 이라(U-15) 크기만 키우면
                # **피크 시간대의 처리율이 배율만큼 올라간다** — 혼잡한 19시에
                # 망이 가장 빠른 것으로 보이고, 실제와 반대다. 둘을 함께 늘리면
                # 비율은 그대로고 **총량만** 시간대를 따른다 — 그것이 "사용량이
                # 늘어난다"의 뜻이다. 혼잡에 따른 품질 저하는 장애 주입이 한다.
                v = int(smp.numeric(
                    key, u=u_thr if f in ("PayloadSize", "ThroughputTime")
                    else None) * tf)
                rec.set(key, v)
                # **`Delta` 도 같은 값으로 둔다.** 이 레코드는 그 자체로 한
                # 세션(`ONGOINGFLAG=20`)이므로 "세션 누적"과 "이 분의 증분"이
                # 같다. 분을 넘기는 세션은 `session.SessionEngine._emit` 이
                # 둘을 갈라 다시 쓴다. 비워 두면 생성량 통계
                # (`pemdb1.series_stat`)가 dns·http 바이트를 0 으로 센다.
                rec.set(f"Traffic_Delta_{direction}_{f}", v)
            rec.set(f"Traffic_Total_{direction}_FirstTime", f"{t - 3.0:.6f}")
            rec.set(f"Traffic_Total_{direction}_LastTime", f"{t:.6f}")
            rec.set(f"Traffic_Delta_{direction}_FirstTime", f"{t - 3.0:.6f}")
            rec.set(f"Traffic_Delta_{direction}_LastTime", f"{t:.6f}")
        rec.set("ICMP_Delta_Uplink_IcmpPacketCount", smp.categorical("ICMP_Delta_Uplink_IcmpPacketCount", "0"))
        rec.set("ICMP_Delta_Dnlink_IcmpPacketCount", smp.categorical("ICMP_Delta_Dnlink_IcmpPacketCount", "0"))

        if self.success_only:
            # 성공 전용은 U-Plane 에도 걸린다. 실측 분포의 재전송 꼬리값이 저표본
            # 셀에 몰리면 U-12(재전송률)가 임계를 넘어 **없는 장애가 뜬다** —
            # 실제로 백필 30분에서 단일 셀 Critical 2건이 나왔다 (2026-10-12).
            # 정상 수준(페이로드의 0.5%)으로 눌러 둔다. transport_loss 시나리오의
            # 뮤테이터는 이 뒤에 돌므로 장애 주입은 그대로 성립한다.
            for d in ("Uplink", "Dnlink"):
                payload = int(rec.num(f"Traffic_Total_{d}_PayloadPacketCount"))
                cap = max(0, int(payload * 0.005))
                if int(rec.num(f"Traffic_Total_{d}_RetransPacketCount")) > cap:
                    rec.set(f"Traffic_Total_{d}_RetransPacketCount", cap)
                    rec.set(f"Traffic_Delta_{d}_RetransPacketCount", cap)

        if series == "transport":
            rec.set("SynCount", smp.categorical("SynCount", "1"))
            rec.set("SynAckCount", smp.categorical("SynAckCount", "1"))
            rec.set("RstCount", smp.categorical("RstCount", "0"))
            rec.set("FinCount", smp.categorical("FinCount", "1"))
            rec.set("UplinkWindowCloseCount", smp.categorical("UplinkWindowCloseCount", "0"))
            rec.set("DnlinkWindowCloseCount", smp.categorical("DnlinkWindowCloseCount", "0"))
            rec.set("SynFirstTime", f"{t - 4.0:.6f}")
            # 연결이 맺어지는 몫 — U-01(TCP 연결 성공률)의 평시다. 0.985 였을 때 평시 98.4% 로 실제 망(99.5% 이상)보다 낮았다
            # (12-09 사용자 「평시 성공률은 높아야 한다」 · 에스터 전수 조사). 난수를 뽑는 자리 · 순서는 그대로다
            if rec.get("SynCount") != "0" and rng.random() < 0.998:
                rec.set("SynAckFirstTime", f"{t - 3.94:.6f}")
                rec.set("AckTime", f"{t - 3.90:.6f}")
            rec.set("ClientHelloDomain", "." + smp.domain())
            rec.set("LastDnsQueryName", "." + smp.domain())
            rec.set("LastDnsRequestTime", f"{t - 20:.6f}")
        elif series == "dns":
            rec.set("Protocol", "17")
            rec.set("QueryType", smp.categorical("QueryType", "1"))
            rec.set("QueryName", "." + smp.domain())
            rec.set("RequestFirstTime", f"{t - 0.02:.6f}")
            rec.set("RequestLastTime", f"{t - 0.02:.6f}")
            reply = "0" if self.success_only else smp.categorical("ReplyCode", "0")
            rec.set("ReplyCode", reply)
            # ReplyCode 와 AnswerCount 를 따로 뽑으면 "성공인데 답이 없는" 질의가
            # 생겨 U-29(DNS 성공률)의 베이스라인이 무너진다. 정상 응답은 답을 갖는다.
            answers = smp.categorical("AnswerCount", "1")
            if reply == "0" and answers == "0":
                answers = "1"
            elif reply != "0":
                answers = "0"
            # ── 빈 값까지 본다 (2026-10-22) ────────────────────────────────
            #
            # 실 샘플에는 `AnswerCount` 가 **빈 문자열**인 행이 0.385% 있고,
            # 그것은 "모름"이라 실패로 읽지 않는다(`session._dns_failed` 머리말).
            # **원본에서는 그 행의 `ReplyCode` 도 함께 비어 있었다** — 짝이다.
            #
            # `success_only` 가 `ReplyCode` 만 `"0"` 으로 누르면서 그 짝이
            # 깨져 **표본에 없던 조합**("rcode 0 · 답 모름")이 만들어졌다.
            # `DNS_OK` 는 `REPLY_CODE=0 AND ANSWER_COUNT>0` 이므로 그 행이
            # 성공으로 세어지지 않아 **평시 `U-29` 가 99.6% 에서 멈춘다.**
            # 위 두 줄이 막으려던 바로 그 모순이고, 리터럴 `"0"` 만 보고
            # 빈 값을 놓쳤다.
            #
            # **성공 전용 모드에서만 채운다.** 실측 재현 모드는 빈 값을 그대로
            # 둔다 — 그쪽에서는 `ReplyCode` 도 비어 있어 짝이 유지되고,
            # "모름"이 데이터에 남아야 H-계열 자기감시가 검증된다.
            if self.success_only and not answers.strip().isdigit():
                answers = "1"
            rec.set("AnswerCount", answers)
            rec.set("ResponseTime", f"{t:.6f}")
            rec.set("TimeToLive", smp.categorical("TimeToLive", "60"))
            # ── 재시도 카운터도 `success_only` 를 따른다 (2026-10-22) ──────
            #
            # **실 샘플의 `QueryRetryCount` 는 99.3% 가 `'1'` 이다.** 그대로
            # 뽑으면 평시 `U-33`(DNS 재시도율)이 **99.6%** 가 되고 —
            #
            #   ① 그 지표가 **장애를 가리킬 수 없다.** 평시와 장애가 같은
            #      값이면 화면·증거팩에서 신호가 아니다(불변규칙 17 의 취지).
            #   ② "rcode 0 · 답 있음 · 그런데 1회 재시도"는 **레코드 내부
            #      모순**이다. 바로 위에서 `ReplyCode` 를 성공으로 누르고
            #      `AnswerCount` 를 맞춰 두는 것과 같은 자리인데 재시도만
            #      빠져 있었다.
            #   ③ SC-05·SC-20 의 통과 조건 `DNS_RETRY/DNS_Q ≥ 0.3` 이 평시에
            #      이미 충족되어 **주입 검증이 성립하지 않는다.**
            #
            # 실패를 만드는 것이 아니라 **평시를 평시로 두는 것**이다. 실측
            # 재현 모드(`success_only=False`)는 분포를 그대로 쓴다.
            if self.success_only:
                rec.set("QueryRetryCount", 0)
                rec.set("dns_retry_sequence", 0)
                rec.set("dns_retry_interval", "0.0")
            else:
                rec.set("QueryRetryCount", smp.categorical("QueryRetryCount", "0"))
                rec.set("dns_retry_sequence", smp.categorical("dns_retry_sequence", "0"))
                rec.set("dns_retry_interval", round(smp.numeric("dns_retry_interval"), 3))
            rec.set("ResolvedIP", f"{rng.randrange(1, 224)}.{rng.randrange(256)}."
                                  f"{rng.randrange(256)}.{rng.randrange(1, 255)}")
        else:  # http
            host = smp.domain() if domain is None else domain
            rec.set("Host", host)
            # **`co.jp`·`co.kr` 를 한 칸 더 들어간다** — 끝에서 두 번째
            # 마디로 자르면 `yahoo.co.jp`·`amazon.co.jp` 가 둘 다 `co` 가 되어
            # 사이트 축에서 서로 다른 서비스가 합쳐진다
            rec.set("Host_Site", host_site(host))
            rec.set("Host_Prefix", host.split(".")[0])
            # **URL 이 있는 레코드만 만든다 — 상태·메서드도 그 모집단에서 뽑는다**
            # (2026-10-29 사람 확인). HTTP XDR 은 80·8080 포트 트래픽이면 HTTP
            # 가 아니어도 찍혀서, 실 샘플의 54.6% 가 URL·요청·응답 시각이 모두
            # 비고 `StatusCode = 0`·`Method = ''` 인 레코드다. 프로파일은 그것을
            # 섞은 주변분포라 그대로 뽑으면 "요청·응답 있음 + 상태 0" 이라는
            # **실데이터에 없는 조합**이 57% 나왔고, 판정기는 그것을 무응답으로
            # 셌다(평시 HTTP 무응답 58%).
            #
            # URL 이 있는 실 샘플 8,804건에서 상태 0 은 3.36% 이고 **전부 응답
            # 시각이 없는 무응답**이다. 무응답은 세션 결말(`OUT_ABORT` ·
            # `session._emit`)이 응답 시각과 함께 만든다 — 여기서 0 을 뽑으면
            # 응답 시각이 있는 0 이 다시 생긴다.
            rec.set("Method", smp.categorical_without("Method", frozenset({""}), "GET"))
            status = smp.categorical_without("StatusCode", frozenset({"0"}), "200")
            if self.success_only and status.startswith("5"):
                status = "200"   # 5xx 는 EXTERNAL_SERVER 시나리오가 만들 몫이다
            rec.set("StatusCode", status)
            rec.set("RequestTime", f"{t - 0.18:.6f}")
            rec.set("ResponseTime", f"{t:.6f}")
            # 본문 크기도 시간대를 따른다 — 같은 `tf` 를 쓴다(위 주석 참조).
            rec.set("HTTP_Total_Response_PayloadSize", int(smp.numeric("HTTP_Total_Response_PayloadSize") * tf))
            rec.set("HTTP_Total_Request_ContentLength", int(smp.numeric("HTTP_Total_Request_ContentLength") * tf))
            rec.set("HTTP_Total_Response_ContentLength", int(smp.numeric("HTTP_Total_Response_ContentLength") * tf))
        return rec

    def _user_traffic(self, series: str, ts: datetime,
                      slot_start: float) -> tuple[Rec, Cell]:
        """**구 경로** — 호와 무관하게 셀·가입자·시각을 스스로 뽑는 U-Plane
        레코드 하나.

        세션 모델(2026-10-14) 이후 상용 경로(`pemdb1.PemdbGen`)는 이 함수를
        쓰지 않는다. 남겨 둔 것은 `generate_minute`(.dat 파일 생성, 구 창고
        경로)이 아직 부르기 때문이고, 그 경로는 `cli.cmd_backfill` 이 막혀
        있어 실제로는 돌지 않는다. **여기로 만든 U-Plane 에는 C-Plane 과
        인과가 없다** — 새 코드가 이 함수를 부르면 그 인과가 다시 끊어진다.
        """
        cell = self._pick_cell()
        sub = self.subs[self.rng.randrange(len(self.subs))]
        rec = self.uplane_rec(
            series, ts, self._traffic_scale(series, ts), cell,
            slot_start + self.rng.random() * 60, user_values(sub), None,
            self.samplers[series].categorical("OngoingFlag", "20"), "")
        return rec, cell

    # -- per-minute generation -------------------------------------------

    def base_lte_call(self, ts: datetime, slot_start: float,
                      at: tuple[Subscriber, Cell] | None = None, cap: str | None = None) -> tuple[Rec, Cell]:
        """시나리오 변형 **전**의 LTE-CALL 레코드 하나.

        상용 스키마 어댑터(`pemdb1.PemdbGen`)가 생성과 변형 사이에 끼어들어
        실측 분포로 값을 덮어쓴다. 변형 뒤에 덮으면 주입한 장애가 지워지므로
        그 중간 단계를 공개한다. `generate_minute` 경로는 그대로다.
        """
        return self._lte_call(ts, slot_start, at, cap)

    def generate_minute(self, minute: int, ts: datetime) -> dict[str, list[str]]:
        """**구 경로** — 계열별 1분 .dat 파일용 레코드.

        U-Plane 을 `_user_traffic` 으로 만들므로 **C-Plane 과 인과가 없다**
        (세션 모델 이전 동작). 상용 경로는 `pemdb1.PemdbGen` 이고 그쪽이
        `session.SessionEngine` 을 쓴다. 이 함수를 부르는 것은
        `engine.DataGen` 하나이고 그 경로는 `cli.cmd_backfill` 이 막아 두었다.
        """
        slot_start = ts.timestamp()
        active = [sc for sc in self.scenarios if sc.covers(minute)]
        for sc in active:
            sc.active_cells_cache = sc.active_cells(minute)  # type: ignore[attr-defined]
            sc._minute = minute     # 경과 분을 보는 변형기(36번 단계) — `pemdb1._active` 와 같은 자리

        out: dict[str, list[str]] = {}
        for series in ("lte_call", "transport", "dns", "http"):
            if series not in self.profiles:
                continue
            n = self._volume(series, ts)
            lines: list[str] = []
            builder = self._lte_call if series == "lte_call" else None
            for _ in range(n):
                if builder is not None:
                    rec, cell = builder(ts, slot_start)
                else:
                    rec, cell = self._user_traffic(series, ts, slot_start)
                for sc in active:
                    if series not in sc.series:
                        continue
                    if sc.target.cell_keys and cell.cell_key not in sc.active_cells_cache:
                        continue
                    if sc.kind not in MUTATORS:
                        continue        # PLAN/SUPPRESS 전용 kind — 구 경로엔 없다
                    sc._minute = minute
                    MUTATORS[sc.kind](rec, sc, sc.intensity_for(series, minute),
                                      self.rng, cell)
                lines.append(SEP.join(rec.values))
            out[series] = lines
        return out


def write_minute(
    xdr_root: Path,
    ts: datetime,
    payload: dict[str, list[str]],
    done_marker: bool = True,
) -> list[Path]:
    """1분 파일 기록 — ``.tmp`` 로 쓰고 rename, 이어서 ``.done`` 마커 (§2.3.1)."""
    written: list[Path] = []
    day = ts.strftime("%Y%m%d")
    stamp = ts.strftime("%Y%m%d_%H%M")
    for series, lines in payload.items():
        d = xdr_root / SERIES_DIR[series] / day
        d.mkdir(parents=True, exist_ok=True)
        final = d / f"{SERIES_FILE_PREFIX[series]}_R1_{stamp}.dat"
        tmp = final.with_suffix(".dat.tmp")
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        tmp.replace(final)
        if done_marker:
            final.with_suffix(".dat.done").write_text(
                f"{len(lines)}\n", encoding="utf-8"
            )
        written.append(final)
    return written


def minute_slots(start: datetime, minutes: int):
    for i in range(minutes):
        yield i, start + timedelta(minutes=i)
