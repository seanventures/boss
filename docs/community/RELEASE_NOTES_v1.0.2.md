# BOSS Community 1.0.2

1.0.2 fixes a 1.0.1 bug that stopped builds before their pull request. It also brings in Wave 1: workflow reliability, security hardening, live run output, run data encryption and portable enterprise MCP. Every change had an independent review. On the release commit the end-to-end checks passed: plumbing 20/20, engines 21/21, journeys 2/2, and the database script applied with zero failures.

## Fixed from 1.0.1

- **Builds open their pull request again.** In 1.0.1, a project without a model source (local-first, CLI-only or the scripted engine) stopped at "PR not created after 3 attempts: blocked". BOSS now skips the optional review summary and opens the pull request with a plain one.
- **Builds on an existing Python app are no longer treated as web builds.** Before, they waited on `npm install` with no package.json and ended blocked. The run report step no longer fails on every run.
- **Identity loads fast on a large org.** The Overview and Agents pages read one page at a time. On an org with 1,100 agent identities, the Overview went from about 17 s to under 1 s.
- **Workflows list and run page** no longer get a 404 for a run that has nothing validated.

## Workflows

- **Live run output.** The console and `boss runs follow` show the transcript, step state and step output as they happen. Secrets are removed before output is stored.
- **Runs stay on their code.** A run keeps the BOSS code it started on. When an upgrade changes a step's behaviour, BOSS holds the run and asks a person to resume it on the new code, migrate it or cancel it.
- **Hooks and webhooks** resume waiting runs. Deliveries are signed, can't be replayed and expire. GitHub CI and check-run events release the exact run they name.
- **Event-driven advance.** Steps start on a database notification instead of a poll.
- **Parallel agents**, **concurrency limits**, **custom-step keys**, **warm agents**, **run tags**, **bulk actions** and the `boss runs` CLI.
- Cancelling a run while a step is working no longer waits on that step.

## Security

- **Separation of duties.** The person who requested a production, code or money card can't approve it. An install with one active person in the whole org can approve their own cards; each such approval is logged and marked on the card.
- **Production deploys always ask.** No setting skips the approval card. A rollback needs an approved card.
- **The app runs as a restricted database role** (`boss_app`), not the owner. Privileged functions pin their search path.
- **Run data encryption at rest** (opt-in, `BOSS_RUN_DATA_ENCRYPTION=on`). It covers a build's saved files and trace payloads. Transcripts, briefs and conversations stay plaintext so search across runs keeps working. If you turn it on, back up the keyring with `scripts/install/backup-run-data-keys.sh`.
- Encrypted backups, rotating worker credentials and host key pinning.

## Enterprise MCP

- Portable MCP catalogs, a workstation companion and delegated agent reads, contributed by an enterprise contributor.
- **One person per workstation.** Each person signs in with their own account. A workstation endpoint serves only its owner, and one with no owner lets nobody sign in.
- "Sync MCP" registers servers only. Agents get access when an admin picks them by name, or picks "Every agent".

## Known issues

- A secret cut in half across two chunks of step output is not redacted (BOSSAPP-1557).
- Before an Owner is claimed, the install's API key is refused on workflow routes (BOSSAPP-1558).
- Under heavy load, a run can take slightly longer than 0.5 s to start (BOSSAPP-1559).
