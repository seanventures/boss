"""A skill as a thing an operator can author, attach and reuse.

WHY THIS EXISTS
---------------
`project_skills` recorded that a project MAY use a skill; it never said what the skill DOES.
Behaviour lived in a Python executor registered inside BOSS, so every capability a customer
wanted was a pull request against the product. That is the wrong boundary for the thing most
worth customising: the operator knows their house rules, their tooling and their accounts.

A skill authored here is attachable at both ends: `role_skills` for an agent (the grant the
runtime checks — see services/agents.py for the one agent model) and
`workflow_custom_steps.skill_id` for a step.

THE THREE BEHAVIOURS, AND WHY THERE ARE EXACTLY THREE
-----------------------------------------------------
* ``builtin`` — names an executor BOSS already ships. Keeps every existing skill working and
  lets one be given knowledge and a risk tier without touching its code.
* ``mcp_tool`` — anything reachable over a protocol BOSS already speaks. This is the answer for
  third-party accounts: an MCP server holds the integration, the skill names one of its tools.
* ``sandboxed_command`` — a declared command in an isolated sandbox. This is what makes ffmpeg,
  pandoc, ImageMagick and a hundred others authorable without writing Python.

An "integration" is deliberately not a fourth kind, for the reason `workflow_custom_steps`
already states: in BOSS a connection grants authority to a skill, it is not something you can
invoke on its own.

WHAT IS REFUSED, AND WHY IT IS REFUSED HERE
--------------------------------------------
A `sandboxed_command` is operator-authored code that runs. Left unconstrained it is remote code
execution with extra steps, so the constraints are structural rather than advisory: the image is
pinned by digest, the command is a template whose inputs are shell-quoted at build time and
never concatenated, the network is off unless declared, a timeout is mandatory, and the whole
kind refuses to execute at all unless the deployment has real isolation configured. It fails
closed with a sentence, which is the only acceptable behaviour for the alternative — running a
customer's command on the control plane's own host.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import re
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event, make_id

#: At or above this tier a step must be approved by a person. The same floor every capability
#: obeys — imported rather than restated so the two cannot drift.
from .workflow_capabilities import MANUAL_APPROVAL_RISK_FLOOR

BEHAVIOURS = ("builtin", "mcp_tool", "sandboxed_command", "agent_program", "guide")

#: The fifth behaviour (agent-loadout spec §4.6): a GUIDE. A SKILL.md playbook an operator
#: uploaded — it runs nothing, reaches no network and changes nothing. The agent always sees its
#: one-line summary; calling it returns the body. Progressive disclosure: a 10 KB playbook costs
#: tokens only when the agent decides it needs it. Risk is always 0 (Reads).
GUIDE_MAX_CHARS = 20_000

#: The fourth behaviour, and the only one no person authored.
#:
#: An agent writes a program mid-run to do something no skill it holds covers, and if it worked,
#: the workflow KEEPS it. The next run of that workflow is offered the program as a tool, so the
#: customer's second project reuses what the first one produced instead of paying a model to
#: rediscover it. That is the difference between an agent that improvises every time and one that
#: accumulates.
#:
#: It is not a `sandboxed_command` wearing a different name. That kind demands a digest-pinned
#: image because a person chose it; this one runs in the deployment's own container boundary,
#: which is the only place BOSS will run code it did not ship. It carries the risk tier of the
#: thing that wrote it, which is to say it needs a person until somebody says otherwise.
AGENT_PROGRAM_LANGUAGES = ("python", "bash", "sh")

#: A digest-pinned image. A floating tag means the thing that ran last week is not the thing
#: that runs today, which is not a sandbox, it is a moving target with a sandbox around it.
_DIGEST = re.compile(r"^[a-z0-9][\w./-]*@sha256:[0-9a-f]{64}$")
_KEY = re.compile(r"^[a-z][a-z0-9_]{2,48}$")


class SkillDefinitionError(ValueError):
    """Something the operator can fix, phrased for them."""


class SkillExistsError(SkillDefinitionError):
    """A create named a key that is already taken. Its own class so the API can answer 409."""


class SkillInUseError(SkillDefinitionError):
    """A delete would leave something pointing at nothing. The API answers 409."""


#: How a save says what it means. See save_skill.
SAVE_MODES = ("create", "update", "upsert")


def _clean(value: Any, field: str, *, limit: int = 400) -> str:
    text_value = str(value or "").strip()
    if not text_value:
        raise SkillDefinitionError(f"{field} is required.")
    return text_value[:limit]


def _whole_number(value: Any, default: int, field: str) -> int:
    """An integer field, refused with a sentence rather than escaping as a 500.

    `int("five minutes")` raised a bare ValueError, which the API's SkillDefinitionError handler
    did not catch, so a typo in a timeout came back as an Internal Server Error.
    """
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise SkillDefinitionError(f"{field} must be a whole number.")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise SkillDefinitionError(f"{field} must be a whole number — got {value!r}.") from None


def _named_list(raw: Any, field: str) -> list[dict[str, Any]]:
    """`inputs`/`produces` as [{name, required, description}] — names only, validated."""
    out: list[dict[str, Any]] = []
    for entry in raw or []:
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            raise SkillDefinitionError(f"each {field} entry must be a name or an object.")
        name = str(entry.get("name") or "").strip()
        if not _KEY.match(name):
            raise SkillDefinitionError(
                f"{field} name {name!r} must be lower_snake_case, 3-49 characters.")
        out.append({
            "name": name,
            "required": bool(entry.get("required", True)),
            "description": str(entry.get("description") or "").strip()[:200],
        })
    names = [e["name"] for e in out]
    if len(set(names)) != len(names):
        raise SkillDefinitionError(f"two {field} entries share a name.")
    return out


def validate_config(behaviour: str, config: dict[str, Any], inputs: Iterable[str]) -> dict[str, Any]:
    """The per-behaviour settings, checked before anything is stored.

    Rejecting at authoring time rather than at 2am in the middle of a run is the whole point of
    having a definition at all.
    """
    given = dict(config or {})
    if behaviour == "guide":
        # A guide has no settings: anything here would be a way to make it DO something.
        if given:
            raise SkillDefinitionError("a guide takes no config — it only explains.")
        return {}

    if behaviour == "builtin":
        return {"executor_id": _clean(given.get("executor_id"), "executor_id", limit=120)}

    if behaviour == "mcp_tool":
        return {
            "mcp_server_id": _clean(given.get("mcp_server_id"), "mcp_server_id", limit=64),
            "tool_name": _clean(given.get("tool_name"), "tool_name", limit=120),
        }

    if behaviour == "agent_program":
        language = str(given.get("language") or "python").strip().lower()
        if language not in AGENT_PROGRAM_LANGUAGES:
            raise SkillDefinitionError(
                f"language must be one of {', '.join(AGENT_PROGRAM_LANGUAGES)} — got "
                f"{language!r}.")
        source = str(given.get("source") or "")
        if not source.strip():
            raise SkillDefinitionError("source is required — the program to run.")
        if len(source) > 60_000:
            raise SkillDefinitionError(
                "the program is over 60,000 characters. Something that big is a repository, not "
                "a step.")
        timeout = _whole_number(given.get("timeout_seconds"), 60, "timeout_seconds")
        if not 5 <= timeout <= 300:
            raise SkillDefinitionError("timeout_seconds must be between 5 and 300.")
        return {
            "language": language,
            "source": source,
            "timeout_seconds": timeout,
            # PROVENANCE, because this is the one kind where "who wrote this" is not obvious from
            # the fact that it exists. An operator looking at a skill an agent invented needs to
            # know which agent, on which workflow, and on which run.
            "written_by": str(given.get("written_by") or "").strip()[:120],
            "written_for": str(given.get("written_for") or "").strip()[:120],
            "written_in_run": str(given.get("written_in_run") or "").strip()[:120],
        }

    # sandboxed_command
    image = _clean(given.get("image"), "image", limit=300)
    if not _DIGEST.match(image):
        raise SkillDefinitionError(
            "image must be pinned by digest, e.g. "
            "ghcr.io/acme/ffmpeg@sha256:<64 hex>. A floating tag means the thing that ran "
            "last week is not the thing that runs today.")
    command = _clean(given.get("command"), "command", limit=2000)
    # EVERY PLACEHOLDER MUST BE A DECLARED INPUT. A template referring to something the skill
    # never asks for fails at run time with an empty substitution — silently producing the wrong
    # output, which is worse than refusing.
    declared = set(inputs)
    used = set(re.findall(r"\{([a-z][a-z0-9_]*)\}", command))
    unknown = sorted(used - declared - {"workdir"})
    if unknown:
        raise SkillDefinitionError(
            f"the command uses {', '.join(unknown)}, which this skill does not take as input.")
    timeout = _whole_number(given.get("timeout_seconds"), 300, "timeout_seconds")
    if not 5 <= timeout <= 3600:
        raise SkillDefinitionError("timeout_seconds must be between 5 and 3600.")
    outputs = _named_list(given.get("outputs"), "outputs")
    local = _local_binaries(given.get("local_binaries"))
    return {
        **({"local_binaries": local} if local else {}),
        "image": image,
        "command": command,
        "timeout_seconds": timeout,
        # OFF UNLESS ASKED FOR. A command that can reach the internet can exfiltrate whatever
        # it was given, and most media work needs no network at all.
        "network": bool(given.get("network", False)),
        "outputs": outputs,
        # A NON-ZERO EXIT FAILS THE STEP (BOSSAPP-1139). The executor returned
        # `exit_code` and the workflow runner read only the invocation's own status, so a
        # validator that exited 1 — "violations found", the one thing it exists to say — went
        # green and the run carried on to deploy. ON for every skill authored from here; a
        # skill that reports through its output instead sets it off. Skills authored before
        # the flag existed were given an explicit `false` by the schema (db/schema.sql), so
        # nothing changed under a running workflow.
        "fail_on_exit": as_flag(given.get("fail_on_exit"), default=True),
    }


#: How many worker paths one skill may declare it runs under local_fenced.
MAX_LOCAL_BINARIES = 16


def _local_binaries(value: Any) -> list[str]:
    """`local_binaries` (BOSSAPP-1170): absolute worker paths — a CLI's file or its install
    directory — the command runs when the skill executes under `local_fenced`, where the
    pinned image is not used. Checked against the operator's BOSS_LOCAL_FENCED_BINARIES at run
    time (local_fenced.check_local_binaries); here only their shape."""
    import posixpath

    if value in (None, "", []):
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or len(items) > MAX_LOCAL_BINARIES:
        raise SkillDefinitionError(
            f"local_binaries is a list of at most {MAX_LOCAL_BINARIES} absolute paths.")
    out: list[str] = []
    for raw in items:
        path = str(raw or "").strip()
        norm = posixpath.normpath(path) if path else ""
        if not norm.startswith("/") or norm == "/" or ".." in path.split("/") or len(norm) > 300:
            raise SkillDefinitionError(
                f"local_binaries entry {raw!r} must be an absolute path on the worker, e.g. "
                "/opt/northgate/gwlint.")
        if norm not in out:
            out.append(norm)
    return out


def as_flag(value: Any, *, default: bool) -> bool:
    """A boolean the author may have written as a string ("false", "0", "no")."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def fails_on_exit(skill: Optional[Mapping[str, Any]]) -> bool:
    """Whether this authored skill's non-zero exit code is a failed step.

    Read from the stored config, so a definition saved before the flag existed (and given its
    explicit `false` by the schema) keeps today's behaviour, and one that has never been through
    either — a row written by hand — is treated as the author of a new skill would expect."""
    if not skill:
        return False
    config = skill.get("config") if isinstance(skill, Mapping) else None
    if not isinstance(config, Mapping):
        return False
    return as_flag(config.get("fail_on_exit"), default=True)


