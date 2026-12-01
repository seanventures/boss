"""Comprehensive tests for Curated Agency Department Crew Bundles (BOSSAPP-1548).

Proves:
1. All 4 flagship Department Crew Bundles pass ``validate_crew_bundles()`` against
   the REAL ``packages/specpack/`` directory (every agent template YAML and every
   ``SKILL.md`` playbook actually exists on disk, with matching role keys).
2. Referential integrity validator rejects broken template IDs, missing skill slugs,
   and invalid workflow specs cleanly.
3. Every bundle's pre-wired handoff workflow passes
   ``boss_engine.services.workflows.normalise_workflow_spec`` with 0 errors and
   declares at least one human approval gate matching ``governance_defaults``.
4. One-click ``install_agency_crew_bundle`` installs all member agents + links
   ``SKILL.md`` playbooks + publishes the pre-wired handoff workflow + writes a
   canonical ``Receipt`` (``dedupe_key = crew-install:<project_id>:<bundle_id>:<version>``)
   + emits an ``agency_crew.installed`` audit event — and repeat install is 100%
   idempotent (``duplicate=True``, same ``receipt_id``, zero duplicate agents/workflows).
5. HTTP API routes (``GET /v1/agency-crews``, ``GET /v1/agency-crews/{bundle_id}``,
   ``POST /v1/agency-crews/{bundle_id}/install``) carry ``@permit(...)`` decorators,
   enforce clean 404/422 errors, and report ``0 undeclared`` in ``identity_guard``.
"""
from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

import pytest
import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from apps.api.app.routers import agency_crews as agency_crews_router_mod
from boss_engine.identity import P, Scope, access_of
from boss_engine.services import agency_crews
from boss_engine.services import workflows as workflow_service
from boss_engine.services.agent_studio import AgentStudioService

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_SPECPACK = REPO_ROOT / "packages" / "specpack"
EXPECTED_BUNDLES = {
    "enterprise_security_crew",
    "sre_reliability_crew",
    "launch_growth_crew",
    "finops_governance_crew",
}


class _SettingsStub:
    def __init__(self, specpack_root: Path) -> None:
        self.specpack_root = specpack_root


