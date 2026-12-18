"""THE TEMPLATE ARMS of the T16 A/B (BOSSAPP-1579): what each arm puts in front of the model.

The question: do agent templates (packages/specpack/agents/agency, their SKILL.md playbooks)
improve quality, where, and on which models? Five arms, measured on the same tasks through the
same governed pipeline (scripts/harness_bench.py `ab`, matrix.py):

    A   plain role agent, no template text                               (the baseline)
    B   the template's PERSONA prose only                                run time
    C   the template's PROCEDURAL parts only (checklists, deliverables,  run time
        success metrics) and the names of its skills and MCP tools, no persona prose
    DB  B's token budget spent on PROJECT CONTEXT instead: code-graph    run time
        facts, conventions, past findings                                  (B's alternative)
    DC  the same at C's token budget                                      (C's alternative)
    S   BUILD-AGENT STAFFING only: T4's pick (shortlist + one model      design time
        judgment) chooses the build agent from the templates; the build
        runs as that agent's shipped role, no template text, nothing installed

B and C use the SAME pick for their build and review templates: every template the A/B measures
is one BOSS would actually put on the task (`staff`, below).

TWO PLACES, MEASURED APART. Design time (S) is a template used to decide WHO builds. Run time
(B, C, DB, DC) is text injected into EVERY model call of the build. The decision table
(matrix.decide) is per place and per model. The design panel's seats (T8) are NOT measured: a
code task holds no design meeting.

THE SAME BASELINE FOR EVERY ARM. Nothing is installed on the bench project for any arm: no
template, no playbook skill, no MCP grant. A, B, C, DB and DC run as BOSS's default builder; S
alone runs as the role it staffed (the shipped role, no template on it), because who builds is
what S changes. So each arm differs from A only in the text it names, or, for S, the agent.
Since BOSSAPP-1585 a build carries the setup of the agent it runs as (its boundaries and its
operator-written work instructions, agent_instructions.for_build), so S is "the staffed agent,
as the product would run it": its shipped boundaries ride along, never its persona or mission,
and no template text. A runs as no agent, so it carries none.

THE ONE SEAM. A run-time arm's text goes into the build's shared task-context block
(governed_code_task_service._render_ctx_block), which every stage of the pipeline sends
verbatim: implement, tests, review, security, acceptance and every repair round. Nothing else in
the product reads it, and with no arm active the block is byte for byte what it was. The bench
sets it per build (`injecting`), in its own process, never in an install.

Everything here is pure but the staffing judgment, which the caller hands in (`decide`): no
database, no model, no network of its own. It reads the template catalogue and the fixture tree
from disk, and keeps decided judgments in a JudgmentCache file.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

import yaml

ARMS = ("A", "B", "C", "DB", "DC", "S")
#: Each project-context arm and the template arm whose token budget it spends.
CONTEXT_FOR = {"DB": "B", "DC": "C"}
BASELINE = "A"
DESIGN_TIME, RUN_TIME = "design_time", "run_time"
PLACES = (DESIGN_TIME, RUN_TIME)

ARM_INFO: dict[str, dict[str, Any]] = {
    "A": {"place": None, "label": "plain role agent, no template text",
          "text": False, "staffed": False},
    "B": {"place": RUN_TIME, "label": "template persona prose only",
          "text": True, "staffed": False},
    "C": {"place": RUN_TIME, "label": "template checklists, deliverables, success metrics and "
                                     "the names of its skills and MCP tools; no persona",
          "text": True, "staffed": False},
    "DB": {"place": RUN_TIME, "label": "B's token budget spent on project context",
           "text": True, "staffed": False},
    "DC": {"place": RUN_TIME, "label": "C's token budget spent on project context",
           "text": True, "staffed": False},
    "S": {"place": DESIGN_TIME, "label": "build-agent staffing only: no template text, "
                                       "nothing installed (panel seats not measured)",
          "text": False, "staffed": True},
}

#: How a SKILL.md section is read, by its heading's words (the Agency playbooks share one
#: outline: "## 🧠 Your Identity & Memory", "## 🚨 Critical Rules You Must Follow", ...).
#: A section matching neither is in no arm (mission statements, capability claims, BOSS's own
#: governance boilerplate), and the arm's record says which sections were left out.
DEFAULT_SECTIONS = {
    "persona": [r"\bidentity\b", r"\bcommunication style\b", r"\bpersonality\b",
                r"\blearning (?:&|and) memory\b", r"\boperating stance\b"],
    "procedural": [r"\bcritical rules\b", r"\bcritical standards\b", r"\bdeliverable",
                   r"\bworkflow\b", r"\bsuccess metrics\b", r"\bpre-conditions\b",
                   r"\bescalation\b", r"\bdecision framework\b"],
}

_CHARS_PER_TOKEN = 4


def estimate_tokens(text: Optional[str]) -> int:
    """The repo's tiktoken-free estimate (token_efficiency.estimate_tokens): ceil(chars / 4)."""
    from ..services.token_efficiency import estimate_tokens as _est

    return _est(text)


