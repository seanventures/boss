"""BOSSAPP-1038: Work Tree store split regression tests.

Proves that a project with 41+ live list-store items (workflow runs, standalone builds, PRs,
planned items) and an empty work_items graph returns all items in `work_items.tree()` without
duplicates, preserves statuses (`Failed` stays `Failed`, never `Cancelled` or `Done`), respects
`include_closed`, `label`, `include_listed`, `limit`, and never leaks runs linked to private
work items.
"""
from __future__ import annotations

from typing import Any

import pytest

from boss_engine.services import work_items as wi


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _NestedTx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConnection:
    """Minimal DB connection double that serves graph rows and project work_items claims."""

    def __init__(self, *, visible_rows: list[dict[str, Any]], all_rows: list[dict[str, Any]] | None = None):
        self.visible_rows = visible_rows
        self.all_rows = all_rows if all_rows is not None else visible_rows

    def begin_nested(self) -> _NestedTx:
        return _NestedTx()

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(stmt)
        if "SELECT id, subject_id FROM work_items" in sql:
            return _FakeResult([{"id": r["id"], "subject_id": r.get("subject_id")} for r in self.all_rows])
        if "SELECT w.* FROM work_items w" in sql:
            return _FakeResult(self.visible_rows)
        if "FROM work_item_labels" in sql or "FROM work_item_relations" in sql:
            return _FakeResult([])
        if "FROM goals" in sql or "FROM labels" in sql:
            return _FakeResult([])
        return _FakeResult([])


def _make_list_items(count: int = 41) -> list[dict[str, Any]]:
    states = [
        ("running", "running"),
        ("needs_you", "waiting"),
        ("stalled", "running"),
        ("planned", "queued"),
        ("failed", "failed"),
        ("done", "completed"),
        ("done", "cancelled"),
    ]
    out: list[dict[str, Any]] = []
    for i in range(count):
        state, raw_status = states[i % len(states)]
        out.append({
            "id": f"wfr_{i:03d}",
            "title": f"Live work item #{i + 1}",
            "label": f"Work #{i + 1}",
            "state": state,
            "status": raw_status,
            "source": "workflow_run" if i % 2 == 0 else "code_task",
            "source_label": "Workflow" if i % 2 == 0 else "Build",
            "work_item_id": None,
            "created_at": f"2026-11-29T10:{i % 60:02d}:00+00:00",
            "updated_at": f"2026-11-29T11:{i % 60:02d}:00+00:00",
        })
    return out


def _patch_tree_helpers(monkeypatch: pytest.MonkeyPatch, list_items: list[dict[str, Any]]) -> None:
    from boss_engine.services import work_holds
    from boss_engine.services.project_experience import work as px_work

    monkeypatch.setattr(work_holds, "held_items", lambda conn, ids: set())
    monkeypatch.setattr(wi, "list_goals", lambda conn, pid: [])
    monkeypatch.setattr(wi, "list_labels", lambda conn, pid: [])
    monkeypatch.setattr(wi, "open_blockers", lambda conn, item_id: [])
    monkeypatch.setattr(px_work, "everything", lambda conn, pid, limit=60: list_items[:limit])


def test_tree_returns_all_41_live_list_items_when_graph_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = _make_list_items(41)
    _patch_tree_helpers(monkeypatch, listed)
    conn = _FakeConnection(visible_rows=[])

    result = wi.tree(conn, "proj_41")

    assert result["count"] == 41
    assert len(result["items"]) == 41
    ids = [n["id"] for n in result["items"]]
    assert len(set(ids)) == 41
    assert all(i.startswith("run:") for i in ids)
    assert all(n["listed"] is True for n in result["items"])
    assert sum(result["by_status"].values()) == 41

    # Status preservation: Failed stays Failed (never Cancelled or Done); Cancelled stays Cancelled.
    by_subject = {n["subject_id"]: n for n in result["items"]}
    for item in listed:
        node = by_subject[item["id"]]
        if item["state"] == "failed":
            assert node["status"] == "blocked"
            assert node["status_words"] == "Failed"
        elif item["state"] == "done" and item["status"] == "cancelled":
            assert node["status"] == "cancelled"
            assert node["status_words"] == "Cancelled"
        elif item["state"] == "done":
            assert node["status"] == "done"
            assert node["status_words"] == "Done"
        elif item["state"] == "needs_you":
            assert node["status"] == "in_review"
            assert node["status_words"] == "Needs you"


