"""복제기 `fault_scope` — 주입이 걸린 분에 소등 B(`shift_to`)의 셀 키가 범위에 담기는지 (12-08)

`PemdbGen.standby` 는 eNB → 셀 목록 사전이다. 예전에는 키(문자열)를 셀처럼 돌아
`'str' object has no attribute 'enb_id'` 로 주입이 걸린 분마다 gen 이 죽었다.
"""
from types import SimpleNamespace as NS

from datagen import replicate as R


class _Sc:
    def __init__(self, shift_to, covers=True):
        self.target = NS(cell_pairs=None, enb_id=None, shift_to=shift_to, vendor_model=None,
                         app_id=None, app_group=None, app_hosts=None, domain=None)
        self._covers = covers

    def covers(self, minute):
        return self._covers

    def active_cells(self, minute):
        return ()


def _pgen(scenarios, standby):
    gen = NS(cell_index={}, cells=[], scenarios=scenarios, near_cells=lambda i: ())
    return NS(gen=gen, standby=standby)


def _cell(key):
    return NS(cell_key=key, enb_id=key.split("-")[0])


def test_standby_cells_in_scope_when_shift_to_active():
    standby = {"7001": [_cell("7001-1"), _cell("7001-2")], "7002": [_cell("7002-1")]}
    out = R.fault_scope(_pgen([_Sc("7001")], standby), 10)
    assert out.cells == {"7001-1", "7001-2"}


def test_standby_not_in_scope_when_fault_not_covering():
    standby = {"7001": [_cell("7001-1")]}
    assert R.fault_scope(_pgen([_Sc("7001", covers=False)], standby), 10).cells == set()


def test_no_standby_attribute_is_fine():
    gen = NS(cell_index={}, cells=[], scenarios=[_Sc("7001")], near_cells=lambda i: ())
    assert R.fault_scope(NS(gen=gen), 10).cells == set()
