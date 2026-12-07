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
    S   BUILD-AGENT STAFFING only: T4's ranker picks the build agent      design time
        from the templates; the build runs as that agent's shipped role,
        with no template text and nothing installed

TWO PLACES, MEASURED APART. Design time (S) is a template used to decide WHO builds. Run time
(B, C, DB, DC) is text injected into EVERY model call of the build. The decision table
(matrix.decide) is per place and per model. The design panel's seats (T8) are NOT measured: a
code task holds no design meeting.

THE SAME BASELINE FOR EVERY ARM. Nothing is installed on the bench project for any arm: no
template, no playbook skill, no MCP grant. A, B, C, DB and DC run as BOSS's default builder; S
alone runs as the role it staffed (the shipped role, no template on it), because who builds is
what S changes. So each arm differs from A only in the text it names, or, for S, the agent.

THE ONE SEAM. A run-time arm's text goes into the build's shared task-context block
(governed_code_task_service._render_ctx_block), which every stage of the pipeline sends
verbatim: implement, tests, review, security, acceptance and every repair round. Nothing else in
the product reads it, and with no arm active the block is byte for byte what it was. The bench
sets it per build (`injecting`), in its own process, never in an install.

Everything here is pure: no database, no model, no network. It reads the template catalogue and
the fixture tree from disk.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import threading
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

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


# ── staffing (design time): the same rankers T4 and T8 use ────────────────────────────────────

def _as_agent(t: dict[str, Any]) -> dict[str, Any]:
    """A template as step_staffing.rank reads an agent: its words are the linked template's."""
    return {"role_key": t["id"], "name": t["name"], "team": t.get("division_label") or "",
            "template": {"name": t["name"], "description": t.get("description") or "",
                         "division_label": t.get("division_label") or "",
                         "vibe": t.get("vibe") or ""}}


def catalogue_pool(settings: Any, role_keys: Iterable[str]) -> list[dict[str, Any]]:
    """The catalogue's templates written for these role keys (the step's kin)."""
    from ..services import agent_templates

    wanted = {str(r).strip().lower() for r in role_keys}
    return [t for t in agent_templates.catalogue(settings) if t["role_key"] in wanted]


def staff(settings: Any, brief: str, *, build_roles: Iterable[str],
          review_roles: Iterable[str], tree: Optional[Path] = None) -> dict[str, Any]:
    """Who the templates would put on this task: the build agent and the reviewer, each by
    step_staffing.rank (T4: TF-IDF fit of the template to the brief and the step).
    Deterministic and free. `build_role` is the shipped role the build template was written for:
    the agent S runs the build as."""
    from ..services import step_staffing

    weights = step_staffing._idf(settings)  # noqa: SLF001 — the ranker's own catalogue weights

    def best(roles, step):
        templates = catalogue_pool(settings, roles)
        pool = [_as_agent(t) for t in templates]
        ranked = step_staffing.rank(brief, step, pool, weights=weights)
        role = next((t["role_key"] for t in templates if ranked and t["id"] == ranked[0]["role_key"]),
                    None)
        return (ranked[0]["role_key"] if ranked else None), role, ranked[:4]

    build, build_role, build_alts = best(build_roles, {"id": "implement",
                                                       "label": "implement the change"})
    review, _, review_alts = best(review_roles, {"id": "review_code", "label": "review the change"})
    return {"build": build, "build_role": build_role, "review": review,
            "build_ranked": build_alts, "review_ranked": review_alts,
            "staffed": staff_build(settings, brief, build_roles=build_roles, tree=tree,
                                   weights=weights)}


def staff_build(settings: Any, brief: str, *, build_roles: Iterable[str],
                tree: Optional[Path], weights: Any = None) -> dict[str, Any]:
    """Arm S's pick: who T4 would put on the build. With the ranker fix (PR #473:
    `step_staffing.stack_of_tree` and `choose`) the fixture's stack is passed and `choose`
    applies the stack, domain and surface checks, falling back to the plain agent (None) with
    `weak` set. Without it, the best-ranked template, as before, and the record says the fix is
    absent. {template, role, weak, suggested, ranker_fix}."""
    from ..services import step_staffing

    templates = catalogue_pool(settings, build_roles)
    pool = [_as_agent(t) for t in templates]
    step = {"id": "implement", "label": "implement the change"}
    role_of = {t["id"]: t["role_key"] for t in templates}
    fixed = hasattr(step_staffing, "choose") and hasattr(step_staffing, "stack_of_tree")
    if fixed and tree is not None:
        ranked = step_staffing.rank(brief, step, pool, weights=weights,
                                    stack=step_staffing.stack_of_tree(tree))
        pick = step_staffing.choose(ranked)
        template = pick.get("agent")
        return {"template": template, "role": role_of.get(template) if template else None,
                "weak": bool(pick.get("weak")), "suggested": pick.get("suggested"),
                "ranker_fix": "present"}
    ranked = step_staffing.rank(brief, step, pool, weights=weights)
    template = ranked[0]["role_key"] if ranked else None
    return {"template": template, "role": role_of.get(template) if template else None,
            "weak": None, "suggested": None, "ranker_fix": "absent"}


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

def arm_plan(arm: str, *, settings: Any, task: dict[str, Any], fixture_root: Path,
             fixture: dict[str, Any], staffing_cfg: dict[str, Any],
             sections: Optional[dict[str, list[str]]] = None, max_block_tokens: int = 3000,
             findings: Iterable[str] = ()) -> dict[str, Any]:
    """What `arm` does on `task`: {arm, place, block, block_tokens, budget_tokens, run_as,
    staffing, templates, sections}. `block` is what goes into every model call ('' for A and S);
    `run_as` is the role the build runs as (S only; None = BOSS's default builder, as A)."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}: one of {', '.join(ARMS)}")
    brief = f"{task.get('title', '')}\n{task.get('instructions', '')}"
    crew = staff(settings, brief, build_roles=staffing_cfg.get("build_roles") or (),
                 review_roles=staffing_cfg.get("review_roles") or (), tree=fixture_root)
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
    return {
        "arm": arm, "place": ARM_INFO[arm]["place"], "label": ARM_INFO[arm]["label"],
        "block": block, "block_tokens": estimate_tokens(block),
        "block_sha256": hashlib.sha256(block.encode()).hexdigest(),
        "budget_tokens": budget,
        # S runs as the role its pick was written for; a pick of "the plain agent" (the ranker
        # fix's fallback) is BOSS's default builder, as A.
        "run_as": crew["staffed"]["role"] if ARM_INFO[arm]["staffed"] else None,
        "staffing": crew,
        "templates": ({s: t["id"] for s, t in picked.items()} if arm in ("B", "C")
                      else {"build": crew["staffed"]["template"]} if arm == "S" else {}),
        "sections": {s: p["sections"] for s, p in parts.items()} if arm in ("B", "C") else {},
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
