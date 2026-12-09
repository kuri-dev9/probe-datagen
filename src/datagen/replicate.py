"""씨앗 1분을 K배로 — **복제기**(2026-12-08 사용자 「100% XDR 을 만들어 낸다 생각하지 말고 복제해서 쓰는 방식」).

## 왜

목표는 분당 호 100만 건 · 1분 활성 가입자 약 50만 명이다. 생성기는 기록을 한 건씩 만들어 서버에서 분당 약 7만 호가
한계다(야간 보고 1208 §7). 그래서 생성기는 **씨앗**(지금 규모)을 그대로 만들고 — 이동 · 행사장 · 장애 주입이 모두 씨앗에
걸린다 — 쓰기 직전에 이 모듈이 표째로 K배 늘린다. 1분 100만 행에 1초 안쪽이다(맥스 시제품 실측, 로컬 맥).

## 쌍둥이

씨앗 가입자 한 명에게 쌍둥이 ``k = 1..K-1`` 이 붙는다(``k = 0`` 은 원본 그대로). 쌍둥이의 값은 **(씨앗 IMSI, k) 로만**
정한다 — 난수를 쓰지 않아 매 분 같은 쌍둥이가 같은 사람이고, C-Plane 과 U-Plane 이 같은 사람 · 같은 셀로 이어진다.

| 칸 | 바꾸는 법 |
| --- | --- |
| IMSI · MDN | 씨앗 순번(`identity._scatter` 의 역)에 ``k × stride`` 를 더한 순번으로 `synth_imsi` · `synth_mdn` 과 같은 규칙 |
| IMEI · VENDOR · MODEL | 씨앗에 나온 기종 가운데 하나. TAC 는 그 기종의 것(쌍둥이 순번 백만 단위마다 그 기종의 TAC 변형) — IMEI 가 겹치지 않는다 |
| 셀(FIRST · LAST · INTERVAL_FIRST · OLD_CALL_LAST · U-Plane) | 같은 묶음(`cell_group` — 시군구 · NR 가능 · MME · SGW · PGW · IMS PGW) 안의 k 번째 다른 셀. TAC 도 그 셀 것 |
| 앱 | 같은 `APP_GROUP_CODE` 안의 다른 앱(그 계열의 대표 행에서 앱 칸을 통째로) |
| SESSION_ID | 끝에 쌍둥이 번호 두 자리 |
| 시각 | 호 시작 · 끝(epoch)을 같은 양만큼 ±10초 — 분 귀속 `EVENT_TIME` 은 그대로 |
| 측정값 | RTT · 응답 시간 · 전송 시간 ±5% |

## 셀에 고정된 성질은 묶음 열쇠로 지킨다(2026-12-08)

시군구만 보고 섞었더니 복제 ×3 에서 N-02(NR 레그 연결률) · N-01 이상징후가 이어서 열렸다. NR 가능 여부는 eNB 에 고정이고
(`PemdbGen._nr_on` · 약 40%) 단말의 5G 능력 · NR 시각 · 망 모드는 기록에 실려 있으므로, NR 불가 eNB 의 5G 단말 기록(NR 시각 0)이
NR 가능 셀로 들어가 연결률을 끌어내리고 반대쪽은 NR 불가 셀에 NR 성공 · SA 를 만들었다. 장비도 같다 — 셀이 어느 MME · SGW ·
PGW 밑인지는 셀에 고정이고(`Cell.*_id` · TA 목록으로 정함) 기록의 장비 칸은 씨앗 것이라, 다른 장비 밑 셀로 옮기면 graphio 가
관측 호로 그리는 셀 → 장비 경로(`PM_LINK_CELL_NODE_1M`)가 섞이고 장비 장애가 그 장비 밖 셀로 번진다. 그래서 셀 대응은
(시군구, NR 가능, MME, SGW, PGW, IMS PGW) 이 같은 셀끼리만 만든다. 묶음에 셀이 하나면 제자리다. 장비 재배정(`PemdbGen.reassign`)은
셀의 장비를 실행 중에 바꾸므로 분마다 장비 서명을 보고 바뀌었으면 대응을 다시 만든다(`refresh`).

## 장애가 번지지 않게

장애는 씨앗에 걸려 있다. 복제본을 멀쩡한 셀로 옮기면 실패 기록이 장애 범위 밖으로 번진다. 그래서 그 분에 걸린 주입의
범위(`fault_scope`)는 **옮기지 않는다** — 대상 셀 · 대상 eNB 의 셀 · 핸드오버 쌍 · 그 주변 셀에서 난 기록은 쌍둥이도
제자리, 대상 기종 · 대상 앱의 기록은 기종 · 앱을 바꾸지 않고 다른 기록이 그 기종 · 앱으로 바뀌어 들어오지도 않는다.
장비(SGW · PGW · MME) · APN 칸은 원래 바꾸지 않으므로 그 축의 장애는 그대로 따라간다 — 셀도 **같은 장비 밑의 셀로만**
옮기므로(`cell_group`) 관측 경로(셀 → 장비)가 씨앗과 같다. 시군구 · 시도 장애는 셀이 같은
시군구 안에서만 움직이므로 번지지 않는다. 비율 지표는 씨앗과 같고 건수 · 인원은 K배다.

``K = 1`` 이면 아무것도 하지 않는다(`Replicator` 를 만들지 않는 것과 같다).
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from datetime import timedelta

import polars as pl

from .identity import _AFFINE, _AFFINE_MDN, tac_for

#: 쌍둥이 셀 대응의 걸음 — 셀 수와 서로소인 큰 소수면 k 마다 다른 셀이 고르게 나온다
_STEP = 7919
#: 쌍둥이 IMEI 의 TAC 변형 걸음(`_ids` — SNR 6자리를 넘는 순번)
_TAC_STEP = 104_729
_MSIN_MOD = 10 ** 8
_A, _B = _AFFINE[8]
_A_INV = pow(_A, -1, _MSIN_MOD)
#: 칸 이름 → 같은 행에서 함께 바뀌는 (eNB, 셀, TAC) 칸. TAC 칸이 없으면 None
CPLANE_LOC = (("FIRST_ENB_ID", "FIRST_CELL_ID", None),
              ("LAST_ENB_ID", "LAST_CELL_ID", None),
              ("INTERVAL_FIRST_ENB_ID", "INTERVAL_FIRST_CELL_ID", "INTERVAL_FIRST_TAC"),
              ("OLD_CALL_LAST_ENB_ID", "OLD_CALL_LAST_CELL_ID", "OLD_CALL_LAST_TAC"))
UPLANE_LOC = (("ENB_ID", "CELL_ID", None),)
#: 같은 양만큼 옮기는 epoch 칸(차이가 지표다 — 하나만 옮기면 응답 시간이 바뀐다)
EPOCH_COLS = {"lte_call": ("CALL_START_TIME", "CALL_END_TIME"),
              "http": ("REQUEST_TIME", "RESPONSE_TIME"),
              "dns": ("REQUEST_FIRST_TIME", "RESPONSE_TIME")}
#: ±5% 흔드는 측정값(시간 꼴만 — 크기 · 건수는 비율의 분자 · 분모라 그대로 둔다)
JITTER_COLS = ("CALL_DURATION_TIME", "INITIAL_ACCESS_DURATION", "INITIAL_CORE_DURATION",
               "UPLINK_RTT_TIME", "DNLINK_RTT_TIME", "DLT_THROUGHPUT_TIME_UP", "DLT_THROUGHPUT_TIME_DN",
               "THROUGHPUT_TIME_UP", "THROUGHPUT_TIME_DN")
#: 앱 하나를 이루는 칸(계열마다 있는 것만) — 앱을 바꾸면 통째로 바꾼다
APP_COLS = ("APP_ID", "APP_IP", "APP_IPV6", "APP_PORT", "HOST", "HOST_SITE", "CLIENT_HELLO_DOMAIN", "QUERY_NAME")


@dataclass
class Scope:
    """그 분에 걸린 주입의 범위 — 이 안의 기록은 옮기지 않는다(머리말 「장애가 번지지 않게」)"""
    cells: set[str] = field(default_factory=set)            # "eNB-셀"
    models: set[tuple[str, str]] = field(default_factory=set)
    apps: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    hosts: set[str] = field(default_factory=set)


def fault_scope(pgen, minute: int) -> Scope:
    """그 분에 걸린 주입(`Scenario.covers`)의 범위. 대상 셀 · 핸드오버 쌍 · 대상 eNB(정지 · 소등 B) 의 셀과 그 주변 셀
    (`Generator.near_cells` — 재배치 · 행사장이 기록을 옮겨 놓는 자리)"""
    gen = pgen.gen
    out = Scope()
    idx_of = gen.cell_index
    by_enb: dict[str, list[int]] = {}
    for i, c in enumerate(gen.cells):
        by_enb.setdefault(str(c.enb_id), []).append(i)
    core: set[int] = set()
    #: 주변 셀(`near_cells`)까지 범위로 넓힐 셀 — **콜을 다른 셀로 옮겨 놓는 종류의 대상만**(2026-12-09 서버 1회차 F-935).
    #: 5G 접속 불량처럼 기록 칸만 바꾸는 종류까지 반경 1km 를 범위로 잡으면 그 안 셀의 쌍둥이가 섞이지 못하고 제자리에
    #: 쌓여(×4 = 자기 콜 4배) 넣지 않은 「통화 몰림」이 잡혔다. 옮기는 종류는 등록부에서 가져온다 — 셀 배율(`BOOSTERS`) ·
    #: 재배치(`RELOCATORS`) · 데려온 사람(`PemdbGen.CROWD_KINDS`). 손으로 적은 목록을 두지 않는다
    movers = _mover_kinds(pgen)
    spread: set[int] = set()
    for sc in gen.scenarios:
        if not sc.covers(minute):
            continue
        t = sc.target
        mine: set[int] = set()
        for k in sc.active_cells(minute) or ():
            if k in idx_of:
                mine.add(idx_of[k])
            out.cells.add(k)
        for a, b in t.cell_pairs or ():
            for k in (a, b):
                if k in idx_of:
                    mine.add(idx_of[k])
                out.cells.add(k)
        for e in (t.enb_id, t.shift_to):
            if e is not None:
                mine.update(by_enb.get(str(e), ()))
        core |= mine
        if getattr(sc, "kind", None) in movers:
            spread |= mine
        if t.vendor_model:
            out.models.add(tuple(t.vendor_model))
        if t.app_id:
            out.apps.add(str(t.app_id))
        if t.app_group:
            out.groups.add(str(t.app_group))
        for h in (*(t.app_hosts or ()), t.domain):
            if h:
                out.hosts.add(str(h))
    for i in list(spread):
        core.update(gen.near_cells(i))
    out.cells.update(gen.cells[i].cell_key for i in core)
    # 소등 B(`shift_to`)는 평소 셀 목록 밖이다(`PemdbGen.standby`) — 셀 키를 직접 넣는다
    # `standby` 는 eNB → 셀 목록 사전이다(`PemdbGen.__init__`) — 키가 eNB 다
    for enb, cells in (getattr(pgen, "standby", None) or {}).items():
        if any(sc.covers(minute) and str(sc.target.shift_to) == str(enb) for sc in gen.scenarios):
            out.cells.update(c.cell_key for c in cells)
    return out


def _mover_kinds(pgen) -> frozenset:
    """콜을 다른 셀로 옮겨 놓는 장애 종류(`fault_scope` 의 주변 셀 넓히기) — 시나리오 등록부에서 모은다"""
    from . import scenarios as S
    return frozenset(set(S.BOOSTERS) | set(S.RELOCATORS) | set(getattr(pgen, "CROWD_KINDS", ()) or ()))


def cell_group(c, nr_on=None) -> str:
    """셀 대응 묶음 열쇠 — 이 값이 같은 셀끼리만 쌍둥이가 오간다(머리말 「셀에 고정된 성질」)"""
    nr = "" if nr_on is None else ("1" if nr_on(str(c.enb_id)) else "0")
    return "|".join((str(c.adm_sgg_cd or ""), nr,
                     *(str(getattr(c, a, "")) for a in ("mme_id", "sgw_id", "pgw_id", "ims_pgw_id"))))


class Replicator:
    """씨앗 한 분의 프레임을 K배로(머리말). ``stride`` 는 씨앗 순번의 상한보다 커야 한다 — 쌍둥이 순번이 씨앗 · 다른
    쌍둥이와 겹치지 않는다. ``chunk`` 는 한 번에 펼칠 쌍둥이 수(최대 메모리)"""

    def __init__(self, cells, k: int, stride: int, chunk: int = 4, nr_on=None, lag: bool = True,
                 app_mix: bool = False, lag_fresh: bool = True):
        if k < 1:
            raise RuntimeError(f"replicate_k 는 1 이상이다: {k}")
        if (int(stride) + 10) * k >= _MSIN_MOD:
            raise RuntimeError(f"쌍둥이 순번이 IMSI 8자리를 넘는다 — stride {stride:,} × K {k} ≥ 10^8")
        # 걸음 끝자리를 1 로 — 10 의 배수 근처면 아핀 사상 뒤에도 쌍둥이 IMSI 끝자리가 씨앗과 같아 보인다
        stride = int(stride) + (11 - int(stride) % 10) % 10
        self.k, self.stride, self.chunk = int(k), stride, max(1, int(chunk))
        self.scope = Scope()
        self._cell_list = cells
        #: eNB → NR 을 낼 수 있나(`PemdbGen._nr_on`). 없으면 묶음 열쇠에서 뺀다(시험 · 옛 호출)
        self._nr_on = nr_on
        self._sig = None
        self.refresh()
        #: 쌍둥이 단말 후보 — 씨앗 C-Plane 에 나온 기종. 분마다 늘려 간다(처음 본 기종을 더한다)
        self._devices: dict[tuple[str, str], str] = {}
        #: 계열 → [(분 시각, 씨앗 표)] — 쌍둥이 k 가 k 분 전 씨앗을 쓴다(`_expand` · 「쌍둥이는 k 분 늦은 씨앗」). 최근 K−1 분만
        self._hist: dict[str, list] = {}
        #: 분 → 그 분에 걸려 있던 주입 범위(`lag_fresh`). 계열과 무관하게 분마다 하나다
        self._scopes: dict = {}
        #: 지난 분을 쓰나(`pemdb1.replicate_lag` · 기본 켬). 끄면 옛 동작(같은 분 씨앗)
        self.lag = bool(lag)
        #: 쌍둥이 앱을 같은 분류 안 다른 앱으로 섞나(`pemdb1.replicate_app_mix` · 기본 끔 · 2026-12-10 F-962). 켜면 옛 동작
        self.app_mix = bool(app_mix)
        #: 지난 분 씨앗 가운데 **그때 범위**에 든 기록도 지금 분 씨앗으로 바꾸나(`pemdb1.replicate_lag_fresh` · 기본 켬 ·
        #: 2026-12-10 F-961). 끄면 지금 범위의 셀만 바꾼다(옛 동작)
        self.lag_fresh = bool(lag_fresh)

    # -- 셀 대응 ------------------------------------------------------------

    def refresh(self) -> bool:
        """셀 대응(`cmap`)을 만든다 — 장비 서명이 그대로면 그냥 돌아간다. 다시 만들었으면 True.

        NR 가능 여부는 eNB 해시라 실행 중에 바뀌지 않는다. 장비는 재배정(`PemdbGen.reassign`)이 바꾼다"""
        cells = self._cell_list
        sig = hash(tuple(tuple(getattr(c, a, None) for a in ("mme_id", "sgw_id", "pgw_id", "ims_pgw_id")) for c in cells))
        if sig == self._sig:
            return False
        self._sig = sig
        rows = [(str(c.enb_id), str(c.cell_id), str(c.tac), str(c.adm_sgg_cd or ""), cell_group(c, self._nr_on))
                for c in cells]
        # 셀 목록 순서에 기대지 않는다 — 정렬해 두면 셀 목록이 같은 한 재시작해도 쌍둥이가 같은 셀로 간다
        geo = (pl.DataFrame(rows, schema=["ENB", "CELL", "TAC", "SGG", "G"], orient="row").unique(["ENB", "CELL"], keep="first")
               .sort("G", "ENB", "CELL")
               .with_columns(pl.int_range(pl.len()).over("G").alias("i"), pl.len().over("G").alias("n")))
        ks = pl.DataFrame({"k": list(range(1, self.k))}, schema={"k": pl.Int32})
        # **원본과 같은 셀은 고르지 않는다**(2026-12-09 사용자 「같은 칸에 넣지 않는 건 어느 정도 당연 · 무조건일 필요는 없다」) —
        # 걸음이 묶음 크기의 배수에 걸려 제자리가 나오면 다음 셀로 한 칸 민다. 묶음에 셀이 하나면 그대로 제자리다(묶음 열쇠는 그대로)
        j0 = (pl.col("i") + pl.col("k") * _STEP) % pl.col("n")
        cm = geo.join(ks, how="cross").with_columns(
            pl.when((j0 == pl.col("i")) & (pl.col("n") > 1)).then((j0 + 1) % pl.col("n")).otherwise(j0).alias("j"))
        #: (eNB, 셀, k) → 쌍둥이 셀. 시군구를 모르는 셀(빈 코드)은 그 셀끼리 한 묶음이 되지 않게 제자리
        self.cmap = (cm.join(geo.select("G", pl.col("i").alias("j"), pl.col("ENB").alias("ENB2"),
                                        pl.col("CELL").alias("CELL2"), pl.col("TAC").alias("TAC2")), on=["G", "j"])
                     .with_columns(pl.when(pl.col("SGG") == "").then(pl.col("ENB")).otherwise(pl.col("ENB2")).alias("ENB2"),
                                   pl.when(pl.col("SGG") == "").then(pl.col("CELL")).otherwise(pl.col("CELL2")).alias("CELL2"),
                                   pl.when(pl.col("SGG") == "").then(pl.col("TAC")).otherwise(pl.col("TAC2")).alias("TAC2"))
                     .select("ENB", "CELL", "k", "ENB2", "CELL2", "TAC2"))
        self._scoped = None
        return True

    def _scoped_cmap(self) -> pl.DataFrame:
        """이 분 범위(`scope.cells`)를 피해 간 셀 대응 — 범위가 비면 `cmap` 그대로.

        **쌍둥이가 범위 안 셀로 가게 되면 원래 셀에 남기지 않고, 범위 안 셀이 보내던 곳으로 보낸다**(2026-12-09 서버
        1회차 F-935). 전에는 남겼다 — 장애 주변 셀의 쌍둥이가 제자리에 쌓여 그 셀이 자기 콜의 K배가 됐고(평소 135 →
        195), 넣지 않은 「통화 몰림」이 잡혔다.

        `cmap` 은 k 마다 묶음 안 1:1 짝짓기다. 범위 안 셀의 쌍둥이는 제자리(`_stay`)라 그 셀이 보내던 곳 하나가 빈다 —
        막힌 쌍둥이 수와 빈자리 수가 언제나 같다. 그래서 막힌 쌍둥이는 짝을 따라 범위 밖이 나올 때까지 건너가 그 빈자리로
        간다. 모든 셀이 평소와 같은 몫(K)을 받고, 범위와 무관한 쌍둥이는 하나도 움직이지 않는다. 다음 셀로 미는 방식은
        범위 바로 뒤 셀에 몫이 겹쳤다(시험 흉내 400 → 700). 묶음 열쇠(시군구 · NR · 장비)는 그대로다"""
        cells = frozenset(self.scope.cells or ())
        if not cells:
            return self.cmap
        key = (self._sig, self.k, cells)
        if self._scoped is not None and self._scoped[0] == key:
            return self._scoped[1]
        nxt = {(e, c, k): (e2, c2, t2) for e, c, k, e2, c2, t2 in self.cmap.iter_rows()}
        rows = []
        for (e, c, k), dst in nxt.items():
            if f"{e}-{c}" not in cells:
                hop = 0
                while f"{dst[0]}-{dst[1]}" in cells and hop < len(nxt):
                    dst = nxt.get((dst[0], dst[1], k), (e, c, dst[2]))
                    hop += 1
            rows.append((e, c, k, *dst))
        out = pl.DataFrame(rows, schema={"ENB": pl.String, "CELL": pl.String, "k": pl.Int32, "ENB2": pl.String,
                                         "CELL2": pl.String, "TAC2": pl.String}, orient="row")
        self._scoped = (key, out)
        return out

    def set_k(self, k: int) -> bool:
        """배수를 실행 중에 바꾼다(2026-12-08 사용자 「gen-ui 에 설정값으로 · 재시작 없이」). 바뀌었으면 True.

        쌍둥이 ``k`` 의 값은 (씨앗, k) 로만 정해지므로 배수를 바꿔도 남는 쌍둥이는 같은 사람 · 같은 셀이다 —
        늘리면 뒤에 새 쌍둥이가 붙고 줄이면 뒤 쌍둥이가 빠진다. 셀 대응(`cmap`)은 k 범위가 달라져 다시 만든다.
        IMSI 8자리를 넘는 배수는 받지 않는다(생성자와 같은 검사)"""
        k = int(k)
        if k < 1:
            raise RuntimeError(f"replicate_k 는 1 이상이다: {k}")
        if (self.stride + 10) * k >= _MSIN_MOD:
            raise RuntimeError(f"쌍둥이 순번이 IMSI 8자리를 넘는다 — stride {self.stride:,} × K {k} ≥ 10^8")
        if k == self.k:
            return False
        self.k = k
        self._sig = None
        self.refresh()
        return True

    # -- 분마다 ------------------------------------------------------------

    def set_scope(self, scope: Scope) -> None:
        self.scope = scope
        # 재배정이 셀의 장비를 바꿨으면 대응을 다시 — 그 분부터 새 장비 밑 셀끼리 섞는다
        self.refresh()

    def cplane(self, frame: pl.DataFrame) -> pl.DataFrame:
        """K배 한 표 — 시험 · 비교용. 쓰는 길은 조각(`iter_cplane`)이다"""
        return pl.concat(list(self.iter_cplane(frame)), how="vertical")

    def uplane(self, series: str, frame: pl.DataFrame) -> pl.DataFrame:
        return pl.concat(list(self.iter_uplane(series, frame)), how="vertical")

    def iter_cplane(self, frame: pl.DataFrame, norep=None):
        """원본 한 조각 + 쌍둥이 묶음(`chunk`)마다 한 조각 — `raw_parquet.write_minute_parts` 가 차례로 쓴다. 쓰고 나면 그 조각은 놓는다.

        ``norep`` 은 복제하지 않을 행 번호(주입이 새로 더한 호 · `pemdb1.last_norep_rows`) — 원본 한 벌만 나간다"""
        if self.k == 1 or not frame.height:
            yield frame
            return
        if norep:
            mask = pl.Series("_norep", [False] * frame.height)
            mask = mask.scatter(sorted(set(int(i) for i in norep if 0 <= int(i) < frame.height)), True)
            frame = frame.with_columns(mask)
        for v, m in frame.select("VENDOR", "MODEL").unique().iter_rows():
            if v and m and (v, m) not in self._devices:
                self._devices[(v, m)] = tac_for(v, m)
        yield from self._expand(frame, "lte_call", CPLANE_LOC, first=("FIRST_ENB_ID", "FIRST_CELL_ID"))

    def iter_uplane(self, series: str, frame: pl.DataFrame):
        if self.k == 1 or not frame.height:
            yield frame
            return
        yield from self._expand(frame, series, UPLANE_LOC, first=("ENB_ID", "CELL_ID"))

    # -- 안쪽 --------------------------------------------------------------

    def _expand(self, frame: pl.DataFrame, series: str, locs, first: tuple[str, str]):
        sc = self.scope
        norep = "_norep" in frame.columns
        cols = [c for c in frame.columns if c != "_norep"]
        key = lambda e, c: pl.concat_str([pl.col(e).cast(pl.String), pl.lit("-"), pl.col(c).cast(pl.String)])  # noqa: E731
        stay = key(*first).is_in(list(sc.cells))
        if "LAST_ENB_ID" in cols:
            stay = stay | key("LAST_ENB_ID", "LAST_CELL_ID").is_in(list(sc.cells))
        stay = stay.fill_null(False)
        # 주입이 새로 더한 호(`_norep`)는 원본 한 벌만 — 쌍둥이 재료에서 뺀다
        seed = frame.filter(~pl.col("_norep")).select(cols) if norep else frame
        base = seed.with_columns(stay.alias("_stay"), pl.int_range(pl.len()).alias("_row"))
        apps = self._app_table(seed) if ("APP_GROUP_CODE" in cols and self.app_mix) else None
        dev = self._device_table() if "IMEI" in cols else None
        slot = frame.get_column("EVENT_TIME")[0] if "EVENT_TIME" in cols and frame.height else None
        past = self._past(series, slot)
        self.keep(series, frame, sc)
        yield frame.select(cols)
        for lo in range(1, self.k, self.chunk):
            ks = list(range(lo, min(self.k, lo + self.chunk)))
            x = pl.concat([self._twin_source(base, past.get(k), k, stay, slot, cols) for k in ks], how="vertical")
            x = self._ids(x, dev)
            x = self._cells(x, locs)
            if apps is not None:
                x = self._apps(x, apps)
            if "SESSION_ID" in cols:
                x = x.with_columns((pl.col("SESSION_ID") + pl.col("k").cast(pl.String).str.zfill(2)).alias("SESSION_ID"))
            x = self._times(x, series)
            yield x.select(cols)
            del x

    # -- 쌍둥이는 k 분 늦은 씨앗 (2026-12-09) -------------------------------
    #
    # 같은 분 씨앗을 베끼면 쌍둥이의 처리 시간 · 저속 여부가 씨앗과 거의 같다(±5%) — 한 칸에 같은 씨앗의 쌍둥이가 겹치면
    # 서로 독립이 아닌 사람을 독립으로 세어 판정 점수(z)의 흔들림이 1.0 → 1.18 로 커졌다(에스터 12-09 · U-15 저속 비율 잡음
    # 1시간 9 → 42건). 사용자 「현재 시간의 복제본을 굳이 현재 시간에 둘 필요가 없다」 — 쌍둥이 k 는 **k 분 전 씨앗**을 쓴다.
    # 시각 칸(epoch)은 정확히 k 분 당겨 지금 분 안에 넣고 분 귀속 칸은 지금 분이다. 쌍둥이 k 는 분마다 같은 지연이라 세션 ·
    # 이동이 씨앗의 k 분 늦은 모습으로 이어진다. **장애 범위(`Scope`) 안의 기록은 지금 분 씨앗만** 쓴다 — 지난 분은 장애 전
    # 모습이라 장애가 묽어진다. 그래서 지난 분 표에서는 지금 범위 안 셀의 기록을 빼고, 지금 분의 범위 안 기록을 더한다.
    # 지난 분이 없으면(시작 · 재시작 · 빈 분) 지금 분 씨앗을 쓴다(옛 동작)

    def _past(self, series: str, slot) -> dict:
        """계열의 지난 씨앗 표를 ``{k: 표}`` 로 — k 분 전이 있는 것만. 그리고 이번 분 씨앗을 보관에 넣는다(최근 K−1 분)"""
        if not self.lag or slot is None:
            return {}
        hist = self._hist.setdefault(series, [])
        have = {t: f for t, f in hist}
        out = {k: have[slot - timedelta(minutes=k)] for k in range(1, self.k) if slot - timedelta(minutes=k) in have}
        return out

    def keep(self, series: str, frame: pl.DataFrame, scope: Scope | None = None) -> None:
        """이번 분 씨앗(주입이 더한 호 뺀 것)을 보관한다 — 다음 분들의 쌍둥이 재료"""
        if not self.lag or self.k <= 1 or not frame.height or "EVENT_TIME" not in frame.columns:
            return
        if "_norep" in frame.columns:
            frame = frame.filter(~pl.col("_norep")).drop("_norep")
        if not frame.height:            # 그 분이 전부 주입이 더한 콜이면 보관할 씨앗이 없다
            return
        slot = frame.get_column("EVENT_TIME")[0]
        hist = [(t, f) for t, f in self._hist.get(series, []) if t != slot] + [(slot, frame)]
        self._hist[series] = sorted(hist, key=lambda tf: tf[0])[-max(0, self.k - 1):] if self.k > 1 else []
        self._scopes[slot] = scope or Scope()
        # K 분 동안 둔다 — 보관 표(K−1 분)보다 한 분 길다. 이 분의 쌍둥이가 k=K−1 분 전 범위를 `keep` 뒤에 찾는다
        self._scopes = {t: v for t, v in self._scopes.items() if t > slot - timedelta(minutes=self.k)}

    def _twin_source(self, base: pl.DataFrame, past, k: int, stay: pl.Expr, slot, cols=None) -> pl.DataFrame:
        """쌍둥이 k 의 재료 — k 분 전 씨앗(범위 밖 기록만, 시각 k 분 당김) + 지금 분 씨앗의 범위 안 기록. 없으면 지금 분 씨앗.

        **「범위」는 지금 범위와 그 지난 분의 범위를 합친 것이다**(`lag_fresh` · 2026-12-10). 전에는 지금 범위의 셀만 봤다 —
        03:24 에 1분 돌고 취소된 14번(기종 대상 · F-959)의 접속 실패가 03:25~03:27 쌍둥이로 세 분 더 나왔고(그때 범위였으나
        지금은 범위 밖), 기종 · 앱 대상 장애는 지금 범위여도 지난 분(장애 전) 기록이 섞여 묽어졌다. 그때든 지금이든 범위에
        든 기록은 지금 분 씨앗만 쓴다 — 지금 장애 중이면 장애 모습, 이미 끝났으면 정상 모습이다"""
        kk = pl.lit(k, dtype=pl.Int32).alias("k")
        if past is None:
            return base.with_columns(kk)
        then = self._scopes.get(slot - timedelta(minutes=k)) if slot is not None else None
        if self.lag_fresh:
            cols = cols or [c for c in base.columns if not c.startswith("_")]
            m_now = self._scope_mask(cols, self.scope) | stay
            m = m_now | self._scope_mask(cols, then) if then is not None else m_now
            now_in = base.filter(pl.col("_stay") | m)
            old = past.with_columns(stay.alias("_stay")).filter(~(pl.col("_stay") | m))
        else:
            now_in = base.filter(pl.col("_stay"))
            old = past.with_columns(stay.alias("_stay")).filter(~pl.col("_stay"))
        old = self._shift_epoch(old, 60.0 * k).with_columns(pl.lit(slot).cast(base.schema["EVENT_TIME"]).alias("EVENT_TIME"))
        # 행 번호는 씨앗 순번을 못 읽는 기록의 결정론 수(`_ids`)다 — 지난 분 표 안에서 다시 매긴다(지금 분 것과 겹치지 않게 뒤로)
        old = old.with_columns((pl.int_range(pl.len()) + base.height).alias("_row"))
        return pl.concat([now_in.with_columns(kk), old.select(base.columns).with_columns(kk)], how="vertical")

    @staticmethod
    def _scope_mask(cols, sc: Scope | None) -> pl.Expr:
        """이 범위(셀 · 기종 · 앱 · 분류 · 도메인)에 든 기록 — 그 계열에 있는 칸만 본다. 범위가 비면 거짓"""
        m = pl.lit(False)
        if sc is None:
            return m
        key = lambda e, c: pl.concat_str([pl.col(e).cast(pl.String), pl.lit("-"), pl.col(c).cast(pl.String)])  # noqa: E731
        if sc.cells:
            for e, c in (("FIRST_ENB_ID", "FIRST_CELL_ID"), ("LAST_ENB_ID", "LAST_CELL_ID"), ("ENB_ID", "CELL_ID")):
                if e in cols and c in cols:
                    m = m | key(e, c).is_in(list(sc.cells))
        if sc.models and "VENDOR" in cols and "MODEL" in cols:
            m = m | pl.concat_str(["VENDOR", "MODEL"], separator="/").is_in([f"{v}/{md}" for v, md in sc.models])
        if sc.apps and "APP_ID" in cols:
            m = m | pl.col("APP_ID").cast(pl.String).is_in(list(sc.apps))
        if sc.groups and "APP_GROUP_CODE" in cols:
            m = m | pl.col("APP_GROUP_CODE").cast(pl.String).is_in(list(sc.groups))
        for h in sc.hosts or ():
            for c in ("HOST", "HOST_SITE", "QUERY_NAME", "CLIENT_HELLO_DOMAIN"):
                if c in cols:
                    m = m | pl.col(c).str.contains(h, literal=True)
        return m.fill_null(False)

    @staticmethod
    def _shift_epoch(x: pl.DataFrame, sec: float) -> pl.DataFrame:
        """epoch 시각 칸(이름이 ``…TIME`` 이고 값이 1e9 초 넘는 것)을 ``sec`` 초 뒤로 — 0 · 빈 값 · 길이 · 측정값 칸은 그대로"""
        sets = []
        for c, dt in x.schema.items():
            u = c.upper()
            if not u.endswith("TIME") or c == "EVENT_TIME" or c in JITTER_COLS or "DURATION" in u or "RTT" in u \
                    or "THROUGHPUT" in u:
                continue
            v = pl.col(c).cast(pl.Float64, strict=False)
            hit = v.is_not_null() & (v > 1e9)
            if dt == pl.String:
                # 문자열 epoch 는 `_times` 와 같은 꼴로 쓴다(반올림 6자리 → 문자열)
                sets.append(pl.when(hit).then((v + sec).round(6).cast(pl.String)).otherwise(pl.col(c)).alias(c))
            elif dt.is_float() or dt.is_integer():
                sets.append(pl.when(hit).then((v + sec).cast(dt)).otherwise(pl.col(c)).alias(c))
        return x.with_columns(sets) if sets else x

    @staticmethod
    def _h(salt: int) -> pl.Expr:
        """(씨앗, k) 의 결정론 수 — 씨앗 순번(`_seed`)과 k 로만 정한다. polars `hash` 는 버전마다 달라질 수 있어 쓰지 않는다"""
        return (pl.col("_seed") * 2_654_435_761 + pl.col("k").cast(pl.Int64) * 40_503 + salt * 97_531) % 2_147_483_647

    def _ids(self, x: pl.DataFrame, dev: pl.DataFrame | None) -> pl.DataFrame:
        plmn = pl.col("IMSI").str.slice(0, 7)
        msin = pl.col("IMSI").str.slice(7, 8).cast(pl.Int64, strict=False)
        seed = ((msin - _B) * _A_INV) % _MSIN_MOD
        tw = pl.col("_tw")                                   # 쌍둥이 순번 = 씨앗 순번 + k × stride (아래 첫 with_columns)
        imsi = plmn + ((tw * _A + _B) % _MSIN_MOD).cast(pl.String).str.zfill(8)
        a7, b7 = _AFFINE_MDN
        tail = ((tw % 10 ** 7) * a7 + b7) % 10 ** 7
        jp = plmn.str.slice(0, 3).is_in(["440", "441"])
        mdn = (pl.when(jp).then(pl.when((tw // (9 * 10 ** 7)) % 2 == 0).then(pl.lit("090")).otherwise(pl.lit("080"))
                                + (1 + (tw // 10 ** 7) % 9).cast(pl.String))
               .otherwise(pl.lit("010") + (2 + (tw // 10 ** 7) % 8).cast(pl.String))
               + tail.cast(pl.String).str.zfill(7))
        x = x.with_columns(seed.fill_null(pl.col("_row")).alias("_seed"),
                           (seed + pl.col("k").cast(pl.Int64) * self.stride).alias("_tw"))
        x = x.with_columns(self._h(1).alias("_h1"))
        x = x.with_columns(pl.when(msin.is_null()).then(pl.col("IMSI")).otherwise(imsi).alias("IMSI"))
        if "mdn" in x.columns:
            x = x.with_columns(pl.when(msin.is_null()).then(pl.col("mdn")).otherwise(mdn).alias("mdn"))
        if dev is not None and dev.height:
            # 단말 — 대상 기종(주입)의 기록은 그대로, 다른 기록은 대상 기종이 아닌 후보에서(`_device_table`)
            frozen = (pl.concat_str(["VENDOR", "MODEL"], separator="/").is_in([f"{v}/{m}" for v, m in self.scope.models])
                      if self.scope.models else pl.lit(False))
            # 기종을 모르는 기록(VENDOR · MODEL 빈 값 — 실측 분포에 있다)도 기종을 지어내지 않는다(`_fm`)
            frozen = frozen | (pl.col("VENDOR").fill_null("") == "") | (pl.col("MODEL").fill_null("") == "")
            x = (x.with_columns((pl.col("_h1") // 7 % dev.height).cast(pl.UInt32).alias("_d"), frozen.alias("_fm"))
                 .join(dev, on="_d", how="left")
                 # 기종을 그대로 두는 기록도 IMEI 는 쌍둥이 것(원래 IMEI 의 TAC) — 원본 IMEI 를 쓰면 한 단말을 여럿이 나눠 쓴다
                 .with_columns(pl.when(pl.col("_fm")).then(pl.col("IMEI").str.slice(0, 8)).otherwise(pl.col("_TAC")).alias("_TAC")))
            # SNR 은 6자리라 쌍둥이 순번(최대 수천만)을 다 담지 못한다 — 백만 단위 몫(q)마다 그 기종의 TAC 변형을 쓴다.
            # 실제로도 인기 기종은 TAC 를 여럿 받는다. q = 0 이면 기종의 본래 TAC(`tac_for`)이고, (TAC, SNR) 이 쌍둥이마다 하나다
            q = pl.col("_tw") // 10 ** 6
            tac6 = pl.col("_TAC").str.slice(2, 6).cast(pl.Int64, strict=False)
            tac = pl.col("_TAC").str.slice(0, 2) + ((tac6 + q * _TAC_STEP) % 10 ** 6).cast(pl.String).str.zfill(6)
            snr = ((pl.col("_tw") % 10 ** 6) * _AFFINE[6][0] + _AFFINE[6][1]) % 10 ** 6
            body = tac + snr.cast(pl.String).str.zfill(6)
            keep = pl.col("_fm") | pl.col("_TAC").is_null()
            x = x.with_columns(pl.when(tac6.is_null() | (pl.col("_TAC").str.len_chars() != 8)).then(pl.col("IMEI"))
                               .otherwise(_luhn(body)).alias("IMEI"),
                               pl.when(keep).then(pl.col("VENDOR")).otherwise(pl.col("_V")).alias("VENDOR"),
                               pl.when(keep).then(pl.col("MODEL")).otherwise(pl.col("_M")).alias("MODEL"))
        return x

    def _device_table(self) -> pl.DataFrame:
        bad = self.scope.models
        rows = [(v, m, t) for (v, m), t in sorted(self._devices.items()) if (v, m) not in bad]
        return (pl.DataFrame(rows, schema=["_V", "_M", "_TAC"], orient="row")
                .with_row_index("_d").with_columns(pl.col("_d").cast(pl.UInt32)))

    def _cells(self, x: pl.DataFrame, locs) -> pl.DataFrame:
        for e, c, t in locs:
            if e not in x.columns:
                continue
            m = self._scoped_cmap().rename({"ENB": e, "CELL": c, "ENB2": "_e2", "CELL2": "_c2", "TAC2": "_t2"})
            x = x.with_columns(pl.col(e).cast(pl.String), pl.col(c).cast(pl.String))
            x = x.join(m, on=[e, c, "k"], how="left")
            # 장애 범위의 셀로는 옮겨 넣지도 않는다 — 들어오면 그 셀의 건수가 K배를 넘고 비율이 묽어진다. 대응표가 이미 범위를
            # 피해 다음 셀을 골랐다(`_scoped_cmap`) — 이 거름은 묶음 안이 모두 범위라 제자리가 나온 경우의 안전장치다
            into = pl.concat_str([pl.col("_e2"), pl.lit("-"), pl.col("_c2")]).is_in(list(self.scope.cells)).fill_null(False)
            move = ~pl.col("_stay") & pl.col("_e2").is_not_null() & ~into
            sets = [pl.when(move).then(pl.col("_e2")).otherwise(pl.col(e)).alias(e),
                    pl.when(move).then(pl.col("_c2")).otherwise(pl.col(c)).alias(c)]
            if t and t in x.columns:
                sets.append(pl.when(move).then(pl.col("_t2")).otherwise(pl.col(t)).alias(t))
            x = x.with_columns(sets).drop("_e2", "_c2", "_t2")
        return x

    def _app_table(self, frame: pl.DataFrame) -> pl.DataFrame:
        """그 계열에 나온 앱 — 앱마다 대표 행 하나의 앱 칸(`APP_COLS`). 대상 앱 · 대상 그룹은 후보에서 뺀다"""
        sc = self.scope
        have = [c for c in APP_COLS if c in frame.columns]
        t = frame.filter(pl.col("APP_ID").is_not_null()).unique("APP_ID", keep="first").select("APP_GROUP_CODE", *have)
        if sc.apps:
            t = t.filter(~pl.col("APP_ID").is_in(list(sc.apps)))
        if sc.groups:
            t = t.filter(~pl.col("APP_GROUP_CODE").is_in(list(sc.groups)))
        t = t.sort("APP_ID").with_columns(pl.int_range(pl.len()).over("APP_GROUP_CODE").alias("_ai"),
                                         pl.len().over("APP_GROUP_CODE").alias("_an"))
        return t.rename({c: f"_{c}" for c in have})

    def _apps(self, x: pl.DataFrame, apps: pl.DataFrame) -> pl.DataFrame:
        sc = self.scope
        have = [c for c in APP_COLS if c in x.columns]
        frozen = pl.col("APP_ID").is_in(list(sc.apps)) | pl.col("APP_GROUP_CODE").is_in(list(sc.groups))
        for h in sc.hosts:
            for c in ("HOST", "HOST_SITE", "QUERY_NAME", "CLIENT_HELLO_DOMAIN"):
                if c in x.columns:
                    frozen = frozen | pl.col(c).str.contains(h, literal=True).fill_null(False)
        n = apps.select("APP_GROUP_CODE", "_an").unique()
        x = (x.join(n, on="APP_GROUP_CODE", how="left")
             .with_columns((self._h(2) % pl.col("_an").fill_null(1)).alias("_ai"), frozen.fill_null(False).alias("_fa"))
             .join(apps.drop("_an"), on=["APP_GROUP_CODE", "_ai"], how="left"))
        swap = ~pl.col("_fa") & pl.col("_APP_ID").is_not_null()
        return x.with_columns([pl.when(swap).then(pl.col(f"_{c}")).otherwise(pl.col(c)).alias(c) for c in have])

    def _times(self, x: pl.DataFrame, series: str) -> pl.DataFrame:
        h = self._h(3)
        sets = []
        shift = (h % 20_000).cast(pl.Float64) / 1000.0 - 10.0          # ±10초
        for c in EPOCH_COLS.get(series, ()):
            if c not in x.columns:
                continue
            v = pl.col(c).cast(pl.Float64, strict=False)
            nv = v + shift
            if x.schema[c] == pl.String:
                sets.append(pl.when(v.is_null() | (v <= 0)).then(pl.col(c)).otherwise(nv.round(6).cast(pl.String)).alias(c))
            else:
                sets.append(pl.when(v.is_null() | (v <= 0)).then(pl.col(c)).otherwise(nv.cast(x.schema[c])).alias(c))
        f = (h // 20_000 % 1001).cast(pl.Float64) / 10_000.0 + 0.95      # 0.95 ~ 1.05
        for c in JITTER_COLS:
            if c not in x.columns:
                continue
            v = pl.col(c).cast(pl.Float64, strict=False)
            nv = (v * f).round(0)
            if x.schema[c] == pl.String:
                sets.append(pl.when(v.is_null()).then(pl.col(c)).otherwise(nv.cast(pl.Int64).cast(pl.String)).alias(c))
            else:
                sets.append(pl.when(v.is_null()).then(pl.col(c)).otherwise(nv.cast(x.schema[c])).alias(c))
        return x.with_columns(sets) if sets else x


def _luhn(body: pl.Expr) -> pl.Expr:
    """14자리 + Luhn 체크디지트(`identity.luhn_check_digit` 와 같은 셈)"""
    total = pl.lit(0)
    for pos in range(14):
        d = body.str.slice(13 - pos, 1).cast(pl.Int32)
        if pos % 2 == 0:
            d = d * 2
            d = pl.when(d > 9).then(d - 9).otherwise(d)
        total = total + d
    return body + ((10 - total % 10) % 10).cast(pl.String)
