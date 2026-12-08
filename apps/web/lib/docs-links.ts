/**
 * THE CONSOLE'S LINKS INTO THE MANUAL, PINNED TO THIS RELEASE.
 *
 * Help and Setup linked `blob/main/docs/...`: a 1.4.0 install sent its operator to whatever main
 * said that day, which can describe screens the install does not have yet. Every doc link the
 * console draws is built here, from the release tag lib/release.ts reads out of package.json, so
 * a release moves every link at once (tests/onboarding-help-card.test.tsx pins it).
 */
import { BOSS_RELEASE_TAG } from "./release";

/** The git ref the console's doc links read: this release's tag, e.g. "v1.4.0". */
export const DOCS_REF = BOSS_RELEASE_TAG;

/** `https://github.com/seanventures/boss/blob/<DOCS_REF>/` */
export const DOCS_BASE = `https://github.com/seanventures/boss/blob/${DOCS_REF}/`;

/** A file in the repository at this release, e.g. docLink("docs/community/QUICKSTART.md"). */
export function docLink(path: string): string {
  return DOCS_BASE + path.replace(/^\/+/, "");
}

/** The community manual's pages the console links to. */
export const DOCS = {
  gettingStarted: docLink("docs/community/GETTING_STARTED.md"),
  quickstart: docLink("docs/community/QUICKSTART.md"),
  feedback: docLink("docs/community/FEEDBACK_LOOP.md"),
  connectGithub: docLink("docs/community/CONNECT_GITHUB.md"),
  models: docLink("docs/community/MODEL_CONNECTIONS.md"),
  onboardPartnerConfigs: docLink("docs/community/ONBOARD_PARTNER_CONFIGS.md"),
  workflowLibrary: docLink("docs/community/WORKFLOW_LIBRARY.md"),
  acceptance: docLink("docs/community/ACCEPTANCE_CHECKS.md"),
  ticketConnectors: docLink("docs/infra/TICKET_CONNECTORS.md"),
} as const;
