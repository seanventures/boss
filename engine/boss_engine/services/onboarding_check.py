"""CHECK A REPOSITORY'S `.boss/` FILES BEFORE A RUN (BOSSAPP-1593, gap 8).

"Onboard a config file" reads three files from the repository's default branch: the checker
(`.boss/validators.yaml`), its rules (`.boss/rulesets/<name>.yaml`) and the contract tests
(`.boss/contract_tests.yaml`). A mistake in any of them showed only mid-run, if at all: a
validators file that did not parse was logged and the run went on unchecked; a `run` command
the sandbox refuses failed at the checker step; a ruleset name that matched no file silently
gave every finding the tool's own severity.

`check` runs BOSS's OWN readers over the files (the ones a run uses: validators.parse,
rulesets.parse, contract_tests.from_repo / _one_case, sandbox.assert_allowed_executable with this
install's allowlist), and, for a project, its config targets (staging and production present,
no loopback health URL). It never runs the checker and never contacts a target.

Two ways in, one report: `POST /v1/projects/{id}/onboarding/check` with `files` (what
`boss check-onboarding <path>` sends from a working copy) or without (the project's default
branch). Report: ``{ok, source, problems: [{level, file, message, fix}], validators, rulesets,
contract_cases, targets}``; ``ok`` is False when any problem is an ``error``.
"""
from __future__ import annotations

import fnmatch
import shlex
from typing import Any, Iterable, Mapping, Optional

from . import contract_tests as _contract_tests
from . import rulesets as _rulesets
from . import validators as _validators

ERROR, WARNING, NOTE = "error", "warning", "note"
#: What a client may send: the three kinds of `.boss/` file, nothing else.
MAX_FILES = 40
MAX_FILE_BYTES = 256 * 1024
MAX_PATHS = 20000


class OnboardingCheckError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def wanted(path: str) -> bool:
    """A file this check reads: validators, contract tests, or a ruleset directly in its folder."""
    p = str(path or "")
    if p in (_validators.FILE, _contract_tests.REPO_FILE):
        return True
    rest = p[len(_rulesets.DIR) + 1:] if p.startswith(_rulesets.DIR + "/") else ""
    return bool(rest) and "/" not in rest and rest.endswith((".yaml", ".yml"))


def _p(level: str, file: str, message: str, fix: str = "") -> dict:
    return {"level": level, "file": file, "message": message, "fix": fix}


def _repo_paths_in(command: str) -> list[str]:
    """Words of a `run` command that name a file in the repository (`tools/lint.py`,
    `./scripts/check`), never the program, a flag or `{file}`."""
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    out = []
    for w in words[1:]:
        if w.startswith("-") or "{file}" in w or "://" in w or w.startswith("/"):
            continue
        if "/" in w or w.endswith((".py", ".js", ".mjs", ".ts", ".sh", ".rb", ".go", ".jar")):
            out.append(w[2:] if w.startswith("./") else w)
    return out


def _program_problem(command: str, settings: Any) -> Optional[str]:
    from .sandbox import SandboxError, assert_allowed_executable, looks_like_shell

    if looks_like_shell(command):
        return ("it is shell syntax (a pipe, `&&`, a redirect or a variable), and sandbox "
                "commands run without a shell")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return f"it cannot be read as a command ({exc})"
    if not argv:
        return "it is empty"
    try:
        assert_allowed_executable(argv[0], settings)
    except SandboxError as exc:
        return str(exc)
    return None


