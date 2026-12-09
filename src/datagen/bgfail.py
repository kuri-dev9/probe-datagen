"""평소 배경 실패 — 쓰기 직전의 최종 C-Plane 기록에 세 종류 각 몇 %씩(2026-12-10 사용자 「전체 콜 중 일부를 실패하게 ·
3가지 정도로 각각 1%씩」 · 「복제까지 신경 써서 셀에 골고루」).

## 왜 여기서 하나

`success_only: true` 라 평소 콜은 전부 성공이다. 그러면 평소 첫 오류가 0건이라 장애 비교가 「0건 → N건」으로 과장되고,
고객대응 화면의 「최근 실패 콜」도 비었다. 그렇다고 `success_only` 를 끄면 실측 분포가 통째로 나와 비율을 조절할 수 없다.
그래서 그 위에 **비율을 정한 배경 실패**를 얹는다.

**씨앗이 아니라 복제가 끝난 최종 기록에 정한다.** 씨앗에서 정하면 쌍둥이 K-1 개가 똑같이 실패한다. 쌍둥이는 같은 묶음의
다른 셀로 흩어지지만 묶음에 셀이 하나뿐이거나 장애 범위 안이면 제자리에 남아(`replicate` 머리말) 그 셀에 실패가 K건씩 뭉치고,
기록이 하나하나 따로 실패한다고 보고 계산하는 이항 검정(graphio `detector._significant`)이 가짜 장애를 잡는다. 여기서는
기록 한 건마다 따로 정하므로 쌍둥이끼리도 독립이다. 복제를 끈 경우(K = 1)도 같은 자리를 지난다(`PemdbWriter._xdr_frames`).

## 추첨 — 결정적이고 기록마다 독립

C-Plane 에는 `SESSION_ID` 칸이 없다(U-Plane 만 있다). 쌍둥이는 IMSI 가 다르고(`replicate._ids`) 시작 시각도 옮겨지므로
(IMSI, 호 시작 시각, 호 유형)으로 수를 만든다. polars `hash` 는 버전마다 달라질 수 있어 쓰지 않고(`replicate._h` 와 같은 태도)
정수 섞기를 세 번 돌린다. 같은 기록이면 몇 번을 돌려도 같은 결과다.

## 어떤 실패인가 — 새로 지어내지 않는다

장애 주입이 쓰는 콜 흐름 명세(`config/callflow.yaml` 의 `faults`)를 그대로 쓴다 — 원인 코드 · 메시지 · 해제 · 하류 거절이
그 명세의 비율이다. `callflow.inject` 가 한 호를 그 장애 호로 다시 쓰고, 시나리오 경로와 같이 `nr_settle` · `fit_minute` 로
마무리한다(`PemdbGen` 의 C-Plane 루프와 같은 순서).

| 종류 | 구간 | 명세의 장애 | 호 유형 |
| --- | --- | --- | --- |
| `s1ap` | S1AP(2) | `ctxsetup_failure` — 무선 Initial Context Setup 실패 | 명세가 정한 것(접속 · 서비스) |
| `emm` | NAS-EMM(5) | `emm_reject_attach` · `emm_reject_tau` — 가입 · 지역 제한 거절, TAU 거절 | Attach(1) · TAU(5) |
| `s11` | S11(3) | `s11_reject` · `s11_reject_svc` · `s11_retry_timeout` · `s11_retry_timeout_svc` | Attach(1) · Service(3 · 4) |

## 비율의 뜻 — 시도한 콜 전체에 대한 몫

종류마다 실을 수 있는 호 유형이 다르다(TAU 에는 세션 생성이 없다). 그래서 설정값 ``p`` 는 **시도한 콜 전체 중 그 종류로
실패하는 몫**이고, 그 종류를 실을 수 있는 콜 안에서는 ``p ÷ (실을 수 있는 콜의 몫)`` 으로 뽑는다. 몫은 조각(쓰는 단위)마다
센다 — 셀과 무관한 값이라 셀마다 같은 확률이다. 한 콜은 한 종류로만 실패한다(구간을 나눠 뽑는다).

## 건드리지 않는 것

* 시도가 없는 기록(`ATTEMPT_FLAG` ≠ 1)
* 이미 실패 · 절단이거나 첫 오류가 있는 기록 — 주입 장애가 만든 것이다
* U-Plane — 이 모듈은 C-Plane 쓰기에만 걸린다

장애 범위 셀에도 똑같이 깐다 — 실제 망도 장애 중에 배경 실패가 있고, 주입한 실패는 그 위에 더해진다.

설정은 `pemdb1.background_fail: {s1ap, emm, s11}` 이고 모두 0 이면 아무것도 하지 않는다(지금과 같다). 기동 때 한 번
읽는다(`cli._apply_scenario_switches`) — 바꾸면 gen 재시작.
"""
from __future__ import annotations

