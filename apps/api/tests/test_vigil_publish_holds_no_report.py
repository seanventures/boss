"""A Vigil report published to Confluence never enters Postgres (#542 review blocker 1).

The consent and the decision hold a reference (run, report path, version, sha256). The
approver's diff is rendered at view time from the store through the permission-checked API; the
write reads the Markdown from the store when the approved change is applied; once retention
deleted the run, the pending publish shows "report expired" and the approval writes nothing."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.connectors.docs.confluence import Page
from boss_engine.connectors.tickets.contract import NotFound
from boss_engine.services import confluence_publish as cp
from boss_engine.services import docs_connections
from boss_engine.vigil import publish, runs
from boss_engine.vigil.store import LocalStore

PROJECT = "boss-dogfood"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SECRET = "# Weekly\n\neu-west-1 checkout-api 5xx 8.13% PRIVATE-METRIC-VALUE\n"


class FakeConfluence:
    def __init__(self):
        self.created = []

    def find_page(self, title, space):
        raise NotFound("no page")

    def space_id(self, space):
        return "123"

    def get_page(self, page_id, body=True):
        raise NotFound("no page")

    def create_page(self, *, space, title, markdown, parent_id=None):
        self.created.append(markdown)
        return Page(id="p1", title=title, space_key=space, version=1, url="https://c/p1")

    def written_page(self, **_k):
        return None


@pytest.fixture()
def org(engine):
    org_id = str(get_settings().default_org_id)
    with engine.begin() as c:
        c.execute(text("DELETE FROM vigil_runs WHERE org_id = :o"), {"o": org_id})
    yield org_id


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vigil_store", "local")
    monkeypatch.setattr(get_settings(), "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


@pytest.fixture()
def confluence(monkeypatch):
    fake = FakeConfluence()
    monkeypatch.setattr(docs_connections, "client_for", lambda *_a, **_k: (None, fake))
    monkeypatch.setattr(cp, "DISPATCH", "manual")
    return fake


def _run(engine, store, org, days):
    with engine.begin() as c:
        folder = runs.open_run(c, store, org_id=org, project_id=PROJECT, task_id="vt_publish",
                               period_start=NOW - timedelta(days=days),
                               period_end=NOW - timedelta(days=days - 7))
        folder.put("report/v1.md", SECRET.encode())
        scope = {"task": {"id": "vt_publish", "name": "Weekly"},
                 "period": {"start": 0, "end": 604800}}
        filed = publish.propose(c, get_settings(), project_id=PROJECT, folder=folder,
                                scope=scope, conf={"space": "OPS", "title": "Weekly"}, version=1)
        runs.seal_listing(folder)
        runs.complete(c, folder)
    return folder, filed


def _rows_text(engine, filed) -> str:
    with engine.connect() as c:
        consent = c.execute(text("SELECT row_to_json(x)::text FROM change_consents x "
                                 "WHERE id = :i"), {"i": filed["consent_id"]}).scalar()
        decision = c.execute(text("SELECT row_to_json(x)::text FROM decisions x WHERE id = :i"),
                             {"i": filed["decision_id"]}).scalar()
    return f"{consent}\n{decision}"


def _approve(engine, filed):
    with engine.begin() as c:
        c.execute(text("UPDATE change_consents SET status = 'approved', decided_by = 'ceo', "
                       "decided_at = now() WHERE id = :i"), {"i": filed["consent_id"]})


def test_the_consent_and_decision_hold_a_reference_and_the_write_reads_the_store(
        engine, client, org, store, confluence):
    folder, filed = _run(engine, store, org, 14)
    assert filed["status"] == "pending"
    held = _rows_text(engine, filed)
    assert "PRIVATE-METRIC-VALUE" not in held and "checkout-api 5xx" not in held
    assert folder.manifest.run_id in held and "report/v1.md" in held
    # The approver's view renders the diff now, from the store, through the API.
    got = client.get(f"/v1/vigil/runs/{folder.manifest.run_id}/confluence/{filed['consent_id']}")
    assert got.status_code == 200, got.text
    view = got.json()["publish"]
    assert view["report"] == "available" and "PRIVATE-METRIC-VALUE" in view["diff"]
    # Approved: the write reads the Markdown from the store.
    _approve(engine, filed)
    done = cp.reconcile_pending(engine, get_settings(), project_id=PROJECT)
    assert done and done[0]["ok"], done
    assert confluence.created == [SECRET]
    assert "PRIVATE-METRIC-VALUE" not in _rows_text(engine, filed)


def test_after_retention_the_pending_publish_says_report_expired(engine, client, org, store,
                                                                 confluence):
    folder, filed = _run(engine, store, org, 21)
    with engine.begin() as c:
        c.execute(text("UPDATE vigil_runs SET deleted_at = now(), status = 'deleted' "
                       "WHERE run_id = :r"), {"r": folder.manifest.run_id})
    store.delete_folder(folder.prefix)
    with engine.connect() as c:
        view = publish.view(c, get_settings(), filed["consent_id"])
    assert view["report"] == "report_expired" and view["diff"] is None
    _approve(engine, filed)
    cp.reconcile_pending(engine, get_settings(), project_id=PROJECT)
    assert confluence.created == []
    with engine.connect() as c:
        status = c.execute(text("SELECT status FROM change_consents WHERE id = :i"),
                           {"i": filed["consent_id"]}).scalar()
        failed = c.execute(text(
            "SELECT data->>'error' FROM events WHERE event_type = "
            "'docs.confluence_publish_failed' AND entity_id = :i"),
            {"i": filed["consent_id"]}).scalar()
    assert status == "rejected" and "expired" in (failed or "")
