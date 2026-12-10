"""생성 셀 고르기 — 트래픽을 흘릴 셀을 셀 마스터에서 고른다 (2026-12-09 사용자 지시).

사용자 「TA 밖 셀 정리 · 겹친 셀 정리 · 셀 하나 수용값 200~400 아래로 유지」.

**셀 마스터 표는 그대로다.** 지도 · 주소 · graphio 가 같은 표를 쓰고 pemdb6 가 곧 운영 DB 라, 표에서 지우지 않고
생성기가 호를 흘릴 셀 목록(`PemdbGen.cells`)에서만 뺀다. 빠진 셀은 호가 없을 뿐 마스터에는 남는다.

세 단계이고 단계마다 설정(`pemdb1.cell_pick`)으로 켜고 끈다 —

1. **TA 밖 셀 제외**(``ta_max_km``) — 같은 TA 셀들 위경도의 가운데 값(중앙값)에서 이 거리보다 먼 셀. 로컬 실측(12-09
   17:30) 3km 밖 418셀. 11-05 조사에서 「TA 는 eNB 단위라 먼 셀이 섞이는 것이 오차는 아니다」로 정리했으나, 시험 데이터에서
   눈에 띄게 이상한 값은 걷기로 했다(사용자 12-09).
2. **겹친 셀 정리**(``max_cells_per_site``) — 같은 자리(``site_m`` 칸 · 기본 30m)에 셀이 이보다 많으면 생성기가 호를 많이 주는
   셀(`traffic_weight`)부터 남긴다. 한 자리에 주파수 대역별 셀이 최대 18개 겹쳐, 작은 생성량에서 사람을 잘게 흩어 놓기만 했다.
3. **셀당 상한**(``cell_user_cap``) — 평소 호(시나리오가 셀을 정해 거는 호는 빼고)를 한 셀이 1분에 이 수보다 많이 받으면
   넘는 호를 같은 자리 · 같은 TA 의 이웃 셀로, 다음 같은 TA 에서 가까운 셀로, 그래도 다 찼으면 이웃 TA 의 가까운 셀로
   넘긴다(`Generator._capped_cell`). 후보는 ``cap_spill_max`` 개까지 — 이웃 TA 는 서버 규모에서 같은 TA 가 다 차 상한을
   넘는 셀이 남아서 더했다(케이 12-09).

**지키는 셀**(``protect``) — 노선 파일 셀(야마노테선 탑승자 경로 · 빠지면 `load_routes` 가 멈춘다)과 소등 eNB(24번)는 1·2단계에서
빼지 않는다. 겹친 자리에서 지키는 셀은 남길 몫(``max_cells_per_site``)을 먼저 차지한다.

**배치 파일**(``layout_file`` · 2026-12-09 사용자 「이 값들은 fix 해 놓고 계산도 안 하고 바로 쓰도록」) — 1 · 2단계로 고른
셀, 셀마다 중심부/외곽(평시 분당 사용자 ``outer_users_below`` 미만이 외곽), 3단계 넘길 곳, 평시 값을 한 번 계산해 파일로
둔다(`build_layout` · `python -m datagen cell-layout`). 생성기는 파일이 있으면 그것을 그대로 읽는다(`load_layout`) — 기동
때 고르기 · 넘길 곳 계산을 하지 않는다. 파일이 없으면 예전처럼 기동 때 고르고, 중심부/외곽 배치는 걸지 않는다.

- **평소 호 두 단계 상한** — ``normal_cap``(150)은 평소 호, ``cell_user_cap``(200)은 시나리오 호까지 센 절대 상한
  (`Generator._capped_cell`). 150~200 은 장애 주입이 채운다.
- **TAU 가 아닌 평소 호는 중심부로**, **평소 TAU · 추가 가입자(주기 TAU)는 ``tau_outer_share`` 만큼 외곽에 고르게, 나머지는
  전체에 고르게**(`Generator.set_layout` · `PemdbGen._extra_homes`).
- **12-09 저녁 바뀜**(사용자 「TAU 는 전체로 뿌리고 16만 콜은 12구 안 1,700개에서만 · 셀 용량 200 · TAU 는 셀 부하에서
  뺀다」) — 중심부를 ``core_gu``(야마노테선 12구)로 정하고 ``tau_outer_share`` 를 0 으로 둔다(TAU 는 전체 셀에 고르게).
  **TAU 는 상한에 세지 않는다** — 평소 TAU · 추가 가입자 주기 TAU 는 셀을 옮기지도 세지도 않는다(`Generator._lte_call`).
  중심부 셀의 넘길 곳은 중심부 셀 안에서만 찾는다(`build_layout`).
- **자동 장애 대상은 중심부에서** — 몰림(행사장 · 혼잡)은 평시 ``crowd_base_max`` 이하 중심부 셀에서만(`faults.LAYOUT`).
  graphio 몰림 판정이 평시 대비 2배라, 평시가 절대 상한의 절반을 넘는 셀은 200 까지 채워도 서지 않는다.

좌표 없는 셀(``UNMAPPED``)은 거리 · 자리를 모르므로 건드리지 않는다 — 미매핑 셀을 숨기지 않는다(graphio 불변규칙 12).
TA 모름(``tac == 0``)도 1단계에서 건드리지 않는다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

SPILL = 32

#: 셀 고르기 기본값 — 사용자 12-09 지시를 케이가 받은 값(TA 3km · 자리당 3셀 · 절대 상한 200 · 평소 호 150 — 사용자 12-09 결정. 150~200
#: 은 장애 주입 몫). ``cap_spill_max`` = 한 셀이 넘칠 때 넘길 후보 셀 수(같은 자리 → 같은 TA → 이웃 TA 가까운 순).
#: 설정이 이긴다
DEFAULTS = {"enabled": False, "ta_max_km": 3.0, "max_cells_per_site": 3, "site_m": 30.0,
            "cell_user_cap": 200, "cap_spill_max": SPILL,
            # 배치(사용자 12-09) — 평소 호 상한 · 외곽 기준(분당 사용자) · 평소 TAU 의 외곽 몫 · 몰림 대상 평시 상한 · 배치 파일.
            # 0 · 빈 값이면 그 부분이 꺼진다(예전 동작)
            "normal_cap": 150, "outer_users_below": 30, "tau_outer_share": 0.5, "crowd_base_max": 100,
            "layout_file": "",
            # 중심부를 구로 정한다(사용자 12-09 저녁 「16만 콜은 12구 안에서만 움직이게」) — 비면 위 ``outer_users_below``
            # (평시 분당 사용자)로 가른다. 값은 셀 마스터 구 코드(`Cell.adm_sgg_cd` · JIS 시구정촌)
            "core_gu": [],
            # 넘길 이웃이 다 찼을 때 **덜 찬 셀 전체에서** 찾는다(12-10 · `Generator._capped_cell`) — 끄면 제자리에 남는다(옛 동작)
            "cap_spill_any": True}


@dataclass
class PickReport:
    before: int = 0
    ta_out: int = 0
    site_out: int = 0
    protected_kept: int = 0
    after: int = 0

    def line(self) -> str:
        return (f"생성 셀 고르기 — {self.before:,} → {self.after:,}셀 "
                f"(TA 밖 {self.ta_out:,} · 겹친 자리 {self.site_out:,} 제외 · 지킨 셀 {self.protected_kept:,})")


def conf(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (cfg or {}).items() if v is not None})
    return out


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742.0 * math.asin(math.sqrt(min(1.0, a)))


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _mapped(c) -> bool:
    return c.geo_status == "MAPPED" and (c.latitude or c.longitude)


def site_key(c, site_m: float) -> tuple[int, int]:
    """같은 자리 칸 — 위도는 ``site_m`` 미터, 경도는 그 위도에서 같은 미터로 자른다"""
    lat_step = site_m / 111_320.0
    lon_step = site_m / (111_320.0 * max(0.1, math.cos(math.radians(c.latitude))))
    return (int(math.floor(c.latitude / lat_step)), int(math.floor(c.longitude / lon_step)))


def ta_centers(cells) -> dict[int, tuple[float, float]]:
    by: dict[int, list] = {}
    for c in cells:
        if c.tac and _mapped(c):
            by.setdefault(c.tac, []).append(c)
    return {t: (_median([c.latitude for c in cs]), _median([c.longitude for c in cs])) for t, cs in by.items()}


#: 셀별 사유(`explain`) — 화면에는 내지 않는 내부 표지다(gen-ui 가 쉬운 말로 바꾼다)
TA_FAR, SITE_DUP = "TA_FAR", "SITE_DUP"


def explain(cells: list, cfg: dict | None, protect: set[str] | frozenset = frozenset()) -> tuple[dict, PickReport]:
    """1·2단계를 **셀마다 사유와 함께** 계산한다 — `pick` 이 이것으로 고르고, gen-ui 지도가 「삭제 후보」로 그린다
    (2026-12-09 사용자 「실제 삭제 하지 말고 삭제 flag 추가해서 화면에 뿌려줘」).

    돌려주는 것은 사유가 있는 셀만 — 셀 키 → ``{"kind": TA_FAR|SITE_DUP, "protected": bool, ...}``.
    ``TA_FAR`` 는 ``tac`` · ``km``(TA 가운데에서 거리), ``SITE_DUP`` 은 ``rank``(그 자리 몇 번째) · ``site_n``(그 자리 셀 수)
    · ``keep``(그 자리에 남는 셀 키). ``protected`` 셀(노선 · 소등 eNB)은 빠지지 않고 「보호」로만 남는다. 꺼져 있어도
    계산한다(켜고 끄기는 `pick` 이 본다)"""
    c = conf(cfg)
    rep = PickReport(before=len(cells))
    out: dict[str, dict] = {}
    drop: set[str] = set()
    ta_max = float(c["ta_max_km"] or 0)
    if ta_max > 0:
        centers = ta_centers(cells)
        for x in cells:
            if not (x.tac and _mapped(x)) or x.tac not in centers:
                continue
            lat, lon = centers[x.tac]
            km = _km(x.latitude, x.longitude, lat, lon)
            if km > ta_max:
                prot = x.cell_key in protect
                out[x.cell_key] = {"kind": TA_FAR, "protected": prot, "tac": x.tac, "km": round(km, 2)}
                if prot:
                    rep.protected_kept += 1
                    continue
                drop.add(x.cell_key)
        rep.ta_out = len(drop)
    per_site = int(c["max_cells_per_site"] or 0)
    if per_site > 0:
        sites: dict[tuple, list] = {}
        for x in cells:
            if x.cell_key in drop or not _mapped(x):
                continue
            sites.setdefault(site_key(x, float(c["site_m"])), []).append(x)
        n0 = len(drop)
        for group in sites.values():
            if len(group) <= per_site:
                continue
            # 지키는 셀이 먼저, 그다음 호를 많이 받는 셀 — 같으면 셀 키(실행마다 같은 답)
            group.sort(key=lambda x: (x.cell_key not in protect, -float(x.traffic_weight), x.cell_key))
            keep = [x.cell_key for x in group[:per_site]]
            for r, x in enumerate(group[per_site:], start=per_site + 1):
                prot = x.cell_key in protect
                if x.cell_key not in out:          # TA 밖 보호 셀이면 그 사유를 남긴다
                    out[x.cell_key] = {"kind": SITE_DUP, "protected": prot, "rank": r,
                                       "site_n": len(group), "keep": keep}
                if prot:
                    rep.protected_kept += 1
                    continue
                drop.add(x.cell_key)
        rep.site_out = len(drop) - n0
    rep.after = len(cells) - len(drop)
    return out, rep


def pick(cells: list, cfg: dict | None, protect: set[str] | frozenset = frozenset()) -> tuple[list, PickReport]:
    """1·2단계 — 남길 셀 목록과 단계별 개수. 꺼 있으면 그대로 돌려준다(보고는 전후 같은 수)"""
    c = conf(cfg)
    if not c["enabled"]:
        rep = PickReport(before=len(cells), after=len(cells))
        return list(cells), rep
    why, rep = explain(cells, c, protect)
    kept = [x for x in cells if not (x.cell_key in why and not why[x.cell_key]["protected"])]
    rep.after = len(kept)
    return kept, rep


def overflow_targets(cells: list, site_m: float = 30.0, spill_max: int = SPILL) -> list[list[int]]:
    """3단계의 넘길 곳 — 셀 인덱스마다 ``[같은 자리 · 같은 TA 이웃 …, 같은 TA 가까운 셀 …, 이웃 TA 가까운 셀 …]``을
    합쳐 ``spill_max`` 개까지.

    같은 자리 이웃이 먼저다(같은 곳을 덮는 다른 대역 셀 — 실제 망의 부하 분산과 같은 모양). 다음이 같은 TA 의 가까운
    셀, 그래도 모자라면 이웃 TA 의 가까운 셀이다 — 노선 셀처럼 둘레가 다 붐비는 셀은 가까운 몇 개로는 다 못 넘긴다
    (12-09 서버 추정에서 노선 셀이 상한을 넘긴 채 남았다). 넘길 곳은 고른 셀 목록 안에서만 찾는다(셀을 지어내지
    않는다). 좌표 · TA 를 모르는 셀은 빈 목록 — 그 셀은 상한을 넘겨도 그대로 둔다
    """
    spill_max = max(0, int(spill_max))
    idx_site: dict[tuple, list[int]] = {}
    idx_ta: dict[int, list[int]] = {}
    # 이웃 TA 의 가까운 셀은 0.01도(약 1km) 칸으로 찾는다 — 셀 수천 개를 서로 다 재면 기동이 느려진다
    grid: dict[tuple[int, int], list[int]] = {}
    for i, x in enumerate(cells):
        if not _mapped(x) or not x.tac:
            continue
        idx_site.setdefault((x.tac, site_key(x, site_m)), []).append(i)
        idx_ta.setdefault(x.tac, []).append(i)
        grid.setdefault((int(x.latitude * 100), int(x.longitude * 100)), []).append(i)

    def dist(x, j):
        return (_km(x.latitude, x.longitude, cells[j].latitude, cells[j].longitude), j)

    def other_ta(x, need: int) -> list[int]:
        if need <= 0:
            return []
        gy, gx = int(x.latitude * 100), int(x.longitude * 100)
        cand: list[int] = []
        for r in range(0, 21):                     # 칸 둘레를 넓혀 간다 — 최대 약 20km
            ring = [(gy + dy, gx + dx) for dy in range(-r, r + 1) for dx in range(-r, r + 1)
                    if max(abs(dy), abs(dx)) == r]
            cand += [j for g in ring for j in grid.get(g, ()) if cells[j].tac != x.tac]
            if len(cand) >= need * 2:              # 칸 경계 탓에 가까운 셀을 놓치지 않게 넉넉히 모은 뒤 거리로 자른다
                break
        return sorted(cand, key=lambda j: dist(x, j))[:need]

    out: list[list[int]] = []
    for i, x in enumerate(cells):
        if not _mapped(x) or not x.tac or not spill_max:
            out.append([])
            continue
        same = [j for j in idx_site[(x.tac, site_key(x, site_m))] if j != i]
        near = sorted((j for j in idx_ta[x.tac] if j != i and j not in same), key=lambda j: dist(x, j))
        lst = (same + near)[:spill_max]
        out.append(lst + other_ta(x, spill_max - len(lst)))
    return out


# ── 배치 파일 ─────────────────────────────────────────────────────────────────────────────────────────────

LAYOUT_VERSION = 1


def build_layout(cells: list, cfg: dict | None, protect: set[str] | frozenset, obs: dict[str, tuple[float, float, float]],
                 source: str = "") -> dict:
    """배치 파일 내용 — ``obs`` 는 셀 키 → (평시 분당 TAU 호, 그 밖의 호, 분당 사용자) 관측값.

    빠진 셀(1 · 2단계)의 몫은 남은 셀 중 노선 셀이 아닌 셀에 비례해 얹는다 — 생성기가 남은 셀의 가중을 다시 정규화하는
    것과 같은 모양이다(노선 탑승자는 노선 셀에 남는다). 그 값으로 사용자 ``outer_users_below`` 미만이면 외곽이다.

    ``proj`` 는 배치를 건 뒤의 평시 호 추정이다 — TAU 아닌 호는 중심부 셀에 지금 비율대로, TAU 는 ``tau_outer_share`` 만
    외곽에 고르게 · 나머지는 전체에 고르게. 상한을 걸기 전 값이고, 몰림 대상(``crowd_base_max``)을 가르는 데 쓴다"""
    c = conf(cfg)
    kept, rep = pick(cells, {**c, "enabled": True}, protect)
    keys = [x.cell_key for x in kept]
    route = {k for k in keys if k in protect}
    tot = [sum(obs.get(x.cell_key, (0, 0, 0))[i] for x in cells) for i in range(3)]
    kept_sum = [sum(obs.get(k, (0, 0, 0))[i] for k in keys) for i in range(3)]
    rest = [sum(obs.get(k, (0, 0, 0))[i] for k in keys if k not in route) for i in range(3)]
    f = [((rest[i] + tot[i] - kept_sum[i]) / rest[i]) if rest[i] else 1.0 for i in range(3)]
    now = {k: tuple(obs.get(k, (0, 0, 0))[i] * (1.0 if k in route else f[i]) for i in range(3)) for k in keys}
    core_gu = {str(g) for g in (c.get("core_gu") or [])}
    if core_gu:
        # 구로 가른다(12-09 저녁) — 관측값과 무관하게 정해진다(평시 측정이 비어도 같은 배치)
        gu_of = {x.cell_key: str(x.adm_sgg_cd) for x in kept}
        core = [gu_of.get(k, "") in core_gu for k in keys]
    else:
        below = float(c["outer_users_below"] or 0)
        core = [now[k][2] >= below for k in keys]
    # 배치 뒤 추정
    share = float(c["tau_outer_share"] or 0)
    n_out = sum(1 for m in core if not m)
    tau_tot = sum(v[0] for v in now.values())
    oth_core = sum(now[k][1] for k, m in zip(keys, core) if m)
    oth_tot = sum(v[1] for v in now.values())
    proj = []
    for k, m in zip(keys, core):
        t = tau_tot * (1 - share) / len(keys) + (tau_tot * share / n_out if (not m and n_out) else 0.0)
        o = (now[k][1] * oth_tot / oth_core) if (m and oth_core) else 0.0
        proj.append(round(t + o, 2))
    targets = overflow_targets(kept, float(c["site_m"]), int(c["cap_spill_max"]))
    if core_gu:
        # **중심부 셀은 중심부 셀로만 넘긴다** — 평소 호가 넘쳐 12구 밖 셀에 실리면 「12구 안에서만」이 깨진다.
        # 중심부만으로 넘길 곳을 다시 계산해 원래 인덱스로 옮긴다(가까운 순 · 같은 자리 → 같은 TA → 이웃 TA 그대로)
        ci = [i for i, m in enumerate(core) if m]
        sub = overflow_targets([kept[i] for i in ci], float(c["site_m"]), int(c["cap_spill_max"]))
        for i, t in zip(ci, sub):
            targets[i] = [ci[j] for j in t]
    return {
        "version": LAYOUT_VERSION,
        "source": source,
        "rule": {k: c[k] for k in ("ta_max_km", "max_cells_per_site", "site_m", "cap_spill_max",
                                   "outer_users_below", "tau_outer_share", "core_gu")},
        "report": {"before": rep.before, "ta_out": rep.ta_out, "site_out": rep.site_out,
                   "protected_kept": rep.protected_kept, "after": rep.after,
                   "core": sum(core), "outer": n_out},
        "keys": keys,
        "core": [int(m) for m in core],
        #: 평시 분당 사용자(고른 뒤 추정) · 지금 호 · 배치 뒤 호 추정
        "users": [round(now[k][2], 2) for k in keys],
        "calls_now": [round(now[k][0] + now[k][1], 2) for k in keys],
        "calls_proj": proj,
        "targets": targets,
    }


@dataclass
class Layout:
    """배치 파일을 읽은 것 — 키로 다룬다(셀 목록 순서가 바뀌어도 맞게)."""
    keys: list[str]
    core: set[str]
    calls_proj: dict[str, float]
    targets: dict[str, list[str]]
    report: dict
    source: str = ""

    def crowd_ok(self, base_max: float) -> set[str]:
        """몰림 대상이 될 수 있는 셀 — 중심부이고 배치 뒤 평시 호 추정이 ``base_max`` 이하"""
        return {k for k in self.core if self.calls_proj.get(k, 0.0) <= base_max}

    def target_index(self, cells: list) -> list[list[int]]:
        """셀 목록 인덱스로 바꾼 넘길 곳 — 목록에 없는 셀(소등 eNB 로 뗀 셀 등)은 건너뛴다"""
        at = {c.cell_key: i for i, c in enumerate(cells)}
        return [[at[k] for k in self.targets.get(c.cell_key, ()) if k in at] for c in cells]


def load_layout(path) -> Layout | None:
    """배치 파일을 읽는다 — 없으면 ``None``(예전 동작). 판이 다르면 멈춘다(조용히 다른 모양으로 읽지 않는다)"""
    import json
    from pathlib import Path

    p = Path(path)
    if not str(path) or not p.is_file():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("version") != LAYOUT_VERSION:
        raise SystemExit(f"셀 배치 파일 {p} 판 {d.get('version')} — 이 생성기는 {LAYOUT_VERSION} 판만 읽는다. "
                         "`python -m datagen cell-layout` 으로 다시 만든다")
    keys = list(d["keys"])
    return Layout(keys=keys,
                  core={k for k, m in zip(keys, d["core"]) if m},
                  calls_proj=dict(zip(keys, d["calls_proj"])),
                  targets={k: [keys[j] for j in t] for k, t in zip(keys, d["targets"])},
                  report=dict(d.get("report") or {}), source=str(d.get("source") or ""))
