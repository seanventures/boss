"""AN APPROVED LOCAL MERGE IS CARRIED OUT ON A DEFAULT INSTALL; EXTERNAL HOSTS STAY OPT-IN.

Soak 2026-12-30, run 3: on a fresh install the first build's merge card answered 409 "enable
BOSS_ENABLE_SANDBOX_MERGE and restart BOSS", so every later build stayed refused (AR-54). A local
change set (the project's code in BOSS's own bare repository) has no other place to be merged, and
the gate is the card itself: a seat holder's approval, stepped up. So an approved local merge is
carried out by default (BOSS_ENABLE_LOCAL_MERGE, on); BOSS merging on GitHub or any other host
still needs BOSS_ENABLE_SANDBOX_MERGE; an install can still turn local merging off. No database.
"""
from __future__ import annotations

from types import SimpleNamespace

from boss_engine.config import Settings
from boss_engine.services import decisions
from boss_engine.services.local_repo_host import (
    LOCAL_MERGE_DISABLED, change_set_url, local_merge_disabled, local_merges, merges_on_approval)

LOCAL = {"action": "review_pull_request", "pull_request_url": change_set_url("local_p/shop", 1)}
GITHUB = {"action": "review_pull_request", "pull_request_url": "https://github.com/o/r/pull/7"}


def test_local_merging_is_on_by_default_and_sandbox_merging_is_not():
    fields = Settings.model_fields
    assert fields["enable_local_merge"].default is True
    assert fields["enable_local_merge"].alias == "BOSS_ENABLE_LOCAL_MERGE"
    assert fields["enable_sandbox_merge"].default is False


def test_a_default_install_carries_out_an_approved_local_merge_only():
    default = SimpleNamespace(enable_sandbox_merge=False, enable_local_merge=True)
    assert local_merges(default)
    assert local_merge_disabled(default, LOCAL) is None
    assert merges_on_approval(default, LOCAL) is True
    # BOSS never merges on an external host unless the install says so
    assert merges_on_approval(default, GITHUB) is False
    assert merges_on_approval(SimpleNamespace(enable_sandbox_merge=True), GITHUB) is True


def test_an_install_can_still_turn_local_merging_off_and_is_told_which_setting():
    off = SimpleNamespace(enable_sandbox_merge=False, enable_local_merge=False)
    assert merges_on_approval(off, LOCAL) is False
    assert local_merge_disabled(off, LOCAL) == LOCAL_MERGE_DISABLED
    assert "BOSS_ENABLE_LOCAL_MERGE" in LOCAL_MERGE_DISABLED
    # sandbox merging (every host) implies local merging
    assert merges_on_approval(SimpleNamespace(enable_sandbox_merge=True,
                                              enable_local_merge=False), LOCAL) is True
    # not a merge card: never refused here
    assert local_merge_disabled(off, {"action": "review_deployment"}) is None


def test_the_approved_card_queues_the_local_merge_without_the_sandbox_flag(monkeypatch):
    service = object.__new__(decisions.DecisionService)
    service.settings = SimpleNamespace(enable_sandbox_merge=False, enable_local_merge=True)
    service._pull_request_ci_gate = lambda *_a: None
    queued: list[tuple] = []
    blocked: list[tuple] = []
    service._queue_merge_job_from_review = lambda *a: queued.append(a)
    service._create_merge_gate_block = lambda *a, **k: blocked.append(a)
    monkeypatch.setattr(decisions, "emit_event", lambda *_a: None)
    row = {"id": "dec_1", "project_id": "p", "task_id": None, "recommendation": dict(LOCAL)}
    service._handle_approved_follow_on(object(), row, "usr_owner", note=None, force=False)
    assert len(queued) == 1 and not blocked

    # a GitHub pull request on the same install: a person merges it on GitHub
    queued.clear()
    row = {"id": "dec_2", "project_id": "p", "task_id": None, "recommendation": dict(GITHUB)}
    service._handle_approved_follow_on(object(), row, "usr_owner", note=None, force=False)
    assert not queued and len(blocked) == 1