def check(files: Mapping[str, Optional[str]], *, settings: Any,
          paths: Optional[Iterable[str]] = None, targets: Optional[list[dict]] = None,
          source: str = "files") -> dict:
    """The report for these `.boss/` files (path → text; a missing file is absent or None)."""
    problems: list[dict] = []
    tree = None if paths is None else {str(p) for p in paths}
    have_rulesets = {p.rsplit("/", 1)[-1].rsplit(".", 1)[0]: p for p, t in files.items()
                     if t is not None and p.startswith(_rulesets.DIR + "/")}
    report: dict[str, Any] = {"source": source, "validators": [], "rulesets": [],
                              "contract_cases": 0, "targets": []}

    # ── .boss/validators.yaml ──
    vtext = files.get(_validators.FILE)
    declared: list[dict] = []
    if not vtext:
        problems.append(_p(WARNING, _validators.FILE,
                           "There is no checker: Onboard a config file runs none, and the "
                           "Acceptance Agent says \"Couldn't check: no contract\".",
                           "Add .boss/validators.yaml (docs/community/ONBOARD_PARTNER_CONFIGS.md, "
                           "step 2) and merge it to the default branch."))
    else:
        try:
            declared = _validators.parse(vtext)
        except _validators.ValidatorsError as exc:
            problems.append(_p(ERROR, _validators.FILE, str(exc),
                               "Fix the file; a run stops before the merge until it parses."))
    for v in declared:
        report["validators"].append(v["id"])
        for key in ("run", "fix"):
            cmd = v.get(key)
            if not cmd:
                continue
            why = _program_problem(cmd, settings)
            if why:
                problems.append(_p(
                    ERROR, _validators.FILE, f"validator {v['id']!r}: `{key}` cannot run: {why}",
                    "Start it with a program the sandbox allows (python3, node, go, java, make, "
                    "…) and keep pipes and `&&` in a script; or ask the operator to add the "
                    "program to BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS."))
            for rel in _repo_paths_in(cmd) if tree is not None else ():
                if rel not in tree:
                    problems.append(_p(ERROR, _validators.FILE,
                                       f"validator {v['id']!r}: `{key}` runs {rel}, which is not "
                                       "in the repository.",
                                       "Commit it, or fix the path (relative to the repository "
                                       "root)."))
        if tree is not None and not any(fnmatch.fnmatch(p, g) for p in tree
                                        for g in v["applies_to"]):
            problems.append(_p(NOTE, _validators.FILE,
                               f"validator {v['id']!r} applies to {', '.join(v['applies_to'])}, "
                               "which matches no file in the repository yet.",
                               "Fine when partner files arrive later; otherwise fix the glob."))
        if not v.get("ruleset"):
            problems.append(_p(NOTE, _validators.FILE,
                               f"validator {v['id']!r} names no ruleset: each finding takes the "
                               "checker's own severity, and an agent fixes none by rule.",
                               "Add `ruleset: <name>` and .boss/rulesets/<name>.yaml."))
        elif v["ruleset"] not in have_rulesets:
            problems.append(_p(ERROR, _validators.FILE,
                               f"validator {v['id']!r} names the ruleset {v['ruleset']!r}, and "
                               f"{_rulesets.DIR}/{v['ruleset']}.yaml is not there.",
                               "Add the ruleset file, or fix the name; a run stops before the "
                               "merge until they match."))

    # ── .boss/rulesets/*.yaml ──
    ids = {v["id"] for v in declared}
    for name, path in sorted(have_rulesets.items()):
        try:
            rs = _rulesets.parse(str(files[path]), path=path)
        except _rulesets.RulesetError as exc:
            problems.append(_p(ERROR, path, str(exc), "Fix the file; a run that uses it stops "
                                                       "before the merge until it parses."))
            continue
        report["rulesets"].append({"id": rs["ruleset"], "path": path, "rules": len(rs["rules"]),
                                   "p0": sorted(r for r, x in rs["rules"].items()
                                                if x.get("severity") == "P0")})
        if rs.get("validator") and declared and rs["validator"] not in ids:
            problems.append(_p(WARNING, path,
                               f"it is for the validator {rs['validator']!r}, which "
                               f"{_validators.FILE} does not declare.",
                               "Use the validator's `id`."))
        if rs["ruleset"] != name:
            problems.append(_p(NOTE, path, f"its `ruleset:` is {rs['ruleset']!r} but the file "
                                           f"is named {name!r}; validators find it by the file "
                                           "name.", ""))

    # ── .boss/contract_tests.yaml ──
    ctext = files.get(_contract_tests.REPO_FILE)
    if not ctext:
        problems.append(_p(WARNING, _contract_tests.REPO_FILE,
                           "There are no contract tests: staging is checked by its health URL "
                           "only, and a bad file is never rolled back by a failing case.",
                           "Add .boss/contract_tests.yaml (the guide's step 2)."))
    else:
        try:
            declared_cases = _contract_tests.from_repo(ctext)
        except _contract_tests.CaseError as exc:
            problems.append(_p(ERROR, _contract_tests.REPO_FILE, str(exc), "Fix the file."))
        else:
            shared = declared_cases.get("headers") or {}
            for i, raw in enumerate(declared_cases["cases"]):
                try:
                    _contract_tests._one_case(i, raw, "https://staging.invalid", shared)
                except _contract_tests.CaseError as exc:
                    problems.append(_p(ERROR, _contract_tests.REPO_FILE, str(exc),
                                       "Each case needs a `path` and a valid method and "
                                       "expectation."))
                else:
                    report["contract_cases"] += 1

    # ── this install: the allowlist and the project's config targets ──
    from .sandbox import allowlist_problems

    for said in allowlist_problems(settings):
        problems.append(_p(WARNING, "BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS",
                           f"an entry is ignored: {said}.",
                           "The operator fixes it in .env and runs boss update."))
    if targets is not None:
        problems.extend(_target_problems(targets))
        from .target_reach import safe_url

        report["targets"] = [{"id": t.get("id"), "app_name": t.get("app_name"),
                              "environment": t.get("environment"),
                              "health_url": safe_url(t["health_url"]) if t.get("health_url")
                              else None} for t in targets]

    order = {ERROR: 0, WARNING: 1, NOTE: 2}
    problems.sort(key=lambda x: order.get(x["level"], 3))
    report["problems"] = problems
    report["ok"] = not any(x["level"] == ERROR for x in problems)
    return report


