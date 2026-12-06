"""DOES A STANDARD WORKFLOW FIT THIS BRIEF? (BOSSAPP-1570, docs/design/DYNAMIC_WORKFLOW_DESIGN.md §1.1)

Helm's Add project turn (project_experience.add_project._understand_words) already reads the
person's words and picks a workflow. In the SAME turn — no extra model call — it now scores the
three offered workflows that fit best: `fit = [{key, score 0-100, missing[], because}]`.

The model only scores. CODE decides what the score means (`fit_verdict`), because models are
poorly calibrated on their own scores and a verdict field invites them to agree with themselves:

  reuse   best score >= reuse threshold (80) and nothing is missing
  fork    best score >= fork threshold (55), 1-2 things missing, and each one is in the palette
          (a capability, a custom step or a skill this project has): one added step fixes it
  design  otherwise — "nothing fits"

Fork and design (T8 the design meeting, T9 its approval; epic BOSSAPP-1563) are not built yet. Until they are, the
verdict is recorded and BOSS runs the closest standard workflow, with a note saying so. With the
`dynamic_workflow_design` switch off, the verdict is still recorded but nothing but the closest
standard is ever offered. Nothing here can stop a project being created.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

#: The verdicts, in order of how much of a standard workflow is kept.
REUSE, FORK, DESIGN = "reuse", "fork", "design"
VERDICTS = (REUSE, FORK, DESIGN)

#: The defaults (project_settings knobs override them; config.Settings is the deployment's).
REUSE_THRESHOLD = 80
FORK_THRESHOLD = 55
#: Fork only when this few things are missing: more is a different workflow, not an edit.
FORK_MAX_MISSING = 2
#: How many candidates Helm scores, and how many missing items each may name.
TOP = 3
MAX_MISSING = 4

#: The settings keys (project_settings.KNOBS) this module reads.
SWITCH_KEY = "dynamic_workflow_design"
REUSE_KEY = "workflow_fit_reuse_threshold"
FORK_KEY = "workflow_fit_fork_threshold"

#: What the person reads for the best score: a word, never a number (design §1.1).
FITS_WELL, FITS_WITH_CHANGES, DOES_NOT_FIT = "Fits well", "Fits with changes", "Doesn't fit"

#: The schema field the Helm turn answers (add_project.BRIEF_ARGUMENTS["fit"]).
FIT_ARGUMENT: dict[str, Any] = {
    "type": "array",
    "description": (
        "the 3 offered workflows that fit best, best first: objects {key, score, missing, "
        "because}. key: an offered workflow key. score: 0-100 (rubric in the rules). missing: "
        "at most 4 capabilities the brief needs that this workflow has no step for, each named "
        "as an offered palette key when one exists, else a short snake_case name. because: one "
        "sentence quoting the brief's words that decided it"),
}

#: The rubric added to Helm's rules, so a score means the same thing on every engine.
RUBRIC = (
    " Score `fit` against each offered workflow's objective and capabilities: 90-100 every "
    "must-have maps to a step the workflow already has; 70-89 it fits, but one or two "
    "capabilities would need a step added; 40-69 the shape is roughly right but the work is a "
    "different kind; below 40 wrong kind of work. List in `missing` only what the brief needs "
    "and the workflow has no step for.")


def _key(value: Any) -> str:
    """A capability name as a key: lower snake_case, so 'Security review' finds security_review."""
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")[:80]


def _score(value: Any) -> Optional[int]:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, number))


def shape_fit(raw: Any, offered: Iterable[str]) -> list[dict[str, Any]]:
    """Helm's `fit` as the top 3 over OFFERED keys only, best score first: {key, score, missing,
    because}. An unknown key, a repeat or an entry with no score is dropped; never raises."""
    known = {str(k) for k in offered}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip()
        score = _score(item.get("score"))
        if key not in known or key in seen or score is None:
            continue
        seen.add(key)
        missing_raw = item.get("missing")
        if isinstance(missing_raw, str):
            missing_raw = [m for m in re.split(r"[,;\n]", missing_raw)]
        missing = []
        for m in missing_raw if isinstance(missing_raw, (list, tuple)) else []:
            name = " ".join(str(m or "").split())[:80]
            if name and name not in missing:
                missing.append(name)
        out.append({"key": key, "score": score, "missing": missing[:MAX_MISSING],
                    "because": " ".join(str(item.get("because") or "").split())[:200]})
    # Stable: equal scores keep the model's order.
    out.sort(key=lambda f: -f["score"])
    return out[:TOP]


def label_for(verdict: str) -> str:
    """The word the person reads for the verdict, never a number (design §1.1). By verdict, not
    by score band: a score of 84 with a step missing is a fork, and "Fits well" would lie."""
    return {REUSE: FITS_WELL, FORK: FITS_WITH_CHANGES}.get(verdict, DOES_NOT_FIT)


def fit_verdict(fit: Sequence[Mapping[str, Any]], *, reuse_threshold: int = REUSE_THRESHOLD,
                fork_threshold: int = FORK_THRESHOLD,
                in_palette: Callable[[str], bool] = lambda _m: False) -> dict[str, Any]:
    """THE DECISION, in code: {verdict, best, score, missing, unaddable}.

    `fit` is shape_fit's list (best first). No usable fit is a reuse of whatever was picked (the
    model's or the default), so a turn that omitted `fit` behaves exactly as before. Fork needs
    every missing item to be something a single added step can do (`in_palette`); one that
    names nothing BOSS has makes it a design, because a fork would be dishonest."""
    if not fit:
        return {"verdict": REUSE, "best": None, "score": None, "missing": [], "unaddable": []}
    best = fit[0]
    score = int(best.get("score") or 0)
    missing = [str(m) for m in best.get("missing") or []]
    unaddable = [m for m in missing if not in_palette(m)]
    if score >= reuse_threshold and not missing:
        verdict = REUSE
    elif score >= fork_threshold and 1 <= len(missing) <= FORK_MAX_MISSING and not unaddable:
        verdict = FORK
    else:
        verdict = DESIGN
    return {"verdict": verdict, "best": best.get("key"), "score": score, "missing": missing,
            "unaddable": unaddable}


def palette_matcher(keys: Iterable[str]) -> Callable[[str], bool]:
    """Whether a missing item names something in the palette (capability, custom step, skill),
    compared as snake_case keys so 'Security review' and 'security-review' both match."""
    known = {_key(k) for k in keys if _key(k)}

    def match(item: str) -> bool:
        return _key(item) in known

    return match


def palette_keys(connection: Any, project_id: str, settings: Any = None) -> set[str]:
    """Every key a single added step could use here: the capability palette (the same one
    workflow_drafting.draft_from_description offers), this project's enabled custom steps and its
    skills. A part that cannot be read is left out (a fork then reads as a design, never the
    other way round)."""
    from . import workflow_capabilities

    keys = {str(c["key"]) for c in workflow_capabilities.palette()}
    if connection is None or not project_id:
        return keys
    try:
        from . import workflow_custom_steps

        with connection.begin_nested():
            keys |= {str(s.get("step_key") or s.get("key")) for s in
                     workflow_custom_steps.list_steps(connection, project_id) if s.get("enabled")}
    except Exception:  # noqa: BLE001 — fewer keys only makes the verdict stricter
        pass
    try:
        from . import skill_catalogue

        with connection.begin_nested():
            keys |= {str(k) for k, e in skill_catalogue.entries(
                connection, project_id, settings=settings).items() if e.get("source") != "registered"}
    except Exception:  # noqa: BLE001
        pass
    return {k for k in keys if k and k != "None"}


def thresholds_for(connection: Any, project_id: Optional[str], settings: Any) -> dict[str, Any]:
    """{enabled, reuse, fork}: the switch and thresholds as this project has them (project
    setting, else the org's, else the deployment's). Unreadable: the defaults, switch on."""
    from . import project_settings

    def read(key: str, default: int) -> int:
        try:
            if connection is not None:
                value = project_settings.effective(connection, project_id, settings, key)
            else:
                value = getattr(settings, project_settings.KNOBS[key]["attr"], None)
        except Exception:  # noqa: BLE001
            value = None
        try:
            return int(value) if value not in (None, "") else default
        except (TypeError, ValueError):
            return default

    reuse = max(0, min(100, read(REUSE_KEY, REUSE_THRESHOLD)))
    fork = max(0, min(100, read(FORK_KEY, FORK_THRESHOLD)))
    # A fork threshold above the reuse one would make "fits with changes" impossible to reach
    # and the words lie; the fork threshold is capped at the reuse one.
    return {"enabled": bool(read(SWITCH_KEY, 1)), "reuse": reuse, "fork": min(fork, reuse)}


def note_for(verdict: str, *, enabled: bool, runs: Optional[str], names: Mapping[str, str]
             ) -> Optional[str]:
    """The one line the person reads when the closest standard runs instead of a fork/design."""
    if verdict == REUSE:
        return None
    name = names.get(runs or "", runs or "the default workflow")
    if not enabled:
        return (f"No standard workflow fits this well. Dynamic workflow design is off, so BOSS "
                f"runs {name}, the closest standard workflow.")
    what = ("Adding the missing steps to a copy" if verdict == FORK else
            "Designing a workflow for this")
    return (f"{what} is coming once the workflow design meeting lands. For now "
            f"BOSS runs {name}, the closest standard workflow.")


def record(fit: Sequence[Mapping[str, Any]], decided: Mapping[str, Any], *,
           thresholds: Mapping[str, Any], runs: Optional[str],
           names: Mapping[str, str]) -> dict[str, Any]:
    """What is kept on the project's seed and the run: the top 3, the verdict, the word, what
    actually runs, and the note. `runs` is the workflow that starts (today: the closest
    standard, whatever the verdict)."""
    verdict = str(decided.get("verdict") or REUSE)
    return {
        "top": [dict(f) for f in fit][:TOP],
        "verdict": verdict,
        "best": decided.get("best"),
        "score": decided.get("score"),
        # No usable fit is a reuse of the pick with no score: no word to show.
        "label": label_for(verdict) if decided.get("score") is not None else None,
        "missing": list(decided.get("missing") or []),
        "unaddable": list(decided.get("unaddable") or []),
        # What starts. Fork and design are not built yet (T8/T9): the closest standard runs.
        "runs": runs,
        "outcome": REUSE,
        "switch": bool(thresholds.get("enabled")),
        "thresholds": {"reuse": thresholds.get("reuse"), "fork": thresholds.get("fork")},
        "note": note_for(verdict, enabled=bool(thresholds.get("enabled")), runs=runs, names=names),
    }


def clean_record(value: Any, offered: Optional[Iterable[str]] = None) -> Optional[dict[str, Any]]:
    """A fit record that came back from the console (Create and start): bounded and typed, so
    a client can never write an arbitrary blob onto the seed or the run. None when unusable."""
    if not isinstance(value, Mapping):
        return None
    keys = set(offered) if offered is not None else None
    top_raw = value.get("top") if isinstance(value.get("top"), list) else []
    top = shape_fit(top_raw, keys if keys is not None else
                    [str(t.get("key")) for t in top_raw if isinstance(t, Mapping)])
    verdict = str(value.get("verdict") or "")
    if verdict not in VERDICTS:
        return None

    def words(v: Any, n: int) -> Optional[str]:
        said = " ".join(str(v or "").split())[:n]
        return said or None

    def names(v: Any) -> list[str]:
        return [w for w in (words(x, 80) for x in (v if isinstance(v, list) else [])) if w][:MAX_MISSING]

    th = value.get("thresholds") if isinstance(value.get("thresholds"), Mapping) else {}
    return {"top": top, "verdict": verdict, "best": words(value.get("best"), 120),
            "score": _score(value.get("score")), "label": words(value.get("label"), 40),
            "missing": names(value.get("missing")), "unaddable": names(value.get("unaddable")),
            "runs": words(value.get("runs"), 120), "outcome": REUSE,
            "switch": bool(value.get("switch")),
            "thresholds": {"reuse": _score(th.get("reuse")), "fork": _score(th.get("fork"))},
            "note": words(value.get("note"), 300)}


def step_capabilities(spec: Mapping[str, Any]) -> list[str]:
    """A workflow's steps as capability keys, in order (what the fit check scores against): a
    capability step's capability, a custom step's key, an agent step's skills; any other step
    (a task, BOSS's own code) by its id."""
    out: list[str] = []
    for step in spec.get("steps") or [] if isinstance(spec, Mapping) else []:
        if not isinstance(step, Mapping):
            continue
        binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
        found = [binding.get("capability"), binding.get("custom_step"), step.get("custom_step")]
        found += list(binding.get("skills") or []) if isinstance(binding.get("skills"), list) else []
        if not any(found):
            # A task or code step with no capability: its id says what it does.
            found = [step.get("id")]
        for k in found:
            k = str(k or "").strip()
            if k and k not in out:
                out.append(k)
    return out


__all__ = ["DESIGN", "FIT_ARGUMENT", "FORK", "REUSE", "RUBRIC", "clean_record", "fit_verdict",
           "label_for", "note_for", "palette_keys", "palette_matcher", "record", "shape_fit",
           "step_capabilities", "thresholds_for"]
