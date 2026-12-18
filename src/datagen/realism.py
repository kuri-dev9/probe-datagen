"""평소 값을 실제 망처럼 흩뜨린다(12-14 사용자 검토표 ④ · `pemdb1.realism_1214` · 기본 켬).

검토표가 짚은 「너무 매끈한 평소 값」을 한 자리에서 고친다. 끄면(`realism_1214: false`) 이 모듈의 모든 함수가
입력을 그대로 돌려준다 — 지금과 같다.

| # | 무엇 | 어디서 | 왜 그 자리인가 |
| --- | --- | --- | --- |
| ① | DNS 실패 · 재시도 · HTTP 5xx · 내려받기 재전송이 평소에도 아주 조금 | `apply_uplane` — **복제가 끝난 최종 U-Plane 기록** | 씨앗에서 정하면 쌍둥이 K 개가 같이 실패해 한 셀에 뭉치고 이항 검정이 가짜 장애를 잡는다(`bgfail` 머리말과 같은 이유) |
| ② | HTTP 응답시간(요청 → 응답)을 분포에서 · 서버 오류(5xx)면 더 길게 | `http_latency` · `server_error_latency` — 레코드를 만들 때, 장애 훅보다 앞 | 장애(경로 지연)가 이 값 위에 덮어야 한다 |
| ③ | 처리율 · aRTT 가 셀마다 조금씩 다르고, 붐비는 시간엔 느려지고, 5G(NR) 호는 빠르다 | `shape_plan` — 세션 총량을 정할 때(`SessionEngine._plan`), 장애 훅보다 앞 | 누적값을 분 레코드에서 고치면 분 경계에서 거꾸로 간다(규칙 U-1) |
| ④ | 5G 장애로 NR 을 잃은 호는 LTE 값을 그대로 | `shape_plan` 의 `net_mode` | 망 모드는 그 호 C-Plane 의 NR 연결 시각으로 정해진다(`session.net_mode_of`) — 장애가 NR 을 풀면 저절로 LTE 다 |
| ⑤ | 앱 비중이 시간대로 조금 움직인다 | `app_hour_factor` — 앱 사전 추첨(`Generator.app_book_for`) | |

## 크기 — 새 기준값이 아니라 작게 정한 초기값

* ① 배경 몫은 레코드의 **평균 0.2%** 안팎이다. 셀마다 0.3~1.7 배 · 시간대마다 0.8~1.2 배로 흩어 최대 약 0.4% 다.
  12-10 에 1% 씩 넣었다가 정상 장비 · 구가 장애로 열렸다(`bgfail` 설정 주석) — 탐지 기준(성공률 · 오류율 고정 기준의
  몇 % 단위)보다 한 자리 아래에 둔다.
* ③ 셀 편차 ±15% · 시간대 부하 ±10% 안팎 · NR 처리율 1.8 배 · aRTT 0.7 배.
* ⑤ 시간대 배율 1.1~1.25.

값은 모두 `configure` 로 덮을 수 있다(`pemdb1.realism_1214` 를 사전으로 주면). 그냥 `true` 면 아래 기본값이다.
"""
from __future__ import annotations

import math
import zlib
from datetime import datetime

import polars as pl

#: 스위치 — `cli._apply_scenario_switches` 가 기동 때 한 번 넣는다. 모듈을 그냥 쓰면(시험 · 다른 도구) 꺼져 있다
ON = {"on": False}
#: 시간대 곡선이 보는 시각(가상 시각 = 실제 + `virtual_offset`) — `PemdbGen` 이 `Generator.curve_time` 을 넣는다. 쓰는 쪽
#: (`PemdbWriter`)은 생성기를 모르므로 여기서 받는다. 없으면 레코드 시각 그대로
CLOCK: dict = {"fn": None}

#: 기본값 — 머리말 「크기」
DEFAULTS: dict = {
    "bg_rate": 0.002,                 # ① 레코드 중 배경 실패 몫(평균)
    "bg_cell_spread": (0.3, 1.7),     # ① 셀마다 곱하는 배율 범위(평균 1)
    "bg_hour_spread": (0.8, 1.2),     # ① 한가한 시간 → 붐비는 시간 배율
    "cell_spread": 0.15,              # ③ 셀 고정 편차 ±
    "load_gain": 0.2,                 # ③ 시간대 부하 — (그 시간 곡선값 − 하루 평균) × 이 값
    "nr_tput": 1.8,                   # ③ NR 호 처리율 배율
    "nr_rtt": 0.7,                    # ③ NR 호 aRTT 배율
    "http_lat_median": 0.18,          # ② 요청 → 응답 중앙값(초) — 옛 고정값과 같다
    "http_lat_sigma": 0.5,            # ② 로그정규 폭
    "http_lat_max": 3.0,              # ② 평소 상한(초)
    "http_5xx_lat": (2.0, 6.0),       # ② 서버 오류면 응답시간 배율
    "app_hour": {                     # ⑤ (시작 시, 끝 시) → 그룹 → 배율. 끝은 포함하지 않는다
        "night": {"hours": (20, 2), "groups": {"VIDEO": 1.25, "GAME": 1.15, "SNS": 1.1}},
        "day": {"hours": (9, 18), "groups": {"PAY": 1.15, "FINANCE": 1.15, "NEWS": 1.1, "GOV": 1.1}},
    },
}
CFG: dict = dict(DEFAULTS)


