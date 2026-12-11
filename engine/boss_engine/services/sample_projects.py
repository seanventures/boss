"""SAMPLE PROJECTS FROM THE CONSOLE (BOSSAPP-1592, epic 1587; wireframes H–M, gaps A7–A16).

One button sets a sample up: the project, its code (shipped in the image, committed on this
machine), its workflow pack and agents (with Passports), staging and production config targets
on a bundled stand-in gateway, and the approval seats. Each is one ROW the console shows turning
done or failed; a failed row never undoes the others and offers its fix in place (wireframe L).

EVERY ROW IS THE PUBLIC PATH. A row does what the route a person would press does, through the
same service function and after the same permission check, never a direct write:
  project    POST /v1/projects (projects.create, sample_key: find-or-create)
  repo       POST /v1/projects/{p}/local-repo/import (local_projects; the code ships in the image)
  workflow   POST /v1/delivery-workflows/catalogue/install + the pack install (workflow_marketplace)
  agents     the pack's role agents and their Passports (shipped_cast, passports)
  gateway    the bundled stand-in (standin_gateway), or the person's own gateway, preflighted
  targets    POST /v1/projects/{p}/config-targets (config_deploy.create_config_target + the resume)
  approvers  PUT /v1/identity/seats/{seat} (approvals.set_seat), only for a VACANT seat, and only
             ever the person setting the sample up: an agent never names an approver it controls.
             Production still needs approvers who did not start the run; the sample asks the
             person to name one (`approvals_view`).

RUNNING TWICE finds the sample (projects.sample_key) and resumes: a row already done says so and
writes nothing. Reset to start puts the repo and the stand-ins' files back as shipped.

The banking samples (Data quality, AML) are the same shape with a Knowledge row: the Knowledge
Graph's own loaders (dq_platform.load_platform, aml_sample.load_sample), which add the pack, its
connectors and its workflows.
"""
from __future__ import annotations

import contextvars
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

GATEWAY = "api-partner-onboarding"
WORKFLOW_KEY = "onboard_config_file"
#: The BOSS pack the API partner onboarding sample adds (workflow_marketplace.SHIPPED_PACKS).
GATEWAY_PACK = "api-gateway-onboarding"
GATEWAY_APP = "Northgate Gateway"


def _templates_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "templates" / "samples"
        if candidate.is_dir():
            return candidate
    return here.parents[3] / "templates" / "samples"


def sample_dir(name: str) -> Path:
    return _templates_root() / name


# ── the registry ───────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Sample:
    key: str
    title: str
    line: str
    minutes: int
    icon: str
    kind: str                       # app | gateway | data
    project_name: str
    description: str
    project_type: str = "app"
    creates: tuple[tuple[str, str, str], ...] = ()    # (kind, label, detail)
    rows: tuple[tuple[str, str, str], ...] = ()       # (key, label, detail) — the confirm's list
    open_tab: str = ""
    #: The BOSS pack (workflow_marketplace.SHIPPED_PACKS) this sample project sets up: its
    #: Library card's "Set up the sample project" opens THIS sample (wireframe A5/G3). The one
    #: place the pack → sample link is kept; the pack listing reads it (sample_for_pack).
    pack: str = ""


SAMPLES: dict[str, Sample] = {
    "hello-world": Sample(
        key="hello-world", title="Hello world", minutes=8, icon="code", kind="app",
        line="Watch BOSS build a one-page app from plan to PR.",
        project_name="Hello World", description="BOSS's Hello World sample.",
        creates=(("project", "Project", "Hello World"), ("repo", "Repo", "On this machine"),
                 ("workflow", "Workflow", "Feature delivery"))),
    GATEWAY: Sample(
        key=GATEWAY, title="API partner onboarding", minutes=2, icon="plugs-connected",
        kind="gateway", pack="api-gateway-onboarding",
        line="A partner sends a gateway config; BOSS checks, fixes and ships it.",
        project_name=GATEWAY_APP,
        description=("Sample: API partner onboarding on the Northgate sample gateway. A partner's "
                     "tenant config is checked with gwlint, fixed where BOSS may, merged, "
                     "deployed to staging, contract-tested, then approved for production."),
        creates=(("project", "Project", "Northgate Gateway (sample)"),
                 ("repo", "Repo", "Northgate gateway (Go) + gwlint and its 20 rules, on this machine"),
                 ("workflow", "Workflow", "Onboard a config file + API gateway onboarding pack"),
                 ("gateway", "Gateway", "Stand-in staging + production on this host"),
                 ("files", "Files", "The partner's bad, corrected and unsafe tenant files")),
        rows=(("project", "Project", "Northgate Gateway (sample)"),
              ("repo", "Repo", "Northgate gateway (Go) + gwlint · on this machine"),
              ("workflow", "Workflow", "API partner onboarding · Fix, Checks, Merge, Staging, "
                                       "Contract tests, Production"),
              ("agents", "Agents", "The workflow's agents · with Passports"),
              ("gateway", "Gateway", "Stand-in Northgate on this host · ports picked by BOSS"),
              ("targets", "Targets", "Staging + production · config directory · reload + health"),
              ("approvers", "Approvers", "Org-wide: you become the organization's CEO and CAO "
                                         "approver where a seat is vacant; production still needs "
                                         "people who did not start the run"))),
    "data-quality": Sample(
        key="data-quality", title="Data quality RCA", minutes=3, icon="database", kind="data",
        pack="banking-dq",
        line="Root-cause a failed DQ check and escalate what stays open.",
        project_name="Data quality", project_type="knowledge_graph", open_tab="documents",
        description="Sample: a bank's data platform, its DQ monitor and the DQ RCA workflows.",
        creates=(("project", "Project", "Data quality (sample)"),
                 ("data", "Data", "The DQ platform: tables, checks, exceptions (synthetic)"),
                 ("workflow", "Workflows", "Banking Data Quality pack: RCA, escalation, intake"),
                 ("connectors", "Connectors", "DQ Monitor, Profile Service · stand-ins")),
        rows=(("project", "Project", "Data quality (sample)"),
              ("knowledge", "Knowledge", "DQ platform into the Knowledge Graph · connectors · "
                                         "Banking Data Quality pack"),
              ("agents", "Agents", "The workflows' agents · with Passports"))),
    "aml": Sample(
        key="aml", title="AML investigation", minutes=3, icon="detective", kind="data",
        pack="banking-aml",
        line="Investigate an alert across KYC, transactions and cases.",
        project_name="AML investigation", project_type="knowledge_graph", open_tab="documents",
        description="Sample: synthetic AML alerts, customers and transactions, and the AML "
                    "alert investigation workflow.",
        creates=(("project", "Project", "AML investigation (sample)"),
                 ("data", "Data", "Customers, accounts, transactions, 3 open alerts (synthetic)"),
                 ("workflow", "Workflow", "AML alert investigation"),
                 ("connectors", "Connectors", "Case management, KYC, transactions · stand-ins")),
        rows=(("project", "Project", "AML investigation (sample)"),
              ("knowledge", "Knowledge", "AML sample into the Knowledge Graph · connectors · "
                                         "AML alert investigation"),
              ("agents", "Agents", "The workflow's agents · with Passports"))),
}

def sample_for_pack(pack_id: Any) -> Optional[str]:
    """The sample project a BOSS pack's Library card sets up (Sample.pack), or None."""
    return next((s.key for s in SAMPLES.values() if s.pack and s.pack == str(pack_id or "")), None)


#: SAMPLES ON THE WAY (wireframe H's fifth card): shown in the gallery, greyed, "Coming soon";
#: never set up (they are not SAMPLES, so every setup route says unknown_sample). Kept apart from
#: `items` so nothing that lists samples to set up (Presets, the start sheet) offers one.
COMING_SOON: tuple[dict[str, str], ...] = (
    {"key": "regulatory", "title": "Regulatory compliance", "icon": "scales",
     "line": "Trace a regulation to the rules, code and data it touches."},
)

#: The partner's files the API partner onboarding sample ships (templates/samples/northgate-gateway/partner).
PARTNER_FILES: dict[str, dict[str, Any]] = {
    "partner-bad": {
        "file": "lumen-pay.bad.yaml", "label": "Start with the bad file", "title": "Onboard the bad file",
        "line": "The partner's first config, with findings.",
        "expect": ["Checks", "Fix what BOSS may", "!You: what it may not", "Stops"]},
    "partner-corrected": {
        "file": "lumen-pay.corrected.yaml", "label": "Start with the corrected file",
        "title": "Onboard the corrected file", "line": "The same config, fixed by the partner.",
        "expect": ["Checks pass", "Merge", "Staging", "Contract tests", "!Production"]},
    "partner-unsafe": {
        "file": "lumen-pay.unsafe.yaml", "label": "Start with the unsafe file",
        "title": "Onboard the unsafe file",
        "line": "An inline secret, an admin route with no auth, wildcard CORS: a finding only a "
                "person may close.",
        "expect": ["Checks", "!Findings stay blocking", "Never production unreviewed"]},
}
TRY_TITLE = "Lumen Pay tenant onboarding"
TRY_DIRECTIVE = "Get Lumen Pay's tenant file through our checks so we can onboard them."
TRY_TARGET = "config/tenants/lumen-pay.yaml"


def samples_enabled(connection: Any, org_id: str, project_id: Optional[str] = None) -> bool:
    """The org's "BOSS samples" switch (G11; Setup › Features), the Library's own reading of it
    (workflow_marketplace.samples_enabled): at the project open now, else the org's first
    project. On by default."""
    from . import workflow_marketplace

    pid = project_id
    if pid:
        inside = connection.execute(text(
            "SELECT 1 FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
            "WHERE p.id = :p AND w.org_id = :o"), {"p": pid, "o": org_id}).first()
        pid = pid if inside else None
    if not pid:
        pid = connection.execute(text(
            "SELECT p.id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
            "WHERE w.org_id = :o AND p.archived_at IS NULL ORDER BY p.created_at, p.id LIMIT 1"),
            {"o": org_id}).scalar()
    if not pid:
        return True
    return workflow_marketplace.samples_enabled(connection, str(pid))


