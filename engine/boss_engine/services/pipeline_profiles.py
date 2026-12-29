"""Pipeline cost/rigor profiles — the dial that scales effort to the work.

A profile picks how much of the governed pipeline runs and which models run it, so a prototype
runs low-cost and a production change runs strict. AI budget is finite; this turns BOSS's built-in
efficiency into a customer-tunable setting instead of a fixed cost.

Phase 1: profiles + risk-tier inference + per-step cost accounting. The model-routing and
caching/parallel hints are recorded now and applied by the runtime in Phase 2.
"""
from __future__ import annotations

import re

from typing import Optional

# Markers that force a change to high risk regardless of the profile floor.
SENSITIVE_MARKERS = (
    "auth", "login", "password", "credential", "payment", "billing", "invoice",
    "secret", "token", "api key", "encrypt", "crypto", "migration", "migrate",
    "schema change", "deploy", "infra", "permission", "access control",
)

# Human-readable names for the markers — so a review gate can explain WHY, in plain terms.
_MARKER_HUMAN = {
    "auth": "authentication", "login": "login / user accounts", "password": "passwords",
    "credential": "credentials", "payment": "payments", "billing": "billing",
    "invoice": "invoicing", "secret": "secrets", "token": "tokens / API keys",
    "api key": "API keys", "encrypt": "encryption", "crypto": "cryptography",
    "migration": "a data migration", "migrate": "a data migration",
    "schema change": "a schema change", "deploy": "deployment", "infra": "infrastructure",
    "permission": "permissions", "access control": "access control",
}


# Text BOSS itself appends to every task. It must NEVER feed the sensitivity classifier: the
# DEPLOYABILITY note contains the word "deployability", which substring-matched the "deploy"
# marker, flagged EVERY task as sensitive, and pinned it to tier >= 2 — overriding even an
# explicit risk_tier from the caller. BOSS was reading its own boilerplate as a risk signal.
_BOSS_BOILERPLATE_STARTS = (
    "deployability (required for any network service)",
    "=== iteration feedback",
    # Reviewer prose folded into a retry's instructions. The reviewers discuss the CODE, and
    # their English is not a description of the task: on crun_b475cb21 a repair whose only
    # failing gate was `tests_strong_enough` was escalated tier 1 -> 3 because a reviewer had
    # written the words "auth" and "token" while explaining a finding. BOSS was classifying
    # its OWN commentary about the task instead of the task.
    "## what i verified",
    "## consistency review",
    "## security review",
    "## code review",
    "outcome of previous attempt:",
    "findings (previous attempt)",
)


#: TEMPLATE-SUPPLIED TEXT (G19). A template apply's brief is BOSS's own words about the template
#: ("Never commit a secret: the template's secrets arrive at run time from the vault", PKCE for
#: sign-in, webhooks for payments) and its inlined reference code. It is not the operator's
#: request, so it never feeds the sensitivity words: every template apply was tier 3 on it. The
#: template builders wrap it (`template_text`); the operator's note stays outside.
TEMPLATE_TEXT_BEGIN = "<!-- boss:template-text -->"
TEMPLATE_TEXT_END = "<!-- /boss:template-text -->"
_TEMPLATE_SPAN = re.compile(re.escape(TEMPLATE_TEXT_BEGIN) + r".*?(?:" + re.escape(TEMPLATE_TEXT_END)
                            + r"|\Z)", re.S)


def template_text(body: str) -> str:
    """`body` marked as template-supplied: kept for the agents, excluded from the risk words."""
    return f"{TEMPLATE_TEXT_BEGIN}\n{body}\n{TEMPLATE_TEXT_END}"


def without_template_text(text: str) -> str:
    return _TEMPLATE_SPAN.sub(" ", str(text or ""))


def _task_haystack(spec: dict) -> str:
    """The task's OWN words, lowercased, with BOSS-appended boilerplate and template-supplied
    text removed."""
    text = " ".join(
        [
            str(spec.get("title", "")),
            without_template_text(str(spec.get("instructions", ""))),
            " ".join(spec.get("acceptance_criteria", []) or []),
            str(spec.get("repo", "")),
        ]
    ).lower()
    # TRUNCATE, don't snip. Everything from one of these markers onward is text BOSS wrote
    # ABOUT the task (iteration feedback, reviewer prose), not the operator's request. Cutting
    # only to the next blank line left multi-paragraph review commentary in the haystack, and
    # a reviewer's use of "auth"/"token" then escalated a test-strengthening repair from tier
    # 1 to tier 3.
    cut = len(text)
    for marker in _BOSS_BOILERPLATE_STARTS:
        idx = text.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    return text[:cut]


