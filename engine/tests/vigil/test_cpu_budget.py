"""The install-wide collect budget (#542 review): every running Vigil run's region collects share
one set of slots, sized to the host's cores less the reserve, held as transaction advisory locks
(a lease the database ends on commit, rollback or a crashed worker)."""
from __future__ import annotations

from boss_engine.vigil.capabilities import cpu_budget
from boss_engine.vigil.settings import VigilSettings


class Host:
    def __init__(self, cores):
        self.cores, self.load_per_core = cores, 0.0


def test_the_budget_is_cores_less_the_reserve_within_the_ceiling():
    s = VigilSettings()                       # cpu_reserve 1
    assert cpu_budget(s, Host(8)) == 7
    assert cpu_budget(s, Host(1)) == 1
    assert cpu_budget(s, Host(64)) == 20
    assert cpu_budget(VigilSettings().merged({"parallelism": {"cpu_reserve": 3}}), Host(8)) == 5


def test_two_runs_take_different_slots_and_a_full_budget_is_full(pg_engine_or_skip):
    from boss_engine.vigil.capabilities import CPU_SLOT_KEY, take_cpu_slot
    from sqlalchemy import text

    eng = pg_engine_or_skip
    s = VigilSettings()
    with eng.connect() as a, eng.connect() as b:
        ta, tb = a.begin(), b.begin()
        sa = take_cpu_slot(a, s, host=Host(3))        # budget 2
        sb = take_cpu_slot(b, s, host=Host(3))
        assert {sa, sb} == {0, 1}
        with eng.connect() as c:
            free = [c.execute(text("SELECT pg_try_advisory_lock(:k, :i)"),
                              {"k": CPU_SLOT_KEY, "i": i}).scalar() for i in (0, 1)]
            assert free == [False, False]
        ta.rollback()                                   # the lease ends with the transaction
        with eng.connect() as c, c.begin():
            assert c.execute(text("SELECT pg_try_advisory_xact_lock(:k, :i)"),
                             {"k": CPU_SLOT_KEY, "i": sa}).scalar() is True
        tb.rollback()
