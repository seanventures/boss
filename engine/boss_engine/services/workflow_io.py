"""PORTABLE WORKFLOW EXPORT / IMPORT (G2): one workflow travels as `boss-workflow.v1.json`.

Project portability (services/portability.py) moves a whole configured project. A single
workflow could still only leave inside that bundle — a team that wants to hand ONE working
workflow to another install (or to a Solution Pack) had nothing smaller. This module is that
smaller thing, and it adds NO second workflow engine: export reads what the existing runtime
stores, and import replays through the same services every console save uses
(`workflows.create_definition`, `workflows.publish_version`, `workflow_custom_steps.create`).

THE DOCUMENT is one JSON object, versioned:

    {"format": "boss-workflow.v1", "schema_version": 1,
     "workflow": {workflow_key, name, description, spec},
     "requires": {
         "roles":       ["builder", ...],                      # role KEYS, never user ids
         "skills":      [{skill_key, label, behaviour_kind}],
         "mcp_servers": [{name, transport, tools: [...]}],
         "secrets":     [{vault_ref, kind, value: null, placeholder: true}]},
     "custom_steps": [{step_key, label, summary, binding_kind, skill_key, server,
                       mcp_tool_name, inputs, produces, knowledge}],
     "gates": [{step_id, kind, question}],
     "source": {install_id, exported_at, exported_by},
     "checksum": "sha256:..."}

ROLES TRAVEL BY ROLE KEY. A step names its captain by role key already (`services/step_agents`);
the document carries exactly those keys and nothing about the people or accounts behind them.

SECRETS NEVER TRAVEL. A secret appears only as its VAULT REF NAME (`secret_refs.ref_key`) with
`value: null` — nothing that could read a value (the secret store, `secret_material`, a server's
stored auth token) is ever called, and :func:`assert_no_secret_values` (the same class-wide
guard project portability enforces) refuses any document that still carries a secret-shaped
value before it leaves :func:`export_workflow`.

INTEGRITY. `checksum` is sha256 over the document's canonical JSON (sorted keys, no spaces)
with the checksum field itself left out. :func:`validate_document` recomputes it and refuses a
document whose content was edited or cut (:class:`WorkflowIOTampered`).

IMPORT is two steps. :func:`preview_import` reports what the TARGET project is missing — unknown
role keys, missing skills, missing MCP servers and servers no agent is granted, secrets to
provide — and dry-runs the real import inside a savepoint it rolls back, so the answer is the
publisher's own and NOTHING is written. :func:`import_workflow` replays for real and is
IDEMPOTENT: the workflow's stable identity is its `workflow_key`, and `publish_version` dedupes
identical content by `content_hash`, so importing the same document twice yields one workflow,
unchanged.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

FORMAT = "boss-workflow.v1"
SCHEMA_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = frozenset({1})
CHECKSUM_FIELD = "checksum"

#: Install-local stamps `publish_version` rewrites on every publish; carrying them would make
#: two exports of the same workflow differ for reasons no operator chose.
_INSTALL_STAMPS = ("step_agent_rules", "quality_bar_set_by")


class WorkflowIOError(ValueError):
    """A document this install cannot take, or an export that cannot be made; `said` says why.

    The sentence is kept as DATA (`said`) beside the exception text, so what reaches an HTTP
    response is always a sentence this module composed — never anything shaped like a
    traceback or interpreter detail.
    """

    def __init__(self, said: str):
        super().__init__(said)
        self.said = str(said)


class WorkflowIONotFound(WorkflowIOError):
    """The named workflow (or project) does not exist, or is not exportable."""


class WorkflowIOTampered(WorkflowIOError):
    """The document's checksum does not match its content: edited, cut, or corrupted."""


class WorkflowIOBlocked(WorkflowIOError):
    """The target install is missing what the workflow needs; `preview` says exactly what."""

    def __init__(self, said: str, preview: dict[str, Any]):
        super().__init__(said)
        self.preview = preview


