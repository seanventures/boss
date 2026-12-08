import React from "react";

import { DOCS } from "../lib/docs-links";

/**
 * What this console can actually do, for someone seeing it for the first time.
 *
 * Keep this honest as the product changes, it went stale once already. It described an "Ask"
 * button the composer no longer has, sent research to Discovery and builds to Meetings then
 * Factory (both hidden from the rail; Build goes to Workflow), named a "CI/CD → Hosts" area
 * that is called Infra, said BOSS-initiated deploys were paused while the Approvals deploy gate
 * says approving ships it, said merge state was not tracked while a PR approval merges, and
 * cited docs/operations/DESIGN_PARTNER_ONBOARDING.md, which does not exist.
 *
 * It went stale a second time by 1.4.0: it sent builds to "Workflow" (the rail says Workflows)
 * and never mentioned the project page (Runs, Repo, the start card's agents), Get started's
 * sample gallery, the Library or the acceptance verdicts. Its guide links read `blob/main`;
 * they read this release's tag now (lib/docs-links.ts).
 *
 * Every area named below is one the rail shows; tests/onboarding-help-card checks that.
 * Activity log is area activity. Govern is area budget ("Spend caps, pace and limits").
 */
export function OnboardingHelpCard() {
  return (
    <article className="stack-card" data-testid="console-capabilities-card">
      <div className="section-head">
        <div>
          <h2>What you can do here</h2>
        </div>
      </div>

      <div className="help-grid">
        <div className="help-col">
          <h3 className="help-h">Two ways in</h3>
          <ul className="help-list">
            <li>
              <b>Build</b>, describe what you want. BOSS starts a workflow run: a panel writes the
              plan, an agent builds and tests it and opens a pull request. Each project in
              {" "}<b>Projects</b> has its own page: its start card shows the agent picked for
              every step, <b>Runs</b> follows every step, and <b>Repo</b> has the files, commits
              and diffs. Every run is also in <b>Workflows</b>, and builds in <b>Code Tasks</b>.
            </li>
            <li>
              <b>Talk to BOSS</b>, ask about your work. BOSS answers from live state and can act
              on the answer when you press the button it offers.
            </li>
            <li>
              New here? <a href="/?area=welcome">Get started</a> sets up a sample project (Hello World, or another from
              the gallery) so you can watch one run end to end. <b>Workflows</b> › Library adds a
              shipped workflow or pack to a project in one click.
            </li>
          </ul>
          <h3 className="help-h">What needs you</h3>
          <ul className="help-list">
            <li>
              <b>Approvals</b> holds what BOSS will not do without you, shipping to a host,
              merging a pull request. When BOSS refuses to spend (over budget, no model credit)
              the card says what to fix and where.
            </li>
            <li>
              A step that fails stops its run. The project page and the Command Center say why;
              fix the cause, then press <b>Retry</b>. A project&apos;s Overview shows its acceptance
              criteria with the latest acceptance check&apos;s verdict on each.
            </li>
          </ul>
        </div>

        <div className="help-col">
          <h3 className="help-h">Before you start, and the limits</h3>
          <ul className="help-list">
            <li>
              A build needs a model, in <b>Setup</b>: a subscription, an API key (OpenRouter
              included) or a local model. Code can stay on this machine; connect GitHub there
              for pull requests on GitHub.
            </li>
            <li>
              Deploying needs a <b>host and a target</b>: register the host in <b>Infra</b>,
              then bind the app to it on the run&apos;s Deploy step. A Deploy step asks you first;
              only one set to follow an environment&apos;s policy ships unasked, and its plan says so.
            </li>
            <li>
              Previews and sandboxes are <b>not guaranteed</b>. A blocked surface fails closed
              and says so rather than passing silently.
            </li>
          </ul>
        </div>
      </div>

      <p className="detail">
        The <a href="/?area=activity">Activity log</a> has every line BOSS wrote, searchable.
        {" "}
        <a href="/?area=budget">Govern</a> holds spend caps, pace and limits.
      </p>

      <p className="detail help-foot">
        Anything BOSS starts is inspectable: every run, its cost, and the evidence behind it.
        {" "}
        <a href={DOCS.gettingStarted} target="_blank" rel="noopener noreferrer">Read the getting started guide</a>
        {" "}
        <a href={DOCS.feedback} target="_blank" rel="noopener noreferrer">Get help or report a problem</a>.
      </p>
    </article>
  );
}

/**
 * The same help, as three short rows: shown inline under the composer only before the first
 * run (command-center spec §9 row 47), when the empty landing page has the room and the
 * newcomer the question. Each row's old sentence is its tooltip; the limits and the setup
 * document are one press away in the full card (`Getting started`).
 */
export function OnboardingHelpRows({ onMore, expanded = false, controls }: {
  onMore?: (opener: HTMLButtonElement) => void; expanded?: boolean; controls?: string;
}) {
  return (
    <ul className="cc-help-rows" data-testid="console-capabilities-card" aria-label="What you can do here">
      <li title="A panel writes the plan; an agent builds, tests and opens a PR.">
        <b>Build</b><span>describe it, BOSS builds it</span>
      </li>
      <li title="BOSS answers from live state, and acts only when you press.">
        <b>Talk to BOSS</b><span>ask about your work</span>
      </li>
      <li title="Shipping, merging and failed steps wait here for you.">
        <b>Approvals</b><span>what waits on you</span>
      </li>
      {onMore ? (
        <li>
          <button type="button" className="ag-link" aria-haspopup="dialog" aria-expanded={expanded}
                  aria-controls={expanded ? controls : undefined}
                  onClick={(event) => onMore(event.currentTarget)}>Getting started</button>
        </li>
      ) : null}
    </ul>
  );
}