def truncate_tokens(text: str, budget: int) -> str:
    """At most `budget` tokens of `text`, cut at a line where one is near."""
    limit = max(0, int(budget)) * _CHARS_PER_TOKEN
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    return cut[:nl] if nl > limit * 0.6 else cut


# ── the run-time seam ────────────────────────────────────────────────────────────────────────

_LOCK = threading.Lock()
_ACTIVE: dict[str, str] = {"block": ""}


def active_block() -> str:
    """The text a run-time arm adds to every model call of the build now running ('' = none).
    A process-wide value on purpose: a build's review seats run on their own threads."""
    return _ACTIVE["block"]


@contextlib.contextmanager
def injecting(block: str) -> Iterator[None]:
    """Every model call of the build run inside this carries `block` in its task context."""
    with _LOCK:
        before = _ACTIVE["block"]
        _ACTIVE["block"] = str(block or "")
    try:
        yield
    finally:
        with _LOCK:
            _ACTIVE["block"] = before


def render_block(body: str) -> str:
    """How an arm's text sits in the task context: fenced as guidance, the same shape for every
    arm, and never saying it is a benchmark (the model must not know it is being measured)."""
    if not body.strip():
        return ""
    return f"\n=== AGENT GUIDANCE ===\n{body.strip()}\n=== END AGENT GUIDANCE ===\n"


# ── the templates ────────────────────────────────────────────────────────────────────────────