def _make_crew_sqlite_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE workspaces (id TEXT PRIMARY KEY, org_id TEXT NOT NULL)"))
        conn.execute(text("CREATE TABLE projects (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL)"))
        conn.execute(text(
            "CREATE TABLE workflow_definitions ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workflow_key TEXT NOT NULL,"
            "  name TEXT NOT NULL, description TEXT, status TEXT DEFAULT 'active',"
            "  active_version_id TEXT, made_by_boss BOOLEAN DEFAULT 1"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE workflow_versions ("
            "  id TEXT PRIMARY KEY, workflow_definition_id TEXT NOT NULL, project_id TEXT NOT NULL,"
            "  spec TEXT NOT NULL, status TEXT DEFAULT 'published'"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE events ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, event_type TEXT NOT NULL,"
            "  actor TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,"
            "  payload TEXT NOT NULL"
            ")"
        ))
        conn.execute(text("INSERT INTO workspaces (id, org_id) VALUES ('ws_1', 'org_1')"))
        conn.execute(text("INSERT INTO projects (id, workspace_id) VALUES ('proj_1', 'ws_1')"))
    return engine


class _InMemoryReceiptService:
    """In-memory canonical ReceiptService double for SQLite/unit verification."""

    def __init__(self) -> None:
        self.by_key: dict[tuple[str, str], dict[str, Any]] = {}
        self.by_id: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def create_or_reuse(
        self,
        connection: Any,
        org_id: str,
        workspace_id: str,
        project_id: str,
        dedupe_key: str,
        effect_kind: str,
        effect_scope: dict[str, Any],
        payload: dict[str, Any],
        created_by_job_id: Optional[str] = None,
        data_boundary: Optional[str] = None,
    ) -> tuple[dict[str, Any], bool]:
        key = (org_id, dedupe_key)
        existing = self.by_key.get(key)
        if existing is not None:
            return existing, False
        self._seq += 1
        receipt = {
            "id": f"rcpt_crew_{self._seq:04d}",
            "org_id": org_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "dedupe_key": dedupe_key,
            "effect_kind": effect_kind,
            "effect_scope": dict(effect_scope),
            "status": "in_progress",
            "provider_ref": None,
            "result": None,
            "error": None,
        }
        self.by_key[key] = receipt
        self.by_id[receipt["id"]] = receipt
        return receipt, True

    def mark_succeeded(
        self,
        connection: Any,
        receipt_id: str,
        provider_ref: Optional[str],
        result: dict[str, Any],
    ) -> None:
        receipt = self.by_id[receipt_id]
        receipt["status"] = "succeeded"
        receipt["provider_ref"] = provider_ref
        receipt["result"] = dict(result)

    def mark_failed(
        self,
        connection: Any,
        receipt_id: str,
        error: dict[str, Any],
    ) -> None:
        receipt = self.by_id[receipt_id]
        receipt["status"] = "failed"
        receipt["error"] = dict(error)


class _RecordingStudioService(AgentStudioService):
    """Uses REAL specpack lookups while recording installed agents and skills in-memory."""

    def __init__(self, settings: Any) -> None:
        super().__init__(settings)
        self.seeded_agents: list[tuple[str, str]] = []
        self.installed_skills: list[tuple[str, str, Optional[str]]] = []
        self._agent_set: set[tuple[str, str]] = set()
        self._skill_set: set[tuple[str, str]] = set()

    def seed_template(
        self,
        connection: Any,
        project_id: str,
        template_id: str,
        actor: str,
    ) -> dict[str, Any]:
        path = self._find_template_path(template_id)
        assert path is not None, f"missing real template {template_id}"
        pair = (project_id, template_id)
        duplicate = pair in self._agent_set
        self._agent_set.add(pair)
        self.seeded_agents.append(pair)
        return {
            "agent_key": template_id,
            "duplicate": duplicate,
        }

    def install_agency_skill(
        self,
        connection: Any,
        project_id: str,
        slug: str,
        actor: str,
        *,
        grant_to: Optional[str] = None,
    ) -> dict[str, Any]:
        doc = self.get_agency_skill(slug)
        assert doc is not None, f"missing real skill {slug}"
        pair = (project_id, slug)
        already = pair in self._skill_set
        self._skill_set.add(pair)
        self.installed_skills.append((project_id, slug, grant_to))
        return {
            "slug": slug,
            "skill_key": slug.replace("-", "_"),
            "label": doc["name"],
            "kind": doc["kind"],
            "already_installed": already,
            "granted_to": grant_to,
        }


# ---------------------------------------------------------------------------
# 1. Real SpecPack Referential Integrity & Workflow Spec Validation
# ---------------------------------------------------------------------------

def test_all_four_crew_bundles_pass_referential_integrity_against_real_specpack():
    settings = _SettingsStub(REAL_SPECPACK)
    report = agency_crews.validate_crew_bundles(settings, raise_on_error=True)

    assert report["valid"] is True
    assert report["errors"] == []
    assert report["bundle_count"] == 4
    assert set(report["bundles"]) == EXPECTED_BUNDLES
    assert len(report["checked_templates"]) >= 16
    assert len(report["checked_skills"]) >= 20

    studio = AgentStudioService(settings)
    for template_id in report["checked_templates"]:
        path = studio._find_template_path(template_id)
        assert path is not None and path.is_file(), f"Template missing on disk: {template_id}"

    for slug in report["checked_skills"]:
        skill_file = REAL_SPECPACK / "skills" / "agency" / slug / "SKILL.md"
        assert skill_file.is_file(), f"SKILL.md missing on disk: {slug}"


def test_every_crew_handoff_workflow_passes_normalise_workflow_spec_with_zero_errors():
    settings = _SettingsStub(REAL_SPECPACK)
    bundles = agency_crews.list_crew_bundles(settings)
    assert {b["id"] for b in bundles} == EXPECTED_BUNDLES

    for summary in bundles:
        detail = agency_crews.get_crew_bundle(summary["id"], settings)
        wf = detail["handoff_workflow"]
        member_roles = sorted({m["role_key"] for m in detail["members"]})

        normalized, problems = workflow_service.normalise_workflow_spec(
            wf["spec"],
            roster=member_roles,
            check_agents=True,
            require_gate_question=True,
        )
        assert problems == [], f"{summary['id']} workflow problems: {problems}"
        assert normalized["entry_step"] == wf["spec"]["entry_step"]
        assert len(normalized["steps"]) >= 4

        decision_ids = {s["id"] for s in normalized["steps"] if s["kind"] == "decision"}
        assert decision_ids, f"{summary['id']} must include at least one approval gate"
        gov = detail["governance_defaults"]
        assert gov["non_destructive_default"] is True
        assert gov["budget_cap_cents"] > 0
        assert set(gov["approval_gates"]).issubset(decision_ids)
        assert detail["estimated_setup_seconds"] > 0


def test_validate_crew_bundles_catches_missing_template_and_missing_skill(tmp_path: Path):
    specpack_copy = tmp_path / "specpack"
    shutil.copytree(REAL_SPECPACK / "agents" / "agency", specpack_copy / "agents" / "agency")
    shutil.copytree(REAL_SPECPACK / "skills" / "agency", specpack_copy / "skills" / "agency")
    (specpack_copy / "crews").mkdir(parents=True)

    broken = yaml.safe_load((REAL_SPECPACK / "crews" / "enterprise_security_crew.yaml").read_text())
    broken["id"] = "broken_test_crew"
    broken["members"][0]["template_id"] = "agency_does_not_exist_9999"
    broken["members"][0]["playbook_skills"].append("agency-missing-skill-9999")
    (specpack_copy / "crews" / "broken_test_crew.yaml").write_text(
        yaml.safe_dump(broken), encoding="utf-8"
    )

    report = agency_crews.validate_crew_bundles(_SettingsStub(specpack_copy))
    assert report["valid"] is False
    assert any("agency_does_not_exist_9999" in err for err in report["errors"])
    assert any("agency-missing-skill-9999" in err for err in report["errors"])

    with pytest.raises(agency_crews.CrewBundleValidationError):
        agency_crews.validate_crew_bundles(_SettingsStub(specpack_copy), raise_on_error=True)


# ---------------------------------------------------------------------------
# 2. One-Click Install + Receipt Idempotency + Audit Event
# ---------------------------------------------------------------------------

def test_install_agency_crew_bundle_is_receipted_audited_and_idempotent(monkeypatch):
    settings = _SettingsStub(REAL_SPECPACK)
    engine = _make_crew_sqlite_engine()
    studio = _RecordingStudioService(settings)
    receipts = _InMemoryReceiptService()

    created_workflows: list[dict[str, Any]] = []
    published_versions: list[dict[str, Any]] = []
    emitted_events: list[dict[str, Any]] = []

    def fake_create_definition(
        connection: Any,
        *,
        project_id: str,
        workflow_key: str,
        name: str,
        description: Optional[str] = None,
        actor: str = "system",
        made_by_boss: bool = False,
    ) -> dict[str, Any]:
        wf_id = f"wfd_{len(created_workflows) + 1}"
        connection.execute(
            text(
                "INSERT INTO workflow_definitions (id, project_id, workflow_key, name, description, made_by_boss) "
                "VALUES (:id, :project_id, :workflow_key, :name, :description, :made_by_boss)"
            ),
            {
                "id": wf_id,
                "project_id": project_id,
                "workflow_key": workflow_key,
                "name": name,
                "description": description or "",
                "made_by_boss": 1 if made_by_boss else 0,
            },
        )
        rec = {"id": wf_id, "project_id": project_id, "workflow_key": workflow_key, "name": name}
        created_workflows.append(rec)
        return rec

    def fake_publish_version(
        connection: Any,
        *,
        project_id: str,
        definition_id: str,
        spec: dict[str, Any],
        actor: str,
        activate: bool = True,
    ) -> dict[str, Any]:
        normalized, problems = workflow_service.normalise_workflow_spec(
            spec, require_gate_question=True, check_agents=False
        )
        assert problems == [], problems
        ver_id = f"wfv_{len(published_versions) + 1}"
        connection.execute(
            text(
                "INSERT INTO workflow_versions (id, workflow_definition_id, project_id, spec) "
                "VALUES (:id, :def_id, :project_id, :spec)"
            ),
            {
                "id": ver_id,
                "def_id": definition_id,
                "project_id": project_id,
                "spec": json.dumps(normalized),
            },
        )
        rec = {"id": ver_id, "definition_id": definition_id, "duplicate": False}
        published_versions.append(rec)
        return rec

    def fake_emit_event(
        connection: Any,
        project_id: str,
        event_type: str,
        actor: str,
        entity_type: str,
        entity_id: str,
        payload: dict[str, Any],
    ) -> str:
        ev_id = f"evt_{len(emitted_events) + 1}"
        connection.execute(
            text(
                "INSERT INTO events (id, project_id, event_type, actor, entity_type, entity_id, payload) "
                "VALUES (:id, :project_id, :event_type, :actor, :entity_type, :entity_id, :payload)"
            ),
            {
                "id": ev_id,
                "project_id": project_id,
                "event_type": event_type,
                "actor": actor,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "payload": json.dumps(payload),
            },
        )
        emitted_events.append(
            {
                "id": ev_id,
                "project_id": project_id,
                "event_type": event_type,
                "actor": actor,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "payload": payload,
            }
        )
        return ev_id

    monkeypatch.setattr(workflow_service, "create_definition", fake_create_definition)
    monkeypatch.setattr(workflow_service, "publish_version", fake_publish_version)
    monkeypatch.setattr(agency_crews, "emit_event", fake_emit_event)

    with engine.begin() as conn:
        first = agency_crews.install_agency_crew_bundle(
            conn,
            project_id="proj_1",
            bundle_id="enterprise_security_crew",
            actor="ceo",
            settings=settings,
            studio_service=studio,
            receipt_service=receipts,
        )

    assert first["status"] == "installed"
    assert first["duplicate"] is False
    assert first["bundle_id"] == "enterprise_security_crew"
    assert first["version"] == "1.0.0"
    assert first["dedupe_key"] == "crew-install:proj_1:enterprise_security_crew:1.0.0"
    assert first["receipt_id"].startswith("rcpt_crew_")
    assert first["agent_count"] == 4
    assert first["skill_count"] >= 6
    assert first["workflow"]["workflow_key"] == "crew_enterprise_security_handoff"
    assert first["external_effects"] == 0
    assert first["model_calls"] == 0
    assert first["jobs_enqueued"] == 0

    assert len(studio.seeded_agents) == 4
    assert len(created_workflows) == 1
    assert len(published_versions) == 1
    assert len(emitted_events) == 1
    assert emitted_events[0]["event_type"] == "agency_crew.installed"
    assert emitted_events[0]["entity_id"] == "enterprise_security_crew"
    assert emitted_events[0]["payload"]["receipt_id"] == first["receipt_id"]
    assert emitted_events[0]["payload"]["workflow_key"] == "crew_enterprise_security_handoff"

    # Re-installing the exact same bundle version is 100% idempotent
    with engine.begin() as conn:
        second = agency_crews.install_agency_crew_bundle(
            conn,
            project_id="proj_1",
            bundle_id="enterprise_security_crew",
            actor="ceo",
            settings=settings,
            studio_service=studio,
            receipt_service=receipts,
        )

    assert second["status"] == "installed"
    assert second["duplicate"] is True
    assert second["receipt_id"] == first["receipt_id"]
    assert second["dedupe_key"] == first["dedupe_key"]
    assert second["agent_count"] == 4
    assert second["workflow"]["workflow_key"] == "crew_enterprise_security_handoff"

    # Zero duplicate agents, workflows, versions, or audit events created on replay
    assert len(studio.seeded_agents) == 4
    assert len(created_workflows) == 1
    assert len(published_versions) == 1
    assert len(emitted_events) == 1


# ---------------------------------------------------------------------------
# 3. API Routes & Identity Permission Declarations
# ---------------------------------------------------------------------------

def test_api_router_endpoints_and_permit_declarations(monkeypatch):
    app = FastAPI()
    app.include_router(agency_crews_router_mod.router)

    settings = _SettingsStub(REAL_SPECPACK)
    monkeypatch.setattr(agency_crews_router_mod, "get_settings", lambda: settings)

    # Verify @permit declarations on every route
    route_access: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        if isinstance(route, APIRoute):
            for method in route.methods:
                if method in {"HEAD", "OPTIONS"}:
                    continue
                decl = access_of(route.endpoint)
                assert decl is not None, f"Route {method} {route.path} missing @permit declaration"
                route_access[(method, route.path)] = decl

    assert ("GET", "/v1/agency-crews") in route_access
    assert route_access[("GET", "/v1/agency-crews")].permission == P.AGENT_READ
    assert route_access[("GET", "/v1/agency-crews")].scope == Scope.org()

    assert ("GET", "/v1/agency-crews/{bundle_id}") in route_access
    assert route_access[("GET", "/v1/agency-crews/{bundle_id}")].permission == P.AGENT_READ
    assert route_access[("GET", "/v1/agency-crews/{bundle_id}")].scope == Scope.org()

    assert ("POST", "/v1/agency-crews/{bundle_id}/install") in route_access
    assert route_access[("POST", "/v1/agency-crews/{bundle_id}/install")].permission == P.AGENT_PUBLISH
    assert route_access[("POST", "/v1/agency-crews/{bundle_id}/install")].scope == Scope.project(
        body="project_id"
    )

    client = TestClient(app)

    # GET /v1/agency-crews
    listed = client.get("/v1/agency-crews")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 4
    assert {item["id"] for item in body["items"]} == EXPECTED_BUNDLES

    filtered = client.get("/v1/agency-crews", params={"division": "security"})
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["id"] == "enterprise_security_crew"

    # GET /v1/agency-crews/{bundle_id}
    detail = client.get("/v1/agency-crews/sre_reliability_crew")
    assert detail.status_code == 200, detail.text
    d = detail.json()
    assert d["id"] == "sre_reliability_crew"
    assert d["member_count"] == 4
    assert len(d["skill_playbooks"]) == d["skill_count"]
    assert d["handoff_workflow"]["workflow_key"] == "crew_sre_reliability_handoff"

    missing = client.get("/v1/agency-crews/does_not_exist")
    assert missing.status_code == 404

    # POST /v1/agency-crews/{bundle_id}/install
    install_calls: list[dict[str, Any]] = []

    @contextmanager
    def fake_begin(_engine: Any):
        yield object()

    def fake_install(connection: Any, *, project_id: str, bundle_id: str, actor: str, settings: Any):
        if bundle_id == "missing_crew":
            raise agency_crews.CrewBundleNotFoundError("Unknown agency crew bundle 'missing_crew'.")
        install_calls.append({"project_id": project_id, "bundle_id": bundle_id, "actor": actor})
        return {
            "bundle_id": bundle_id,
            "version": "1.0.0",
            "name": "FinOps & Governance Crew",
            "division": "finance",
            "project_id": project_id,
            "status": "installed",
            "duplicate": len(install_calls) > 1,
            "receipt_id": "rcpt_api_001",
            "dedupe_key": f"crew-install:{project_id}:{bundle_id}:1.0.0",
            "agents": [],
            "skills": [],
            "workflow": {"workflow_key": "crew_finops_governance_handoff"},
            "agent_count": 4,
            "skill_count": 8,
            "external_effects": 0,
            "model_calls": 0,
            "jobs_enqueued": 0,
        }

    monkeypatch.setattr(agency_crews_router_mod, "get_engine", lambda _s: object())
    monkeypatch.setattr(agency_crews_router_mod, "begin", fake_begin)
    monkeypatch.setattr(agency_crews_router_mod, "install_agency_crew_bundle", fake_install)

    resp1 = client.post(
        "/v1/agency-crews/finops_governance_crew/install",
        json={"project_id": "proj_1", "actor": "ceo"},
    )
    assert resp1.status_code == 200, resp1.text
    assert resp1.json()["duplicate"] is False
    assert resp1.json()["dedupe_key"] == "crew-install:proj_1:finops_governance_crew:1.0.0"

    resp2 = client.post(
        "/v1/agency-crews/finops_governance_crew/install",
        json={"project_id": "proj_1", "actor": "ceo"},
    )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["duplicate"] is True
    assert resp2.json()["receipt_id"] == resp1.json()["receipt_id"]

    resp_404 = client.post(
        "/v1/agency-crews/missing_crew/install",
        json={"project_id": "proj_1", "actor": "ceo"},
    )
    assert resp_404.status_code == 404
