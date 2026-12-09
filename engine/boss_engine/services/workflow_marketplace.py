"""THE WORKFLOW MARKETPLACE: packs of workflows a project installs into its OWN workflows.

    "I want DQ, Helpdesk workflow (SRE workflow) into the marketplace, we dont have to ship by
     default we should have Install button once installed it will be showing in their custom /
     local workflows and not in Standard ones. When people build the workflow, they can publish
     to the Marketplace and they can be installed into the app using Install button."

A PACK is a versioned set of workflows. Two kinds:

  * BOSS's own (`SHIPPED_PACKS`): Banking Data Quality and SRE / Helpdesk. Their workflows are
    catalogue entries (workflow_catalogue.CATALOGUE) that the catalogue seed no longer installs
    by itself; the version is declared here.
  * An org's own: any workflow under "Yours" published from a project, visible to every project
    in the same org (`workflow_packs` + `workflow_pack_versions`). Republishing bumps the version.

INSTALL copies a pack's workflows into the project as its own (is_catalogue false), each carrying
where it came from: `marketplace_pack_id`, `marketplace_version`. The copy keeps the shipped spec
as its BASELINE in the same columns a standard uses (workflow_standards), so:

  * an UNMODIFIED copy takes a newer pack version by itself (at boot for BOSS's packs, on
    republish for an org's);
  * a MODIFIED copy is never overwritten: the newer version waits beside it and is offered
    ("Review update"): take it with my changes (when the three-way apply is clean), take it
    only, or not now;
  * runs never move: a run reads the version it started on.

UNINSTALL removes the pack's workflows (retired when they have runs, so history stays readable)
and is refused while any of them has a run going.

THE LIBRARY (design PR #287) is this list as the console shows it: one list, each item labelled
BOSS or Your team, with tags and search. "Add to project" is Install into any project of the org;
"Edit a copy" is Install then open the copy in the editor; "Share to Library" is Publish, which
runs the same publish-time checks a Save runs (`workflows.spec_problems`) and needs the org-level
`workflow:share` permission at the API.

A TEMPLATE is a pack workflow derived from a standard under its own key ("API gateway
onboarding" from "Onboard a config file"): the standard keeps being seeded everywhere as it was,
and the template installs as an editable copy that follows the standard's steps while it is
unmodified (`PackTemplate`).

A pack workflow whose prerequisites are missing (a connector the DQ pipeline calls) is installed
WAITING: the definition is there, with `marketplace_waiting` saying why, and it is published the
moment the project gains what it lacks (`publish_waiting`, called wherever a project gains it).
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import workflows
from .core import emit_event, make_id

BOSS_PUBLISHER = "BOSS"


@dataclass(frozen=True)
class PackTemplate:
    """A pack workflow made from a standard catalogue entry under a key of its own, so the
    standard stays seeded as it is and the template installs as the project's editable copy.
    Its steps ARE the standard's (one construction: a change to the standard reaches an
    unmodified copy at the next sync, and is offered to a modified one)."""
    key: str
    name: str
    description: str
    source_key: str


@dataclass(frozen=True)
class ShippedPack:
    pack_id: str
    name: str
    summary: str
    version: str
    workflow_keys: tuple[str, ...]
    #: The ontology pack its step contracts read kinds from; installing the pack adds it.
    ontology_pack: Optional[str] = None
    #: Library filter words, lower case.
    tags: tuple[str, ...] = ()
    #: Workflows made from a standard under their own key (see PackTemplate).
    templates: tuple[PackTemplate, ...] = ()
    #: More ontology packs it adds (Rulebook extraction reads regulatory AND DQ kinds).
    ontology_packs: tuple[str, ...] = ()
    #: GATED STANDARDS this pack stands for (Regulatory, AML, Rulebook): catalogue entries that
    #: install only where the project has what they read (workflow_catalogue._unmet). They stay
    #: standards — the Knowledge Graph's sample loads and "Add regulation" keep installing them
    #: as before — and the Library shows them as a pack with what each needs, instead of
    #: nothing at all (sample wireframes G2). Adding the pack gives the project what it can
    #: (the ontology packs, a sample) and seeds them.
    standard_keys: tuple[str, ...] = ()
    #: Knowledge Graph samples that give the pack what it needs, in the order they load
    #: (`SAMPLES`). The locked card's one action: load them, then add the pack.
    samples: tuple[str, ...] = ()
    #: A specpack pack directory (packages/specpack/packs/<dir>/pack.yaml) whose rulebook,
    #: schema, validator and autofixer the pack carries (API partner onboarding's 20 rules).
    specpack: Optional[str] = None
    #: A pack shipped as data (workflow_pack_manifests): the everyday workflows.
    manifest: Optional[str] = None
    #: The card's icon (a Phosphor name the console maps).
    icon: str = "package"
    #: Words that make it a fit for a project (its name, its repositories): best match first.
    fit_words: tuple[str, ...] = ()

    @property
    def all_ontology_packs(self) -> tuple[str, ...]:
        first = (self.ontology_pack,) if self.ontology_pack else ()
        return first + tuple(p for p in self.ontology_packs if p != self.ontology_pack)


#: BOSS's own packs. Bump `version` when a pack's workflows change in a way a person should see.
#: EVERY PACK BOSS SHIPS IS HERE, and the Library lists every one (test: a fresh install lists
#: and installs each on an empty project — tests/test_every_shipped_pack_installs.py).
SHIPPED_PACKS: dict[str, ShippedPack] = {
    # API PARTNER ONBOARDING (BOSSAPP-1296): "Onboard a config file" as the team's editable
    # template. The standard stays seeded in every project; this is the copy a team changes.
    # It carries the Northgate onboarding rules (specpack pack directory: 20 rules, the tenant
    # schema, the validator and autofixer of services/api_gateway_onboarding.py).
    "api-gateway-onboarding": ShippedPack(
        pack_id="api-gateway-onboarding", name="API partner onboarding",
        summary="A partner's gateway config: check, fix, review, merge, staging, contract tests.",
        version="1.0", workflow_keys=(),
        tags=("gateway", "onboarding", "config"), icon="plugs-connected",
        specpack="api_gateway_onboarding",
        fit_words=("gateway", "api", "partner", "tenant", "northgate", "config"),
        templates=(PackTemplate(
            key="api_gateway_onboarding", name="API gateway onboarding",
            description="A partner's gateway config arrives. BOSS checks it with the "
                        "repository's own checkers, fixes what it may, leaves you what it may "
                        "not, and ships it to staging once merged. Your team's editable copy "
                        "of Onboard a config file.",
            source_key="onboard_config_file"),)),
    "sre-helpdesk": ShippedPack(
        pack_id="sre-helpdesk", name="SRE / Helpdesk",
        summary="Answer an app's alert: investigate, fix, ship, prove recovery.",
        version="1.0",
        # Incident Response carries its investigation step (investigate_incident) with it.
        workflow_keys=("incident_response",),
        tags=("incidents", "sre"), icon="heartbeat",
        fit_words=("app", "service", "api", "web", "helpdesk", "sre")),
    "banking-dq": ShippedPack(
        pack_id="banking-dq", name="Banking Data Quality",
        summary="Find the root cause of a data quality exception, fix it, escalate what stays open.",
        version="1.0",
        workflow_keys=("dq_incident_rca", "dq_incident_escalation", "dq_monitor_intake"),
        ontology_pack="banking-dq", tags=("data quality", "banking"), icon="database",
        samples=("dq",), fit_words=("bank", "banking", "data", "dq", "quality")),
    "banking-aml": ShippedPack(
        pack_id="banking-aml", name="AML alert investigation",
        summary="Investigate an alert across KYC, transactions and cases; draft the disposition.",
        version="1.0", workflow_keys=(), standard_keys=("aml_alert_investigation",),
        ontology_pack="banking-aml", tags=("banking", "aml"), icon="detective",
        samples=("aml",), fit_words=("bank", "banking", "aml", "kyc", "fraud")),
    "banking-regulatory": ShippedPack(
        pack_id="banking-regulatory", name="Regulatory compliance",
        summary="Trace a regulation to the rules, code and data it touches.",
        version="1.0", workflow_keys=(), standard_keys=("banking_regulatory_compliance",),
        ontology_pack="banking-regulatory", tags=("banking", "regulatory"), icon="scales",
        fit_words=("bank", "banking", "regulation", "regulatory", "compliance")),
    "rulebook-extraction": ShippedPack(
        pack_id="rulebook-extraction", name="Rulebook extraction",
        summary="Turn a rulebook into checkable data-quality rules and their thresholds.",
        version="1.0", workflow_keys=(), standard_keys=("rulebook_extraction",),
        ontology_packs=("banking-regulatory", "banking-dq"), tags=("banking", "data quality"),
        icon="file-text", fit_words=("bank", "banking", "rulebook", "rules", "dq")),
    # THE FIFTEEN EXAMPLES, AS ONE PACK (wireframes G4/A5): generated from examples/ by
    # scripts/examples_to_pack.py into packages/specpack/packs/everyday_team_workflows/.
    "everyday-team-workflows": ShippedPack(
        pack_id="everyday-team-workflows", name="Everyday team workflows",
        summary="Release notes, triage, newsletter and 12 more, built from skills BOSS ships.",
        version="1.0", workflow_keys=(), manifest="everyday_team_workflows",
        tags=("everyday",), icon="list-checks"),
}

#: workflow_key -> the BOSS pack it ships in. The catalogue seed skips these keys.
PACK_OF_KEY: dict[str, str] = {key: pack.pack_id for pack in SHIPPED_PACKS.values()
                               for key in pack.workflow_keys}
#: template key -> the BOSS pack it ships in (a template is not a catalogue entry: nothing seeds
#: it, and its standard is seeded as before).
TEMPLATE_OF_KEY: dict[str, str] = {t.key: pack.pack_id for pack in SHIPPED_PACKS.values()
                                   for t in pack.templates}


def pack_of_key(workflow_key: Any) -> Optional[str]:
    """The BOSS pack a workflow key ships in (a catalogue entry or a template), or None."""
    key = str(workflow_key or "")
    return PACK_OF_KEY.get(key) or TEMPLATE_OF_KEY.get(key)

_VERSION = re.compile(r"^\d{1,4}(\.\d{1,4}){0,2}$")
#: A run that has not ended (anything but these) keeps its workflow from being uninstalled.
_ENDED = ("completed", "failed", "deadlettered", "cancelled", "compensated")


class MarketplaceError(workflows.WorkflowConflictError):
    """An act the marketplace refuses, in words (409)."""


class MarketplaceNotFound(workflows.WorkflowNotFoundError):
    """No such pack here, or it is not installed (404)."""


# ── versions ─────────────────────────────────────────────────────────────────────────────────

def version_key(version: Any) -> tuple[int, ...]:
    """Comparable: 1.0 == 1.0.0 < 1.0.1 < 1.1 < 1.10."""
    parts = [int(p) for p in re.findall(r"\d+", str(version or ""))][:3]
    return tuple(parts + [0] * (3 - len(parts)))


def next_version(version: Optional[str]) -> str:
    """1.0 -> 1.1; 0.3 -> 0.4; none -> 1.0."""
    if not version:
        return "1.0"
    parts = list(version_key(version)) + [0]
    return f"{parts[0]}.{parts[1] + 1}"


# ── reading ──────────────────────────────────────────────────────────────────────────────────

def _json(raw: Any, default: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw if raw is not None else default


_TAG = re.compile(r"[^a-z0-9 \-]+")


def _tags(raw: Any) -> list[str]:
    """Library filter words: lower case, letters, digits, spaces and dashes, at most 6 of 24."""
    out: list[str] = []
    for tag in _json(raw, []) if not isinstance(raw, (list, tuple)) else raw:
        word = _TAG.sub("", str(tag or "").strip().lower())[:24].strip()
        if word and word not in out:
            out.append(word)
    return out[:6]


def _org_of(connection: Connection, project_id: str) -> str:
    org = connection.execute(
        text("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
             "WHERE p.id = :p"), {"p": project_id}).scalar()
    if not org:
        raise MarketplaceNotFound(f"project '{project_id}' was not found.")
    return str(org)


def _present_roles(connection: Connection, project_id: str) -> frozenset[str]:
    return frozenset(str(k) for k in connection.execute(
        text("SELECT role_key FROM roles WHERE project_id = :p"), {"p": project_id}).scalars())


def _entries(pack: ShippedPack) -> list[dict[str, Any]]:
    """The pack's workflows as catalogue entries: its own, then its templates (each the
    standard's entry under the template's key, name and description; `brief_key` keeps the
    standard's start form)."""
    from .workflow_catalogue import CATALOGUE

    by_key = {e["key"]: e for e in CATALOGUE}
    out = [by_key[k] for k in pack.workflow_keys if k in by_key]
    for t in pack.templates:
        source = by_key.get(t.source_key)
        if source is None:
            continue
        out.append({**copy.deepcopy(source), "key": t.key, "name": t.name,
                    "description": t.description, "brief_key": t.source_key,
                    "template_of": t.source_key})
    return out