def configure(cfg) -> bool:
    """설정 `pemdb1.realism_1214` — ``true``/``false`` 이거나 위 기본값을 덮는 사전(``on`` 키로 끈다). 켬이면 True"""
    global CFG
    CFG = dict(DEFAULTS)
    if isinstance(cfg, dict):
        ON["on"] = bool(cfg.get("on", True))
        CFG.update({k: v for k, v in cfg.items() if k != "on"})
    else:
        ON["on"] = True if cfg is None else bool(cfg)
    return ON["on"]


def active() -> bool:
    return ON["on"]


# ── 공통 — 결정적인 셀 수 · 시간대 ─────────────────────────────────────────────────────────────

def _u(text: str) -> float:
    """문자열 → [0, 1) 고정 수. 파이썬 ``hash`` 는 실행마다 달라 쓰지 않는다(`replicate._h` 와 같은 태도)"""
    return (zlib.crc32(text.encode("utf-8")) & 0xFFFFFFFF) / 2 ** 32


def cell_bias(cell_key: str) -> float:
    """③ 셀의 고정 품질 — 1 ± `cell_spread`. 1 보다 크면 그 셀은 평소에 빠르고 지연이 짧다"""
    s = float(CFG["cell_spread"])
    return 1.0 + s * (2.0 * _u("cell|" + str(cell_key)) - 1.0)


def _busy(hour: int) -> float:
    """시간대 곡선값(피크 1) — 생성기의 호 수 곡선과 같은 표(`generator.DIURNAL`)"""
    from .generator import DIURNAL
    return DIURNAL[hour % 24]


def load_factor(hour: int) -> float:
    """③ 시간대 부하 — 붐비는 시간이면 1 보다 크다(처리 시간 · 지연을 늘린다). 하루 평균이면 1"""
    from .generator import DIURNAL
    mean = sum(DIURNAL) / len(DIURNAL)
    return 1.0 + float(CFG["load_gain"]) * (_busy(hour) - mean)


# ── ③ · ④ 세션 총량 ─────────────────────────────────────────────────────────────────────────

def shape_plan(traffic: list[float], plain: tuple, pairs: tuple, plain_names: tuple,
               cell_key: str, hour: int, net_mode: str) -> tuple[list[float], tuple]:
    """세션 총량의 처리 시간 · RTT 합을 셀 편차 · 시간대 부하 · 망 모드로 고친다. 바이트 · 패킷 · 건수는 그대로다.

    처리율 = 바이트 ÷ 처리 시간이라 처리 시간을 나누면 처리율이 그만큼 오른다. aRTT = RTT 합 ÷ RTT 건수라 합만 곱한다.
    NR 여부는 그 호의 망 모드(`net_mode` — NR 연결 시각이 있으면 SA)다. 5G 장애가 NR 을 풀면 LTE 라 배율이 붙지 않는다(④)."""
    if not ON["on"]:
        return traffic, plain
    q = cell_bias(cell_key)
    lf = load_factor(hour)
    nr = net_mode == "SA"
    t_f = lf / q / (float(CFG["nr_tput"]) if nr else 1.0)
    r_f = lf / q * (float(CFG["nr_rtt"]) if nr else 1.0)
    out = [v * t_f if n.endswith("ThroughputTime") else v for n, v in zip(pairs, traffic)]
    pl_out = tuple(v * r_f if n.endswith("RTTTime") else v for n, v in zip(plain_names, plain))
    return out, pl_out


# ── ② HTTP 응답시간 ─────────────────────────────────────────────────────────────────────────

def http_latency(rng, cell_key: str, hour: int) -> float:
    """평소 요청 → 응답(초) — 로그정규(중앙값 `http_lat_median`) × 시간대 부하 ÷ 셀 품질, 상한 `http_lat_max`"""
    med, sig = float(CFG["http_lat_median"]), float(CFG["http_lat_sigma"])
    v = math.exp(math.log(med) + sig * rng.gauss(0.0, 1.0)) * load_factor(hour) / cell_bias(cell_key)
    return min(float(CFG["http_lat_max"]), max(0.01, v))