def test_tree_dedupes_runs_linked_by_subject_id_or_work_item_id_and_protects_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = _make_list_items(41)
    # wfr_000 is linked by subject_id on a visible graph node;
    # wfr_001 is linked via work_item_id on a visible graph node whose subject_id is its own id;
    # wfr_002 is linked via work_item_id to a PRIVATE graph node hidden from this viewer;
    # wfr_003 is an imported ticket row (origin == "ticket_import") already in the graph.
    listed[1]["work_item_id"] = "wi_explicit"
    listed[2]["work_item_id"] = "wi_private"
    listed[3]["origin"] = "ticket_import"

    visible_graph = [
        {
            "id": "wi_subj", "project_id": "proj_41", "human_key": "WI-1",
            "title": "Linked via subject_id", "description": "", "status": "active",
            "parent_id": None, "goal_id": None, "assignee": None, "responsible_person": None,
            "subject_type": "workflow_run", "subject_id": "wfr_000", "visibility": "project",
        },
        {
            "id": "wi_explicit", "project_id": "proj_41", "human_key": "WI-2",
            "title": "Linked via work_item_id", "description": "", "status": "active",
            "parent_id": None, "goal_id": None, "assignee": None, "responsible_person": None,
            "subject_type": "item", "subject_id": "wi_explicit", "visibility": "project",
        },
    ]
    all_graph = visible_graph + [
        {"id": "wi_private", "subject_id": "wi_private"},
    ]
    _patch_tree_helpers(monkeypatch, listed)
    conn = _FakeConnection(visible_rows=visible_graph, all_rows=all_graph)

    result = wi.tree(conn, "proj_41")

    # 2 visible graph items + (41 - 4 claimed/imported) = 39 total; ZERO duplicates, ZERO private leak.
    assert result["count"] == 39
    assert len(result["items"]) == 39
    ids = [n["id"] for n in result["items"]]
    assert len(set(ids)) == 39
    assert "wi_subj" in ids
    assert "wi_explicit" in ids
    assert "run:wfr_000" not in ids
    assert "run:wfr_001" not in ids
    assert "run:wfr_002" not in ids  # private work item's run must NOT leak!
    assert "run:wfr_003" not in ids  # ticket_import skipped


def test_tree_filtering_and_limit_with_list_store_items(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = _make_list_items(41)
    _patch_tree_helpers(monkeypatch, listed)
    conn = _FakeConnection(visible_rows=[])

    # include_closed=False drops done & cancelled, but KEEPS Failed!
    open_only = wi.tree(conn, "proj_41", include_closed=False)
    open_statuses = {n["status"] for n in open_only["items"]}
    assert "done" not in open_statuses
    assert "cancelled" not in open_statuses
    failed_nodes = [n for n in open_only["items"] if n.get("status_words") == "Failed"]
    assert len(failed_nodes) == sum(1 for x in listed if x["state"] == "failed")

    # label filter skips unlabelled list-store rows.
    labelled = wi.tree(conn, "proj_41", label="payments")
    assert labelled["count"] == 0
    assert labelled["items"] == []

    # include_listed=False returns graph-only items.
    graph_only = wi.tree(conn, "proj_41", include_listed=False)
    assert graph_only["count"] == 0
    assert graph_only["items"] == []

    # limit caps total returned items.
    capped = wi.tree(conn, "proj_41", limit=15)
    assert capped["count"] == 15
    assert len(capped["items"]) == 15


def test_project_experience_work_selects_and_emits_work_item_id() -> None:
    """Verify both workflow runs and standalone builds expose work_item_id for store-split dedupe."""
    import inspect
    from boss_engine.services.project_experience import work as px_work

    attempt_sql = px_work._attempt_sql()
    assert "c.work_item_id" in attempt_sql

    run_src = inspect.getsource(px_work._run_items)
    assert "r.work_item_id" in run_src
    assert '"work_item_id"' in run_src

    build_src = inspect.getsource(px_work._build_items)
    assert '"work_item_id"' in build_src
