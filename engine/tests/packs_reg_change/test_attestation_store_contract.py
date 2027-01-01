"""The attestation store contract, against BOTH stores (the memory one and the pack's Postgres).

The pack API is stateless (a standing BOSS rule): N workers serve it and restarts happen, so all
attestation state is in the database (app/db/001_attestation.sql) and escalation is computed from
the stored due date and level, never from in-process timers. Every test here runs once per store;
the Postgres run needs BOSS_TEST_PG_URL (CI's p0 job sets it) and creates a disposable database.

The restart test is the one the rule exists for: a worker stops between "attestation due" and
"escalate", a fresh worker over the same database escalates, and each step fires exactly once.
"""
from __future__ import annotations

import os
import threading
import urllib.parse
from datetime import date

import pytest

from ._support import ADMIN, NOW, OWNER1, REVIEWER, at, item_for  # noqa: F401  (path setup)
from reg_attest import samples
from reg_attest.attestation import Attestation, AttestationRefused, AttestationService, MemoryNotifier
from reg_attest.audit import verify_events
from reg_attest.config import load
from reg_attest.store import MemoryStore, PgStore, apply_migrations

DB_NAME = "boss_test_reg_attest"


def _admin_url() -> str | None:
    url = os.environ.get("BOSS_TEST_PG_URL") or os.environ.get("BOSS_TEST_DATABASE_URL")
    if not url:
        return None
    url = url.replace("postgresql+psycopg://", "postgresql://")
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


@pytest.fixture(scope="module")
def pg_url():
    admin = _admin_url()
    if admin is None:
        pytest.skip("no BOSS_TEST_PG_URL (a disposable Postgres); the memory run still covers the contract")
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{DB_NAME}"')
        c.execute(f'CREATE DATABASE "{DB_NAME}"')
    parts = urllib.parse.urlsplit(admin)
    url = urllib.parse.urlunsplit(("postgresql+psycopg", parts.netloc, f"/{DB_NAME}", "", ""))
    yield url
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)')


class World:
    """A database (memory or Postgres) and a way to start a fresh worker over it."""

    def __init__(self, kind: str, pg_url: str | None):
        self.kind = kind
        self._engines: list = []
        if kind == "memory":
            self._memory = MemoryStore()
        else:
            from sqlalchemy import create_engine, text

            engine = create_engine(pg_url, future=True)
            self._engines.append(engine)
            apply_migrations(engine)
            apply_migrations(engine)  # idempotent
            with engine.begin() as c:
                for t in ("reg_attest_notifications", "reg_attest_escalations", "reg_attest_audit",
                          "reg_attest_attestations", "reg_attest_schedules", "reg_attest_owners"):
                    c.execute(text(f"DELETE FROM {t}"))
            self._url = pg_url

    def store(self):
        """A new store object, as a freshly started worker would build it."""
        if self.kind == "memory":
            return self._memory  # the memory 'database' outlives the worker object
        from sqlalchemy import create_engine

        engine = create_engine(self._url, future=True)
        self._engines.append(engine)
        return PgStore(engine)

    def worker(self, overlay=None) -> AttestationService:
        return AttestationService(register=samples.register(), directory=samples.directory(),
                                  cfg=load(overlay), store=self.store(), notifier=MemoryNotifier())

    def count(self, table: str) -> int:
        if self.kind == "memory":
            return {"reg_attest_escalations": len(self._memory._escalations),
                    "reg_attest_notifications": len(self._memory.notifications)}[table]
        from sqlalchemy import text

        with self._engines[0].begin() as c:
            return int(c.execute(text(f"SELECT count(*) FROM {table}")).scalar())

    def close(self):
        for e in self._engines:
            e.dispose()


@pytest.fixture(params=["memory", "postgres"])
def world(request):
    url = request.getfixturevalue("pg_url") if request.param == "postgres" else None
    w = World(request.param, url)
    yield w
    w.close()


def _seed(svc: AttestationService) -> None:
    for control_id, owner in samples.OWNERS.items():
        svc.assign_owner(control_id, owner, by=ADMIN, now=NOW)


# ---- the primitives -------------------------------------------------------------------------------

def test_one_attestation_per_control_and_period_and_each_step_claimed_once(world):
    store = world.store()
    item = Attestation(id="att_a", control_id="ctl-100", period="2026-Q4",
                       period_start=date(2026, 10, 1), period_end=date(2026, 12, 31),
                       due=date(2027, 1, 15), owner_id="owner-1", maker_checker=False)
    with store.tx() as tx:
        assert tx.insert_attestation(item, at=NOW) is True
    with store.tx() as tx:
        assert tx.insert_attestation(Attestation(**{**item.__dict__, "id": "att_b"}), at=NOW) is False
        assert tx.find("ctl-100", "2026-Q4").id == "att_a"
        assert tx.get("att_a") == item, "the record round-trips exactly"
        assert tx.claim_escalation("att_a", 1, at=NOW, recipients=["owner-1"]) is True
        assert tx.claim_escalation("att_a", 1, at=NOW, recipients=["owner-1"]) is False
        assert tx.claim_escalation("att_a", 2, at=NOW, recipients=["manager-1"]) is True


