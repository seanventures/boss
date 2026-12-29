from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import logging
import re
from typing import Any, Optional

import httpx

from ..identity import github_urls
from ..config import Settings
from ..ports import (
    BudgetPort,
    DecisionSink,
    EnginePorts,
    EntitlementPort,
    EventSink,
    get_engine_ports,
    sql,
)
from ..schemas import FileChange
from .core import (
    create_artifact,
    make_id,
    normalize_data_boundary,
)
from .github_adapter import (
    GitHubAdapter,
    IntegrationConfigurationError,
    MergeHeadUnverifiable,
    PullRequestValidationResult,
)
from .agent_loop import load_agent_run, run_agent_loop
from . import model_routing
from .github_words import github_error_in_words as _github_words
from .openai_adapter import OpenAIAdapter, estimate_cost_usd_micros  # noqa: F401
from .pipeline_adapter import make_pipeline_adapter
from .receipts import ReceiptService
from .sealed_e2e_contract import attach_sealed_evidence, attach_sealed_receipt_result
from .sandbox_validation import (
    SandboxValidationAdapter,
    SandboxValidationConfigurationError,
)
from .specpack import SpecPackService

# Review packet is optional commentary on the PR. Dumping every file body into
# the LLM prompt overflowed gpt-4o/Groq on official BugBox/HookWatch runs
# (60+ files) and then released the reservation so retries died as
# "Missing active reservation". Keep the prompt bounded; fall back to a static
# packet rather than sink the deliverable.
REVIEW_PACKET_PREVIEW_CHARS = 240
REVIEW_PACKET_MAX_FILES = 40
REVIEW_PACKET_MAX_CHARS = 12_000


def _accepts_kwarg(func: Any, name: str) -> bool:
    """Whether ``func`` takes keyword ``name`` (directly or through ``**kwargs``)."""
    import inspect

    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _without_lesson_ids(github: Any, branch: str, path: str, content: Any) -> Any:
    """``content`` with lesson ids stripped from the comments of lines the branch does not
    already hold (remediation_guards.strip_lesson_ids). The branch is read only when the
    content carries an id at all. Never raises: on any error the content is kept as is."""
    if not isinstance(content, str) or "kgn_" not in content:
        return content
    try:
        from .remediation_guards import strip_lesson_ids

        base = None
        read = getattr(github, "read_text_file", None)
        if callable(read):
            try:
                base = read(branch, path)
            except Exception:  # noqa: BLE001 — a new file or a new branch: nothing to keep
                base = None
        cleaned = strip_lesson_ids(content, base if isinstance(base, str) else None)
        if cleaned != content:
            logging.getLogger(__name__).info("commit_change: lesson ids removed from %s", path)
        return cleaned
    except Exception:  # noqa: BLE001 — the guard never blocks a commit
        return content


#: THE BUILD'S COMMIT GUARD (governed_code_task_service): ``guard(branch, path, content)`` →
#: the content to commit. Set for one build's scope (``commit_guard_scope``); every commit the
#: build makes through ``commit_change`` — stage commits, checkpoints, the partial or final PR,
#: a follow-up's — passes through it. A person's own commit (finding_overrides) never does.
_COMMIT_GUARD: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "boss_commit_guard", default=None)


@contextlib.contextmanager
def commit_guard_scope():
    """One build's scope: yields a holder whose ``guard`` the build sets once it knows it."""
    holder: dict = {"guard": None}
    token = _COMMIT_GUARD.set(holder)
    try:
        yield holder
    finally:
        _COMMIT_GUARD.reset(token)


def _guarded(branch: str, path: str, content: Any) -> Any:
    holder = _COMMIT_GUARD.get()
    guard = (holder or {}).get("guard")
    if guard is None:
        return content
    try:
        return guard(branch, path, content)
    except Exception:  # noqa: BLE001 — the guard never blocks a commit; the checks still judge
        logging.getLogger(__name__).info("commit_change: guard failed on %s", path,
                                          exc_info=True)
        return content


def commit_change(github: Any, branch: str, files: list[tuple[str, Any]], message: str,
                  per_file: Optional[Any] = None) -> list[str]:
    """ONE COMMIT PER STAGE where the repo host can (BOSSAPP-946). A host with a batch commit
    (LocalGitAdapter.commit_files) writes every file of a stage as ONE commit with the stage's
    message; the local-first HelpDesk's change set had 52 commits, one per file, each named
    "BOSS proposal update: <file>". A host without one (GitHub's contents API) commits per file,
    as before, with `per_file(path)` as each message when given. Returns the commit shas.

    A DELETION IS A CHANGE: content None deletes the path (the batch host's commit_files
    already does; a per-file host through its `delete_file`). A host that cannot delete refuses
    in words — never a "done" over a file that is still on the branch."""
    files = [(str(p), c) for p, c in files]
    if not files:
        return []
    # A BINARY IS NEVER COMMITTED AS TEXT (2026-12-28: six parquet fixtures pushed as
    # "BOSS proposal update" with every non-UTF-8 byte dropped). Text content with a NUL byte
    # is a binary that went through a text codec: refused before ANY file of the change lands.
    _binary = [p for p, c in files if isinstance(c, str) and "\x00" in c]
    if _binary:
        raise RuntimeError(
            f"Refused to commit {', '.join(_binary[:5])}: binary content (a NUL byte) arrived as "
            "text, so writing it would corrupt the file. BOSS carries text files only; the "
            "file stays as it is on the branch.")
    # LESSON IDS NEVER LAND IN CODE (remediation_guards): an id a builder copied from "Learned
    # so far" into a comment is removed from the lines this commit adds.
    files = [(p, _without_lesson_ids(github, branch, p, c)) for p, c in files]
    # THE RULESET'S AUTOFIX POLICY HOLDS ON EVERY BUILD COMMIT (dry run 4): a `human` / `never`
    # rule's lines are put back before they reach the branch.
    files = [(p, _guarded(branch, p, c)) for p, c in files]
    batch = getattr(github, "commit_files", None)
    if callable(batch):
        return [batch(branch, dict(files), message)]
    shas: list[str] = []
    for path, content in files:
        msg = per_file(path) if per_file else message
        if content is None:
            delete = getattr(github, "delete_file", None)
            if not callable(delete):
                raise RuntimeError(f"This repository host cannot delete files, so {path} "
                                   "would stay on the branch. Delete it by hand.")
            sha = delete(branch, path, msg)
            if sha:
                shas.append(sha)
            continue
        shas.append(github.upsert_file(branch, path, content, msg))
    return shas


def with_deletions(files: Any, deleted: Any) -> list[tuple[str, Any]]:
    """A stage's changes as commit_change takes them: each written file, then each deleted path
    (content None) the run removed and did not write again."""
    pairs = [(fc.path, fc.content) for fc in files or []]
    written = {p for p, _ in pairs}
    return pairs + [(str(p), None) for p in deleted or [] if str(p) not in written]


def branch_mismatches(github: Any, branch: str, files: list[tuple[str, Any]], *,
                      limit: int = 50) -> list[dict]:
    """THE COMMITTED BRANCH, NOT THE SANDBOX TREE: read every path of a commit back from the
    branch and list each one that does not hold what was judged (a deleted path still there, a
    file with other content). Empty when the branch matches, or when the host cannot read files
    (nothing to compare with). The acceptance and the gates judged the tree; this is what makes
    their verdict true of the branch the person merges (dry run 2, gap 1)."""
    read = getattr(github, "read_text_file", None)
    if not callable(read):
        return []
    out: list[dict] = []
    # Every deletion, and up to `limit` written files (a host read per file).
    checked = ([x for x in files if x[1] is None]
               + [x for x in files if x[1] is not None][:limit])
    for path, content in checked:
        try:
            got = read(branch, path)
        except Exception as exc:  # noqa: BLE001
            # A deletion must be PROVEN gone; a written file the host cannot show (a symlink,
            # a directory, a transient error) is not evidence of a difference.
            if content is None:
                out.append({"path": path, "why": f"unreadable: {type(exc).__name__}"})
            continue
        if content is None and got is not None:
            out.append({"path": path, "why": "deleted in the build, still on the branch"})
        elif content is not None and isinstance(content, str) and got != content:
            if got == "" and content != "":
                # GitHub's contents API returns NO body for a file over 1 MB (encoding
                # "none"): a big lockfile reads back empty. Not a difference it can see.
                continue
            out.append({"path": path, "why": ("missing on the branch" if got is None
                                              else "the branch holds other content")})
    return out


def review_packet_file_summaries(files: list[FileChange]) -> list[dict[str, Any]]:
    """Path + size + short preview. Never the full diff."""
    summaries: list[dict[str, Any]] = []
    for file in list(files)[:REVIEW_PACKET_MAX_FILES]:
        content = file.content or ""
        summaries.append(
            {
                "path": file.path,
                "bytes": len(content.encode("utf-8")),
                "preview": content[:REVIEW_PACKET_PREVIEW_CHARS],
            }
        )
    omitted = len(files) - REVIEW_PACKET_MAX_FILES
    if omitted > 0:
        summaries.append({"omitted_files": omitted})
    return summaries


def review_packet_prompt(*, title: str, summary: str, files: list[FileChange]) -> str:
    payload = json.dumps(review_packet_file_summaries(files), indent=2)
    if len(payload) > REVIEW_PACKET_MAX_CHARS:
        payload = payload[:REVIEW_PACKET_MAX_CHARS] + "\n…truncated…"
    return (
        "Create a review packet for a BOSS software-factory proposal.\n\n"
        f"Title: {title}\n"
        f"Summary: {summary}\n"
        f"File summaries (not full contents):\n{payload}"
    )


def fallback_review_packet(
    *,
    title: str,
    summary: str,
    files: list[FileChange],
    error: str | None = None,
) -> str:
    """Static packet when the review model cannot run. Does not invent scores."""
    paths = [file.path for file in files]
    shown = paths[:REVIEW_PACKET_MAX_FILES]
    omitted = len(paths) - len(shown)
    lines = [
        f"# Review packet unavailable for {title}",
        "",
        "The review-packet model did not produce commentary. The pull request "
        "still carries the governed diff. No UI/UX scores are inferred.",
        "",
        f"Summary: {summary}",
        f"Files changed ({len(paths)}):",
        *[f"- {path}" for path in shown],
    ]
    if omitted:
        lines.append(f"- … {omitted} more files omitted from this list")
    if error:
        # ONE PLAIN LINE, never the CLI's JSON (laptop chain 2026-12-01 posted
        # `claude CLI exited 1: {"type":"result",…"Not logged in · Please run /login"…}` here).
        from .model_failures import one_line

        lines.extend(["", one_line(error, what="Review notes skipped")])
    return "\n".join(lines)


def _repo_name(adapter: Any) -> Optional[str]:
    """The adapter's bound repository, or None when it is bound to none (it can raise then)."""
    try:
        return str(adapter.repository_full_name or "") or None
    except Exception:  # noqa: BLE001
        return None


def _failed_effect_cause(effect_kind: str, **where: Any) -> dict:
    from .cleared_causes import failed_effect_cause

    return failed_effect_cause(effect_kind, **where)


def _adapter_for(settings: Settings, owner: Optional[str], repo: Optional[str]) -> Any:
    """The repository's adapter: a local repository's (BOSSAPP-918) or GitHub's — the same
    interface, so the pipeline never asks which."""
    from . import local_repo

    if local_repo.is_local_owner(owner) and repo:
        from .local_repo_host import LocalGitAdapter

        return LocalGitAdapter(settings, owner=str(owner), repo=str(repo))
    return GitHubAdapter(settings, owner=owner, repo=repo,
                         # the install's credentials (no token given) go to the install's host
                         api_base_url=github_urls.api_base())


def _host_writes_on_caller(method):
    """Run `method(self, connection, …)` with every local change-set read and write on
    `connection` (local_repo_host.writes_on): the pull request's own writes join the caller's
    transaction instead of waiting on its row locks from a second connection
    (crun_ce0f6332, 2026-11-15). A GitHub host is untouched."""

    @functools.wraps(method)
    def wrapper(self, connection, *args, **kwargs):
        if connection is None:
            return method(self, None, *args, **kwargs)
        from . import local_repo_host

        with local_repo_host.writes_on(connection):
            return method(self, connection, *args, **kwargs)

    return wrapper


@contextlib.contextmanager
def _phase_tx(connection: Any, db_engine: Any, settings: Any, *, writes_local: bool = False):
    """Yield `connection` if the caller already holds one, or open a short transaction on `db_engine`."""
    if connection is not None:
        yield connection
        return
    from ..db import begin as _db_begin, get_engine as _get_engine
    from . import local_repo_host

    eng = db_engine or _get_engine(settings)
    with _db_begin(eng) as conn:
        if writes_local:
            with local_repo_host.writes_on(conn):
                yield conn
        else:
            yield conn