def _matches(marker: str, haystack: str) -> bool:
    """Whole-word match. Substring matching is what turned "deployability" into "deploy",
    and would equally turn "authentic"/"authorised" into "auth" or "tokenizer" into "token"."""
    return re.search(r"\b" + re.escape(marker) + r"\b", haystack) is not None


def sensitive_markers_in(spec: dict) -> list[str]:
    """Which sensitive markers a task's text matches — the concrete reason it may need review."""
    haystack = _task_haystack(spec)
    return [m for m in SENSITIVE_MARKERS if _matches(m, haystack)]


# Phrases that say "modify what is already there" rather than "build something new". A change
# bounded by existing code is inherently lower-risk than a greenfield build.
_INCREMENTAL_MARKERS = (
    "existing", "already", "current", "adjust", "tweak", "update the", "change the",
    "modify", "rename", "fix ", "small", "surgical", "minor", "instead of",
    "keep the", "preserve", "do not restructure", "don't restructure",
)
_GREENFIELD_MARKERS = (
    "build a", "build an", "create a new", "from scratch", "new app", "new service",
    "scaffold", "greenfield", "rewrite",
)


# Presentation-layer work: no new behaviour to specify, so a separate test-authoring pass buys
# little and costs a whole cold-start session. Behaviour words below veto this.
_TRIVIAL_MARKERS = (
    "css", "styling", "stylesheet", "colour", "color", "font", "spacing", "padding",
    "margin", "layout tweak", "copy change", "wording", "label", "typo", "rename",
    "placeholder", "icon", "logo", "theme", "dark mode", "responsive",
)
# If any of these appear the change carries real behaviour and must NOT drop to tier 0,
# however small it sounds.
_BEHAVIOUR_MARKERS = (
    "logic", "algorithm", "calculate", "score", "scoring", "validate", "validation",
    "state", "persist", "storage", "api", "endpoint", "database", "query", "concurren",
    "race", "async", "performance", "cache", "generate", "solver", "rule",
)


def _is_trivial_change(haystack: str, spec: dict) -> bool:
    """Presentation-only edits to code that already exists — the one-session lane."""
    if not _is_incremental_change(haystack, spec):
        return False
    if any(m in haystack for m in _BEHAVIOUR_MARKERS):
        return False
    return any(m in haystack for m in _TRIVIAL_MARKERS)


def _is_incremental_change(haystack: str, spec: dict) -> bool:
    """True when the task modifies code that already exists (bounded blast radius).

    Signals, in order of trust:
      1. the run is explicitly extending an existing app (set by the caller/pipeline),
      2. it builds on a branch other than the default (the prior work is already there),
      3. the wording describes modifying existing behaviour and not a greenfield build.
    """
    if spec.get("web_app_build") or spec.get("extended_existing_app"):
        return True
    base = str(spec.get("base_branch", "") or "")
    if base and base not in ("main", "master"):
        return True
    if any(m in haystack for m in _GREENFIELD_MARKERS):
        return False
    return any(m in haystack for m in _INCREMENTAL_MARKERS)


def plan_gate_explanation(markers: list[str], *, plan_ok: bool, reason: str = "") -> str:
    """A specific, plain-language explanation of WHY a plan needs human sign-off and WHAT to
    check — so the operator approves with a reason, not blind. `reason` is the gate tier's own
    (change_risk.gate_tier: the sensitive PATHS the plan changes); `markers` are the areas it
    names. Plus whether the automated plan review flagged concerns."""
    named = sorted({_MARKER_HUMAN.get(m, m) for m in markers})
    if reason and markers:
        why = (reason.rstrip(".") + ". A wrong approach there is costly to unwind once the code "
               "ships, so BOSS wants your sign-off on the approach before it writes any code.")
    elif named:
        why = (
            "This task touches " + ", ".join(named) + " — sensitive areas where a wrong "
            "approach can expose user data, accounts, or money, and is costly to unwind once "
            "the code ships. That's why BOSS wants your sign-off on the approach before it "
            "writes any code."
        )
    else:
        why = (
            "This is a high-risk change, so BOSS wants you to confirm the approach before it "
            "writes any code."
        )
    what = (
        " An automated plan review flagged concerns — read the plan review below and decide "
        "whether the approach is sound before approving."
        if not plan_ok
        else " Skim the technical plan below and confirm the approach is right, then approve."
    )
    return why + what