import random
from datetime import datetime

import polars as pl

#: 종류 → 명세 장애 이름(콜 흐름 명세 `faults`). 순서가 추첨 구간의 순서다
KINDS: dict[str, tuple[str, ...]] = {
    "s1ap": ("ctxsetup_failure",),
    "emm": ("emm_reject_attach", "emm_reject_tau"),
    "s11": ("s11_reject", "s11_reject_svc", "s11_retry_timeout", "s11_retry_timeout_svc"),
}
#: 기동 때 넣는 비율(`configure`). 모두 0 이면 꺼짐
RATES: dict[str, float] = {k: 0.0 for k in KINDS}
#: 실을 수 있는 콜 안에서의 확률 상한 — 실을 수 있는 콜이 아주 적은 조각에서 그 콜이 통째로 실패하지 않게
_Q_MAX = 0.2
_P = 2_147_483_647


def configure(cfg: dict | None) -> None:
    """`pemdb1.background_fail` 을 넣는다. 모르는 키는 멈춘다 — 오타가 「꺼진 채 돌았다」로 끝나지 않게"""
    cfg = dict(cfg or {})
    if bad := [k for k in cfg if k not in KINDS]:
        raise ValueError(f"pemdb1.background_fail 의 모르는 종류: {bad} — 쓸 수 있는 것: {list(KINDS)}")
    for k in KINDS:
        v = float(cfg.get(k, 0.0) or 0.0)
        if not 0.0 <= v < 0.5:
            raise ValueError(f"pemdb1.background_fail.{k} = {v} — 0 이상 0.5 미만이어야 한다")
        RATES[k] = v


def active() -> bool:
    return any(v > 0 for v in RATES.values())


_ELIG: dict[str, dict[str, tuple[str, ...]]] = {}


def _eligible() -> dict[str, dict[str, tuple[str, ...]]]:
    """종류 → 호 유형(문자열) → 그 유형에 실을 수 있는 명세 장애들. 명세에서 한 번 만든다"""
    if not _ELIG:
        from . import callflow
        spec = callflow._spec()
        for kind, names in KINDS.items():
            by: dict[str, list[str]] = {}
            for n in names:
                f = spec.faults[n]
                for ct in (f.inject_call_types or spec.call_types_for(f)):
                    by.setdefault(str(int(ct)), []).append(n)
            _ELIG[kind] = {ct: tuple(v) for ct, v in by.items()}
    return _ELIG


