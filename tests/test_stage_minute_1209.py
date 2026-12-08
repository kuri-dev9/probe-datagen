"""C-Plane 분 파일 임시 쓰기 → 이름 바꾸기 (raw_parquet.stage_minute · commit_minute · 12-09).

gen 이 C-Plane 쓰기를 U-Plane 생성과 겹치려고 둘로 나눴다. 바뀌는 것은 시간뿐이어야 한다 — 같은 행 · 스키마 · 같은 경로,
그리고 분 파일이 제 이름으로 나타나는 것은 commit 때다(corr 의 「그 분 완료」 표식 · 불변: U-Plane 뒤).
"""
from datetime import datetime

import polars as pl
import pytest

from datagen import raw_parquet as RP

TS = datetime(2026, 12, 9, 1, 3)
S = "cplane"


def _f(a, n=4, base=0):
    return pl.DataFrame({"a": list(range(base, base + n)), "b": [f"x{a}{i}" for i in range(n)],
                         "c": [None if i % 2 else 1.5 for i in range(n)]})


def _parts():
    for k in range(3):
        yield _f(k, 4, k * 10)


def _read(root):
    return pl.read_parquet(RP.minute_path(root, S, TS))


def test_staged_equals_write_minute_parts(tmp_path):
    ref, new = tmp_path / "ref", tmp_path / "new"
    n_ref = RP.write_minute_parts(ref, S, TS, _parts())
    n, tmp, path = RP.stage_minute(new, S, TS, _parts())
    RP.commit_minute(tmp, path)
    assert n == n_ref == 12
    a, b = _read(ref), _read(new)
    assert a.schema == b.schema and a.equals(b, null_equal=True)


def test_staged_single_frame_equals_write_minute(tmp_path):
    ref, new = tmp_path / "ref", tmp_path / "new"
    RP.write_minute(ref, S, TS, _f(0, 5))
    n, tmp, path = RP.stage_minute(new, S, TS, _f(0, 5))
    RP.commit_minute(tmp, path)
    assert n == 5 and _read(ref).equals(_read(new), null_equal=True)


def test_final_name_appears_only_on_commit(tmp_path):
    n, tmp, path = RP.stage_minute(tmp_path, S, TS, _parts())
    assert tmp.exists() and not path.exists()
    assert not [p for p in path.parent.glob("*" + RP.SUFFIX) if not p.name.endswith(RP.TMP_SUFFIX)]
    # 읽는 쪽이 보는 분 목록에 아직 없다
    assert list(RP.minutes(tmp_path, S, datetime(2026, 12, 9, 0, 0), datetime(2026, 12, 9, 2, 0))) == []
    RP.commit_minute(tmp, path)
    assert path.exists() and not tmp.exists()
    assert list(RP.minutes(tmp_path, S, datetime(2026, 12, 9, 0, 0), datetime(2026, 12, 9, 2, 0))) == [TS]


def test_zero_rows_leaves_no_file_like_before(tmp_path):
    ref, new = tmp_path / "ref", tmp_path / "new"
    assert RP.write_minute_parts(ref, S, TS, iter(())) == 0
    n, tmp, path = RP.stage_minute(new, S, TS, iter(()))
    RP.commit_minute(tmp, path)
    assert n == 0 and tmp is None
    assert RP.minute_path(ref, S, TS).exists() == path.exists() == False


def test_generator_failure_removes_tmp_and_raises(tmp_path):
    def bad():
        yield _f(0)
        raise RuntimeError("replicate failed")
    with pytest.raises(RuntimeError, match="replicate failed"):
        RP.stage_minute(tmp_path, S, TS, bad())
    d = RP.minute_path(tmp_path, S, TS).parent
    assert not list(d.glob("*"))


def test_commit_none_is_noop(tmp_path):
    RP.commit_minute(None, RP.minute_path(tmp_path, S, TS))
    assert not RP.minute_path(tmp_path, S, TS).exists()


def test_stage_overwrites_existing_minute_atomically(tmp_path):
    RP.write_minute(tmp_path, S, TS, _f(0, 2))
    n, tmp, path = RP.stage_minute(tmp_path, S, TS, _f(9, 7))
    assert _read(tmp_path).height == 2                      # commit 전에는 옛 파일 그대로
    RP.commit_minute(tmp, path)
    assert _read(tmp_path).height == 7