# Each profile clamps the inferred risk tier, hints a model per step (low_cost|strong), and toggles
# the efficiency levers wired in Phase 2.
PROFILES: dict[str, dict] = {
    "lean": {
        "label": "Lean — prototyping speed: one pass, minimal review, always ships",
        # Tier 1 both ends, so TESTS ARE STILL WRITTEN FIRST by a separate tester and the
        # code is written to satisfy them. That is what makes the output usable at all —
        # it is the adversarial opinion layer that is dropped here, not the discipline.
        # No design chain and no plan-approval gate, so an unattended batch never parks.
        # (The `sensitive` override still lifts real auth/secrets work to tier 2 — lean is
        # for prototypes, not a way to sneak credentials past review.)
        "tier_floor": 1,
        "tier_cap": 1,
        "model": {"default": "low_cost"},
        "caching": True,
        "parallel_checks": True,
        # NO ADVERSARIAL REVIEW. review_code, security_check and consistency_check are the
        # three LLM seats that argue about the code, and they are exactly what stalls a
        # prototype run — they are all dropped. What remains is `regression`, which is not an
        # LLM call at all: it just executes the suite, so it costs seconds and it is the one
        # signal that says "this actually runs".
        #
        # AND THE ACCEPTANCE CHECK (acceptance_gate.py, BOSSAPP-1211). Northgate shipped under
        # lean missing ~15 must-haves; the opinions were advisory and nothing asked whether the
        # brief was delivered. One read-only session holds the whole branch against the root's
        # must-haves and the PRD's tested-and-gating list; a missing item is a fact (advisory
        # hard floor): a labelled checks-failing draft PR + a follow-up, never "passed".
        "panel_checks": ["regression", "acceptance_check"],
        # THE POINT OF LEAN. Over three days, 22 runs produced 2 PRs; runs died with
        # "PR not created: blocked" because the panel stayed unhappy and the gate refused to
        # open a PR. Here the reviewer's verdict is recorded on the PR and never withholds it.
        # Regressions are still exempt: see _ADVISORY_HARD_FLOOR.
        "advisory_gate": True,
    },
    "balanced": {
        "label": "Balanced — full review, findings captured, always ships a PR",
        "tier_floor": 0,
        "tier_cap": 3,
        # Balanced RUNS the whole adversarial panel and RECORDS every verdict — that is the
        # difference from lean, which does not convene it at all. What it does NOT do is let
        # those verdicts withhold the deliverable. A review is information for the operator,
        # not a veto over whether the PR exists. Measured cost of the old behaviour: 22 runs,
        # 2 PRs, with runs recording "PR not created: blocked".
        # The findings still gate the MERGE (see _pull_request_ci_gate) — that is where a
        # weakened-test verdict actually protects main. Raising a PR is not a risk; merging is.
        "advisory_gate": True,
        # VAG economics with a floor of 0: the CHEAP lane builds, the FRONTIER lane VERIFIES.
        # implement was on `strong` and it is by far the most expensive stage — measured on the
        # same feature: opus 66 turns/877s/$6.22 (and 102 turns/$11.86 on a rebuild) vs sonnet
        # 41 turns/656s/$3.98. The quality bar is held by the verifiers, which stay frontier:
        # a cheap implementation still has to survive review_code, security and consistency.
        "model": {
            "default": "low_cost",
            "review_code": "strong",
            "security_check": "strong",
            "consistency_check": "strong",
        },
        "caching": True,
        "parallel_checks": True,
    },
    "strict": {
        "label": "Strict — production / enterprise grade",
        "tier_floor": 2,
        "tier_cap": 3,
        "model": {"default": "strong"},
        "caching": True,
        "parallel_checks": True,
    },
    # VAG (docs/product/BOSS_VERIFICATION_AMPLIFIED_GENERATION.md): the junior/senior
    # split — cheap models do the groundwork, frontier models write the spec/tests and
    # verify. Classes degrade to lane defaults until the deployment binds them, e.g.
    # BOSS_CODE_AGENT_LOW_COST_ENGINE=native + BOSS_CODE_AGENT_LOW_COST_MODEL=deepseek-chat.
    "vag": {
        "label": "VAG junior/senior — cheap build + test author, frontier design + verification",
        "tier_floor": 2,
        "tier_cap": 3,
        # Economics decision (2026-07-30, measured): the low-cost lane AUTHORS the tests
        # too — the frontier lane still judges them (review_code, consistency, the
        # mutation gate), so the bar stays frontier-graded without paying frontier rates
        # for authoring. Measured on the same task: strong-lane write_tests was 34
        # turns / $4.96; low-cost was 7 turns / $0.42 with the same gate outcome.
        "model": {
            "default": "strong",
            "implement": "low_cost",
            "write_tests": "low_cost",
            "standards": "low_cost",
        },
        "caching": True,
        "parallel_checks": True,
    },
}
DEFAULT_PROFILE = "balanced"