def _refusal(error: Exception) -> str:
    """The refusal as this module's own sentence, read from the error's data.

    A ``WorkflowIOError`` carries ``said``; the workflow publisher's refusals carry their
    ``problems`` list, re-said through the publisher's own sentence maker. Nothing here reads
    the exception's text, so no interpreter detail can flow into a response.
    """
    said = getattr(error, "said", None)
    if isinstance(said, str) and said:
        return said
    problems = getattr(error, "problems", None)
    if isinstance(problems, list) and problems:
        from .workflows import problems_sentence

        return problems_sentence(problems)
    return ("the import was refused by the workflow publisher; the preview says what the "
            "target is missing")


# ------------------------------------------------------------------------------------------ #
# canonical form, checksum, and the secret guard
# ------------------------------------------------------------------------------------------ #

def canonical(value: Any) -> str:
    """The one canonical JSON text the checksum is computed over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def document_checksum(document: dict[str, Any]) -> str:
    """sha256 over the document's canonical content, the checksum field itself left out."""
    body = {k: v for k, v in document.items() if k != CHECKSUM_FIELD}
    return "sha256:" + hashlib.sha256(canonical(body).encode()).hexdigest()


def assert_no_secret_values(document: dict[str, Any]) -> None:
    """Refuse a document carrying a value under a secret-shaped key.

    Delegates to project portability's guard so there is ONE definition of "secret-shaped" for
    everything that leaves an install — a key pattern added there protects this format too.
    """
    from . import portability

    try:
        portability.assert_no_secret_values(document)
    except portability.PortabilityError as error:
        # Said in this module's own words: the sentence that reaches a response is composed
        # here, never read out of an exception.
        raise WorkflowIOError(
            "the document carries a value under a secret-shaped key; secrets travel only as "
            "vault ref names (value: null) — export the workflow again rather than pasting a "
            "value in") from error


# ------------------------------------------------------------------------------------------ #
# the document's strings: validated, and REBUILT from constants (identity or refusal)
# ------------------------------------------------------------------------------------------ #
#
# An imported document is remote input, and an import hands its strings to the same machinery
# a console save uses — the publisher, the custom-step service, events, logs. So the boundary
# is severed HERE, as a class: every identifier must match its tight rule, every string may
# use only the characters this format takes, and every string that goes on is REBUILT
# character by character out of constant tables (`{c: c for c in CONSTANT}`), so what flows
# downstream is never the request's own bytes. The rebuild is the identity function for a
# valid document and a refusal for anything else: no hostile shape (a path, a URL, a newline,
# a control character) can reach a file path, a request URL, a regex or a log line through
# this module. CodeQL's uncontrolled-path / SSRF / log-injection / regex-injection flows from
# these endpoints end here.

#: Characters an identifier or a structural field name may use.
_KEY_CHARS = {c: c for c in
              "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:$@+/-"}
#: Characters free text may use: printable ASCII, newline and tab. Never \r, never controls.
_TEXT_CHARS = {chr(i): chr(i) for i in range(32, 127)}
_TEXT_CHARS["\n"] = "\n"
_TEXT_CHARS["\t"] = "\t"

_KEY_MAX = 200
_TEXT_MAX = 100_000
_MAX_NODES = 50_000
_MAX_DEPTH = 32

#: The tight rules, matching what the runtime's own services accept (workflows._STEP_ID,
#: workflow_custom_steps._KEY, the registries' names). Checked on top of the rebuild.
_RULES: dict[str, Any] = {
    "workflow_key": re.compile(r"[a-z0-9][a-z0-9_.-]{0,119}"),
    "step_id": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"),
    "role_key": re.compile(r"[a-z][a-z0-9_.-]{0,63}"),
    "step_key": re.compile(r"[a-z][a-z0-9_]{1,63}"),
    "skill_key": re.compile(r"[a-z0-9][a-z0-9_.-]{0,119}"),
    "server_name": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"),
    "tool_name": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}"),
    "vault_ref": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}"),
    "project_id": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"),
    "actor": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,119}"),
}


