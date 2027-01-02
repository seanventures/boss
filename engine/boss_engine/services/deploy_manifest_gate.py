"""A boss.deploy.yaml the build writes is one the deploy accepts — judged in the build, not at deploy.

A Python web app's build wrote its boss.deploy.yaml as two lines, `metrics: {path: /metrics}` and
`health: /` (a second app: `health: /health` beside the same `metrics:`). Every gate passed and the
pull request merged; Infra › Deploy then refused it: "version must be 1 (found None)". The
observability standard told the builder to ADD `metrics:` to the app's manifest, nothing told it a
manifest is a whole document, and nothing in the build read the file the way the deploy does. So
every app built that way merged undeployable.

This gate (`GATE`, a floor gate: it blocks at every bar, gets a fix round with its words as the
brief, and opens a DRAFT PR with its checks failing when that round cannot close it) parses every
boss.deploy.yaml the pull request adds or changes with THE deploy's own validator
(app_deploy_manifest.load_manifest), so the build and the deploy cannot disagree about what a
valid manifest is. A manifest the change does not touch is not this build's to judge.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Optional

from .app_deploy_manifest import DEFAULT_MANIFEST_PATH, ManifestError, load_manifest

#: The gate (quality_bar._BLOCKS / FLOOR, factory_view labels, plain words).
GATE = "deploy_manifest_valid"

#: The smallest manifest the deploy accepts, quoted to the fix round.
MINIMAL_MANIFEST = (
    "version: 1\n"
    "name: <the app's short name, lower-case-with-dashes>\n"
    "kind: commands\n"
    "install: [<install dependencies and start the app in the background on $PORT>]\n"
    "health: [{url: \"{target.public_url}/health\", expect: 200}]\n"
    "metrics: {path: /metrics}\n")


def manifests_changed(paths: Optional[Iterable[Any]]) -> list[str]:
    """The boss.deploy.yaml files among `paths` (repository-relative), once each, in order."""
    out: list[str] = []
    for raw in paths or ():
        p = str(raw or "").strip().replace("\\", "/").removeprefix("./").lstrip("/")
        if not p or ".." in PurePosixPath(p).parts:
            continue
        if PurePosixPath(p).name == DEFAULT_MANIFEST_PATH and p not in out:
            out.append(p)
    return out


def check(root: Any, paths: Optional[Iterable[Any]]) -> dict:
    """{ok, checked, invalid: [{path, error}], words} for the manifests the change touches, read
    from the tree at `root` exactly as the deploy reads them. A manifest the change deleted is
    not on the tree and is not judged."""
    base = Path(str(root))
    checked: list[str] = []
    invalid: list[dict[str, str]] = []
    for rel in manifests_changed(paths):
        fp = base / rel
        if not fp.is_file():
            continue
        checked.append(rel)
        try:
            load_manifest(fp)
        except ManifestError as exc:
            invalid.append({"path": rel, "error": str(exc)[:600]})
        except (OSError, UnicodeDecodeError) as exc:
            invalid.append({"path": rel, "error": f"could not be read: {exc}"[:600]})
    rec: dict[str, Any] = {"ok": not invalid, "checked": checked, "invalid": invalid}
    rec["words"] = words(rec)
    return rec


def words(record: Optional[Mapping[str, Any]]) -> str:
    """"helpdesk/boss.deploy.yaml: version must be 1 (found None); ..." or ""."""
    return "; ".join(f"{i.get('path')}: {i.get('error')}"
                     for i in (record or {}).get("invalid") or ())


def repair_brief(record: Optional[Mapping[str, Any]]) -> str:
    """What the fix round (and a follow-up) is told when the gate fails. Binding, not optional."""
    rec = record or {}
    if not rec.get("invalid"):
        return ""
    lines = "\n".join(f"- {i.get('path')}: {i.get('error')}" for i in rec["invalid"])
    return ("BOSS.DEPLOY.YAML IS NOT VALID — the deploy refuses it with exactly these errors:\n"
            f"{lines}\n"
            "A boss.deploy.yaml is a WHOLE manifest, never a fragment holding only `metrics:` or "
            "`health:`. Rewrite each one so it parses, keeping what it already declares. The "
            "smallest valid one:\n" + MINIMAL_MANIFEST
            + "Health checks are URLs ({target.public_url}/<route> or http://127.0.0.1:<port>/...), "
            "never a bare path; `metrics.path` is a path only.")


def fix_line(path: str, error: Any) -> str:
    """The deploy refusal's action in one line: what to change in `path`, so the person (or the
    Fix with BOSS build) knows the fix without reading the validator. A missing `version`,
    `name` or `install` means the file is a fragment, so the whole smallest manifest is named."""
    text = str(error or "")
    if any(k in text for k in ("version must be 1", "name '' must", "install must list")):
        return (f"{path} must be a whole manifest, not a fragment: add `version: 1`, a `name` "
                "and `install` steps (and health as URLs like {target.public_url}/health), keep "
                "what it declares, then deploy again.")
    return f"Fix {path} in the repository ({text[:160]}) and deploy again."


__all__ = ["GATE", "MINIMAL_MANIFEST", "check", "fix_line", "manifests_changed",
           "repair_brief", "words"]
