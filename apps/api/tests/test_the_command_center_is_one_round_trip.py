"""The Command Center in one round trip (console perf audit 2027-01-01, finding 8).

The page polled the view beside one endpoint per panel (the Factory's apps, the agents-at-work
strip, the environment blockers, the machine reading): 133-142 browser reads in 20 s. The view
now carries those parts on request (`include=`), read at the same time, and the composed answer
is shared through Postgres for a few seconds until the project's next event. Pinned here:

  * the parts are the same answers their own endpoints give;
  * the ETag covers the parts: an unchanged page is a 304, a changed part is a 200;
  * the answer is kept in Postgres, not in a process: a second API instance (its own engine)
    reads what the first computed, and an event in the project invalidates it at once;
  * a part that fails is null, never the page.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

from apps.api.tests import command_center_view_seed as seed
from boss_engine.services import command_center_page as ccp
from boss_engine.services import command_center_view as ccv

PID = seed.PROJECT
ALL = "apps,ambient,blockers,resources"


@pytest.fixture(autouse=True)
def _fresh(engine):
    ccv._PULSE_MEMO.clear()
    ccv._DELIVERY_MEMO.clear()
    yield
    ccv._PULSE_MEMO.clear()


def _page(client, include: str = ALL, **headers):
    return client.get("/v1/command-center/view",
                      params={"project_id": PID, "tz": "UTC", "include": include}, headers=headers)


def test_the_view_carries_each_panels_own_answer(client):
    got = _page(client)
    assert got.status_code == 200, got.text
    body = got.json()
    for key in ("apps", "ambient", "environment_blockers", "resources"):
        assert key in body, key
    apps = client.get("/v1/factory/apps", params={"project_id": PID}).json()
    assert body["apps"]["apps"] == apps["apps"]
    ambient = client.get("/v1/ambient/work-items",
                         params={"project_id": PID, "filter": "all", "limit": 50}).json()
    assert body["ambient"]["items"] == ambient["items"]
    blockers = client.get(f"/v1/projects/{PID}/environment-blockers").json()
    assert body["environment_blockers"] == blockers["blockers"]
    assert body["resources"]["level"] in ("ok", "elevated", "critical")
    # The view itself is unchanged by the parts.
    bare = client.get("/v1/command-center/view", params={"project_id": PID, "tz": "UTC"}).json()
    assert body["status"] == bare["status"] and body["counts"] == bare["counts"]
    assert "apps" not in bare


def test_an_unchanged_page_is_a_304_and_a_new_event_is_a_fresh_read(client, engine):
    first = _page(client)
    etag = first.headers["etag"]
    assert first.json()["etag"] == etag and etag.startswith('"ccp-')
    again = _page(client, **{"If-None-Match": etag})
    assert again.status_code == 304
    assert "kept" in again.headers.get("server-timing", "")
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO events (id, project_id, event_type, actor, entity_type, entity_id) "
            "VALUES (:i, :p, 'test.changed', 'ceo', 'test', 't1')"), {"i": seed.uid("evt"), "p": PID})
    after = _page(client, **{"If-None-Match": etag})
    assert "read" in after.headers.get("server-timing", "")


def test_a_second_instance_reads_what_the_first_computed(engine, database_url):
    """Stateless API: the kept answer lives in Postgres. Instance A computes; instance B (its
    own engine and pool, as another API process would have) gets it without computing."""
    other = create_engine(database_url, future=True)
    try:
        key = ccp.cache_key(PID, "UTC", None, ["apps"])
        computed: list[str] = []

        def compute_a():
            computed.append("a")
            return {"etag": '"a"', "from": "instance-a"}

        def compute_b():
            computed.append("b")
            return {"etag": '"b"', "from": "instance-b"}

        a, hit_a = ccp.cached(engine, key, PID, compute_a)
        b, hit_b = ccp.cached(other, key, PID, compute_b)
        assert (hit_a, hit_b) == (False, True)
        assert b["from"] == "instance-a" and computed == ["a"]
        # An event in the project: the next read on either instance computes again.
        with engine.begin() as c:
            c.execute(text(
                "INSERT INTO events (id, project_id, event_type, actor, entity_type, entity_id) "
                "VALUES (:i, :p, 'test.changed', 'ceo', 'test', 't2')"),
                {"i": seed.uid("evt"), "p": PID})
        c2, hit_c = ccp.cached(other, key, PID, compute_b)
        assert hit_c is False and c2["from"] == "instance-b"
    finally:
        other.dispose()


def test_a_kept_answer_expires_after_its_ttl(engine):
    key = ccp.cache_key(PID, "UTC", None, ["ambient"])
    t0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ccp.cached(engine, key, PID, lambda: {"n": 1}, now=t0)
    _, hit = ccp.cached(engine, key, PID, lambda: {"n": 2},
                        now=t0.replace(second=int(ccp.READ_CACHE_SECONDS) - 1))
    assert hit is True
    body, hit = ccp.cached(engine, key, PID, lambda: {"n": 3},
                           now=t0.replace(second=int(ccp.READ_CACHE_SECONDS) + 1))
    assert hit is False and body == {"n": 3}


def test_a_part_that_fails_is_null_never_the_page(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("the factory is unreadable")

    monkeypatch.setitem(ccp.READERS, "apps", boom)
    got = _page(client, include="apps,blockers")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["apps"] is None and isinstance(body["environment_blockers"], list)
    assert body["counts"]["agents"] >= 0


def test_unknown_parts_are_ignored_and_a_bare_read_is_not_kept(client, engine):
    assert ccp.wanted("apps,nope, resources") == ["apps", "resources"]
    client.get("/v1/command-center/view", params={"project_id": PID, "tz": "UTC"})
    with engine.connect() as c:
        kept = c.execute(text("SELECT count(*) FROM read_cache WHERE project_id = :p"),
                         {"p": PID}).scalar_one()
    assert kept == 0