def _skill_md(specpack_root: Path, playbook: str) -> str:
    if not playbook:
        return ""
    path = Path(specpack_root) / "skills" / "agency" / playbook / "SKILL.md"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def skill_sections(md: str) -> tuple[str, list[tuple[str, str]]]:
    """(intro, [(heading, body)]) of a playbook: the front matter dropped, split at `## `."""
    text = re.sub(r"\A---\n.*?\n---\n", "", md or "", flags=re.S)
    parts = re.split(r"^## +(.+)$", text, flags=re.M)
    intro = parts[0]
    # The intro's own "# X Agent Personality" title line says nothing an agent needs.
    intro = "\n".join(line for line in intro.splitlines() if not line.startswith("# ")).strip()
    sections = [(parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]
    return intro, sections


def _clean_heading(heading: str) -> str:
    return re.sub(r"^[^A-Za-z]+", "", heading).strip()


def classify(heading: str, patterns: Optional[dict[str, list[str]]] = None) -> Optional[str]:
    """'persona', 'procedural', or None (in no arm)."""
    pats = patterns or DEFAULT_SECTIONS
    low = _clean_heading(heading).lower()
    for kind in ("persona", "procedural"):
        if any(re.search(p, low) for p in pats.get(kind) or []):
            return kind
    return None


def load_template(specpack_root: Path, template_id: str) -> dict[str, Any]:
    """One Agency template, split into its parts. Raises ValueError for an unknown id."""
    base = Path(specpack_root) / "agents" / "agency"
    for path in sorted(base.rglob(f"{template_id}.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if doc.get("id") != template_id:
            continue
        meta = doc.get("template") if isinstance(doc.get("template"), dict) else {}
        version = doc.get("version") if isinstance(doc.get("version"), dict) else {}
        return {"id": template_id, "name": str(doc.get("name") or template_id),
                "description": str(doc.get("description") or ""),
                "role_key": str(version.get("role_key") or ""),
                "division_label": str(meta.get("division_label") or ""),
                "vibe": str(meta.get("vibe") or ""),
                "playbook": str(meta.get("playbook_skill") or ""), "version": version,
                "skill_md": _skill_md(specpack_root, str(meta.get("playbook_skill") or ""))}
    raise ValueError(f"no Agency template {template_id!r}")


def template_parts(t: dict[str, Any], patterns: Optional[dict[str, list[str]]] = None
                   ) -> dict[str, Any]:
    """{persona, procedural, skills, mcp, sections: {persona, procedural, left_out}}.

    Persona: the YAML's system prompt and the playbook's intro and identity/voice sections.
    Procedural: the YAML's job and rules, its output contract, and the playbook's rules,
    deliverables, workflow and success-metric sections. Skills and MCP tools are the YAML's
    requested skills and integrations, plus the playbook skill itself."""
    version = t.get("version") or {}
    prompts = version.get("prompts") if isinstance(version.get("prompts"), dict) else {}
    intro, sections = skill_sections(t.get("skill_md") or "")
    persona = [str(prompts.get("system") or "").strip(), intro]
    procedural = []
    if prompts.get("job"):
        procedural.append(f"Job: {str(prompts['job']).strip()}")
    rules = [str(r) for r in version.get("rules") or []]
    if rules:
        procedural.append("Rules:\n" + "\n".join(f"- {r}" for r in rules))
    contract = version.get("output_contract") if isinstance(version.get("output_contract"), dict) else {}
    if contract.get("sections"):
        procedural.append(f"Deliverable ({contract.get('artifact_type') or 'artifact'}): "
                          + ", ".join(str(s) for s in contract["sections"]))
    seen = {"persona": [], "procedural": [], "left_out": []}
    for heading, body in sections:
        kind = classify(heading, patterns)
        name = _clean_heading(heading)
        if kind == "persona":
            persona.append(f"## {name}\n{body}")
        elif kind == "procedural":
            procedural.append(f"## {name}\n{body}")
        seen[kind or "left_out"].append(name)
    skills = [str(s) for s in version.get("requested_skills") or []]
    if t.get("playbook"):
        skills.append(str(t["playbook"]))
    mcp = [str(s) for s in version.get("requested_integrations") or []]
    return {"persona": "\n\n".join(p for p in persona if p).strip(),
            "procedural": "\n\n".join(p for p in procedural if p).strip(),
            "skills": skills, "mcp": mcp, "sections": seen}


# ── staffing: the pick T4 ships (shortlist + one model judgment) ──────────────────────────────
#
# B and C take their templates, and S its build agent, from THE SAME PICK a run's start makes
# (services/step_staffing, PR #473): words make a SHORTLIST (the best SHORTLIST templates plus
# the plain role agent), and ONE model judgment over the build and review seats picks, validated
# against each seat's own shortlist, with separation of duties, falling back to the plain role
# agent (`weak`). `step_staffing.judge_pools` is that code; nothing here re-implements it.
#
# The judgment is a model call, so it is made once per task and kept (JudgmentCache): the
# estimate, the dry run and the real run read the same picks, and the picks are part of the plan
# the operator approves. With no judgment (no model, no answer) a task's B, C, DB, DC and S say
# so and the run refuses: it never falls back to the words' top pick.

#: The steps judged, as the code-task workflow names them, and their plain role agents
#: (workflow_catalogue.DEFAULT_STEP_AGENTS).
BUILD_STEP = {"id": "build", "label": "implement the change", "binding": {"capability": "build"}}
REVIEW_STEP = {"id": "review", "label": "review the change", "binding": {"capability": "review"}}
SEATS = (("build", BUILD_STEP), ("review", REVIEW_STEP))
#: The judgment's scope in the cache key (step_staffing._judgment_key).
JUDGMENT_SCOPE = "harness-bench"
#: Said by the dry run's stand-in, which is no judgment.
STAND_IN = "scripted stand-in (dry run, $0): the first shortlisted template, not a judgment"


def _as_agent(t: dict[str, Any]) -> dict[str, Any]:
    """A template standing as an agent (role_key = its id), as step_staffing reads one."""
    return {"role_key": t["id"], "name": t["name"], "team": t.get("division_label") or "",
            "lifecycle": "active",
            "template": {"template_id": t["id"], "name": t["name"],
                         "description": t.get("description") or "",
                         "division_label": t.get("division_label") or "",
                         "vibe": t.get("vibe") or ""}}


def _plain_agent(settings: Any, role_key: str) -> dict[str, Any]:
    """The step's plain role agent, from its shipped RoleSpec: the shortlist always holds it."""
    from ..services.step_staffing import _shipped_kin_spec  # noqa: PLC2701 — the one reader

    spec = _shipped_kin_spec(settings, role_key)
    outcomes = spec.get("primary_outcomes") if isinstance(spec.get("primary_outcomes"), list) else []
    return {"role_key": role_key, "name": str(spec.get("display_name") or spec.get("name")
                                              or role_key.replace("_", " ")),
            "mission": str(spec.get("mission") or ""), "outcomes": [str(o) for o in outcomes],
            "team": str(spec.get("team") or ""), "lifecycle": "active", "template": None}


def catalogue_pool(settings: Any, role_keys: Iterable[str]) -> list[dict[str, Any]]:
    """The catalogue's templates written for these role keys (the step's kin)."""
    from ..services import agent_templates

    wanted = {str(r).strip().lower() for r in role_keys}
    return [t for t in agent_templates.catalogue(settings) if t["role_key"] in wanted]


def scripted_stand_in(close: list[dict[str, Any]]) -> dict[str, Any]:
    """The dry run's stand-in for the judgment ($0, no model): each seat's first shortlisted
    template. It exercises the text path end to end; it is labelled, and never cached."""
    picks, reasons = {}, {}
    for item in close:
        first = next((c["role_key"] for c in item["candidates"]
                      if c["role_key"] != item.get("plain")), "plain")
        picks[item["step_id"]], reasons[item["step_id"]] = first, STAND_IN
    return {"status": "decided", "assignments": picks, "reasons": reasons, "suggestions": {},
            "reason": STAND_IN, "stand_in": True, "cost_usd_micros": 0,
            "by": {"engine": "scripted stand-in"}}


class JudgmentCache:
    """Decided judgments kept on disk, keyed as step_staffing keys its own (prompt, stack,
    shortlists, plain agents), so a repeat never asks again and every mode reads one pick.
    Only a decided, real answer is kept: a missing model is asked again next time."""

    def __init__(self, path: Optional[Path]):
        self.path = Path(path) if path else None
        self.asked = 0
        self.hits = 0

    def _load(self) -> dict[str, Any]:
        import json

        if self.path is None or not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, key: str, answer: dict[str, Any]) -> None:
        import json
        import os

        if self.path is None:
            return
        data = self._load()
        data[key] = answer
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True, default=str), encoding="utf-8")
        os.replace(tmp, self.path)

    def wrap(self, brief: str, stack: Optional[dict[str, Any]],
             ask: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]],
             *, fallback: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None,
             missing: str = "no judgment cached for this task and no model to ask here"
             ) -> Callable[[list[dict[str, Any]]], dict[str, Any]]:
        """The judgment for one task: from the cache, else `ask` (kept when decided), else
        `fallback` (the dry run's stand-in), else "no_model" saying `missing`."""
        from ..services.step_staffing import _judgment_key  # noqa: PLC2701 — the one key

        def decide(close: list[dict[str, Any]]) -> dict[str, Any]:
            key = _judgment_key(JUDGMENT_SCOPE, brief, stack, close)
            kept = self._load().get(key)
            if isinstance(kept, dict) and kept.get("status") == "decided":
                self.hits += 1
                return {**kept, "cached": True}
            if ask is not None:
                self.asked += 1
                answer = dict(ask(close))
                if answer.get("status") == "decided" and not answer.get("stand_in"):
                    self._save(key, {k: v for k, v in answer.items() if k != "cached"})
                return answer
            if fallback is not None:
                return dict(fallback(close))
            return {"status": "no_model", "reason": missing}

        return decide