def get(key: str) -> Sample:
    sample = SAMPLES.get(str(key or ""))
    if sample is None:
        raise SampleError(404, "unknown_sample", f"BOSS has no sample called {key!r}.")
    return sample


class SampleError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def body(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}


# ── the adapter to Flow 1's pack install ─────────────────────────────────────────────────────

def install_pack(connection: Any, project_id: str, pack_id: str, actor: str, *,
                 may_enable: bool = False) -> Optional[dict]:
    """Add BOSS pack `pack_id` to the project through the Library's own Add
    (workflow_marketplace.add_pack), nothing when it is here already. `may_enable` only for a
    person who holds skill:manage and agent_ability:assign; otherwise what only an Owner may
    turn on comes back as `owner_needs`."""
    from . import workflow_marketplace

    if workflow_marketplace.is_installed(connection, project_id, pack_id):
        return None
    return workflow_marketplace.add_pack(connection, project_id, pack_id, actor,
                                         may_enable=may_enable)


# ── reading what exists ───────────────────────────────────────────────────────────────────────

def existing_project(connection: Any, org_id: str, key: str) -> Optional[dict[str, Any]]:
    """The org's project for this sample (projects.find_sample: keyed, or a Hello World made
    before samples carried a key, UI re-walk S-3), with its run count; None."""
    from .projects import find_sample

    row = find_sample(connection, org_id, key)
    if row is None:
        return None
    runs = connection.execute(text("SELECT count(*) FROM workflow_runs WHERE project_id = :p"),
                              {"p": row["id"]}).scalar() or 0
    created = row["created_at"]
    return {"project_id": str(row["id"]), "name": row["name"], "runs": int(runs),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created}


def add_config_target(connection: Any, settings: Any, project_id: str, environment: str, *,
                      directory: str, reload_url: str, health_url: str, actor: str,
                      host_id: Optional[str] = None) -> dict[str, Any]:
    """What POST /v1/projects/{p}/config-targets does after its permission check (the caller
    checked deployment_target:manage, and deployment:production for production): the target
    made by config_deploy.create_config_target, and any run waiting on it resumed now."""
    from . import config_deploy

    created = config_deploy.create_config_target(
        connection, settings, project_id=project_id, app_name=GATEWAY_APP,
        environment=environment, directory=directory, reload_url=reload_url or None,
        health_url=health_url, actor=actor, host_id=host_id)
    point = connection.begin_nested()
    try:
        from . import deploy_target_preflight

        created["resumed"] = deploy_target_preflight.target_added(connection, project_id)
        point.commit()
    except Exception:  # noqa: BLE001 — the watcher's probe finds it either way
        point.rollback()
        created["resumed"] = []
    return created


def repoint_target(connection: Any, target_id: str, *, reload_url: Optional[str],
                   health_url: str, actor: str, directory: Optional[str] = None,
                   host: Optional[dict[str, Any]] = None) -> None:
    """Point a sample's config target at its gateway again (the stand-in moved, or the person
    connected their own): its URLs, and — `directory` given, already checked by connect_plan or
    built by BOSS — its folder and host. The same row, audited."""
    import json

    from .config_deploy import TARGET_KIND, _loads
    from .core import emit_event

    row = connection.execute(text("SELECT project_id, required_resources FROM deployment_targets "
                                  "WHERE id = :i FOR UPDATE"), {"i": target_id}).mappings().first()
    if row is None:
        return
    resources = []
    for res in _loads(row["required_resources"], []) or []:
        if isinstance(res, dict) and res.get("kind") == TARGET_KIND:
            res = {**res, "reload_url": reload_url or None}
            if directory:
                res = {**res, "directory": directory, "transport": "ssh" if host else "local"}
        resources.append(res)
    connection.execute(text(
        "UPDATE deployment_targets SET required_resources = CAST(:r AS JSONB), "
        "health_checks = CAST(:h AS JSONB), domains = CAST(:d AS JSONB), status = 'active', "
        "updated_at = now() WHERE id = :i"),
        {"r": json.dumps(resources), "d": json.dumps([health_url]),
         "h": json.dumps([{"url": health_url, "expected_status": 200}]), "i": target_id})
    if directory:
        ref = (f"{host.get('ssh_user') or 'root'}@{host['address']}:{int(host.get('ssh_port') or 22)}:"
               f"{directory}" if host else f"local:{directory}")
        from .deployment_fleet import move_target_to_host

        move_target_to_host(connection, target_id, host, target_ref=ref)
    emit_event(connection, str(row["project_id"]), "deployment_target.repointed", actor,
               "deployment_target", target_id, {"health_url": health_url, "reload_url": reload_url})


def _target(connection: Any, project_id: str, environment: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, status, health_checks, required_resources, target_ref, host_id "
        "FROM deployment_targets "
        "WHERE project_id = :p AND app_name = :a AND environment = :e"),
        {"p": project_id, "a": GATEWAY_APP, "e": environment}).mappings().first()
    return dict(row) if row else None


def _target_urls(row: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    from .config_deploy import read_target

    try:
        cfg = read_target({**row, "target_kind": "config_dir", "app_name": GATEWAY_APP})
    except Exception:  # noqa: BLE001
        return None, None
    return cfg.reload_url, cfg.health_url


# ── the job: rows the console watches ────────────────────────────────────────────────────────

ROW_STATES = ("waiting", "running", "done", "failed", "skipped", "owner")


@dataclass
class Row:
    key: str
    label: str
    detail: str
    state: str = "waiting"
    line: str = ""
    error: str = ""
    fixes: list[dict[str, Any]] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "detail": self.detail, "state": self.state,
                "line": self.line, "error": self.error, "fixes": list(self.fixes),
                "needs": list(self.needs)}


@dataclass
class Job:
    id: str
    key: str
    org_id: str
    actor: str
    principal_id: Optional[str]
    rows: list[Row]
    options: dict[str, Any] = field(default_factory=dict)
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    state: str = "running"
    started_at: str = ""
    finished_at: Optional[str] = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: This process no longer owns the setup's row (another process took it): it stops at the
    #: next row and writes nothing more.
    lost: bool = False

    def view(self) -> dict[str, Any]:
        done = sum(1 for r in self.rows if r.state in ("done", "skipped", "owner"))
        return {"id": self.id, "sample_key": self.key, "project_id": self.project_id,
                "project_name": self.project_name, "state": self.state, "done": done,
                "total": len(self.rows), "failed": sum(1 for r in self.rows if r.state == "failed"),
                "rows": [r.view() for r in self.rows], "started_at": self.started_at,
                "finished_at": self.finished_at, "live": True}

    def row(self, key: str) -> Row:
        for r in self.rows:
            if r.key == key:
                return r
        raise SampleError(404, "unknown_row", f"The setup has no row {key!r}.")


#: The setups THIS process runs (their rows change in place as they run) and its recently
#: finished ones. WHICH SETUP IS AN ORG'S LATEST, AND WHETHER IT RUNS, IS sample_project_jobs
#: (BOSSAPP-1642): every process reads the saved view, a running setup is claimed by one process
#: (a partial unique index), and a setup whose owner process is gone is not running.
_JOBS: dict[str, Job] = {}
_JOBS_GUARD = threading.Lock()

#: The running setup saves its view this often (when it changed). A setup is interrupted only
#: when its owner process is gone; JOB_STALE_SECONDS of silence is shown, never acted on.
SAVE_SECONDS = 0.5
#: An unchanged view is still written this often (its heartbeat, shown as the save gap).
HEARTBEAT_SAVE_SECONDS = 10.0
JOB_STALE_SECONDS = 120.0
#: A final save that failed is retried this often, for at most FINAL_SAVE_RETRY_FOR.
FINAL_SAVE_RETRY_SECONDS = 2.0
FINAL_SAVE_RETRY_FOR = 900.0


class SetupRunning(Exception):
    """Another process runs this org's setup of the sample now (its view is `view`)."""

    def __init__(self, view: dict[str, Any]):
        super().__init__("setup running elsewhere")
        self.view = view


def _db():
    from ..shared_state import _connection

    return _connection(None)


class SetupTaken(Exception):
    """Another process owns this setup's row now: this one stops and writes nothing more."""


def _save(job: "Job", *, claim: bool = False) -> None:
    """Write the job's view (and, `claim`, take the org's one running slot for the sample).
    Only while the row is this process's, or no process runs it (a finished or interrupted
    setup is taken over by a retry): a row another live process runs is never overwritten, and
    SetupTaken says so."""
    import json

    from sqlalchemy import text as _t

    from .api_processes import current_id

    with job.lock:
        view, state, options = job.view(), job.state, dict(job.options)
    params = {"i": job.id, "o": job.org_id, "k": job.key, "p": current_id(), "s": state,
              "v": json.dumps(view, default=str), "opt": json.dumps(options, default=str),
              "a": job.actor, "pr": job.principal_id, "proj": job.project_id}
    with _db() as c:
        if claim:
            _expire_stale(c, job.org_id, job.key)
        written = c.execute(_t(
            "INSERT INTO sample_project_jobs (id, org_id, sample_key, owner_process, state, view, "
            "options, actor, principal_id, project_id) VALUES (:i, :o, :k, :p, :s, CAST(:v AS jsonb), "
            "CAST(:opt AS jsonb), :a, :pr, :proj) ON CONFLICT (id) DO UPDATE SET owner_process = :p, "
            "state = :s, view = CAST(:v AS jsonb), options = CAST(:opt AS jsonb), actor = :a, "
            "project_id = :proj, heartbeat_at = now() "
            "WHERE sample_project_jobs.owner_process = :p "
            "   OR sample_project_jobs.owner_process IS NULL "
            "   OR sample_project_jobs.state <> 'running' RETURNING id"), params).first()
    if written is None:
        raise SetupTaken(job.id)