def resolve_profile(name: Optional[str]) -> dict:
    """Return the named profile (with its name), falling back to the default."""
    key = (name or DEFAULT_PROFILE).lower().strip()
    if key not in PROFILES:
        key = DEFAULT_PROFILE
    return {"name": key, **PROFILES[key]}


def infer_risk_tier(spec: dict, profile: dict) -> int:
    """Pick a risk tier for this task, then clamp it to the profile's range.

    Order: an explicit `risk_tier` on the task wins; otherwise infer — sensitive surfaces
    (auth/payments/secrets/migrations/deploys) are high, everything else is standard.
    """
    haystack = _task_haystack(spec)
    sensitive = any(_matches(m, haystack) for m in SENSITIVE_MARKERS)
    explicit = spec.get("risk_tier")
    if isinstance(explicit, int) and 0 <= explicit <= 3:
        tier = explicit
    elif sensitive:
        tier = 3
    else:
        # Rigor must track the SIZE of the change, not only its sensitivity. This used to be
        # `tier = 2` for everything non-sensitive, so inference could never return below 2 and
        # EVERY task — a one-line CSS tweak included — ran the full 10-session pipeline
        # (design + write_tests + implement + a 4-check review panel, ~39 min). That is the
        # single reason a small feature cost 49 minutes against ~3 for a standard coding tool.
        #
        # A change to code that ALREADY EXISTS is bounded by that code: the blast radius is
        # small, the reviewers have a working baseline to compare against, and the tests that
        # guard it are already written. A NEW build has no such floor, so it keeps tier 2.
        if _is_trivial_change(haystack, spec):
            # One session: the implementer writes the code AND its tests, like a developer
            # using a normal coding tool. Safe only because `existing_tests_intact` and the
            # authoritative full-suite run are floors that hold at every tier — a trivial
            # change still cannot weaken an existing test or ship a red suite.
            tier = 0
        elif _is_incremental_change(haystack, spec):
            tier = 1
        else:
            tier = 2
    clamped = max(int(profile.get("tier_floor", 0)), min(int(profile.get("tier_cap", 3)), tier))
    # Safety override: a sensitive change never runs below standard rigor, even in a low-cost
    # profile — cost caps must not silently de-risk auth/payments/secrets/migrations/deploys.
    if sensitive:
        clamped = max(clamped, 2)
    # AN OPERATOR WHO ASKED FOR TIER 3 ASKED TO SIGN THE PLAN (factory test D7). Community's
    # default `lean` profile caps at 1, so an explicit `risk_tier: 3` became 2 and the build
    # wrote code without the plan approval it was asked to wait for. A cost profile limits what
    # BOSS infers; it never removes a human gate a person requested.
    if isinstance(explicit, int) and explicit >= 3:
        clamped = 3
    return clamped


def study_tier_for(
    spec: dict,
    profile: dict,
    *,
    is_existing_code: bool = True,
    blast_radius: Optional[dict] = None,
) -> int:
    """PE-A (BOSSAPP-784): risk tier for the Study stage — inverted for existing code.

    Edits to existing code carry blast-radius risk and always start at tier >= 2 for Study,
    escalating to tier 3 when the blast radius touches multiple callers/flows or high risk.
    """
    base = infer_risk_tier(spec, profile)
    if not is_existing_code:
        return base
    tier = max(base, 2)
    br = blast_radius or {}
    callers = list(br.get("callers") or [])
    flows = list(br.get("flows") or [])
    risk_level = str(br.get("risk_level") or "").strip().lower()
    if risk_level in ("high", "critical") or len(callers) >= 5 or len(flows) >= 3:
        tier = 3
    return min(3, tier)