def staff(settings: Any, brief: str, *, build_roles: Iterable[str],
          review_roles: Iterable[str], tree: Optional[Path] = None,
          decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None
          ) -> dict[str, Any]:
    """Who the templates put on this task, by the pick T4 ships (step_staffing.judge_pools):
    per seat the shortlist, the pick (a template id, or None for the plain role agent), why,
    and whether it is the plain fallback (`weak`). `decide(close)` is the ONE judgment
    (step_staffing.ask_model on a project, or a JudgmentCache around it); None = no judgment.
    `available` is False when no judgment was made: B, C, DB, DC and S then refuse.
    `staffed` is S's pick: the build template and the shipped role it was written for."""
    from ..services import step_staffing
    from ..services.workflow_catalogue import DEFAULT_STEP_AGENTS

    stack = step_staffing.stack_of_tree(tree) if tree is not None else None
    pools = {"build": catalogue_pool(settings, build_roles),
             "review": catalogue_pool(settings, review_roles)}
    seats = []
    for seat, step in SEATS:
        default = DEFAULT_STEP_AGENTS[step["binding"]["capability"]]
        seats.append({"step": step, "default": default,
                      "agents": [_plain_agent(settings, default)]
                      + [_as_agent(t) for t in pools[seat]]})
    judged = step_staffing.judge_pools(brief, seats, settings=settings, stack=stack,
                                       decide=decide)
    model = judged["model"]
    status = str(model.get("status") or "")
    out: dict[str, Any] = {
        "stack": stack or {},
        "judgment": {"status": status, "reason": model.get("reason") or "",
                     "cached": bool(model.get("cached")),
                     "cost_usd_micros": int(model.get("cost_usd_micros") or 0),
                     "stand_in": model.get("reason") == STAND_IN,
                     "by": dict(model.get("by") or {})},
        "available": status == "decided"}
    role_of = {t["id"]: t["role_key"] for seat in pools.values() for t in seat}
    for seat, step in SEATS:
        entry = judged["steps"][step["id"]]
        agent = entry.get("agent")
        template = agent if agent in role_of else None
        out[seat] = template
        out[f"{seat}_seat"] = {
            "shortlist": list(entry.get("shortlist") or []), "pick": template,
            "plain": entry.get("default"), "weak": bool(entry.get("weak")) or template is None,
            "suggested": entry.get("suggested"), "how": entry.get("how"),
            "why": entry.get("why") or ""}
    out["build_role"] = role_of.get(out["build"]) if out["build"] else None
    out["staffed"] = {"template": out["build"], "role": out["build_role"],
                      "weak": out["build_seat"]["weak"],
                      "suggested": out["build_seat"]["suggested"],
                      "why": out["build_seat"]["why"]}
    return out


