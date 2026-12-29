"""What the console walk presses in each area, and what it must SEE afterwards.

THE INCIDENT. The first walk chose its actions by a CSS heuristic — buttons whose class token
was exactly `primary` — and a press only had to avoid errors for two seconds. Across thirty-six
areas it pressed eight buttons (three unlabelled), never "Advance now" (`class="cap-btn"`), never
"Create agent" (`class="cap-btn roster-new"`), and passed every button that did nothing. So the
screens boss-1 failed on were reported clean.

THE DESIGN. Every area in ConsoleShell's AREAS has an entry here, chosen deliberately:
  * Press   — a control found by data-testid, pressed, and an OUTCOME the operator would look
              for: a selector that must become visible (`expect`), a list that must grow
              (`grows`), or — when nothing more specific exists — the area's text must change.
              A press with no visible result fails, with the sentence "pressing X showed nothing".
  * Journey — the area's real job is a multi-step journey (journeys.py); named here so the
              area's entry points at it.
  * NothingToPress — the area is read-only, or has nothing to press until data exists, said in a
              sentence. Kept deliberately rare and always explained.
The self-test enumerates every discovered area against this table and every testid against the
console source (`source` / `expect_source`, files under apps/web), so a new area without a
declared action, or a renamed testid, fails in seconds — not after a forty-minute walk.

`write=True` marks a press that changes state; on a live install it is only made with
--allow-writes. `unless` names a selector that means the action has already been done (a
"seed the demo" button that disappears once there is data).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Union


@dataclass(frozen=True)
class Press:
    testid: str                     # exact, or a prefix ending in "*" (first match pressed)
    source: str                     # file under apps/web that declares it
    expect: Optional[str] = None    # selector that must become visible; None → text must change
    expect_source: str = ""         # file declaring the testids named in `expect` (default source)
    grows: Optional[str] = None     # selector whose count must increase instead
    fill: tuple[tuple[str, str], ...] = ()   # (testid, text) typed before the press
    then: tuple[str, ...] = ()      # testids pressed after it (a suggestion fills, Send sends)
    then_source: str = ""           # file declaring the `then` testids (default source): a press
                                    # that opens a dialog and then presses inside it
    opens: bool = False             # a <details>: open it (click only when closed)
    write: bool = False
    unless: Optional[str] = None    # visible → the action was already done; not a failure
    unless_source: str = ""         # file declaring the testids in `unless` (default expect_source)
    # Declared in a file the Community export removes (scripts/community_export_manifest.json):
    # not pressed when the API says it is Community, and its source may be absent there.
    paid_only: bool = False
    why: str = ""


@dataclass(frozen=True)
class Journey:
    name: str                       # a name in journeys.JOURNEYS


@dataclass(frozen=True)
class NothingToPress:
    reason: str


Entry = Union[Press, Journey, NothingToPress]


def _tid(name: str) -> str:
    return f'[data-testid="{name}"]'


PRIMARY_ACTIONS: dict[str, tuple[Entry, ...]] = {
    "overview": (
        # `Ideas` is a button now (command-center spec §4.6), not a <details>: pressed, not opened.
        Press("askboss-examples", "app/ask-boss-hero.tsx",
              expect=_tid("askboss-default-workflow"),
              why="the ask box's worked examples; asking itself starts real work"),
        # The Command Center's own presses (cc v2).
        # All n opens the templates' own gallery page (rails.tsx `Gallery`), not the composer's
        # Ideas popover any more: the live walk waited 30s for [askboss-ideas] after it.
        Press("cc-templates-all", "app/command-center/rails.tsx", expect=_tid("cc-gallery"),
              why="All n opens the template gallery"),
        Press("cc-dot-budget", "app/command-center/cards.tsx",
              why="a Systems dot opens the area that fixes it (Budget)"),
        Journey("command_center_fits"),
    ),
    "code_tasks": (
        Press("fx-new-build", "app/code-tasks-ui.tsx", expect=_tid("fx-new-menu"),
              why="+ New build ▾ opens its doors: Plan it with Juno, a workflow, a direct change"),
        Press("fx-view-apps", "app/code-tasks-ui.tsx", expect=_tid("fx-apps"),
              expect_source="app/factory/apps-tab.tsx"),
        Press("fx-view-floor", "app/code-tasks-ui.tsx", expect=_tid("fx-floor"),
              expect_source="app/factory/floor.tsx"),
        Press("fx-build-row-*", "app/factory/build-row.tsx", expect=_tid("fx-cockpit"),
              expect_source="app/factory/cockpit.tsx",
              # Nothing to open: "Nothing building", or on an install with no build ever,
              # "No builds yet" (both on the Floor).
              unless=f'{_tid("fx-nothing-building")}, {_tid("fx-no-builds")}',
              unless_source="app/factory/floor.tsx",
              why="a build row opens that build's cockpit"),
    ),
    "delivery_workflows": (
        # Workflow Studio S4: the five tabs became Runs and Library; designing starts in the
        # Library (+ New workflow, and its Steps view for steps of your own).
        Press("dw-tab-library", "app/delivery-workflows-ui.tsx", expect=_tid("wf-library"),
              expect_source="app/workflows/library.tsx"),
        Journey("step_bindings"),
        Journey("step_agents"),
        Journey("workflow_build"),
        Journey("designer_control_flow"),
        Journey("advance_now"),
    ),
    "workforce": (
        # One + New agent dialog (Workflow Studio S4) replaced the wizard and Agent Studio's
        # Create agent (the retired `studio` area's press).
        Press("wf-new-agent", "app/workforce-ui.tsx", expect=_tid("agent-quick-create"),
              expect_source="app/agent-quick-create.tsx"),
        # MOVED HERE: the retired Team structure area (`org_chart`) pressed "Add agent from
        # template"; its templates are the New agent dialog's From template tab now.
        Press("wf-new-agent", "app/workforce-ui.tsx", then=("aq-tab-template",),
              then_source="app/agent-quick-create.tsx", expect=_tid("aq-templates"),
              expect_source="app/agent-quick-create.tsx",
              why="agent templates: + New agent › From template"),
        # Agents home (agents-home spec §3.1): four tabs, each with the surface it must show.
        Press("agents-view-live", "app/workforce-ui.tsx", expect=_tid("ag-live"),
              expect_source="app/agents/live-board.tsx"),
        Press("agents-view-directory", "app/workforce-ui.tsx", expect=_tid("roster-grid"),
              expect_source="app/agents/roster-zones.tsx"),
        Press("agents-view-org", "app/workforce-ui.tsx", expect=_tid("ag-zones"),
              expect_source="app/agents/org-teams.tsx"),
        # Organization (org-view spec §7.3): Teams · Flow · Lines and the window chips.
        # Agents opens on Live, so each Organization control is reached through its tab (the
        # live walk found these three "not on screen" when pressed from a fresh load).
        Press("agents-view-org", "app/workforce-ui.tsx", then=("ag-org-flow",),
              then_source="app/agents/org-view.tsx", expect=_tid("ag-flow"),
              expect_source="app/agents/org-flow.tsx"),
        Press("agents-view-org", "app/workforce-ui.tsx", then=("ag-org-lines",),
              then_source="app/agents/org-view.tsx",
              expect=f'{_tid("org-tree")}, {_tid("org-empty")}', expect_source="app/workforce-ui.tsx"),
        Press("agents-view-org", "app/workforce-ui.tsx", then=("ag-org-days-30",),
              then_source="app/agents/org-view.tsx", expect=_tid("ag-orgteams"),
              expect_source="app/agents/org-teams.tsx"),
        Press("agents-view-activity", "app/workforce-ui.tsx", expect=_tid("ag-river"),
              expect_source="app/agents/activity-river.tsx"),
        Journey("agent_with_skill"),
        Journey("agent_update"),
        Journey("live_gate"),
    ),
    # Projects (BOSSAPP-914): the list and one project's page.
    "projects": (
        Press("px-filter-working", "app/projects/projects-home.tsx",
              expect='[data-testid="px-filter-working"][aria-pressed="true"]',
              why="the filter chips narrow the project cards; the chosen one says so"),
    ),
    "project": (
        # Findings is a tab in both the v2 and the legacy tab sets (lib/project-experience.ts).
        Press("px-tab-findings", "app/projects/project-page.tsx", expect=_tid("px-panel-findings")),
    ),
    # Agents at work (AUTONOMOUS_AGENTS_SPEC.md §7.1): Stalled work is the Shepherd's board.
    "agent_ops": (
        Press("aa-view-stalled", "app/agent-ops/agent-ops-home.tsx",
              expect=f'{_tid("sw-stalled")}, {_tid("sw-stalled-loading")}',
              expect_source="app/agent-ops/stalled-work.tsx"),
    ),
    # Operation Vigil: Tasks opens New task on its own page; Health & Reports is tabs.
    "tasks": (
        Press("vg-new-task", "app/vigil/tasks-home.tsx", expect=_tid("vg-new-close"),
              expect_source="app/vigil/new-task.tsx",
              why="New task opens the task wizard (its Back control shows it opened)"),
    ),
    "health": (
        Press("vg-tab-reports", "app/vigil/health-home.tsx",
              expect='[data-testid="vg-tab-reports"][aria-selected="true"]'),
    ),
    "knowledge": (
        Press("kg-tab-rules", "app/knowledge/graph-area.tsx",
              expect='[data-testid="kg-tab-rules"][aria-selected="true"]'),
    ),
    "self_fixes": (
        NothingToPress("A list of the fixes BOSS made to itself; each row opens one, and rows "
                       "exist only once a self-fix has run."),
    ),
    # Get started (the Welcome, its own area): Setup opens the full Setup board.
    "welcome": (
        Press("su-welcome-setup", "app/setup/welcome.tsx",
              expect='[data-testid="su-board"][data-layout="setup"]',
              expect_source="app/setup/setup-board.tsx"),
    ),
    "decisions": (
        Press("decision-filter-all", "app/decision-inbox-ui.tsx",
              expect='[data-testid="decision-filter-all"].active'),
    ),
    # Infra and Observability (infra-observability spec §9.3). `delivery` and `monitoring` were
    # these two screens' old ids; their links redirect (app/legacy-areas.ts).
    "infra": (
        Press("infra-add", "app/infra/fleet.tsx", expect=_tid("infra-add-host")),
        Press("infra-ask", "app/infra/fleet.tsx", expect=_tid("infra-ask-starter")),
        Press("inf-deploy-new", "app/infra/deploys.tsx", expect=_tid("inf-deploy-sheet"), why="opens the one deploy sheet (testId prop)",
              expect_source="app/infra/deploy-sheet.tsx"),
    ),
    "observability": (
        Press("obs-win-7d", "app/observability/obs-home.tsx",
              expect='[data-testid="obs-win-7d"][aria-checked="true"]'),
        Press("obs-ask", "app/observability/pulse.tsx", expect=_tid("obs-ask-starter")),
        Press("obs-check-config", "app/observability/sources.tsx", expect=_tid("obs-check-result"),
              why="Sources tab: the health-check dry-run answers in rows"),
    ),
    "activity": (
        # The Log's Errors view is a token in the query bar; the chip says it is chosen.
        Press("lx-view-errors", "app/activity/log-explorer.tsx",
              expect='[data-testid="lx-view-errors"][aria-pressed="true"]'),
    ),
    "discovery": (
        Press("dossier-filter-promising", "app/discoveries-ui.tsx",
              expect='[data-testid="dossier-filter-promising"][aria-pressed="true"]'),
    ),
    "meetings": (
        # The convene form is always on screen now (the Panels hero); Manage seats opens.
        Press("meeting-manage-seats", "app/meeting-room-ui.tsx", expect=_tid("meeting-manage")),
    ),
    "agent": (
        Press("agent-suggest-*", "app/agent-ui.tsx", write=True, then=("agent-send",),
              expect='[data-testid="agent-message-assistant"]',
              why="a suggested question fills the composer; sent, the chat must answer"),
    ),
    "dashboard": (
        NothingToPress("A read-only cross-phase snapshot (budget, queue, work, proof, health); "
                       "it has no controls."),
    ),
    "work": (
        NothingToPress("The task board's rows each open a run's trace, and rows exist only once "
                       "work has run; the area itself has no other control."),
    ),
    "portfolio": (
        Press("wo-add-work", "app/work-orchestration-ui.tsx", opens=True,
              expect='[data-testid="wo-add-work"] form'),
    ),
    "processes": (
        Press("agent-process-add-step", "app/agent-process-ui.tsx",
              grows=_tid("agent-process-builder-step")),
    ),
    "shepherd": (
        Press("shepherd-sweep", "app/shepherd-ui.tsx", write=True,
              why="'Re-examine failures' must say what it found, even when it is nothing"),
    ),
    # `reliability` and `ai-sre` folded into Health & Reports as its Incidents and AI SRE tabs
    # (Operation Vigil, operator 2026-12-11); their old links redirect (app/legacy-areas.ts).
    "reports": (
        Press("rep-tab-*", "app/reports-ui.tsx", expect=".rep-tab.active"),
    ),
    # Skills & MCP is the one home for skills and MCP servers ("kit links"): skills by outcome
    # or All skills, and the MCP servers section (BOSSAPP-1477). The old screen's "ask the agent
    # to write a skill" is Add skill › Describe.
    "skills": (
        Press("kit-skills-all", "app/skills/kit-home.tsx", expect=_tid("kit-library"),
              expect_source="app/skills/library.tsx"),
        Press("kit-add-skill-btn", "app/skills/kit-home.tsx", then=("kit-add-skill-describe",),
              then_source="app/skills/add-skill-sheet.tsx", expect=_tid("agent-send"),
              expect_source="app/agent-ui.tsx",
              why="Describe asks BOSS to draft a skill: the dock must open on that question"),
        Journey("skill_create"),
        Journey("mcp_register"),
    ),
    "setup": (
        Press("su-test-all", "app/setup/setup-board.tsx", expect=_tid("su-verdict"),
              why="Setup re-checks every row and answers with one verdict"),
        Journey("setup_first_run"),
        Journey("setup_replace_token"),
        Journey("setup_deep_links"),
    ),
    "budget": (
        # Pace: ⋯ → Edit → Apply writes the same set_intensity the old slider did; the editor
        # closes and the row shows the value it now runs at.
        Press("gv-more-pace", "app/govern/control-board.tsx", write=True,
              then=("gv-edit-pace", "gv-pace-apply"), expect=_tid("gv-value-pace")),
    ),
    "comms": (
        Press("slack-render", "app/phase3-ui.tsx",
              fill=(("slack-persona", "E2E"), ("slack-body", "All systems green.")),
              expect='[data-testid="slack-render-result"][data-ok="true"]'),
    ),
    "ops": (
        Press("eval-run", "app/phase2-ui.tsx", write=True, expect=_tid("eval-latest")),
        # The Factory scale card moved here when the Coding Pipeline page folded into
        # Setup › Model routing (docs/product/MODEL_ROUTER.md).
        Press("chunk-plan", "app/phase3-ui.tsx", fill=(("chunk-title", "E2E chunk plan"),),
              expect='[data-testid="chunk-plan-result"][data-ok="true"]'),
    ),
    "assurance": (
        Press("assurance-seed", "app/assurance-ui.tsx", write=True,
              expect=_tid("assurance-cases"), unless=_tid("assurance-cases")),
    ),
    "org": (
        NothingToPress("Every action here installs, exports, delegates or grants access (packs, "
                       "modules, break-glass); none has a safe press with a checkable result, "
                       "and Export answered nothing visible in the first probe — a known gap."),
    ),
    "github": (
        Press("ghx-setup", "app/github-operations-ui.tsx", opens=True,
              expect='[data-testid="ghx-setup"] form'),
    ),
    # ?area=capabilities lands on Skills & MCP (app/legacy-areas.ts): servers are registered
    # there. Its press is the page head's Add MCP server; mcp_register runs from Skills.
    "capabilities": (
        Press("kit-add-mcp-btn", "app/skills/kit-home.tsx", expect=_tid("kit-add-mcp"),
              expect_source="app/skills/add-mcp-sheet.tsx"),
    ),
    "sandboxes": (
        NothingToPress("Lists live sandboxes, each opening its working tree; a stack with no "
                       "running build has none."),
    ),
    "foundations": (
        NothingToPress("The design-token reference: colour, type and spacing, read-only."),
    ),
    "components": (
        Press("ds-open-modal", "app/design-system-showcase.tsx", expect=_tid("ds-modal")),
    ),
    "enterprise": (
        Press("soc2-collect", "app/phase4-paid-ui.tsx", write=True, paid_only=True,
              expect='[data-testid="soc2-result"][data-ok="true"]'),
        NothingToPress("On Community this area is identity-provider, SCIM and rollout forms that "
                       "change who can sign in; none is pressed by a walk."),
    ),
}

_TESTID_IN_SELECTOR = re.compile(r'data-testid="([^"]+)"')


def selector_for(testid: str) -> str:
    if testid.endswith("*"):
        return f'[data-testid^="{testid[:-1]}"]'
    return f'[data-testid="{testid}"]'


_TEMPLATE_PREFIX = re.compile(r"data-testid=\{`([\w-]*)\$\{")


def declared_in_source(source_text: str, testid: str) -> bool:
    """`data-testid="x"`; for a prefix `x-*` a template literal starting `x-${`; and for an
    exact id made by a template (`activity-level-error` from `activity-level-${value}`), a
    template literal whose fixed start is a prefix of it."""
    if testid.endswith("*"):
        return f"data-testid={{`{testid[:-1]}${{" in source_text
    if f'data-testid="{testid}"' in source_text:
        return True
    if f'testid="{testid}"' in source_text:
        return True   # a component prop forwarded to data-testid (phase3-ui's <Result testid=…>)
    if f'testId="{testid}"' in source_text or f'testId: "{testid}"' in source_text:
        return True   # a testId prop or menu-item field forwarded to data-testid (infra/kit's Sheet, Menu)
    if f'testid: "{testid}"' in source_text:
        return True   # a tab list's field rendered as data-testid={t.testid} (Agents' view tabs)
    if testid in _area_head_tabs(source_text):
        return True   # infra/kit's AreaHead draws `${area}-tab-${t.key}` for each tab declared here
    return any(prefix and testid.startswith(prefix)
               for prefix in _TEMPLATE_PREFIX.findall(source_text))


_AREA_HEAD = re.compile(r'<AreaHead\s+area="([\w-]+)"')
_TAB_KEY = re.compile(r'\bkey:\s*"([\w-]+)"')


def _area_head_tabs(source_text: str) -> set[str]:
    """`<AreaHead area="kg" tabs={TABS}>` with `{ key: "rules", … }` in the same file renders
    `kg-tab-rules` (app/infra/kit.tsx); its template starts with `${area}`, so no fixed prefix."""
    areas = _AREA_HEAD.findall(source_text)
    return {f"{a}-tab-{k}" for a in areas for k in _TAB_KEY.findall(source_text)} if areas else set()


def fixed_start(testid: str) -> str:
    """`aw-mcp-${server.mcp_server_id}` → `aw-mcp-`: the part a page and a journey share. The
    variable after it is the page's own business (round three's arrival check compared it and
    never saw `aw-mcp-${server.mcp_server_id}` arrive because it looked for `${server.id}`)."""
    return testid.split("${", 1)[0]


def rendered_in_source(source_text: str, testid: str) -> bool:
    """Is a control with this testid rendered by the file? A plain id must appear quoted; a
    template id is matched by its fixed start EXACTLY — `aw-${x}` does not render `aw-mcp-…` —
    written as a template literal or as a string concatenation."""
    if "${" not in testid:
        return declared_in_source(source_text, testid)
    start = fixed_start(testid)
    if start in set(_TEMPLATE_PREFIX.findall(source_text)):
        return True
    return re.search(r"data-testid=\{\s*[\"']" + re.escape(start) + r"[\"']\s*\+",
                     source_text) is not None


def selector_testids(selector: Optional[str]) -> list[str]:
    return _TESTID_IN_SELECTOR.findall(selector or "")


__all__ = ["PRIMARY_ACTIONS", "Press", "Journey", "NothingToPress", "Entry", "selector_for",
           "declared_in_source", "rendered_in_source", "fixed_start", "selector_testids"]