# The same four tiers infer_risk_tier picks between, described by what they cost, so a model
# judges the work rather than the vocabulary. Kept beside the keyword version because the two
# must mean the same thing: evals/task_rigor measures one against the other.
def _rigor_questions():
    from .typed_decisions import Question

    return [
        Question(
            key="tier",
            instructions=("How much rigor does this software task need? Quote, in backticks, "
                          "the path or words from the CONTEXT your answer rests on."),
            options={
                "0": "Presentation-only edit to code that already exists: styling, colours, "
                     "spacing, wording, labels, icons, typos. No behaviour changes.",
                "1": "Bounded change to existing code that does change behaviour: a bug fix, "
                     "a small feature inside an existing app, a validation rule, a small refactor.",
                "2": "A new build or substantial new behaviour: a new app, service or module, "
                     "a major feature, a cross-cutting refactor or a rewrite.",
                "3": "Changes a sensitive surface (see the sensitive question).",
            },
        ),
        Question(
            key="sensitive",
            instructions=(
                "Does this task actually change authentication or sessions, passwords, "
                "credentials, secrets or API keys, payments, billing or invoicing, encryption, "
                "data migrations or schema changes to existing data, deployment or "
                "infrastructure, or permissions and access control? Mentioning one of those "
                "words is not changing it: restyling a login button is 'no'. If 'yes', your "
                "reason must quote, in backticks, the exact path, setting or words from the "
                "CONTEXT that make it sensitive; a 'yes' with no such quote is not used."
            ),
            options={"yes": "It changes a sensitive surface.", "no": "It does not."},
        ),
    ]


def risk_context(spec: dict) -> str:
    """What the typed risk decision is asked about: the task's own words and whether it modifies
    an app that already exists. Two attempts with the same context get the same answer."""
    haystack = _task_haystack(spec)
    existing = _is_incremental_change("", spec)  # only the structural signals, not the wording
    return haystack + ("\n\n(This modifies an app that already exists.)" if existing else "")


def risk_context_key(spec: dict) -> str:
    import hashlib

    return hashlib.sha256(risk_context(spec).encode("utf-8")).hexdigest()[:32]


def risk_tier_outcomes(spec: dict, profile: dict) -> set[int]:
    """Every tier `model_risk_tier` can return for this task and profile, over every answer the
    model may give (with and without evidence, and no answer). One element: the model's answer
    cannot change the tier, so no model needs to be asked (BOSSAPP-1513)."""
    answers = [None] + [{"tier": t, "sensitive": s, "evidence": e}
                        for t in ("0", "1", "2", "3") for s in ("yes", "no")
                        for e in ("", "evidence")]
    return {int(model_risk_tier(spec, profile, None, answers=a or {})["tier"]) for a in answers}


#: Why a tier is what the rules say, in words the plan card shows.
_RULE_TIER_WORDS = {
    0: "a presentation-only edit to existing code",
    1: "a bounded change to existing code",
    2: "a new build or substantial new behaviour",
    3: "it changes a sensitive surface",
}


def rule_tier_reason(spec: dict, profile: dict) -> str:
    """The rule tier's reason, in words: the sensitive words it matched, an explicit tier, or the
    size of the change."""
    tier = infer_risk_tier(spec, profile)
    explicit = spec.get("risk_tier")
    markers = sensitive_markers_in(spec)
    if isinstance(explicit, int) and 0 <= explicit <= 3:
        why = f"the task set its risk tier ({explicit})"
    elif markers:
        why = "it mentions " + ", ".join(_MARKER_HUMAN.get(m, m) for m in markers[:4])
    else:
        why = _RULE_TIER_WORDS.get(tier, "the rules")
    return f"tier {tier} by the rules: {why}"


#: A quoted fragment in a model's reason: `...`, "...", '...', or “...”.
_QUOTED = re.compile(r"`([^`]{3,160})`|\"([^\"]{3,160})\"|“([^”]{3,160})”|'([^']{3,160})'")
#: Words that name a sensitive surface the keyword list does not (the recall the model adds,
#: BOSSAPP-960), singular and plural, matched as whole words in a quote from the task.
_EVIDENCE_WORDS = re.compile(
    r"\b(?:signatures?|signing|signed|webhooks?|verify|verifies|verified|verifications?|hmacs?|"
    r"jwts?|oauth2?|sso|saml|sessions?|csrf|xsrf|cors|tls|ssl|certificates?|certs?|"
    r"encryption|encrypts?|encrypted|decrypt\w*|keys?|private keys?|kms|vaults?|"
    r"permissions?|roles?|rbac|iam|grants?|admins?|access|"
    r"pii|phi|pci|ssns?|cards?|pans?|iban|gdpr|hipaa|"
    r"payments?|refunds?|payouts?|charges?|ledgers?|wallets?|stripe|salar(?:y|ies)|"
    r"audit logs?|sign[- ]?ins?|sign[- ]?ups?|logins?|mfa|2fa|passkeys?|"
    r"prod|production|schemas?|drop table|delete from|terraform|kubernetes|dns|firewalls?)\b",
    re.I)