def test_owners_and_the_audit_chain_persist(world):
    svc = world.worker()
    _seed(svc)
    again = world.worker()  # another worker reads the same truth
    assert again.owners == samples.OWNERS
    events = again.audit.as_dicts()
    assert [e["action"] for e in events] == ["owner.assigned"] * 4
    assert verify_events(events)["ok"]


def test_a_refusal_rolls_back_and_is_still_audited(world):
    svc = world.worker()
    _seed(svc)
    svc.open_due(NOW)
    att = item_for(svc, "ctl-200")
    with pytest.raises(AttestationRefused):
        svc.submit(att.id, statement="x", evidence_links=["ev-200-a"], signer=OWNER1, now=NOW)
    fresh = world.worker()
    assert fresh.get(att.id).status == "open"
    assert [e.action for e in fresh.audit.events(object_id=att.id)] == ["attestation.opened",
                                                                       "attestation.refused"]


def test_the_whole_flow_reads_back_identically_from_a_fresh_worker(world):
    svc = world.worker()
    _seed(svc)
    svc.open_due(NOW)
    hi = item_for(svc, "ctl-300")
    svc.submit(hi.id, statement="Yearly test ran.", evidence_links=["ev-300-a"], signer=OWNER1, now=NOW)
    svc.review(hi.id, checker=REVIEWER, approve=True, note="", now=at(2027, 1, 6))
    fresh = world.worker()
    got = fresh.get(hi.id)
    assert (got.status, got.signer_id, got.checker_id) == ("attested", "owner-1", "reviewer-1")
    assert got.payload_sha256 == svc.get(hi.id).payload_sha256
    assert fresh.open_due(NOW) == [], "opening is idempotent across workers"
    assert verify_events(fresh.audit.as_dicts())["ok"]


# ---- restarts and N workers -----------------------------------------------------------------------

def test_a_restart_between_due_and_escalate_still_escalates_exactly_once(world):
    first = world.worker()
    _seed(first)
    first.open_due(NOW)
    target = item_for(first, "ctl-100").id
    del first  # the worker stops after the attestation is opened, before it falls due

    # due date: a fresh worker sweeps; step 1 fires once
    second = world.worker()
    sent = second.run_escalations(at(2027, 1, 15))
    assert [(n.recipient_id, n.level) for n in sent if n.attestation_id == target] == [("owner-1", 1)]
    del second  # restart again, same day

    third = world.worker()
    assert [n for n in third.run_escalations(at(2027, 1, 15)) if n.attestation_id == target] == []
    # a week later another fresh worker takes exactly the next step
    fourth = world.worker()
    later = [n for n in fourth.run_escalations(at(2027, 1, 22)) if n.attestation_id == target]
    assert [(n.recipient_id, n.level) for n in later] == [("manager-1", 2)]
    item = world.worker().get(target)
    assert [e.level for e in item.escalations] == [1, 2] and item.escalation_level == 2
    steps = [e for e in world.worker().audit.events(object_id=target)
             if e.action in ("attestation.notified", "attestation.escalated")]
    assert [e.details["level"] for e in steps] == [1, 2]


def test_concurrent_workers_sweeping_at_once_fire_each_step_once(world):
    svc = world.worker()
    _seed(svc)
    svc.open_due(NOW)
    workers = [world.worker() for _ in range(4)]
    sent: list = []
    lock = threading.Lock()
    errors: list = []

    def sweep(w):
        try:
            got = w.run_escalations(at(2027, 1, 30))  # 15 days late: steps 1, 2 and 3 all due
            with lock:
                sent.extend(got)
        except Exception as exc:  # noqa: BLE001 — surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=sweep, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    keys = [(n.attestation_id, n.level, n.recipient_id) for n in sent]
    assert len(keys) == len(set(keys)), "no notification twice"
    opened = len(svc.all())
    assert world.count("reg_attest_escalations") == 3 * opened
    assert world.count("reg_attest_notifications") == len(sent)
    assert verify_events(world.worker().audit.as_dicts())["ok"], "one chain under N writers"


def test_the_service_holds_no_state_of_its_own():
    """The class guard for the stateless rule: the service's fields are its collaborators only.
    A dict, list or counter added here would be per-worker state that N workers disagree on."""
    import dataclasses

    names = {f.name for f in dataclasses.fields(AttestationService)}
    assert names == {"register", "directory", "cfg", "store", "notifier"}