#: The exact environment NAMES the config pipeline looks its targets up by
#: (config_deploy.promote's from_environment/environment, delivery_pipeline.target_for): a key
#: lookup, not "is this production?" — a target named "prod" is not the one the run waits for.
_PIPELINE_ENVIRONMENTS = ("staging", "production")


def _target_problems(targets: list[dict]) -> list[dict]:
    from .target_reach import loopback_problem

    out: list[dict] = []
    envs = {str(t.get("environment") or "") for t in targets}
    where = "Infra › Fleet"
    staging, production = _PIPELINE_ENVIRONMENTS
    if staging not in envs:
        out.append(_p(WARNING, where, "There is no staging config target: the run waits at "
                                      "Staging until one exists.",
                      "Add one: Infra › Fleet › + Add › App target › Config folder, or "
                      "boss targets add config --env staging."))
    if production not in envs:
        out.append(_p(WARNING, where, "There is no production config target: the run waits at "
                                      "Production until one exists.",
                      "Add one the same way, with --env production."))
    for t in targets:
        name = f"{t.get('app_name')} ({t.get('environment')})"
        if not t.get("health_url"):
            out.append(_p(ERROR, where, f"{name} has no health URL.", "Recreate it with one."))
            continue
        said = loopback_problem(t["health_url"], what=f"{name}'s health URL")
        if said:
            out.append(_p(ERROR, where, said, ""))
    return out


# ── reading a project ──────────────────────────────────────────────────────────────────────────

