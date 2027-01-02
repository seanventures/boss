"""A pull request's description, generated from what the run recorded — never agent chat.

PR #223's description opened with "Governed pipeline: tests by qa, impl by SE, adversarial
review SURVIVED" (the review had seen nothing) and then pasted the implementer's closing remark:
"The repo is clean (no uncommitted changes) and no leftover server process concerns since it was
killed." A reviewer opening the PR learned nothing about the change from either.

The description now says, from the run's own records: what changed, how it was tested, which
checks passed and failed, how the review went round by round, and where to look in BOSS.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Optional

from . import seat_policy as _seat_policy
from .pr_review_post import SEAT_LABELS, VERDICT_WORDS

_GATE_WORDS = {
    "code_written": "Code written", "written_tests_pass": "New tests pass",
    "existing_tests_intact": "Old tests pass", "tests_written_first": "Tests came first",
    "coder_did_not_edit_tests": "Tests untouched", "tests_strong_enough": "Tests catch bugs",
    "brief_tests_written": "Named tests written",
    "code_review_passed": "Review passed", "security_clean": "Security clean",
    "consistent": "Consistent", "nothing_broke": "Nothing broke", "app_serves": "App starts",
    "web_package_honest": "Package honest", "template_tests": "Template tests",
    "no_committed_secrets": "No secrets", "acceptance_met": "Must-haves met",
    "input_fidelity": "Derived from input", "stayed_in_app": "Stayed in app",
    "plan_complete": "Plan complete",
    "deploy_manifest_valid": "Deploy manifest valid",
}


def _gate(name: str) -> str:
    return _GATE_WORDS.get(name) or name.replace("_", " ").capitalize()


def _changed(paths: list[str]) -> list[str]:
    top = Counter((p.split("/", 1)[0] + "/") if "/" in p else p for p in paths)
    lines = [f"- `{k}` — {v} file{'s' if v != 1 else ''}" for k, v in top.most_common(12)]
    if len(top) > 12:
        lines.append(f"- … and {len(top) - 12} more places")
    return lines


def render(*, title: str, evidence: dict, gates: dict, paths: Iterable[str] = (),
           additions: Optional[int] = None, deletions: Optional[int] = None,
           rounds: Iterable[dict] = (), comments: Iterable[dict] = (),
           deferred: Iterable[dict] = (), build_url: str = "", run_id: str = "",
           quality_gate_id: str = "", baseline: Optional[dict] = None,
           assumptions: Optional[Iterable[str]] = None,
           host_kind: str = "local", head_sha: str = "",
           test_report_artifact_id: str = "", download_url: str = "",
           check_run_url: str = "", test_evidence_record: Optional[dict] = None) -> str:
    """The description. Every line comes from a record; nothing is written by a model."""
    docs = evidence.get("documentation_review") or {}
    if docs:
        paths = docs["submitted_paths"]
        additions = deletions = None
    paths = sorted({str(p) for p in paths if p})
    rounds = [r for r in rounds if isinstance(r, dict)]
    out = [f"## {title}".strip(), ""]
    # What changed.
    size = (f" (+{int(additions or 0)} −{int(deletions or 0)})"
            if additions is not None or deletions is not None else "")
    out.append(f"### What changed\n{len(paths)} file{'s' if len(paths) != 1 else ''}{size}.")
    out += _changed(paths)
    tests = [str(p) for p in (evidence.get("test_files") or []) if p]
    if tests:
        out.append(f"- Tests: {len(tests)} file{'s' if len(tests) != 1 else ''}")
    # Tests.
    out += ["", "### Tests"]
    # The run records its commands as `tests` (a list of {command, ok, exit_code}) and the last
    # one as `test_command`; reading only `test_commands`/`test_cmd` said "No test command was
    # recorded" over a run whose build, typecheck, lint and e2e had all passed.
    cmds = next((v for v in (evidence.get("test_commands"), evidence.get("tests"))
                 if isinstance(v, list) and v), [])
    single = evidence.get("test_cmd") or evidence.get("test_command")
    if docs:
        mark = "✅" if docs["exit_code"] == 0 else "❌"
        out += [f"- {mark} `git diff --check` (exit {docs['exit_code']}).",
                "- Application tests are inapplicable to this documentation-only tree."]
    elif cmds:
        from .test_evidence import suite_unknown_words

        unknown = suite_unknown_words(evidence)
        for c in cmds[:6]:
            c = c if isinstance(c, dict) else {"command": str(c)}
            ok = c.get("ok") if "ok" in c else c.get("exit_code") == 0
            mark = "✅" if ok else ("⚠️" if unknown else "❌")
            out.append(f"- {mark} `{str(c.get('command') or '')[:160]}`"
                       + (f" — {unknown}" if unknown and not ok else ""))
    elif single:
        from .test_evidence import suite_unknown_words

        unknown = suite_unknown_words(evidence)
        passed = evidence.get("tests_passed")
        mark = "✅" if passed else ("⚠️" if unknown else "❌" if passed is False else "•")
        out.append(f"- {mark} `{str(single)[:160]}`"
                   + (f" — {unknown}" if unknown else ""))
    else:
        out.append("- No test command was recorded.")
    # Checks — the review checks as the FINAL review round says, not as the first round left
    # them: "✅ Review passed" stood over a round that did not see the change.
    gates = dict(gates or {})
    # A gate whose check did not run is skipped, with why — never counted as passed or failed
    # (the rounds record an unconvened seat as not_run, which must not turn its gate false).
    skipped = {g: why for g, why in _seat_policy.skipped_gates(evidence).items() if g in gates}
    if docs:
        for gate in ("code_written", "written_tests_pass", "existing_tests_intact",
                     "web_package_honest", "app_serves", "nothing_broke"):
            if gate in gates and gates[gate]:
                skipped[gate] = "documentation-only review"
    final = next((r.get("seats") or {} for r in reversed(rounds) if r.get("seats")), {})
    # A REVIEW THAT REFUTED ONLY WITH FINDINGS BELOW THE BAR'S BLOCKING SEVERITY (a MAJOR at
    # the standard bar) passed its gate: those findings are the build's follow-ups, so the
    # review is a follow-up here, never "❌ failed" over a build that was not blocked.
    graded = {"code_review_passed"} if (
        gates.get("code_review_passed")
        and str((final.get("review_code") or {}).get("verdict") or "") == "refuted"
        and evidence.get("deferred_findings")) else set()
    for seat, gate, good in (("review_code", "code_review_passed", {"survived"}),
                             ("security_check", "security_clean", {"clean"}),
                             ("consistency_check", "consistent", {"consistent"})):
        verdict = str((final.get(seat) or {}).get("verdict") or "")
        # Only ever downgrades: a recorded failure stays a failure.
        if gate in gates and verdict and gate not in skipped and gate not in graded:
            gates[gate] = bool(gates[gate]) and verdict in good
    # A gate the quality bar let through is a THIRD bucket, never passed (quality_bar.py): it
    # did not pass, and at this bar it does not fail the build.
    followups = {g: lines for g, lines in
                 ((evidence.get("quality_bar") or {}).get("followups") or {}).items()
                 if g in gates}
    followups.update({g: [] for g in graded if g not in followups})
    passed = [k for k, v in gates.items() if v and k not in skipped and k not in followups]
    failed = [k for k, v in gates.items() if not v and k not in skipped and k not in followups]
    out += ["", "### Checks"]
    if gates:
        out.append(f"{len(passed)} passed"
                   + (f", {len(followups)} follow-ups" if followups else "")
                   + f", {len(failed)} failed"
                   + (f", {len(skipped)} skipped." if skipped else "."))
        out += [f"- ❌ {_gate(g)}" for g in failed]
        out += [f"- 🔸 {_gate(g)} — follow-up (quality bar: "
                f"{(evidence.get('quality_bar') or {}).get('bar') or 'standard'})"
                for g in followups]
        out += [f"- ✅ {_gate(g)}" for g in passed]
        out += [f"- ⏭ {_gate(g)} — skipped: {why}" for g, why in skipped.items()]
    else:
        out.append("- No quality gate was recorded.")
    # Review.
    rounds = [r for r in rounds if isinstance(r, dict)]
    comments = [c for c in comments if isinstance(c, dict)]
    out += ["", "### Review"]
    if rounds:
        out.append(f"{len(rounds)} review round{'s' if len(rounds) != 1 else ''}; each is "
                   "posted below as its own review, with the implementer's answers as replies.")
        for i, r in enumerate(rounds, start=1):
            seats = r.get("seats") or {}
            words = "; ".join(f"{SEAT_LABELS.get(s, s)}: "
                              f"{VERDICT_WORDS.get(str((v or {}).get('verdict')), (v or {}).get('verdict'))}"
                              for s, v in seats.items()) or "findings only"
            out.append(f"- Round {i}: {words}")
    else:
        out.append("- No review round was recorded.")
    if comments:
        sev = Counter(str(c.get("severity") or "") for c in comments)
        fixed = sum(1 for c in comments if c.get("response_kind") == "fixed")
        disputed = sum(1 for c in comments if c.get("response_kind") == "disputed")
        out.append("- Findings: " + ", ".join(f"{sev[s]} {s}" for s in
                                             ("blocker", "major", "minor", "nit") if sev[s])
                   + f" · {fixed} fixed, {disputed} disputed")
    deferred = list(deferred or [])
    if deferred:
        out.append(f"- Deferred as follow-up work: {len(deferred)}")
    from . import brief_items as _brief_items

    out += _brief_items.pr_lines(evidence.get("brief_items"))
    hollow = evidence.get("review_hollow") or {}
    for stage, why in hollow.items():
        out.append(f"- ⚠ {SEAT_LABELS.get(stage, stage)} did not see the change ({why}).")
    for stage, why in (evidence.get("review_suspect") or {}).items():
        out.append(f"- ⚠ {SEAT_LABELS.get(stage, stage)} verdict is suspect ({why}).")
    # L1 baseline-aware verification: failures the change did not cause, named as such.
    if baseline:
        from . import baseline_verify

        section = baseline_verify.pr_section(baseline_verify.BaselineRecord.from_dict(baseline))
        if section:
            out += ["", section.rstrip()]
    # Assumptions (BOSSAPP-1438): non-blocking engineering readings picked during design.
    raw_assumptions = evidence.get("assumptions") or () if assumptions is None else assumptions
    assumption_items = [
        str(a).strip() for a in raw_assumptions if str(a).strip()
    ]
    if assumption_items:
        out += ["", "### Assumptions"]
        for item in assumption_items[:20]:
            out.append(f"- {item[:300]}")
    # PE-A (BOSSAPP-784): Study record + PR claim verification links.
    if evidence.get("study_record"):
        from . import study_record as _study_record

        study_md = _study_record.render_study_section(
            evidence.get("study_record"),
            claims=evidence.get("claims") or (),
        )
        if study_md:
            out += ["", study_md]
    # PE-D (BOSSAPP-787): Replay outcomes for fixes replayed against previously failing runs.
    replays = [r for r in (evidence.get("replay_outcomes") or []) if isinstance(r, dict)]
    if replays:
        out += ["", "### Replay outcomes"]
        for r in replays:
            mark = "✅" if r.get("after_ok") else "❌"
            rid = str(r.get("run_id") or r.get("id") or "replay")
            before = str(r.get("before_status") or "failed")
            after = str(r.get("after_status") or ("passed" if r.get("after_ok") else "failed"))
            note = f" — {r['note']}" if r.get("note") else ""
            out.append(f"- {mark} `{rid}`: `{before}` → `{after}`{note}")
    # PE-Phase 2 (BOSSAPP-790): acceptance evidence per criterion + PR risk rating.
    if evidence.get("criteria_evidence"):
        from . import clean_pr as _clean_pr

        crit_md = _clean_pr.render_criterion_evidence(evidence.get("criteria_evidence") or ())
        if crit_md:
            out += ["", crit_md]
    if evidence.get("risk_rating"):
        from . import clean_pr as _clean_pr

        risk_md = _clean_pr.render_risk_section(evidence.get("risk_rating"))
        if risk_md:
            out += ["", risk_md]
    # Links.
    out += ["", "### In BOSS"]
    if build_url:
        out.append(f"- Build: {build_url}")
    if run_id:
        out.append(f"- Run: `{run_id}`")
    if quality_gate_id:
        out.append(f"- Quality gate: `{quality_gate_id}`")
    # Every BOSS-opened PR body ends with a brief Test evidence section (BOSSAPP-1011).
    from . import test_evidence as _test_evidence

    te_record = test_evidence_record or _test_evidence.build_evidence_record(
        evidence=evidence,
        gates=gates,
        host_kind=host_kind,
        head_sha=head_sha or str(evidence.get("verified_commit_sha") or evidence.get("head_sha") or ""),
        artifact_id=test_report_artifact_id or None,
        download_url=download_url or None,
        check_run_url=check_run_url or None,
    )
    out += ["", _test_evidence.render_pr_section(te_record).rstrip()]
    return "\n".join(out).strip() + "\n"


def build_url(settings: Any, run_id: str, project_id: str) -> str:
    base = str(getattr(settings, "public_url", "") or "").rstrip("/")
    if not base:
        return ""
    from ..app_links.console import build_console_link

    return build_console_link("code_tasks", project_id=project_id, base=base, build=run_id)
