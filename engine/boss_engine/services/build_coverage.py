"""THE APPROVED PLAN IS THE SCOPE: every planned package is built, every removal is made (G20, G27).

plan_coverage checks a PLAN against its brief before code is written. This checks the BUILT TREE
against the plan before the pull request opens.

G20 (marquee-retail Stage A, crun_f71f0544): the approved plan listed four packages, `apps/web`
and `packages/shared-types` among them. The build reached its pull request with `apps/api`
alone, and two "checks failing" follow-ups, each steered to build `apps/web` first, fixed API
findings only — the last wrote "apps/web and packages/shared-types remain absent" into its change
notes. Nothing compared what was planned with what was built, so the PR read like the whole
change.

G27 (crun_637ebb93): a fix note said to remove a stray `package-lock.json`, and BOSS read the
lockfile as the INPUT of a dependency remediation (state.remediation.input), timed out at 90
minutes and pushed nothing. A file-removal line is an instruction to delete that file — nothing
more.

So, at the gate before the pull request (`GATE`, a floor gate: it blocks at every bar, gets a
fix round with its words as the brief, and opens a DRAFT PR with its checks failing — "missing:
apps/web" first — when that round cannot close it; the follow-up then carries the same words):

  * `planned_components` — the monorepo packages the plan names (`apps/web`, `packages/x`), from
    its WORK PACKAGES and its prose, carried on `finalize_ctx.planned_components` to every retry,
    follow-up and extend of the lineage (code_task_service.start_code_task);
  * `removal_targets` — the files a brief or note says to remove/delete/untrack;
  * `check` — on the whole tree the branch now holds: a planned package with no files is
    MISSING, a file told to be removed that is still there is STILL PRESENT.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Optional

#: The gate (quality_bar._BLOCKS / FLOOR, factory_view labels, plain words).
GATE = "plan_complete"
#: finalize_ctx key carried across the lineage.
KEY = "planned_components"
#: finalize_ctx key: the files a person said to remove, carried across the lineage.
REMOVALS_KEY = "instructed_removals"
#: Where a monorepo keeps its packages (app_root._GROUP_DIRS plus libs).
GROUP_DIRS = ("apps", "packages", "services", "libs")
_SKIP = frozenset({"node_modules", ".git", "dist", "build", ".next", "__pycache__", ".turbo"})
_PLACEHOLDERS = frozenset({"x", "y", "foo", "bar", "example", "name", "my-app", "your-app"})

_COMPONENT_RE = re.compile(
    r"(?<![\w./-])((?:apps|packages|services|libs)/[A-Za-z0-9@][A-Za-z0-9._-]*[A-Za-z0-9])"
    r"(?![\w-])")
#: A removal verb, then (on the same line) the files it names.
_REMOVAL_RE = re.compile(
    r"\b(?:remove|delete|untrack|git\s+rm(?:\s+--cached)?|get\s+rid\s+of)\b(?P<what>[^\n;]{0,200})",
    re.I)
_FILE_RE = re.compile(r"(?:\.?/)?[\w@.][\w@./-]*\.[A-Za-z][A-Za-z0-9]{0,7}")
#: A clause after which the line stops naming files to remove.
_STOP_RE = re.compile(r"\b(?:and\s+(?:then\s+)?(?:add|create|write|keep|update|fix|build)|then|but|"
                      r"instead|from\s+the\s+(?:code|function|component))\b", re.I)


def _clean(path: Any) -> str:
    p = str(path or "").strip().strip("`'\"").replace("\\", "/")
    if p.startswith("./"):
        p = p[2:]
    return p.rstrip("/.,:)")


_BUILD_WORDS = re.compile(r"\b(?:create|creates|add|adds|build|builds|scaffold|implement|new|"
                         r"set\s+up|package|packages|app|workspace|owns|contains)\b", re.I)
_NOT_BUILT = re.compile(r"\b(?:don'?t|do\s+not|never|leave|leaves|untouched|unchanged|"
                        r"existing|already|out\s+of\s+scope|later|future|optional|"
                        r"remove|removes|delete|deletes|drop|drops|retire|retires|rename|"
                        r"renames|untrack)\b", re.I)


def components_in_text(text: Any) -> list[str]:
    """The `apps/x`, `packages/y`… a plan says it BUILDS, in order: a line that names one with
    a build word ("apps/web — the Next.js storefront, new package") and no word that leaves it
    alone ("existing", "do not touch", "later"). Globs and placeholders are dropped."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        if not _BUILD_WORDS.search(line) or _NOT_BUILT.search(line):
            continue
        for m in _COMPONENT_RE.finditer(line):
            c = _clean(m.group(1))
            parts = c.split("/")
            if len(parts) < 2 or parts[1].lower() in _PLACEHOLDERS:
                continue
            c = "/".join(parts[:2])
            if c not in out:
                out.append(c)
    return out


def components_in_packages(packages_text: Any) -> list[str]:
    """The components the design's WORK PACKAGES own (`apps/web/**` -> `apps/web`).

    A partition in JSON (parallel_build.parse_packages) names them by its `owns` globs. A
    WORK PACKAGES section written as a list ("- apps/web: the Next.js storefront") is the same
    scope in prose: every package it names is one the build makes, so no build word is needed
    there (components_in_text needs one for the plan's free prose). Missing this shape, the
    complex-app gate's plan named apps/web, nothing was built there, and plan_complete never
    ran (G20)."""
    if not packages_text:
        return []
    try:
        from .parallel_build import parse_packages

        packages = parse_packages(str(packages_text))
    except Exception:  # noqa: BLE001 — an unreadable partition names nothing
        packages = []
    if not packages:
        return _components_in_package_lines(packages_text)
    out: list[str] = []
    for pkg in packages:
        for g in list(pkg.owns):
            parts = PurePosixPath(_clean(g)).parts
            if len(parts) >= 2 and parts[0] in GROUP_DIRS and not any(
                    ch in parts[1] for ch in "*?["):
                c = f"{parts[0]}/{parts[1]}"
                if c not in out:
                    out.append(c)
    return out