def _mix(h: pl.Expr) -> pl.Expr:
    """정수 섞기 한 번 — 2^31 안에서 곱 · xor(`replicate._h` 처럼 polars `hash` 를 쓰지 않는다)"""
    h = h.xor(h // 65_536)
    return (h * 73_244_475) % _P


def draw(frame: pl.DataFrame, salt: int = 0) -> pl.Expr:
    """기록마다 [0, 1) 의 고른 수 — (IMSI, 호 시작 시각, 호 유형)으로만 정한다"""
    imsi = pl.col("IMSI").str.slice(-9).cast(pl.Int64, strict=False).fill_null(0)
    t = (pl.col("CALL_START_TIME").cast(pl.Float64, strict=False).fill_null(0.0) * 1e6).cast(pl.Int64) % _P
    ct = pl.col("CALL_TYPE").cast(pl.Int64, strict=False).fill_null(0)
    h = (imsi % _P * 40_503 + t % 65_521 * 2_654_435 + ct * 97_531 + salt * 7_919) % _P
    h = _mix(_mix(_mix(h + t // 65_521 % 65_521)))
    return h.cast(pl.Float64) / _P


def apply(frame: pl.DataFrame, fields: list[str], ts: datetime,
          widths: list[int | None] | None = None) -> pl.DataFrame:
    """한 조각에 배경 실패를 넣는다. ``fields`` 는 ``frame`` 의 `EVENT_TIME` 다음 칸들의 규격 필드명(위치 대응 ·
    `XdrMapping.fields`). 바꾼 기록 말고는 그대로이고 행 순서도 그대로다"""
    if not active() or not frame.height:
        return frame
    from . import callflow
    from . import scenarios as S
    elig = _eligible()
    ok = ((pl.col("ATTEMPT_FLAG") == "1") & (pl.col("SUCCESS_FLAG") == "1")
          & (pl.col("DROP_FLAG") != "1")
          & pl.col("FIRST_ERROR_INTERFACE_PROTOCOL").fill_null("0").is_in(["0", ""]))
    x = frame.with_columns(ok.fill_null(False).alias("_ok"), draw(frame).alias("_u"))
    base = x.filter(pl.col("_ok"))
    n_att = int((frame.get_column("ATTEMPT_FLAG") == "1").sum())
    if not n_att or not base.height:
        return frame
    # 종류마다 실을 수 있는 콜 안의 확률 — 시도한 콜 전체 중 몫이 설정값이 되게(머리말 「비율의 뜻」)
    att_ct = frame.filter(pl.col("ATTEMPT_FLAG") == "1").get_column("CALL_TYPE")
    bands: list[tuple[str, float, float]] = []
    lo = 0.0
    for kind, p in RATES.items():
        if p <= 0:
            continue
        share = float(att_ct.is_in(list(elig[kind])).sum()) / n_att
        if share <= 0:
            continue
        q = min(_Q_MAX, p / share)
        bands.append((kind, lo, lo + q))
        lo += q
    if not bands:
        return frame
    pick = pl.lit(None, dtype=pl.String)
    for kind, a, b in reversed(bands):
        pick = (pl.when((pl.col("_u") >= a) & (pl.col("_u") < b)
                        & pl.col("CALL_TYPE").is_in(list(elig[kind]))).then(pl.lit(kind)).otherwise(pick))
    x = x.with_row_index("_i").with_columns(pl.when(pl.col("_ok")).then(pick).otherwise(None).alias("_k"))
    hit = x.filter(pl.col("_k").is_not_null())
    if not hit.height:
        return frame
    cols = frame.columns
    body = cols[1:]                                   # EVENT_TIME 다음 — 생성기 필드 순서
    index = {f: i for i, f in enumerate(fields)}
    slot = ts.timestamp()
    out_rows = []
    for row in hit.select(["_i", "_k", "_u", *body]).iter_rows():
        i, kind, u = row[0], row[1], row[2]
        vals = ["" if v is None else str(v) for v in row[3:]]
        rec = S.Rec(vals, index, "lte_call")
        names = elig[kind].get(rec.get("call_type"), ())
        if not names:
            continue
        # 장애 고르기 · 단계 추첨 — 같은 기록이면 같은 결과(추첨 수에서 씨앗을 만든다)
        rng = random.Random(int(u * _P) * 31 + len(kind))
        name = names[rng.randrange(len(names))]
        if not callflow.inject(rec, name, rng):
            continue                                  # 끊을 단계를 못 밟는 호 — 손대지 않는다(`callflow.inject`)
        S.nr_settle(rec)
        S.fit_minute(rec, slot)
        out_rows.append([i, *rec.values])
    if not out_rows:
        return frame
    changed = pl.DataFrame(out_rows, schema={"_i": pl.UInt32, **{c: pl.String for c in body}}, orient="row")
    if widths is not None:                            # 쓰기 폭(`PemdbWriter._xdr_frames` 와 같은 절단)
        changed = changed.with_columns([pl.col(c).str.slice(0, w) for c, w in zip(body, widths[1:]) if w is not None])
    keep = frame.with_row_index("_i")
    changed = changed.join(keep.select("_i", cols[0]), on="_i", how="left")
    merged = pl.concat([keep.join(changed.select("_i"), on="_i", how="anti"), changed.select(keep.columns)], how="vertical")
    return merged.sort("_i").drop("_i")
