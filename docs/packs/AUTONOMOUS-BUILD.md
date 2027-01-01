# How cloud build agents work through the roadmap

A scheduled cloud agent runs this loop every few hours. Each run starts on a fresh cloud machine.

1. **Read state.** Find the open tracking issue titled `Phase <N> cloud build`, the newest one. Read `docs/packs/ROADMAP.md` and this file.
2. **Set up the test install.**
   - Install BOSS in Docker on this machine by following README.md literally, from current main.
   - Switch it to the scripted engine with `tests/soak/soak.py enable`.
   - If `CLAUDE_CODE_OAUTH_TOKEN` is set in the environment, also keep a second, model-connected setup available for BOSS pack builds. Connect it through BOSS's normal Claude connection and store it in BOSS's vault. Never print, log or commit the token or any part of it.
3. **Advance the open PRs for the current phase**, each in turn:
   - CI red: fix it.
   - CI green: run `scripts/ci/cloud_gate.sh <pr>`.
   - Gate PASS: **merge it** (squash-merge or match-head-commit), then rebase the other open PRs on the new main.
   - Gate FAIL: fix it and rerun.

   Merge one PR at a time, re-gating after every merge.
4. **Phase complete:** every PR of the phase is merged and the phase's exit check passes in CI.
   - Close the tracking issue with a summary.
   - Open `Phase <N+1> cloud build` listing that phase's streams, split into parallel work packages.
   - Start them: one subagent per stream, in parallel, each in its own worktree and branch `feat/p<N+1>-<stream>`.
   - Pack apps are built through the cloud BOSS install (the pack workflow, risk tier 2 for config, normal gates for code) when a model is connected. Otherwise write them directly, and note that in the PR.
5. **Report.** Before ending, update the tracking issue with one status comment: each PR, its CI, its gate result, and what's next.

**Rules:**
- Never put credentials, real names, personal paths, pricing or business strategy in the repo, issues or PRs.
- Use only the scripted engine for tests and soak.
- Don't contact anyone outside this repo.
- Don't stop to ask questions. Record decisions in the PR body under "Decisions".
- If something needs a human (a product decision, access, money), add the label `needs-operator` to the tracking issue, explain why in one comment, and carry on with everything else.
- Never weaken a gate or mark a failing check as expected to make a merge pass.
- The operator's laptop also runs a 24-hour soak on an 8 GB machine. Its results are posted on the tracking issue as they arrive.