def _components_in_package_lines(text: Any) -> list[str]:
    """The packages a list-form WORK PACKAGES section names, one per line it leads with."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        if _NOT_BUILT.search(line):
            continue
        for m in _COMPONENT_RE.finditer(line):
            parts = _clean(m.group(1)).split("/")
            if len(parts) < 2 or parts[1].lower() in _PLACEHOLDERS:
                continue
            c = "/".join(parts[:2])
            if c not in out:
                out.append(c)
    return out


def planned_components(design: Optional[Mapping[str, Any]] = None, *,
                       carried: Iterable[str] = (), extra_text: Any = "") -> list[str]:
    """Every component the approved plan names: carried ones first, then the design's work
    packages, then its plan prose (and `extra_text`, a parent's plan)."""
    out: list[str] = []
    d = design if isinstance(design, Mapping) else {}
    for c in ([_clean(x) for x in (carried or ())]
              + components_in_packages(d.get("packages"))
              + components_in_text(d.get("plan"))
              + components_in_text(extra_text)):
        if c and c not in out:
            out.append(c)
    return out[:20]


#: What may stand between the verb and the files it removes ("remove the stray, committed
#: `package-lock.json` and `boss.preview.app` files"). Any other word ends the list, so "remove
#: the debug log in server.ts" names no file: that is an edit of server.ts, not its removal.
_FILLER = frozenset({"the", "a", "an", "stray", "strays", "file", "files", "generated",
                     "committed", "tracked", "untracked", "extra", "leftover", "unused", "both",
                     "and", "plus", "also", "or", "these", "this", "that", "those", "root",
                     "top-level", "lock", "lockfile", "from", "repo", "repository", "branch",
                     "git", "it", "them", "entirely", "completely", "fully", "same"})
_TOKEN_RE = re.compile(r"`[^`\n]+`|[^\s,`]+")


def _is_file_token(tok: str) -> Optional[str]:
    p = _clean(tok)
    if not p or p.startswith("/") or ".." in PurePosixPath(p).parts or re.fullmatch(r"[\d.]+", p):
        return None
    return p if _FILE_RE.fullmatch(p) else None


def removal_targets(text: Any) -> list[str]:
    """The files a brief or note says to remove, delete, untrack or get rid of, in order: the
    verb's direct objects only (see _FILLER)."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        for m in _REMOVAL_RE.finditer(line):
            what = _STOP_RE.split(m.group("what") or "", maxsplit=1)[0]
            for tok in _TOKEN_RE.findall(what):
                word = tok.strip("`'\"()[]:").rstrip(".,")
                f = _is_file_token(word)
                if f:
                    if f not in out:
                        out.append(f)
                    continue
                if word.lower() in _FILLER or not word:
                    continue
                break
    return out[:20]


def _has_files(d: Path) -> bool:
    if not d.is_dir():
        return False
    stack = [d]
    while stack:
        cur = stack.pop()
        try:
            entries = list(cur.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.name in _SKIP:
                continue
            if e.is_file():
                return True
            if e.is_dir():
                stack.append(e)
    return False


def check(root: Any, components: Iterable[str] = (), removals: Iterable[str] = ()) -> dict:
    """{ok, missing, still_present, words} for the tree at `root` (the branch as it now is)."""
    base = Path(root)
    components = [c for c in components if c]
    removals = [r for r in removals if r]
    missing = [c for c in components if not _has_files(base / c)]
    still = [r for r in removals if (base / r).exists()]
    rec = {"ok": not missing and not still, "missing": missing, "still_present": still,
           "planned": components, "removals": removals}
    rec["words"] = words(rec)
    return rec


def words(record: Optional[Mapping[str, Any]]) -> str:
    """"missing: apps/web, packages/shared-types; still present: package-lock.json" or ""."""
    rec = record or {}
    bits = []
    if rec.get("missing"):
        bits.append("missing: " + ", ".join(str(x) for x in rec["missing"]))
    if rec.get("still_present"):
        bits.append("still present (told to remove): "
                    + ", ".join(str(x) for x in rec["still_present"]))
    return "; ".join(bits)


def removal_rule(paths: Iterable[str]) -> str:
    """The instruction every stage reads when the brief says to remove files (G27)."""
    paths = [str(p) for p in paths if p]
    if not paths:
        return ""
    return ("FILES TO REMOVE — do exactly this and nothing more: delete "
            + ", ".join(f"`{p}`" for p in paths)
            + " from the repository (git rm; add it to .gitignore if it is generated). This is "
            "NOT a dependency or lockfile fix: do not regenerate, edit or repair the file.")


def repair_brief(record: Optional[Mapping[str, Any]]) -> str:
    """What the fix round (and a follow-up) is told when the gate fails. Binding, not optional."""
    rec = record or {}
    out = []
    if rec.get("missing"):
        out.append("PLANNED PACKAGES NOT BUILT (the approved plan lists them; building them IS "
                   "in scope for this round — never defer them as out of scope): "
                   + ", ".join(rec["missing"]) + ". Create each one with real code and tests "
                   "as the plan describes, before anything else.")
    if rec.get("still_present"):
        out.append(removal_rule(rec["still_present"]))
    return "\n".join(out)


__all__ = ["GATE", "GROUP_DIRS", "KEY", "REMOVALS_KEY", "check", "components_in_packages",
           "components_in_text", "planned_components", "removal_rule", "removal_targets",
           "repair_brief", "words"]