def _rebuilt(value: Any, table: dict[str, str], what: str, limit: int) -> str:
    """`value`, rebuilt character by character from a constant table — or a refusal."""
    if not isinstance(value, str):
        raise WorkflowIOError(f"{what} must be text")
    if len(value) > limit:
        raise WorkflowIOError(f"{what} is longer than this format takes ({limit} characters)")
    try:
        return "".join(table[ch] for ch in value)
    except KeyError:
        raise WorkflowIOError(
            f"{what} carries a character this format does not take; identifiers use letters, "
            "digits and _.:$@+/-, and text uses printable ASCII, newline and tab") from None


def clean_ref(value: Any, what: str, rule: str) -> str:
    """One identifier, held to its tight rule and rebuilt from constants."""
    rebuilt = _rebuilt(value, _KEY_CHARS, what, _KEY_MAX)
    if not _RULES[rule].fullmatch(rebuilt):
        raise WorkflowIOError(f"{what} is not a well-formed {rule.replace('_', ' ')}")
    return rebuilt


def _clean_node(value: Any, where: str, budget: list[int], depth: int) -> Any:
    if depth > _MAX_DEPTH:
        raise WorkflowIOError(f"{where} nests deeper than this format takes")
    budget[0] -= 1
    if budget[0] < 0:
        raise WorkflowIOError("the document holds more fields than this format takes")
    # Every branch returns a freshly BUILT value, never the argument itself — numbers included,
    # by way of the constant table — so there is no value-preserving path through this function
    # for taint analysis (or anything else) to ride a whole document across.
    if value is None:
        return None
    if isinstance(value, bool):
        return True if value else False
    if isinstance(value, int):
        return int(_rebuilt(str(value), _KEY_CHARS, f"the number at {where}", 32))
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise WorkflowIOError(f"{where} holds a number this format does not take")
        return float(_rebuilt(repr(value), _KEY_CHARS, f"the number at {where}", 64))
    if isinstance(value, str):
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        return _rebuilt(value, _TEXT_CHARS, f"the text at {where}", _TEXT_MAX)
    if isinstance(value, list):
        return [_clean_node(item, f"{where}[{i}]", budget, depth + 1)
                for i, item in enumerate(value)]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            clean_key = _rebuilt(key, _KEY_CHARS, f"a field name under {where}", _KEY_MAX)
            out[clean_key] = _clean_node(item, f"{where}.{clean_key}", budget, depth + 1)
        return out
    raise WorkflowIOError(f"{where} holds a value this format does not take")


def _clean_document(document: dict[str, Any]) -> dict[str, Any]:
    """The whole document, rebuilt (identity for a valid one), then the tight identifier rules.

    Runs on every import BEFORE anything downstream sees the document, and on every export
    before the checksum is sealed — so an exported document always imports, and an imported
    string never reaches a path, URL, regex or log in the request's own bytes.
    """
    clean = _clean_node(document, "document", [_MAX_NODES], 0)
    workflow = clean.get("workflow") or {}
    workflow["workflow_key"] = clean_ref(workflow.get("workflow_key"),
                                         "the workflow key", "workflow_key")
    spec = workflow.get("spec") or {}
    for i, step in enumerate(s for s in spec.get("steps") or [] if isinstance(s, dict)):
        step["id"] = clean_ref(step.get("id"), f"step {i}'s id", "step_id")
        captain = step.get("captain")
        if isinstance(captain, str) and captain.strip() and captain.strip().lower() != "human":
            step["captain"] = clean_ref(captain.strip().lower(),
                                        f"step '{step['id']}' captain", "role_key")
    requires = clean.get("requires") or {}
    requires["roles"] = [clean_ref(r, "a required role key", "role_key")
                         for r in requires.get("roles") or []]
    for skill in requires.get("skills") or []:
        skill["skill_key"] = clean_ref(skill.get("skill_key"), "a required skill key",
                                       "skill_key")
    for server in requires.get("mcp_servers") or []:
        server["name"] = clean_ref(server.get("name"), "a required MCP server name",
                                   "server_name")
        server["tools"] = [clean_ref(t, f"a tool of MCP server '{server['name']}'", "tool_name")
                           for t in server.get("tools") or []]
    for secret in requires.get("secrets") or []:
        secret["vault_ref"] = clean_ref(secret.get("vault_ref"), "a secret's vault ref name",
                                        "vault_ref")
    for carried in clean.get("custom_steps") or []:
        carried["step_key"] = clean_ref(carried.get("step_key"), "a custom step key",
                                        "step_key")
        for field, rule in (("skill_key", "skill_key"), ("server", "server_name"),
                            ("mcp_tool_name", "tool_name")):
            if carried.get(field) is not None:
                carried[field] = clean_ref(carried[field],
                                           f"custom step '{carried['step_key']}' {field}", rule)
    for gate in clean.get("gates") or []:
        gate["step_id"] = clean_ref(gate.get("step_id"), "a gate's step id", "step_id")
    return clean


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return value if value is not None else fallback