def server_error_latency(rng, base: float) -> float:
    """서버 오류(5xx) 응답의 요청 → 응답 — 평소 값 × `http_5xx_lat` 범위. 서버가 앓으면 답도 늦다"""
    lo, hi = CFG["http_5xx_lat"]
    return base * rng.uniform(float(lo), float(hi))


# ── ⑤ 앱 비중 ──────────────────────────────────────────────────────────────────────────────

def _in(hour: int, span) -> bool:
    a, b = int(span[0]), int(span[1])
    return a <= hour < b if a < b else (hour >= a or hour < b)


def app_hour_factor(group: str, hour: int) -> float:
    """⑤ 그 시간대에 그 앱 그룹의 추첨 배율 — 해당이 없으면 1"""
    if not ON["on"]:
        return 1.0
    for band in (CFG.get("app_hour") or {}).values():
        if _in(hour, band.get("hours", (0, 0))):
            f = (band.get("groups") or {}).get(group)
            if f:
                return float(f)
    return 1.0


# ── ① 평소 배경 실패 — 최종 U-Plane 기록 ────────────────────────────────────────────────────

#: 서버 오류 코드와 비중 — 시나리오 `external_server` 와 같다(504 는 쓰지 않는다 · 그 머리말)
_5XX = ((500, 3), (502, 2), (503, 3))


def _rates(frame: pl.DataFrame, hour: int):
    """레코드마다의 배경 몫 — 평균 `bg_rate` × 셀 배율(셀 키 고정) × 시간대 배율"""
    import numpy as np
    lo, hi = CFG["bg_cell_spread"]
    hlo, hhi = CFG["bg_hour_spread"]
    hf = float(hlo) + (float(hhi) - float(hlo)) * _busy(hour)
    keys = (frame["ENB_ID"].cast(pl.String).fill_null("") + "-" + frame["CELL_ID"].cast(pl.String).fill_null(""))
    uniq = keys.unique().to_list()
    m = {k: float(lo) + (float(hi) - float(lo)) * _u("bg|" + k) for k in uniq}
    cf = keys.replace_strict(m, return_dtype=pl.Float64).to_numpy()
    return np.clip(float(CFG["bg_rate"]) * cf * hf, 0.0, 1.0)


def _lit(frame: pl.DataFrame, col: str, v):
    return pl.lit(v).cast(frame.schema[col])


def apply_uplane(series: str, frame: pl.DataFrame, ts: datetime, hour: int | None = None) -> pl.DataFrame:
    """최종 U-Plane 기록 한 조각에 배경 실패를 얹는다. 꺼져 있거나 칸이 없으면 그대로.

    기록 한 건마다 따로 뽑는다(쌍둥이끼리도 독립). 이미 실패인 기록(장애 주입이 만든 것)은 건드리지 않는다.
    * dns — 성공(`REPLY_CODE=0`) 중 몫만큼 서버 실패(2 · 답 0 · 재시도 1), 따로 몫만큼 「재시도 뒤 성공」(재시도 1)
    * http — 정상(< 500) 중 몫만큼 5xx · 그 줄은 요청 → 응답도 길게(②)
    * transport — 내려받기 패킷이 있는 기록 중 몫만큼 그 분 재전송을 페이로드의 2~8% 로(분 값 `DLT_*` 만 — 읽는 쪽은 분 값만 센다)
    """
    if not ON["on"] or frame.height == 0 or not {"ENB_ID", "CELL_ID"} <= set(frame.columns):
        return frame
    import numpy as np
    if hour is None:
        fn = CLOCK["fn"]
        hour = (fn(ts) if fn is not None else ts).hour
    h = hour
    first = str(frame["IMSI"][0]) if "IMSI" in frame.columns else ""
    rs = np.random.default_rng(zlib.crc32(f"{series}|{ts:%Y%m%d%H%M}|{frame.height}|{first}".encode()))
    p = _rates(frame, h)
    n = frame.height
    if series == "dns" and {"REPLY_CODE", "ANSWER_COUNT", "QUERY_RETRY_COUNT"} <= set(frame.columns):
        ok = (frame["REPLY_CODE"] == 0).fill_null(False).to_numpy()
        fail = ok & (rs.random(n) < p)
        retry = ok & ~fail & (rs.random(n) < p)
        f, r = pl.Series(fail), pl.Series(retry)
        return frame.with_columns([
            pl.when(f).then(_lit(frame, "REPLY_CODE", 2)).otherwise(pl.col("REPLY_CODE")).alias("REPLY_CODE"),
            pl.when(f).then(_lit(frame, "ANSWER_COUNT", 0)).otherwise(pl.col("ANSWER_COUNT")).alias("ANSWER_COUNT"),
            pl.when(f | r).then(_lit(frame, "QUERY_RETRY_COUNT", 1)).otherwise(pl.col("QUERY_RETRY_COUNT"))
              .alias("QUERY_RETRY_COUNT"),
        ])
    if series == "http" and "STATUS_CODE" in frame.columns:
        ok = (frame["STATUS_CODE"] < 500).fill_null(False).to_numpy()
        hit = ok & (rs.random(n) < p)
        codes = np.array([c for c, _ in _5XX])
        w = np.array([x for _, x in _5XX], dtype=float)
        pick = codes[rs.choice(len(codes), size=n, p=w / w.sum())]
        hs = pl.Series(hit)
        out = frame.with_columns(
            pl.when(hs).then(pl.Series(pick).cast(frame.schema["STATUS_CODE"])).otherwise(pl.col("STATUS_CODE"))
              .alias("STATUS_CODE"))
        if {"REQUEST_TIME", "RESPONSE_TIME"} <= set(frame.columns):
            lo, hi = CFG["http_5xx_lat"]
            k = rs.uniform(float(lo), float(hi), n)
            gap = (pl.col("RESPONSE_TIME") - pl.col("REQUEST_TIME"))
            out = out.with_columns(
                pl.when(hs & pl.col("REQUEST_TIME").is_not_null() & pl.col("RESPONSE_TIME").is_not_null())
                  .then(pl.col("RESPONSE_TIME") - gap * pl.Series(k))
                  .otherwise(pl.col("REQUEST_TIME")).alias("REQUEST_TIME"))
        return out
    if series == "transport" and {"DLT_RETRANS_PKT_DN", "DLT_PAYLOAD_PKT_DN"} <= set(frame.columns):
        pay = frame["DLT_PAYLOAD_PKT_DN"].fill_null(0).to_numpy()
        hit = (pay > 0) & (rs.random(n) < p)
        add = np.where(hit, np.maximum(1, np.rint(pay * rs.uniform(0.02, 0.08, n))), 0)
        # 뽑힌 줄만 바꾼다 — 나머지 줄의 NULL(모름)을 0 으로 채우지 않는다(불변규칙 4 · 17)
        return frame.with_columns(
            pl.when(pl.Series(hit))
              .then((pl.col("DLT_RETRANS_PKT_DN").fill_null(0) + pl.Series(add)).cast(frame.schema["DLT_RETRANS_PKT_DN"]))
              .otherwise(pl.col("DLT_RETRANS_PKT_DN")).alias("DLT_RETRANS_PKT_DN"))
    return frame