#: The sensitive CATEGORY a model names in its reason. A raise whose reason quotes any exact
#: phrase of the task and names one of these is explained, even when the phrase has no listed
#: word (the keyword list cannot know every sensitive surface).
_SENSITIVE_CATEGORY = re.compile(
    r"\b(?:auth\w*|login|sign[- ]?in|session|credential\w*|password\w*|secret\w*|"
    r"token\w*|api keys?|signatures?|webhooks?|verif\w*|encrypt\w*|crypto\w*|"
    r"certificates?|tls|permissions?|access control|authori[sz]\w*|roles?|"
    r"pii|personal data|privacy|payments?|billing|money|financial|refunds?|payouts?|"
    r"audit\w*|migrations?|schema|deploy\w*|infrastructure|production|security)\b",
    re.I)
_PATHISH = re.compile(r"[\w.-]+/[\w./-]+|[\w-]+\.(?:ya?ml|json|toml|env|tf|sql|py|go|ts|js|ini|conf)\b", re.I)


def raise_evidence(reason: str, context: str) -> str:
    """THE EVIDENCE A MODEL'S RAISE STANDS ON (video 2, 2026-12-03): a fragment the model QUOTED
    in its reason that is really in what it was shown, and that is specific — a path or file, or
    a sensitive word. "" when there is none: the raise is then unexplained and ignored.

    The same config-only remediation was tier 1 three times and tier 3 once, `sensitive: yes`
    with no reason, and that one answer put a plan gate and the two-person rule in front of a
    demo. A raise must point at something in the diff, a sensitive path or the data."""
    hay = (context or "").lower()
    for found in _QUOTED.finditer(str(reason or "")):
        quote = next(g for g in found.groups() if g).strip()
        low = quote.lower()
        if len(low) < 3 or low not in hay:
            continue
        if _PATHISH.search(quote) or any(_matches(m, low) for m in SENSITIVE_MARKERS) \
                or _EVIDENCE_WORDS.search(quote):
            return quote[:160]
        # ANY EXACT PHRASE OF THE TASK, when the reason also names the sensitive category it
        # touches ("`check the X-Hub header before handling` — webhook signature verification").
        outside = str(reason or "").replace(found.group(0), " ")
        if len(low.split()) >= 2 and _SENSITIVE_CATEGORY.search(outside):
            return quote[:160]
    return ""


def model_risk_tier(spec: dict, profile: dict, decider, *,
                    answers: Optional[dict] = None) -> dict:
    """infer_risk_tier, which a model may RAISE — never lower — with a recorded reason.

    THE RULE TIER IS THE FLOOR (video 2, 2026-12-03). The same input always gets at least the
    same rule tier; the model may raise it only when its reason quotes something specific from
    the task (`raise_evidence`: a path, a file, a sensitive word that is really there). An
    unexplained raise is ignored and recorded as ignored. Production, auth, money and secrets
    keep their rule tier (infer_risk_tier's sensitive markers), whatever the model says.

    `answers` ({"tier", "sensitive", "reason", "evidence"}: the model's answers from an earlier
    attempt of the same question — see risk_context_key) are used instead of asking again; `{}`
    is "the model gave no answer". `evidence` was checked against the same context when it was
    recorded. Returns the tier, its reason in words, and what the model said, for the record."""
    rule = infer_risk_tier(spec, profile)
    rule_reason = rule_tier_reason(spec, profile)
    reason_t = reason_s = ""
    if answers is not None:
        from .typed_decisions import Decision

        tier_d = Decision(answers.get("tier"), None) if answers.get("tier") is not None else None
        sens_d = (Decision(answers.get("sensitive"), None)
                  if answers.get("sensitive") is not None else None)
        evidence = str(answers.get("evidence") or "")
        said_reason = str(answers.get("reason") or "")
        batch = None
    else:
        context = risk_context(spec)
        batch = decider.decide(context, _rigor_questions())
        tier_d, sens_d = batch.decisions.get("tier"), batch.decisions.get("sensitive")
        reason_t = str(getattr(tier_d, "reason", "") or "")
        reason_s = str(getattr(sens_d, "reason", "") or "")
        said_reason = (reason_s if sens_d is not None and sens_d.answer == "yes" else reason_t) \
            or reason_t or reason_s
        evidence = raise_evidence(reason_s, context) or raise_evidence(reason_t, context)
    ok = bool(tier_d and tier_d.answer is not None and sens_d and sens_d.answer is not None)
    said_sensitive = bool(ok and sens_d.answer == "yes")
    explicit = spec.get("risk_tier")
    tier, reason, ignored = rule, rule_reason, None
    if ok:
        if isinstance(explicit, int) and 0 <= explicit <= 3:
            # A STATED TIER is the task's own; only a sensitive surface lifts it (to standard),
            # as a sensitive word does in infer_risk_tier.
            wanted = max(rule, 2) if said_sensitive else rule
        else:
            wanted = 3 if said_sensitive else min(int(tier_d.answer), 2)
            wanted = max(int(profile.get("tier_floor", 0)),
                         min(int(profile.get("tier_cap", 3)), wanted))
        if said_sensitive:
            wanted = max(wanted, 2)       # a sensitive surface: never below standard
        if wanted > rule:
            if evidence:
                tier = wanted
                reason = (f"tier {wanted}: raised from {rule} because the task names "
                          f"\u201c{evidence}\u201d"
                          + (f" — {said_reason.strip()[:200]}" if said_reason.strip() else ""))
            else:
                ignored = {"wanted": wanted, "reason": said_reason.strip()[:300],
                           "why": "the model gave no specific evidence from the task"}
    said = ({"tier": str(tier_d.answer), "sensitive": str(sens_d.answer),
             **({"evidence": evidence} if evidence else {}),
             **({"reason": said_reason.strip()[:300]} if said_reason.strip() else {})}
            if ok else {})
    return {"tier": tier, "rule_tier": rule, "raw_tier": tier, "sensitive": said_sensitive
            and bool(evidence) or bool(sensitive_markers_in(spec)), "ok": ok, "batch": batch,
            "answers": said, "reason": reason, "ignored_raise": ignored}