def _staff(spec: dict[str, Any], present: frozenset[str]) -> dict[str, Any]:
    """Every agent a step names that this project HAS; the rest left to Auto."""
    from .workflow_catalogue import _staffed_for

    staffed = _staffed_for({"steps": [dict(s) for s in spec.get("steps") or []
                                      if isinstance(s, dict)]}, present)
    return {**spec, "steps": staffed["steps"]}


def _org_pack(connection: Connection, org_id: str, pack_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(
        text("SELECT * FROM workflow_packs WHERE id = :id AND org_id = :o"),
        {"id": pack_id, "o": org_id}).mappings().first()
    return dict(row) if row else None


def _latest_version(connection: Connection, pack_id: str, version: str) -> list[dict[str, Any]]:
    raw = connection.execute(
        text("SELECT workflows FROM workflow_pack_versions WHERE pack_id = :p AND version = :v"),
        {"p": pack_id, "v": version}).scalar()
    items = _json(raw, [])
    return [w for w in items if isinstance(w, dict) and w.get("workflow_key")]


def _shipped_workflows(connection: Connection, project_id: str, shipped: ShippedPack,
                       present: frozenset[str], *, mode: str = "show", actor: str = "boss",
                       only_key: Optional[str] = None,
                       may_enable: bool = True) -> list[dict[str, Any]]:
    """A BOSS pack's workflows, each {key, name, description, spec, entry?, item?, standard}:
    its catalogue entries and templates (pack copies), the gated standards it stands for
    (`standard`), and a data pack's workflows (`item`).

    For a data pack, `mode` says what its spec is: "show" (titled for the Library, nothing
    written), "resolve" (the project's step keys, READ ONLY: the boot sync, publish_waiting,
    Review update — a workflow whose steps are gone here is left out, nothing is recreated or
    re-enabled), or "prepare" (ONLY a person's Add: workflow_pack_manifests.prepare, with
    skills enabled and granted only when `may_enable`). `only_key`: just that workflow."""
    from .workflow_catalogue import CATALOGUE, entry_spec, _staffed_for

    out: list[dict[str, Any]] = []
    for e in _entries(shipped):
        out.append({"key": e["key"], "name": e["name"], "description": e["description"],
                    "spec": entry_spec(_staffed_for(e, present)), "entry": e,
                    "standard": False})
    by_key = {e["key"]: e for e in CATALOGUE}
    for key in shipped.standard_keys:
        e = by_key.get(key)
        if e is not None:
            out.append({"key": e["key"], "name": e["name"], "description": e["description"],
                        "spec": entry_spec(_staffed_for(e, present)), "entry": e,
                        "standard": True})
    if shipped.manifest:
        from . import workflow_pack_manifests as manifests

        wanted = {only_key, re.sub(r"_\d+$", "", only_key)} if only_key else None
        for item in manifests.items(shipped.manifest, wanted):
            owner: list[str] = []
            notes: list[str] = []
            if mode == "prepare":
                spec, notes, owner = manifests.prepare(connection, project_id, item, actor,
                                                       may_enable=may_enable)
                spec = _staff(spec, _present_roles(connection, project_id))
            elif mode == "resolve":
                keys = manifests.step_keys(connection, project_id, item)
                if keys is None:
                    continue
                spec = _staff(manifests.resolve(item, keys), present)
            else:
                spec = manifests.display_spec(item)
            out.append({"key": item["key"], "name": item["name"],
                        "description": item.get("description") or "", "spec": spec,
                        "entry": None, "item": item, "notes": notes, "owner": owner,
                        "standard": False})
    return out


def _pack_contents(connection: Connection, project_id: str, pack_id: str,
                   *, for_install: bool = True, mode: str = "show", actor: str = "boss",
                   only_key: Optional[str] = None, may_enable: bool = True) -> dict[str, Any]:
    """{id, source, name, summary, publisher, version, org pack row?, workflows: [{key, name,
    description, spec}]} — the specs staffed for THIS project."""
    present = _present_roles(connection, project_id)
    shipped = SHIPPED_PACKS.get(pack_id)
    if shipped:
        return {
            "id": shipped.pack_id, "source": "boss", "name": shipped.name,
            "summary": shipped.summary, "publisher": BOSS_PUBLISHER, "version": shipped.version,
            "tags": list(shipped.tags), "shipped": shipped, "row": None,
            "workflows": _shipped_workflows(connection, project_id, shipped, present,
                                            mode=mode, actor=actor, only_key=only_key,
                                            may_enable=may_enable),
        }
    row = _org_pack(connection, _org_of(connection, project_id), pack_id)
    if row is None or (for_install and row["status"] != "published"):
        raise MarketplaceNotFound(f"There is no pack '{pack_id}' in this org's Marketplace.")
    return {
        "id": row["id"], "source": "org", "name": row["name"], "summary": row.get("summary") or "",
        "publisher": row["publisher"], "version": row["version"],
        "tags": _tags(row.get("tags")), "shipped": None, "row": row,
        "workflows": [{"key": w["workflow_key"], "name": w.get("name") or w["workflow_key"],
                       "description": w.get("description") or "",
                       "spec": _staff(_json(w.get("spec"), {}), present), "entry": None,
                       "standard": False}
                      for w in _latest_version(connection, row["id"], row["version"])],
    }


def _installed_rows(connection: Connection, project_id: str,
                    pack_id: Optional[str] = None) -> list[dict[str, Any]]:
    rows = connection.execute(
        text("SELECT * FROM workflow_definitions WHERE project_id = :p "
             "AND marketplace_pack_id IS NOT NULL AND status <> 'retired' "
             "AND (CAST(:pk AS TEXT) IS NULL OR marketplace_pack_id = :pk) "
             "ORDER BY workflow_key"),
        {"p": project_id, "pk": pack_id}).mappings().all()
    return [dict(r) for r in rows]


def update_waiting(definition: dict[str, Any]) -> bool:
    """A newer pack version is waiting beside a MODIFIED copy (the operator's call)."""
    waiting = definition.get("standard_available_version_id")
    return bool(waiting and waiting != definition.get("standard_dismissed_version_id")
                and waiting != definition.get("standard_version_id"))


def _modified(connection: Connection, definition: dict[str, Any]) -> bool:
    baseline = definition.get("standard_content_hash")
    if not baseline or not definition.get("active_version_id"):
        return False
    active = connection.execute(
        text("SELECT content_hash FROM workflow_versions WHERE id = :v"),
        {"v": definition["active_version_id"]}).scalar()
    return bool(active and active != baseline)


def _pack_name(connection: Connection, pack_id: str) -> str:
    shipped = SHIPPED_PACKS.get(pack_id)
    if shipped:
        return shipped.name
    name = connection.execute(text("SELECT name FROM workflow_packs WHERE id = :p"),
                              {"p": pack_id}).scalar()
    return str(name or pack_id)


def _current_version(connection: Connection, pack_id: str) -> Optional[str]:
    shipped = SHIPPED_PACKS.get(pack_id)
    if shipped:
        return shipped.version
    version = connection.execute(text("SELECT version FROM workflow_packs WHERE id = :p"),
                                 {"p": pack_id}).scalar()
    return str(version) if version else None


def install_state(connection: Connection, definition: dict[str, Any],
                  *, detail: bool = False) -> Optional[dict[str, Any]]:
    """Where an installed copy came from, for the Library card and the editor, or None.

    {pack_id, pack_name, source, version, modified, update: None | {version, changes?,
    applies_cleanly?, conflicts?}, waiting}. `detail` adds the update's diff and whether it
    applies cleanly over the operator's changes (the editor; the list keeps it cheap)."""
    pack_id = definition.get("marketplace_pack_id")
    if not pack_id:
        return None
    out: dict[str, Any] = {
        "pack_id": pack_id,
        "pack_name": _pack_name(connection, str(pack_id)),
        "source": "boss" if pack_id in SHIPPED_PACKS else "org",
        "version": definition.get("marketplace_version"),
        "modified": _modified(connection, definition),
        "update": None,
        "waiting": definition.get("marketplace_waiting") or None,
    }
    if update_waiting(definition):
        update: dict[str, Any] = {"version": _current_version(connection, str(pack_id))}
        if detail:
            from .workflow_standards import baseline_state

            offered = (baseline_state(connection, definition) or {}).get("new_standard") or {}
            update.update({"changes": offered.get("changes") or [],
                           "applies_cleanly": bool(offered.get("applies_cleanly")),
                           "conflicts": offered.get("conflicts") or []})
        out["update"] = update
    return out


#: KNOWLEDGE GRAPH SAMPLES a pack can load to have what it needs (sample wireframes D, A4):
#: key -> (label, what it brings). The loaders are the KG › Documents ones, same code.
SAMPLES: dict[str, tuple[str, str]] = {
    "aml": ("AML sample", "Alerts, accounts and customers, the Banking AML knowledge and three "
                          "stand-in connectors (case management, KYC, transactions)."),
    "dq": ("Data quality sample", "A bank's data platform in the Knowledge Graph, the Banking "
                                  "DQ knowledge and stand-in DQ Monitor, Profile Service and "
                                  "Service Desk connectors."),
}


#: WHAT A PACK RUNS ON THAT IS THE TEAM'S OWN DOCUMENT, not something Add can supply:
#: key -> (label, detail, the card's action, the place on Knowledge Graph › Documents that action
#: lands on: the console scrolls to it and marks it, `kg_focus`, UI re-walk N-2). Met once the
#: project's Knowledge Graph holds a confirmed document; until then the card is LOCKED like any
#: unmet need (UI walk L-2: a "ready" card whose own needs said "not set up" offered a plain
#: Add), and its one action opens Knowledge Graph › Documents, where the sample rulebook loads.
KNOWLEDGE_NEEDS: dict[str, tuple[tuple[str, str, str, str, str], ...]] = {
    "banking-regulatory": (("knowledge:regulation", "A regulation in Knowledge Graph",
                            "Add a regulation in Knowledge Graph › Documents; a run traces it.",
                            "Add a regulation", "add-regulation"),),
    "rulebook-extraction": (("knowledge:rulebook", "A rulebook in Knowledge Graph",
                             "Load the sample rulebook, or upload yours, in Knowledge Graph › "
                             "Documents; a run reads it.",
                             "Load sample", "dq-rulebook"),),
}


def _has_document(connection: Connection, project_id: str) -> bool:
    """The project's Knowledge Graph holds a confirmed document (a regulation, a rulebook)."""
    try:
        with connection.begin_nested():
            return connection.execute(
                text("SELECT 1 FROM kg_nodes WHERE project_id = :p AND kind = 'document' "
                     "AND valid_to IS NULL LIMIT 1"), {"p": project_id}).first() is not None
    except Exception:  # noqa: BLE001 — an install without the graph has no document
        return False


def load_pack_sample(connection: Connection, project_id: str, sample_key: str,
                     actor: str) -> dict[str, Any]:
    """FLOW 2 CALLS THIS. Load one Knowledge Graph sample a locked pack needs (`SAMPLES`), as
    Knowledge Graph › Documents does: the data, its ontology pack, its stand-in connectors.
    Idempotent per the loader (loading again replaces the earlier sample). Returns the loader's
    summary under {sample, label, result}."""
    if sample_key == "aml":
        from .knowledge import aml_sample

        result = aml_sample.load_sample(connection, project_id=project_id, actor=actor)
    elif sample_key == "dq":
        from .knowledge import dq_platform

        result = dq_platform.load_platform(connection, project_id=project_id, actor=actor)
    else:
        raise workflows.WorkflowValidationError(
            f"There is no sample '{sample_key}'. Known: {', '.join(SAMPLES)}.")
    return {"sample": sample_key, "label": SAMPLES[sample_key][0],
            "result": result if isinstance(result, dict) else {}}


def _needs(connection: Connection, project_id: str, contents: dict[str, Any]) -> list[dict]:
    """What the pack needs from this project, each said once: {key, label, ok, note?, detail?,
    fix?}. Knowledge kinds are always ok (adding the pack adds them: note 'added'); a missing
    connector is not, and its fix is the pack's sample when it has one."""
    from .mcp_registry import find_mcp_server

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    shipped: Optional[ShippedPack] = contents.get("shipped")
    if shipped:
        from .knowledge.ontology_packs import has_pack

        for pack in shipped.all_ontology_packs:
            have = has_pack(connection, project_id=project_id, pack_id=pack)
            out.append({"key": f"ontology:{pack}", "label": "Knowledge kinds",
                        "ok": True, "note": None if have else "added",
                        "detail": f"The {pack} ontology pack: the kinds its steps read and "
                                  "write." + ("" if have else " Adding the pack adds it.")})
    knowledge = KNOWLEDGE_NEEDS.get(shipped.pack_id if shipped else "", ())
    have_document = _has_document(connection, project_id) if knowledge else False
    for key, label, detail, action, focus in knowledge:
        out.append({"key": key, "label": label, "ok": have_document,
                    "note": None if have_document else "not in Knowledge Graph", "detail": detail,
                    "fix": None if have_document else {
                        "kind": "knowledge", "area": "knowledge", "tab": "documents",
                        "label": action, "focus": focus}})
    sample = list(shipped.samples) if shipped else []
    for wf in contents["workflows"]:
        entry = wf.get("entry") or {}
        for name in (entry.get("requires") or {}).get("mcp") or ():
            if name in seen:
                continue
            seen.add(name)
            ok = find_mcp_server(connection, project_id, name) is not None
            out.append({"key": f"mcp:{name}", "label": f"Connector {name}", "ok": ok,
                        "note": None if ok else "not set up",
                        "detail": f"The {name} connector its steps call.",
                        "fix": None if ok else (
                            {"kind": "sample", "keys": sample} if sample
                            else {"kind": "connector", "name": name})})
    return out


def _role_name(connection: Connection, project_id: str, key: str,
               names: dict[str, str]) -> str:
    name = names.get(key)
    if not name:
        try:
            from ..config import get_settings
            from .specpack import SpecPackService

            spec = SpecPackService(get_settings()).load_role_spec(key)
            name = str((spec or {}).get("display_name") or (spec or {}).get("name") or "")
        except Exception:  # noqa: BLE001 — a name is words; never why a list fails
            name = ""
    return name or key.replace("_", " ").title()


def _pack_roles(contents: dict[str, Any]) -> list[str]:
    from .workflow_catalogue import roles_needed

    keys: list[str] = []
    for wf in contents["workflows"]:
        if wf.get("entry"):
            found = roles_needed(wf["entry"])
        elif wf.get("item"):
            from . import workflow_pack_manifests as manifests

            found = manifests.roles(wf["item"])
        else:
            found = [str(s.get("captain")) for s in (wf.get("spec") or {}).get("steps") or []
                     if isinstance(s, dict) and s.get("captain")]
        keys += [r for r in found if r not in keys]
    return keys


def _agents(connection: Connection, project_id: str, contents: dict[str, Any]) -> list[dict]:
    """The agents the pack's steps are the judgement of: {key, name, present}."""
    present = _present_roles(connection, project_id)
    keys = _pack_roles(contents)
    names = {str(r["role_key"]): str(r["display_name"] or r["role_key"]) for r in connection.execute(
        text("SELECT role_key, display_name FROM roles WHERE project_id = :p "
             "AND role_key = ANY(:k)"),
        {"p": project_id, "k": keys or [""]}).mappings()}
    return [{"key": key, "name": _role_name(connection, project_id, key, names),
             "present": key in present} for key in keys]


def _role_skills(role_key: str) -> list[str]:
    """The skills a shipped role spec says the agent may use (`allowed_skills`, wherever the
    spec nests it), or [] when the role ships no spec."""
    try:
        from ..config import get_settings
        from .specpack import SpecPackService

        spec = SpecPackService(get_settings()).load_role_spec(role_key)
    except Exception:  # noqa: BLE001
        return []
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "allowed_skills" and isinstance(v, list):
                    found.extend(str(x) for x in v if isinstance(x, str) and x not in found)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(spec)
    return found


def _skills(connection: Connection, project_id: str, contents: dict[str, Any],
            agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The skills the pack brings: a data pack's own, and those its NEW agents come with.
    {id, new}: new when the project has not enabled it."""
    from . import workflow_pack_manifests as manifests

    enabled = manifests.enabled_skills(connection, project_id)
    ids: list[str] = []
    for wf in contents["workflows"]:
        if wf.get("item"):
            ids += [s for s in manifests.skills(wf["item"]) if s not in ids]
    for agent in agents:
        if not agent["present"]:
            ids += [s for s in _role_skills(agent["key"]) if s not in ids]
    return [{"id": s, "new": s not in enabled} for s in ids]


def pack_rules(pack_id: str) -> Optional[dict[str, Any]]:
    """The rules a pack carries from its specpack directory: {pack, name, count, schema,
    rulebook, includes} (API partner onboarding: the 20 Northgate onboarding rules, the tenant
    schema, the validator and autofixer), or None. Read through the specpack loader, which reads
    pack directories (specpack.SpecPackService._pack_path)."""
    shipped = SHIPPED_PACKS.get(pack_id)
    if not shipped or not shipped.specpack:
        return None
    try:
        from ..config import get_settings
        from .specpack import SpecPackService
        from .yaml_files import load_mapping

        service = SpecPackService(get_settings())
        spec = service.load_pack_spec(shipped.specpack)
        base = service._pack_path(shipped.specpack).parent  # noqa: SLF001
        artifacts = spec.get("artifacts") or {}
        rulebook = load_mapping(base / str(artifacts.get("rulebook") or "rules/missing.yaml"))
        count = len([r for r in rulebook.get("rules") or [] if isinstance(r, dict)])
        schema = bool(artifacts.get("tenant_schema")) and (base / artifacts["tenant_schema"]).exists()
    except Exception:  # noqa: BLE001 — a pack without its rules is shown without them
        return None
    return {"pack": shipped.specpack, "name": str(spec.get("name") or shipped.specpack),
            "count": count, "schema": schema, "rulebook": str(rulebook.get("id") or ""),
            "includes": ["rules"] + (["schema"] if schema else []) + ["validator", "autofixer"]}


def _step_line(spec: dict[str, Any], limit: int = 5) -> list[str]:
    from .command_center import is_marker_step

    steps = [s for s in spec.get("steps") or [] if isinstance(s, dict) and not is_marker_step(s)]
    return [workflows._step_label(s, str(s.get("id") or "")) for s in steps[:limit]]


def _inputs(spec: dict[str, Any]) -> list[str]:
    """What Start asks for, by title (the Library's "Input"): the required fields, or the first
    three when none is required. Short on purpose: the full form is the workflow's own."""
    schema = spec.get("input_schema") or {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return []
    order = [k for k in schema.get("required") or [] if k in props] or list(props)[:3]
    return [str((props[k] or {}).get("title") or k).replace(" (optional)", "")
            for k in order][:6]


def list_packs(connection: Connection, project_id: str, *,
               visible_to: Optional[set[str]] = None) -> list[dict[str, Any]]:
    """Every pack this project can install: BOSS's, then this org's (newest first), each with
    whether it is installed here, at which version, and whether an update waits for a person.
    `visible_to`: the project ids the caller may see; `installed_in` names only those (the
    count, `used_count`, is the whole org's)."""
    installed: dict[str, list[dict[str, Any]]] = {}
    for row in _installed_rows(connection, project_id):
        installed.setdefault(str(row["marketplace_pack_id"]), []).append(row)
    org_id = _org_of(connection, project_id)
    pack_ids = list(SHIPPED_PACKS) + [str(r) for r in connection.execute(
        text("SELECT id FROM workflow_packs WHERE org_id = :o AND status = 'published' "
             "ORDER BY updated_at DESC, id"), {"o": org_id}).scalars()]
    # WHERE EACH PACK IS ALREADY, across the org (the Library's "Added" for the project a person
    # picks under Add to project, and how many projects use it).
    installed_in: dict[str, list[str]] = {}
    for pack_id, where in connection.execute(
            text("SELECT DISTINCT d.marketplace_pack_id, d.project_id FROM workflow_definitions d "
                 "JOIN projects p ON p.id = d.project_id JOIN workspaces w ON w.id = p.workspace_id "
                 "WHERE w.org_id = :o AND d.marketplace_pack_id IS NOT NULL "
                 "AND d.status <> 'retired' ORDER BY d.project_id"), {"o": org_id}).all():
        installed_in.setdefault(str(pack_id), []).append(str(where))
    out = []
    words = _project_words(connection, project_id)
    for pack_id in pack_ids:
        contents = _pack_contents(connection, project_id, pack_id)
        rows = installed.get(pack_id, [])
        shipped = contents.get("shipped")
        needs = _needs(connection, project_id, contents)
        state = pack_state(connection, project_id, contents, rows, needs)
        row = contents.get("row") or {}
        here = bool(row) and row.get("source_project_id") == project_id
        updates = [r for r in rows if update_waiting(r)]
        versions = sorted({str(r.get("marketplace_version") or "") for r in rows}, key=version_key)
        out.append({
            "id": contents["id"],
            "source": contents["source"],
            "name": contents["name"],
            "summary": contents["summary"],
            "publisher": contents["publisher"],
            "version": contents["version"],
            "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
            "workflows": [workflow_row(w) for w in contents["workflows"]],
            "tags": contents["tags"],
            # Every org project it is in, counted; the ids are narrowed by the API to the
            # projects the person may add to (`visible_to`).
            "used_count": len(installed_in.get(contents["id"], [])),
            "installed_in": [p for p in installed_in.get(contents["id"], [])
                             if visible_to is None or p in visible_to],
            "installed": bool(rows),
            "installed_version": versions[0] if versions else None,
            "update_available": contents["version"] if updates else None,
            "waiting": [r["marketplace_waiting"] for r in rows if r.get("marketplace_waiting")],
            "published_here": here,
            "needs": needs,
            "agents": _agents(connection, project_id, contents),
            # THE LIBRARY'S CARD (sample wireframes A1): its state here, how well it fits this
            # project, the samples that unlock it, the rules it carries, its icon.
            "state": state,
            "fit_score": _fit(shipped, words),
            "samples": [{"key": k, "label": SAMPLES[k][0], "detail": SAMPLES[k][1]}
                        for k in (shipped.samples if shipped else ()) if k in SAMPLES],
            "rules": pack_rules(contents["id"]),
            # THE SAMPLE PROJECT THIS PACK HAS (wireframe A5/C5): the card's "Set up the sample
            # project" and the confirm's "…instead" open it. Kept on the sample (Sample.pack).
            "sample_project": _sample_project(contents["id"]) if shipped else None,
            "icon": shipped.icon if shipped else "users-three",
            "kind": "standards" if shipped and shipped.standard_keys else "pack",
        })
        if shipped and shipped.standard_keys:
            # A STANDARDS PACK IS ADDED WHEN ITS STANDARDS ARE HERE (they are not pack copies).
            out[-1]["installed"] = state == "added"
            out[-1]["installed_version"] = contents["version"] if state == "added" else None
    return out



def _sample_project(pack_id: str) -> Optional[str]:
    from .sample_projects import sample_for_pack

    return sample_for_pack(pack_id)


def workflow_row(w: dict[str, Any]) -> dict[str, Any]:
    """One pack workflow as the Library card lists it (GET …?view=marketplace)."""
    from .workflow_catalogue import brief_key_of

    return {"key": w["key"], "name": w["name"], "description": w["description"],
            "standard": bool(w.get("standard")),
            # THE EXAMPLE BRIEF ITS TRY EXAMPLE STARTS WITH: a template's is its standard's, a
            # catalogue entry's or gated standard's its own, a data pack's none. Read off the
            # catalogue entry: the workflow row itself never carries the key (UI re-walk L-6).
            "brief_key": brief_key_of(w.get("entry")),
            "steps": _step_line(w["spec"]),
            "step_count": len(_step_line(w["spec"], limit=1000)),
            "inputs": _inputs(w["spec"]),
            "objective": str(w["spec"].get("objective") or "")[:1200]}

def _fit(shipped: Optional[ShippedPack], words: set[str]) -> int:
    """How many of the pack's fit words this project's name and repositories say (0 = none)."""
    if not shipped:
        return 0
    return sum(1 for w in shipped.fit_words if w in words)


def _project_words(connection: Connection, project_id: str) -> set[str]:
    """The words a project is known by: its id, its name, its repositories' names."""
    found = [project_id]
    row = connection.execute(text("SELECT name FROM projects WHERE id = :p"),
                             {"p": project_id}).scalar()
    found.append(str(row or ""))
    try:
        with connection.begin_nested():
            found += [str(r) for r in connection.execute(
                text("SELECT concat_ws(' ', to_jsonb(r)->>'name', to_jsonb(r)->>'full_name', "
                     "to_jsonb(r)->>'repo_full_name') FROM project_repositories r "
                     "WHERE r.project_id = :p LIMIT 20"), {"p": project_id}).scalars()]
    except Exception:  # noqa: BLE001 — an install without the table: the name decides
        pass
    return {w for w in re.split(r"[^a-z0-9]+", " ".join(found).lower()) if w}


def standards_here(connection: Connection, project_id: str,
                   keys: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """The live definitions of these catalogue keys in the project, by key."""
    if not keys:
        return {}
    rows = connection.execute(
        text("SELECT * FROM workflow_definitions WHERE project_id = :p AND workflow_key = ANY(:k) "
             "AND status <> 'retired'"), {"p": project_id, "k": list(keys)}).mappings().all()
    return {str(r["workflow_key"]): dict(r) for r in rows}


def pack_state(connection: Connection, project_id: str, contents: dict[str, Any],
               rows: list[dict[str, Any]], needs: list[dict[str, Any]]) -> str:
    """ready | needs | waiting | added | update — the card's state here (wireframes A1).

    needs: a connector is missing and the pack has a sample that brings it, or a document it
    runs on is not in the Knowledge Graph yet (the locked card).
    waiting: added, and something it calls is still missing (published once it exists)."""
    shipped: Optional[ShippedPack] = contents.get("shipped")
    missing = [n for n in needs if not n.get("ok") and not n.get("optional")]
    if shipped and shipped.standard_keys:
        have = standards_here(connection, project_id, shipped.standard_keys)
        if set(shipped.standard_keys) <= set(have):
            return "added"
        if not missing:
            return "ready"
        if any(str(n.get("key", "")).startswith("knowledge:") for n in missing):
            return "needs"
        from .knowledge.ontology_packs import has_pack

        given = all(has_pack(connection, project_id=project_id, pack_id=p)
                    for p in shipped.all_ontology_packs)
        return "waiting" if given else "needs"
    if rows:
        if any(r.get("marketplace_waiting") for r in rows):
            return "waiting"
        if any(update_waiting(r) for r in rows):
            return "update"
        return "added"
    return "needs" if missing and shipped and shipped.samples else "ready"


# ── installing ───────────────────────────────────────────────────────────────────────────────

def _offer(connection: Connection, project_id: str, definition_id: str, spec: dict[str, Any],
           actor: str) -> dict[str, Any]:
    """Publish a newer pack version beside the copy WITHOUT making it run: offered ("Review
    update"), whether or not the copy was changed here. For an org pack republished from another
    project: that project's publisher does not decide what runs here."""
    definition = connection.execute(
        text("SELECT * FROM workflow_definitions WHERE id = :id FOR UPDATE"),
        {"id": definition_id}).mappings().one()
    version = workflows.publish_version(connection, project_id=project_id,
                                        definition_id=definition_id, spec=spec, actor=actor,
                                        activate=False)
    if version["content_hash"] == definition.get("standard_content_hash"):
        return {**version, "offered": False}
    if definition.get("standard_available_version_id") != version["id"]:
        connection.execute(
            text("UPDATE workflow_definitions SET standard_available_version_id = :v, "
                 "updated_at = now() WHERE id = :id"), {"v": version["id"], "id": definition_id})
        emit_event(connection, project_id, "workflow.pack_update_available", actor,
                   "workflow_definition", definition_id,
                   {"workflow_key": definition["workflow_key"], "version": version["version"],
                    "pack_id": definition.get("marketplace_pack_id")})
    return {**version, "offered": True, "duplicate": False}


def _ship(connection: Connection, project_id: str, definition_id: str, spec: dict[str, Any],
          version: str, actor: str, *, wait_when_blocked: bool,
          offer_only: bool = False) -> dict[str, Any]:
    """Publish a pack version onto an installed copy through the standard baseline door
    (workflow_standards.record_shipped): unmodified takes it, modified is offered it.
    `offer_only`: offered either way (an org pack republished from another project)."""
    from .workflow_standards import record_shipped

    try:
        with connection.begin_nested():
            published = (_offer(connection, project_id, definition_id, spec, actor) if offer_only
                         else record_shipped(connection, definition_id, spec, actor))
    except (workflows.WorkflowBindingBlockedError, workflows.WorkflowValidationError) as blocked:
        if not wait_when_blocked:
            raise
        runnable = connection.execute(
            text("SELECT active_version_id FROM workflow_definitions WHERE id = :id"),
            {"id": definition_id}).scalar()
        if runnable:
            # A NEWER SPEC THAT CANNOT PUBLISH HERE never marks a runnable workflow as waiting:
            # the version it has keeps running; the next sync tries again.
            return {"version_id": None, "waiting": None, "offered": False, "changed": False}
        # NOT RUNNABLE HERE YET, AND SAID SO: published when the project gains what it lacks.
        connection.execute(
            text("UPDATE workflow_definitions SET marketplace_waiting = :w, updated_at = now() "
                 "WHERE id = :id"), {"w": str(blocked)[:1000], "id": definition_id})
        return {"version_id": None, "waiting": str(blocked)[:1000], "offered": False}
    offered = bool(published.get("offered"))
    # Written only when it changes: a boot sync of an unchanged pack touches nothing.
    connection.execute(
        text("UPDATE workflow_definitions SET marketplace_waiting = NULL, updated_at = now()"
             + ("" if offered else ", marketplace_version = :v") + " WHERE id = :id "
             "AND (marketplace_waiting IS NOT NULL"
             + ("" if offered else " OR marketplace_version IS DISTINCT FROM :v") + ")"),
        {"id": definition_id, **({} if offered else {"v": version})})
    return {"version_id": published["id"], "version": published["version"],
            "offered": offered, "waiting": None,
            "changed": not published.get("duplicate") or bool(published.get("reactivated"))}


def _free_key(connection: Connection, project_id: str, key: str) -> str:
    """`key_2`, `key_3`, ... — the first key no workflow of the project has (Keep both)."""
    n = 2
    while connection.execute(
            text("SELECT 1 FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k"),
            {"p": project_id, "k": f"{key}_{n}"}).first():
        n += 1
    return f"{key}_{n}"


def clashes(connection: Connection, project_id: str,
            contents: dict[str, Any]) -> list[dict[str, Any]]:
    """The project's workflows with a key the pack's copies would take, that are not this
    pack's copies: {key, name, definition_id}. A gated standard is never a clash (it IS the
    pack's workflow)."""
    out = []
    for wf in contents["workflows"]:
        if wf.get("standard"):
            continue
        row = connection.execute(
            text("SELECT id, name, marketplace_pack_id, status, is_catalogue, namespace "
                 "FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k"),
            {"p": project_id, "k": wf["key"]}).mappings().first()
        if row and row["marketplace_pack_id"] != contents["id"] and row["status"] != "retired":
            # A STANDARD OR A BOSS-INTERNAL WORKFLOW IS NEVER REPLACED: Keep both only.
            out.append({"key": wf["key"], "name": str(row["name"] or wf["key"]),
                        "definition_id": str(row["id"]),
                        "replaceable": (not row["is_catalogue"]
                                        and row["namespace"] == workflows.PRODUCT_NAMESPACE)})
    return out


#: What a name clash does: keep both (the pack's copy under a suffixed key) or replace mine.
ON_CLASH = ("keep_both", "replace")


def install(connection: Connection, project_id: str, pack_id: str,
            actor: str, *, on_clash: Optional[str] = None,
            may_enable: bool = True) -> dict[str, Any]:
    """Copy a pack's workflows into the project's own workflows. Idempotent: an installed pack
    is brought to its current version (a modified copy is offered it), a waiting one retried.

    A workflow of the same key that is not this pack's copy is refused, unless `on_clash` says
    what to do: `keep_both` adds the pack's copy under `<key>_2`, `replace` RETIRES yours under
    `<key>_replaced_<n>` (kept, with its runs; Undo puts it back). `may_enable` False (the person
    lacks skill:manage / agent_ability:assign): a data pack's workflow that needs a skill turned
    on or given is added WAITING on an Owner instead. A pack of gated standards (`standard_keys`) adds what it can
    (its ontology packs) and seeds the standards whose needs are met; the rest wait.

    Returns {pack_id, name, version, installed: [...], state, created: {definitions,
    ontology_packs, roles}, notes} — `created` is exactly what this call made, for Undo."""
    if on_clash not in (None, "", *ON_CLASH):
        raise workflows.WorkflowValidationError("on_clash is keep_both or replace.")
    contents = _pack_contents(connection, project_id, pack_id)
    if contents["source"] == "org" and contents["row"]["source_project_id"] == project_id:
        raise MarketplaceError(f"'{contents['name']}' was published from this project, so its "
                               "workflow is already here.")
    if not contents["workflows"]:
        raise MarketplaceError(f"'{contents['name']}' has no workflows to install.")
    # REFUSE BEFORE WRITING: a workflow of the same key that is not this pack's copy.
    rename: dict[str, str] = {}
    replaced: list[dict[str, str]] = []
    found = clashes(connection, project_id, contents)
    if on_clash == "replace":
        # EVERY GUARD delete_definition has, BEFORE ANYTHING IS WRITTEN: the team's own product
        # workflow only (never a standard or a BOSS-internal one), and no run of it going.
        for clash in found:
            if not clash["replaceable"]:
                raise MarketplaceError(
                    f"'{clash['name']}' is a standard or a BOSS workflow, so it cannot be "
                    "replaced. Keep both instead.")
            definition = workflows.require_namespace(connection, project_id,
                                                     clash["definition_id"],
                                                     workflows.PRODUCT_NAMESPACE)
            workflows.require_own(definition, "replaced")
            live = connection.execute(
                text("SELECT count(*) FROM workflow_runs WHERE workflow_definition_id = :id "
                     "AND status IN ('running', 'waiting', 'queued', 'validating')"),
                {"id": clash["definition_id"]}).scalar() or 0
            if int(live):
                raise MarketplaceError(
                    f"'{clash['name']}' has {int(live)} run{'' if int(live) == 1 else 's'} "
                    "still going. Let them finish, or Keep both.")
    for clash in found:
        if on_clash == "keep_both":
            rename[clash["key"]] = _free_key(connection, project_id, clash["key"])
        elif on_clash == "replace":
            # RETIRED, NOT DELETED: the team's workflow and its runs stay, under a key of its own,
            # and Undo of this Add puts it back.
            # No new work is routed to it (its mappings go, as delete_definition does).
            connection.execute(
                text("DELETE FROM workflow_mappings WHERE workflow_version_id IN "
                     "(SELECT id FROM workflow_versions WHERE workflow_definition_id = :id)"),
                {"id": clash["definition_id"]})
            aside = _free_key(connection, project_id, f"{clash['key']}_replaced")
            connection.execute(
                text("UPDATE workflow_definitions SET workflow_key = :k, status = 'retired', "
                     "updated_at = now() WHERE id = :id"),
                {"k": aside, "id": clash["definition_id"]})
            replaced.append({"definition_id": clash["definition_id"], "key": clash["key"]})
        else:
            raise MarketplaceError(
                f"This project already has a workflow '{clash['name']}' ({clash['key']}), so "
                f"'{contents['name']}' cannot be installed beside it. Keep both, or replace yours.")
    existing: dict[str, dict[str, Any]] = {}
    for wf in contents["workflows"]:
        row = connection.execute(
            text("SELECT * FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k"),
            {"p": project_id, "k": rename.get(wf["key"], wf["key"])}).mappings().first()
        if row is not None and row.get("marketplace_pack_id") == contents["id"]:
            existing[wf["key"]] = dict(row)
    created: dict[str, Any] = {"definitions": [], "ontology_packs": [], "roles": [],
                               "replaced": replaced}
    shipped: Optional[ShippedPack] = contents.get("shipped")
    if shipped:
        # WHAT THE PACK'S STEPS STAND ON comes with it: the ontology kinds its contracts read,
        # and the role agents whose judgement its steps are (added if missing; a deleted one
        # stays deleted).
        from .knowledge.ontology_packs import has_pack, set_project_pack

        for pack in shipped.all_ontology_packs:
            if not has_pack(connection, project_id=project_id, pack_id=pack):
                set_project_pack(connection, project_id=project_id, pack_id=pack, set_by=actor)
                created["ontology_packs"].append(pack)
        from .shipped_cast import install_roles

        # A data pack's agents come with skills its specs hold: only an Owner's Add brings them
        # (workflow_pack_manifests.prepare); a catalogue pack's role agents install as before.
        wanted = [] if (shipped.manifest and not may_enable) else list(_pack_roles(contents))
        if wanted:
            created["roles"] = list(install_roles(connection, project_id, wanted, actor=actor))
        contents = _pack_contents(connection, project_id, pack_id, mode="prepare", actor=actor,
                                  may_enable=may_enable)
    results = []
    notes: list[str] = []
    standards = [wf for wf in contents["workflows"] if wf.get("standard")]
    if standards:
        from .workflow_catalogue import CATALOGUE, _unmet, seed

        before = standards_here(connection, project_id, shipped.standard_keys)
        by_key = {e["key"]: e for e in CATALOGUE}
        ready = frozenset(wf["key"] for wf in standards
                          if not _unmet(connection, project_id, by_key[wf["key"]]))
        if ready:
            seed(connection, project_id, actor=actor, only=ready)
        after = standards_here(connection, project_id, shipped.standard_keys)
        for wf in standards:
            row = after.get(wf["key"])
            if row and wf["key"] not in before:
                created["definitions"].append(str(row["id"]))
            waiting = None if row else _unmet(connection, project_id, by_key[wf["key"]])
            results.append({"key": wf["key"], "name": wf["name"],
                            "definition_id": str(row["id"]) if row else None,
                            "standard": True, "waiting": waiting,
                            "version_id": row.get("active_version_id") if row else None})
    for wf in contents["workflows"]:
        if wf.get("standard"):
            continue
        notes += wf.get("notes") or []
        key = rename.get(wf["key"], wf["key"])
        row = existing.get(wf["key"])
        if row is None:
            definition_id = workflows.create_definition(
                connection, project_id=project_id, workflow_key=key,
                name=wf["name"] if key == wf["key"] else f"{wf['name']} (BOSS)",
                description=wf["description"], actor=actor,
                namespace=workflows.PRODUCT_NAMESPACE, is_catalogue=False)["id"]
            connection.execute(
                text("UPDATE workflow_definitions SET marketplace_pack_id = :pk, "
                     "marketplace_version = :v WHERE id = :id"),
                {"pk": contents["id"], "v": contents["version"], "id": definition_id})
            created["definitions"].append(str(definition_id))
        else:
            definition_id = str(row["id"])
            if row["status"] == "retired":
                # INSTALLED AGAIN after an uninstall that kept its history: the same workflow.
                connection.execute(
                    text("UPDATE workflow_definitions SET status = 'active', updated_at = now() "
                         "WHERE id = :id"), {"id": definition_id})
        if wf.get("owner"):
            # WAITING ON AN OWNER: the workflow is here, nothing it needs was turned on by
            # someone who may not; an Owner's Add (or Skills) finishes it.
            reason = ("Needs an Owner to turn on: "
                      + ", ".join(sorted({o.split(":", 1)[-1] for o in wf["owner"]})))[:1000]
            connection.execute(
                text("UPDATE workflow_definitions SET marketplace_waiting = :w, updated_at = now() "
                     "WHERE id = :id"), {"w": reason, "id": definition_id})
            results.append({"key": key, "name": wf["name"], "definition_id": definition_id,
                            "version_id": None, "waiting": reason, "offered": False,
                            "owner": wf["owner"]})
            continue
        shipped_result = _ship(connection, project_id, definition_id, wf["spec"],
                               contents["version"], actor, wait_when_blocked=bool(shipped))
        results.append({"key": key, "name": wf["name"], "definition_id": definition_id,
                        **shipped_result})
    emit_event(connection, project_id, "workflow.pack_installed", actor, "workflow_pack",
               contents["id"], {"pack_id": contents["id"], "version": contents["version"],
                                "workflows": [r["key"] for r in results]})
    waiting = [r for r in results if r.get("waiting")]
    return {"pack_id": contents["id"], "name": contents["name"], "version": contents["version"],
            "installed": results, "state": "waiting" if waiting else "added",
            "created": created, "notes": notes[:20],
            "owner_needs": sorted({o for r in results for o in r.get("owner") or []})}


def is_installed(connection: Connection, project_id: str, pack_id: str) -> bool:
    return bool(_installed_rows(connection, project_id, pack_id))


def ensure_installed(connection: Connection, project_id: str, pack_id: str,
                     actor: str) -> Optional[dict[str, Any]]:
    """Install the pack where an explicit act needs it (loading the DQ platform, switching on
    Respond automatically), and nothing when it is here. Never at boot or on project create."""
    if is_installed(connection, project_id, pack_id):
        return None
    return install(connection, project_id, pack_id, actor)


def uninstall(connection: Connection, project_id: str, pack_id: str,
              actor: str) -> dict[str, Any]:
    """Remove the pack's workflows from the project. Refused while any of them has a run going
    (nothing is removed then); one that has run is retired, so its runs stay readable."""
    rows = _installed_rows(connection, project_id, pack_id)
    shipped = SHIPPED_PACKS.get(pack_id)
    if not rows and shipped and shipped.standard_keys:
        raise MarketplaceError(f"'{shipped.name}' is standards BOSS ships: they stay under "
                               "Standards. Turn one off from its own menu.")
    if not rows:
        raise MarketplaceNotFound(f"'{_pack_name(connection, pack_id)}' is not installed here.")
    live = connection.execute(
        text("SELECT d.name, count(*) AS n FROM workflow_runs r "
             "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
             "WHERE r.workflow_definition_id = ANY(:ids) AND NOT (r.status = ANY(:ended)) "
             "GROUP BY d.name ORDER BY d.name"),
        {"ids": [r["id"] for r in rows], "ended": list(_ENDED)}).mappings().all()
    if live:
        said = ", ".join(f"{r['name']} ({int(r['n'])})" for r in live)
        raise MarketplaceError(f"Runs are still going: {said}. Uninstall when they finish, or "
                               "stop them first.")
    removed = []
    for row in rows:
        result = workflows.delete_definition(connection, project_id, str(row["id"]), actor)
        removed.append({"key": row["workflow_key"], "outcome": result["outcome"]})
    # A schedule names its workflow by key: it would fire at nothing.
    connection.execute(
        text("UPDATE workflow_schedules SET enabled = false, updated_at = now() "
             "WHERE project_id = :p AND workflow_key = ANY(:k) AND enabled"),
        {"p": project_id, "k": [r["workflow_key"] for r in rows]})
    emit_event(connection, project_id, "workflow.pack_uninstalled", actor, "workflow_pack",
               pack_id, {"pack_id": pack_id, "workflows": [r["key"] for r in removed]})
    return {"pack_id": pack_id, "removed": removed}


def answer_update(connection: Connection, project_id: str, definition_id: str, actor: str,
                  act: str) -> dict[str, Any]:
    """"Review update" on a MODIFIED copy: `take` (the new version only), `take_keep` (with my
    changes applied, only when that is clean) or `dismiss` ("Not now")."""
    from . import workflow_standards as standards

    definition = workflows.require_namespace(connection, project_id, definition_id,
                                             workflows.PRODUCT_NAMESPACE)
    pack_id = definition.get("marketplace_pack_id")
    if not pack_id:
        raise MarketplaceError(f"'{definition['name']}' did not come from the Marketplace.")
    if act == "dismiss":
        standards.dismiss_new_standard(connection, project_id, definition_id, actor)
    elif act in ("take", "take_keep"):
        standards.take_new_standard(connection, project_id, definition_id, actor,
                                    keep_changes=act == "take_keep")
        connection.execute(
            text("UPDATE workflow_definitions SET marketplace_version = :v WHERE id = :id"),
            {"v": _current_version(connection, str(pack_id)), "id": definition_id})
    else:
        raise workflows.WorkflowValidationError("act is take, take_keep or dismiss")
    row = connection.execute(text("SELECT * FROM workflow_definitions WHERE id = :id"),
                             {"id": definition_id}).mappings().one()
    return {"definition_id": definition_id,
            "marketplace": install_state(connection, dict(row), detail=True)}


# ── keeping installed copies current ─────────────────────────────────────────────────────────

def _resync(connection: Connection, row: dict[str, Any], actor: str,
            offer_only: bool = False) -> Optional[dict]:
    contents = _pack_contents(connection, str(row["project_id"]), str(row["marketplace_pack_id"]),
                              for_install=False, mode="resolve", actor=actor,
                              only_key=str(row["workflow_key"]))
    key = str(row["workflow_key"])
    wf = next((w for w in contents["workflows"] if w["key"] == key), None)
    if wf is None:
        # A COPY KEPT BESIDE THE PROJECT'S OWN (Keep both) carries a suffixed key: key_2.
        base = re.sub(r"_\d+$", "", key)
        wf = next((w for w in contents["workflows"] if w["key"] == base), None)
    if wf is None:
        return None
    if wf.get("item"):
        from . import workflow_pack_manifests as manifests

        gaps = manifests.privileged(connection, str(row["project_id"]), wf["item"])
        if (gaps["skills"] or gaps["grants"]) and not row.get("active_version_id"):
            # STILL WAITING ON AN OWNER: a sync never turns a skill on or gives one.
            return {"version_id": None, "waiting": row.get("marketplace_waiting"),
                    "offered": False, "changed": False}
    return _ship(connection, str(row["project_id"]), str(row["id"]), wf["spec"],
                 contents["version"], actor, wait_when_blocked=contents["source"] == "boss",
                 offer_only=offer_only)


def projects_with_shipped_installs(connection: Connection) -> list[str]:
    return [str(p) for p in connection.execute(
        text("SELECT DISTINCT project_id FROM workflow_definitions WHERE marketplace_pack_id = "
             "ANY(:p) AND status <> 'retired' ORDER BY project_id"),
        {"p": list(SHIPPED_PACKS)}).scalars()]


def sync_shipped(connection: Connection, actor: str = "boss",
                 project_ids: Optional[list[str]] = None) -> dict[str, list[str]]:
    """BOSS's packs, as this code ships them, onto every installed copy (called at boot):
    unmodified copies take a newer version by themselves, modified ones are offered it.
    Idempotent: an unchanged pack publishes nothing."""
    rows = connection.execute(
        text("SELECT * FROM workflow_definitions WHERE marketplace_pack_id = ANY(:p) "
             "AND status <> 'retired' AND (CAST(:only AS TEXT[]) IS NULL "
             "OR project_id = ANY(CAST(:only AS TEXT[]))) ORDER BY project_id, workflow_key"),
        {"p": list(SHIPPED_PACKS), "only": project_ids}).mappings().all()
    out: dict[str, list[str]] = {}
    for row in rows:
        try:
            with connection.begin_nested():
                result = _resync(connection, dict(row), actor)
        except Exception:  # noqa: BLE001 — one project's copy must not stop the rest
            continue
        if result and result.get("changed"):
            out.setdefault(str(row["project_id"]), []).append(str(row["workflow_key"]))
    return out


def publish_waiting(connection: Connection, project_id: str, actor: str = "boss") -> list[str]:
    """Publish every installed copy that was waiting for something this project now has."""
    rows = connection.execute(
        text("SELECT * FROM workflow_definitions WHERE project_id = :p "
             "AND marketplace_pack_id IS NOT NULL AND marketplace_waiting IS NOT NULL "
             "AND status <> 'retired'"), {"p": project_id}).mappings().all()
    done = []
    for row in rows:
        result = _resync(connection, dict(row), actor)
        if result and not result.get("waiting"):
            done.append(str(row["workflow_key"]))
    return done


# ── publishing an org's own ──────────────────────────────────────────────────────────────────

def _pack_out(connection: Connection, row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "name": row["name"], "summary": row.get("summary") or "",
            "publisher": row["publisher"], "version": row["version"], "status": row["status"],
            "tags": _tags(row.get("tags")),
            "source_definition_id": row["source_definition_id"],
            "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None}


def published_from(connection: Connection, project_id: str,
                   definition_id: str) -> Optional[dict[str, Any]]:
    """The pack this workflow is published as, if any (for the Publish form and the card)."""
    row = connection.execute(
        text("SELECT * FROM workflow_packs WHERE source_definition_id = :d "
             "AND source_project_id = :p"), {"d": definition_id, "p": project_id}).mappings().first()
    return _pack_out(connection, dict(row)) if row else None


def publish_problems(connection: Connection, project_id: str,
                     spec: dict[str, Any]) -> list[dict[str, Any]]:
    """THE PUBLISH-TIME CHECKS, as a Save runs them (`workflows.spec_problems`): shape, binding,
    and whether each step's agent can do its work (a step whose agent holds no skill that can
    run here is refused). Run again at share time: what was saved weeks ago may not run now,
    and a shared workflow that cannot run is copied into every project that adds it."""
    _normal, shape, blocked = workflows.spec_problems(
        connection, project_id, spec, namespace=workflows.PRODUCT_NAMESPACE)
    return list(shape) + list(blocked)


def publish(connection: Connection, project_id: str, definition_id: str, actor: str, *,
            name: Optional[str] = None, summary: Optional[str] = None,
            version: Optional[str] = None, publisher: Optional[str] = None,
            tags: Optional[list[str]] = None) -> dict[str, Any]:
    """Publish one of this project's own workflows as a pack every project in the org can
    install. Republishing bumps the version (it must be later than the last) and offers it to
    every installed copy (each project takes it when it chooses). Refused, with every problem,
    when the publish-time checks fail (`publish_problems`)."""
    from .workflow_standards import _clean

    definition = workflows.require_namespace(connection, project_id, definition_id,
                                             workflows.PRODUCT_NAMESPACE)
    if definition.get("is_catalogue"):
        raise MarketplaceError(f"'{definition['name']}' is a standard BOSS ships. Save your own "
                               "copy to publish it.")
    if definition.get("marketplace_pack_id"):
        raise MarketplaceError(f"'{definition['name']}' came from the Marketplace, so it is "
                               "already there.")
    if definition.get("status") == "retired":
        raise MarketplaceError(f"'{definition['name']}' is retired.")
    active = connection.execute(
        text("SELECT spec, content_hash FROM workflow_versions WHERE id = :v"),
        {"v": definition.get("active_version_id")}).mappings().first()
    if not active:
        raise MarketplaceError(f"Save '{definition['name']}' first: it has no version to publish.")
    spec = _clean(_json(active["spec"], {}))
    problems = publish_problems(connection, project_id, spec)
    if problems:
        raise workflows.WorkflowBindingBlockedError(
            f"'{definition['name']}' cannot be shared: " + workflows.problems_sentence(problems),
            problems=problems)
    org_id = _org_of(connection, project_id)
    existing = connection.execute(
        text("SELECT * FROM workflow_packs WHERE source_definition_id = :d FOR UPDATE"),
        {"d": definition_id}).mappings().first()
    existing = dict(existing) if existing else None
    pack_name = (name or "").strip()[:120] or (existing or {}).get("name") or definition["name"]
    pack_summary = ((summary if summary is not None else (existing or {}).get("summary"))
                    or definition.get("description") or "").strip()[:300]
    wanted = (version or "").strip() or next_version((existing or {}).get("version"))
    if not _VERSION.match(wanted):
        raise workflows.WorkflowValidationError("A version is numbers and dots, like 1.0 or 0.3.")
    who = (publisher or "").strip()[:120] or actor
    pack_tags = _tags(tags if tags is not None else (existing or {}).get("tags"))
    item = {"workflow_key": definition["workflow_key"], "name": definition["name"],
            "description": definition.get("description") or "", "spec": spec,
            "content_hash": active["content_hash"]}
    if existing:
        if version_key(wanted) <= version_key(existing["version"]):
            raise MarketplaceError(f"It is at v{existing['version']}: publish a later version.")
        pack_id = str(existing["id"])
        connection.execute(
            text("UPDATE workflow_packs SET name = :n, summary = :s, version = :v, "
                 "status = 'published', publisher = :pub, published_by = :a, "
                 "tags = CAST(:t AS JSONB), updated_at = now() WHERE id = :id"),
            {"n": pack_name, "s": pack_summary, "v": wanted, "pub": who, "a": actor,
             "t": json.dumps(pack_tags), "id": pack_id})
    else:
        pack_id = make_id("wpk")
        connection.execute(
            text("INSERT INTO workflow_packs (id, org_id, name, summary, publisher, version, "
                 "source_project_id, source_definition_id, published_by, tags) VALUES (:id, :o, "
                 ":n, :s, :pub, :v, :p, :d, :a, CAST(:t AS JSONB))"),
            {"id": pack_id, "o": org_id, "n": pack_name, "s": pack_summary, "pub": who,
             "v": wanted, "p": project_id, "d": definition_id, "a": actor,
             "t": json.dumps(pack_tags)})
    connection.execute(
        text("INSERT INTO workflow_pack_versions (id, pack_id, version, workflows, published_by) "
             "VALUES (:id, :p, :v, CAST(:w AS JSONB), :a)"),
        {"id": make_id("wpv"), "p": pack_id, "v": wanted, "w": json.dumps([item]), "a": actor})
    emit_event(connection, project_id, "workflow.pack_published", actor, "workflow_pack",
               pack_id, {"pack_id": pack_id, "version": wanted,
                         "workflow_key": definition["workflow_key"]})
    # EVERY INSTALLED COPY IN THE ORG IS OFFERED IT ("Review update"): what runs in another
    # project is that project's call, never this publisher's (review of #301).
    updated = []
    for row in connection.execute(
            text("SELECT * FROM workflow_definitions WHERE marketplace_pack_id = :p "
                 "AND status <> 'retired'"), {"p": pack_id}).mappings().all():
        try:
            with connection.begin_nested():
                result = _resync(connection, dict(row), actor, offer_only=True)
        except workflows.WorkflowError as blocked:
            # SAID, NEVER DROPPED: that project keeps running the version it has, and the person
            # sharing is told which project could not take this one, and why.
            updated.append({"project_id": row["project_id"], "offered": False,
                            "blocked": str(blocked)[:500]})
            continue
        if result:
            updated.append({"project_id": row["project_id"], "offered": result.get("offered")})
    pack = connection.execute(text("SELECT * FROM workflow_packs WHERE id = :id"),
                              {"id": pack_id}).mappings().one()
    return {"pack": _pack_out(connection, dict(pack)), "installed_copies": updated,
            "blocked": [u for u in updated if u.get("blocked")]}


def unpublish(connection: Connection, project_id: str, pack_id: str,
              actor: str) -> dict[str, Any]:
    """Take a pack out of the org's Marketplace. Copies already installed stay where they are."""
    row = _org_pack(connection, _org_of(connection, project_id), pack_id)
    if row is None or row["source_project_id"] != project_id:
        raise MarketplaceNotFound("Only the project it was published from can unpublish it.")
    if row["status"] != "published":
        raise MarketplaceError(f"'{row['name']}' is not published.")
    connection.execute(
        text("UPDATE workflow_packs SET status = 'unpublished', updated_at = now() "
             "WHERE id = :id"), {"id": pack_id})
    emit_event(connection, project_id, "workflow.pack_unpublished", actor, "workflow_pack",
               pack_id, {"pack_id": pack_id})
    row = connection.execute(text("SELECT * FROM workflow_packs WHERE id = :id"),
                             {"id": pack_id}).mappings().one()
    return {"pack": _pack_out(connection, dict(row))}


# ── the Library's Add: preview, add with its samples, undo (sample wireframes C–F) ───────────

def _person_step(step: dict[str, Any]) -> bool:
    """A step a person does or decides (amber in the confirm)."""
    approval = step.get("approval") or {}
    return (isinstance(approval, dict) and approval.get("mode") == "manual") or \
        str(step.get("kind") or "") in ("human", "decision", "gate", "approval")


def privileged_needs(connection: Connection, project_id: str, pack_id: str) -> list[str]:
    """Skills adding this pack would turn on, and agent grants it would give, that are not here
    yet: an OWNER's acts (skill:manage, agent_ability:assign), not a workflow install's. The API
    lets an Add do them only for a person who holds both."""
    shipped = SHIPPED_PACKS.get(pack_id)
    if not shipped or not shipped.manifest:
        return []
    from . import workflow_pack_manifests as manifests

    out: list[str] = []
    for item in manifests.items(shipped.manifest):
        gaps = manifests.privileged(connection, project_id, item)
        out += [x for x in gaps["skills"] + gaps["grants"] if x not in out]
    return out


def preview(connection: Connection, project_id: str, pack_id: str, *,
            may_enable: bool = True) -> dict[str, Any]:
    """WHAT ADDING THE PACK WOULD DO HERE, writing nothing (the confirm, wireframes C/D):

        {pack_id, name, version, state, dry_run: true,
         adds: {workflows: [{key, name, new, standard, steps: [{title, person}]}],
                agents: [{key, name, new}], skills: [{id, new}], rules: {...} | None,
                ontology_packs: [{pack_id, new}]},
         needs: [{key, label, ok, note, detail, fix}], samples: [{key, label, detail}],
         clash: [{key, name, definition_id}]}"""
    from .command_center import is_marker_step
    from .knowledge.ontology_packs import has_pack

    contents = _pack_contents(connection, project_id, pack_id)
    shipped: Optional[ShippedPack] = contents.get("shipped")
    rows = _installed_rows(connection, project_id, contents["id"])
    needs = _needs(connection, project_id, contents)
    agents = _agents(connection, project_id, contents)
    have = {str(k) for k in connection.execute(
        text("SELECT workflow_key FROM workflow_definitions WHERE project_id = :p "
             "AND status <> 'retired'"), {"p": project_id}).scalars()}
    out_workflows = []
    for wf in contents["workflows"]:
        steps = [s for s in (wf["spec"].get("steps") or [])
                 if isinstance(s, dict) and not is_marker_step(s)]
        out_workflows.append({
            "key": wf["key"], "name": wf["name"], "standard": bool(wf.get("standard")),
            "new": wf["key"] not in have,
            "steps": [{"title": workflows._step_label(s, str(s.get("id") or "")),
                       "person": _person_step(s)} for s in steps]})
    return {
        "pack_id": contents["id"], "name": contents["name"], "version": contents["version"],
        "source": contents["source"], "dry_run": True,
        "state": pack_state(connection, project_id, contents, rows, needs),
        "adds": {
            "workflows": out_workflows,
            "agents": [{"key": a["key"], "name": a["name"], "new": not a["present"]}
                       for a in agents],
            # A NEW skill is an Owner's to turn on: for someone who may not, it says so, and
            # the Add leaves the workflows needing it Waiting.
            "skills": [{**k, "owner": bool(k["new"] and not may_enable)}
                       for k in _skills(connection, project_id, contents, agents)],
            "rules": pack_rules(contents["id"]),
            "ontology_packs": [{"pack_id": p, "new": not has_pack(connection, project_id=project_id,
                                                                  pack_id=p)}
                               for p in (shipped.all_ontology_packs if shipped else ())],
        },
        "needs": needs,
        "samples": [{"key": k, "label": SAMPLES[k][0], "detail": SAMPLES[k][1]}
                    for k in (shipped.samples if shipped else ()) if k in SAMPLES],
        "clash": clashes(connection, project_id, contents),
        # THE PROJECT IT ADDS TO, BY NAME (C4): the confirm's Project chip, never a raw id.
        "project": {"id": project_id, "name": _project_name(connection, project_id)},
    }


def _project_name(connection: Connection, project_id: str) -> str:
    row = connection.execute(text("SELECT name FROM projects WHERE id = :p"), {"p": project_id}).first()
    return str(row[0]) if row and row[0] else project_id


def add_pack(connection: Connection, project_id: str, pack_id: str, actor: str, *,
             with_samples: tuple[str, ...] | list[str] = (), on_clash: Optional[str] = None,
             dry_run: bool = False, may_enable: bool = True) -> dict[str, Any]:
    """FLOW 2 CALLS THIS: install pack `pack_id` on project `project_id`, first loading the
    samples that give it what it needs (`with_samples`, keys of `SAMPLES`, in order).

    One connection, one transaction: a failure leaves nothing. (The API runs each sample and
    the install in transactions of their own, so a failed install keeps the sample it loaded
    and Retry resumes at the install.) `dry_run` returns `preview`. Returns install's result
    plus `samples`: [{sample, label, result}]."""
    if dry_run:
        return preview(connection, project_id, pack_id, may_enable=may_enable)
    shipped = SHIPPED_PACKS.get(pack_id)
    before = standards_before(connection, project_id, pack_id)
    loaded = []
    for key in with_samples or ():
        if not shipped or key not in shipped.samples:
            raise workflows.WorkflowValidationError(
                f"'{key}' is not a sample of '{pack_id}'.")
        loaded.append(load_pack_sample(connection, project_id, key, actor))
    result = install(connection, project_id, pack_id, actor, on_clash=on_clash,
                     may_enable=may_enable)
    result = with_seeded_by_samples(connection, project_id, pack_id, before, result)
    return {**result, "add_id": record_add(connection, project_id, pack_id, result, actor),
            "samples": loaded}


def standards_before(connection: Connection, project_id: str, pack_id: str) -> set[str]:
    """The pack's gated standards already here, before an Add (so what its sample loads seed
    counts as the Add's own, for Undo)."""
    shipped = SHIPPED_PACKS.get(pack_id)
    if not shipped or not shipped.standard_keys:
        return set()
    return set(standards_here(connection, project_id, shipped.standard_keys))


def with_seeded_by_samples(connection: Connection, project_id: str, pack_id: str,
                           before: set[str], result: dict[str, Any]) -> dict[str, Any]:
    """`result` with the standards a sample load seeded (they were not here before this Add)
    counted in `created.definitions`: Undo removes what the whole Add made."""
    shipped = SHIPPED_PACKS.get(pack_id)
    if not shipped or not shipped.standard_keys:
        return result
    created = dict(result.get("created") or {})
    ids = list(created.get("definitions") or [])
    for key, row in standards_here(connection, project_id, shipped.standard_keys).items():
        if key not in before and str(row["id"]) not in ids:
            ids.append(str(row["id"]))
    return {**result, "created": {**created, "definitions": ids}}


def _place(connection: Connection, project_id: str) -> dict[str, Any]:
    row = connection.execute(
        text("SELECT w.org_id, p.workspace_id FROM projects p JOIN workspaces w "
             "ON w.id = p.workspace_id WHERE p.id = :p"), {"p": project_id}).mappings().first()
    if row is None:
        raise MarketplaceNotFound(f"project '{project_id}' was not found.")
    return dict(row)


ADD_RECEIPT = "pack-add:"
UNDO_RECEIPT = "pack-undo:"


def record_add(connection: Connection, project_id: str, pack_id: str,
               result: dict[str, Any], actor: str) -> str:
    """Write down what one Add created (a receipt, server-side) and return its id: Undo takes
    only that id, never a list of ids from the caller."""
    from .receipts import ReceiptService

    add_id = make_id("padd")
    place = _place(connection, project_id)
    ReceiptService().record_completed(
        connection, str(place["org_id"]), str(place["workspace_id"]), project_id,
        ADD_RECEIPT + add_id, "workflow.pack_add", {"pack_id": pack_id, "actor": actor},
        {"pack_id": pack_id, "created": result.get("created") or {}})
    return add_id


def _recorded_add(connection: Connection, project_id: str, add_id: str) -> dict[str, Any]:
    raw = connection.execute(
        text("SELECT result FROM receipts WHERE project_id = :p AND dedupe_key = :k "
             "AND effect_kind = 'workflow.pack_add'"),
        {"p": project_id, "k": ADD_RECEIPT + str(add_id or "")}).scalar()
    found = _json(raw, None)
    if not isinstance(found, dict):
        raise MarketplaceNotFound("There is no such Add to undo in this project.")
    return found


def undo(connection: Connection, project_id: str, pack_id: str, add_id: str,
         actor: str) -> dict[str, Any]:
    """Undo one Add (`add_id`, as the install returned it): remove ONLY what that Add created,
    as recorded server-side (record_add) — the workflow definitions it made (refused while one
    has a run going), the ontology packs it added, and a workflow of yours it replaced comes
    back. Agents, skills turned on, custom steps and loaded sample data stay. Once only."""
    from .receipts import ReceiptService

    recorded = _recorded_add(connection, project_id, add_id)
    if recorded.get("pack_id") != pack_id:
        raise MarketplaceError("That Add was of another pack.")
    if connection.execute(
            text("SELECT 1 FROM receipts WHERE project_id = :p AND dedupe_key = :k"),
            {"p": project_id, "k": UNDO_RECEIPT + str(add_id)}).first():
        raise MarketplaceError("That Add was already undone.")
    created = recorded.get("created") or {}
    shipped = SHIPPED_PACKS.get(pack_id)
    standard_keys = set(shipped.standard_keys) if shipped else set()
    ids = [str(i) for i in (created or {}).get("definitions") or [] if i]
    rows = [dict(r) for r in connection.execute(
        text("SELECT * FROM workflow_definitions WHERE project_id = :p AND id = ANY(:ids)"),
        {"p": project_id, "ids": ids or [""]}).mappings().all()]
    mine = [r for r in rows if r.get("marketplace_pack_id") == pack_id
            or (r.get("is_catalogue") and r["workflow_key"] in standard_keys)]
    if len(mine) != len(ids):
        raise MarketplaceError("That Add cannot be undone here: some of what it added is not "
                               "this pack's any more.")
    live = connection.execute(
        text("SELECT count(*) FROM workflow_runs WHERE workflow_definition_id = ANY(:ids) "
             "AND NOT (status = ANY(:ended))"),
        {"ids": ids or [""], "ended": list(_ENDED)}).scalar()
    if live:
        raise MarketplaceError("A run of it has started, so it stays. Remove it from its own "
                               "menu once the run ends.")
    removed = []
    for row in mine:
        if row.get("is_catalogue"):
            # A STANDARD this Add seeded: taken out as workflow_catalogue.retire_dropped does —
            # its mappings go, the row is removed (retired when something still points at it).
            connection.execute(
                text("DELETE FROM workflow_mappings WHERE workflow_version_id IN "
                     "(SELECT id FROM workflow_versions WHERE workflow_definition_id = :id)"),
                {"id": row["id"]})
            outcome = "retired"
            try:
                with connection.begin_nested():
                    connection.execute(text("DELETE FROM workflow_definitions WHERE id = :id"),
                                       {"id": row["id"]})
                outcome = "deleted"
            except Exception:  # noqa: BLE001 — something still points at it: retire instead
                connection.execute(
                    text("UPDATE workflow_definitions SET status = 'retired', updated_at = now() "
                         "WHERE id = :id"), {"id": row["id"]})
        else:
            outcome = workflows.delete_definition(connection, project_id, str(row["id"]),
                                                  actor)["outcome"]
        removed.append({"key": row["workflow_key"], "outcome": outcome})
    rolled = []
    if shipped:
        from .knowledge.ontology_packs import rollback_project_pack

        for pack in (created or {}).get("ontology_packs") or []:
            if pack in shipped.all_ontology_packs:
                rollback_project_pack(connection, project_id=project_id, pack_id=pack)
                rolled.append(pack)
    restored = []
    for item in created.get("replaced") or []:
        # YOURS, BACK: retired aside by Replace mine, under its own key again.
        taken = connection.execute(
            text("SELECT 1 FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k "
                 "AND id <> :id"), {"p": project_id, "k": item["key"], "id": item["definition_id"]}).first()
        if taken:
            continue
        connection.execute(
            text("UPDATE workflow_definitions SET workflow_key = :k, status = 'active', "
                 "updated_at = now() WHERE id = :id AND project_id = :p"),
            {"k": item["key"], "id": item["definition_id"], "p": project_id})
        restored.append(item["key"])
    place = _place(connection, project_id)
    ReceiptService().record_completed(
        connection, str(place["org_id"]), str(place["workspace_id"]), project_id,
        UNDO_RECEIPT + str(add_id), "workflow.pack_add_undo", {"pack_id": pack_id},
        {"removed": removed, "ontology_packs": rolled, "restored": restored})
    emit_event(connection, project_id, "workflow.pack_add_undone", actor, "workflow_pack",
               pack_id, {"pack_id": pack_id, "removed": removed, "ontology_packs": rolled,
                         "restored": restored})
    return {"pack_id": pack_id, "removed": removed, "ontology_packs": rolled,
            "restored": restored}


def samples_enabled(connection: Connection, project_id: str) -> bool:
    """The org's "BOSS samples" switch (project_settings `boss_samples`, Setup › Features),
    on by default: whether the Library shows BOSS packs in place and the sample gallery shows."""
    from ..config import get_settings
    from . import project_settings as ps

    value = ps.effective(connection, project_id, get_settings(), "boss_samples")
    return parse_switch(value)


def parse_switch(value: Any) -> bool:
    """An on/off value as BOSS_SAMPLES or the knob holds it: off, false, 0, no (any case) are
    off; anything else, and nothing at all, is on."""
    if value is None or isinstance(value, bool):
        return value is not False
    return str(value).strip().lower() not in ("off", "false", "0", "no")
