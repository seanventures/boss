"""Two guards for what builders write (dry run 3, change #19).

1. CONFIG-ONLY CHANGES ADD NO CONTENT-PINNING TESTS. A remediation (input_fidelity: "fix this
   given file") is checked by the repository's validator and contract tests, never by a new test
   that asserts the file's bytes (`lumenpay_remediated_test.go` pinned "the secret is gone",
   `contract_tests_yaml_test.go` pinned the contract file). Such a test freezes one answer into
   the suite: the next person's override then fails "old tests". ``pinning_tests`` names the
   test files a build added that read the remediated file; the build drops them.

2. LESSON IDS NEVER LAND IN CODE. A builder that read "Learned so far" wrote
   `// per kgn_…` into a Go test. A lesson id means nothing in the repository and leaks BOSS's
   memory into the customer's code. ``strip_lesson_ids`` removes ids from the comment part of
   lines a build added; ids already on the branch, and ids in code (a string literal in BOSS's
   own fixtures), are left alone.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Optional

#: Said to every stage of a remediation build (input_fidelity.brief).
CONFIG_ONLY_TESTS_RULE = (
    "- This is a config-only change: it needs NO new test file. Never add or edit a test that "
    "reads, parses or asserts the contents of the file being fixed (or any config file): the "
    "repository's validator and contract tests are its checks, and BOSS removes such a test.")

LESSON_ID_RE = re.compile(r"[ \t]*[(\[]?\bkgn_[0-9a-f]{6,}\b[)\]]?[,;]?")
_COMMENT_RE = re.compile(r"(?<!:)//|(?<![\w/])#|/\*|^\s*\*|(?<![\w-])--(?!-)|<!--")


def strip_lesson_ids(text: str, base: Optional[str] = None) -> str:
    """``text`` with lesson ids removed from the comment part of every line that is not
    already in ``base`` (the file as the branch holds it). Unchanged when there is nothing to
    strip, so the bytes of an untouched file never move."""
    if not isinstance(text, str) or "kgn_" not in text:
        return text
    kept = set((base or "").splitlines())
    out: list[str] = []
    changed = False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if "kgn_" in body and body not in kept:
            m = _COMMENT_RE.search(body)
            if m and LESSON_ID_RE.search(body, m.start()):
                head, tail = body[:m.start()], body[m.start():]
                tail = LESSON_ID_RE.sub("", tail).rstrip()
                new = (head + tail).rstrip() if tail.strip() else head.rstrip()
                line = new + line[len(body):]
                changed = True
        out.append(line)
    return "".join(out) if changed else text


def _names(target: str) -> list[str]:
    p = PurePosixPath(str(target or ""))
    names = [str(p)] if str(p) not in ("", ".") else []
    if p.name and p.name not in names:
        names.append(p.name)
    return names


def pins_target(test_text: Optional[str], target: str) -> bool:
    """Whether a test file reads the remediated file: it names its path or its file name."""
    if not test_text:
        return False
    return any(n and n in test_text for n in _names(target))


def pinning_tests(root: Any, test_files: Iterable[str], contract: Mapping[str, Any], *,
                  preexisting: Iterable[str] = ()) -> list[str]:
    """The test files THIS build added (not in ``preexisting``) that read the remediated file
    (its output, or its input when another path). Never raises."""
    root = Path(root)
    targets = [str(contract.get(k) or "") for k in ("output", "input")]
    before = {str(p) for p in preexisting or []}
    found: list[str] = []
    for rel in test_files or []:
        rel = str(rel)
        if rel in before:
            continue
        try:
            text = (root / rel).read_text(errors="ignore")
        except OSError:
            continue
        if any(t and pins_target(text, t) for t in targets):
            found.append(rel)
    return found


# ── 3. A CONFIG-ONLY CHANGE TAKES THE LEAN PATH ───────────────────────────────────────────────
#
# "Onboard a config file" (wfr_bd86e029, 2026-12-01): a fix of one tenant YAML ran the whole
# pipeline — a write-tests stage, the repository's full Go suite as "the build's own tests" and
# the consistency seat — and ended "New tests fail, Not consistent with the code": the suite
# could not download its modules, and the consistency reviewer read the findings the rules
# reserve for a person as drift. Nothing in that verdict was about the file. A change that is
# only data the repository's validator checks is checked BY THAT VALIDATOR (the input-fidelity
# gate): validate → fix the file → the validator passes. No test authoring, no new-tests gate,
# no consistency seat. Security review, the regression floor and the acceptance check still sit.

#: Files that are data, not code: what a validator (not a test suite) checks.
DATA_SUFFIXES = frozenset({".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf",
                           ".properties", ".xml", ".csv", ".tsv"})

#: Stages and seats a config-only change does not run, with the words the record keeps.
CONFIG_ONLY_WHY = ("not run: a config-only change is checked by the repository's validator, "
                   "not by new tests or a consistency review")
CONFIG_ONLY_SUITE_WHY = ("not applicable: the repository's suite ran no tests on this "
                         "config-only change; the validator is its check")


def config_only_suite_outcome(output: str) -> tuple[str, str]:
    """What a config-only change's FAILED suite that named no failing test actually did, and the
    words for it (PR #436 review: a crashed suite passed as "not applicable"):

      ("no_tests", why)      it ran and collected no tests — not applicable, the validator is
                             the change's check;
      ("could_not_run", why) it could not run HERE (a tool, a module, Go modules, docker
                             missing) — COULDN'T CHECK, said, never a pass;
      ("crashed", why)       anything else (a crash, a timeout, no result at all) — a config
                             file can break the app's own load, so "nothing broke" FAILS."""
    from .acceptance.project_checks import env_failure
    from .review_packet import ran_no_tests

    text = str(output or "")
    if text.strip() and ran_no_tests({"ok": False, "output_tail": text}):
        return "no_tests", CONFIG_ONLY_SUITE_WHY
    why = env_failure({"cmd": "", "exit": 1, "stdout": text, "stderr": ""})
    if why:
        return "could_not_run", (f"couldn't check: the repository's suite could not run here "
                                 f"({why}), so BOSS cannot say nothing broke")
    return "crashed", ("the repository's suite crashed or gave no result on this config-only "
                       "change, with no failing test named: a config file can break the app's "
                       "own load, so this is not a pass")
CONFIG_ONLY_SKIPS = ("write_tests", "check_tests", "consistency_check")
#: The gates those stages feed, skipped with them (the validator's gate decides instead).
CONFIG_ONLY_GATES = ("written_tests_pass", "tests_written_first", "tests_strong_enough",
                     "consistent")


def is_data_file(path: Any, applies_to: Iterable[str] = ()) -> bool:
    """A data/config file: a data suffix, or a path a declared validator applies to."""
    import fnmatch

    rel = str(path or "").strip().lstrip("./")
    if not rel or rel.endswith("/"):
        return False
    if any(fnmatch.fnmatch(rel, str(g)) for g in applies_to or ()):
        return True
    return PurePosixPath(rel).suffix.lower() in DATA_SUFFIXES


def _declared_globs(root: Any) -> list[str]:
    if root is None:
        return []
    try:
        from . import validators as _validators

        return [g for v in _validators.load(root) for g in v.get("applies_to") or []]
    except Exception:  # noqa: BLE001 — a broken declaration narrows nothing
        return []


def config_only(contract: Optional[Mapping[str, Any]], changed: Optional[Iterable[str]] = None,
                *, root: Any = None) -> bool:
    """Is this build a CONFIG-ONLY change: a remediation (``contract``, input_fidelity) whose
    validator has a check to run, and whose files — ``changed`` when known (the real diff),
    else the file it fixes — are all data files? Decided from the contract and file kinds,
    never from what the file is about."""
    if not isinstance(contract, Mapping):
        return False
    validator = contract.get("validator")
    if not isinstance(validator, Mapping) or not str(validator.get("check") or "").strip():
        return False
    paths = [str(p) for p in (changed if changed is not None else
                              [contract.get("output") or contract.get("input")]) if p]
    if not paths:
        return False
    globs = _declared_globs(root)
    return all(is_data_file(p, globs) for p in paths)
