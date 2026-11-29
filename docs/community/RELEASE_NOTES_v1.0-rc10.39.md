# BOSS Community 1.0.0-rc.10.39 candidate

RC10.39 carries the follow-up fixes an enterprise contributor sent after validating rc10.38, and the gaps their latest report showed those fixes had missed. Each change had an independent review, repeated until a review found nothing serious.

This is a test candidate. Cutting the tag does not deploy a host or publish an image.

## What is better for you

**Self-fix and Codex**

- Turning self-fix off now removes both the old shared watcher and the per-install one; install moves the old watcher to the new name, so only one watcher ever runs.
- Codex builds use a run-scoped proxy credential; no login file is written into the build's home folder.
- A failed app preview can never lead to a fix to BOSS itself: BOSS refuses any recovery action that is not allowed for that step, whatever proposed it.

**Previews and recovery**

- A preview starts the app the same way the build's start check did: it installs dependencies, builds a Next.js app before a production start, and creates a Python virtual environment when the app's command needs one. The app's own command runs unchanged after those steps, so a failed install is never hidden.
- When the model's recovery answer is unusable, BOSS keeps the raw answer (secrets removed) and, for three known causes (missing build output, missing Python setup, wrong port), repairs the app on its own. It does this at most once per cause in a recovery attempt; anything else goes to a person.

**Reviewing a person's pushed branch**

- A review of a branch a person pushed now writes nothing to that branch. If its tests fail, BOSS raises a Fix card and a person starts the follow-up. Branches BOSS built itself are repaired as before.
- The change page follows the branch's real latest commit.
- "Ready" is never shown over a failed check.

**Onboarding and visibility**

- A missing staging host no longer holds "Ready for work". Adding one stays an offer on the onboarding row.
- A build that is waiting for a worker is shown as queued, never as running, on the project card, Observability, the Live board, Command Center and the MCP tools.

**Builds that survive worker restarts**

- A restarted worker takes the same build back instead of replacing it. Every path that replaces a build's job first checks, under a lock, that the build is not still running; a build that stops making progress goes to a person.
- A plan approved while its build is still shutting down is never lost.

**Disk and hosts**

- Old rollback images from before images were labelled now expire, but only the ones the rollback record names and that belong to this install.
- The disk clean-up error says what to fix and whether Colima itself or the trim failed.
- `load_apparmor.sh --check` reports a stale profile left loaded after an upgrade, with the reload command.

**Corporate networks**

- Each build records which package mirrors it used (npm, pip, Go, Maven), the proxy and the extra CA's fingerprint, as evidence. A setting is recorded only if it is a valid URL; a username, password or token is never kept.
- The Go proxy setting is checked entry by entry, whether entries are separated by `,` or `|`.

## Known issues

- Agent processes in the API container have no hard per-build memory or CPU cap yet; the design is in `docs/design/BUILD_RESOURCE_BOUNDS.md`.
- A person's scoped CLI key cannot resolve a review comment; it needs a console session (decision pending).

## Checks

- Every PR had an independent review, repeated until a review found nothing serious.
- Each PR passed the local merge gate on the exact commit merged, and the plumbing (20 checks) and engine (21 checks) end-to-end gates.

Thanks to an enterprise contributor for the validation run and the fixes.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