def _expire_stale(c: Any, org_id: str, key: str) -> None:
    """A 'running' setup whose process is gone is not running any more."""
    from sqlalchemy import text as _t

    from .api_processes import is_alive, live_ids

    rows = c.execute(_t("SELECT id, owner_process FROM sample_project_jobs WHERE org_id = :o "
                        "AND sample_key = :k AND state = 'running'"),
                     {"o": org_id, "k": key}).all()
    live = live_ids(c) if rows else None
    for job_id, owner in rows:
        # ONLY A DEAD OWNER (api_processes.is_alive: its pid and start on this node, its beat
        # elsewhere, never before this process has settled). A live owner that cannot save for
        # a while (a pool or database problem) is still running its setup; the save gap is
        # shown, never acted on.
        if not is_alive(owner, live):
            c.execute(_t("UPDATE sample_project_jobs SET state = 'interrupted' WHERE id = :i "
                         "AND state = 'running'"), {"i": job_id})


def _final_state_only(job: "Job") -> None:
    """The smallest final write: the terminal state and when it finished, on our row."""
    import json

    from sqlalchemy import text as _t

    from .api_processes import current_id

    with job.lock:
        state, finished = job.state, job.finished_at
    with _db() as c:
        c.execute(_t("UPDATE sample_project_jobs SET state = :s, view = view || CAST(:v AS jsonb), "
                     "heartbeat_at = now() WHERE id = :i AND owner_process = :p"),
                  {"s": state, "i": job.id, "p": current_id(),
                   "v": json.dumps({"state": state, "finished_at": finished,
                                    "result_unsaved": True})})


def _final_save(job: "Job") -> None:
    """The job's last view. NEVER FIRE-AND-FORGET: retried in the background when it fails;
    when the full view still cannot be written, the smallest write (its terminal state) is
    tried, so a finished setup never reads as a crash."""
    if job.lost:
        return                        # another process owns the row: nothing more from here
    try:
        _save(job)
        return
    except SetupTaken:
        log.error("sample setup %s: its row was taken by another process; nothing saved", job.id)
        return
    except Exception:  # noqa: BLE001
        log.warning("sample setup %s: final save failed; retrying", job.id, exc_info=True)

    def _retry() -> None:
        until = time.monotonic() + FINAL_SAVE_RETRY_FOR
        while time.monotonic() < until:
            time.sleep(FINAL_SAVE_RETRY_SECONDS)
            try:
                _save(job)
                return
            except SetupTaken:
                return
            except Exception:  # noqa: BLE001
                try:
                    _final_state_only(job)
                except Exception:  # noqa: BLE001
                    continue

    threading.Thread(target=_retry, name=f"sample-final-{job.id}", daemon=True).start()


def _from_row(row: Any) -> "Job":
    """A Job rebuilt from its saved view (another process ran it, or this one before a restart)."""
    import json

    view = row["view"] if isinstance(row["view"], dict) else json.loads(row["view"])
    options = row["options"] if isinstance(row["options"], dict) else json.loads(row["options"] or "{}")
    rows = [Row(key=r["key"], label=r["label"], detail=r["detail"], state=r["state"],
                line=r.get("line") or "", error=r.get("error") or "",
                fixes=list(r.get("fixes") or []), needs=list(r.get("needs") or []))
            for r in view.get("rows") or []]
    job = Job(id=row["id"], key=row["sample_key"], org_id=row["org_id"], actor=row["actor"] or "",
              principal_id=row["principal_id"], rows=rows, options=options,
              project_id=view.get("project_id"), project_name=view.get("project_name"),
              state=view.get("state") or row["state"], started_at=view.get("started_at") or "",
              finished_at=view.get("finished_at"))
    if view.get("result_unsaved"):
        # It FINISHED; only its full result could not be written (the smallest write could).
        for r in job.rows:
            if r.state == "running":
                r.state, r.line = "done", "Finished; its result could not be saved"
    elif row["state"] == "interrupted":
        # Its process ended mid-setup: what was running did not finish.
        job.state = "failed" if job.project_id is None else "partial"
        for r in job.rows:
            if r.state == "running":
                r.state, r.error = "failed", "BOSS restarted while this ran"
                r.fixes = [{"choice": "retry", "label": "Retry"}]
    return job