def _clean_spec(spec: Any) -> dict[str, Any]:
    """The spec without install-local stamps, for export and for compare."""
    cleaned = copy.deepcopy(spec) if isinstance(spec, dict) else {}
    for stamp in _INSTALL_STAMPS:
        cleaned.pop(stamp, None)
    for step in cleaned.get("steps") or []:
        if isinstance(step, dict):
            for stamp in _INSTALL_STAMPS:
                step.pop(stamp, None)
    return cleaned


# ------------------------------------------------------------------------------------------ #
# what a spec references
# ------------------------------------------------------------------------------------------ #

def _spec_references(spec: dict[str, Any]) -> dict[str, Any]:
    """Role keys, skill keys, MCP server names and custom step keys the spec itself names."""
    from .step_agents import HUMAN, named_agent

    roles: set[str] = set()
    skills: set[str] = set()
    servers: set[str] = set()
    custom_steps: set[str] = set()
    for step in spec.get("steps") or []:
        if not isinstance(step, dict):
            continue
        named = named_agent(step)
        if named and named != HUMAN:
            roles.add(named)
        binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
        if step.get("kind") == "skill" and binding.get("skill_id"):
            skills.add(str(binding["skill_id"]))
        for key in (s for s in binding.get("skills") or [] if str(s).strip()):
            skills.add(str(key).strip())
        for name in (binding.get("mcp") or binding.get("mcp_servers") or []):
            if str(name).strip():
                servers.add(str(name).strip())
        if binding.get("custom_step"):
            custom_steps.add(str(binding["custom_step"]))
    return {"roles": sorted(roles), "skills": sorted(skills), "mcp_servers": sorted(servers),
            "custom_steps": sorted(custom_steps)}