def model_for_step(profile: dict, step: str) -> str:
    """Which model class (low_cost|strong) a step should use under this profile."""
    routing = profile.get("model", {}) or {}
    return routing.get(step, routing.get("default", "strong"))


# --- Per-step (engine, model) routing — VAG Milestone B2. ---------------------------- #
# Adversary steps run on the review lane (settings.code_review_engine); everything else
# on the build lane. Matches the pre-existing agent/reviewer split in the governed service.
REVIEW_LANE_STEPS = frozenset({"review_code", "security_check", "consistency_check", "check_tests"})


def _parse_route(value) -> dict:
    """Parse one routing value into {"engine", "model", "model_class"} (each Optional).

    Accepted forms:
      "low_cost" | "strong"                      -> class routing (today's vocabulary)
      "engine:model" e.g. "native:deepseek-chat" -> explicit pair
      "engine:"      e.g. "claude_code:"         -> engine with its default model
      {"engine": ..., "model": ...}              -> dict form (JSONB-native)
      any other bare string                      -> model name on the step's lane engine
      anything else                              -> safe fallback to class "strong"
    """
    if isinstance(value, dict):
        eng = str(value.get("engine") or "").strip().lower() or None
        mdl = str(value.get("model") or "").strip() or None
        if eng or mdl:
            return {"engine": eng, "model": mdl, "model_class": None}
        return {"engine": None, "model": None, "model_class": "strong"}
    if isinstance(value, str):
        v = value.strip()
        if v in ("low_cost", "strong"):
            return {"engine": None, "model": None, "model_class": v}
        if ":" in v:
            # Once, from the left. `llama3.1:8b` is a model tag, not an engine
            # (BOSSAPP-1023). A prefix counts only when a harness is registered
            # under that name; otherwise the whole string is the model.
            from .harness_registry import split_engine_model

            eng, mdl = split_engine_model(v)
            if eng or mdl:
                return {"engine": eng, "model": mdl, "model_class": None}
        elif v:
            return {"engine": None, "model": v, "model_class": None}
    return {"engine": None, "model": None, "model_class": "strong"}


def route_for_step(profile: dict, step: str, model_config: Optional[dict] = None) -> dict:
    """Resolve a step's route: {"engine", "model", "model_class", "lane"}.

    Precedence: spec model_config steps[step] > model_config default > profile model[step]
    > profile model default > class "strong". engine/model may be None — the caller
    materializes classes via settings and falls back to the lane's default engine.
    """
    mc = model_config or {}
    steps = mc.get("steps") if isinstance(mc.get("steps"), dict) else {}
    from_task_default = False
    value = steps.get(step)
    if value is None and "default" in mc and mc.get("default") is not None:
        # A task-level pin, not a pin of this step. It belongs to the engine
        # it names (or the build engine, when it names only a model). Review
        # drops it when that engine is not the review lane (BOSSAPP-1025).
        value = mc.get("default")
        from_task_default = True
    if value is None:
        routing = profile.get("model", {}) or {}
        value = routing.get(step, routing.get("default", "strong"))
    route = _parse_route(value)
    route["lane"] = "review" if step in REVIEW_LANE_STEPS else "build"
    if from_task_default:
        route["from_task_default"] = True
    return route