# ── project context (arms DB and DC) ─────────────────────────────────────────────────────────

_WORD = re.compile(r"[a-z][a-z0-9]{2,}")


def _code_facts(root: Path) -> list[tuple[str, str, str]]:
    """[(path, facts line, source)] per code file, from the KG's own extractor
    (knowledge.code_index.extract: AST for Python, the declaration scan where no grammar loads)."""
    from ..services.knowledge.code_index import extract
    from ..services.knowledge.code_parse import language_for

    out = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        lang = language_for(rel)
        if lang is None or "node_modules" in rel:
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            facts = extract(rel, lang, source)
        except Exception:  # noqa: BLE001 — a file the extractor refuses is still listed
            out.append((rel, f"{rel}: {lang}", source))
            continue
        defs = ", ".join(d.qualname for d in facts.defs[:20])
        imports = ", ".join(sorted({i.module for i in facts.imports if i.module})[:10])
        eps = ", ".join(f"{m} {r}" for _, m, r in facts.endpoints[:10])
        line = f"{rel} ({lang}, {facts.lines} lines)"
        line += f" defines {defs}" if defs else ""
        line += f"; imports {imports}" if imports else ""
        line += f"; serves {eps}" if eps else ""
        out.append((rel, line, source))
    return out


def _conventions(root: Path, task: dict[str, Any], fixture: dict[str, Any]) -> list[str]:
    import json

    out = [f"Tests run with: {', '.join(task.get('test_commands') or [])}"]
    if fixture.get("test_paths"):
        out.append(f"Tests live under: {', '.join(fixture['test_paths'])}")
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            doc = json.loads(pkg.read_text())
            deps = (f"dependencies {sorted(doc['dependencies'])}" if doc.get("dependencies")
                    else "no dependencies to install")
            out.append(f"Node package {doc.get('name')}: module type "
                       f"{doc.get('type') or 'commonjs'}, engines {doc.get('engines') or {}}, "
                       f"{deps}")
        except ValueError:
            pass
    if any(root.rglob("*.py")):
        out.append("Python standard library only; tests are unittest")
    readme = root / "README.md"
    if readme.is_file():
        out.append("README:\n" + readme.read_text(encoding="utf-8", errors="replace").strip())
    return out


