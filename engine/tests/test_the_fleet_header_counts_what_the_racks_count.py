"""THE FLEET HEADER COUNTS WHAT THE MACHINES COUNT (UI re-walk 2 M-9).

Infra › Fleet's header said "1 ready, 0 apps" (this project's deploy targets) above a machine that
said "18 apps · +18 from other projects" (everything the viewer's projects hold on it). The
header's number is now the racks' own, summed (infra_view.app_count), and the fleet body says
this project's share beside it (`apps_here`) for the tooltip.
"""
from __future__ import annotations

import inspect

from boss_engine.services import infra_view


def test_the_header_is_the_racks_summed_plus_the_unplaced():
    racks = [{"apps": 18, "others": 18}, {"apps": 2, "others": 0},
             {"apps": 5, "retired": True}]
    assert infra_view.app_count(racks, unplaced=[{"id": "t1"}]) == 21


def test_with_no_other_projects_it_is_the_projects_own_count():
    # Every own target is either on a drawn rack or unplaced: the old number, unchanged.
    racks = [{"apps": 1}, {"apps": 0}]
    assert infra_view.app_count(racks, unplaced=[{"id": "t2"}]) == 2


def test_fleet_says_both_from_one_rule():
    source = inspect.getsource(infra_view.fleet)
    assert '"apps": app_count(parts["racks"], parts["unplaced"])' in source
    assert '"apps_here": len(parts["targets"])' in source