def config_targets(connection: Any, project_id: str) -> list[dict]:
    """The project's active config folder targets: id, app, environment, health URL."""
    from sqlalchemy import text

    from .config_deploy import TARGET_KIND, read_target

    rows = connection.execute(text(
        "SELECT * FROM deployment_targets WHERE project_id = :p AND target_kind = :k "
        "AND COALESCE(status, 'active') <> 'retired'"),
        {"p": project_id, "k": TARGET_KIND}).mappings().all()
    out = []
    for row in rows:
        try:
            t = read_target(dict(row))
        except Exception:  # noqa: BLE001 — a target BOSS cannot read is said as one with no URL
            out.append({"id": row["id"], "app_name": row.get("app_name"),
                        "environment": row.get("environment"), "health_url": None})
            continue
        out.append({"id": t.id, "app_name": t.app_name, "environment": t.environment,
                    "health_url": t.health_url})
    return out


def _project_adapter(connection: Any, settings: Any, project_id: str) -> tuple[Any, str]:
    """(adapter, default branch) for the project's primary repository: its local repository,
    else its GitHub (or GitHub Enterprise Server) binding."""
    from sqlalchemy import text

    from .local_projects import local_binding

    b = local_binding(connection, project_id)
    if b is not None:
        from .local_repo_host import LocalGitAdapter

        adapter = LocalGitAdapter(settings, owner=str(b["owner"]), repo=str(b["name"]),
                                  project_id=project_id)
        return adapter, str(b.get("default_branch") or adapter.default_branch())
    row = connection.execute(text(
        "SELECT id, default_branch FROM github_repository_bindings WHERE project_id = :p "
        "AND status = 'active' AND COALESCE(host, 'github') <> 'local' "
        "ORDER BY (role = 'primary') DESC, created_at LIMIT 1"),
        {"p": project_id}).mappings().first()
    if row is None:
        raise OnboardingCheckError(422, "This project has no repository yet: connect one "
                                        "(Add project › Bring existing code), or check a "
                                        "folder with `boss check-onboarding <path>`.")
    from .change_review import github_adapter_for

    adapter = github_adapter_for(connection, settings, project_id, str(row["id"]))
    branch = str(row.get("default_branch") or "") or adapter.default_branch_sha()[0]
    return adapter, branch


def read_project(connection: Any, settings: Any, project_id: str
                 ) -> tuple[dict[str, Optional[str]], list[str], str]:
    """(files, paths, source) from the project's default branch, as a run reads them."""
    adapter, branch = _project_adapter(connection, settings, project_id)
    try:
        paths = list(adapter.list_paths(branch))[:MAX_PATHS]
    except Exception as exc:  # noqa: BLE001 — said, never a 500
        raise OnboardingCheckError(502, f"BOSS could not list the repository's files on "
                                        f"{branch} ({type(exc).__name__}).") from None
    files: dict[str, Optional[str]] = {}
    for path in [p for p in paths if wanted(p)][:MAX_FILES]:
        try:
            files[path] = adapter.read_text_file(branch, path)
        except Exception:  # noqa: BLE001 — an unreadable file is a missing one
            files[path] = None
    return files, paths, f"the default branch ({branch})"


def check_project(connection: Any, settings: Any, project_id: str, *,
                  files: Optional[Mapping[str, Optional[str]]] = None,
                  paths: Optional[Iterable[str]] = None) -> dict:
    """The route's one call: the given files (a working copy), else the default branch."""
    if files is None:
        got, tree, source = read_project(connection, settings, project_id)
    else:
        bad = [p for p in files if not wanted(p)]
        if bad:
            raise OnboardingCheckError(422, f"Only .boss/validators.yaml, .boss/rulesets/*.yaml "
                                            f"and .boss/contract_tests.yaml are checked (got "
                                            f"{', '.join(sorted(bad)[:3])}).")
        if len(files) > MAX_FILES or any(len(str(t or "")) > MAX_FILE_BYTES
                                         for t in files.values()):
            raise OnboardingCheckError(413, f"At most {MAX_FILES} files of "
                                            f"{MAX_FILE_BYTES // 1024} KB each.")
        got = dict(files)
        tree = None if paths is None else list(paths)[:MAX_PATHS]
        source = "your files"
    return check(got, settings=settings, paths=tree,
                 targets=config_targets(connection, project_id), source=source)
