"""자동 주입 계획 — 시작·종료 시각 사이에 화면 시나리오 24개를 최소 1회씩 한 줄로 세운다(2026-12-07 사용자).

**순수 함수다.** DB·설정을 읽지 않는다 — 시나리오 목록·기존 대기·가상 오프셋을 받아 계획만 돌려준다.
등록은 기존 대기 주입 경로(`control.add_fault` · `start_ts` 가 미래면 pending)가 하고, gen 데몬은
그 행을 제 시각에 스스로 시작한다. 그래서 이 기능에는 gen 재시작이 필요 없다.

* **시간대가 있는 시나리오를 먼저 놓는다** — 시작 시간대는 새로 정하지 않고 `scenarios.recommended_hours`
  가 이미 주는 값(출퇴근 `rush` · 실측 `from`~`to`)을 쓴다. 판정은 **시작 가상 시각**(실시각 + 오프셋)이다
  (`virtual-time-rush-hours` · `faults_api._rush_warnings` 와 같은 기준). 좁은 시간대부터 놓는다.
* 나머지는 무작위 순서로 남은 빈 시각의 가장 이른 자리에 넣는다.
* 한 번에 하나다 — 앞 회차 끝(기존 대기 포함)에서 `gap_min` 이상 띄운다.
* 한 바퀴를 다 넣고 창이 남으면 다음 바퀴를 같은 규칙으로 넣는다. 첫 바퀴에 못 넣은 것은 `missing` 이다.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

#: 회차 사이 최소 간격(분) — 앞 회차 끝에서 다음 회차 시작까지. 룸 관례 「단독·20분 간격」(12-05)
GAP_MIN = 20
#: 바퀴 수 상한 — 긴 창(며칠)에서 계획이 끝없이 길어지지 않게
MAX_ROUNDS = 10


def _in_hours(v: datetime, hours: list[tuple[int, int]] | None) -> bool:
    """시작 가상 시각 `v` 가 시간대 안인가 — 끝 시는 넣지 않는다. 자정을 넘는 구간(22~03)도 받는다."""
    if not hours:
        return True
    h = v.hour + v.minute / 60
    return any((a <= h < b) if a < b else (h >= a or h < b) for a, b in hours)


def _free(t: datetime, dur: int, busy: list[tuple[datetime, datetime]], gap: timedelta) -> datetime | None:
    """`t` 에 시작하면 기존 회차와 겹치나 — 겹치면 그 회차 끝 + 간격(다음 후보), 아니면 None."""
    e = t + timedelta(minutes=dur)
    for s0, e0 in busy:
        if t < e0 + gap and s0 < e + gap:
            return e0 + gap
    return None


def _place(item: dict, start: datetime, end: datetime, busy: list, gap: timedelta,
           offset: timedelta) -> datetime | None:
    """그 시나리오를 넣을 수 있는 가장 이른 시작 — 시간대·간격·종료 시각을 모두 맞춘다. 없으면 None."""
    dur = int(item["duration_min"])
    t = start
    while t + timedelta(minutes=dur) <= end:
        nxt = _free(t, dur, busy, gap)
        if nxt is not None:
            t = max(nxt, t + timedelta(minutes=1))
            continue
        if _in_hours(t + offset, item.get("hours")):
            return t
        t += timedelta(minutes=1)
    return None


def _width(item: dict) -> float:
    """시간대 폭(시) — 좁은 것부터 놓으려는 정렬 키. 제약이 없으면 24."""
    hs = item.get("hours") or ()
    return sum(((b - a) % 24 or 24) for a, b in hs) if hs else 24.0


def plan(items: list[dict], start: datetime, end: datetime,
         busy: list[tuple[datetime, datetime]] = (), offset_sec: float = 0.0,
         gap_min: int = GAP_MIN, seed: int | None = None, max_rounds: int = MAX_ROUNDS) -> dict:
    """자동 주입 계획.

    `items` — 시나리오마다 `{"no", "rank", "name", "kind", "duration_min", "hours"}`. `hours` 는
    시작 가상 시각의 허용 구간 `[(시작시, 끝시), ...]` 이고 비면 언제든 된다.
    `busy` — 이미 걸린 대기·진행 회차의 `(시작, 끝)`. 그 앞뒤로도 `gap_min` 을 띄운다.

    돌려주는 것 — `slots`(시작 순 · `start`·`end`·`round` 와 항목 값), `missing`(첫 바퀴에 못 넣은 항목).
    """
    rng = random.Random(seed)
    gap, offset = timedelta(minutes=gap_min), timedelta(seconds=float(offset_sec or 0))
    taken = sorted((s, e) for s, e in busy)
    slots: list[dict] = []
    missing: list[dict] = []
    for rnd in range(1, max_rounds + 1):
        fixed = sorted((x for x in items if x.get("hours")), key=lambda x: (_width(x), x.get("rank") or 99))
        free = [x for x in items if not x.get("hours")]
        rng.shuffle(free)
        put = 0
        for it in fixed + free:
            t = _place(it, start, end, taken, gap, offset)
            if t is None:
                if rnd == 1:
                    missing.append(it)
                continue
            e = t + timedelta(minutes=int(it["duration_min"]))
            taken = sorted(taken + [(t, e)])
            slots.append({**it, "start": t, "end": e, "round": rnd})
            put += 1
        if put < len(items):
            break       # 이 바퀴에 다 못 들어갔으면 다음 바퀴도 들어갈 자리가 없다
    slots.sort(key=lambda x: x["start"])
    return {"slots": slots, "missing": missing}
