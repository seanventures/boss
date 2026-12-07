import pytest

from boss_engine.services.project_experience import new_work


@pytest.fixture
def selection(monkeypatch):
    choices = []
    monkeypatch.setattr(new_work, "app_choices", lambda connection, project_id: choices)
    monkeypatch.setattr(new_work, "app_anchor", lambda connection, project_id, app: {"run_id": app})
    return choices


def test_empty_project_has_no_anchor(selection):
    assert new_work.work_anchor(None, "project", None) is None


def test_only_app_is_automatically_anchored(selection):
    selection.append({"run_id": "crun_existing", "app": "Existing"})
    assert new_work.work_anchor(None, "project", None) == {"run_id": "crun_existing"}


def test_multiple_apps_require_a_choice(selection):
    selection.extend([{"run_id": "crun_one"}, {"run_id": "crun_two"}])
    with pytest.raises(ValueError, match="2 apps .*Pick one under Application in New work"):
        new_work.work_anchor(None, "project", None)


def test_explicit_app_wins(selection):
    selection.extend([{"run_id": "crun_one"}, {"run_id": "crun_two"}])
    assert new_work.work_anchor(None, "project", "crun_two") == {"run_id": "crun_two"}


def test_new_app_is_explicit(selection):
    selection.append({"run_id": "crun_existing"})
    assert new_work.work_anchor(None, "project", None, new_app=True) is None
    with pytest.raises(ValueError, match="not both"):
        new_work.work_anchor(None, "project", "crun_existing", new_app=True)


class _Runs:
    """A connection that answers list_code_task_runs (its list_runs duck type)."""

    def __init__(self, runs):
        self.runs = runs

    def list_runs(self, project_id, limit):
        return self.runs[:limit]


def _run(run_id, title, status="completed", **fctx):
    return {"id": run_id, "project_id": "p", "title": title, "status": status,
            "spec": {"repo": "acme/shop"}, "finalize_ctx": fctx}


def test_choices_group_runs_into_apps_as_every_app_view_does():
    """A follow-up build of an app is the same app (its lineage), a failed-only lineage that is
    not the repository's first is not a choice, and BOSS's own housekeeping builds are never
    offered.

    LEGACY UNDECLARED SECOND APP (behaviour change, UI walk 2026-12-07): Lead Inbox was built
    beside Order Board in the same repository before new-app doors declared themselves. It is no
    longer offered in New work's picker — only the repository's first app is; Lead Inbox's own
    page still builds onto it (`app=` names its build)."""
    runs = [_run("crun_b2", "Lead Inbox", root_run_id="crun_b1"),
            _run("crun_c1", "Ticket Desk", status="failed"),
            _run("crun_q1", "Captain: QUALITY IMPROVE PASS"),
            _run("crun_b1", "Lead Inbox"),
            _run("crun_a1", "Order Board")]
    choices = new_work.app_choices(_Runs(runs), "p")
    assert [c["run_id"] for c in choices] == ["crun_a1"]


def test_a_declared_second_app_in_the_same_repository_is_offered():
    runs = [_run("crun_b2", "Lead Inbox", root_run_id="crun_b1", new_app=True),
            _run("crun_b1", "Lead Inbox", new_app=True),
            _run("crun_a1", "Order Board")]
    choices = new_work.app_choices(_Runs(runs), "p")
    assert [c["run_id"] for c in choices] == ["crun_b2", "crun_a1"]
    assert [c["app"] for c in choices] == ["Lead Inbox", "Order Board"]


def test_the_first_app_is_found_beyond_the_newest_window():
    """Review of #480: on a busy project the 200 newest builds are all changes; the app built
    first is older than the window and is still THE app — never the oldest bump in view."""
    bumps = [_run(f"crun_bump{i:03d}", f"Open draft PR bumping dep {i}") for i in range(250)]
    runs = bumps + [_run("crun_app2", "HelpDesk", root_run_id="crun_app1"),
                    _run("crun_app1", "HelpDesk")]
    choices = new_work.app_choices(_Runs(runs), "p")
    assert [c["run_id"] for c in choices] == ["crun_app2"]


