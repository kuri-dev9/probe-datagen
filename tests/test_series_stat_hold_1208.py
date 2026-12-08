"""판정 보류 분의 `SERIES_STAT.lte_call.hold = 1` 표시(12-08) — graphio corr 이 이 표시로 「통계만」을 돈다."""
from datagen import pemdb1


def test_series_stat_marks_hold_minutes_only():
    held = pemdb1.series_stat([(1,)], {}, k=10, hold=True)
    assert held["lte_call"]["hold"] == 1                          # 보류 분 — corr 이 읽는 표시
    assert "hold" not in pemdb1.series_stat([(1,)], {}, k=10)["lte_call"]      # 아닌 분에는 키가 없다(옛 행과 같은 모양)
    assert "hold" not in pemdb1.series_stat([(1,)], {}, k=10, hold=False)["lte_call"]