def project_context(root: Path, task: dict[str, Any], fixture: dict[str, Any], budget: int, *,
                    findings: Iterable[str] = ()) -> str:
    """Arms DB and DC's text: at most `budget` tokens of what BOSS knows about the PROJECT, never about the
    agent. In order: the code graph (every code file's definitions, imports and endpoints),
    the conventions (test command and layout, module system, the README), past review findings
    on this project, then the source of the files the brief's words point at most, until the
    budget is spent. Nothing held by the benchmark (acceptance tests, seeded bugs, solutions)
    is ever read: only the fixture tree the agent is given."""
    facts = _code_facts(root)
    parts = ["PROJECT CODE GRAPH:\n" + "\n".join(f"- {line}" for _, line, _ in facts),
             "PROJECT CONVENTIONS:\n" + "\n".join(f"- {c}" for c in _conventions(root, task, fixture))]
    found = [str(f) for f in findings if str(f).strip()]
    if found:
        parts.append("PAST REVIEW FINDINGS ON THIS PROJECT:\n" + "\n".join(f"- {f}" for f in found))
    text = "\n\n".join(parts)
    want = set(_WORD.findall(f"{task.get('title', '')} {task.get('instructions', '')}".lower()))

    def overlap(item):
        return -len(want & set(_WORD.findall(item[2].lower()))), item[0]

    for rel, _, source in sorted(facts, key=overlap):
        room = budget - estimate_tokens(text)
        if room < 60:
            break
        text += f"\n\nSOURCE {rel}:\n" + truncate_tokens(source, room - 20)
    return truncate_tokens(text, budget)


# ── one arm, one task ────────────────────────────────────────────────────────────────────────

def task_brief(task: dict[str, Any]) -> str:
    """The prompt a task's build starts from, as the staffing judgment reads it."""
    return f"{task.get('title', '')}\n{task.get('instructions', '')}"