def test_a_first_app_whose_builds_all_failed_is_still_the_app():
    runs = [_run("crun_bump", "Open draft PR bumping esbuild"),
            _run("crun_app2", "HelpDesk", status="failed", root_run_id="crun_app1"),
            _run("crun_app1", "HelpDesk", status="failed")]
    assert [c["run_id"] for c in new_work.app_choices(_Runs(runs), "p")] == ["crun_app2"]


def test_a_change_to_the_repository_is_not_an_app():
    """P-1 (UI walk 2026-12-07): a dependency bump, a fast fix or an agent's task started fresh
    in the repository of the project's app is a CHANGE to that app, never a second "app" named
    after the run's sentence. The project keeps one app, so New work builds onto it with no
    picker and Start is never held."""
    runs = [_run("crun_bump2", "Open draft PR bumping esbuild", workflow_run_id="wfr_2"),
            _run("crun_bump1", "Start the dependencycve workflow to patch lodash"),
            _run("crun_fix1", "Open a draft PR bumping vite", status="completed"),
            _run("crun_app2", "Queue Routing for New Tickets", root_run_id="crun_app1"),
            _run("crun_app1", "Queue Routing for New Tickets")]
    choices = new_work.app_choices(_Runs(runs), "p")
    assert [c["run_id"] for c in choices] == ["crun_app2"]


def test_each_repository_keeps_its_own_first_app():
    """Two repositories, two apps (R4's customer shape): each repository's first app stays a
    choice, and a later undeclared lineage in either is a change to that repository's app."""
    other = {"repo": "acme/ledger"}
    runs = [_run("crun_l2", "Bump ledger deps") | {"spec": other},
            _run("crun_l1", "Ledger") | {"spec": other},
            _run("crun_s2", "Fix the checkout typo"),
            _run("crun_s1", "Shop")]
    choices = new_work.app_choices(_Runs(runs), "p")
    assert sorted(c["run_id"] for c in choices) == ["crun_l1", "crun_s1"]


def test_the_only_app_is_called_by_the_project_name():
    """One app: it is the project's app, so the composer says "Change HelpDesk onto main", not
    the sentence of whichever run built it first."""

    class _Named(_Runs):
        def execute(self, *_args, **_kwargs):
            class _R:
                @staticmethod
                def scalar():
                    return "HelpDesk"
            return _R()

    runs = [_run("crun_x2", "Open draft PR bumping esbuild"),
            _run("crun_x1", "Route new tickets to a queue")]
    assert new_work.app_choices(_Named(runs), "p") == [{"run_id": "crun_x1", "app": "HelpDesk"}]


def test_an_inferred_app_whose_change_closed_is_a_change_to_the_branch(monkeypatch):
    """Nobody named the app and its only change was closed: the work is a change on the
    project's branch (no anchor), not a refusal that holds Start."""
    monkeypatch.setattr(new_work, "app_choices",
                        lambda connection, project_id: [{"run_id": "crun_only", "app": "Shop"}])

    def closed(*_args):
        raise new_work.AnchorClosed("Shop's change was closed without merging")

    monkeypatch.setattr(new_work, "app_anchor", closed)
    assert new_work.work_anchor(None, "project", None) is None
    with pytest.raises(new_work.AnchorClosed):
        new_work.work_anchor(None, "project", "crun_only")


def test_nothing_named_without_infer_stays_a_fresh_build(selection):
    selection.extend([{"run_id": "crun_one"}, {"run_id": "crun_two"}])
    assert new_work.work_anchor(None, "project", None, infer=False) is None
    assert new_work.work_anchor(None, "project", "crun_two", infer=False) == {"run_id": "crun_two"}
