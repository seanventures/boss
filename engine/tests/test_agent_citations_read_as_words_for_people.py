"""Raw [L:kgn_…] markers never reach a person (laptop chain wfr_a2053065, 2026-12-01: the run
report's Engineer's note read "confirmed by [L:kgn_3061…]/[L:kgn_cae0…]/[L:kgn_3388…]")."""
from __future__ import annotations

import inspect

from boss_engine.services import console_v2, factory_view, pr_review_post, run_retrospective
from boss_engine.services.knowledge.citation_words import in_words
from boss_engine.services.project_experience import explained

NOTE = ("Fixed it, matching fixes confirmed by [L:kgn_30613b0643b741e8ad81]/"
        "[L:kgn_cae0b7ebc2324ec199d5]/[L:kgn_33889b99e21344e28351]: set the limit "
        "(per [R:kgn_aa11bb22cc33]).")


def test_markers_become_words():
    out = in_words(NOTE)
    assert "kgn_" not in out and "[L:" not in out and "[R:" not in out
    assert "confirmed by 3 earlier learnings:" in out
    assert "(per a project rule)" in out
    assert in_words("plain text") == "plain text" and in_words(None) is None


def test_the_run_report_note_has_no_marker():
    assert "kgn_" not in run_retrospective._trim(NOTE, 2000)


def test_every_surface_showing_agent_prose_passes_it_through_in_words():
    for fn in (run_retrospective._trim, factory_view._trim):
        assert "kgn_" not in str(fn(NOTE))
    for mod in (pr_review_post, console_v2, explained):
        assert "in_words(" in inspect.getsource(mod), mod.__name__