def apply_budget_pressure(route: dict, step: str, budget_state: str) -> tuple[dict, bool]:
    """Auto-lite mode, actually enforced (BOSS-280). At ORANGE/RED budget state, class-routed
    BUILD-lane "strong" steps degrade to "low_cost". Three invariants:
      - verification NEVER degrades (review-lane steps keep their route — the VAG principle:
        saving money by weakening the checker is how false passes happen);
      - an EXPLICIT operator pin (engine/model named in model_config) is never overridden;
      - green/yellow states change nothing.
    Returns (route, degraded)."""
    if budget_state not in ("orange", "red"):
        return route, False
    if route.get("lane") == "review" or step in REVIEW_LANE_STEPS:
        return route, False
    if route.get("model_class") == "strong" and not route.get("engine") and not route.get("model"):
        return {**route, "model_class": "low_cost"}, True
    return route, False


def materialize_route(
    route: dict, *, build_engine: str, review_engine: str,
    strong_engine: str = "", low_cost_engine: str = "",
    strong_model: str = "", low_cost_model: str = "",
    build_model: str = "", review_model: str = "",
) -> tuple[str, Optional[str]]:
    """Turn a route_for_step result into a concrete (engine_name, model).

    Explicit engine wins; else the class's bound engine (BOSS_CODE_AGENT_*_ENGINE); else
    the step's lane default. Model: explicit wins; else the class model; None = the
    engine's own default. With no class bindings and only low_cost/strong values this is
    EXACTLY the pre-B2 behavior (lane engine + strong/low-cost model)."""
    # A task-level MODEL pin belongs to the engine it was given with. Review
    # (and test arbitration, which runs the review route) keeps its own lane
    # when that engine is different — the pin must not arrive as claude_code
    # plus local-llama. An engine-only override (no model) still applies: that
    # is how spend-cap failover moves a build off a capped engine.
    if (route.get("from_task_default") and route.get("lane") == "review"
            and route.get("model")):
        owner = str(route.get("engine") or build_engine or "").strip().lower()
        review = str(review_engine or "").strip().lower()
        if owner and review and owner != review:
            route = {**route, "engine": None, "model": None}
    cls = route.get("model_class")
    class_engine = ((strong_engine if cls == "strong" else
                     low_cost_engine if cls == "low_cost" else "") or "").lower() or None
    class_model = (strong_model if cls == "strong" else
                   low_cost_model if cls == "low_cost" else "") or None
    lane_default = review_engine if route.get("lane") == "review" else build_engine
    engine_name = route.get("engine") or class_engine or lane_default
    # THE LANE MODEL BEATS THE CLASS MODEL, and the order is the whole point of it existing.
    # An operator who sets "reviewer model = Opus" on the reviewer card means every review step,
    # not "every review step whose class has no model of its own" — and review steps are classed
    # `strong`, so class-wins would make the new knob do nothing in the one case it was added
    # for. An explicit per-step pin in model_config still wins over both.
    #
    # Empty lane model changes nothing: the expression falls through to exactly what it was.
    #
    # BUT ONLY A MODEL OF THE ENGINE THAT WAS CHOSEN (boss-1, 2026-11-03): with Build on
    # Codex · gpt-6-sol and Routine work on Claude Code · sonnet, the engine came from the
    # low-cost class and the model from Build, and every implement step launched
    # `claude --model gpt-6-sol`. A knob's model goes with that knob's engine: the lane model
    # applies when the lane's engine runs the step, the class model when the class's engine
    # does (or when the class names a model and no engine — the pre-B2 behaviour).
    from .model_router.compat import fits

    lane_model = (review_model if route.get("lane") == "review" else build_model) or None
    chosen = str(engine_name or "").lower()
    lane_engine = str(lane_default or "").lower()
    picked = (route.get("model")
              or (lane_model if chosen == lane_engine else None)
              or (class_model if class_engine is None or chosen == class_engine else None))
    # The last word: whatever was picked, a model of another engine's family runs as the chosen
    # engine's own default instead of failing at launch.
    return engine_name, (picked if fits(engine_name, picked) else None)