class SoftwareFactoryService:
    def __init__(
        self,
        settings: Settings,
        *,
        owner: Optional[str] = None,
        repo: Optional[str] = None,
        ports: Optional[EnginePorts] = None,
        budget_port: Optional[BudgetPort] = None,
        entitlement_port: Optional[EntitlementPort] = None,
        event_sink: Optional[EventSink] = None,
        decision_sink: Optional[DecisionSink] = None,
    ):
        self.settings = settings
        resolved_ports = ports or get_engine_ports() or EnginePorts.oss_defaults(settings)
        self.ports = resolved_ports
        self.budget = budget_port or resolved_ports.budget
        self.receipts = ReceiptService()
        # WHICH REPO is the run's decision, not a global default.
        #
        # This said `GitHubAdapter(settings)`, so every run cloned, branched and opened its PR
        # against BOSS_TARGET_GITHUB_* no matter what the task asked for. The caller had already
        # resolved `spec["owner"]/spec["repo"]` and minted a token for THAT repo, so the two
        # disagreed silently: a task targeting a project repo authenticated for that repo
        # and then pushed to the default sandbox, where its edits landed as 17k lines of "new"
        # files because none of the originals were there. The run reported success.
        #
        # A run that names a repo gets that repo; the setting remains the default for runs that
        # do not.
        self.github = _adapter_for(settings, owner, repo)
        self.pipeline = make_pipeline_adapter(settings, github=self.github)
        #: A fixed adapter, when a caller (a test) supplies one. Otherwise each model call asks
        #: model_routing for the PROJECT's model at the time it is made.
        self.openai = None
        self.entitlements = entitlement_port or resolved_ports.entitlement
        self.events = event_sink or resolved_ports.events
        self.decisions = decision_sink or resolved_ports.decisions
        self.specpack = SpecPackService(settings)
        self.sandbox_validation = SandboxValidationAdapter(settings)
        # Dual-plane honesty: factory historically used BOSS_GITHUB_TOKEN / App env
        # (legacy_env). When a Mission Control primary binding is present we prefer it
        # (mission_control_binding). Callers and API responses surface which plane ran.
        self.github_plane: str = "legacy_env"
        self.github_binding_id: Optional[str] = None
        self.github_connection_id: Optional[str] = None

    def bind_project_github(
        self,
        connection: Any,
        project_id: str,
        *,
        selector: Optional[str] = None,
        owner: Optional[str] = None,
        repo: Optional[str] = None,
    ) -> dict[str, Any]:
        """Bind (see _bind_project_github). A build's outage-resilient adapter (github_outage,
        BOSSAPP-922) stays in place across a rebind: the binding refreshes the GitHub adapter
        INSIDE it, and a build already on its local mirror stays there."""
        wrapper = self.github if hasattr(self.github, "go_offline") else None
        if wrapper is None:
            return self._bind_project_github(connection, project_id, selector=selector,
                                             owner=owner, repo=repo)
        self.github = wrapper.primary
        try:
            return self._bind_project_github(connection, project_id, selector=selector,
                                             owner=owner, repo=repo)
        finally:
            wrapper._primary = self.github  # noqa: SLF001 — the wrapper's own adapter, refreshed
            self.github = wrapper
            if wrapper.offline:
                from .local_repo_host import LocalSandboxPipeline

                self.pipeline = LocalSandboxPipeline(self.settings, wrapper.mirror())
            else:
                self.pipeline = make_pipeline_adapter(self.settings, github=wrapper.primary)

    def _bind_project_github(
        self,
        connection: Any,
        project_id: str,
        *,
        selector: Optional[str] = None,
        owner: Optional[str] = None,
        repo: Optional[str] = None,
    ) -> dict[str, Any]:
        """Prefer the project's primary Mission Control binding for factory GitHub I/O.

        When a binding exists and its credentials resolve, rebinds ``self.github`` (and
        pipeline) to that adapter and sets ``github_plane=mission_control_binding``.
        Otherwise keeps the legacy env/App adapter and sets ``github_plane=legacy_env``.

        Returns a plane descriptor suitable for API honesty fields.
        """
        from .github_connections import (
            GitHubConnectionService,
            GitHubConnectionStateError,
            GitHubRepositoryBindingNotFoundError,
        )
        from .repo_registry import RepositoryResolutionError, resolve_repository_target

        plane = {
            "github_plane": "legacy_env",
            "github_binding_id": None,
            "github_connection_id": None,
            "owner": owner or getattr(self.github, "owner", None),
            "repo": repo or getattr(self.github, "repo", None),
            "full_name": getattr(self.github, "repository_full_name", None),
            "source": "legacy_settings",
        }
        from . import local_repo

        if local_repo.is_local_owner(owner):
            # BOSSAPP-918: the code lives in a repository BOSS keeps on this machine. Nothing
            # to authenticate; the same adapter interface, backed by the bare repository.
            self.github = _adapter_for(self.settings, owner, repo)
            self.pipeline = make_pipeline_adapter(self.settings, github=self.github)
            self.github_plane = "local"
            plane.update({"github_plane": "local", "owner": owner, "repo": repo,
                          "full_name": f"{owner}/{repo}", "source": "local"})
            return plane
        try:
            target = resolve_repository_target(
                connection,
                self.settings,
                project_id,
                selector=selector
                or (
                    f"{owner}/{repo}"
                    if owner and repo
                    else None
                ),
                allow_legacy_fallback=True,
            )
        except RepositoryResolutionError:
            self.github_plane = "legacy_env"
            self.github_binding_id = None
            self.github_connection_id = None
            return plane

        plane["owner"] = target.get("owner") or plane["owner"]
        plane["repo"] = target.get("repo") or plane["repo"]
        plane["full_name"] = target.get("full_name") or plane["full_name"]
        plane["source"] = target.get("source") or plane["source"]
        if local_repo.is_local_owner(plane["owner"]):
            return self._bind_project_github(connection, project_id, owner=plane["owner"],
                                             repo=plane["repo"])
        binding_id = target.get("binding_id")
        if not binding_id:
            # Registry fell back to BOSS_TARGET_GITHUB_* — still the legacy plane.
            if plane["owner"] and plane["repo"]:
                self.github = GitHubAdapter(
                    self.settings, owner=plane["owner"], repo=plane["repo"],
                    api_base_url=github_urls.api_base(),   # install credentials, install host
                )
                self.pipeline = make_pipeline_adapter(self.settings, github=self.github)
            self.github_plane = "legacy_env"
            self.github_binding_id = None
            self.github_connection_id = target.get("connection_id")
            plane["github_plane"] = "legacy_env"
            return plane

        try:
            gh_conn = GitHubConnectionService(self.settings)
            adapter, connection_row, binding = gh_conn.adapter_for_binding(
                connection,
                project_id=project_id,
                binding_id=binding_id,
            )
        except (
            GitHubConnectionStateError,
            GitHubRepositoryBindingNotFoundError,
            Exception,
        ):
            # Binding present but credentials/connection not usable — fall back honestly.
            if plane["owner"] and plane["repo"]:
                self.github = GitHubAdapter(
                    self.settings, owner=plane["owner"], repo=plane["repo"],
                    api_base_url=github_urls.api_base(),   # install credentials, install host
                )
                self.pipeline = make_pipeline_adapter(self.settings, github=self.github)
            self.github_plane = "legacy_env"
            self.github_binding_id = binding_id
            self.github_connection_id = target.get("connection_id")
            plane["github_plane"] = "legacy_env"
            plane["github_binding_id"] = binding_id
            plane["github_connection_id"] = target.get("connection_id")
            plane["source"] = "binding_fallback_legacy_env"
            return plane

        self.github = adapter
        self.pipeline = make_pipeline_adapter(self.settings, github=self.github)
        self.github_plane = "mission_control_binding"
        self.github_binding_id = binding.get("id") or binding_id
        self.github_connection_id = (
            (connection_row or {}).get("id") or target.get("connection_id")
        )
        plane.update(
            {
                "github_plane": "mission_control_binding",
                "github_binding_id": self.github_binding_id,
                "github_connection_id": self.github_connection_id,
                "owner": binding.get("owner") or plane["owner"],
                "repo": binding.get("name") or plane["repo"],
                "full_name": binding.get("full_name") or plane["full_name"],
                "source": target.get("source") or "registry:primary",
            }
        )
        return plane

    def _github_plane_fields(self) -> dict[str, Any]:
        return {
            "github_plane": self.github_plane,
            "github_binding_id": self.github_binding_id,
            "github_connection_id": self.github_connection_id,
        }

    def describe_github_plane(
        self,
        connection: Any,
        project_id: str,
        *,
        selector: Optional[str] = None,
    ) -> dict[str, Any]:
        """Read-only dual-plane honesty for operator cards.

        Does **not** rebind adapters or resolve SecretRefs — safe on GET /factory/wip.
        Reports whether a Mission Control primary binding exists vs the legacy
        ``BOSS_GITHUB_TOKEN`` / ``BOSS_TARGET_GITHUB_*`` settings plane.
        """
        from .repo_registry import RepositoryResolutionError, resolve_repository_target

        plane: dict[str, Any] = {
            "github_plane": "legacy_env",
            "github_binding_id": None,
            "github_connection_id": None,
            "owner": getattr(self.github, "owner", None),
            "repo": getattr(self.github, "repo", None),
            "full_name": getattr(self.github, "repository_full_name", None),
            "source": "legacy_settings",
        }
        try:
            target = resolve_repository_target(
                connection,
                self.settings,
                project_id,
                selector=selector,
                allow_legacy_fallback=True,
            )
        except RepositoryResolutionError as error:
            plane["reason"] = str(error)[:240]
            return plane

        plane["owner"] = target.get("owner") or plane["owner"]
        plane["repo"] = target.get("repo") or plane["repo"]
        plane["full_name"] = target.get("full_name") or plane["full_name"]
        plane["source"] = target.get("source") or plane["source"]
        binding_id = target.get("binding_id")
        if not binding_id:
            return plane

        plane["github_plane"] = "mission_control_binding"
        plane["github_binding_id"] = binding_id
        plane["github_connection_id"] = target.get("connection_id")
        return plane

    def _validation_follow_up(
        self, validation: PullRequestValidationResult
    ) -> list[str]:
        return self._validation_follow_up_for_status(validation.status)

    def _validation_follow_up_for_status(self, status: str) -> list[str]:
        if status == "passed":
            return [
                "Review the diff and approval context before merge.",
                "Proceed to merge approval only if the review packet also looks correct.",
            ]
        if status == "no_ci":
            return [
                "No hosted CI is configured for this repository; review the diff and BOSS sandbox checks before merge.",
                "Proceed to merge approval only if the review packet and sandbox evidence look correct.",
            ]
        if status == "failed":
            return [
                "Fix the failing sandbox validation before merge approval.",
                "Review the failing validation evidence linked from the test report.",
            ]
        if status == "timed_out":
            return [
                "Wait for GitHub validation to complete or inspect why the checks stalled.",
                "Do not approve merge until the test report shows passed validation.",
            ]
        return [
            "Wait for GitHub validation to complete before merge approval.",
            "Inspect the linked check runs if validation does not finish normally.",
        ]

    def _review_confidence(self, validation: PullRequestValidationResult) -> str:
        return self._review_confidence_for_status(validation.status)

    def _review_confidence_for_status(self, status: str) -> str:
        if status == "passed":
            return "ci-passed-manual-review-required"
        if status == "no_ci":
            return "ci-none-manual-review-required"
        if status == "failed":
            return "ci-failed-review-required"
        return "ci-incomplete-review-required"

    def _review_recommendation(self, validation: PullRequestValidationResult) -> str:
        return self._review_recommendation_for_status(validation.status)

    def _review_recommendation_for_status(self, status: str) -> str:
        if status == "passed":
            return "Review the draft PR and merge manually after approval."
        if status == "no_ci":
            return "No hosted CI configured; review the diff and sandbox checks before approving merge."
        if status == "failed":
            return "Do not merge until the failing sandbox validation evidence is fixed."
        return "Do not merge until GitHub validation completes successfully."

    def _scope(self, connection: Any, project_id: str) -> dict:
        row = connection.execute(
            sql(
                """
                SELECT p.id AS project_id, p.name AS project_name, w.id AS workspace_id, o.id AS org_id
                FROM projects p
                JOIN workspaces w ON w.id = p.workspace_id
                JOIN orgs o ON o.id = w.org_id
                WHERE p.id = :project_id
                """
            ),
            {"project_id": project_id},
        ).mappings().first()
        if not row:
            raise ValueError(f"Unknown project_id: {project_id}")
        return dict(row)

    def _data_boundary_for_task(
        self, connection: Any, task_id: Optional[str]
    ) -> str:
        if not task_id:
            return "internal"
        row = connection.execute(
            sql("SELECT data_boundary FROM tasks WHERE id = :task_id"),
            {"task_id": task_id},
        ).mappings().first()
        return normalize_data_boundary(row["data_boundary"] if row else None)

    def _block_github_effect_for_data_boundary(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        effect_kind: str,
        actor: str,
    ) -> Optional[dict]:
        boundary = self._data_boundary_for_task(connection, task_id)
        if boundary not in {"restricted", "local-only"}:
            return None

        decision_id = self.decisions.create_blocking(
            connection,
            project_id,
            task_id,
            "Data boundary blocks GitHub external effect",
            {
                "action": "reclassify_or_configure_approved_boundary_adapter",
                "effect_kind": effect_kind,
                "data_boundary": boundary,
            },
            {},
            "data_boundary_blocks_external_effect",
        )
        self.events.emit(
            connection,
            project_id,
            "policy.denied",
            actor,
            "github_effect",
            effect_kind,
            {
                "effect_kind": effect_kind,
                "data_boundary": boundary,
                "decision_id": decision_id,
                "reason": "data_boundary_not_allowed_for_github",
            },
        )
        return {
            "status": "blocked",
            "decision_id": decision_id,
            "data_boundary": boundary,
            "message": (
                f"{boundary} data cannot be sent to GitHub without an approved "
                "boundary adapter."
            ),
        }

    def _route_model_execution(
        self,
        connection: Any,
        project_id: str,
        *,
        task_id: Optional[str],
        task_kind: str,
        preferred_capabilities: list[str],
        optional: bool = False,
    ) -> dict:
        """Route a model call, or a blocking card saying why none can run.

        ``optional``: the call is a nice-to-have (the PR's review packet). With no eligible
        source the route comes back marked ``unavailable`` and NO card is raised: the caller
        goes on without it. Since every install uses the real entitlement port (BOSSAPP-1460),
        a project with no connected source (the scripted engine, a CLI-only engine, a
        local-first project) has no route, and blocking there failed every PR."""
        data_boundary = self._data_boundary_for_task(connection, task_id)
        route = self.entitlements.preview_route(
            connection,
            project_id,
            skill_id="model.generate_text",
            task_kind=task_kind,
            workload_class="owner_sandbox",
            risk_tier=1,
            data_boundary=data_boundary,
            preferred_capabilities=preferred_capabilities,
            actor="coding_worker",
        )
        if route.get("source_id"):
            return route
        if optional:
            return {**route, "unavailable": True}

        rejected = route.get("rejected_sources") or []
        missing_openai = any(
            item.get("source_id") == "openai_api"
            and item.get("reason") == "missing_credentials"
            for item in rejected
        )
        if missing_openai:
            decision_id = self.decisions.create_blocking(
                connection,
                project_id,
                task_id,
                "OpenAI integration is not configured",
                {"action": "provide_openai_api_key"},
                {"routing_log_id": route["route_decision_log_id"]},
                "missing_openai_credentials",
            )
            return {
                "blocked": {
                    "status": "blocked",
                    "decision_id": decision_id,
                    "message": "OPENAI_API_KEY is not configured.",
                }
            }

        decision_id = self.decisions.create_blocking(
            connection,
            project_id,
            task_id,
            "No eligible model entitlement source is available",
            {"action": "review_entitlement_sources"},
            {"routing_log_id": route["route_decision_log_id"]},
            "no_eligible_model_source",
        )
        return {
            "blocked": {
                "status": "blocked",
                "decision_id": decision_id,
                "message": route.get("denial_reason")
                or "No eligible model entitlement source was available.",
            }
        }

    def _resolve_agent_module(
        self,
        connection: Any,
        project_id: str,
        *,
        requested_module_id: Optional[str],
        job_kind: str,
    ) -> dict | None:
        if requested_module_id:
            return self.specpack.resolve_installed_agent_module(
                connection, project_id, requested_module_id
            )
        return self.specpack.find_default_agent_module_for_job_kind(
            connection, project_id, job_kind
        )

    def _module_prompt(
        self, module_spec: dict | None, bundle_key: str
    ) -> Optional[str]:
        if not module_spec:
            return None
        prompt_bundle = module_spec.get("prompt_bundle") or {}
        value = prompt_bundle.get(bundle_key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _module_preferred_capabilities(
        self, module_spec: dict | None, fallback: list[str]
    ) -> list[str]:
        if not module_spec:
            return fallback
        runtime = module_spec.get("runtime") or {}
        preferred = runtime.get("preferred_capabilities")
        if isinstance(preferred, list):
            cleaned = [item for item in preferred if isinstance(item, str) and item]
            if cleaned:
                return cleaned
        return fallback

    def _merge_system_prompts(self, *parts: Optional[str]) -> Optional[str]:
        merged = [part.strip() for part in parts if isinstance(part, str) and part.strip()]
        if not merged:
            return None
        return "\n\n".join(merged)

    def _module_descriptor(self, module_spec: dict | None) -> dict:
        if not module_spec:
            return {}
        role = module_spec.get("role") or {}
        return {
            "id": module_spec.get("id"),
            "version": module_spec.get("version"),
            "display_name": module_spec.get("display_name"),
            "publisher": module_spec.get("publisher"),
            "category": module_spec.get("category"),
            "role_key": role.get("role_key") or role.get("role_id"),
            "config": module_spec.get("config") or {},
        }

    def _run_sandbox_validation(
        self,
        connection: Any,
        scope: dict,
        project_id: str,
        task_id: Optional[str],
        dedupe_key: str,
        branch_name: str,
        created_by_job_id: Optional[str],
    ) -> tuple[Optional[dict], Optional[str], Optional[str]]:
        if not self.sandbox_validation.enabled:
            return None, None, None

        validation_dedupe_key = f"{dedupe_key}:sandbox-validation"
        commands = self.sandbox_validation.configured_commands()
        receipt, created = self.receipts.create_or_reuse(
            connection,
            scope["org_id"],
            scope["workspace_id"],
            project_id,
            validation_dedupe_key,
            "sandbox.validation.run",
            {
                "repository": self.github.repository_full_name,
                "branch_name": branch_name,
                "repo_path": str(self.settings.sandbox_validation_repo_path or ""),
            },
            {"branch_name": branch_name, "commands": commands},
            created_by_job_id=created_by_job_id,
        )
        if not created and receipt["status"] == "succeeded":
            result = receipt["result"] or {}
            return result.get("validation"), receipt["id"], receipt["status"]

        try:
            result = self.sandbox_validation.run(branch_name)
            payload = self.sandbox_validation.to_payload(result)
        except SandboxValidationConfigurationError as error:
            payload = {
                "status": "failed",
                "summary": f"Sandbox local validation could not run: {error}",
                "repository_path": str(self.settings.sandbox_validation_repo_path or ""),
                "branch_name": branch_name,
                "head_sha": None,
                "completed": False,
                "commands": [],
            }

        if payload["status"] == "passed":
            self.receipts.mark_succeeded(
                connection,
                receipt["id"],
                f"local-sandbox:{branch_name}",
                {"validation": payload},
            )
            event_type = "software_factory.local_validation_passed"
            receipt_status = "succeeded"
        else:
            self.receipts.mark_failed(
                connection,
                receipt["id"],
                {"validation": payload},
            )
            event_type = "software_factory.local_validation_failed"
            receipt_status = "failed"

        self.events.emit(
            connection,
            project_id,
            event_type,
            "coding_worker",
            "receipt",
            receipt["id"],
            {
                "task_id": task_id,
                "branch_name": branch_name,
                "status": payload["status"],
                "summary": payload["summary"],
            },
        )
        return payload, receipt["id"], receipt_status

    def _combine_validation_evidence(
        self,
        github_validation: PullRequestValidationResult,
        local_validation: Optional[dict],
    ) -> tuple[str, str, list[str]]:
        sources = ["github.check_runs"]
        if local_validation is not None:
            sources.append("local.sandbox_commands")
            local_status = str(local_validation.get("status") or "failed")
            local_summary = str(
                local_validation.get("summary") or "Sandbox local validation failed."
            )
            if local_status != "passed":
                return "failed", local_summary, sources

        return github_validation.status, github_validation.summary, sources

    def _build_security_dependency_review(
        self,
        files: list[FileChange],
    ) -> dict:
        dependency_markers = {
            "package.json",
            "pnpm-lock.yaml",
            "package-lock.json",
            "yarn.lock",
            "requirements.txt",
            "pyproject.toml",
            "poetry.lock",
            "uv.lock",
            "dockerfile",
            "docker-compose.yml",
            "docker-compose.yaml",
            "github/workflows",
        }
        security_markers = {
            "auth",
            "oidc",
            "saml",
            "scim",
            "security",
            "policy",
            "permission",
            "secret",
            "token",
            "credential",
            ".env",
            "config",
        }
        secret_pattern = re.compile(
            r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*['\"][^'\"\n]{8,}['\"]"
        )
        dependency_files: list[str] = []
        security_sensitive_files: list[str] = []
        findings: list[dict] = []
        for file in files:
            normalized = file.path.lower().lstrip("./")
            basename = normalized.rsplit("/", 1)[-1]
            if basename in dependency_markers or any(
                marker in normalized for marker in dependency_markers
            ):
                dependency_files.append(file.path)
            if any(marker in normalized for marker in security_markers):
                security_sensitive_files.append(file.path)
            matches = list(secret_pattern.finditer(file.content))
            if matches:
                findings.append(
                    {
                        "severity": "high",
                        "kind": "hardcoded_secret_candidate",
                        "path": file.path,
                        "message": (
                            "Potential hardcoded credential pattern detected; "
                            "replace with SecretRef/env-backed configuration before merge."
                        ),
                        "match_count": len(matches),
                    }
                )

        status = "passed"
        if findings:
            status = "failed"
        elif dependency_files or security_sensitive_files:
            status = "warning"

        required_follow_up = []
        if findings:
            required_follow_up.append("Remove hardcoded credential candidates before merge.")
        if dependency_files:
            required_follow_up.append(
                "Confirm dependency changes are intentional and covered by CI/security review."
            )
        if security_sensitive_files:
            required_follow_up.append(
                "Have a security-aware reviewer inspect sensitive auth/policy/config changes."
            )

        return {
            "status": status,
            "dependency_files": dependency_files,
            "security_sensitive_files": security_sensitive_files,
            "findings": findings,
            "required_follow_up": required_follow_up,
            "review_method": "deterministic_path_and_content_scan",
        }

    def _build_browser_validation_review(self, files: list[FileChange], *,
                                         render_evidence: Optional[dict] = None) -> dict:
        browser_relevant_files = [
            file.path
            for file in files
            if file.path.startswith("apps/web/")
            or file.path.endswith((".tsx", ".jsx", ".css", ".scss"))
        ]
        if not browser_relevant_files:
            return {
                "status": "not_applicable",
                "browser_relevant_files": [],
                "evidence_refs": [],
                "required_follow_up": [],
            }
        # APP-4 (#94): if render evidence was captured (served HTML now, headless capture later),
        # run the deterministic visual rubric and return a REAL passed|failed with findings —
        # instead of the old hardcoded required_not_run no-op.
        if render_evidence is not None:
            from .visual_gate import evaluate_visual
            verdict = evaluate_visual(render_evidence)
            return {
                "status": verdict["status"],
                "browser_relevant_files": browser_relevant_files,
                "evidence_refs": verdict["evidence_refs"],
                "findings": verdict["findings"],
                "checks": verdict["checks"],
                "required_follow_up": ([] if verdict["status"] == "passed"
                                       else ["Fix the visual/UX findings before a UI-affecting merge."]),
            }
        return {
            "status": "required_not_run",
            "browser_relevant_files": browser_relevant_files,
            "evidence_refs": [],
            "required_follow_up": [
                "Capture browser validation evidence before approving a UI-affecting merge."
            ],
        }

    def _build_release_go_no_go(
        self,
        *,
        validation_status: str,
        validation_summary: str,
        security_dependency_review: dict,
        browser_validation: dict,
        evidence_refs: list[str],
    ) -> dict:
        blockers: list[str] = []
        warnings: list[str] = []
        if validation_status not in ("passed", "no_ci"):
            blockers.append("ci_or_sandbox_validation_not_passed")
        if security_dependency_review["status"] == "failed":
            blockers.append("security_dependency_review_failed")
        if security_dependency_review["status"] == "warning":
            warnings.append("security_or_dependency_reviewer_required")
        if browser_validation["status"] == "failed":
            blockers.append("visual_gate_failed")   # APP-4: a real failed visual gate blocks the merge
        elif browser_validation["status"] == "required_not_run":
            warnings.append("browser_validation_required_before_merge")

        if blockers:
            status = "no_go"
            recommendation = "Hold merge approval until blockers are resolved."
        elif warnings:
            status = "conditional_go"
            recommendation = (
                "Proceed only after the listed follow-up evidence is attached."
            )
        else:
            status = "go"
            recommendation = "Ready for human merge review; no auto-merge permitted."

        return {
            "status": status,
            "blockers": blockers,
            "warnings": warnings,
            "validation_status": validation_status,
            "validation_summary": validation_summary,
            "security_dependency_status": security_dependency_review["status"],
            "browser_validation_status": browser_validation["status"],
            "evidence_refs": evidence_refs,
            "recommendation": recommendation,
        }

    def create_plan_artifact(
        self,
        connection: Any,
        project_id: str,
        reservation_id: str,
        dedupe_key: str,
        prompt: str,
        system_prompt: Optional[str],
        created_by_job_id: Optional[str] = None,
        agent_module_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> dict:
        reservation = self.budget.assert_active_reservation(
            connection, project_id, reservation_id
        )
        if not reservation:
            decision_id = self.decisions.create_blocking(
                connection,
                project_id,
                None,
                "Missing active reservation for OpenAI call",
                {"action": "create_budget_reservation"},
                {},
                "missing_reservation",
            )
            return {"status": "blocked", "decision_id": decision_id}

        module_spec = self._resolve_agent_module(
            connection,
            project_id,
            requested_module_id=agent_module_id,
            job_kind="openai.plan",
        )
        route = self._route_model_execution(
            connection,
            project_id,
            task_id=None,
            task_kind="planning",
            preferred_capabilities=self._module_preferred_capabilities(
                module_spec, ["planning", "summarization"]
            ),
        )
        if route.get("blocked"):
            self.budget.release(
                connection,
                project_id,
                reservation_id,
                "Released reservation because no eligible model entitlement source was available.",
            )
            return route["blocked"]

        scope = self._scope(connection, project_id)
        receipt, created = self.receipts.create_or_reuse(
            connection,
            scope["org_id"],
            scope["workspace_id"],
            project_id,
            dedupe_key,
            "openai.responses.create",
            {
                "model": route["model_id"],
                "source_id": route["source_id"],
                "routing_log_id": route["route_decision_log_id"],
            },
            {"prompt": prompt, "system_prompt": system_prompt},
            created_by_job_id=created_by_job_id,
        )
        if not created and receipt["status"] == "succeeded":
            self.budget.release(
                connection,
                project_id,
                reservation_id,
                "Released reservation because the effect was already satisfied by a prior receipt.",
            )
            return {
                "status": "reused",
                "artifact_id": receipt["result"].get("artifact_id"),
                "receipt_id": receipt["id"],
                "output_text": receipt["result"].get("output_text"),
            }

        try:
            merged_system = self._merge_system_prompts(
                self._module_prompt(module_spec, "system"),
                self._module_prompt(module_spec, "planning"),
                system_prompt,
                "You have read-only tools to fetch the project's real data "
                "(budget/costs, project status, and codebase files). Call them to "
                "ground your plan in reality before answering. Cite concrete numbers "
                "and files you retrieved; do not invent figures. "
                "You also have write tools: create_followup_task (low risk, runs "
                "immediately) and open_incident (high risk — it will be deferred to a "
                "human decision and only run on approval). Use them when the task "
                "clearly warrants concrete action; prefer create_followup_task for "
                "routine next steps. "
                "If MCP tools are available (their names start with 'mcp_'), you may "
                "have web-research tools (e.g. study_site / fetch_page) to study a live "
                "external website before writing about it — ALWAYS study the real site "
                "first when the task references a URL, and cite concrete things you "
                "found (pages, features, copy) instead of inventing them. "
                "When the task asks you to PRODUCE A DOCUMENT (a PRD, spec, report, or "
                "proposal), write the COMPLETE document in markdown and then call the "
                "publish_document tool with the full markdown to render it as a PDF and "
                "open a GitHub pull request for human review (high risk — deferred for "
                "approval). Do not just describe the document; actually publish it.",
            )
            finalize_ctx = {
                "prompt": prompt,
                "receipt_id": receipt["id"],
                "reservation_id": reservation_id,
                "reservation_amount": int(reservation["amount_usd_micros"]),
                "route_model_id": route["model_id"],
                "route_source_id": route["source_id"],
                "route_log_id": route["route_decision_log_id"],
                "module_descriptor": self._module_descriptor(module_spec),
                "module_id": module_spec.get("id") if isinstance(module_spec, dict) else None,
                "job_kind": "openai.plan",
                "skill_caller": "software_factory",
                "created_by_job_id": created_by_job_id,
            }
            loop_result = run_agent_loop(
                connection,
                self.settings,
                project_id,
                merged_system,
                prompt,
                task_id=task_id,
                finalize_ctx=finalize_ctx,
            )
        except IntegrationConfigurationError as error:
            self.receipts.mark_failed(
                connection, receipt["id"], {"message": str(error)}
            )
            self.budget.release(
                connection,
                project_id,
                reservation_id,
                "Released reservation because OpenAI credentials are not configured.",
            )
            decision_id = self.decisions.create_blocking(
                connection,
                project_id,
                None,
                "OpenAI integration is not configured",
                {"action": "provide_openai_api_key"},
                {},
                "missing_openai_credentials",
            )
            return {
                "status": "blocked",
                "decision_id": decision_id,
                "message": str(error),
            }
        except Exception as error:
            self.receipts.mark_failed(
                connection, receipt["id"], {"message": str(error)}
            )
            self.budget.release(
                connection,
                project_id,
                reservation_id,
                "Released reservation because the OpenAI plan call failed.",
            )
            self.events.emit(
                connection,
                project_id,
                "software_factory.plan_failed",
                "coding_worker",
                "receipt",
                receipt["id"],
                {"message": str(error)},
            )
            return {
                "status": "failed",
                "receipt_id": receipt["id"],
                "message": str(error),
            }

        if loop_result["status"] == "suspended":
            # The agent paused on a high-risk action; the plan is finalized later
            # when the human approves and the run resumes to completion.
            return {
                "status": "suspended",
                "run_id": loop_result["run_id"],
                "decision_id": loop_result.get("decision_id"),
                "message": "Plan paused for human approval of a high-risk action.",
            }
        return self._finalize_plan_run(connection, loop_result["run_id"])

    def _finalize_plan_run(self, connection: Any, run_id: str) -> dict:
        """Turn a completed agent run into a plan_draft artifact + settled cost +
        review decision. Called when the run finishes — immediately, or later
        after a suspend -> approve -> resume cycle."""
        run = load_agent_run(connection, run_id)
        ctx = (run.get("finalize_ctx") if run else None) or {}
        project_id = run["project_id"]
        task_id = run["task_id"]
        output_text = run.get("output_text") or ""
        usage = run.get("usage") or {}
        transcript = run.get("transcript") or []
        artifact_id = create_artifact(
            connection,
            self.settings,
            project_id,
            task_id,
            "plan_draft",
            "OpenAI plan draft",
            {
                "prompt": ctx.get("prompt"),
                "output_text": output_text,
                "agent_module": ctx.get("module_descriptor") or {},
                "usage": usage,
                "cost_usd_micros": estimate_cost_usd_micros(usage),
                "agent_transcript": transcript,
                "tool_calls": len(transcript),
                "agent_run_id": run_id,
            },
            created_by_job_id=ctx.get("created_by_job_id"),
        )
        self.receipts.mark_succeeded(
            connection,
            ctx["receipt_id"],
            "agent_loop",
            {"artifact_id": artifact_id, "output_text": output_text},
        )
        self.budget.settle(
            connection,
            project_id,
            ctx["reservation_id"],
            ctx["receipt_id"],
            "model",
            usage.get("model") or ctx.get("route_model_id"),
            int(ctx.get("reservation_amount") or 0),
            estimate_cost_usd_micros(usage),
            included_in_subscription=model_routing.call_is_included(
                connection, self.settings, project_id, usage),
        )
        self.events.emit(
            connection,
            project_id,
            "software_factory.plan_created",
            "coding_worker",
            "artifact",
            artifact_id,
            {
                "receipt_id": ctx["receipt_id"],
                "routing_log_id": ctx.get("route_log_id"),
                "source_id": ctx.get("route_source_id"),
                "model_id": ctx.get("route_model_id"),
                "agent_module_id": ctx.get("module_id"),
            },
        )
        decision_id = None
        if task_id:
            task_row = connection.execute(
                sql("SELECT title FROM tasks WHERE id = :t AND project_id = :p"),
                {"t": task_id, "p": project_id},
            ).mappings().first()
            decision_id = self.decisions.create_blocking(
                connection,
                project_id,
                task_id,
                f"Review plan draft for {(task_row['title'] if task_row else None) or 'queued task'}",
                {"action": "review_plan_draft", "artifact_id": artifact_id},
                {},
                "plan_ready_for_review",
            )
        return {
            "status": "created",
            "artifact_id": artifact_id,
            "receipt_id": ctx["receipt_id"],
            "output_text": output_text,
            "decision_id": decision_id,
        }

    def resume_plan_run(self, connection: Any, run_id: str) -> dict:
        """Resume a suspended plan run after a human approval; finalize if it
        completes (it may suspend again on another high-risk action)."""
        from .agent_loop import resume_agent_run

        result = resume_agent_run(connection, self.settings, run_id)
        if result.get("status") == "completed":
            return self._finalize_plan_run(connection, run_id)
        return result

    def _pull_request_settled(self, pull_request_number: int) -> Optional[dict]:
        """{"state": "merged", "sha"} or {"state": "closed"} when the host already settled this
        pull request, else None (open, or the host cannot say)."""
        read = getattr(self.github, "pull_request_state", None)
        if not callable(read):
            return None
        try:
            pr = read(int(pull_request_number)) or {}
        except Exception:  # noqa: BLE001 — unread: merge as before
            return None
        if pr.get("merged"):
            return {"state": "merged",
                    "sha": str(pr.get("merge_commit_sha") or pr.get("head_sha") or "merged")}
        if str(pr.get("state") or "") == "closed":
            return {"state": "closed"}
        return None

    def _after_merge_failure(self, connection: Any, project_id: str, decision_id: str,
                             pull_request_number: int, pull_request_url: str,
                             branch_name: Optional[str], receipt_id: str, message: str,
                             *, pinned: bool = False) -> dict:
        """A failed merge, classified and acted on in words (merge_failures)."""
        from . import merge_failures

        return merge_failures.handle(self, connection, project_id, decision_id,
                                     pull_request_number, pull_request_url, branch_name,
                                     receipt_id, message, pinned=pinned)

    def _merge_after_restack(self, connection: Any, project_id: str, pull_request_number: int,
                             title: str, branch_name: Optional[str], receipt_id: str,
                             pull_request_url: str, *,
                             pre_events: Optional[list[tuple]] = None,
                             approved_head: Optional[str] = None) -> Any:
        """Tier 1b of conflict recovery (pr_follow_up): the merge result, or None."""
        merged_of = getattr(self.github, "last_merged_pull_request", None)
        restack = getattr(self.github, "restack_after_merge", None)
        if not branch_name or not callable(merged_of) or not callable(restack):
            return None
        try:
            earlier = merged_of(branch_name)
            if not earlier or int(earlier["number"]) == int(pull_request_number):
                return None
            done = restack(branch_name, str(earlier.get("head_sha") or ""),
                           number=int(earlier["number"]))
            if not done.get("restacked"):
                return None
            restacked_head = str(done.get("head_sha") or "").strip()
            if not restacked_head and callable(getattr(self.github, "pull_request_snapshot", None)):
                restacked_head = str(
                    (self.github.pull_request_snapshot(pull_request_number) or {}).get("head_sha")
                    or ""
                ).strip()
            if approved_head and not restacked_head:
                import logging

                logging.getLogger(__name__).warning(
                    "merge_after_restack: restacked head unreadable for %s; refusing unpinned merge",
                    pull_request_url,
                )
                return None
            event_payload = {
                "pull_request_url": pull_request_url, "after": int(earlier["number"]),
                "paths": done.get("paths") or [],
                "why": f"its branch still carried #{earlier['number']}'s merged commits; put "
                       "it back on its base with only the follow-up change, then merged",
            }
            if pre_events is not None:
                pre_events.append((
                    "software_factory.pull_request_restacked",
                    "release_manager", "receipt", receipt_id,
                    event_payload,
                ))
            elif connection is not None:
                self.events.emit(
                    connection, project_id, "software_factory.pull_request_restacked",
                    "release_manager", "receipt", receipt_id,
                    event_payload)
            restack_pin = (
                {"head_sha": restacked_head}
                if restacked_head and _accepts_kwarg(self.github.merge_pull_request, "head_sha")
                else {}
            )
            return self.github.merge_pull_request(pull_request_number, title, **restack_pin)
        except Exception:  # noqa: BLE001 — falls through to the failure path, in words
            import logging

            logging.getLogger(__name__).debug("merge_after_restack_failed", exc_info=True)
            return None

    def _mark_merge_completed(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        decision_id: str,
        actor: str,
        *,
        title: str,
        pull_request_url: str,
        branch_name: Optional[str],
        merged_sha: str,
    ) -> Optional[str]:
        self._mark_decision_executed(connection, project_id, decision_id, actor)

        if self.settings.enable_sandbox_deploy:
            return self._ensure_deployment_review_decision(
                connection,
                project_id,
                task_id,
                title=title,
                pull_request_url=pull_request_url,
                branch_name=branch_name,
                merged_sha=merged_sha,
                actor=actor,
            )

        self._complete_task(connection, project_id, task_id, actor, decision_id)
        return None

    def _mark_decision_executed(
        self, connection: Any, project_id: str, decision_id: str, actor: str
    ) -> None:
        updated = connection.execute(
            sql(
                """
                UPDATE decisions
                SET status = 'executed',
                    executed_by = :actor,
                    executed_at = now(),
                    updated_at = now()
                WHERE id = :decision_id AND status = 'approved'
                """
            ),
            {"decision_id": decision_id, "actor": actor},
        )
        if updated.rowcount == 1:
            self.events.emit(
                connection,
                project_id,
                "decision.executed",
                actor,
                "decision",
                decision_id,
                {},
            )

    @staticmethod
    def _approved_head_sha(connection: Any, project_id: str, decision_id: str) -> Optional[str]:
        """The head commit a merge decision was raised for (its recommendation's `head_sha`),
        or None when it names none."""
        try:
            if hasattr(connection, "begin_nested"):
                with connection.begin_nested():
                    value = connection.execute(sql(
                        "SELECT recommendation->>'head_sha' FROM decisions "
                        "WHERE id = :d AND project_id = :p"),
                        {"d": decision_id, "p": project_id}).scalar()
            else:
                value = connection.execute(sql(
                    "SELECT recommendation->>'head_sha' FROM decisions "
                    "WHERE id = :d AND project_id = :p"),
                    {"d": decision_id, "p": project_id}).scalar()
        except Exception:  # noqa: BLE001 — unread: caller logs/emits pin-drop event
            return None
        value = str(value or "").strip()
        return value if re.fullmatch(r"[0-9a-f]{7,64}", value) else None

    @staticmethod
    def _forced_tip_card(connection: Any, project_id: str, decision_id: Optional[str]) -> bool:
        """Whether `decision_id` is a "Merge the tip?" card (raised for an unverifiable head,
        naming the card it replaces) that was approved with Force (decision.merge_forced). Force
        is whatever actor the approval was bound to may give; a force on any other card — a CI
        override on the original, say — never lets an unread head through."""
        if not decision_id:
            return False
        try:
            with connection.begin_nested():
                return bool(connection.execute(sql(
                    "SELECT 1 FROM decisions d WHERE d.id = :d AND d.project_id = :p "
                    "AND d.recommendation->>'merge_tip_card' = 'true' "
                    "AND COALESCE(d.recommendation->>'superseded_decision_id', '') <> '' "
                    "AND EXISTS (SELECT 1 FROM events e WHERE e.entity_id = d.id "
                    "  AND e.event_type = 'decision.merge_forced')"),
                    {"d": decision_id, "p": project_id}).first())
        except Exception:  # noqa: BLE001 — unread is not forced
            return False

    def _head_moved_past(self, pull_request_number: int, approved_head: Optional[str]) -> bool:
        """Whether the pull request's head is no longer the approved commit. Unreadable counts
        as moved: a recovery that merges the tip is only safe when it is the approved one."""
        snap = getattr(self.github, "pull_request_snapshot", None)
        if not approved_head or not callable(snap):
            return bool(approved_head)
        try:
            head = str((snap(int(pull_request_number)) or {}).get("head_sha") or "")
        except Exception:  # noqa: BLE001
            return True
        return not head.startswith(approved_head) and not approved_head.startswith(head or "-")

    def _require_approved_effect_decision(
        self,
        connection: Any,
        project_id: str,
        decision_id: str,
        action: str,
        **expected: str,
    ) -> None:
        """Fence a GitHub write to the exact approved project decision and target."""
        row = connection.execute(
            sql(
                """
                SELECT status, recommendation, approved_by
                FROM decisions
                WHERE id = :decision_id AND project_id = :project_id
                FOR UPDATE
                """
            ),
            {"decision_id": decision_id, "project_id": project_id},
        ).mappings().first()
        if not row or row["status"] != "approved":
            raise ValueError("An approved project decision is required before the GitHub effect.")
        recommendation = row["recommendation"] or {}
        if recommendation.get("action") != action:
            raise ValueError("The approved decision does not authorize this GitHub action.")
        for key, value in expected.items():
            if recommendation.get(key) != value:
                raise ValueError(f"The approved decision does not match {key}.")
        # CI: a CI change needs a person's approval, and a deploy needs CI cleared — checked
        # again here, at the effect, whatever path the decision reached `approved` by.
        from . import ci_gate

        try:
            ci_gate.refuse_effect(connection, project_id, dict(row))
        except ci_gate.CiGateRefused as refused:
            raise ValueError(refused.message) from refused
        if action == "review_deployment" and expected.get("environment", "").lower().startswith("prod"):
            rollback_plan = recommendation.get("rollback_plan")
            if not isinstance(rollback_plan, str) or not rollback_plan.strip():
                raise ValueError("Production deployment approval requires a rollback plan.")

    def _complete_task(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        actor: str,
        decision_id: str,
    ) -> None:
        if not task_id:
            return
        task_updated = connection.execute(
            sql(
                """
                UPDATE tasks
                SET status = 'completed',
                    updated_at = now()
                WHERE id = :task_id AND status <> 'completed'
                """
            ),
            {"task_id": task_id},
        )
        if task_updated.rowcount == 1:
            self.events.emit(
                connection,
                project_id,
                "task.completed",
                actor,
                "task",
                task_id,
                {"decision_id": decision_id},
            )

    def _ensure_deployment_review_decision(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        *,
        title: str,
        pull_request_url: str,
        branch_name: Optional[str],
        merged_sha: str,
        actor: str,
    ) -> str:
        existing_id = None
        if task_id:
            existing_id = connection.execute(
                sql(
                    """
                    SELECT id
                    FROM decisions
                    WHERE project_id = :project_id
                      AND task_id = :task_id
                      AND recommendation->>'action' = 'review_deployment'
                      AND recommendation->>'pull_request_url' = :pull_request_url
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ),
                {
                    "project_id": project_id,
                    "task_id": task_id,
                    "pull_request_url": pull_request_url,
                },
            ).scalar_one_or_none()
        if existing_id:
            return str(existing_id)

        environment = self.settings.sandbox_deploy_environment
        decision_id = self.decisions.create_blocking(
            connection,
            project_id,
            task_id,
            f"Approve sandbox deployment to {environment}: {title}",
            {
                "action": "review_deployment",
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
                "title": title,
                "merged_sha": merged_sha,
                "environment": environment,
            },
            {},
            "deploy_decision_required",
        )
        self.events.emit(
            connection,
            project_id,
            "software_factory.deployment_review_requested",
            actor,
            "decision",
            decision_id,
            {
                "pull_request_url": pull_request_url,
                "environment": environment,
                "merged_sha": merged_sha,
            },
        )
        return decision_id

    def _mark_deployment_completed(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        decision_id: str,
        actor: str,
    ) -> None:
        self._mark_decision_executed(connection, project_id, decision_id, actor)
        self._complete_task(connection, project_id, task_id, actor, decision_id)

    def _resolve_deployment_healthcheck_url(self) -> Optional[str]:
        configured = self.settings.sandbox_deploy_healthcheck_url
        if not configured:
            return None
        candidate = configured.strip()
        return candidate or None

    def _verify_deployment_health(self, healthcheck_url: str) -> dict:
        try:
            response = httpx.get(
                healthcheck_url,
                follow_redirects=True,
                timeout=self.settings.sandbox_deploy_healthcheck_timeout_seconds,
            )
        except Exception as error:
            return {
                "status": "failed",
                "healthcheck_url": healthcheck_url,
                "summary": f"Deployment health check failed: {error}",
                "http_status": None,
            }

        excerpt = response.text[:200].strip() if response.text else ""
        if 200 <= response.status_code < 400:
            return {
                "status": "passed",
                "healthcheck_url": healthcheck_url,
                "summary": f"Deployment health check passed with HTTP {response.status_code}.",
                "http_status": response.status_code,
                "response_excerpt": excerpt,
            }
        return {
            "status": "failed",
            "healthcheck_url": healthcheck_url,
            "summary": (
                f"Deployment health check returned HTTP {response.status_code}."
            ),
            "http_status": response.status_code,
            "response_excerpt": excerpt,
        }

    def _create_deployment_health_gate(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        *,
        title: str,
        environment: str,
        pull_request_url: str,
        branch_name: Optional[str],
        merged_sha: str,
        receipt_id: str,
        deployment_id: int,
        deployment_status_url: str,
        verification: dict,
        created_by_job_id: Optional[str] = None,
    ) -> tuple[str, str]:
        artifact_id = create_artifact(
            connection,
            self.settings,
            project_id,
            task_id,
            "deployment_health_check",
            f"Deployment health check for {title}",
            {
                "title": title,
                "environment": environment,
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
                "merged_sha": merged_sha,
                "receipt_id": receipt_id,
                "deployment_id": deployment_id,
                "deployment_status_url": deployment_status_url,
                "verification": verification,
            },
            created_by_job_id=created_by_job_id,
        )
        decision_id = self.decisions.create_blocking(
            connection,
            project_id,
            task_id,
            f"Review failed sandbox deployment health check: {title}",
            {
                "action": "review_deployment_health",
                "artifact_id": artifact_id,
                "receipt_id": receipt_id,
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
                "merged_sha": merged_sha,
                "environment": environment,
                "healthcheck_url": verification.get("healthcheck_url"),
                "deployment_status_url": deployment_status_url,
            },
            {},
            "deployment_health_verification_failed",
        )
        self.events.emit(
            connection,
            project_id,
            "software_factory.deployment_health_blocked",
            "release_manager",
            "decision",
            decision_id,
            {
                "receipt_id": receipt_id,
                "artifact_id": artifact_id,
                "environment": environment,
                "healthcheck_url": verification.get("healthcheck_url"),
                "summary": verification.get("summary"),
            },
        )
        return artifact_id, decision_id

    def _record_deployment_rollout(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        *,
        decision_id: str,
        deployment_receipt_id: str,
        deployment_artifact_id: str,
        title: str,
        environment: str,
        pull_request_url: str,
        branch_name: Optional[str],
        merged_sha: str,
        deployment_id: int,
        deployment_status_url: str,
        deployment_state: str,
        verification: dict,
        health_artifact_id: Optional[str],
        rollback_decision_id: Optional[str],
        created_by_job_id: Optional[str] = None,
    ) -> dict:
        health_status = str(verification.get("status") or "unknown")
        health_stage_status = "skipped" if health_status == "skipped_unconfigured" else health_status
        rollout_status = "completed" if health_status in {"passed", "skipped_unconfigured"} else "blocked"
        current_stage = "release_readiness" if rollout_status == "completed" else "post_deploy_health"
        stages = [
            {
                "key": "github_deployment",
                "label": "GitHub deployment record",
                "status": "passed" if deployment_state == "success" else "failed",
                "evidence_refs": [
                    f"receipt:{deployment_receipt_id}",
                    f"artifact:{deployment_artifact_id}",
                ],
                "provider_ref": deployment_status_url,
            },
            {
                "key": "post_deploy_health",
                "label": "Post-deploy health verification",
                "status": health_stage_status,
                "required": bool(verification.get("healthcheck_url")),
                "summary": verification.get("summary"),
                "evidence_refs": (
                    [f"artifact:{health_artifact_id}"] if health_artifact_id else []
                ),
            },
            {
                "key": "release_readiness",
                "label": "Release readiness decision",
                "status": "passed" if rollout_status == "completed" else "blocked",
                "evidence_refs": [
                    f"artifact:{deployment_artifact_id}",
                    *(
                        [f"decision:{rollback_decision_id}"]
                        if rollback_decision_id
                        else []
                    ),
                ],
            },
        ]
        rollout_id = make_id("rollout")
        rollout_content = {
            "rollout_id": rollout_id,
            "title": title,
            "environment": environment,
            "pull_request_url": pull_request_url,
            "branch_name": branch_name,
            "merged_sha": merged_sha,
            "deployment_id": deployment_id,
            "deployment_status_url": deployment_status_url,
            "status": rollout_status,
            "current_stage": current_stage,
            "health_verification_status": health_status,
            "rollback_decision_id": rollback_decision_id,
            "stages": stages,
        }
        rollout_artifact_id = create_artifact(
            connection,
            self.settings,
            project_id,
            task_id,
            "deployment_rollout",
            f"Deployment rollout for {title}",
            rollout_content,
            created_by_job_id=created_by_job_id,
        )
        connection.execute(
            sql(
                """
                INSERT INTO deployment_rollouts (
                    id, project_id, task_id, decision_id, deployment_receipt_id,
                    deployment_artifact_id, rollout_artifact_id, title, environment,
                    merged_sha, pull_request_url, branch_name, status, current_stage,
                    health_verification_status, rollback_decision_id, stages,
                    created_by_job_id
                )
                VALUES (
                    :id, :project_id, :task_id, :decision_id, :deployment_receipt_id,
                    :deployment_artifact_id, :rollout_artifact_id, :title, :environment,
                    :merged_sha, :pull_request_url, :branch_name, :status, :current_stage,
                    :health_verification_status, :rollback_decision_id,
                    CAST(:stages AS JSONB), :created_by_job_id
                )
                """
            ),
            {
                "id": rollout_id,
                "project_id": project_id,
                "task_id": task_id,
                "decision_id": decision_id,
                "deployment_receipt_id": deployment_receipt_id,
                "deployment_artifact_id": deployment_artifact_id,
                "rollout_artifact_id": rollout_artifact_id,
                "title": title,
                "environment": environment,
                "merged_sha": merged_sha,
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
                "status": rollout_status,
                "current_stage": current_stage,
                "health_verification_status": health_status,
                "rollback_decision_id": rollback_decision_id,
                "stages": json.dumps(stages),
                "created_by_job_id": created_by_job_id,
            },
        )
        self.events.emit(
            connection,
            project_id,
            "software_factory.deployment_rollout_recorded",
            "release_manager",
            "deployment_rollout",
            rollout_id,
            {
                "artifact_id": rollout_artifact_id,
                "deployment_artifact_id": deployment_artifact_id,
                "deployment_receipt_id": deployment_receipt_id,
                "status": rollout_status,
                "current_stage": current_stage,
                "rollback_decision_id": rollback_decision_id,
            },
        )
        return {
            "rollout_id": rollout_id,
            "rollout_artifact_id": rollout_artifact_id,
            "rollout_status": rollout_status,
            "rollout_stage": current_stage,
        }

    def list_deployment_rollouts(
        self, connection: Any, project_id: str, limit: int
    ) -> list[dict]:
        rows = connection.execute(
            sql(
                """
                SELECT id, project_id, task_id, decision_id, deployment_receipt_id,
                       deployment_artifact_id, rollout_artifact_id, title,
                       environment, merged_sha, pull_request_url, branch_name,
                       status, current_stage, health_verification_status,
                       rollback_decision_id, stages, created_by_job_id,
                       deployment_run_id, promotion_id, rollback_reason,
                       health_observations, started_at, finished_at,
                       created_at, updated_at
                FROM deployment_rollouts
                WHERE project_id = :project_id
                ORDER BY created_at DESC
                LIMIT :limit
                """
            ),
            {"project_id": project_id, "limit": limit},
        ).mappings().all()
        return [dict(row) for row in rows]

    def _build_review_packet_model(
        self, connection: Any, project_id: str, *, engine_name: Optional[str] = None
    ) -> Any:
        if self.openai is not None:
            return self.openai
        try:
            if str(engine_name or "").strip().lower() == "scripted":
                # BOSSAPP-1484: route scripted-engine builds through the scripted engine so
                # scripted runs record zero real provider calls and never hit OPENAI_API_KEY.
                return model_routing.adapter_for(
                    model_routing.ModelChoice("scripted", "run engine is scripted"),
                    connection, self.settings, project_id,
                )
            # OPTIONAL: an engine that is not usable here hands the call to another configured
            # one (model_routing.optional_call_adapter), never a raw error onto the PR.
            return model_routing.optional_call_adapter(connection, self.settings, project_id)
        except Exception as error:  # noqa: BLE001 — packet is optional
            return error

    def _run_review_packet_model(
        self,
        model_or_error: Any,
        *,
        receipt_id: str,
        title: str,
        summary: str,
        files: list[FileChange],
        module_spec: Any,
        model_id: Optional[str],
        skipped_events: Optional[list[tuple[str, str, str, dict]]] = None,
    ) -> str:
        """Build review-packet markdown outside any DB transaction. Model failure never sinks the PR."""
        prompt = review_packet_prompt(title=title, summary=summary, files=files)
        system = self._merge_system_prompts(
            self._module_prompt(module_spec, "system"),
            self._module_prompt(module_spec, "review_packet"),
            (
                "Return concise markdown with these sections: implementation summary, "
                "tests added or still needed, risk hotspots, rollback plan, confidence, "
                "and recommendation. Do not invent UI/UX scores."
            ),
        )
        try:
            if isinstance(model_or_error, Exception):
                raise model_or_error
            _ref, text, _usage = model_or_error.create_text_response(
                prompt, system, model_id
            )
            if str(text or "").strip():
                return str(text)
        except Exception as error:  # noqa: BLE001 — packet is optional
            if skipped_events is not None:
                skipped_events.append((
                    "software_factory.review_packet_skipped",
                    "receipt",
                    receipt_id,
                    {"message": str(error)[:400], "reason": "review_packet_optional"},
                ))
            return fallback_review_packet(
                title=title, summary=summary, files=files, error=str(error)
            )
        return fallback_review_packet(
            title=title, summary=summary, files=files, error="empty review packet"
        )

    def _review_packet_markdown(
        self,
        connection: Any,
        *,
        project_id: str,
        receipt_id: str,
        title: str,
        summary: str,
        files: list[FileChange],
        module_spec: Any,
        model_id: Optional[str],
        engine_name: Optional[str] = None,
    ) -> str:
        """Build review-packet markdown. Model failure never sinks the PR."""
        skipped: list[tuple[str, str, str, dict]] = []
        model_or_error = self._build_review_packet_model(
            connection, project_id, engine_name=engine_name
        )
        text = self._run_review_packet_model(
            model_or_error,
            receipt_id=receipt_id,
            title=title,
            summary=summary,
            files=files,
            module_spec=module_spec,
            model_id=model_id,
            skipped_events=skipped,
        )
        for etype, entity_type, entity_id, data in skipped:
            self.events.emit(connection, project_id, etype, "coding_worker", entity_type, entity_id, data)
        return text

    _DEAD_RUN_STATUSES = frozenset({"failed", "cancelled", "canceled"})
    _DEAD_JOB_STATUSES = frozenset({"deadlettered", "dead", "failed", "cancelled", "canceled"})

    def _proposal_subject_is_dead(
        self,
        connection: Any,
        project_id: str,
        run_id: Optional[str],
        job_id: Optional[str],
    ) -> bool:
        """True when the fix run or the job driving it is already dead.

        A missing reservation on a live run still opens a decision. On a failed,
        cancelled, or deadlettered subject that decision can never be resolved.
        A lookup that cannot be read is not dead — a live block must still open.
        """
        def status_of(statement: str, params: dict) -> Optional[str]:
            try:
                row = connection.execute(sql(statement), params).mappings().first()
            except Exception:  # noqa: BLE001 — an unreadable row is not proof the run is dead
                return None
            if not isinstance(row, dict) and not hasattr(row, "get"):
                return None
            try:
                got = row.get("status")
            except Exception:  # noqa: BLE001
                return None
            return got if isinstance(got, str) else None

        if run_id:
            run_status = status_of(
                "SELECT status FROM code_task_runs WHERE id = :id AND project_id = :p",
                {"id": run_id, "p": project_id},
            )
            if run_status in self._DEAD_RUN_STATUSES:
                return True
        if job_id:
            job_status = status_of(
                "SELECT status FROM jobs WHERE id = :id AND project_id = :p",
                {"id": job_id, "p": project_id},
            )
            if job_status in self._DEAD_JOB_STATUSES:
                return True
        return False

    def _open_pull_request(
        self,
        branch_name: str,
        title: str,
        pr_body: str,
        *,
        checks_failing: bool = False,
        base_kwargs: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Single door for factory PR creation; refuses any body lacking trailing Test evidence."""
        from . import test_evidence as _test_evidence

        _test_evidence.require_test_evidence_section(pr_body)
        _base = dict(base_kwargs or {})
        if checks_failing and getattr(self.github, "supports_draft_pull_requests", False):
            # A DRAFT where the host has drafts: GitHub itself then refuses a merge until
            # it is marked ready, which BOSS does only for a person's approved merge.
            return self.github.create_pull_request(
                branch_name, title, pr_body, draft=True, **_base
            )
        return self.github.create_pull_request(branch_name, title, pr_body, **_base)

    def _publish_test_evidence_check_run(
        self,
        connection: Any,
        *,
        scope: dict[str, str],
        project_id: str,
        dedupe_key: str,
        title: str,
        head_sha: str,
        test_report_content: dict[str, Any],
        test_report_artifact_id: str,
        created_by_job_id: Optional[str],
        db_engine: Any = None,
    ) -> tuple[Optional[int], Optional[str]]:
        """Publish full per-case test evidence as a GitHub Check Run on ``head_sha`` (BOSSAPP-1011).

        Local hosts are console-download-only and skip this completely. On GitHub, publishes
        the full output as a native Check Run (no repo pollution, no extra commits) under a
        durable receipt; failures are recorded visibly on the event log without dropping the PR.
        """
        if getattr(self.github, "kind", "") == "local":
            return None, None
        create_fn = getattr(self.github, "create_check_run", None)
        if not callable(create_fn) or not str(head_sha or "").strip():
            return None, None
        from . import test_evidence as _test_evidence

        te = test_report_content.get("test_evidence") if isinstance(
            test_report_content.get("test_evidence"), dict
        ) else {}
        out = _test_evidence.render_check_run_output(test_report_content, title=title)
        conclusion = _test_evidence.check_run_conclusion(
            str(te.get("status") or test_report_content.get("status") or "neutral")
        )
        cr_dedupe = f"{dedupe_key}:test-evidence-check-run:{head_sha}"
        with _phase_tx(connection, db_engine, self.settings) as c:
            receipt, created = self.receipts.create_or_reuse(
                c,
                scope["org_id"],
                scope["workspace_id"],
                project_id,
                cr_dedupe,
                "github.check_run.create",
                {"repository": self.github.repository_full_name, "head_sha": head_sha},
                {"name": "BOSS Test Evidence", "head_sha": head_sha, "conclusion": conclusion,
                 "artifact_id": test_report_artifact_id},
                created_by_job_id=created_by_job_id,
            )
        if not created and receipt["status"] == "succeeded":
            prior = receipt.get("result") or {}
            return prior.get("check_run_id"), prior.get("check_run_url")
        try:
            cr = create_fn(
                name="BOSS Test Evidence",
                head_sha=head_sha,
                title=out["title"],
                summary=out["summary"],
                text=out["text"],
                conclusion=conclusion,
                status="completed",
                external_id=test_report_artifact_id,
            )
            cr_id = int(getattr(cr, "id", 0) or 0) or None
            cr_url = str(getattr(cr, "html_url", "") or "").strip() or None
            with _phase_tx(connection, db_engine, self.settings) as c:
                self.receipts.mark_succeeded(
                    c,
                    receipt["id"],
                    cr_url or f"check-run:{cr_id}",
                    {"check_run_id": cr_id, "check_run_url": cr_url, "head_sha": head_sha,
                     "conclusion": conclusion, "artifact_id": test_report_artifact_id},
                )
                self.events.emit(
                    c,
                    project_id,
                    "software_factory.test_evidence_check_run_published",
                    "coding_worker",
                    "receipt",
                    receipt["id"],
                    {"check_run_id": cr_id, "check_run_url": cr_url, "head_sha": head_sha,
                     "artifact_id": test_report_artifact_id, "conclusion": conclusion},
                )
            return cr_id, cr_url
        except Exception as error:  # noqa: BLE001 — visible failure, never drops the PR
            with _phase_tx(connection, db_engine, self.settings) as c:
                self.receipts.mark_failed(
                    c, receipt["id"], {"message": str(error)[:400], "head_sha": head_sha}
                )
                self.events.emit(
                    c,
                    project_id,
                    "software_factory.test_evidence_check_run_failed",
                    "coding_worker",
                    "receipt",
                    receipt["id"],
                    {"head_sha": head_sha, "artifact_id": test_report_artifact_id,
                     "error": f"{type(error).__name__}: {error}"[:300]},
                )
            return None, None

    @_host_writes_on_caller
    def propose_pull_request(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        reservation_id: Optional[str],
        dedupe_key: str,
        title: str,
        branch_name: str,
        summary: str,
        files: list[FileChange],
        created_by_job_id: Optional[str] = None,
        agent_module_id: Optional[str] = None,
        actual_usd_micros: Optional[int] = None,
        evidence: Optional[dict] = None,
        quality_gate_id: Optional[str] = None,
        run_id: Optional[str] = None,
        checks_failing: Optional[dict] = None,
        pr_base: Optional[str] = None,
        monitoring_removals: Optional[list[str]] = None,
            settle_run_id: Optional[str] = None,
        rescue_of_run: Optional[str] = None,
        deleted_paths: Optional[list[str]] = None,
        parent_branch: Optional[str] = None,
        require_test_evidence: Optional[bool] = None,
        verified_changes_digest: Optional[str] = None,
        verified_tree_sha: Optional[str] = None,
        gate_integrity_invalidated: bool = False,
        gate_integrity_reason: Optional[str] = None,
        *,
        db_engine: Any = None,
        merge_question: bool = True,
    ) -> dict:
        """Open the change's pull request and its merge decision.

        ``merge_question=False``: open the pull request and raise NO merge card — the build's
        workflow has already decided against merging it (a remediation its checker still
        rejects; governed_code_task_service._workflow_rejects_it). A card raised then and
        withdrawn six seconds later was a merge question nobody could answer (video 2, run 5).

        ``deleted_paths``: files the build deleted. They are deleted on the branch in the same
        commit, and the branch is READ BACK after the commit (branch_mismatches): a branch that
        does not hold what the gates and the acceptance judged opens no pull request.

        THE BUILD'S MONEY SETTLES HERE, ONCE. For a build (`run_id`, or `settle_run_id` for a
        caller that does not pass `run_id`), the reservation is settled with the build's
        unsettled money from its llm_calls under ``code_task:<run>`` (build_budget) — never
        the caller's `actual_usd_micros`, a list-price sum that counted subscription calls as
        money. Without a build it settles `actual_usd_micros` as before.

        ``monitoring_removals``: the monitoring entries (monitoring_guard.entries names) a
        change about monitoring removes ON PURPOSE. Any other removal is undone.

        ``pr_base``: the branch the PR is opened against, when not the default branch — a
        release fix's base at the serving commit (release_scope), so its PR shows only its diff.

        ``checks_failing`` (services/checks_failing.py): the build's checks still fail after
        its repair rounds. The pull request is then a draft where the host has drafts, carries
        the `checks failing` label, and its merge card says what is failing (security first)
        and merges only on a person's stated reason (decisions.transition).

        ``rescue_of_run``: a [partial] PR for a build that already failed or stopped
        (governed_code_task_service._rescue_pr). Its money was spent and is settled ONCE by the
        build's own exit (build_budget.settle_or_release), so the rescue needs no active
        reservation and never settles or releases one: the waiver is recorded as
        `software_factory.rescue_pr_without_reservation`, never a blocking card."""
        # ── Short Tx 1: bind, reserve/policy/route checks, receipt create_or_reuse ──────────────
        with _phase_tx(connection, db_engine, self.settings) as c:
            plane = self.bind_project_github(
                c,
                project_id,
                owner=getattr(self.github, "owner", None),
                repo=getattr(self.github, "repo", None),
            )
            plane_fields = {
                "github_plane": plane.get("github_plane") or self.github_plane,
                "github_binding_id": plane.get("github_binding_id") or self.github_binding_id,
                "github_connection_id": (
                    plane.get("github_connection_id") or self.github_connection_id
                ),
            }

            reservation = (self.budget.assert_active_reservation(c, project_id, reservation_id)
                           if reservation_id else None)
            if rescue_of_run and not self._is_rescue_of(c, project_id, rescue_of_run,
                                                        reservation_id):
                self.events.emit(
                    c, project_id, "software_factory.rescue_pr_refused", "coding_worker",
                    "code_task_run", rescue_of_run,
                    {"reservation_id": reservation_id,
                     "why": "the rescue names no build of this project holding this reservation"})
                rescue_of_run = None
            if rescue_of_run:
                self.events.emit(
                    c, project_id, "software_factory.rescue_pr_without_reservation",
                    "coding_worker", "code_task_run", rescue_of_run,
                    {"reservation_id": reservation_id, "reservation_active": bool(reservation),
                     "why": "a partial PR for a stopped build; its exit settles the money"})
                reservation_id = None
            elif not reservation:
                if self._proposal_subject_is_dead(
                    c, project_id, run_id or settle_run_id, created_by_job_id
                ):
                    return {"status": "blocked", "reason": "run_dead", **plane_fields}
                decision_id = self.decisions.create_blocking(
                    c,
                    project_id,
                    task_id,
                    "Missing active reservation for PR proposal",
                    {"action": "create_budget_reservation"},
                    {},
                    "missing_reservation",
                )
                return {"status": "blocked", "decision_id": decision_id, **plane_fields}

            boundary_block = self._block_github_effect_for_data_boundary(
                c,
                project_id,
                task_id,
                "github.pull_request.create",
                "coding_worker",
            )
            if boundary_block:
                self._release_hold(
                    c,
                    project_id,
                    reservation_id,
                    "Released reservation because data-boundary policy blocked the GitHub PR effect.",
                )
                return {**boundary_block, **plane_fields}

            module_spec = self._resolve_agent_module(
                c,
                project_id,
                requested_module_id=agent_module_id,
                job_kind="software_factory.propose_pr",
            )
            route = self._route_model_execution(
                c,
                project_id,
                task_id=task_id,
                task_kind="review",
                preferred_capabilities=self._module_preferred_capabilities(
                    module_spec, ["review", "coding", "summarization"]
                ),
                # The PR is the deliverable; the review packet is the only model call here and
                # it is optional. No eligible source never blocks the PR (BOSSAPP-1460 left
                # every scripted / CLI-only / local-first build with "PR not created: blocked").
                optional=True,
            )
            if route.get("unavailable"):
                self.events.emit(
                    c, project_id, "software_factory.review_packet_unrouted", "coding_worker",
                    "project", project_id,
                    {"denial_reason": route.get("denial_reason"),
                     "routing_log_id": route.get("route_decision_log_id"),
                     "why": "no eligible model source; the PR opens with the fallback packet"})

            scope = self._scope(c, project_id)
            pr_receipt, created = self.receipts.create_or_reuse(
                c,
                scope["org_id"],
                scope["workspace_id"],
                project_id,
                dedupe_key,
                "github.pull_request.create",
                {"repository": self.github.repository_full_name},
                {
                    "title": title,
                    "branch_name": branch_name,
                    "summary": summary,
                    "files": [file.model_dump() for file in files],
                },
                created_by_job_id=created_by_job_id,
            )
            if not created and pr_receipt["status"] == "succeeded":
                self._release_hold(
                    c,
                    project_id,
                    reservation_id,
                    "Released reservation because the PR effect was already satisfied by a prior receipt.",
                )
                result = pr_receipt["result"] or {}
                return {
                    "status": "reused",
                    "artifact_id": result.get("artifact_id"),
                    "diff_artifact_id": result.get("diff_artifact_id"),
                    "test_report_artifact_id": result.get("test_report_artifact_id"),
                    "security_review_artifact_id": result.get("security_review_artifact_id"),
                    "release_go_no_go_artifact_id": result.get(
                        "release_go_no_go_artifact_id"
                    ),
                    "receipt_id": pr_receipt["id"],
                    "decision_id": result.get("decision_id"),
                    "pull_request_url": result.get("pull_request_url"),
                    "pull_request_number": result.get("pull_request_number"),
                    "branch_name": result.get("branch_name"),
                    "validation_status": result.get("validation_status"),
                    "validation_summary": result.get("validation_summary"),
                    **plane_fields,
                }
            run_engine = None
            if isinstance(evidence, dict):
                run_engine = evidence.get("engine") or evidence.get("build_engine")
            review_model = self._build_review_packet_model(
                c, project_id, engine_name=str(run_engine) if run_engine else None
            )
            if (route.get("unavailable") and getattr(self, "openai", None) is None
                    and str(run_engine or "").strip().lower() != "scripted"):
                # No route means no governed model call: the fallback packet, never an
                # unrouted provider call.
                review_model = RuntimeError(
                    "no eligible model source for the review packet "
                    f"({route.get('denial_reason') or 'no_eligible_source'})")

        # ── No Tx: external model call, git-host PR creation, CI wait, sandbox validation ───────
        pre_events: list[tuple[str, str, str, dict]] = []
        from . import pr_follow_up

        same = pr_follow_up.same_as_merged(
            self.github, branch_name, [(file.path, file.content) for file in files], base=pr_base)
        if same:
            number = int(same["number"])
            url = same.get("url") or None
            message = (f"Pull request #{number} is already merged and this retry "
                       "changes nothing.")
            kept = {
                "status": "reused",
                "receipt_id": pr_receipt["id"],
                "pull_request_url": url,
                "pull_request_number": number,
                "branch_name": branch_name,
                "message": message,
            }
            with _phase_tx(connection, db_engine, self.settings) as c:
                self.receipts.mark_succeeded(c, pr_receipt["id"], url, kept)
                self.budget.release(c, project_id, reservation_id, message)
            return {**kept, **plane_fields}

        review_text = self._run_review_packet_model(
            review_model,
            receipt_id=pr_receipt["id"],
            title=title,
            summary=summary,
            files=files,
            module_spec=module_spec,
            model_id=route.get("model_id"),
            skipped_events=pre_events,
        )
        review_provider_ref = None

        follow_up: Optional[dict] = None
        try:
            if parent_branch and parent_branch != branch_name:
                self.github.ensure_branch(branch_name, parent_branch)
                opened_fn = getattr(self.github, "open_pull_request_for", None)
                if callable(opened_fn) and opened_fn(parent_branch):
                    # Stacked PR while parent PR is still open: GitHub retargets when parent merges.
                    pr_base = parent_branch
            else:
                self.github.ensure_branch(branch_name)
            follow_up = pr_follow_up.prepare_branch(
                self.github, branch_name, base=pr_base, paths=[f.path for f in files],
                parent_branch=parent_branch)
            if follow_up:
                reason = pr_follow_up.follow_up_reason(title, follow_up["after"],
                                                       follow_up.get("paths") or [])
                follow_up["reason"] = reason
                title = pr_follow_up.follow_up_title(title, follow_up["after"])
                summary = f"{reason}\n\n{summary}"
                pre_events.append((
                    "software_factory.follow_up_after_merge",
                    "receipt",
                    pr_receipt["id"],
                    {k: follow_up.get(k) for k in ("after", "restacked", "paths", "why")}
                    | {"branch": branch_name, "title": title},
                ))
            from . import monitoring_guard

            _read = getattr(self.github, "read_text_file", None)
            monitoring_kept: list[dict] = []
            if callable(_read):
                files, monitoring_kept = monitoring_guard.guard_files(
                    files, lambda p: _read(branch_name, p), allowed=monitoring_removals)
            if monitoring_kept:
                summary = summary + "\n\n" + monitoring_guard.pr_section(monitoring_kept)
                pre_events.append((
                    "software_factory.monitoring_kept",
                    "receipt",
                    pr_receipt["id"],
                    {"kept": monitoring_kept, "branch": branch_name},
                ))
            # Guarded here too, so "the branch holds what was judged" compares the guarded text.
            _changes = [(p, _guarded(branch_name, p, c_txt))
                        for p, c_txt in with_deletions(files, deleted_paths)]
            # GATE INTEGRITY (BOSSAPP-1029): the shippable artifact is the exact committed tree
            # that the last gate run verified. Any edit after the last test run invalidates the
            # prior pass and refuses landing until re-verified.
            from . import gate_integrity as _gate_integrity
            from . import test_evidence as _test_evidence

            _landing_integrity = _gate_integrity.verify_landing_integrity(
                expected_changes_digest=verified_changes_digest,
                landing_changes=_changes,
                gate_passed=not bool(checks_failing),
                invalidated=bool(gate_integrity_invalidated),
                invalidation_reason=gate_integrity_reason,
                verified_tree_sha=verified_tree_sha,
            )
            _host_kind = "local" if getattr(self.github, "kind", "") == "local" else "github"
            _fallback_te_section: Optional[str] = None
            if not _test_evidence.has_test_evidence_section(summary):
                if isinstance(evidence, dict) and evidence:
                    _fallback_te_section = _test_evidence.render_pr_section(
                        _test_evidence.build_evidence_record(
                            evidence=evidence,
                            host_kind=_host_kind,
                        )
                    )
                elif require_test_evidence is not True:
                    _fallback_te_section = _test_evidence.render_pr_section(
                        _test_evidence.build_evidence_record(
                            evidence={},
                            host_kind=_host_kind,
                            extra_not_run=(
                                ["No automated test suite was recorded for this proposal"],
                            ),
                        )
                    )
            pr_body = _test_evidence.assemble_pr_body(
                summary,
                review_text=review_text,
                fallback_section=_fallback_te_section,
            )
            # ENFORCING CHECK (BOSSAPP-1011): a factory PR missing the trailing Test evidence
            # section is refused BEFORE any branch commit or PR creation.
            _test_evidence.require_test_evidence_section(pr_body)

            commit_shas = commit_change(
                self.github, branch_name, _changes,
                f"BOSS: {title}"[:200],
                per_file=lambda path: f"BOSS proposal update: {path}")
            _differs = branch_mismatches(self.github, branch_name, _changes)
            if _differs:
                raise IntegrationConfigurationError(
                    "The change branch does not hold what BOSS checked: "
                    + "; ".join(f"{d['path']} ({d['why']})" for d in _differs[:5])
                    + ". BOSS did not open the pull request.")
            # The build's resolved base (build_base_branch) reaches every host that takes one;
            # a host whose create_pull_request has no `base` (Bitbucket, MCP) keeps its own.
            _base = ({"base": pr_base}
                     if pr_base and _accepts_kwarg(self.github.create_pull_request, "base")
                     else {})
            pr = self._open_pull_request(
                branch_name, title, pr_body,
                checks_failing=bool(checks_failing), base_kwargs=_base,
            )
        except (_test_evidence.MissingTestEvidenceError, _gate_integrity.GateIntegrityError) as error:
            with _phase_tx(connection, db_engine, self.settings) as c:
                for etype, entity_type, entity_id, data in pre_events:
                    self.events.emit(c, project_id, etype, "coding_worker", entity_type, entity_id, data)
                self.receipts.mark_failed(
                    c, pr_receipt["id"], {"message": str(error), "code": error.code}
                )
                self._release_hold(
                    c,
                    project_id,
                    reservation_id,
                    f"Released reservation because PR proposal was refused: {error.code}.",
                )
                event_name = (
                    "software_factory.pull_request_refused_missing_test_evidence"
                    if isinstance(error, _test_evidence.MissingTestEvidenceError)
                    else "software_factory.gate_integrity_refused"
                )
                self.events.emit(
                    c,
                    project_id,
                    event_name,
                    "coding_worker",
                    "receipt",
                    pr_receipt["id"],
                    {"message": str(error), "code": error.code, "branch": branch_name},
                )
            return {
                "status": "refused",
                "error": error.code,
                "receipt_id": pr_receipt["id"],
                "message": str(error),
                **plane_fields,
            }
        except IntegrationConfigurationError as error:
            with _phase_tx(connection, db_engine, self.settings) as c:
                for etype, entity_type, entity_id, data in pre_events:
                    self.events.emit(c, project_id, etype, "coding_worker", entity_type, entity_id, data)
                self.receipts.mark_failed(
                    c, pr_receipt["id"], {"message": str(error)}
                )
                self._release_hold(
                    c,
                    project_id,
                    reservation_id,
                    "Released reservation because GitHub credentials are not configured.",
                )
                decision_id = self.decisions.create_blocking(
                    c,
                    project_id,
                    task_id,
                    "GitHub integration is not configured",
                    {**_failed_effect_cause("github.pull_request.create",
                                            repository=_repo_name(self.github)),
                     "action": "provide_github_token"},
                    {},
                    "missing_github_credentials",
                )
            return {
                "status": "blocked",
                "decision_id": decision_id,
                "message": str(error),
                **plane_fields,
            }
        except Exception as error:
            with _phase_tx(connection, db_engine, self.settings) as c:
                for etype, entity_type, entity_id, data in pre_events:
                    self.events.emit(c, project_id, etype, "coding_worker", entity_type, entity_id, data)
                self.receipts.mark_failed(
                    c, pr_receipt["id"], {"message": str(error)}
                )
                self._release_hold(
                    c,
                    project_id,
                    reservation_id,
                    "Released reservation because sandbox PR creation failed.",
                )
                self.events.emit(
                    c,
                    project_id,
                    "software_factory.pull_request_failed",
                    "coding_worker",
                    "receipt",
                    pr_receipt["id"],
                    {"message": str(error)},
                )
            return {
                "status": "failed",
                "receipt_id": pr_receipt["id"],
                "message": str(error),
                **plane_fields,
            }

        branch_head_sha = commit_shas[-1] if commit_shas else self.github.ensure_branch(
            branch_name
        )
        from . import checks_failing as _checks_failing
        from . import ci_gate

        ci_changed = ci_gate.ci_changed_evidence(
            {**{f.path: f.content for f in files}, **{str(p): None for p in deleted_paths or []}})
        if ci_changed:
            ci_changed["head_sha"] = branch_head_sha
            ci_findings, ci_posted = self._flag_ci_changed_external(pr.number, ci_changed)
            pre_events.append((
                "software_factory.ci_changed",
                "receipt",
                pr_receipt["id"],
                {"pull_request_url": pr.url, "files": ci_changed["ci_changed_files"],
                 "findings": len(ci_findings), **ci_posted},
            ))
        if checks_failing:
            cf_posted = self._flag_checks_failing_external(pr.number)
            pre_events.append((
                "software_factory.checks_failing_flagged",
                "receipt",
                pr_receipt["id"],
                {"pull_request_url": pr.url,
                 "failing_gates": _checks_failing.gate_names(checks_failing),
                 "security": bool(checks_failing.get("security")), **cf_posted},
            ))
        try:
            validation = self.pipeline.wait_for_verdict(
                branch_head_sha,
                timeout_seconds=self.settings.sandbox_ci_timeout_seconds,
                poll_interval_seconds=self.settings.sandbox_ci_poll_interval_seconds,
            ).to_pull_request_validation()
        except Exception as error:
            validation = PullRequestValidationResult(
                status="unavailable",
                summary=_github_words(error, doing="Couldn't read the pull request's checks"),
                head_sha=branch_head_sha,
                completed=False,
                checks=[],
            )
            pre_events.append((
                "software_factory.validation_unavailable",
                "receipt",
                pr_receipt["id"],
                {
                    "pull_request_url": pr.url,
                    "message": str(error),
                },
            ))

        local_validation: Optional[dict] = None
        local_validation_receipt_id: Optional[str] = None
        local_validation_receipt_status: Optional[str] = None
        pending_sandbox_payload: Optional[dict] = None
        if self.sandbox_validation.enabled:
            validation_dedupe_key = f"{dedupe_key}:sandbox-validation"
            commands = self.sandbox_validation.configured_commands()
            with _phase_tx(connection, db_engine, self.settings) as c:
                sb_receipt, sb_created = self.receipts.create_or_reuse(
                    c,
                    scope["org_id"],
                    scope["workspace_id"],
                    project_id,
                    validation_dedupe_key,
                    "sandbox.validation.run",
                    {
                        "repository": self.github.repository_full_name,
                        "branch_name": branch_name,
                        "repo_path": str(self.settings.sandbox_validation_repo_path or ""),
                    },
                    {"branch_name": branch_name, "commands": commands},
                    created_by_job_id=created_by_job_id,
                )
            local_validation_receipt_id = sb_receipt["id"]
            if not sb_created and sb_receipt["status"] == "succeeded":
                sb_result = sb_receipt["result"] or {}
                local_validation = sb_result.get("validation")
                local_validation_receipt_status = sb_receipt["status"]
            else:
                try:
                    sb_run = self.sandbox_validation.run(branch_name)
                    pending_sandbox_payload = self.sandbox_validation.to_payload(sb_run)
                except SandboxValidationConfigurationError as error:
                    pending_sandbox_payload = {
                        "status": "failed",
                        "summary": f"Sandbox local validation could not run: {error}",
                        "repository_path": str(self.settings.sandbox_validation_repo_path or ""),
                        "branch_name": branch_name,
                        "head_sha": None,
                        "completed": False,
                        "commands": [],
                    }
                local_validation = pending_sandbox_payload
                local_validation_receipt_status = (
                    "succeeded" if pending_sandbox_payload["status"] == "passed" else "failed"
                )
        validation_status, validation_summary, validation_sources = (
            self._combine_validation_evidence(validation, local_validation)
        )
        validation_checks = [
            {
                "name": check.name,
                "status": check.status,
                "conclusion": check.conclusion,
                "html_url": check.html_url,
                "started_at": check.started_at,
                "completed_at": check.completed_at,
            }
            for check in validation.checks
        ]
        tests_added_or_run = [check["name"] for check in validation_checks]
        if local_validation:
            tests_added_or_run.extend(
                command["command"]
                for command in local_validation.get("commands", [])
                if isinstance(command.get("command"), str)
            )
        validation_follow_up = self._validation_follow_up_for_status(validation_status)
        security_dependency_review = self._build_security_dependency_review(files)
        browser_validation = self._build_browser_validation_review(files)

        # ── Short Tx 2a: pre-events, sandbox validation settlement, initial artifacts ──
        te_record = _test_evidence.build_evidence_record(
            evidence=evidence if isinstance(evidence, dict) else {},
            local_validation=local_validation,
            checks=validation_checks,
            host_kind=_host_kind,
            head_sha=branch_head_sha,
        )
        full_report_text = _test_evidence.render_full_report_text(
            {"title": f"Test report for {title}", "status": validation_status,
             "head_sha": branch_head_sha, "test_evidence": te_record}
        )
        with _phase_tx(connection, db_engine, self.settings, writes_local=True) as c:
            for etype, entity_type, entity_id, data in pre_events:
                self.events.emit(c, project_id, etype, "coding_worker", entity_type, entity_id, data)
            if pending_sandbox_payload is not None and local_validation_receipt_id is not None:
                if pending_sandbox_payload["status"] == "passed":
                    self.receipts.mark_succeeded(
                        c,
                        local_validation_receipt_id,
                        f"local-sandbox:{branch_name}",
                        {"validation": pending_sandbox_payload},
                    )
                    sb_event = "software_factory.local_validation_passed"
                else:
                    self.receipts.mark_failed(
                        c,
                        local_validation_receipt_id,
                        {"validation": pending_sandbox_payload},
                    )
                    sb_event = "software_factory.local_validation_failed"
                self.events.emit(
                    c,
                    project_id,
                    sb_event,
                    "coding_worker",
                    "receipt",
                    local_validation_receipt_id,
                    {
                        "task_id": task_id,
                        "branch_name": branch_name,
                        "status": pending_sandbox_payload["status"],
                        "summary": pending_sandbox_payload["summary"],
                    },
                )
            if getattr(self.github, "kind", "") == "local":
                from . import local_review

                local_review.on_change_proposed(c, self.settings, run_id=run_id,
                                                repository=self.github.repository_full_name,
                                                number=pr.number)

            diff_artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "diff_manifest",
                f"Diff manifest for {title}",
                {
                    "title": title,
                    "branch_name": branch_name,
                    "files_changed": [file.path for file in files],
                    "github_commits": commit_shas,
                },
                created_by_job_id=created_by_job_id,
            )
            security_review_artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "security_dependency_review",
                f"Security and dependency review for {title}",
                {
                    "title": title,
                    "branch_name": branch_name,
                    "pull_request_url": pr.url,
                    "review": security_dependency_review,
                    "browser_validation": browser_validation,
                    "files_changed": [file.path for file in files],
                    "diff_artifact_id": diff_artifact_id,
                    "data_boundary": self._data_boundary_for_task(c, task_id),
                },
                created_by_job_id=created_by_job_id,
            )
            test_report_payload = {
                "title": title,
                "status": validation_status,
                "summary": validation_summary,
                "head_sha": branch_head_sha or validation.head_sha,
                "verified_commit_sha": branch_head_sha,
                "verified_tree_sha": verified_tree_sha,
                "verified_changes_digest": _landing_integrity.get("landing_changes_digest"),
                "validation_source": "+".join(validation_sources),
                "validation_sources": validation_sources,
                "tests_added_or_run": tests_added_or_run,
                "checks": validation_checks,
                "local_validation": local_validation,
                "local_validation_receipt_id": local_validation_receipt_id,
                "local_validation_receipt_status": local_validation_receipt_status,
                "required_follow_up": validation_follow_up,
                "notes": review_text,
                "test_evidence": te_record,
                "full_report": full_report_text,
                "agent_module": self._module_descriptor(module_spec),
                "security_dependency_review_artifact_id": security_review_artifact_id,
                "security_dependency_review": security_dependency_review,
                "browser_validation": browser_validation,
            }
            test_report_artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "test_report",
                f"Test report for {title}",
                test_report_payload,
                created_by_job_id=created_by_job_id,
            )

        te_record["artifact_id"] = test_report_artifact_id
        te_record["download_url"] = f"/v1/artifacts/{test_report_artifact_id}/download"
        # External enrichment (outside any DB tx): Check Run + PR body link refresh (BOSSAPP-1011).
        check_run_id, check_run_url = self._publish_test_evidence_check_run(
            connection,
            scope=scope,
            project_id=project_id,
            dedupe_key=dedupe_key,
            title=title,
            head_sha=branch_head_sha,
            test_report_content={**test_report_payload, "test_evidence": te_record},
            test_report_artifact_id=test_report_artifact_id,
            created_by_job_id=created_by_job_id,
            db_engine=db_engine,
        )
        if check_run_url:
            te_record["check_run_url"] = check_run_url
        try:
            update_body_fn = getattr(self.github, "update_pull_request_body", None)
            if callable(update_body_fn) and (te_record.get("download_url") or check_run_url):
                updated_body = _test_evidence.assemble_pr_body(
                    pr_body,
                    replacement_section=_test_evidence.render_pr_section(te_record),
                )
                update_body_fn(pr.number, updated_body)
        except Exception:  # noqa: BLE001 — best-effort link enrichment; initial section already present
            pass

        # ── Short Tx 2b: gate receipt, remaining artifacts, decision, change_set, settle, events ──
        with _phase_tx(connection, db_engine, self.settings, writes_local=True) as c:
            try:
                if hasattr(c, "execute"):
                    import json as _json

                    _patch = {
                        "download_url": te_record["download_url"],
                        "test_evidence": te_record,
                        **({"check_run_id": check_run_id, "check_run_url": check_run_url}
                           if check_run_id or check_run_url else {}),
                    }
                    c.execute(
                        sql(
                            "UPDATE artifacts SET content = COALESCE(content, '{}'::jsonb) || CAST(:p AS JSONB) "
                            "WHERE id = :a AND project_id = :proj"
                        ),
                        {"p": _json.dumps(_patch, default=str), "a": test_report_artifact_id,
                         "proj": project_id},
                    )
            except Exception:  # noqa: BLE001 — non-DB test double
                pass
            gate_receipt_id: Optional[str] = None
            try:
                gate_receipt_id = _gate_integrity.record_gate_receipt(
                    c,
                    self.receipts,
                    org_id=scope["org_id"],
                    workspace_id=scope["workspace_id"],
                    project_id=project_id,
                    run_id=run_id,
                    quality_gate_id=quality_gate_id,
                    commit_sha=branch_head_sha,
                    verified_tree_sha=verified_tree_sha,
                    verified_changes_digest=_landing_integrity.get("landing_changes_digest"),
                    tests_passed=(evidence.get("tests_passed") if isinstance(evidence, dict) else None),
                    created_by_job_id=created_by_job_id,
                )
                _gate_integrity.stamp_verified_commit(
                    c,
                    project_id=project_id,
                    run_id=run_id,
                    quality_gate_id=quality_gate_id,
                    commit_sha=branch_head_sha,
                    verified_tree_sha=verified_tree_sha,
                    verified_changes_digest=_landing_integrity.get("landing_changes_digest"),
                    gate_receipt_id=gate_receipt_id,
                )
            except Exception:  # noqa: BLE001 — fake connection / test double
                pass
            release_go_no_go = self._build_release_go_no_go(
                validation_status=validation_status,
                validation_summary=validation_summary,
                security_dependency_review=security_dependency_review,
                browser_validation=browser_validation,
                evidence_refs=[
                    f"artifact:{diff_artifact_id}",
                    f"artifact:{test_report_artifact_id}",
                    f"artifact:{security_review_artifact_id}",
                    f"receipt:{pr_receipt['id']}",
                ],
            )
            release_go_no_go_artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "release_go_no_go",
                f"Release go/no-go for {title}",
                {
                    "title": title,
                    "branch_name": branch_name,
                    "pull_request_url": pr.url,
                    "decision_input": release_go_no_go,
                    "rollback_plan": "Revert the sandbox PR branch or close the PR.",
                    "manual_approval_required": True,
                    "no_auto_merge": True,
                    "evidence_refs": release_go_no_go["evidence_refs"],
                    "data_boundary": self._data_boundary_for_task(c, task_id),
                },
                created_by_job_id=created_by_job_id,
            )
            artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "review_packet",
                f"Review packet for {title}",
                {
                    "title": title,
                    "summary": summary,
                    "files_changed": [file.path for file in files],
                    "tests_added_or_run": tests_added_or_run,
                    "ci_validation_status": validation_status,
                    "ci_validation_summary": validation_summary,
                    "ci_checks": validation_checks,
                    "local_validation": local_validation,
                    "risk_hotspots": review_text,
                    "rollback_plan": "Revert the sandbox PR branch or close the PR.",
                    "security_dependency_review": security_dependency_review,
                    "security_review_artifact_id": security_review_artifact_id,
                    "browser_validation": browser_validation,
                    "release_go_no_go": release_go_no_go,
                    "release_go_no_go_artifact_id": release_go_no_go_artifact_id,
                    "confidence_score": self._review_confidence_for_status(validation_status),
                    "recommendation": self._review_recommendation_for_status(
                        validation_status
                    ),
                    "github_commits": commit_shas,
                    "ci_changed": bool(ci_changed),
                    "ci_changed_files": ci_changed.get("ci_changed_files") or [],
                    "ci_findings": ci_changed.get("ci_findings") or [],
                    "openai_response_id": review_provider_ref,
                    "routing_log_id": route.get("route_decision_log_id"),
                    "agent_module": self._module_descriptor(module_spec),
                },
                created_by_job_id=created_by_job_id,
            )
            sealed_evidence = attach_sealed_evidence(evidence)
            citations: list[str] = []
            try:
                from .knowledge.capture import pull_request_source_id
                from .knowledge.runtime import remember_written_files

                remembered = remember_written_files(
                    c,
                    project_id=project_id,
                    source_id=pull_request_source_id(
                        getattr(self.github, "repository_full_name", "") or "", pr.number),
                    title=title,
                    body=summary,
                    files=files,
                    run_id=str(run_id or ""),
                )
                citations = [str(item) for item in (remembered.get("cited_fact_ids") or [])]
            except Exception:
                citations = []
                try:
                    self.events.emit(
                        c,
                        project_id,
                        "knowledge.commit_capture_failed",
                        "coding_worker",
                        "task",
                        task_id or project_id,
                        {},
                    )
                except Exception:
                    pass

            from ..multirepo import change_sets as _change_sets

            set_member = _change_sets.member_change_set(c, run_id) if run_id else None
            from . import acceptance_gate as _acceptance_gate
            from . import quality_bar as _quality_bar
            from . import review_packet as _review_packet

            card_checks, acceptance = _acceptance_gate.merge_card_checks(
                c, run_id=run_id, evidence=evidence, checks_failing=checks_failing,
                pr_url=pr.url)

            _local = getattr(self.github, "kind", "") == "local"
            _ref = f"change #{pr.number}" if _local else f"PR #{pr.number}"
            _followups = (None if card_checks else
                          _quality_bar.merge_followups(evidence if isinstance(evidence, dict) else {}))

            _packet = None
            if run_id:
                try:
                    with c.begin_nested():
                        _review_packet.stamp_evidence_head(c, str(run_id), branch_head_sha)
                        from .local_repo_host import is_local_pr_url as _is_local_pr

                        if _is_local_pr(getattr(pr, "url", None)) and branch_head_sha:
                            from .finding_overrides import on_head_moved

                            on_head_moved(c, self.settings, project_id, int(pr.number),
                                          branch_head_sha)
                        _packet = _review_packet.for_run(
                            c, str(run_id), head_sha=branch_head_sha, change=pr.number,
                            project_id=project_id,
                            followups=_followups or (_quality_bar.merge_followups(
                                evidence if isinstance(evidence, dict) else {})))
                except Exception:  # noqa: BLE001 — the card stands without it
                    import logging

                    logging.getLogger(__name__).warning("review packet not built for %s", run_id,
                                                        exc_info=True)
            _work_title = ((_packet or {}).get("work") or {}).get("title") \
                or _review_packet.work_title(title)
            # ONE MERGE STATE (review_packet.merge_state): a card whose packet blocks the merge
            # never reads "is ready — N follow-ups queued" (video 2, round 3, change #30).
            _merge_state = _review_packet.merge_state(_packet)
            if _merge_state["state"] == "blocked":
                _followups = None
            _superseded_pending: list[str] = []
            if not set_member and run_id and getattr(pr, "url", None) and hasattr(c, "begin_nested"):
                try:
                    from sqlalchemy import bindparam as _bindparam

                    from .run_decisions import normalize_pr_url as _norm_pr_url

                    _want_pr = _norm_pr_url(pr.url)
                    with c.begin_nested():
                        _cand = c.execute(
                            sql(
                                "SELECT id, recommendation->>'pull_request_url' AS u "
                                "FROM decisions "
                                "WHERE project_id = :p "
                                "AND recommendation->>'action' = 'review_pull_request' "
                                "AND recommendation->>'run_id' IS DISTINCT FROM :r "
                                "AND status = 'pending'"
                            ),
                            {"p": project_id, "r": run_id},
                        ).mappings().all()
                        _superseded_pending = [
                            str(row["id"])
                            for row in _cand
                            if row["u"] and _norm_pr_url(row["u"]) == _want_pr
                        ]
                        if _superseded_pending:
                            c.execute(
                                sql(
                                    "UPDATE decisions SET status = 'withdrawn' "
                                    "WHERE project_id = :p AND id IN :ids AND status = 'pending'"
                                ).bindparams(_bindparam("ids", expanding=True)),
                                {"p": project_id, "ids": _superseded_pending},
                            )
                except Exception:  # noqa: BLE001 — non-DB / fake connection test double
                    _superseded_pending = []
            decision_id = None
            try:
                if not set_member and merge_question:
                    decision_id = self.decisions.create_blocking(
                        c,
                        project_id,
                        task_id,
                        (f"Checks failing — decide the merge: {_work_title} ({_ref})"
                         if card_checks else
                         f"Not ready — {_merge_state['words'].split(': ', 1)[-1]}: "
                         f"{_work_title} ({_ref})" if _merge_state["state"] == "blocked" else
                         f"Approve follow-up fix after #{follow_up['after']}: "
                         f"{pr_follow_up.work_name(title)} ({_ref})" if follow_up else
                         f"{_quality_bar.ready_words(_work_title, _followups)}"
                         f" ({_ref})" if _followups else
                         f"Approve code change: {_work_title} ({_ref})"),
                        {
                            **sealed_evidence,
                            "action": "review_pull_request",
                            "summary": (
                                (_checks_failing.decision_summary(card_checks) + " "
                                 if card_checks else "")
                                + (f"Ready to merge — {_quality_bar.followup_words(_followups)}. "
                                   f"{'They' if _followups['count'] != 1 else 'It'} did not block at the "
                                   f"{_followups['bar']} quality bar and "
                                   f"{'are' if _followups['count'] != 1 else 'is'} listed on the "
                                   f"{'change' if _local else 'pull request'}. "
                                   if _followups else "")
                                + f"BOSS built “{title}” in a sandbox and opened "
                                + (f"change #{pr.number}. " if _local else f"pull request #{pr.number}. ")
                                + (f"{_acceptance_gate.headline(acceptance)}. "
                                   if _acceptance_gate.headline(acceptance) else "")
                                + _acceptance_gate.card_words(card_checks, acceptance, validation_status)
                                + (f" — {validation_summary}" if validation_summary else "")
                                + (". Review the change in BOSS (it is on this machine), then approve to merge "
                                   "into the default branch or reject to send back."
                                   if getattr(self.github, "kind", "") == "local" else
                                   ". Review the diff on GitHub, then approve to merge or reject to send back.")
                                + (f" {ci_changed['ci_changed_note']}" if ci_changed else "")
                            ),
                            "head_sha": branch_head_sha,
                            "verified_commit_sha": branch_head_sha,
                            "gate_receipt_id": gate_receipt_id,
                            "test_evidence_check_run_url": check_run_url,
                            "ci_changed": bool(ci_changed),
                            "ci_changed_files": ci_changed.get("ci_changed_files") or [],
                            "ci_findings": ci_changed.get("ci_findings") or [],
                            "requires_person_approval": bool(ci_changed),
                            "artifact_id": artifact_id,
                            "diff_artifact_id": diff_artifact_id,
                            "test_report_artifact_id": test_report_artifact_id,
                            "security_review_artifact_id": security_review_artifact_id,
                            "release_go_no_go_artifact_id": release_go_no_go_artifact_id,
                            "receipt_id": pr_receipt["id"],
                            "pull_request_url": pr.url,
                            "branch_name": branch_name,
                            "pr_base": pr_base,
                            "title": _work_title,
                            "validation_status": validation_status,
                            "validation_summary": validation_summary,
                            "validation_sources": validation_sources,
                            "release_go_no_go_status": release_go_no_go["status"],
                            "local_validation_receipt_id": local_validation_receipt_id,
                            "agent_module_id": (
                                module_spec.get("id") if isinstance(module_spec, dict) else None
                            ),
                            "quality_gate_id": quality_gate_id,
                            "run_id": run_id,
                            "no_auto_merge": True,
                            **({_checks_failing.KEY: {
                                **card_checks,
                                "draft": bool(checks_failing) and bool(
                                    getattr(self.github, "supports_draft_pull_requests", False)),
                                "label": _checks_failing.LABEL}} if card_checks else {}),
                            **({_acceptance_gate.KEY: {
                                "verdict": acceptance.get("verdict"), "counts": acceptance.get("counts"),
                                "items": [{k: i.get(k) for k in ("n", "text", "status", "evidence",
                                                                 "source", "judgement")}
                                          for i in acceptance.get("items") or []],
                                "advisory": list(acceptance.get("advisory") or []),
                                "stack": acceptance.get("stack") or {},
                                "why": acceptance.get("why") or "",
                                "items_dropped": int(acceptance.get("items_dropped") or 0),
                                "table": _acceptance_gate.must_have_table(acceptance),
                                **({"regressed_vs_parent": _acceptance_gate.regression_card(
                                    acceptance["regressed_vs_parent"])}
                                   if acceptance.get("regressed_vs_parent") else {})}}
                               if isinstance(acceptance, dict) and acceptance.get("verdict")
                               else {_acceptance_gate.KEY: {"verdict": "not_checked", "items": []}}
                               if run_id else {}),
                            "cited_fact_ids": citations,
                            **({_quality_bar.CARD_KEY: _followups} if _followups else {}),
                            **({_review_packet.KEY: _packet} if _packet else {}),
                            **({"follow_up_of": follow_up["after"],
                                "follow_up_reason": follow_up.get("reason")} if follow_up else {}),
                        },
                        {},
                        "merge_decision_required",
                    )
            finally:
                if _superseded_pending and hasattr(c, "begin_nested"):
                    try:
                        from sqlalchemy import bindparam as _bindparam

                        with c.begin_nested():
                            c.execute(
                                sql(
                                    "UPDATE decisions SET status = 'pending' "
                                    "WHERE project_id = :p AND id IN :ids AND status = 'withdrawn'"
                                    + (" AND id <> :d" if decision_id else "")
                                ).bindparams(_bindparam("ids", expanding=True)),
                                {"p": project_id, "ids": _superseded_pending,
                                 **({"d": decision_id} if decision_id else {})},
                            )
                    except Exception:  # noqa: BLE001
                        pass
            if decision_id:
                from .run_decisions import withdraw_superseded_merge_cards

                try:
                    with c.begin_nested():
                        withdraw_superseded_merge_cards(c, project_id, pr.url,
                                                        decision_id, run_id=run_id)
                except Exception:  # noqa: BLE001 — the new card stands
                    import logging

                    logging.getLogger(__name__).warning(
                        "superseded merge cards not withdrawn for %s", pr.url)
            if run_id and not set_member:
                _change_sets.record_single(
                    c, run_id=run_id, project_id=project_id,
                    full_name=str(getattr(self.github, "repository_full_name", "") or ""),
                    pr_number=int(pr.number), pr_url=pr.url, branch=branch_name,
                    head_sha=branch_head_sha, decision_id=decision_id, title=title)
            result = attach_sealed_receipt_result(
                {
                    "artifact_id": artifact_id,
                    "diff_artifact_id": diff_artifact_id,
                    "test_report_artifact_id": test_report_artifact_id,
                    "security_review_artifact_id": security_review_artifact_id,
                    "release_go_no_go_artifact_id": release_go_no_go_artifact_id,
                    "decision_id": decision_id,
                    "pull_request_url": pr.url,
                    "pull_request_number": pr.number,
                    "branch_name": branch_name,
                    "validation_status": validation_status,
                    "validation_summary": validation_summary,
                    "validation_sources": validation_sources,
                    "local_validation_receipt_id": local_validation_receipt_id,
                    "receipt_id": pr_receipt["id"],
                    "head_sha": branch_head_sha,
                    "verified_commit_sha": branch_head_sha,
                    "gate_receipt_id": gate_receipt_id,
                    "check_run_id": check_run_id,
                    "check_run_url": check_run_url,
                },
                evidence=sealed_evidence,
                decision_id=decision_id,
                receipt_id=pr_receipt["id"],
                quality_gate_id=quality_gate_id,
                run_id=run_id,
            )
            self.receipts.mark_succeeded(c, pr_receipt["id"], pr.url, result)
            build_run = settle_run_id or run_id
            if rescue_of_run:
                pass
            elif build_run:
                from .build_budget import settle_on_pull_request

                settle_on_pull_request(self.budget, c, project_id, reservation_id,
                                       pr_receipt["id"], int(reservation["amount_usd_micros"]),
                                       build_run)
            else:
                self.budget.settle(
                    c,
                    project_id,
                    reservation_id,
                    pr_receipt["id"],
                    "tool",
                    "github.pull_request.create",
                    int(reservation["amount_usd_micros"]),
                    actual_usd_micros,
                )
            self.events.emit(
                c,
                project_id,
                "software_factory.pull_request_proposed",
                "coding_worker",
                "decision" if decision_id else "code_task_run",
                decision_id or run_id or pr_receipt["id"],
                {
                    "receipt_id": pr_receipt["id"],
                    "pull_request_url": pr.url,
                    "routing_log_id": route.get("route_decision_log_id"),
                    "source_id": route.get("source_id"),
                    "model_id": route.get("model_id"),
                    "validation_sources": validation_sources,
                    "security_review_artifact_id": security_review_artifact_id,
                    "release_go_no_go_artifact_id": release_go_no_go_artifact_id,
                    "release_go_no_go_status": release_go_no_go["status"],
                    "local_validation_receipt_id": local_validation_receipt_id,
                    "agent_module_id": (
                        module_spec.get("id") if isinstance(module_spec, dict) else None
                    ),
                },
            )
        return {
            "status": "created",
            "artifact_id": artifact_id,
            "diff_artifact_id": diff_artifact_id,
            "test_report_artifact_id": test_report_artifact_id,
            "security_review_artifact_id": security_review_artifact_id,
            "release_go_no_go_artifact_id": release_go_no_go_artifact_id,
            "receipt_id": pr_receipt["id"],
            "decision_id": decision_id,
            "pull_request_url": pr.url,
            "pull_request_number": pr.number,
            "branch_name": branch_name,
            "validation_status": validation_status,
            "validation_summary": validation_summary,
            "validation_sources": validation_sources,
            "local_validation_receipt_id": local_validation_receipt_id,
            "head_sha": branch_head_sha,
            "verified_commit_sha": branch_head_sha,
            "gate_receipt_id": gate_receipt_id,
            "check_run_id": check_run_id,
            "check_run_url": check_run_url,
            **plane_fields,
        }

    def _flag_ci_changed_external(self, number: int, ci_changed: dict) -> tuple[list[Any], dict[str, Any]]:
        from . import ci_gate

        posted: dict[str, Any] = {}
        findings = [ci_gate.Finding(**f) for f in ci_changed.get("ci_findings") or []]
        try:
            self.github.create_issue_comment(
                number, ci_gate.ci_changed_comment(ci_changed["ci_changed_files"], findings))
            posted["comment"] = True
        except Exception as error:  # noqa: BLE001
            posted["comment_error"] = f"{type(error).__name__}: {error}"[:200]
        try:
            self.github._request(  # noqa: SLF001 — the adapter's one HTTP edge
                "POST", f"/repos/{self.github.repository_full_name}/issues/{number}/labels",
                {"labels": ["CI changed"]})
            posted["label"] = True
        except Exception as error:  # noqa: BLE001
            posted["label_error"] = f"{type(error).__name__}: {error}"[:200]
        return findings, posted

    def _flag_ci_changed(self, connection: Any, project_id: str, number: int, url: str,
                         ci_changed: dict, receipt_id: str) -> None:
        """Say "CI changed" ON the pull request (a label and a comment with the static checks)
        and in BOSS's events. Best effort at GitHub: the gate itself is BOSS's, not the label."""
        findings, posted = self._flag_ci_changed_external(number, ci_changed)
        self.events.emit(connection, project_id, "software_factory.ci_changed", "coding_worker",
                         "receipt", receipt_id,
                         {"pull_request_url": url, "files": ci_changed["ci_changed_files"],
                          "findings": len(findings), **posted})

    def _needs_draft_ready(self, connection: Any, project_id: str, decision_id: str,
                           *, pull_request_url: str = "") -> bool:
        from . import checks_failing as _checks_failing

        rows = connection.execute(
            sql("SELECT recommendation FROM decisions WHERE project_id = :p AND (id = :d "
                "OR (CAST(:u AS text) <> '' AND recommendation->>'pull_request_url' = :u "
                "AND recommendation ? 'checks_failing'))"),
            {"d": decision_id, "p": project_id, "u": pull_request_url or ""}).mappings().all()
        records = [_checks_failing.of_decision(dict(r)) for r in rows]
        return any(r and r.get("draft") for r in records)

    def _mark_draft_ready_external(self, number: int) -> tuple[bool, Optional[str]]:
        ready = getattr(self.github, "mark_ready_for_review", None)
        if ready is None:
            return False, None
        try:
            return bool(ready(number)), None
        except Exception as error:  # noqa: BLE001 — the merge then says GitHub's refusal
            return False, f"{type(error).__name__}: {error}"[:200]

    def _ready_a_checks_failing_draft(self, connection: Any, project_id: str, decision_id: str,
                                      number: int, receipt_id: str, *,
                                      pull_request_url: str = "") -> None:
        """A person decided to merge a pull request BOSS opened as a draft because its checks
        were failing (their approval is already required above): mark it ready, so GitHub
        accepts the merge they decided. The same holds when a later build of the lineage made
        the checks pass on that PR (its new card carries no failing checks, the PR is still the
        draft BOSS opened). Any other draft is left as it is."""
        if not self._needs_draft_ready(connection, project_id, decision_id,
                                       pull_request_url=pull_request_url):
            return
        from . import local_repo_host

        with local_repo_host.writes_on(connection):
            done, err = self._mark_draft_ready_external(number)
        if err is not None:
            self.events.emit(connection, project_id, "software_factory.draft_ready_failed",
                             "release_manager", "receipt", receipt_id,
                             {"pull_request_number": number, "error": err})
        if done:
            self.events.emit(connection, project_id, "software_factory.draft_marked_ready",
                             "release_manager", "receipt", receipt_id,
                             {"pull_request_number": number, "decision_id": decision_id,
                              "why": "a person decided to merge it with its checks failing"})

    @staticmethod
    def _is_rescue_of(connection: Any, project_id: str, run_id: str,
                      reservation_id: Optional[str]) -> bool:
        """`run_id` is a build of this project, and `reservation_id` (when given) is its hold:
        the one it started with, or one it renewed to open its PR (code_task.reservation_renewed)."""
        row = connection.execute(
            sql("SELECT reservation_id FROM code_task_runs WHERE id = :r AND project_id = :p"),
            {"r": run_id, "p": project_id}).mappings().first()
        if row is None:
            return False
        if not reservation_id or str(row["reservation_id"] or "") == str(reservation_id):
            return True
        return bool(connection.execute(
            sql("SELECT 1 FROM events WHERE project_id = :p AND entity_id = :r "
                "AND event_type = 'code_task.reservation_renewed' "
                "AND data->>'reservation_id' = :res LIMIT 1"),
            {"p": project_id, "r": run_id, "res": str(reservation_id)}).first())

    def _release_hold(self, connection: Any, project_id: str, reservation_id: Optional[str],
                      note: str) -> None:
        """Release the PR step's hold; a rescue PR has none (propose_pull_request)."""
        if reservation_id:
            self.budget.release(connection, project_id, reservation_id, note)

    def _flag_checks_failing_external(self, number: int) -> dict[str, Any]:
        from . import checks_failing as _checks_failing

        posted: dict[str, Any] = {}
        try:
            add = getattr(self.github, "add_labels", None)
            if add is None:
                posted["label_error"] = "this git host takes no labels from BOSS"
            else:
                add(number, [_checks_failing.LABEL])
                posted["label"] = True
        except Exception as error:  # noqa: BLE001
            posted["label_error"] = f"{type(error).__name__}: {error}"[:200]
        return posted

    def _flag_checks_failing(self, connection: Any, project_id: str, number: int, url: str,
                             checks_failing: dict, receipt_id: str) -> None:
        """The `checks failing` label on the pull request (checks_failing.LABEL). Best effort at
        GitHub: what refuses a silent merge is BOSS's own decision, not the label."""
        from . import checks_failing as _checks_failing

        posted = self._flag_checks_failing_external(number)
        self.events.emit(connection, project_id, "software_factory.checks_failing_flagged",
                         "coding_worker", "receipt", receipt_id,
                         {"pull_request_url": url,
                          "failing_gates": _checks_failing.gate_names(checks_failing),
                          "security": bool(checks_failing.get("security")), **posted})

    @_host_writes_on_caller
    def merge_pull_request(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        decision_id: str,
        dedupe_key: str,
        pull_request_number: int,
        pull_request_url: str,
        title: str,
        branch_name: Optional[str],
        created_by_job_id: Optional[str] = None,
        *,
        db_engine: Any = None,
    ) -> dict:
        from .ci_gate import parse_pr_url

        # ── Short Tx 1: bind, receipt, approved decision guard, draft check, approved SHA ───────
        with _phase_tx(connection, db_engine, self.settings) as c:
            owner_repo = (parse_pr_url(str(pull_request_url or "")) or (None, None))[0] or ""
            if "/" in owner_repo:
                owner, repo = owner_repo.split("/", 1)
                self.bind_project_github(c, project_id, owner=owner, repo=repo)
            if task_id is None:
                task_id = c.execute(
                    sql(
                        """
                        SELECT task_id
                        FROM decisions
                        WHERE id = :decision_id AND project_id = :project_id
                        """
                    ),
                    {"decision_id": decision_id, "project_id": project_id},
                ).scalar_one_or_none()

            boundary_block = self._block_github_effect_for_data_boundary(
                c,
                project_id,
                task_id,
                "github.pull_request.merge",
                "release_manager",
            )
            if boundary_block:
                return boundary_block

            scope = self._scope(c, project_id)
            merge_receipt, created = self.receipts.create_or_reuse(
                c,
                scope["org_id"],
                scope["workspace_id"],
                project_id,
                dedupe_key,
                "github.pull_request.merge",
                {
                    "repository": self.github.repository_full_name,
                    "pull_request_number": pull_request_number,
                },
                {
                    "decision_id": decision_id,
                    "title": title,
                    "pull_request_url": pull_request_url,
                    "branch_name": branch_name,
                },
                created_by_job_id=created_by_job_id,
            )
            if not created and merge_receipt["status"] == "succeeded":
                follow_on_decision_id = self._mark_merge_completed(
                    c,
                    project_id,
                    task_id,
                    decision_id,
                    "release_manager",
                    title=title,
                    pull_request_url=pull_request_url,
                    branch_name=branch_name,
                    merged_sha=(merge_receipt.get("result") or {}).get("merged_sha") or "",
                )
                result = merge_receipt["result"] or {}
                return {
                    "status": "reused",
                    "artifact_id": result.get("artifact_id"),
                    "receipt_id": merge_receipt["id"],
                    "decision_id": decision_id,
                    "deployment_decision_id": result.get("deployment_decision_id")
                    or follow_on_decision_id,
                    "pull_request_url": pull_request_url,
                    "branch_name": branch_name,
                    "merged_sha": result.get("merged_sha"),
                }

            self._require_approved_effect_decision(
                c, project_id, decision_id, "review_pull_request",
                pull_request_url=pull_request_url,
            )
            if not pull_request_url.rstrip("/").endswith(f"/pull/{pull_request_number}"):
                raise ValueError("The pull request number does not match the approved URL.")
            needs_draft_ready = self._needs_draft_ready(
                c, project_id, decision_id, pull_request_url=pull_request_url
            )
            if connection is not None and needs_draft_ready:
                self._ready_a_checks_failing_draft(
                    c, project_id, decision_id, pull_request_number, merge_receipt["id"],
                    pull_request_url=pull_request_url,
                )
            approved_head = self._approved_head_sha(c, project_id, decision_id)
            if approved_head is None and decision_id:
                import logging

                logging.getLogger(__name__).warning(
                    "software_factory: merge head pin dropped for decision %s (%s)",
                    decision_id, pull_request_url,
                )
                self.events.emit(
                    c,
                    project_id,
                    "software_factory.merge_head_pin_dropped",
                    "release_manager",
                    "decision",
                    decision_id,
                    {
                        "pull_request_url": pull_request_url,
                        "reason": "head_sha_unreadable_or_missing",
                    },
                )

        # ── No Tx: draft-ready external, settled check, merge + Tier 1/1b conflict recovery ─────
        pre_events: list[tuple[str, str, str, str, dict]] = []
        if connection is None and needs_draft_ready:
            done, err = self._mark_draft_ready_external(pull_request_number)
            if err is not None:
                pre_events.append((
                    "software_factory.draft_ready_failed",
                    "release_manager",
                    "receipt",
                    merge_receipt["id"],
                    {"pull_request_number": pull_request_number, "error": err},
                ))
            if done:
                pre_events.append((
                    "software_factory.draft_marked_ready",
                    "release_manager",
                    "receipt",
                    merge_receipt["id"],
                    {"pull_request_number": pull_request_number, "decision_id": decision_id,
                     "why": "a person decided to merge it with its checks failing"},
                ))

        recovered_from_stale_base = False
        settled = self._pull_request_settled(pull_request_number)
        if settled and settled.get("state") == "closed":
            with _phase_tx(connection, db_engine, self.settings, writes_local=True) as c:
                for etype, eactor, entity_type, entity_id, data in pre_events:
                    self.events.emit(c, project_id, etype, eactor, entity_type, entity_id, data)
                self.receipts.mark_failed(
                    c, merge_receipt["id"],
                    {"message": f"PR #{pull_request_number} was closed without merging; nothing "
                                "was merged."})
                from .cleared_causes import on_pull_request_settled as _settled_hook

                for _rid in c.execute(
                        sql("SELECT id FROM code_task_runs WHERE project_id = :p AND "
                            "pull_request_url = :u"),
                        {"p": project_id, "u": pull_request_url}).scalars().all():
                    _settled_hook(c, str(_rid), "closed")
            return {"status": "closed", "receipt_id": merge_receipt["id"],
                    "decision_id": decision_id, "pull_request_url": pull_request_url,
                    "message": f"PR #{pull_request_number} was closed without merging, so "
                               "there is nothing to merge."}

        pin = ({"head_sha": approved_head}
               if approved_head and _accepts_kwarg(self.github.merge_pull_request, "head_sha")
               else {})
        if pin and _accepts_kwarg(self.github.merge_pull_request, "merge_tip") \
                and self._forced_tip_card(connection, project_id, decision_id):
            # A HOST THAT CANNOT CONFIRM THE HEAD (an MCP-served repository without a pull
            # request read) merges its tip only when its "Merge the tip?" card was approved
            # with Force, on the record. A head it can read is still checked.
            pin = {**pin, "merge_tip": True}
            self.events.emit(
                connection, project_id, "software_factory.merge_head_pin_dropped",
                "release_manager", "decision", decision_id,
                {"pull_request_url": pull_request_url, "approved_head_sha": approved_head,
                 "reason": "person_forced_merge_of_tip"})
        try:
            from .github_adapter import PullRequestMergeResult

            merge = (PullRequestMergeResult(
                sha=settled["sha"], merged=True,
                message=f"PR #{pull_request_number} is already merged")
                if settled and settled.get("state") == "merged" else
                self.github.merge_pull_request(pull_request_number, title, **pin))
        except MergeHeadUnverifiable as error:
            # Nothing merged: the host cannot say which commit it would merge. A person decides
            # whether its tip is what they meant (approve with Force) — never BOSS by default.
            self.receipts.mark_failed(connection, merge_receipt["id"], {"message": str(error)})
            ask = self.decisions.create_blocking(
                connection, project_id, task_id,
                f"Merge the tip of PR #{pull_request_number}? Its host cannot confirm the "
                "approved commit",
                {"action": "review_pull_request", "pull_request_url": pull_request_url,
                 "pull_request_number": pull_request_number, "title": title,
                 "branch_name": branch_name, "head_sha": approved_head,
                 "summary": str(error), "superseded_decision_id": decision_id,
                 # Only a forced approval answers it (decisions.transition): an unforced one,
                 # or a setting's, would merge nothing and raise this card again.
                 "merge_tip_card": True, "requires_person_approval": True},
                {}, "merge_head_unverifiable")
            return {"status": "blocked", "decision_id": ask, "message": str(error),
                    "receipt_id": merge_receipt["id"], "pull_request_url": pull_request_url}
        except IntegrationConfigurationError as error:
            with _phase_tx(connection, db_engine, self.settings) as c:
                for etype, eactor, entity_type, entity_id, data in pre_events:
                    self.events.emit(c, project_id, etype, eactor, entity_type, entity_id, data)
                self.receipts.mark_failed(
                    c, merge_receipt["id"], {"message": str(error)}
                )
                decision_id_block = self.decisions.create_blocking(
                    c,
                    project_id,
                    task_id,
                    "GitHub integration is not configured",
                    {**_failed_effect_cause("github.pull_request.merge",
                                            repository=_repo_name(self.github),
                                            pull_request_url=pull_request_url,
                                            pull_request_number=pull_request_number),
                     "action": "provide_github_token"},
                    {},
                    "missing_github_credentials",
                )
            return {
                "status": "blocked",
                "decision_id": decision_id_block,
                "message": str(error),
            }
        except Exception as error:
            _msg = str(error)
            if isinstance(error, httpx.HTTPStatusError) and error.response is not None and error.response.status_code == 409:
                try:
                    _body = error.response.json()
                    if isinstance(_body, dict) and _body.get("message"):
                        _detail = str(_body["message"]).strip()
                        if _detail and _detail not in _msg:
                            _msg = f"{_msg}: {_detail}"
                except Exception:  # noqa: BLE001
                    pass
            merge = None
            from . import merge_failures as _mf

            moved = bool(pin) and self._head_moved_past(pull_request_number, approved_head)
            if moved:
                _msg = "The change moved after approval; nothing was merged."
            if not moved and _mf.classify(_msg) == _mf.NOT_MERGEABLE and hasattr(
                    self.github, "update_pull_request_branch"):
                try:
                    if self.github.update_pull_request_branch(pull_request_number):
                        pre_events.append((
                            "software_factory.pull_request_branch_updated",
                            "release_manager", "receipt", merge_receipt["id"],
                            {"pull_request_url": pull_request_url,
                             "why": "base branch had moved; merged base into head and retrying"},
                        ))
                        tier1_pin: dict[str, Any] = {}
                        tier1_valid = True
                        if pin:
                            snap = (
                                self.github.pull_request_snapshot(pull_request_number)
                                if callable(getattr(self.github, "pull_request_snapshot", None))
                                else None
                            )
                            updated_head = str((snap or {}).get("head_sha") or "").strip()
                            tier1_valid = False
                            if updated_head:
                                if (updated_head.startswith(approved_head)
                                        or approved_head.startswith(updated_head)):
                                    tier1_valid = True
                                elif callable(getattr(self.github, "commit_identity", None)):
                                    ident = self.github.commit_identity(updated_head) or {}
                                    parents = [str(p or "") for p in (ident.get("parents") or [])]
                                    tier1_valid = any(
                                        p and (p.startswith(approved_head)
                                               or approved_head.startswith(p))
                                        for p in parents
                                    )
                            if tier1_valid:
                                tier1_pin = {"head_sha": updated_head}
                            else:
                                _msg = (
                                    "The change moved after approval while updating the branch; "
                                    "nothing was merged."
                                )
                        if tier1_valid:
                            merge = self.github.merge_pull_request(
                                pull_request_number, title, **tier1_pin
                            )
                            recovered_from_stale_base = True
                except Exception as retry_error:  # noqa: BLE001
                    _msg = f"{_msg} | retry after branch update: {retry_error}"
                    merge = None
            if not moved and merge is None and _mf.classify(_msg) == _mf.NOT_MERGEABLE:
                merge = self._merge_after_restack(
                    None, project_id, pull_request_number,
                    title, branch_name, merge_receipt["id"],
                    pull_request_url, pre_events=pre_events,
                    approved_head=approved_head)
                if merge is not None:
                    recovered_from_stale_base = True
                else:
                    _msg = f"{_msg} | the branch could not be put back on its base"

            if merge is None:
                with _phase_tx(connection, db_engine, self.settings, writes_local=True) as c:
                    for etype, eactor, entity_type, entity_id, data in pre_events:
                        self.events.emit(c, project_id, etype, eactor, entity_type, entity_id, data)
                    self.receipts.mark_failed(
                        c, merge_receipt["id"], {"message": _msg}
                    )
                    self.events.emit(
                        c,
                        project_id,
                        "software_factory.pull_request_merge_failed",
                        "release_manager",
                        "receipt",
                        merge_receipt["id"],
                        {"message": _msg, "pull_request_url": pull_request_url,
                         "needs_conflict_resolution": ("405" in _msg
                                                       or "conflict" in _msg.lower())},
                    )
                    return self._after_merge_failure(
                        c, project_id, decision_id, pull_request_number,
                        pull_request_url, branch_name, merge_receipt["id"], _msg,
                        pinned=bool(pin))

        delivery_result: Any = None
        if connection is None:
            try:
                from ..db import get_engine as _get_engine
                from .delivery_pipeline import on_pull_request_merged

                _run_id = ""
                if branch_name and branch_name.startswith("boss/code/"):
                    _run_id = branch_name.rsplit("/", 1)[-1]
                delivery_result = on_pull_request_merged(
                    db_engine or _get_engine(self.settings),
                    self.settings, project_id=project_id, run_id=_run_id,
                    repo=self.settings.target_github_repo, commit_ref=merge.sha,
                    decision_id=None, actor="release_manager")
            except Exception:  # noqa: BLE001 — delivery must never un-ship a merge
                delivery_result = None

        # ── Short Tx 2: artifact, change_sets, merge record, decision executed, receipt ─────────
        with _phase_tx(connection, db_engine, self.settings, writes_local=True) as c:
            for etype, eactor, entity_type, entity_id, data in pre_events:
                self.events.emit(c, project_id, etype, eactor, entity_type, entity_id, data)
            artifact_id = create_artifact(
                c,
                self.settings,
                project_id,
                task_id,
                "merge_result",
                f"Merge result for {title}",
                {
                    "decision_id": decision_id,
                    "pull_request_number": pull_request_number,
                    "pull_request_url": pull_request_url,
                    "branch_name": branch_name,
                    "merged_sha": merge.sha,
                    # THE BRANCH HEAD MERGED (the card's pinned head): which builds' commits the
                    # merge holds (pr_merge.covers).
                    "merged_head_sha": approved_head,
                    "merged": merge.merged,
                    "message": merge.message,
                    "merge_method": self.settings.sandbox_merge_method,
                    **({"recovered_from": "stale_base"} if recovered_from_stale_base else {}),
                },
                created_by_job_id=created_by_job_id,
            )
            result = {
                "artifact_id": artifact_id,
                "merged_sha": merge.sha,
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
            }
            if recovered_from_stale_base:
                result["recovered_from"] = "stale_base"

            if connection is not None:
                try:
                    from .delivery_pipeline import on_pull_request_merged

                    _run_id = ""
                    if branch_name and branch_name.startswith("boss/code/"):
                        _run_id = branch_name.rsplit("/", 1)[-1]
                    result["delivery"] = on_pull_request_merged(
                        c.engine if hasattr(c, "engine") else None,
                        self.settings, project_id=project_id, run_id=_run_id,
                        repo=self.settings.target_github_repo, commit_ref=merge.sha,
                        decision_id=None, actor="release_manager")
                except Exception:  # noqa: BLE001 — delivery must never un-ship a merge
                    pass
            elif delivery_result is not None:
                result["delivery"] = delivery_result

            if branch_name and branch_name.startswith("boss/code/"):
                from ..multirepo import change_sets as _change_sets

                _change_sets.mark_single(c, branch_name.rsplit("/", 1)[-1], "merged")
            from .pr_merge import record_for_pull_request as _record_merge

            try:
                with c.begin_nested():
                    _record_merge(c, project_id, pull_request_url, merge.sha, source="boss",
                                  merged_head_sha=approved_head, decision_id=decision_id)
            except Exception:  # noqa: BLE001 — the merge_result artifact still records it
                pass
            # THE MERGE MOVES ITS WORKFLOW STEP NOW (video 2, laptop run 5): a step waiting on
            # this merge goes on from here, never left for a poll to notice.
            from .workflow_capability_runner import on_merge_landed as _on_merge_landed

            _on_merge_landed(c, project_id, pull_request_url)
            follow_on_decision_id = self._mark_merge_completed(
                c,
                project_id,
                task_id,
                decision_id,
                "release_manager",
                title=title,
                pull_request_url=pull_request_url,
                branch_name=branch_name,
                merged_sha=merge.sha,
            )
            if follow_on_decision_id:
                result["deployment_decision_id"] = follow_on_decision_id
            self.receipts.mark_succeeded(
                c,
                merge_receipt["id"],
                pull_request_url,
                result,
            )
            self.events.emit(
                c,
                project_id,
                "software_factory.pull_request_merged",
                "release_manager",
                "artifact",
                artifact_id,
                {
                    "receipt_id": merge_receipt["id"],
                    "pull_request_url": pull_request_url,
                    "merged_sha": merge.sha,
                    **({"recovered_from": "stale_base"} if recovered_from_stale_base else {}),
                },
            )
        out = {
            "status": "created",
            "artifact_id": artifact_id,
            "receipt_id": merge_receipt["id"],
            "decision_id": decision_id,
            "deployment_decision_id": follow_on_decision_id,
            "pull_request_url": pull_request_url,
            "branch_name": branch_name,
            "merged_sha": merge.sha,
        }
        if recovered_from_stale_base:
            out["recovered_from"] = "stale_base"
        return out

    def create_deployment(
        self,
        connection: Any,
        project_id: str,
        task_id: Optional[str],
        decision_id: str,
        dedupe_key: str,
        merged_sha: str,
        pull_request_url: str,
        title: str,
        branch_name: Optional[str],
        environment: str,
        created_by_job_id: Optional[str] = None,
    ) -> dict:
        if task_id is None:
            task_id = connection.execute(
                sql(
                    """
                    SELECT task_id
                    FROM decisions
                    WHERE id = :decision_id AND project_id = :project_id
                    """
                ),
                {"decision_id": decision_id, "project_id": project_id},
            ).scalar_one_or_none()

        boundary_block = self._block_github_effect_for_data_boundary(
            connection,
            project_id,
            task_id,
            "github.deployment.create",
            "release_manager",
        )
        if boundary_block:
            return boundary_block

        scope = self._scope(connection, project_id)
        deployment_receipt, created = self.receipts.create_or_reuse(
            connection,
            scope["org_id"],
            scope["workspace_id"],
            project_id,
            dedupe_key,
            "github.deployment.create",
            {
                "repository": self.github.repository_full_name,
                "environment": environment,
                "sha": merged_sha,
            },
            {
                "decision_id": decision_id,
                "pull_request_url": pull_request_url,
                "title": title,
                "branch_name": branch_name,
                "environment": environment,
                "merged_sha": merged_sha,
            },
            created_by_job_id=created_by_job_id,
        )
        if not created and deployment_receipt["status"] == "succeeded":
            result = deployment_receipt["result"] or {}
            health_status = result.get("health_verification_status")
            if health_status in {None, "passed", "skipped_unconfigured"}:
                self._mark_deployment_completed(
                    connection,
                    project_id,
                    task_id,
                    decision_id,
                    "release_manager",
                )
            return {
                "status": (
                    "reused"
                    if health_status in {None, "passed", "skipped_unconfigured"}
                    else "blocked"
                ),
                "artifact_id": result.get("artifact_id"),
                "receipt_id": deployment_receipt["id"],
                "decision_id": decision_id,
                "health_decision_id": result.get("health_decision_id"),
                "health_verification_artifact_id": result.get(
                    "health_verification_artifact_id"
                ),
                "health_verification_status": health_status,
                "healthcheck_url": result.get("healthcheck_url"),
                "rollout_id": result.get("rollout_id"),
                "rollout_artifact_id": result.get("rollout_artifact_id"),
                "rollout_status": result.get("rollout_status"),
                "rollout_stage": result.get("rollout_stage"),
                "environment": result.get("environment"),
                "deployment_id": result.get("deployment_id"),
                "deployment_status": result.get("deployment_status"),
                "deployment_url": result.get("deployment_url"),
                "merged_sha": result.get("merged_sha"),
            }

        if environment != self.settings.sandbox_deploy_environment:
            raise ValueError("Deployment environment does not match the configured sandbox target.")
        self._require_approved_effect_decision(
            connection, project_id, decision_id, "review_deployment",
            pull_request_url=pull_request_url,
            merged_sha=merged_sha,
            environment=environment,
        )
        try:
            deployment = self.github.create_deployment(
                merged_sha,
                environment,
                f"BOSS sandbox deployment for {title}",
            )
        except IntegrationConfigurationError as error:
            self.receipts.mark_failed(
                connection, deployment_receipt["id"], {"message": str(error)}
            )
            decision_id_block = self.decisions.create_blocking(
                connection,
                project_id,
                task_id,
                "GitHub integration is not configured",
                # WHAT CLEARS IT (cleared_causes): a GitHub effect that succeeds later.
                {**_failed_effect_cause("github.deployment.create",
                                        repository=_repo_name(self.github),
                                        pull_request_url=pull_request_url),
                 "action": "provide_github_token"},
                {},
                "missing_github_credentials",
            )
            return {
                "status": "blocked",
                "decision_id": decision_id_block,
                "message": str(error),
            }
        except Exception as error:
            self.receipts.mark_failed(
                connection, deployment_receipt["id"], {"message": str(error)}
            )
            self.events.emit(
                connection,
                project_id,
                "software_factory.deployment_failed",
                "release_manager",
                "receipt",
                deployment_receipt["id"],
                {"message": str(error), "environment": environment},
            )
            return {
                "status": "failed",
                "receipt_id": deployment_receipt["id"],
                "message": str(error),
            }

        try:
            healthcheck_url = self._resolve_deployment_healthcheck_url()
            verification: Optional[dict] = None
            health_verification_artifact_id: Optional[str] = None
            health_decision_id: Optional[str] = None
            if healthcheck_url:
                verification = self._verify_deployment_health(healthcheck_url)
                if verification["status"] == "passed":
                    deployment_status = self.github.mark_deployment_success(
                        deployment.id,
                        environment,
                        environment_url=healthcheck_url,
                        description=(
                            f"BOSS recorded sandbox deployment for {title} after "
                            "health verification passed"
                        ),
                    )
                else:
                    deployment_status = self.github.mark_deployment_failure(
                        deployment.id,
                        environment,
                        environment_url=healthcheck_url,
                        description=(
                            f"BOSS recorded sandbox deployment for {title}, but "
                            "post-deploy health verification failed"
                        ),
                    )
            else:
                deployment_status = self.github.mark_deployment_success(
                    deployment.id,
                    environment,
                    description=f"BOSS recorded sandbox deployment for {title}",
                )
                verification = {
                    "status": "skipped_unconfigured",
                    "healthcheck_url": None,
                    "summary": (
                        "Deployment health verification was skipped because "
                        "BOSS_SANDBOX_DEPLOY_HEALTHCHECK_URL is not configured."
                    ),
                    "http_status": None,
                }
        except Exception as error:
            self.receipts.mark_failed(
                connection, deployment_receipt["id"], {"message": str(error)}
            )
            self.events.emit(
                connection,
                project_id,
                "software_factory.deployment_failed",
                "release_manager",
                "receipt",
                deployment_receipt["id"],
                {"message": str(error), "environment": environment},
            )
            return {
                "status": "failed",
                "receipt_id": deployment_receipt["id"],
                "message": str(error),
            }

        artifact_id = create_artifact(
            connection,
            self.settings,
            project_id,
            task_id,
            "deployment_result",
            f"Deployment result for {title}",
            {
                "decision_id": decision_id,
                "pull_request_url": pull_request_url,
                "branch_name": branch_name,
                "environment": environment,
                "merged_sha": merged_sha,
                "deployment_id": deployment.id,
                "deployment_api_url": deployment.url,
                "deployment_status": deployment_status.state,
                "deployment_status_url": deployment_status.url,
                "environment_url": deployment_status.environment_url,
                "health_verification_status": verification["status"],
                "health_verification_summary": verification["summary"],
                "healthcheck_url": verification.get("healthcheck_url"),
                "health_http_status": verification.get("http_status"),
                "health_response_excerpt": verification.get("response_excerpt"),
            },
            created_by_job_id=created_by_job_id,
        )
        if verification["status"] == "failed":
            (
                health_verification_artifact_id,
                health_decision_id,
            ) = self._create_deployment_health_gate(
                connection,
                project_id,
                task_id,
                title=title,
                environment=environment,
                pull_request_url=pull_request_url,
                branch_name=branch_name,
                merged_sha=merged_sha,
                receipt_id=deployment_receipt["id"],
                deployment_id=deployment.id,
                deployment_status_url=deployment_status.url,
                verification=verification,
                created_by_job_id=created_by_job_id,
            )
        rollout = self._record_deployment_rollout(
            connection,
            project_id,
            task_id,
            decision_id=decision_id,
            deployment_receipt_id=deployment_receipt["id"],
            deployment_artifact_id=artifact_id,
            title=title,
            environment=environment,
            pull_request_url=pull_request_url,
            branch_name=branch_name,
            merged_sha=merged_sha,
            deployment_id=deployment.id,
            deployment_status_url=deployment_status.url,
            deployment_state=deployment_status.state,
            verification=verification,
            health_artifact_id=health_verification_artifact_id,
            rollback_decision_id=health_decision_id,
            created_by_job_id=created_by_job_id,
        )
        result = {
            "artifact_id": artifact_id,
            "environment": environment,
            "deployment_id": deployment.id,
            "deployment_status": deployment_status.state,
            "deployment_url": deployment_status.url,
            "merged_sha": merged_sha,
            "health_verification_status": verification["status"],
            "healthcheck_url": verification.get("healthcheck_url"),
            "health_verification_artifact_id": health_verification_artifact_id,
            "health_decision_id": health_decision_id,
            **rollout,
        }
        self.receipts.mark_succeeded(
            connection,
            deployment_receipt["id"],
            deployment_status.url,
            result,
        )
        if verification["status"] in {"passed", "skipped_unconfigured"}:
            self._mark_deployment_completed(
                connection,
                project_id,
                task_id,
                decision_id,
                "release_manager",
            )
            self.events.emit(
                connection,
                project_id,
                "software_factory.deployment_created",
                "release_manager",
                "artifact",
                artifact_id,
                {
                    "receipt_id": deployment_receipt["id"],
                    "environment": environment,
                    "deployment_id": deployment.id,
                    "merged_sha": merged_sha,
                    "health_verification_status": verification["status"],
                },
            )
        return {
            "status": (
                "created"
                if verification["status"] in {"passed", "skipped_unconfigured"}
                else "blocked"
            ),
            "artifact_id": artifact_id,
            "receipt_id": deployment_receipt["id"],
            "decision_id": decision_id,
            "health_decision_id": health_decision_id,
            "health_verification_artifact_id": health_verification_artifact_id,
            "health_verification_status": verification["status"],
            "healthcheck_url": verification.get("healthcheck_url"),
            **rollout,
            "environment": environment,
            "deployment_id": deployment.id,
            "deployment_status": deployment_status.state,
            "deployment_url": deployment_status.url,
            "merged_sha": merged_sha,
        }