# ── 평소 HTTP 무응답 — 최종 기록 한 건마다(2026-12-18 · `session.NORESP_PER_RECORD`) ─────────────────────────

#: 몫 — `uplane_session.app_abort` 와 같은 값을 `cli._apply_scenario_switches` 가 넣는다. 옛 동작(세션째 무응답)과
#: 전체 무응답 몫이 같게 하려는 것이다 — 새 기준값이 아니다
NORESP: dict = {"p": 0.01}


def apply_http_noresp(frame: pl.DataFrame, ts: datetime) -> pl.DataFrame:
    """최종 HTTP 기록 한 조각에 평소 무응답을 건마다 따로 얹는다. 스위치가 꺼져 있거나 칸이 없으면 그대로.

    응답이 있던 정상 기록(`STATUS_CODE` 1~499 · `RESPONSE_TIME` > 0)만 고른다 — 장애 주입 · 5xx 가 만든 기록은
    건드리지 않는다. 무응답 표기는 옛 세션 경로(`SessionEngine` 의 `OUT_ABORT`)와 같다: 응답시각 0 · 상태 0.
    `realism_1214` 와 무관하게 돈다(그 스위치를 꺼도 무응답 몫은 남아야 옛 동작과 총량이 같다).
    """
    from .session import NORESP_PER_RECORD
    p = float(NORESP.get("p") or 0.0)
    if (not NORESP_PER_RECORD["on"] or p <= 0 or frame.height == 0
            or not {"STATUS_CODE", "RESPONSE_TIME"} <= set(frame.columns)):
        return frame
    import numpy as np
    n = frame.height
    first = str(frame["IMSI"][0]) if "IMSI" in frame.columns else ""
    rs = np.random.default_rng(zlib.crc32(f"noresp|{ts:%Y%m%d%H%M}|{n}|{first}".encode()))
    sc = frame["STATUS_CODE"].fill_null(0).to_numpy()
    rt = frame["RESPONSE_TIME"].fill_null(0).to_numpy()
    hit = pl.Series((sc > 0) & (sc < 500) & (rt > 0) & (rs.random(n) < p))
    return frame.with_columns([
        pl.when(hit).then(_lit(frame, "RESPONSE_TIME", 0.0)).otherwise(pl.col("RESPONSE_TIME")).alias("RESPONSE_TIME"),
        pl.when(hit).then(_lit(frame, "STATUS_CODE", 0)).otherwise(pl.col("STATUS_CODE")).alias("STATUS_CODE"),
    ])