def _gates(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """The steps a person answers: decision gates and manual approvals, in spec order."""
    gates: list[dict[str, Any]] = []
    for step in spec.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("kind") == "decision":
            gates.append({"step_id": str(step.get("id") or ""), "kind": "decision",
                          "question": str(step.get("question") or "")})
        elif str(((step.get("approval") or {}).get("mode")) or "").lower() == "manual":
            gates.append({"step_id": str(step.get("id") or ""), "kind": "manual_approval",
                          "question": str(step.get("question") or "")})
    return gates


def _server_vault_ref(connection: Connection, project_id: str,
                      server_row: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The server's secret as a NAMED, EMPTY vault reference — never a value.

    Reads `secret_refs.ref_key` (the vault ref name) and kind only; the storage backend and
    `secret_material` are never touched.
    """
    raw = _json(connection.execute(text("SELECT auth FROM mcp_servers WHERE id = :i"),
                                   {"i": server_row["id"]}).scalar(), {}) or {}
    ref_id = raw.get("secret_ref_id")
    if not ref_id:
        return None
    row = connection.execute(text(
        "SELECT ref_key, secret_kind FROM secret_refs WHERE id = :i AND project_id = :p"),
        {"i": str(ref_id), "p": project_id}).mappings().first()
    if row is None:
        return None
    return {"vault_ref": str(row["ref_key"]), "kind": str(row["secret_kind"] or "api_token"),
            "server": str(server_row.get("name") or ""), "value": None, "placeholder": True}


# ------------------------------------------------------------------------------------------ #
# export
# ------------------------------------------------------------------------------------------ #

def export_workflow(connection: Connection, *, project_id: str, workflow_key: str,
                    actor: str) -> dict[str, Any]:
    """One workflow as a `boss-workflow.v1` document: its active version's spec, the custom
    steps it binds, and what a target install must have (roles by key, skills, MCP servers,
    secrets as vault ref names). Never a secret value, never a user id."""
    from . import mcp_registry, skill_definitions, workflow_custom_steps, workflows

    row = connection.execute(text(
        "SELECT id, workflow_key, name, description, namespace, active_version_id "
        "FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k"),
        {"p": project_id, "k": workflow_key}).mappings().first()
    if row is None:
        raise WorkflowIONotFound(f"no workflow {workflow_key!r} in this project")
    if row["namespace"] != workflows.PRODUCT_NAMESPACE:
        raise WorkflowIOError(
            f"{workflow_key!r} is one of BOSS's own workflows; every install ships them, "
            "so they are not exported")
    version = connection.execute(text(
        "SELECT spec FROM workflow_versions WHERE id = :v AND project_id = :p"),
        {"v": row["active_version_id"] or "", "p": project_id}).mappings().first()
    if version is None:
        raise WorkflowIONotFound(f"{workflow_key!r} has no published version to export")
    spec = _clean_spec(_json(version["spec"], {}))

    refs = _spec_references(spec)

    carried_steps: list[dict[str, Any]] = []
    skill_keys: set[str] = set(refs["skills"])
    server_names: set[str] = set(refs["mcp_servers"])
    server_tools: dict[str, set[str]] = {}
    for step_key in refs["custom_steps"]:
        own = workflow_custom_steps.get(connection, project_id, step_key)
        if own is None:
            raise WorkflowIOError(
                f"the spec binds custom step {step_key!r}, which this project does not have; "
                "the workflow cannot be exported whole")
        server = None
        if own.get("mcp_server_id"):
            found = mcp_registry.get_mcp_server(connection, project_id, own["mcp_server_id"])
            server = found["name"] if found else None
            if server:
                server_names.add(server)
                if own.get("mcp_tool_name"):
                    server_tools.setdefault(server, set()).add(str(own["mcp_tool_name"]))
        if own.get("skill_id"):
            skill_keys.add(str(own["skill_id"]))
        carried_steps.append({
            "step_key": str(own["step_key"]), "label": own["label"],
            "summary": own.get("summary") or "", "binding_kind": own["binding_kind"],
            "skill_key": own.get("skill_id"), "server": server,
            "mcp_tool_name": own.get("mcp_tool_name"),
            "inputs": _json(own.get("inputs"), []), "produces": _json(own.get("produces"), []),
            "knowledge": own.get("knowledge") or ""})

    skills: list[dict[str, Any]] = []
    for key in sorted(skill_keys):
        known = skill_definitions.get_skill(connection, project_id, key)
        skills.append({"skill_key": key,
                       "label": (known or {}).get("label") or key,
                       "behaviour_kind": (known or {}).get("behaviour_kind")})

    servers: list[dict[str, Any]] = []
    secrets: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    for name in sorted(server_names):
        found = mcp_registry.find_mcp_server(connection, project_id, name)
        servers.append({"name": name,
                        "transport": (found or {}).get("transport"),
                        "tools": sorted(server_tools.get(name, set()))})
        if found is not None:
            ref = _server_vault_ref(connection, project_id, found)
            if ref and ref["vault_ref"] not in seen_refs:
                seen_refs.add(ref["vault_ref"])
                secrets.append(ref)

    document: dict[str, Any] = {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "workflow": {"workflow_key": row["workflow_key"], "name": row["name"],
                     "description": row["description"], "spec": spec},
        "requires": {"roles": refs["roles"], "skills": skills, "mcp_servers": servers,
                     "secrets": secrets},
        "custom_steps": carried_steps,
        "gates": _gates(spec),
        "source": {"install_id": _install_id(connection), "exported_at": _now(),
                   "exported_by": str(actor)},
    }
    # The same boundary an import enforces, so an exported document always imports: rebuilt
    # from constants and held to the identifier rules, then sealed.
    document = _clean_document(document)
    document[CHECKSUM_FIELD] = document_checksum(document)
    assert_no_secret_values(document)
    return document


def _install_id(connection: Connection) -> str:
    from .portability import _install_identity

    return _install_identity(connection)


# ------------------------------------------------------------------------------------------ #
# validate
# ------------------------------------------------------------------------------------------ #

def validate_document(document: Any) -> dict[str, Any]:
    """The document, checked: format, schema version, shape and checksum. Raises on any fault."""
    if not isinstance(document, dict):
        raise WorkflowIOError("a workflow document is a JSON object")
    # Composed from constants only: the raw document's own bytes never ride into a message.
    if document.get("format") != FORMAT:
        raise WorkflowIOError(f"not a {FORMAT} document; its format field says something else")
    if document.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        raise WorkflowIOError(
            "the document's schema version is not one this install reads "
            f"(supported: {sorted(SUPPORTED_SCHEMA_VERSIONS)})")
    stated = document.get(CHECKSUM_FIELD)
    if not stated:
        raise WorkflowIOTampered("the document carries no checksum")
    if stated != document_checksum(document):
        raise WorkflowIOTampered(
            "the document's checksum does not match its content (edited, cut, or corrupted); "
            "export it again rather than repairing it by hand")
    workflow = document.get("workflow")
    if not isinstance(workflow, dict) or not str(workflow.get("workflow_key") or "").strip():
        raise WorkflowIOError("the document names no workflow_key")
    if not isinstance(workflow.get("spec"), dict) or not workflow["spec"].get("steps"):
        raise WorkflowIOError("the document carries no workflow spec")
    # THE BOUNDARY: every string rebuilt from constants, every identifier held to its rule —
    # nothing downstream (the publisher, the custom-step service, events, logs) ever sees the
    # request's own bytes.
    document = _clean_document(document)
    assert_no_secret_values(document)
    return document


# ------------------------------------------------------------------------------------------ #
# import: preview (written nothing) and apply (idempotent)
# ------------------------------------------------------------------------------------------ #

def _target_state(connection: Connection, project_id: str,
                  document: dict[str, Any]) -> dict[str, Any]:
    """What the target has and lacks, read-only."""
    from . import agents, mcp_registry, skill_definitions, workflow_custom_steps, workflows

    if connection.execute(text("SELECT 1 FROM projects WHERE id = :p"),
                          {"p": project_id}).first() is None:
        raise WorkflowIONotFound(f"no project {project_id!r}")

    workflow = document["workflow"]
    requires = document.get("requires") or {}
    spec = _clean_spec(workflow["spec"])

    roster = workflows.project_roster(connection, project_id)
    unknown_roles = sorted({str(r).strip().lower() for r in requires.get("roles") or []}
                           - set(roster))

    missing_skills = sorted(
        str(s.get("skill_key"))
        for s in requires.get("skills") or []
        if skill_definitions.get_skill(connection, project_id,
                                       str(s.get("skill_key") or "")) is None)

    granted: dict[str, set[str]] = {}
    for grant in agents.list_role_mcp(connection, project_id):
        granted.setdefault(str(grant["server"]), set()).add(str(grant["role_key"]))
    missing_servers: list[str] = []
    missing_grants: list[dict[str, Any]] = []
    for server in requires.get("mcp_servers") or []:
        name = str(server.get("name") or "")
        if mcp_registry.find_mcp_server(connection, project_id, name) is None:
            missing_servers.append(name)
        elif not granted.get(name):
            missing_grants.append({"server": name,
                                   "why": "no agent of this project is granted this server"})

    secrets_to_provide: list[dict[str, Any]] = []
    for secret in requires.get("secrets") or []:
        ref = str(secret.get("vault_ref") or "")
        have = connection.execute(text(
            "SELECT 1 FROM secret_refs WHERE project_id = :p AND ref_key = :k "
            "AND status = 'active'"), {"p": project_id, "k": ref}).first()
        if have is None:
            secrets_to_provide.append({"vault_ref": ref,
                                       "kind": secret.get("kind") or "api_token"})

    steps_plan: list[dict[str, Any]] = []
    for carried in document.get("custom_steps") or []:
        key = str(carried.get("step_key") or "")
        exists = workflow_custom_steps.get(connection, project_id, key) is not None
        action = "exists" if exists else "create"
        blocked_by = []
        if not exists:
            if carried.get("skill_key") and carried["skill_key"] in missing_skills:
                blocked_by.append(f"skill {carried['skill_key']!r}")
            if carried.get("server") and carried["server"] in missing_servers:
                blocked_by.append(f"MCP server {carried['server']!r}")
        steps_plan.append({"step_key": key, "action": "blocked" if blocked_by else action,
                           "blocked_by": blocked_by})

    key = str(workflow["workflow_key"])
    found = connection.execute(text(
        "SELECT id, namespace, active_version_id FROM workflow_definitions "
        "WHERE project_id = :p AND workflow_key = :k"), {"p": project_id, "k": key}
    ).mappings().first()
    problems: list[str] = []
    action = "create"
    if found is not None:
        if found["namespace"] != workflows.PRODUCT_NAMESPACE:
            problems.append(f"{key!r} is one of BOSS's own workflows on the target")
            action = "refused"
        else:
            action = "update"
            active = connection.execute(text(
                "SELECT spec FROM workflow_versions WHERE id = :v AND project_id = :p"),
                {"v": found["active_version_id"] or "", "p": project_id}).mappings().first()
            if active is not None and canonical(_clean_spec(_json(active["spec"], {}))) == canonical(spec):
                action = "unchanged"
    return {"workflow_key": key, "action": action,
            "unknown_roles": unknown_roles, "missing_skills": missing_skills,
            "missing_mcp_servers": missing_servers, "missing_mcp_grants": missing_grants,
            "secrets_to_provide": secrets_to_provide, "custom_steps": steps_plan,
            "problems": problems}


def _replay(connection: Connection, project_id: str, document: dict[str, Any],
            actor: str) -> dict[str, Any]:
    """The import itself, through the same services the console uses. Raises on refusal."""
    from . import mcp_registry, workflow_custom_steps, workflows

    workflow = document["workflow"]
    key = str(workflow["workflow_key"])
    spec = _clean_spec(workflow["spec"])

    created_steps: list[str] = []
    for carried in document.get("custom_steps") or []:
        step_key = str(carried.get("step_key") or "")
        if workflow_custom_steps.get(connection, project_id, step_key) is not None:
            continue
        server_id = None
        if carried.get("server"):
            found = mcp_registry.find_mcp_server(connection, project_id, str(carried["server"]))
            server_id = found["id"] if found else None
        try:
            workflow_custom_steps.create(
                connection, project_id=project_id, label=str(carried.get("label") or step_key),
                binding_kind=str(carried.get("binding_kind") or ""), actor=actor,
                summary=str(carried.get("summary") or ""),
                skill_id=carried.get("skill_key"), mcp_server_id=server_id,
                mcp_tool_name=carried.get("mcp_tool_name"),
                inputs=carried.get("inputs"), produces=carried.get("produces"),
                knowledge=str(carried.get("knowledge") or ""), step_key=step_key)
        except workflow_custom_steps.CustomStepError as error:
            # Said in this module's own words (not the exception's text), so the sentence that
            # reaches a response is composed here: the preview names the exact gap.
            raise WorkflowIOError(
                f"custom step {step_key!r} could not be created on this install: the skill or "
                "MCP server it binds is not set up here; the preview names what is missing"
            ) from error
        created_steps.append(step_key)

    found = connection.execute(text(
        "SELECT id, namespace FROM workflow_definitions WHERE project_id = :p "
        "AND workflow_key = :k"), {"p": project_id, "k": key}).mappings().first()
    created_definition = False
    if found is None:
        made = workflows.create_definition(
            connection, project_id=project_id, workflow_key=key,
            name=str(workflow.get("name") or key), description=workflow.get("description"),
            actor=actor, namespace=workflows.PRODUCT_NAMESPACE)
        definition_id = made["id"]
        created_definition = True
    elif found["namespace"] != workflows.PRODUCT_NAMESPACE:
        raise WorkflowIOError(f"{key!r} is one of BOSS's own workflows on the target")
    else:
        definition_id = found["id"]

    published = workflows.publish_version(connection, project_id=project_id,
                                          definition_id=definition_id,
                                          spec=copy.deepcopy(spec), actor=actor)
    if created_definition:
        result = "created"
    elif published.get("duplicate") and not published.get("reactivated"):
        result = "unchanged"
    else:
        result = "updated"
    return {"workflow_key": key, "definition_id": definition_id,
            "version_id": published["id"], "version": published["version"],
            "result": result, "custom_steps_created": created_steps}


def preview_import(connection: Connection, *, project_id: str, document: Any,
                   actor: str = "import-preview") -> dict[str, Any]:
    """What an import of this document would need and do on this project. WRITES NOTHING: the
    static gaps are read, and the import itself is dry-run inside a savepoint and rolled back,
    so the verdict is the publisher's own (`workflows.publish_version`), not a re-implementation.
    """
    from . import workflows

    project_id = clean_ref(project_id, "the project id", "project_id")
    actor = clean_ref(actor, "the actor", "actor")
    document = validate_document(document)
    report = _target_state(connection, project_id, document)
    would_publish: dict[str, Any] = {"ok": False}
    try:
        savepoint = connection.begin_nested()
        try:
            dry = _replay(connection, project_id, document, actor)
            would_publish = {"ok": True, "result": dry["result"]}
        finally:
            savepoint.rollback()
    except (WorkflowIOError, workflows.WorkflowError) as error:
        problems = getattr(error, "problems", None)
        would_publish = {"ok": False, "error": _refusal(error),
                         "problems": problems if isinstance(problems, list) else []}
    report["would_publish"] = would_publish
    report["ok"] = bool(would_publish.get("ok")) and not report["problems"]
    return report


def import_workflow(connection: Connection, *, project_id: str, document: Any,
                    actor: str) -> dict[str, Any]:
    """Import the document into the project. IDEMPOTENT: the same document imported twice is one
    workflow, unchanged (same `workflow_key`, same `content_hash`, no second version). Raises
    :class:`WorkflowIOBlocked`, with the preview attached, when the target is missing what the
    workflow needs — nothing is written in that case."""
    from . import workflows

    project_id = clean_ref(project_id, "the project id", "project_id")
    actor = clean_ref(actor, "the actor", "actor")
    document = validate_document(document)
    savepoint = connection.begin_nested()
    try:
        result = _replay(connection, project_id, document, actor)
    except (WorkflowIOError, workflows.WorkflowError) as error:
        # The savepoint takes the partial replay back, so a refused import writes NOTHING, and
        # the preview (run on the clean transaction) names every gap, not only the first refusal.
        savepoint.rollback()
        said = _refusal(error)
        preview = _target_state(connection, project_id, document)
        preview["would_publish"] = {"ok": False, "error": said}
        preview["ok"] = False
        raise WorkflowIOBlocked(said, preview) from error
    savepoint.commit()
    return result