def arm_plan(arm: str, *, settings: Any, task: dict[str, Any], fixture_root: Path,
             fixture: dict[str, Any], staffing_cfg: dict[str, Any],
             sections: Optional[dict[str, list[str]]] = None, max_block_tokens: int = 3000,
             findings: Iterable[str] = (), crew: Optional[dict[str, Any]] = None,
             decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None
             ) -> dict[str, Any]:
    """What `arm` does on `task`: {arm, place, block, block_tokens, budget_tokens, run_as,
    staffing, templates, sections, staffing_unavailable}. `block` is what goes into every model
    call ('' for A and S); `run_as` is the role the build runs as (S only; None = BOSS's default
    builder, as A). `crew` is the task's staffing (`staff`, made once per task); without it,
    `staff` is run here with `decide` as the judgment. With no judgment, every arm but A says
    so in `staffing_unavailable` and carries no template."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}: one of {', '.join(ARMS)}")
    brief = task_brief(task)
    if crew is None:
        crew = staff(settings, brief, build_roles=staffing_cfg.get("build_roles") or (),
                     review_roles=staffing_cfg.get("review_roles") or (), tree=fixture_root,
                     decide=decide)
    unavailable = None
    if not crew.get("available") and arm != BASELINE:
        unavailable = ("no staffing judgment for this task ("
                       + (crew.get("judgment") or {}).get("status", "none") + ": "
                       + str((crew.get("judgment") or {}).get("reason") or "no model answered")
                       + "); the arm refuses rather than fall back to the words' top pick")
        crew = {**crew, "build": None, "review": None, "build_role": None,
                "staffed": {**crew.get("staffed", {}), "template": None, "role": None}}
    root = Path(settings.specpack_root)
    picked = {seat: load_template(root, crew[seat]) for seat in ("build", "review") if crew.get(seat)}
    parts = {seat: template_parts(t, sections) for seat, t in picked.items()}
    who = {"build": "the agent building the change", "review": "the agent reviewing it"}

    def compose(kind: str) -> str:
        out = []
        for seat, p in parts.items():
            body = p[kind]
            if kind == "procedural":
                body += ("\n\nSkills: " + ", ".join(p["skills"]) if p["skills"] else "")
                body += ("\nMCP tools: " + ", ".join(p["mcp"]) if p["mcp"] else "")
            if body.strip():
                out.append(f"--- {picked[seat]['name']} ({who[seat]}) ---\n{body.strip()}")
        return truncate_tokens("\n\n".join(out), max_block_tokens)

    text = {"B": compose("persona"), "C": compose("procedural")}
    budget = None
    if arm in CONTEXT_FOR:
        # Token-matched to ITS template arm, so "use project context instead" is judged at
        # equal tokens.
        budget = estimate_tokens(text[CONTEXT_FOR[arm]])
        body = project_context(fixture_root, task, fixture, budget, findings=findings)
    else:
        body = text.get(arm, "")
    block = render_block(body)
    run_as = crew["staffed"]["role"] if ARM_INFO[arm]["staffed"] else None
    return {
        "arm": arm, "place": ARM_INFO[arm]["place"], "label": ARM_INFO[arm]["label"],
        "block": block, "block_tokens": estimate_tokens(block),
        "block_sha256": hashlib.sha256(block.encode()).hexdigest(),
        "budget_tokens": budget,
        # S runs as the role its pick was written for; a pick of the plain role agent (the
        # judgment's fallback, `weak`) is BOSS's default builder, as A.
        "run_as": run_as,
        # NO TEMPLATE FIT: an arm that sends no text and runs as the default builder is A,
        # byte for byte (every seat judged plain; for S, the build seat). Its builds are not
        # run, paid or counted: the decision row says how many tasks had no fit.
        "same_as_baseline": bool(arm != BASELINE and not unavailable and not block
                                 and run_as is None),
        "staffing": crew,
        "templates": ({s: t["id"] for s, t in picked.items()} if arm in ("B", "C")
                      else {"build": crew["staffed"]["template"]} if arm == "S" else {}),
        "sections": {s: p["sections"] for s, p in parts.items()} if arm in ("B", "C") else {},
        "staffing_unavailable": unavailable,
    }


# ── review findings against a key ────────────────────────────────────────────────────────────

BLOCKING = ("major", "blocker")


def score_findings(comments: Iterable[dict[str, Any]], key: Optional[list[dict[str, Any]]]
                   ) -> dict[str, Any]:
    """A build's review findings (finalize_ctx.review_comments, every round) against the task's
    key, when it has one. A finding is TRUE when it matches a key entry (its `match` regex on
    the finding's text and, when given, its `path` on the file it names). A blocking finding
    (major/blocker) that matches no entry is FALSE: a fix round spent on nothing. Minor and nit
    findings that match nothing are neither. Without a key, true/false are None (unknown)."""
    rows = [c for c in comments or [] if isinstance(c, dict)]
    out: dict[str, Any] = {"review_findings": len(rows), "review_true": None,
                           "review_false": None, "review_key_hits": []}
    if not key:
        return out
    hits: set[str] = set()
    true = false = 0
    for c in rows:
        body, path = str(c.get("body") or ""), str(c.get("path") or "")
        matched = [k for k in key
                   if re.search(str(k.get("match") or "$^"), body, re.I)
                   and (not k.get("path") or str(k["path"]) in path)]
        if matched:
            true += 1
            hits.update(str(k.get("id")) for k in matched)
        elif str(c.get("severity") or "").lower() in BLOCKING:
            false += 1
    out.update(review_true=true, review_false=false, review_key_hits=sorted(hits))
    return out