def forget_jobs_for_tests() -> None:
    """No setup record at all (a fresh install): tests only."""
    from sqlalchemy import text as _t

    with _JOBS_GUARD:
        _JOBS.clear()
    with _db() as c:
        c.execute(_t("DELETE FROM sample_project_jobs"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StepFailed(Exception):
    def __init__(self, error: str, fixes: Optional[list[dict[str, Any]]] = None):
        super().__init__(error)
        self.error, self.fixes = error, fixes or [{"choice": "retry", "label": "Retry"}]


class StepOwner(Exception):
    """The person may not do this row (or all of it); an Owner sets it. The setup still
    finishes. `needs`: what exactly the Owner turns on (the pack's skills and agent grants)."""

    def __init__(self, line: str, needs: Optional[list[str]] = None):
        super().__init__(line)
        self.needs = list(needs or [])


class StepSkipped(Exception):
    def __init__(self, line: str, fixes: Optional[list[dict[str, Any]]] = None):
        super().__init__(line)
        self.fixes = fixes or []


@dataclass
class Context:
    """What a setup needs from its request: the settings and engine, who asked, and a
    permission check (the route's require_permission, through the same PDP)."""
    settings: Any
    engine: Any
    auth: Any
    actor: str
    principal_id: Optional[str]
    org_id: str
    check: Callable[[str, Optional[str]], None]
    #: The project open in the console (the org switch is read through it), if any.
    project_id: Optional[str] = None


def _permission_words(error: Exception) -> str:
    detail = getattr(error, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("error") or detail)[:300]
    return str(detail or error)[:300]


def _sponsor(connection: Any, ctx: "Context") -> Optional[str]:
    """Who answers for the sample's agents: the org's first Owner, as boot, factory_launch and
    consent choose (an Admin who set the sample up is not the accountable person)."""
    from ..identity import consent

    return consent._first_owner(connection, ctx.org_id) or ctx.principal_id  # noqa: SLF001


def _holds(ctx: Context, permission: str, project_id: Optional[str]) -> bool:
    """Whether the person holds `permission` (never raises)."""
    if ctx.auth is None:
        return False
    try:
        ctx.check(permission, project_id)
    except Exception:  # noqa: BLE001 — a refusal is a no
        return False
    return True


def workflows_validation_error() -> type:
    from .workflows import WorkflowValidationError

    return WorkflowValidationError


def _checked(ctx: Context, permission: str, project_id: Optional[str]) -> None:
    try:
        ctx.check(permission, project_id)
    except Exception as error:  # noqa: BLE001 — the route's refusal (an HTTPException)
        said = str(getattr(error, "detail", "") or "")
        if "step_up" in said:
            # NOT FRESH, NOT FORBIDDEN: the person confirms it's them and retries the row.
            raise StepFailed("Confirm it's you to finish this row.",
                             [{"choice": "retry", "label": "Confirm it's you",
                               "hint": "BOSS asks you to confirm, then does this row"}]) from None
        if getattr(error, "status_code", None) in (401, 403):
            raise StepOwner(f"Needs {permission} · an Owner sets this") from None
        raise


# ── the steps ─────────────────────────────────────────────────────────────────────────────────

def _step_project(ctx: Context, job: Job) -> str:
    from ..db import begin
    from . import projects

    sample = get(job.key)
    with begin(ctx.engine) as c:
        made = projects.create(c, ctx.settings, auth=ctx.auth, name=sample.project_name,
                               description=sample.description, actor=ctx.actor,
                               principal=ctx.principal_id, sample_key=sample.key,
                               project_type=sample.project_type)
    job.project_id, job.project_name = str(made["project_id"]), str(made.get("name") or "")
    return f"{job.project_name} · already here" if made.get("existed") else f"{job.project_name} · created"


def _step_repo(ctx: Context, job: Job, *, replace: bool = False) -> str:
    from ..db import begin
    from ..identity.permissions_gen import P
    from . import local_projects

    _checked(ctx, P.REPOSITORY_MANAGE.value, job.project_id)
    with begin(ctx.engine) as c:
        bound = local_projects.local_binding(c, job.project_id)
        if bound is not None and not replace:
            return f"{bound['full_name']} · already here"
        try:
            got = local_projects.import_shipped_sample(
                c, ctx.settings, job.project_id, name="northgate-gateway",
                source=sample_dir("northgate-gateway") / "repo", actor=ctx.actor, replace=replace)
        except local_projects.LocalProjectError as error:
            raise StepFailed(f"Repo import failed: {error}") from None
    return f"Imported · {got.get('files', 0)} files in 1 commit · gwlint and its rules"


def _step_workflow(ctx: Context, job: Job) -> str:
    from ..db import begin
    from ..identity.permissions_gen import P
    from . import workflow_marketplace
    from .workflow_catalogue import seed

    _checked(ctx, P.WORKFLOW_INSTALL.value, job.project_id)
    with begin(ctx.engine) as c:
        seed(c, job.project_id, actor=ctx.actor, only=frozenset({WORKFLOW_KEY}))
        # The project's own API gateway onboarding workflow (the specpack's Northgate one every
        # new project is seeded with) holds the pack copy's key: the sample keeps it, and Try it
        # runs Onboard a config file either way. Never a failed row for a workflow that is here.
        theirs = c.execute(text(
            "SELECT name FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k "
            "AND marketplace_pack_id IS DISTINCT FROM :pk"),
            {"p": job.project_id, "k": "api_gateway_onboarding", "pk": GATEWAY_PACK}).scalar()
        if theirs:
            return f"Onboard a config file ready · {theirs} · already here"
        may_enable = _holds(ctx, P.SKILL_MANAGE.value, job.project_id) and \
            _holds(ctx, P.AGENT_ABILITY_ASSIGN.value, job.project_id)
        try:
            got = install_pack(c, job.project_id, GATEWAY_PACK, ctx.actor, may_enable=may_enable)
        except (workflow_marketplace.MarketplaceError,
                workflows_validation_error()) as error:
            raise StepFailed(f"Pack install: {error}") from None
    added = "API partner onboarding pack added" if got else "API partner onboarding pack · already here"
    needs = list((got or {}).get("owner_needs") or [])
    if needs:
        raise StepOwner(f"Onboard a config file ready · {added} · an Owner turns on "
                        f"{len(needs)} more", needs)
    return f"Onboard a config file ready · {added}"


def _step_agents(ctx: Context, job: Job) -> str:
    from ..db import begin
    from ..identity.permissions_gen import P
    from .shipped_cast import install_roles
    from .workflow_catalogue import CATALOGUE, roles_needed

    _checked(ctx, P.WORKFLOW_INSTALL.value, job.project_id)
    wanted: list[str] = []
    keys = {WORKFLOW_KEY} if job.key == GATEWAY else set()
    for entry in CATALOGUE:
        if entry.get("key") in keys:
            wanted += [r for r in roles_needed(entry) if r not in wanted]
    with begin(ctx.engine) as c:
        if wanted:
            install_roles(c, job.project_id, wanted, actor=ctx.actor)
        issued = 0
        if ctx.principal_id:
            from ..identity import passports

            outcome = passports.upgrade_from_roles(org_id=ctx.org_id, db=c,
                                                   default_sponsor=_sponsor(c, ctx),
                                                   project_id=job.project_id)
            mine = set(str(a) for a in c.execute(text(
                "SELECT agent_id FROM roles WHERE project_id = :p AND agent_id IS NOT NULL"),
                {"p": job.project_id}).scalars())
            issued = sum(1 for a in outcome if str(a) in mine)
        count = c.execute(text("SELECT count(*) FROM roles WHERE project_id = :p"),
                          {"p": job.project_id}).scalar() or 0
    return f"{count} agents ready · Passports issued" if issued or ctx.principal_id else f"{count} agents ready"


def _gateway_fixes(busy_env: str, suggested: Optional[int]) -> list[dict[str, Any]]:
    fixes: list[dict[str, Any]] = []
    if suggested:
        fixes.append({"choice": "port", "label": f"Use :{suggested}", "port": suggested,
                      "environment": busy_env, "hint": "A free port BOSS found"})
    fixes.append({"choice": "connect", "label": "Connect your gateway",
                  "hint": "Base URL, reload and health paths; BOSS checks it answers"})
    fixes.append({"choice": "skip", "label": "Finish without a gateway",
                  "hint": "Try it waits until a gateway exists"})
    return fixes


def _step_gateway(ctx: Context, job: Job) -> str:
    from . import standin_gateway as sg

    mode = str(job.options.get("gateway") or "standin")
    if mode == "none":
        raise StepSkipped("Finished without a gateway · Try it waits until a gateway exists",
                          [{"choice": "standin", "label": "Start the stand-in",
                            "hint": "BOSS's bundled gateway, on ports it picks"},
                           {"choice": "connect", "label": "Connect your gateway",
                            "hint": "Base URL, reload and health paths; BOSS checks it answers"}])
    if mode == "connect":
        from ..identity.permissions_gen import P

        _checked(ctx, P.DEPLOYMENT_TARGET_MANAGE.value, job.project_id)
        return _connect_check(ctx, job)
    ports = dict(job.options.get("ports") or {})
    started = []
    for env in sg.ENVIRONMENTS:
        try:
            got = sg.start(ctx.settings, job.project_id, env, port=ports.get(env))
        except sg.PortBusy as busy:
            raise StepFailed(f"{busy.port} in use by another process",
                             _gateway_fixes(env, busy.suggested)) from None
        started.append(f"{env} on :{got['port']}")
    return "Stand-in running · " + ", ".join(started)


_SHARED_SPACE = "100.64.0.0/10"


def _address_problem(host: str, raw: str) -> Optional[str]:
    """Why an address a gateway name resolves to is not one BOSS may probe or deploy behind."""
    import ipaddress

    try:
        ip = ipaddress.ip_address(str(raw).split("%", 1)[0])
    except ValueError:
        return f"{host} resolves to something that is not an address."
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return f"{host} is an IPv4-mapped address: give the gateway's IPv4 address itself."
        if ip == ipaddress.ip_address("fd00:ec2::254"):
            return f"{host} is a cloud metadata address, not a gateway."
        # An IPv4 address carried inside IPv6 (6to4, Teredo) is judged as that IPv4 address.
        inner = [ip.sixtofour] if ip.sixtofour is not None else []
        if ip.teredo is not None:
            inner += list(ip.teredo)
        for v4 in inner:
            why = _address_problem(host, str(v4))
            if why:
                return why
    if ip.is_loopback:
        return (f"{host} is a loopback address on this machine: the Acceptance sandbox never "
                "reaches loopback. Give the gateway's network address.")
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved or (
            ip.version == 4 and ip in ipaddress.ip_network(_SHARED_SPACE)):
        return f"{host} is not an address a gateway can be reached at."
    return None


def url_problem(url: str) -> tuple[Optional[str], list[str]]:
    """THE ONE CLASSIFIER for a gateway URL BOSS will probe or deploy behind: (why it may not be
    used, None) or (None, the addresses its name resolved to, ONCE). Loopback in words (#484),
    then every address judged (_address_problem: metadata, mapped, shared, link-local…). The
    preflight (connect_plan: Use this gateway) and the setup's probe (pinned_probe) both ask it,
    so a URL the setup would refuse is refused before step-up too (UI re-walk N-9)."""
    from urllib.parse import urlsplit

    from . import target_reach
    from ..identity import http as safe_http

    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        return "Give your gateway's base URL (http:// or https://).", []
    loop = target_reach.loopback_problem(url, what="Your gateway's health URL",
                                         fix=target_reach.GATEWAY_FIX)
    if loop:
        return loop, []
    try:
        addresses = list(safe_http._resolve(host, parts.port or (443 if parts.scheme == "https" else 80)))  # noqa: SLF001
    except OSError:
        return f"{host} does not resolve from this machine.", []
    if not addresses:
        return f"{host} does not resolve from this machine.", []
    for raw in addresses:
        why = _address_problem(host, raw)
        if why:
            return why, []
    return None, addresses


def pinned_probe(url: str, timeout: float = 5.0) -> tuple[Optional[str], Optional[int]]:
    """GET `url` once: the name resolved ONCE, every address checked, the connection made to a
    checked address (no second lookup: DNS rebinding finds nothing), and no redirect followed.
    Returns (why it may not be probed, None) or (None, the status; None when nothing answered)."""
    from urllib.parse import urlsplit

    from . import contract_tests

    why, addresses = url_problem(url)
    if why:
        return why, None
    try:
        status, _headers, _body = contract_tests._exchange(  # noqa: SLF001
            url, "GET", {}, None, addresses, urlsplit(url).netloc, timeout)
    except Exception:  # noqa: BLE001 — answered or not, never the far side's words
        return None, None
    return None, int(status)


def reload_allow_line(url: str) -> str:
    """The exact .env line that lets BOSS call this reload URL."""
    return f"BOSS_CONFIG_RELOAD_URLS={url}"


def gateway_health_url(conn: dict[str, Any]) -> str:
    """The health URL BOSS checks a connected gateway at: base URL + health path (/readyz)."""
    base = str(conn.get("base_url") or "").rstrip("/")
    return (base + "/" + str(conn.get("health_path") or "/readyz").lstrip("/")) if base else ""


def gateway_refusal(conn: Optional[dict[str, Any]]) -> Optional[str]:
    """Why a connected gateway's address may not be used (url_problem on its health URL), or
    None. Addresses only: the folder, host and reload URL are the setup's own rows."""
    health = gateway_health_url(conn or {})
    if not health:
        return "Give your gateway's base URL (http:// or https://)."
    why, _addresses = url_problem(health)
    return why


def connect_plan(connection: Any, settings: Any, project_id: Optional[str],
                 conn: dict[str, Any]) -> dict[str, Any]:
    """What "Connect your gateway" will make, checked before anything is saved: the folder the
    tenant files go to (a folder the install mounted for config targets, or a Fleet host's), and
    whether the reload URL is one BOSS may call — with the exact .env line when it is not."""
    from . import config_deploy

    base = str(conn.get("base_url") or "").rstrip("/")
    reload_path = str(conn.get("reload_path") or "").strip()
    reload_url = (base + "/" + reload_path.lstrip("/")) if (base and reload_path) else ""
    health = gateway_health_url(conn)
    directory = str(conn.get("directory") or "").strip()
    host_id = str(conn.get("host_id") or "").strip() or None
    problems: list[str] = []
    # THE SAME CLASSIFIER THE SETUP'S PROBE USES (url_problem): a loopback, metadata or
    # unresolvable gateway is refused here, before step-up, not only once the setup runs.
    if base:
        why = gateway_refusal(conn)
        if why:
            problems.append(why)
    host_address = None
    if host_id:
        from .deployment_fleet import get_host, host_usable_by

        host = get_host(connection, host_id)
        if not host or (project_id and not host_usable_by(connection, host_id, project_id)):
            problems.append("That Fleet host is not one this project may use.")
        elif host.get("status") != "verified":
            problems.append(f"Host {host.get('name')} is {host.get('status')}, not verified: "
                            "verify it in Infra › Fleet first.")
        else:
            host_address = str(host.get("address") or "")
    if not directory.startswith("/"):
        problems.append("Say where your gateway reads its tenant files (an absolute folder).")
    elif not host_id:
        why = config_deploy.root_problem(settings, directory)
        if why:
            problems.append(why)
    reload = {"url": reload_url or None, "ok": True, "line": None}
    if reload_url:
        why = config_deploy.reload_problem(settings, None, reload_url, host_address)
        if why:
            reload = {"url": reload_url, "ok": False, "line": reload_allow_line(reload_url),
                      "words": ("BOSS calls a reload URL only when the install allows it. Add "
                                "this line to the install's .env (comma-separated with any URLs "
                                "already there) and restart BOSS, or leave the reload path empty "
                                "if your gateway reloads by itself.")}
    return {"base_url": base, "health_url": health, "reload": reload, "directory": directory,
            "host_id": host_id, "host_address": host_address, "problems": problems,
            "ok": not problems and reload["ok"]}


def _holds_for_read(ctx: Context, permission: str, project_id: Optional[str], *,
                    method: str) -> bool:
    """FOR READ-ONLY ROUTES ONLY (GET): whether the person's ROLES grant `permission` there, a
    fresh step-up aside (never raises). Any other HTTP method is refused (False): a write must
    check the permission itself, fresh step-up included (`_checked`).

    For a READ gated on a step-up permission (Connect yours' choices): the PDP answers
    step_up_required only after the permission was found in the person's base set, so a signed-in
    session that is merely not fresh holds it. A key or an agent run never counts that way, and
    every WRITE still checks the permission itself, fresh step-up included (`_checked`)."""
    if ctx.auth is None or str(method or "").upper() != "GET":
        return False
    try:
        ctx.check(permission, project_id)
    except Exception as error:  # noqa: BLE001 — a refusal is a no, unless it is only step-up
        detail = getattr(error, "detail", None)
        code = detail.get("error") if isinstance(detail, dict) else None
        return (code == "step_up_required" and ctx.auth.session is not None
                and ctx.auth.credential is None and ctx.auth.run_token is None)
    return True


#: Who may connect a gateway, in words (the 403 and the console's disabled form say it).
CONNECT_WHO = "an Owner or Admin of the organization"


def may_connect(ctx: "Context", project_id: Optional[str], *, method: str) -> bool:
    """Whether the person may see where a gateway's files go (deploy roots, host addresses):
    deployment_target:manage at the sample project, or org-wide before it exists. A READ: the
    role decides; the setup that writes the targets asks for a fresh step-up itself. `method`
    is the request's HTTP method: anything but GET is refused."""
    from ..identity.permissions_gen import P

    if ctx.auth is None:
        return True          # a pre-identity install: the transport key is the operator's
    return _holds_for_read(ctx, P.DEPLOYMENT_TARGET_MANAGE.value, project_id or None,
                           method=method)


def connect_options(connection: Any, settings: Any, ctx: "Context",
                    project_id: Optional[str], *, method: str) -> dict[str, Any]:
    """The form's choices: the install-machine folders BOSS may deploy config into (#484's
    mounted config-target folders and the operator's roots), and the verified Fleet hosts the
    sample project may use (the org's verified ones before it exists). Raises SampleError 403
    for a person who may not manage deployment targets: they see neither."""
    from ..identity.permissions_gen import P
    from . import config_deploy

    if not may_connect(ctx, project_id, method=method):
        raise SampleError(403, "forbidden",
                          f"Only {CONNECT_WHO} can connect a gateway (deployment_target:manage). "
                          "Use the stand-in, or ask one of them.",
                          permission=P.DEPLOYMENT_TARGET_MANAGE.value, who=CONNECT_WHO)
    if project_id:
        from .deployment_fleet import usable_hosts_sql

        rows = connection.execute(text(
            f"SELECT id, name, address FROM deployment_hosts WHERE status = 'verified' "
            f"AND {usable_hosts_sql()} ORDER BY name"), {"p": project_id}).mappings()
    else:
        rows = connection.execute(text(
            "SELECT h.id, h.name, h.address FROM deployment_hosts h JOIN projects p "
            "ON p.id = h.project_id JOIN workspaces w ON w.id = p.workspace_id "
            "WHERE h.status = 'verified' AND w.org_id = :o ORDER BY h.name"),
            {"o": ctx.org_id}).mappings()
    return {"folders": config_deploy.deploy_roots(settings), "hosts": [dict(r) for r in rows]}


def _connect_check(ctx: "Context", job: "Job") -> str:
    from ..db import begin

    conn = job.options.get("connect") or {}
    with begin(ctx.engine) as c:
        plan = connect_plan(c, ctx.settings, job.project_id, conn)
    rest = _gateway_fixes("staging", None)[1:]
    if plan["problems"]:
        raise StepFailed(plan["problems"][0], [{"choice": "connect", "label": "Change it"}] + rest[1:])
    if not plan["reload"]["ok"]:
        raise StepFailed(f"{plan['reload']['words']} {plan['reload']['line']}",
                         [{"choice": "retry", "label": "Check again"},
                          {"choice": "connect", "label": "Change it"}] + rest[1:])
    why, status = pinned_probe(plan["health_url"])
    if why:
        raise StepFailed(why, [{"choice": "connect", "label": "Change it"}] + rest[1:])
    if status is None or not 200 <= status < 300:
        said = ("answered with a redirect; BOSS does not follow one: give the health URL itself"
                if status and 300 <= status < 400 else "did not answer")
        raise StepFailed(f"Your gateway at {plan['base_url']} {said}.",
                         [{"choice": "retry", "label": "Check again"}] + rest)
    where = plan["directory"] + (f" on {plan['host_address']}" if plan["host_id"] else "")
    return f"Your gateway at {plan['base_url']} answers · tenant files to {where}"


def _urls_for(ctx: Context, job: Job, env: str) -> tuple[str, str, str]:
    """(directory, reload_url, health_url) for this environment's target (the host, for a
    connected gateway, is the connect options' host_id)."""
    from . import standin_gateway as sg

    directory = str(sg.tenants_dir(ctx.settings, job.project_id, env))
    if str(job.options.get("gateway") or "standin") == "connect":
        conn = job.options.get("connect") or {}
        base = str(conn.get("base_url") or "").rstrip("/")
        reload_path = str(conn.get("reload_path") or "").strip()
        reload_url = (base + "/" + reload_path.lstrip("/")) if reload_path else ""
        health = base + "/" + str(conn.get("health_path") or "/readyz").lstrip("/")
        return str(conn.get("directory") or ""), reload_url, health
    got = sg.status(ctx.settings, job.project_id, env)
    if not got:
        raise StepFailed("The stand-in gateway is not running.", [{"choice": "retry", "label": "Retry"}])
    return directory, got["reload_url"], got["health_url"]


def _step_targets(ctx: Context, job: Job) -> str:
    from ..db import begin
    from ..identity.permissions_gen import P
    from . import config_deploy

    gateway = job.row("gateway")
    if gateway.state == "skipped":
        raise StepSkipped("Waits for a gateway · Infra › Connect a gateway")
    if gateway.state != "done":
        raise StepFailed("Waits for the gateway row.", [{"choice": "retry", "label": "Retry"}])
    _checked(ctx, P.DEPLOYMENT_TARGET_MANAGE.value, job.project_id)
    _checked(ctx, P.DEPLOYMENT_PRODUCTION.value, job.project_id)
    said = []
    connected = str(job.options.get("gateway") or "standin") == "connect"
    host_id = str((job.options.get("connect") or {}).get("host_id") or "").strip() or None \
        if connected else None
    for env in ("staging", "production"):
        directory, reload_url, health_url = _urls_for(ctx, job, env)
        with begin(ctx.engine) as c:
            if connected:
                # Checked again here, at the target, as the route would: folder, host, reload.
                plan = connect_plan(c, ctx.settings, job.project_id, job.options.get("connect") or {})
                if not plan["ok"]:
                    raise StepFailed((plan["problems"] or [plan["reload"].get("words", "")])[0][:300],
                                     [{"choice": "connect", "label": "Change it"}])
            have = _target(c, job.project_id, env)
            if have is not None:
                from .config_deploy import read_target
                from .deployment_fleet import get_host

                old_reload, old_health = _target_urls(have)
                cfg = read_target({**have, "target_kind": "config_dir", "app_name": GATEWAY_APP})
                moved = cfg.directory != directory or (cfg.host_id or None) != host_id
                if moved or (old_reload or "") != reload_url or (old_health or "") != health_url \
                        or have.get("status") != "active":
                    repoint_target(c, str(have["id"]), reload_url=reload_url or None,
                                   health_url=health_url, actor=ctx.actor,
                                   directory=directory if moved else None,
                                   host=get_host(c, host_id) if (moved and host_id) else None)
                    said.append(f"{env} pointed at the gateway")
                else:
                    said.append(f"{env} already here")
                continue
            try:
                add_config_target(c, ctx.settings, job.project_id, env, directory=directory,
                                  reload_url=reload_url, health_url=health_url, actor=ctx.actor,
                                  host_id=host_id)
            except config_deploy.ConfigDeployError as error:
                raise StepFailed(f"{env}: {error}"[:300]) from None
            said.append(f"{env} added")
    return "Config directory, reload + health · " + ", ".join(said)


def _step_approvers(ctx: Context, job: Job) -> str:
    from ..db import begin
    from ..identity import approvals
    from ..identity.permissions_gen import P

    if job.options.get("approvers") == "keep":
        # The person chose to leave the org's approval seats alone (an org-wide change).
        raise StepSkipped("Seats left as they are · name approvers in Identity › Approval seats")
    if ctx.auth is None or not ctx.principal_id:
        raise StepOwner("Owner sets this in Identity › Approval seats")
    _checked(ctx, P.APPROVAL_RULE_MANAGE.value, None)
    with begin(ctx.engine) as c:
        held = approvals.holders(c, ctx.org_id)
        named = []
        for seat in ("ceo", "cao"):
            if not held.get(seat):
                # A VACANT seat only, and only ever the person setting the sample up.
                approvals.set_seat(c, ctx.auth, seat, [ctx.principal_id])
                named.append(approvals.seat_label(seat))
        held = approvals.holders(c, ctx.org_id)
    mine = [approvals.seat_label(s) for s in ("ceo", "cao") if ctx.principal_id in (held.get(s) or [])]
    if len(mine) == 2:
        return "You on both seats" + (" · named now" if named else "")
    return ("You on " + " and ".join(mine) + " · " if mine else "") + "the others are kept as they were"


def _step_knowledge(ctx: Context, job: Job) -> str:
    from ..db import begin
    from ..identity.permissions_gen import P

    _checked(ctx, P.KNOWLEDGE_MANAGE.value, job.project_id)
    with begin(ctx.engine) as c:
        if job.key == "aml":
            from .knowledge import aml_sample

            got = aml_sample.load_sample(c, project_id=job.project_id, actor=ctx.actor)
        else:
            from .knowledge import dq_platform

            got = dq_platform.load_platform(c, project_id=job.project_id, actor=ctx.actor)
    connectors = got.get("connectors") or []
    return f"Loaded · {len(connectors)} connectors · workflows added"


def _step_banking_agents(ctx: Context, job: Job) -> str:
    from ..db import begin

    with begin(ctx.engine) as c:
        if ctx.principal_id:
            from ..identity import passports

            passports.upgrade_from_roles(org_id=ctx.org_id, db=c, default_sponsor=_sponsor(c, ctx),
                                         project_id=job.project_id)
        count = c.execute(text("SELECT count(*) FROM roles WHERE project_id = :p"),
                          {"p": job.project_id}).scalar() or 0
    return f"{count} agents ready" + (" · Passports issued" if ctx.principal_id else "")


STEPS: dict[str, Callable[..., str]] = {
    "project": _step_project, "repo": _step_repo, "workflow": _step_workflow,
    "agents": _step_agents, "gateway": _step_gateway, "targets": _step_targets,
    "approvers": _step_approvers, "knowledge": _step_knowledge,
}


def _step_for(job: Job, key: str) -> Callable[..., str]:
    if key == "agents" and job.key != GATEWAY:
        return _step_banking_agents
    return STEPS[key]


# ── running a job ─────────────────────────────────────────────────────────────────────────────

def _with_deadlock_retry(step: Callable[[], str], tries: int = 4) -> str:
    """A row's step again when Postgres picked it as a deadlock's victim (the identity epoch
    bump a Passport makes can cross another writer's): each step is idempotent."""
    for attempt in range(tries):
        try:
            return step()
        except Exception as exc:  # noqa: BLE001
            if attempt + 1 >= tries or "deadlock detected" not in str(exc).lower():
                raise
            time.sleep(0.2 * (attempt + 1))
    raise RuntimeError("unreachable")


def _run_row(ctx: Context, job: Job, row: Row) -> None:
    with job.lock:
        row.state, row.error, row.fixes = "running", "", []
        row.line = {"gateway": "Starting the stand-in gateway",
                    "repo": "Committing the sample's code on this machine",
                    "knowledge": "Loading the sample into the Knowledge Graph"}.get(row.key, "Working")
    try:
        line = _with_deadlock_retry(lambda: _step_for(job, row.key)(ctx, job))
        state, error, fixes = "done", "", []
    except StepSkipped as skipped:
        line, state, error, fixes = str(skipped), "skipped", "", skipped.fixes
    except StepOwner as owner:
        line, state, error, fixes = str(owner), "owner", "", []
        with job.lock:
            row.needs = owner.needs
    except StepFailed as failed:
        line, state, error, fixes = "", "failed", failed.error, failed.fixes
    except Exception as exc:  # noqa: BLE001 — a row fails in words; the others go on
        log.warning("sample %s row %s failed", job.key, row.key, exc_info=True)
        line, state = "", "failed"
        error = (_permission_words(exc) if getattr(exc, "status_code", None)
                 else f"{type(exc).__name__}: {exc}")[:300]
        fixes = [{"choice": "retry", "label": "Retry"}]
    with job.lock:
        row.state, row.line, row.error, row.fixes = state, line, error, fixes


def _finish(ctx: Context, job: Job) -> None:
    failed = [r for r in job.rows if r.state == "failed"]
    with job.lock:
        job.state = ("failed" if job.project_id is None else "partial") if failed else "done"
        job.finished_at = _now()
    if job.project_id:
        try:
            from ..db import begin
            from .core import emit_event

            with begin(ctx.engine) as c:
                emit_event(c, job.project_id, "sample.setup_finished", ctx.actor, "project",
                           job.project_id, {"sample_key": job.key, "state": job.state,
                                            "rows": [r.view() for r in job.rows]})
        except Exception:  # noqa: BLE001 — the record of a setup never fails it
            log.warning("could not record the sample setup", exc_info=True)


def _run(ctx: Context, job: Job, keys: Optional[list[str]] = None) -> None:
    stop = threading.Event()

    def _saver() -> None:
        import json
        import sqlalchemy.exc

        last, last_at = None, 0.0
        while not stop.wait(SAVE_SECONDS):
            with job.lock:
                now_view = json.dumps(job.view(), default=str, sort_keys=True)
            if now_view == last and time.monotonic() - last_at < HEARTBEAT_SAVE_SECONDS:
                continue                  # unchanged: nothing to write yet
            try:
                _save(job)
                last, last_at = now_view, time.monotonic()
            except (SetupTaken, sqlalchemy.exc.IntegrityError):
                # ANOTHER PROCESS OWNS THIS SETUP NOW: stop here, loudly, and write nothing more.
                job.lost = True
                log.error("sample setup %s (%s): another process took its row; this one stops "
                          "at the next row and writes nothing more", job.id, job.key)
                return
            except Exception:  # noqa: BLE001 — the next save tries again
                log.debug("sample setup %s view not saved", job.id, exc_info=True)

    threading.Thread(target=_saver, name=f"sample-save-{job.id}", daemon=True).start()
    try:
        for row in job.rows:
            if keys is not None and row.key not in keys:
                continue
            if row.key != "project" and job.project_id is None:
                with job.lock:
                    row.state, row.line = "waiting", "Waits for the project"
                continue
            if keys is None and row.state in ("done", "skipped", "owner"):
                continue
            if job.lost:
                break                     # another process owns the setup now
            _run_row(ctx, job, row)
    finally:
        stop.set()
        if not job.lost:
            _finish(ctx, job)
        _final_save(job)


def _spawn(ctx: Context, job: Job, keys: Optional[list[str]], wait: bool) -> None:
    if wait:
        _run(ctx, job, keys)
        return
    # The request's identity (who asked, the authz mode) goes with the work: the steps' permission
    # checks are the request's, after the response has gone.
    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(_run, ctx, job, keys), daemon=True,
                     name=f"sample-setup-{job.key}").start()


def _new_job(ctx: Context, key: str, job_id: Optional[str], options: dict[str, Any]) -> Job:
    sample = get(key)
    rows = [Row(k, label, detail) for k, label, detail in sample.rows]
    jid = str(job_id or "").strip() or f"smp_{secrets.token_hex(8)}"
    return Job(id=jid, key=key, org_id=ctx.org_id, actor=ctx.actor, principal_id=ctx.principal_id,
               rows=rows, options=options, started_at=_now())


def _clean_options(raw: dict[str, Any]) -> dict[str, Any]:
    options: dict[str, Any] = {}
    gateway = raw.get("gateway")
    if isinstance(gateway, dict):
        mode = str(gateway.get("mode") or "standin")
        if mode not in ("standin", "connect", "none"):
            raise SampleError(422, "bad_gateway", "gateway.mode is standin, connect or none.")
        options["gateway"] = mode
        if mode == "connect":
            base = str(gateway.get("base_url") or "").strip()
            if not base.startswith(("http://", "https://")):
                raise SampleError(422, "bad_gateway", "Give your gateway's base URL (http:// or https://).")
            options["connect"] = {k: str(gateway.get(k) or "").strip()[:500]
                                  for k in ("base_url", "reload_path", "health_path", "directory",
                                            "host_id")}
        ports = gateway.get("ports")
        if isinstance(ports, dict):
            options["ports"] = {e: int(p) for e, p in ports.items()
                                if e in ("staging", "production") and str(p).isdigit()
                                and 18000 <= int(p) <= 18999}
    approvers = raw.get("approvers")
    if approvers is not None:
        if approvers not in ("me", "keep"):
            raise SampleError(422, "bad_approvers", "approvers is me or keep.")
        options["approvers"] = approvers
    return options


def start_setup(ctx: Context, key: str, *, job_id: Optional[str] = None,
                options: Optional[dict[str, Any]] = None, wait: bool = False) -> dict[str, Any]:
    """Set the sample up (POST /v1/samples/{key}/setup). Returns the job at once (or, `wait`,
    when it is done). A setup already running for this org's sample is returned, not doubled."""
    sample = get(key)
    if sample.kind == "app":
        raise SampleError(409, "not_a_setup_sample",
                          "Hello world starts from Try a sample: it builds the app as it is set up.")
    from ..db import begin

    opts = _clean_options(options or {})
    # A GATEWAY THE PREFLIGHT REFUSES IS REFUSED HERE TOO, before a project or a job exists
    # (UI re-walk 2 N-9): the same classifier (url_problem) on the same health URL connect_plan
    # builds. The route's authz (and its step-up) has already run.
    why = gateway_refusal(opts.get("connect")) if opts.get("gateway") == "connect" else None
    if why:
        raise SampleError(422, "gateway_refused", why)
    with begin(ctx.engine) as c:
        enabled = samples_enabled(c, ctx.org_id, ctx.project_id)
    if not enabled:
        raise SampleError(403, "samples_off", "BOSS samples are switched off for this organization.")
    live = latest_job(ctx.org_id, key)
    if live is not None and live.state == "running":
        return live.view()
    if job_id and _job_org(job_id) is not None:
        if _job_org(job_id) != ctx.org_id:
            job_id = None        # another org's key: never theirs, never said to exist
        else:
            raise SampleError(409, "job_exists", "That setup id is in use.")
    job = _new_job(ctx, key, job_id, opts)
    try:
        _claim(job)
    except SetupRunning as running:
        return running.view          # another process started it a moment ago: that one runs
    _spawn(ctx, job, None, wait)
    return job.view()


def _job_org(job_id: str) -> Optional[str]:
    from sqlalchemy import text as _t

    with _db() as c:
        return c.execute(_t("SELECT org_id FROM sample_project_jobs WHERE id = :i"),
                         {"i": job_id}).scalar()


def _claim(job: "Job") -> None:
    """Take the org's one running slot for the sample (sample_project_jobs' partial unique
    index); SetupRunning when another process holds it."""
    import sqlalchemy.exc

    with job.lock:
        job.state = "running"
    try:
        _save(job, claim=True)
    except (sqlalchemy.exc.IntegrityError, SetupTaken):
        other = latest_job(job.org_id, job.key)
        raise SetupRunning(other.view() if other is not None else job.view()) from None
    with _JOBS_GUARD:
        _JOBS[job.id] = job
        _evict()


def retry_row(ctx: Context, key: str, row_key: str, *, choice: str = "retry",
              port: Optional[int] = None, connect: Optional[dict[str, Any]] = None,
              wait: bool = False) -> dict[str, Any]:
    """A failed row's fix (POST /v1/samples/{key}/setup/rows/{row}/retry): Retry, Use :<port>,
    Connect your gateway, Finish without a gateway. The row runs again, then every row after it
    that is not done."""
    job = latest_job(ctx.org_id, key)
    if job is None:
        job = _job_from_what_exists(ctx, key)
    if job.state == "running":
        raise SampleError(409, "setup_running", "The setup is still running.")
    row = job.row(row_key)
    if choice not in ("retry", "port", "connect", "skip", "standin"):
        raise SampleError(422, "bad_choice", "choice is retry, port, connect, skip or standin.")
    if choice in ("port", "connect", "skip", "standin") and row_key != "gateway":
        raise SampleError(422, "bad_choice", "Only the gateway row takes that choice.")
    if choice == "port":
        if not port or not (18000 <= int(port) <= 18999):
            raise SampleError(422, "bad_port", "Give a port between 18000 and 18999.")
        env = next((f.get("environment") for f in row.fixes if f.get("choice") == "port"), "staging")
        ports = dict(job.options.get("ports") or {})
        ports[str(env)] = int(port)
        job.options["ports"], job.options["gateway"] = ports, "standin"
    elif choice == "connect":
        job.options.update(_clean_options({"gateway": {**(connect or {}), "mode": "connect"}}))
    elif choice == "skip":
        job.options["gateway"] = "none"
    elif choice == "standin":
        job.options["gateway"] = "standin"
    keys = [r.key for r in job.rows[job.rows.index(row):] if r.state != "done" or r is row]
    if row_key == "gateway":
        keys = list(dict.fromkeys(["gateway", "targets", *keys]))
    with job.lock:
        job.finished_at, job.actor = None, ctx.actor
    try:
        _claim(job)           # this process runs it now, whoever ran it before
    except SetupRunning:
        raise SampleError(409, "setup_running", "The setup is still running.") from None
    _spawn(ctx, job, keys, wait)
    return job.view()


def _job_from_what_exists(ctx: Context, key: str) -> Job:
    """A setup to fix after a restart (no live job): its rows as they stand, from what exists."""
    from ..db import begin

    with begin(ctx.engine) as c:
        seen = derived(c, ctx.settings, ctx.org_id, key)
    if seen is None:
        raise SampleError(404, "no_setup", "There is no setup of this sample to fix. Set it up first.")
    job = _new_job(ctx, key, None, {})
    job.project_id, job.project_name = seen["project_id"], seen["project_name"]
    job.state, job.finished_at = seen["state"], _now()
    by_key = {r["key"]: r for r in seen["rows"]}
    for row in job.rows:
        got = by_key.get(row.key) or {}
        row.state, row.line, row.fixes = got.get("state", "waiting"), got.get("line", ""), got.get("fixes") or []
    _save(job)
    return job


#: Setups kept in this process's memory: the ones it runs, and finished ones only up to this
#: (every one is also its saved row).
MAX_JOBS = 200


def _evict() -> None:
    """Under _JOBS_GUARD: drop finished setups, oldest first, past MAX_JOBS."""
    spare = [j for j in _JOBS.values() if j.state != "running"]
    spare.sort(key=lambda j: j.finished_at or j.started_at or "")
    while len(_JOBS) > MAX_JOBS and spare:
        _JOBS.pop(spare.pop(0).id, None)


def latest_job(org_id: str, key: str) -> Optional[Job]:
    """The org's latest setup of the sample, wherever it ran: this process's own Job while it
    runs it, else the one rebuilt from its saved view."""
    from sqlalchemy import text as _t

    with _db() as c:
        _expire_stale(c, org_id, key)
        row = c.execute(_t(
            "SELECT id, org_id, sample_key, state, view, options, actor, principal_id, "
            "heartbeat_at < now() - make_interval(secs => :s) AS stale FROM sample_project_jobs "
            "WHERE org_id = :o AND sample_key = :k ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"o": org_id, "k": key, "s": JOB_STALE_SECONDS}).mappings().first()
    if row is None:
        return None
    with _JOBS_GUARD:
        mine = _JOBS.get(row["id"])
    return mine if mine is not None else _from_row(row)


def wait_for(org_id: str, key: str, timeout: float = 120.0) -> Optional[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = latest_job(org_id, key)
        if job is None or job.state != "running":
            return job.view() if job else None
        time.sleep(0.2)
    job = latest_job(org_id, key)
    return job.view() if job else None


# ── what is there now (after a restart, or a setup made elsewhere) ───────────────────────────

def derived(connection: Any, settings: Any, org_id: str, key: str) -> Optional[dict[str, Any]]:
    """The sample's rows read from what exists, for a sample with no setup in this process (the
    API restarted, or it was set up before): each row done, or waiting with what is missing."""
    sample = get(key)
    found = existing_project(connection, org_id, key)
    if found is None:
        return None
    pid = found["project_id"]
    rows = [Row(k, label, detail) for k, label, detail in sample.rows]

    def mark(key_: str, ok: bool, line: str, missing: str) -> None:
        for r in rows:
            if r.key == key_:
                r.state, r.line = ("done", line) if ok else ("waiting", missing)

    mark("project", True, f"{found['name']} · here", "")
    if key == GATEWAY:
        from . import local_projects, standin_gateway as sg
        from ..identity import approvals

        bound = local_projects.local_binding(connection, pid)
        mark("repo", bound is not None, f"{bound['full_name']} · here" if bound else "", "Not imported yet")
        wf = connection.execute(text(
            "SELECT 1 FROM workflow_definitions WHERE project_id = :p AND workflow_key = :k "
            "AND status = 'active'"), {"p": pid, "k": WORKFLOW_KEY}).first()
        mark("workflow", wf is not None, "Onboard a config file ready", "Not added yet")
        count = connection.execute(text("SELECT count(*) FROM roles WHERE project_id = :p"),
                                   {"p": pid}).scalar() or 0
        mark("agents", count > 0, f"{count} agents ready", "None yet")
        gws = [sg.status(settings, pid, e) for e in sg.ENVIRONMENTS]
        running = all(g and g["running"] for g in gws)
        targets = [_target(connection, pid, e) for e in ("staging", "production")]
        connected = all(targets) and not any(g for g in gws)
        mark("gateway", running or connected,
             "Stand-in running · " + ", ".join(f"{g['environment']} on :{g['port']}" for g in gws if g)
             if running else "Your gateway", "Not running · Retry starts it")
        mark("targets", all(t and t.get("status") == "active" for t in targets),
             "Staging + production", "Not added yet")
        for r in rows:
            if r.key == "gateway" and r.state != "done":
                r.fixes = [{"choice": "standin", "label": "Start the stand-in",
                            "hint": "BOSS's bundled gateway, on ports it picks"},
                           {"choice": "connect", "label": "Connect your gateway",
                            "hint": "Base URL, reload and health paths; BOSS checks it answers"}]
            elif r.state != "done" and r.key != "project":
                r.fixes = [{"choice": "retry", "label": "Retry"}]
        held = approvals.holders(connection, org_id)
        mark("approvers", all(held.get(s) for s in ("ceo", "cao")), "Both seats held", "A seat is vacant")
    else:
        status_fn = None
        try:
            if key == "aml":
                from .knowledge import aml_sample

                status_fn = aml_sample.status
            else:
                from .knowledge import dq_platform

                status_fn = dq_platform.status
            got = status_fn(connection, project_id=pid) or {}
            loaded = bool(got.get("loaded") or got.get("alerts") or got.get("counts"))
        except Exception:  # noqa: BLE001
            loaded = False
        mark("knowledge", loaded, "Loaded", "Not loaded yet")
        count = connection.execute(text("SELECT count(*) FROM roles WHERE project_id = :p"),
                                   {"p": pid}).scalar() or 0
        mark("agents", count > 0, f"{count} agents ready", "None yet")
    done = sum(1 for r in rows if r.state == "done")
    return {"id": None, "sample_key": key, "project_id": pid, "project_name": found["name"],
            "state": "done" if done == len(rows) else "partial", "done": done, "total": len(rows),
            "failed": 0, "rows": [r.view() for r in rows], "started_at": found["created_at"],
            "finished_at": None, "live": False}


def setup_view(connection: Any, settings: Any, org_id: str, key: str) -> Optional[dict[str, Any]]:
    job = latest_job(org_id, key)
    if job is not None:
        return job.view()
    return derived(connection, settings, org_id, key)


def catalogue(connection: Any, settings: Any, org_id: str,
              project_id: Optional[str] = None) -> dict[str, Any]:
    """GET /v1/samples: every sample, in the gallery's order, with the org's project for it."""
    items = []
    for order, sample in enumerate(SAMPLES.values()):
        have = existing_project(connection, org_id, sample.key)
        job = latest_job(org_id, sample.key)
        setup = None
        if job is not None:
            v = job.view()
            setup = {"state": v["state"], "done": v["done"], "total": v["total"], "job_id": v["id"]}
        elif have is not None and sample.kind != "app":
            v = derived(connection, settings, org_id, sample.key) or {}
            setup = {"state": v.get("state"), "done": v.get("done"), "total": v.get("total"), "job_id": None}
        items.append({
            "key": sample.key, "title": sample.title, "line": sample.line, "minutes": sample.minutes,
            "icon": sample.icon, "kind": sample.kind, "order": order,
            "project_name": sample.project_name, "project_type": sample.project_type,
            "open_tab": sample.open_tab or None, "pack": sample.pack or None,
            "creates": [{"kind": k, "label": label, "detail": d} for k, label, d in sample.creates],
            "rows": [{"key": k, "label": label, "detail": d} for k, label, d in sample.rows],
            "existing": have, "setup": setup})
    return {"enabled": samples_enabled(connection, org_id, project_id), "items": items,
            "soon": [dict(c) for c in COMING_SOON]}


# ── Try it ─────────────────────────────────────────────────────────────────────────────────────

def try_input(connection: Any, project_id: str, workflow_key: str, which: str) -> dict[str, Any]:
    """The run input for a Try it start (POST /v1/delivery-workflows/start `sample_input`): the
    shipped partner file attached as if the partner had sent it. Only on the org's API partner
    onboarding sample project, and only for its onboarding workflows."""
    spec = PARTNER_FILES.get(str(which or ""))
    if spec is None:
        raise SampleError(422, "unknown_sample_input",
                          f"sample_input is one of {', '.join(PARTNER_FILES)}.")
    key = connection.execute(text("SELECT sample_key FROM projects WHERE id = :p"),
                             {"p": project_id}).scalar()
    if key != GATEWAY:
        raise SampleError(409, "not_the_sample",
                          "The partner's files belong to the API partner onboarding sample project.")
    if workflow_key not in (WORKFLOW_KEY, "api_gateway_onboarding"):
        raise SampleError(422, "wrong_workflow",
                          "The partner's files start Onboard a config file (or your copy of it).")
    path = sample_dir("northgate-gateway") / "partner" / spec["file"]
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        raise SampleError(404, "sample_file_missing",
                          f"The partner file {spec['file']} is not in this install.") from None
    return {"title": TRY_TITLE, "directive": TRY_DIRECTIVE, "start_from": "lumen-pay.yaml",
            "start_from_content": content, "target_path": TRY_TARGET}


def approvals_view(connection: Any, org_id: str, principal_id: Optional[str]) -> dict[str, Any]:
    """Who may approve this sample's production (tier 3: two people who did not start the run),
    and how many more the person must name (wireframes I, K, L2)."""
    from ..identity import approvals

    waiver = approvals.waiver(connection, org_id)
    held = approvals.holders(connection, org_id)
    seats = approvals.seats_for_tier(3) or ("ceo", "cao")
    ids = list(dict.fromkeys(pid for s in seats for pid in held.get(s, ())))
    others = approvals.eligible_people(connection, ids, [principal_id] if principal_id else [])
    names = approvals._names(connection, others)  # noqa: SLF001 — the card's own names
    needed = 0 if waiver["effective"] else max(0, 2 - len(others))
    who = approvals.who_may_approve(connection, org_id, 3, [principal_id] if principal_id else [])
    if waiver["effective"]:
        words = "One person approves every tier on this install (the single-operator waiver)."
    elif needed:
        words = (f"Production needs {needed} more approver{'s' if needed > 1 else ''} who did not "
                 "start the run. Name one in Identity › Approval seats.")
    else:
        words = "Production is approved by people who did not start the run."
    return {"waiver": bool(waiver["effective"]), "needed": needed,
            "needs_second": needed > 0, "others": [names.get(p) or "someone" for p in others],
            "seats": list(seats), "words": words, "who": (who or {}).get("words"),
            "href": approvals.SEATS_SCREEN, "seat": "cao"}


def try_view(connection: Any, settings: Any, org_id: str, principal_id: Optional[str],
             key: str) -> dict[str, Any]:
    """GET /v1/samples/{key}/try: the Done screen's state, read from what exists."""
    sample = get(key)
    found = existing_project(connection, org_id, key)
    if found is None:
        raise SampleError(404, "not_set_up", f"{sample.title} is not set up in this organization.")
    pid = found["project_id"]
    out: dict[str, Any] = {"sample_key": key, "project_id": pid, "project_name": found["name"],
                           "runs": found["runs"], "kind": sample.kind, "open_tab": sample.open_tab or None}
    if sample.kind != "gateway":
        return {**out, "ready": True, "reason": "", "files": [], "workflow_key": None}
    from . import standin_gateway as sg

    targets = {e: _target(connection, pid, e) for e in ("staging", "production")}
    gws = {e: sg.status(settings, pid, e) for e in sg.ENVIRONMENTS}
    missing = [e for e, t in targets.items() if not t or t.get("status") != "active"]
    ready = not missing
    reason = "" if ready else ("Try it waits until a gateway exists: connect one, or finish "
                               "the stand-in in the setup.")
    files = [{"key": k, "label": v["label"], "title": v["title"], "line": v["line"],
              "expect": v["expect"], "more": k == "partner-unsafe"} for k, v in PARTNER_FILES.items()]
    return {**out, "ready": ready, "reason": reason, "workflow_key": WORKFLOW_KEY,
            "files": files, "gateway": {e: g for e, g in gws.items()},
            "targets": {e: (str(t["id"]) if t else None) for e, t in targets.items()},
            "approvals": approvals_view(connection, org_id, principal_id)}


def reset(ctx: Context, key: str) -> dict[str, Any]:
    """Reset to start (POST /v1/samples/{key}/reset): the repo back as shipped (one fresh
    commit), the stand-ins' deployed files and kept versions removed, the stand-ins started
    again. Runs stay in history; targets, workflow and agents are kept."""
    from ..db import begin
    from ..identity.permissions_gen import P
    from . import standin_gateway as sg

    sample = get(key)
    if sample.kind != "gateway":
        raise SampleError(409, "no_reset", "Load the sample again from Knowledge Graph › Documents.")
    with begin(ctx.engine) as c:
        found = existing_project(c, ctx.org_id, key)
    if found is None:
        raise SampleError(404, "not_set_up", f"{sample.title} is not set up in this organization.")
    job = latest_job(ctx.org_id, key)
    if job is not None and job.state == "running":
        raise SampleError(409, "setup_running", "The setup is still running.")
    with begin(ctx.engine) as c:
        active = c.execute(text(
            "SELECT count(*) FROM workflow_runs WHERE project_id = :p AND status NOT IN "
            "('completed', 'failed', 'rejected', 'cancelled', 'deadlettered', 'compensated')"),
            {"p": found["project_id"]}).scalar() or 0
    if active:
        them = "them" if active > 1 else "it"
        raise SampleError(409, "runs_active",
                          f"{active} run{'s are' if active > 1 else ' is'} still going on this sample. "
                          f"Stop or finish {them} first: Reset puts the repo back under it.")
    for permission in (P.REPOSITORY_MANAGE.value, P.DEPLOYMENT_TARGET_MANAGE.value):
        try:
            ctx.check(permission, found["project_id"])
        except Exception as error:  # noqa: BLE001
            if getattr(error, "status_code", None) in (401, 403):
                raise SampleError(403, "forbidden", f"Reset needs {permission}.") from None
            raise
    holder = Job(id="reset", key=key, org_id=ctx.org_id, actor=ctx.actor,
                 principal_id=ctx.principal_id, rows=[], project_id=found["project_id"],
                 project_name=found["name"])
    try:
        repo = _step_repo(ctx, holder, replace=True)
    except StepFailed as failed:
        raise SampleError(409, "reset_failed", failed.error) from None
    removed = sg.reset_files(ctx.settings, found["project_id"])
    restarted = []
    for env in sg.ENVIRONMENTS:
        if sg.status(ctx.settings, found["project_id"], env):
            try:
                sg.start(ctx.settings, found["project_id"], env)
                restarted.append(env)
            except (sg.PortBusy, RuntimeError):
                # Busy, or its folder is not BOSS's own (a symlink): left stopped, said by the
                # setup's gateway row, never served.
                pass
    with begin(ctx.engine) as c:
        from .core import emit_event

        emit_event(c, found["project_id"], "sample.reset", ctx.actor, "project",
                   found["project_id"], {"sample_key": key, "removed": removed})
    return {"ok": True, "project_id": found["project_id"], "repo": repo,
            "removed": removed, "gateways": restarted,
            "kept": ["runs", "targets", "workflow", "agents", "approval seats"]}


def resume(engine: Any, settings: Any) -> tuple[int, int]:
    """At API boot: the live sample projects' stand-ins start again; a gone or archived
    project's are stopped and their folders removed. Returns (started, re-pointed)."""
    from ..db import begin
    from . import standin_gateway as sg

    with begin(engine) as c:
        live = {str(p) for p in c.execute(text(
            "SELECT id FROM projects WHERE sample_key IS NOT NULL AND archived_at IS NULL")).scalars()}
    started = sg.resume_all(settings, alive=lambda pid: pid in live)
    return len(started), repoint_moved(engine, settings, started)


def repoint_moved(engine: Any, settings: Any, moved: list[dict[str, Any]]) -> int:
    """At boot, after resume_all: a stand-in whose address changed has its targets pointed at
    the new one (the same row, its URLs only)."""
    from ..db import begin

    n = 0
    for got in moved:
        if not got.get("moved_from"):
            continue
        with begin(engine) as c:
            have = _target(c, got["project_id"], got["environment"])
            if have is not None:
                repoint_target(c, str(have["id"]), reload_url=got["reload_url"],
                                   health_url=got["health_url"], actor="boss")
                n += 1
    return n