def _row(row: Any) -> dict[str, Any]:
    def loads(value: Any, fallback: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return fallback
        return value if value is not None else fallback

    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "skill_key": row["skill_key"],
        "label": row["label"],
        "summary": row["summary"],
        "behaviour_kind": row["behaviour_kind"],
        "knowledge": row["knowledge"],
        "inputs": loads(row["inputs"], []),
        "produces": loads(row["produces"], []),
        "config": loads(row["config"], {}),
        "risk_tier": int(row["risk_tier"]),
        "trusted": bool(row["trusted"]),
        "enabled": bool(row["enabled"]),
        "requires_approval": int(row["risk_tier"]) >= MANUAL_APPROVAL_RISK_FLOOR,
        "created_by": row["created_by"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


def list_skills(
    connection: Connection, project_id: str, *, limit: int = 200,
    with_references: bool = False,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            "SELECT * FROM skill_definitions WHERE project_id = :p "
            "ORDER BY enabled DESC, skill_key LIMIT :lim"
        ),
        {"p": project_id, "lim": int(limit)},
    ).mappings().all()
    items = [_row(r) for r in rows]
    if with_references and items:
        # One read for the whole page. The Skills page shows each skill's uses beside its
        # Delete button, so the operator knows before pressing it what deleting would break.
        refs = _references_by_key(connection, project_id)
        for item in items:
            item["references"] = refs.get(item["skill_key"], _no_references())
    return items


def _no_references() -> dict[str, list]:
    return {"custom_steps": [], "agents": [], "workflows": []}


def _references_by_key(connection: Connection, project_id: str) -> dict[str, dict[str, list]]:
    refs: dict[str, dict[str, list]] = {}
    for row in connection.execute(
        text("SELECT skill_id, step_key, label, enabled FROM workflow_custom_steps "
             "WHERE project_id = :p AND binding_kind = 'skill' ORDER BY step_key"),
        {"p": project_id},
    ).mappings().all():
        refs.setdefault(str(row["skill_id"]), _no_references())[
            "custom_steps"].append({"step_key": row["step_key"], "label": row["label"],
                                    "enabled": bool(row["enabled"])})
    for row in connection.execute(
        text("SELECT skill_id, role_key FROM role_skills WHERE project_id = :p "
             "ORDER BY role_key"),
        {"p": project_id},
    ).mappings().all():
        refs.setdefault(str(row["skill_id"]), _no_references())[
            "agents"].append(str(row["role_key"]))
    # A WORKFLOW THAT BINDS THE SKILL DIRECTLY, with a `kind: skill` step
    # (workflows._validate_bindings reads binding.skill_id). Round-1 review: the check read
    # custom steps and agents only, so deleting a skill bound this way passed and the workflow
    # then failed at its next publish or run. Read from each live workflow's ACTIVE version —
    # the one a run would start from; a retired definition starts nothing.
    for row in connection.execute(
        text("SELECT DISTINCT step->'binding'->>'skill_id' AS skill_id, d.workflow_key, d.name "
             "FROM workflow_definitions d "
             "JOIN workflow_versions v ON v.id = d.active_version_id "
             "CROSS JOIN LATERAL jsonb_array_elements("
             "  CASE WHEN jsonb_typeof(v.spec->'steps') = 'array' THEN v.spec->'steps' "
             "  ELSE '[]'::jsonb END) AS step "
             "WHERE d.project_id = :p AND d.status <> 'retired' AND step->>'kind' = 'skill' "
             "ORDER BY d.workflow_key"),
        {"p": project_id},
    ).mappings().all():
        if not row["skill_id"]:
            continue
        refs.setdefault(str(row["skill_id"]), _no_references())[
            "workflows"].append({"workflow_key": str(row["workflow_key"]),
                                 "name": str(row["name"] or row["workflow_key"])})
    return refs


def skill_references(connection: Connection, project_id: str, skill_key: str) -> dict[str, list]:
    """What points at one skill: the custom steps that run it, the workflows whose steps bind
    it directly (`kind: skill`), and the agents that hold it."""
    return _references_by_key(connection, project_id).get(
        skill_key, _no_references())


def count_authored(connection: Connection) -> int:
    """How many skills operators authored, across the install (Improve BOSS's anonymous count:
    a number, never a name). The store's owner counts its own rows."""
    return int(connection.execute(text("SELECT COUNT(*) FROM skill_definitions")).scalar() or 0)


def get_skill(connection: Connection, project_id: str, skill_key: str) -> Optional[dict[str, Any]]:
    row = connection.execute(
        text("SELECT * FROM skill_definitions WHERE project_id = :p AND skill_key = :k"),
        {"p": project_id, "k": skill_key},
    ).mappings().first()
    return _row(row) if row else None


def _shadows_a_builtin(connection: Connection, project_id: str, skill_key: str) -> bool:
    """Would authoring this key hide a skill BOSS ships?

    Asked of the entitlements catalogue rather than project_skills: a shipped skill needs no
    row there to exist, which is the same mistake `_skill_exists` was first written with.
    """
    try:
        from ..config import get_settings
        from .entitlements import EntitlementBrokerService

        # include_authored=False: the catalogue now carries authored skills too, and asking it
        # with them in would refuse every EDIT of an authored skill as shadowing itself.
        catalogue = EntitlementBrokerService(get_settings()).list_skills(
            project_id, connection=connection, include_authored=False)
        return any(str(item.get("id")) == skill_key for item in catalogue)
    except Exception:  # noqa: BLE001
        # A catalogue that cannot be read must not block authoring — the collision is rare and
        # the refusal would be unexplainable.
        return False


def _resolve_mcp_binding(
    connection: Connection, project_id: str, config: dict[str, Any],
) -> dict[str, Any]:
    """Point an mcp_tool skill at a server that EXISTS, and at a tool it has, when that is known.

    The form used to ask for a free-text "MCP server id" that no screen displayed, and nothing
    checked it — so a typo saved fine and the skill failed on its first run with a lookup
    error. The server may be named by id or by name (what an operator and a chat model actually
    know); the stored value is always the id, because names can be edited.

    The tool is checked against the server's last-seen tool list only when the server was
    reachable at that check. A server that has never been reached says nothing about its tools,
    and refusing then would make an mcp_tool skill impossible to author before its server is up.
    """
    wanted = str(config.get("mcp_server_id") or "").strip()
    rows = connection.execute(
        text("SELECT id, name, reachable, tools FROM mcp_servers WHERE project_id = :p "
             "ORDER BY name"),
        {"p": project_id},
    ).mappings().all()
    server = next((r for r in rows if r["id"] == wanted), None) or next(
        (r for r in rows if str(r["name"]).strip().lower() == wanted.lower()), None)
    if server is None:
        known = ", ".join(f"{r['name']} ({r['id']})" for r in rows) or "none registered yet"
        raise SkillDefinitionError(
            f"there is no MCP server {wanted!r} in this project. Registered servers: {known}. "
            "Register the server on the Skills and MCP page first.")
    tool_name = str(config.get("tool_name") or "").strip()
    tools = server["tools"] if isinstance(server["tools"], list) else []
    names = [str(t.get("name")) for t in tools if isinstance(t, dict) and t.get("name")]
    if server["reachable"] is True and names and tool_name not in names:
        raise SkillDefinitionError(
            f"MCP server '{server['name']}' has no tool {tool_name!r}. Its tools are: "
            f"{', '.join(sorted(names))}.")
    return {**config, "mcp_server_id": str(server["id"]), "tool_name": tool_name}


def prepare_skill(
    connection: Connection,
    *,
    project_id: str,
    skill_key: str,
    label: str,
    behaviour_kind: str,
    summary: str = "",
    knowledge: str = "",
    inputs: Any = (),
    produces: Any = (),
    config: Optional[dict[str, Any]] = None,
    risk_tier: int = 1,
    mode: str = "upsert",
) -> dict[str, Any]:
    """Every check save_skill makes, and the content it would write — writing nothing.

    Split out of save_skill so an agent's draft can be validated and shown as a diff WITHOUT a
    row being written (BOSSAPP-843: the draft used to be stored, disabled, before anyone agreed).
    Returns {skill_key, label, summary, behaviour_kind, knowledge, inputs, produces, config,
    risk_tier, exists}.
    """
    key = str(skill_key or "").strip().lower()
    if not _KEY.match(key):
        raise SkillDefinitionError(
            "skill_key must be lower_snake_case, 3-49 characters — it is an identifier other "
            "objects point at, so it has to be stable and typeable.")
    behaviour = str(behaviour_kind or "").strip().lower()
    if behaviour not in BEHAVIOURS:
        raise SkillDefinitionError(f"behaviour_kind must be one of: {', '.join(BEHAVIOURS)}.")
    intent = str(mode or "upsert").strip().lower()
    if intent not in SAVE_MODES:
        raise SkillDefinitionError(f"mode must be one of: {', '.join(SAVE_MODES)}.")
    exists = connection.execute(
        text("SELECT 1 FROM skill_definitions WHERE project_id = :p AND skill_key = :k"),
        {"p": project_id, "k": key},
    ).first() is not None
    if intent == "create" and exists:
        raise SkillExistsError(
            f"a skill called {key!r} already exists in this project. Open it with Edit to "
            "change it, or pick another key for the new one.")
    if intent == "update" and not exists:
        raise SkillDefinitionError(
            f"there is no skill {key!r} to update in this project — it may have been deleted. "
            "Save it as a new skill instead.")

    # AN AUTHORED SKILL MAY NOT TAKE A BUILT-IN'S NAME.
    #
    # `get_skill` reads skill_definitions and is consulted first everywhere, so a project skill
    # sharing a key with one BOSS ships makes the built-in UNREACHABLE — and silently. A real
    # case: an authored `publish_youtube` (tier 3, untrusted, pointing at an MCP server that
    # did not exist) shadowed the shipped one, so every workflow naming publish_youtube failed
    # validation with "only a reviewed skill can be given that much reach" — about a skill that
    # IS reviewed and ships with the product. It cost two debugging passes and looked, from the
    # outside, like the agent being unable to create a workflow.
    #
    # Refused at authoring time, where the operator can pick another name, rather than
    # discovered later as an unexplainable refusal.
    if _shadows_a_builtin(connection, project_id, key):
        raise SkillDefinitionError(
            f"{key!r} is the name of a skill BOSS already ships. Pick another key — an "
            "authored skill with a built-in's name hides the built-in everywhere, and nothing "
            "downstream can tell which one it was supposed to run.")
    tier = _whole_number(risk_tier, 1, "risk_tier")
    if not 0 <= tier <= 3:
        raise SkillDefinitionError("risk_tier must be between 0 and 3.")
    parsed_inputs = _named_list(inputs, "inputs")
    parsed_produces = _named_list(produces, "produces")
    if behaviour == "guide":
        # A GUIDE ONLY EXPLAINS: tier 0, nothing in, nothing out, and its body is checked by
        # the same lint as an agent's instructions — it reaches the model as a tool result.
        from .agent_instructions import lint_instructions, normalise

        tier, parsed_inputs, parsed_produces = 0, [], []
        knowledge = normalise(knowledge)
        if not knowledge.strip():
            raise SkillDefinitionError("a guide needs its text — the knowledge is the guide.")
        if len(knowledge) > GUIDE_MAX_CHARS:
            raise SkillDefinitionError(
                f"a guide is at most {GUIDE_MAX_CHARS:,} characters.")
        problems, _ = lint_instructions(knowledge)
        if problems:
            raise SkillDefinitionError(
                f"{problems[0]['message']} (line {problems[0]['line']}).")
    config = dict(config or {})
    if behaviour == "sandboxed_command" and "fail_on_exit" not in config and exists:
        # AN EDIT KEEPS WHAT IS STORED. A form or a script that does not send the flag must not
        # turn a backfilled `false` into the new-skill default `true` (BOSSAPP-1139 review).
        stored = connection.execute(
            text("SELECT config->'fail_on_exit' FROM skill_definitions "
                 "WHERE project_id = :p AND skill_key = :k"),
            {"p": project_id, "k": key}).scalar()
        config["fail_on_exit"] = False if stored is None else stored
    parsed_config = validate_config(behaviour, config,
                                    [entry["name"] for entry in parsed_inputs])
    if behaviour == "mcp_tool":
        parsed_config = _resolve_mcp_binding(connection, project_id, parsed_config)
    # A sandboxed command's declared outputs ARE what it produces; asking an operator to list
    # the same names twice is a way to have them disagree.
    if behaviour == "sandboxed_command" and not parsed_produces:
        parsed_produces = parsed_config.get("outputs") or []
    return {
        "skill_key": key, "label": _clean(label, "label", limit=120),
        "summary": str(summary or "").strip()[:400], "behaviour_kind": behaviour,
        "knowledge": str(knowledge or "")[:20000], "inputs": parsed_inputs,
        "produces": parsed_produces, "config": parsed_config, "risk_tier": tier,
        "exists": exists,
    }


#: Who a write came from (skill_versions.author_kind). `agent` writes need a consent (843).
ORIGINS = ("person", "agent", "system", "sync")


def is_agent_actor(connection: Connection, project_id: str, actor: Optional[str]) -> bool:
    """Is `actor` an agent rather than a person or the platform?

    `agent:…` principals, and any key that names an agent (a role) on this project and is not a
    person by agent_identity.is_person — so an agent acting under its role name ("video_editor",
    "cto") counts, while the console operator, a user principal and the system seeds do not.
    """
    from .agent_identity import _SYSTEM_ACTORS, CONSOLE_OPERATOR, is_person

    value = str(actor or "").strip()
    if not value or value in _SYSTEM_ACTORS or value == CONSOLE_OPERATOR:
        return False
    if value.startswith("agent:"):
        return True
    if value.startswith("usr_"):
        return False
    is_role = connection.execute(
        text("SELECT 1 FROM roles WHERE project_id = :p AND role_key = :r LIMIT 1"),
        {"p": project_id, "r": value}).first() is not None
    return is_role and not is_person(value, connection, project_id)


def _origin_of(connection: Connection, project_id: str, actor: Optional[str]) -> str:
    from .agent_identity import _SYSTEM_ACTORS

    if is_agent_actor(connection, project_id, actor):
        return "agent"
    return "system" if str(actor or "").strip() in _SYSTEM_ACTORS else "person"


def save_skill(
    connection: Connection,
    *,
    project_id: str,
    actor: str,
    skill_key: str,
    label: str,
    behaviour_kind: str,
    summary: str = "",
    knowledge: str = "",
    inputs: Any = (),
    produces: Any = (),
    config: Optional[dict[str, Any]] = None,
    risk_tier: int = 1,
    trusted: bool = False,
    enabled: bool = True,
    mode: str = "upsert",
    origin: Optional[str] = None,
    version_note: str = "",
    restored_from: Optional[str] = None,
    files: Optional[dict[str, Any]] = None,
    require_consent: bool = False,
) -> dict[str, Any]:
    """Create or replace one skill — THE ONE WRITER of a skill's content.

    `mode` says which the caller MEANT, because the two look identical on the wire and are not:
    ``create`` refuses a key that already exists, ``update`` refuses one that does not, and
    ``upsert`` (the original behaviour, kept for scripts that rely on it) does either.

    WHY THE DISTINCTION. The Skills page's form header switched to "Edit <key> by hand" as soon
    as a key was typed, and saving silently replaced whatever skill already had that key — an
    operator writing a new skill whose key happened to match an old one overwrote the old one,
    knowledge body and all, with no warning. Creating and editing are different intentions and
    the store now asks which one it is being given.

    EVERY SAVE IS A VERSION (BOSSAPP-842): skill_versions.record runs after the write, in the
    same transaction. EVERY AGENT SAVE IS CONSENTED (BOSSAPP-843): when `origin` is ``agent``
    (given, or inferred from the actor by is_agent_actor) the write happens only by consuming an
    approved change_consent whose diff hash equals the hash of THIS write; otherwise
    change_consent.ConsentRequired is raised and nothing is written.
    """
    prepared = prepare_skill(
        connection, project_id=project_id, skill_key=skill_key, label=label,
        behaviour_kind=behaviour_kind, summary=summary, knowledge=knowledge, inputs=inputs,
        produces=produces, config=config, risk_tier=risk_tier, mode=mode)
    key = prepared["skill_key"]
    behaviour = prepared["behaviour_kind"]
    tier = prepared["risk_tier"]
    who = origin if origin in ORIGINS else _origin_of(connection, project_id, actor)
    from . import change_consent, skill_policy, skill_versions

    # THE ORG'S SKILL-ACCESS RULES (BOSSAPP-890): checked before anything is spent or written.
    # No rule allows, so an install without rules saves exactly as before.
    skill_policy.check(
        connection, project_id, action="edit" if prepared["exists"] else "create",
        skill_key=key, risk_tier=tier, actor=actor,
        actor_kind="agent" if who == "agent" else "person",
        role_key=(str(actor or "").removeprefix("agent:").lower() if who == "agent" else None))

    consent_id = None
    if who == "agent" or require_consent:
        before = get_skill(connection, project_id, key)
        base = skill_versions.content_hash(before) if before else ""
        digest = change_consent.diff_hash("skill", key, base, skill_versions.snapshot(prepared))
        consent_id = change_consent.consume(connection, project_id=project_id,
                                            subject_kind="skill", subject_key=key,
                                            digest=digest)
        if consent_id is None:
            raise change_consent.ConsentRequired(
                f"{actor} cannot change skill {key!r} by itself: an agent's change to a skill is "
                "written only after a person approves exactly that change. Propose it with "
                "draft_skill — the person sees the diff and approves it.")
    if prepared["exists"]:
        # A SKILL FROM BEFORE HISTORY gets its old content as v1 first, so the first edit after
        # an upgrade can still be undone.
        existing = get_skill(connection, project_id, key)
        if existing is not None and skill_versions.current(connection, project_id, key) is None:
            skill_versions.record(connection, project_id=project_id, skill=existing,
                                  author_kind="system", author_id=existing["created_by"],
                                  source_note="as it was before version history")

    row = connection.execute(
        text(
            """
            INSERT INTO skill_definitions (
                id, project_id, skill_key, label, summary, behaviour_kind, knowledge,
                inputs, produces, config, risk_tier, trusted, enabled, created_by
            ) VALUES (
                :id, :p, :k, :label, :summary, :behaviour, :knowledge,
                CAST(:inputs AS JSONB), CAST(:produces AS JSONB), CAST(:config AS JSONB),
                :tier, :trusted, :enabled, :actor
            )
            ON CONFLICT (project_id, skill_key) DO UPDATE SET
                label = EXCLUDED.label, summary = EXCLUDED.summary,
                behaviour_kind = EXCLUDED.behaviour_kind, knowledge = EXCLUDED.knowledge,
                inputs = EXCLUDED.inputs, produces = EXCLUDED.produces,
                config = EXCLUDED.config, risk_tier = EXCLUDED.risk_tier,
                trusted = EXCLUDED.trusted, enabled = EXCLUDED.enabled,
                updated_at = now()
            RETURNING *
            """
        ),
        {"id": make_id("skd"), "p": project_id, "k": key, "label": prepared["label"],
         "summary": prepared["summary"], "behaviour": behaviour,
         "knowledge": prepared["knowledge"],
         "inputs": json.dumps(prepared["inputs"]), "produces": json.dumps(prepared["produces"]),
         "config": json.dumps(prepared["config"]), "tier": tier, "trusted": bool(trusted),
         "enabled": bool(enabled), "actor": actor},
    ).mappings().one()
    item = _row(row)
    note = version_note or ("approved agent change" if consent_id else "")
    version = skill_versions.record(
        connection, project_id=project_id, skill=item, author_kind=who, author_id=actor,
        source_note=note + (f" (consent {consent_id})" if consent_id else ""),
        files=files, restored_from=restored_from)
    current = version or skill_versions.current(connection, project_id, key)
    item["version_id"] = current["id"] if current else None
    item["version_no"] = current["version_no"] if current else None
    # WHAT WAS AUTHORED, never the knowledge body — it can hold a customer's internal doc.
    emit_event(connection, project_id, "skill.authored", actor, "skill_definition", item["id"],
               {"skill_key": key, "behaviour": behaviour, "risk_tier": tier,
                "trusted": bool(trusted), "version_no": item["version_no"], "origin": who})
    return item


_DIFF_FIELDS = ("label", "summary", "behaviour_kind", "knowledge", "risk_tier",
                "config", "inputs", "produces")


def _brief(value: Any) -> str:
    shown = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    shown = " ".join(str(shown).split())
    if len(shown) > 500:
        return shown[:500] + "…"
    return shown


def _skill_diff(before: Optional[dict[str, Any]], after: dict[str, Any]) -> str:
    """The change a person is asked to approve, in the decision question so the card shows it."""
    lines = [f"skill {after['skill_key']}"]
    for field in _DIFF_FIELDS:
        new = after.get(field)
        if before is None:
            lines.append(f"+ {field}: {_brief(new)}")
            continue
        old = before.get(field)
        if old != new:
            lines.append(f"- {field}: {_brief(old)}")
            lines.append(f"+ {field}: {_brief(new)}")
    return "\n".join(lines)


def propose_change(
    connection: Connection,
    *,
    project_id: str,
    actor: str,
    prepared: dict[str, Any],
    mode: str,
    reason: str = "skill_draft",
    files: Optional[dict[str, Any]] = None,
    meta: Optional[dict[str, Any]] = None,
    note: str = "",
) -> dict[str, Any]:
    """Park a change to a skill as a diff-bound consent + the decision a person answers.

    Writes NO skill row. The decision's question carries the field diff; the consent carries the
    hash of (base content, proposed content) that save_skill will check at the write."""
    from . import change_consent, skill_versions

    key = prepared["skill_key"]
    before = get_skill(connection, project_id, key)
    if mode == "create" and before is None:
        waiting = change_consent.pending(connection, project_id, "skill", key)
        if waiting:
            raise SkillExistsError(
                f"a draft of {key!r} already exists and is waiting for a person to approve it "
                f"(decision {waiting[0]['decision_id']}). Wait for that answer, or draft an "
                "update once it is approved.")
    proposed = skill_versions.snapshot(prepared)
    base = skill_versions.content_hash(before) if before else ""
    diff = _skill_diff(before, {**proposed, "skill_key": key})
    full = skill_versions.diff_text(skill_versions.snapshot(before) if before else None,
                                    proposed, before_name="current", after_name="proposed")
    question = (f"{'Change' if before else 'Create'} skill "
                f"{proposed.get('label') or _key_words(key)}?\n\n{diff}")
    trusted = bool(before["trusted"]) if before else False
    opened = change_consent.request(
        connection, project_id=project_id, subject_kind="skill", subject_key=key,
        base_hash=base, proposed=proposed, diff=full or diff, requested_by=actor,
        question=question, action="activate_authored_skill",
        # WHO ASKED, on the card itself: separation_of_duties.requesters reads it, so the person
        # who asked for a skill change never also approves it (an agent asking is no conflict).
        recommendation={"skill_key": key, "mode": mode, "requested_by": actor,
                        "diff": diff, "unified_diff": full,
                        "proposed": {**proposed, "skill_key": key, "trusted": trusted},
                        **({"note": note} if note else {})},
        reason=reason, risk_tier=int(proposed["risk_tier"]),
        meta={**(meta or {}), "files": files or {}, "trusted": trusted,
              **({"note": note} if note else {})})
    return {
        "status": "pending",
        "skill_key": key,
        "behaviour_kind": proposed["behaviour_kind"],
        "risk_tier": proposed["risk_tier"],
        "decision_id": opened["decision_id"],
        "consent_id": opened["consent_id"],
        "diff_hash": opened["diff_hash"],
        "diff": diff,
        "next": "Nothing is written until a person approves this exact change.",
    }


def draft_for_approval(
    connection: Connection,
    *,
    project_id: str,
    actor: str,
    skill_key: str,
    label: str,
    behaviour_kind: str,
    summary: str = "",
    knowledge: str = "",
    inputs: Any = (),
    produces: Any = (),
    config: Optional[dict[str, Any]] = None,
    risk_tier: int = 1,
    mode: str = "create",
) -> dict[str, Any]:
    """An agent draft is not a usable skill, and it is not a row either (BOSSAPP-843).

    The draft is validated by every rule save_skill applies (prepare_skill) and parked as a
    diff-bound change_consent with its decision. Approving that decision is what writes the skill
    — the exact content shown, onto the exact content it was drafted against."""
    intent = str(mode or "create").strip().lower()
    if intent == "upsert":
        intent = "update" if get_skill(connection, project_id,
                                       str(skill_key or "").strip().lower()) else "create"
    if intent not in ("create", "update"):
        raise SkillDefinitionError("mode must be create or update.")
    prepared = prepare_skill(
        connection, project_id=project_id, skill_key=skill_key, label=label,
        behaviour_kind=behaviour_kind, summary=summary, knowledge=knowledge, inputs=inputs,
        produces=produces, config=config or {}, risk_tier=risk_tier, mode=intent)
    # REFUSED NOW, NOT AT APPROVAL (BOSSAPP-890): a draft the skill-access policy forbids never
    # becomes a card a person approves only to see it refused.
    from . import skill_policy

    skill_policy.check(connection, project_id, action="edit" if prepared["exists"] else "create",
                       skill_key=prepared["skill_key"], risk_tier=prepared["risk_tier"],
                       actor=actor, actor_kind="agent",
                       role_key=str(actor or "").removeprefix("agent:").lower() or None)
    return propose_change(connection, project_id=project_id, actor=actor, prepared=prepared,
                          mode=intent)


class ConsentStale(SkillDefinitionError):
    """An approved draft whose base moved (or whose proposal changed) since it was shown."""


def activate_authored_skill(
    connection: Connection, decision: dict[str, Any], actor: str,
) -> dict[str, Any]:
    """Write the draft the decision showed, enabled. Called only when that decision is approved.

    With a change_consent (every draft since 843): the consent is approved, then save_skill
    writes as the drafting agent and consumes it by hash — a skill changed since the draft makes
    the hash differ and the write refuses (ConsentStale), so a person never approves one diff
    and gets another. A decision that predates 843 has no consent; the approving person's answer
    to the content it shows is written as theirs."""
    from . import change_consent

    rec = decision.get("recommendation") or {}
    if isinstance(rec, str):
        rec = json.loads(rec)
    proposed = rec.get("proposed") if isinstance(rec, dict) else None
    if not isinstance(proposed, dict):
        raise SkillDefinitionError("this decision has no skill draft to activate.")
    consent = change_consent.approve_for_decision(connection, str(decision["id"]), actor)
    if consent is not None:
        meta = (consent["proposed"] or {}).get("_meta") or {}
        content = {k: v for k, v in consent["proposed"].items() if k != "_meta"}
        try:
            saved = save_skill(
                connection, project_id=str(decision["project_id"]),
                actor=consent["requested_by"] or actor,
                skill_key=consent["subject_key"],
                label=str(content.get("label") or ""),
                behaviour_kind=str(content.get("behaviour_kind") or ""),
                summary=str(content.get("summary") or ""),
                knowledge=str(content.get("knowledge") or ""),
                inputs=content.get("inputs") or [], produces=content.get("produces") or [],
                config=content.get("config") or {}, risk_tier=content.get("risk_tier", 1),
                trusted=bool(meta.get("trusted", False)), enabled=True, mode="upsert",
                origin="sync" if meta.get("source_id") else "agent",
                version_note=(f"{meta.get('note') or 'drafted by ' + consent['requested_by']}"
                              f", approved by {actor}"),
                files=meta.get("files") or None,
                require_consent=True)
        except change_consent.ConsentRequired as error:
            raise ConsentStale(
                f"skill {consent['subject_key']!r} changed after this draft was made, so this "
                "is no longer the change you are looking at. Reject it and ask for a new draft."
            ) from error
        if meta.get("source_id"):
            from .skill_sources import mark_applied

            mark_applied(connection, str(meta["source_id"]), str(meta.get("upstream_sha") or ""))
        return saved
    return save_skill(
        connection,
        project_id=str(decision["project_id"]),
        actor=actor,
        skill_key=str(proposed.get("skill_key") or ""),
        label=str(proposed.get("label") or ""),
        behaviour_kind=str(proposed.get("behaviour_kind") or ""),
        summary=str(proposed.get("summary") or ""),
        knowledge=str(proposed.get("knowledge") or ""),
        inputs=proposed.get("inputs") or [],
        produces=proposed.get("produces") or [],
        config=proposed.get("config") or {},
        risk_tier=proposed.get("risk_tier", 1),
        trusted=bool(proposed.get("trusted", False)),
        enabled=True,
        mode="upsert", origin="person",
    )


def set_skill_enabled(
    connection: Connection, *, project_id: str, actor: str, skill_key: str, enabled: bool,
) -> dict[str, Any]:
    """Turn an authored skill on or off without touching anything else about it.

    The delete refusal has always said "disable the skill instead", and there was no way to:
    no control on the page, and no API short of re-saving every field with enabled=false.
    """
    row = connection.execute(
        text("UPDATE skill_definitions SET enabled = :e, updated_at = now() "
             "WHERE project_id = :p AND skill_key = :k RETURNING *"),
        {"e": bool(enabled), "p": project_id, "k": skill_key},
    ).mappings().first()
    if row is None:
        raise SkillDefinitionError(f"no skill {skill_key!r} in this project.")
    item = _row(row)
    emit_event(connection, project_id, "skill.enabled" if enabled else "skill.disabled", actor,
               "skill_definition", item["id"], {"skill_key": skill_key})
    return item


def delete_skill(
    connection: Connection, *, project_id: str, actor: str, skill_key: str,
    release_grants: bool = False,
) -> dict[str, Any]:
    """Remove a skill, refusing while anything still points at it.

    A dangling reference does not fail loudly — `validate_custom_step` reports "this project
    does not have that skill", which reads as a mistake in the WORKFLOW rather than as somebody
    having deleted the skill out from under it.

    TWO KINDS OF REFERENCE, TREATED DIFFERENTLY ON PURPOSE.

    * A custom step that runs the skill (enabled or not) always refuses the delete. Deleting
      would break every workflow placing that step, and a disabled step is one somebody means
      to turn back on.
    * An agent holding the skill refuses UNLESS the caller says `release_grants`. Taking a skill
      off an agent breaks nothing that is published, so it is a choice the operator can make in
      the same breath — but a choice, made on purpose. Before this, deleting left the grant
      behind and the agent page showed "no such skill here any more" forever.
    """
    from . import skill_policy

    skill_policy.check(connection, project_id, action="remove", skill_key=skill_key, actor=actor)
    refs = skill_references(connection, project_id, skill_key)
    if refs["custom_steps"]:
        steps = ", ".join(s["label"] or s["step_key"] for s in refs["custom_steps"][:8])
        raise SkillInUseError(
            f"{skill_key} is run by these workflow steps: {steps}. Delete or re-point those "
            "steps first — or turn the skill off instead of deleting it.")
    if refs["workflows"]:
        flows = ", ".join(w["name"] for w in refs["workflows"][:8])
        raise SkillInUseError(
            f"{skill_key} is a step in these workflows: {flows}. Remove it from those "
            "workflows (or retire them) first — or turn the skill off instead of deleting it.")
    if refs["agents"] and not release_grants:
        raise SkillInUseError(
            f"{skill_key} is held by {', '.join(refs['agents'])}. Deleting it takes it off "
            f"{'that agent' if len(refs['agents']) == 1 else 'those agents'}; confirm to go "
            "ahead, or turn the skill off instead.")
    removed = connection.execute(
        text("DELETE FROM skill_definitions WHERE project_id = :p AND skill_key = :k "
             "RETURNING id"),
        {"p": project_id, "k": skill_key},
    ).first()
    if not removed:
        raise SkillDefinitionError(f"no skill {skill_key!r} in this project.")
    for role_key in refs["agents"]:
        unassign_skill_from_role(connection, project_id=project_id, actor=actor,
                                 role_key=role_key, skill_id=skill_key)
    emit_event(connection, project_id, "skill.deleted", actor, "skill_definition",
               str(removed[0]), {"skill_key": skill_key, "released_from": refs["agents"]})
    return {"deleted": skill_key, "released_from": refs["agents"]}


# ---------------------------------------------------------------------------
# Assigning a skill to an agent
# ---------------------------------------------------------------------------
#
# A skill attaches at two independent ends: a workflow step RUNS it, and an agent HOLDS it.
# The step end already existed (`workflow_custom_steps.skill_id`). This is the agent end.
#
# Independent on purpose. The same skill can be given to an agent, placed in a step, both, or
# neither — because those answer different questions. A step in a workflow is "this happens at
# this point in the path"; an agent holding a skill is "this member of the workforce can do
# this when its own work calls for it", which is what an admin-style agent owning a YouTube
# account actually needs. Forcing a choice between them would make one of those impossible.

#: Both kinds of skill an agent can be given. `authored` lives in skill_definitions and was
#: written in this project; `builtin` ships with BOSS and lives in project_skills.
ASSIGNABLE_SOURCES = ("authored", "builtin")


def _skill_exists(connection: Connection, project_id: str, skill_id: str) -> Optional[str]:
    """Return the source a skill exists under, or None. Authored wins if somehow both.

    The built-in half deliberately asks the ENTITLEMENTS CATALOGUE rather than reading
    `project_skills`. That table records a per-project override — enabled, on-demand, config —
    and a skill BOSS ships needs no row there to exist or to work. Checking the table instead
    rejected every one of the seventeen shipped skills as "no skill in this project", which is
    exactly the population this feature was built to let an operator assign.
    """
    # THE ONE CATALOGUE (skill_catalogue), so "can this be assigned" and "will this run" are
    # the same question. A `registered` project_skills row is reported as builtin, which is the
    # source vocabulary role_skills has always used for anything not authored here.
    from .skill_catalogue import entry

    found = entry(connection, project_id, skill_id)
    if found is None or found["source"] == "registered":
        # A registered row with no spec is something a custom step can bind but no agent can
        # be offered as a tool, so it is not assignable.
        return None
    return "authored" if found["source"] == "authored" else "builtin"


def cannot_run_here(connection: Connection, project_id: str, skill_id: str) -> Optional[str]:
    """Why a SHIPPED skill cannot be held here (no executor on this install), or None.

    The one test every grant path asks — a hand grant, a role sync, an agent spec published, an
    import — so the ones that must not fail whole (a publish, an import, a sync) skip the grant
    and report this sentence instead (BOSSAPP-1366)."""
    from .skill_executors import not_runnable_here, runs_here

    skill = str(skill_id or "").strip()
    if not skill or runs_here(skill):
        return None
    if _skill_exists(connection, project_id, skill) != "builtin":
        return None
    return not_runnable_here(skill)


def drop_unrunnable_grants(connection: Connection, project_id: str,
                           actor: str = "system") -> list[dict[str, str]]:
    """Take every grant of a shipped skill nothing here can run off its agent, once, on the
    record (`skill.unrunnable_grant_removed`). Installs granted them before BOSSAPP-1366; held,
    they are unrunnable rows that read as capability in Agent Studio. Not a seed exclusion: if
    an executor ships later, the next role sync grants the skill again."""
    rows = connection.execute(
        text("SELECT id, role_key, skill_id FROM role_skills WHERE project_id = :p "
             "AND source = 'builtin'"), {"p": project_id}).mappings().all()
    removed: list[dict[str, str]] = []
    for row in rows:
        why = cannot_run_here(connection, project_id, str(row["skill_id"]))
        if not why:
            continue
        connection.execute(text("DELETE FROM role_skills WHERE id = :i"), {"i": row["id"]})
        emit_event(connection, project_id, "skill.unrunnable_grant_removed", actor, "role_skill",
                   str(row["id"]), {"role_key": row["role_key"], "skill_id": row["skill_id"],
                                    "reason": why})
        removed.append({"role_key": str(row["role_key"]), "skill_id": str(row["skill_id"])})
    return removed


#: Inside `sync_role_skills`: what one sync already read ({key: answer}), so three hundred grants
#: read the roles, each skill's source, whether it can run and the policy rules once each, not
#: once per grant (3,369 statements, 1.2 s of a new project's seed on CI; first-run walk
#: 2027-01-01). None outside a sync: every single grant reads afresh.
_SYNCING: "contextvars.ContextVar[Optional[dict[Any, Any]]]" = contextvars.ContextVar(
    "boss_skill_sync_reads", default=None)


@contextlib.contextmanager
def granting_once() -> Any:
    """A seed's grants (skills and MCP servers, by spec and by ability) read what they check once:
    the roles, each skill's source and runnability, each server, the policy rules; one seal per
    agent; no exclusion lifted (a seed never grants an excluded one). For a caller that changes
    no role, skill or server meanwhile. Nested uses share the outer one."""
    from . import skill_policy

    token = _SYNCING.set({}) if _SYNCING.get() is None else None
    try:
        with skill_policy.rules_read_once():
            yield
    finally:
        if token is not None:
            _SYNCING.reset(token)


def granting() -> bool:
    """Inside `granting_once`."""
    return _SYNCING.get() is not None


def read_once(key: Any, fn: Any) -> Any:
    """`fn()` once per key inside `granting_once`; every time outside it."""
    return _read(key, fn)


def seal_once(connection: Connection, project_id: str, role: str, actor: str) -> None:
    """The agent's seal for a grant: once per agent inside `granting_once`."""
    from .agent_identity import quietly, seal_identity

    memo = _SYNCING.get()
    key = ("sealed", id(connection), project_id, role)
    if memo is not None:
        if memo.get(key):
            return
        memo[key] = True
    quietly(connection, seal_identity, project_id, role, "grant", actor)


def _read(key: Any, fn: Any) -> Any:
    memo = _SYNCING.get()
    if memo is None:
        return fn()
    if key not in memo:
        memo[key] = fn()
    return memo[key]


def assign_skill_to_role(
    connection: Connection,
    *,
    project_id: str,
    actor: str,
    role_key: str,
    skill_id: str,
) -> dict[str, Any]:
    """Give one skill to one agent. Idempotent: assigning twice is not an error."""
    role = str(role_key or "").strip().lower()
    skill = str(skill_id or "").strip()
    if not role:
        raise SkillDefinitionError("role_key is required.")
    if not skill:
        raise SkillDefinitionError("skill_id is required.")

    syncing = _SYNCING.get() is not None
    known = role in _read(("roles", id(connection), project_id), lambda: {
        str(r) for r in connection.execute(
            text("SELECT role_key FROM roles WHERE project_id = :p"), {"p": project_id},
        ).scalars()}) if syncing else connection.execute(
        text("SELECT 1 FROM roles WHERE project_id = :p AND role_key = :r"),
        {"p": project_id, "r": role},
    ).first()
    if not known:
        # NAME WHAT EXISTS. "Unknown role" sends the reader hunting for a typo; the list tells
        # them whether they are even in the right project.
        available = connection.execute(
            text("SELECT role_key FROM roles WHERE project_id = :p ORDER BY role_key LIMIT 40"),
            {"p": project_id},
        ).scalars().all()
        raise SkillDefinitionError(
            f"no agent {role!r} on this project. Available: {', '.join(available) or 'none'}.")

    source = _read(("source", id(connection), project_id, skill),
                   lambda: _skill_exists(connection, project_id, skill))
    if source is None:
        raise SkillDefinitionError(
            f"no skill {skill!r} in this project — author one, or enable a built-in first.")
    if source == "builtin":
        # A SKILL NOTHING CAN RUN IS NOT GIVEN TO AN AGENT (BOSSAPP-1366): held, it was offered,
        # chosen for a workflow and approved by a person before failing at the call. The role
        # spec may still NAME it (scope for governance); sync_role_skills reports it unavailable.
        why = _read(("why", id(connection), project_id, skill),
                    lambda: cannot_run_here(connection, project_id, skill))
        if why:
            raise SkillDefinitionError(why)
    # WHICH ROLES MAY HOLD WHICH SKILLS, AS DATA (BOSSAPP-890): the role checked is the one being
    # given the skill; who is giving it is the actor.
    from . import skill_policy

    with skill_policy.rules_read_once() if syncing else contextlib.nullcontext():
        skill_policy.check(connection, project_id, action="hold", skill_key=skill, role_key=role,
                           actor=actor)

    row = connection.execute(
        text(
            "INSERT INTO role_skills (id, project_id, role_key, skill_id, source, assigned_by) "
            "VALUES (:id, :p, :r, :k, :src, :by) "
            "ON CONFLICT (project_id, role_key, skill_id) DO UPDATE SET source = EXCLUDED.source "
            "RETURNING id, created_at"
        ),
        {"id": make_id("rsk"), "p": project_id, "r": role, "k": skill,
         "src": source, "by": actor},
    ).mappings().first()
    # GIVEN BACK BY HAND, so a seed exclusion from an earlier removal no longer applies: the
    # newer decision wins. (sync_role_skills never reaches here for an excluded grant.)
    # (A sync never grants an excluded skill, so it has no exclusion to lift.)
    from . import seed_exclusions

    if not syncing:
        seed_exclusions.lift(connection, project_id, "role_skill",
                             seed_exclusions.role_skill_subject(role, skill))
    emit_event(connection, project_id, "skill.assigned_to_agent", actor, "role_skill",
               str(row["id"]), {"role_key": role, "skill_id": skill, "source": source})
    # A NEW GRANT IS A NEW VERSION of the agent (agent_identity; once per request when batched).
    # One seal per agent per sync (the seal is deferred to the batch's end anyway): asking it
    # for every grant cost three statements a grant.
    seal_once(connection, project_id, role, actor)
    # SAY NOW WHAT THE RUN WOULD SAY LATER. A skill that calls an MCP tool runs only for an
    # agent that also holds the server (agents.mcp_reach_gap). The grant is kept — a person
    # may be about to give the server next — but the answer names the missing half.
    from .agents import mcp_reach_gap

    # A sync reads no warning (it keeps only what was assigned): not asked per grant there.
    gap = None if syncing else mcp_reach_gap(connection, project_id, role, skill)
    return {"role_key": role, "skill_id": skill, "source": source, "assigned": True,
            **({"needs_mcp_server": {k: gap[k] for k in ("mcp_server_id", "server", "tool")},
                "warning": gap["message"]} if gap else {})}


_ALIASES: Optional[dict[str, str]] = None


def role_skill_aliases() -> dict[str, str]:
    """{role skill id: the shipped skill it means}, from packages/specpack/kits/aliases.yaml.

    Not under skills/: every file there is a skill bundle some edition installs."""
    global _ALIASES
    if _ALIASES is None:
        import yaml

        from ..config import get_settings

        path = get_settings().specpack_root / "kits" / "aliases.yaml"
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except OSError:
            data = {}
        _ALIASES = {str(k): str(v) for k, v in (data.get("aliases") or {}).items()}
    return dict(_ALIASES)


def role_skill_alias(skill_id: str) -> str:
    return role_skill_aliases().get(skill_id, skill_id)


def sync_role_skills(
    connection: Connection, *, project_id: str, actor: str = "system",
) -> dict[str, Any]:
    """Give every installed agent the skills its role spec says it may use.

    WHY THIS HAD TO EXIST. A role spec declares `permissions.allowed_skills`, and until now
    that list went exactly one place: into the agent's PROMPT, as a line reading "Role allowed
    skills: …". The runtime does not read prompts. It reads `role_skills` — see
    skill_runtime._assigned_to_agent, whose own comment says "GIVING A SKILL TO AN AGENT IS THE
    GRANT, and this is where it is cashed in."

    Nothing connected the two. So every install had agents that were TOLD what they could use
    and HELD nothing, and every permission that worked did so because a skill happened to list
    the role in `allowed_callers` — never because an agent had been given anything. An operator
    looking at Agent Studio saw exactly what was there: agents with no skills.

    Idempotent, and additive only. It never removes an assignment: an operator who has granted
    something by hand has made a decision, and a sync that reverts it on the next run is a sync
    nobody can trust. Taking a skill away stays deliberate — that is `unassign_skill_from_role`.

    A skill a role names but the project does not have is REPORTED, not silently skipped. It is
    usually the real problem: the bundle it lives in was never enabled here.
    """
    # WHAT AN OPERATOR TOOK OFF AN AGENT STAYS OFF. This sync runs on every install and
    # upgrade; it re-granted every unassigned skill its role spec names, so a removal lasted
    # until the next deploy (boss-1: 48 assignment events for 16 grants).
    from . import seed_exclusions

    removed = seed_exclusions.excluded(connection, project_id, "role_skill")
    kept_off: list[dict[str, str]] = []
    roles = connection.execute(
        text("""SELECT DISTINCT ON (role_key) role_key, spec FROM roles
                WHERE project_id = :p ORDER BY role_key, created_at DESC, id DESC"""),
        {"p": project_id},
    ).mappings().all()

    # A GRANT ALREADY HELD IS LEFT ALONE: re-assigning it wrote a `skill.assigned_to_agent`
    # event per grant per run, and this now runs on every boot for every project.
    held = {(str(r["role_key"]), str(r["skill_id"])) for r in connection.execute(
        text("SELECT role_key, skill_id FROM role_skills WHERE project_id = :p"),
        {"p": project_id}).mappings()}
    assigned: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    # ONE CATALOGUE BUILD FOR THE WHOLE SYNC (skill_catalogue.one_pass): each grant checked the
    # skill exists and its MCP reach by rebuilding the catalogue, and a grant writes only
    # role_skills, never a skill or a server the catalogue is built from.
    with granting_once():
        _sync_grants(connection, project_id, actor, roles, held, removed, assigned, missing, kept_off)
    return {"assigned": assigned, "assigned_count": len(assigned),
            "unavailable": missing, "unavailable_count": len(missing),
            "kept_off_by_operator": kept_off}


def _sync_grants(connection: Connection, project_id: str, actor: str, roles: Any, held: set,
                 removed: set, assigned: list, missing: list, kept_off: list) -> None:
    from . import seed_exclusions, skill_catalogue

    with skill_catalogue.one_pass(connection):
        for row in roles:
            spec = row["spec"] if isinstance(row["spec"], dict) else {}
            wanted = list(((spec.get("permissions") or {}).get("allowed_skills")) or [])
            # THE BASELINE EVERY AGENT HOLDS, whatever its role spec names — shipped, authored in
            # the console, or a custom key with an empty spec (services/agent_baseline.py). Same
            # rules as any spec grant: additive, and an operator's removal stays removed.
            from .agent_baseline import BASELINE_SKILLS

            wanted += [s for s in BASELINE_SKILLS if s not in wanted]
            for skill_id in wanted:
                # A ROLE MAY NAME A SKILL BY ANOTHER NAME (packages/specpack/kits/aliases.yaml):
                # the grant is the skill it means.
                skill_id = role_skill_alias(str(skill_id).strip())
                if (str(row["role_key"]), skill_id) in held:
                    continue
                # A wildcard is a description, not a grant. "infra.*" cannot be cashed in, and
                # expanding it here would hand an agent whatever happens to match it next week.
                if not skill_id or "*" in skill_id:
                    continue
                if seed_exclusions.role_skill_subject(row["role_key"], skill_id) in removed:
                    kept_off.append({"role_key": row["role_key"], "skill_id": skill_id})
                    continue
                try:
                    assign_skill_to_role(
                        connection, project_id=project_id, actor=actor,
                        role_key=str(row["role_key"]), skill_id=skill_id)
                    assigned.append({"role_key": row["role_key"], "skill_id": skill_id})
                except SkillDefinitionError as error:
                    missing.append({"role_key": row["role_key"], "skill_id": skill_id,
                                    "reason": str(error)})


def unassign_skill_from_role(
    connection: Connection,
    *,
    project_id: str,
    actor: str,
    role_key: str,
    skill_id: str,
) -> dict[str, Any]:
    """Take one skill back off one agent. Does not touch the skill or any workflow step."""
    role = str(role_key or "").strip().lower()
    removed = connection.execute(
        text("DELETE FROM role_skills WHERE project_id = :p AND role_key = :r "
             "AND skill_id = :k RETURNING id"),
        {"p": project_id, "r": role, "k": skill_id},
    ).first()
    if not removed:
        raise SkillDefinitionError(f"{role} does not hold {skill_id!r}.")
    # A REMOVAL THE NEXT SEED MUST NOT UNDO. See services/seed_exclusions.py.
    from . import seed_exclusions

    seed_exclusions.exclude(connection, project_id, "role_skill",
                            seed_exclusions.role_skill_subject(role, skill_id), actor=actor,
                            reason="taken off the agent")
    emit_event(connection, project_id, "skill.unassigned_from_agent", actor, "role_skill",
               str(removed[0]), {"role_key": role, "skill_id": skill_id})
    from .agent_identity import quietly, seal_identity

    quietly(connection, seal_identity, project_id, role, "revoke", actor)
    return {"role_key": role, "skill_id": skill_id, "assigned": False}


def list_role_skills(connection: Connection, project_id: str) -> list[dict[str, Any]]:
    """Every assignment in the project, so one read can render the whole page."""
    rows = connection.execute(
        text(
            "SELECT role_key, skill_id, source, assigned_by, created_at FROM role_skills "
            "WHERE project_id = :p ORDER BY role_key, skill_id"
        ),
        {"p": project_id},
    ).mappings().all()
    return [
        {
            "role_key": r["role_key"],
            "skill_id": r["skill_id"],
            "source": r["source"],
            "assigned_by": r["assigned_by"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


def skills_for_role(connection: Connection, project_id: str, role_key: str) -> list[str]:
    """The skill ids one agent holds. What the agent's own prompt assembly reads."""
    return list(
        connection.execute(
            text("SELECT skill_id FROM role_skills WHERE project_id = :p AND role_key = :r "
                 "ORDER BY skill_id"),
            {"p": project_id, "r": str(role_key or "").strip().lower()},
        ).scalars().all()
    )


def assignable_catalogue(connection: Connection, project_id: str) -> list[dict[str, Any]]:
    """Every skill this project could give an agent, authored and built-in, in one list.

    WHY IT IS ONE LIST. An operator opening an agent asks "what can this one do, and what else
    could it do" — not "which of two catalogues is this skill in". The Skills page grew the
    split because authoring and enabling are different acts; on an agent they are the same act,
    so the divide is noise. `source` is kept so the page can say where a skill came from.

    Deliberately includes skills that are not enabled, marked so. A skill an operator has
    authored but not enabled is exactly the one they are about to enable, and omitting it from
    the picker reads as "BOSS lost it".
    """
    from .skill_catalogue import entries

    items: list[dict[str, Any]] = []
    try:
        catalogue = entries(connection, project_id)
    except Exception:  # noqa: BLE001
        # A broken spec pack must not empty the agent page. The authored half still renders,
        # and a missing built-in shows up as "cannot be assigned" at the point of assignment,
        # with a sentence, rather than as a page that will not load.
        catalogue = {
            a["skill_key"]: {"skill_id": a["skill_key"], "label": a["label"],
                             "summary": a["summary"], "source": "authored",
                             "behaviour_kind": a["behaviour_kind"], "risk_tier": a["risk_tier"],
                             "enabled": a["enabled"]}
            for a in list_skills(connection, project_id)
        }
    for item in catalogue.values():
        authored = item["source"] == "authored"
        if item["source"] == "registered":
            # A bare registration with no spec cannot be offered to an agent as a tool, so it
            # is not offered to the agent page either — the same rule as `_skill_exists`.
            continue
        items.append({
            "skill_id": item["skill_id"],
            "label": item["label"] if authored
                     else item["skill_id"].replace("_", " ").replace(".", " · "),
            "summary": item["summary"],
            # role_skills' vocabulary: anything not written here ships with BOSS.
            "source": "authored" if authored else "builtin",
            "behaviour_kind": item["behaviour_kind"] if authored
                              else str((item.get("spec") or {}).get("kind") or item["kind"]),
            "risk_tier": item["risk_tier"],
            "enabled": item["enabled"],
        })
    return sorted(items, key=lambda s: s["skill_id"])


def role_skill_detail(connection: Connection, project_id: str, role_key: str) -> dict[str, Any]:
    """What one agent holds, and what else it could be given.

    THE AGENT'S OWN VIEW, and the one that was missing. `role_skills` has always been
    many-to-many — an agent holds many skills, a skill is held by many agents — but the only way
    to write it was from the skill's side, one skill at a time. Someone building a team thinks
    the other way round: here is my editor, here is what it can do.

    `holds` and `available` are disjoint, so the page never offers a skill the agent already has.
    """
    role = str(role_key or "").strip().lower()
    held = {
        str(r["skill_id"]): r
        for r in connection.execute(
            text("SELECT skill_id, source, assigned_by, created_at FROM role_skills "
                 "WHERE project_id = :p AND role_key = :r"),
            {"p": project_id, "r": role},
        ).mappings().all()
    }
    catalogue = assignable_catalogue(connection, project_id)
    known = {s["skill_id"]: s for s in catalogue}

    holds: list[dict[str, Any]] = []
    for skill_id, row in sorted(held.items()):
        entry = dict(known.get(skill_id) or {
            # HELD BUT NOT IN THE CATALOGUE. A skill removed from a spec pack, or authored and
            # then deleted, leaves the grant behind. Shown as the problem it is rather than
            # dropped, because a grant nothing can execute is worth seeing.
            "skill_id": skill_id, "label": skill_id, "summary": "",
            "source": str(row["source"] or ""), "behaviour_kind": "", "risk_tier": 0,
            "enabled": False,
        })
        entry["missing"] = skill_id not in known
        entry["assigned_by"] = row["assigned_by"]
        entry["assigned_at"] = row["created_at"].isoformat() if row["created_at"] else None
        holds.append(entry)

    return {
        "role_key": role,
        "holds": holds,
        "available": [s for s in catalogue if s["skill_id"] not in held],
    }


def _key_words(value):
    from .decision_words import key_words

    return key_words(value)
