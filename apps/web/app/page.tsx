
import { changeHref, linkTarget } from "../lib/repo-links";
import { networkTrustedConsole } from "../lib/console-session";
import { accessForArea } from "../lib/identity/area-access";
import { checkWith } from "../lib/identity/check";
import { enrolHref, needsEnrolment, signInAgainHref } from "../lib/identity/enrolment";
import { EnrolmentGate } from "../components/identity/enrolment-gate";
import { ORG_ONBOARD_PERMISSION } from "./org-gate-permission";
import { snapshotFrom } from "../lib/identity/contract";
import { loadIdentityCached } from "../lib/identity/server-cache";
import { enterLiveProof, liveProofFor } from "../lib/feed-cache";
import { identityStubEnabled } from "../lib/identity/stub/enabled";
import { isAreaId } from "../lib/area-ids";
import { CheckinCard } from "./improve/checkin-card";
import { cookies, headers } from "next/headers";
import {
  areasToRender,
  CLIENT_FED_AREAS,
  FULL_AREA_COOKIE,
  isFullDocumentRequest,
  LOADED_AREAS_COOKIE,
  parseLoadedAreas,
} from "../lib/area-loading";
import { KeptArea } from "./kept-area";
import { keptScopeOf } from "../lib/area-loading";
import {
  createReplayBundleAction,
  createBreakGlassGrantAction,
  createComplianceEvidenceBundleAction,
  createDeadletterIncidentAction,
  createDeadletterRemediationAction,
  createOpsDigestAction,
  installAgentModuleAction,
  installPackAction,
  dryRunOutboxMessageAction,
  queueOutboxMessageAction,
  refreshHealthSnapshotAction,
  revokeBreakGlassGrantAction,
  rollbackAgentModuleAction,
  submitOutboxDraftAction,
  submitCommandAction,
  uninstallAgentModuleAction,
  upsertEnterpriseIdentityProviderAction,
  upsertEnterpriseIdentityRolloutPolicyAction,
  upsertEnterpriseScimGroupAction,
  upsertEnterpriseScimUserAction,
  upsertCommsChannelPolicyAction,
  upsertOrgMemberAction,
} from "./actions";
import ConsoleShell from "./ConsoleShell";
import { OwnerSwitchBanner } from "./owner-switch-banner";
import { resolveDeepLinkOwnerOnServer } from "../lib/console-owner-server";
import {
  CommunityIncludedBadge,
  SurfaceHeading,
} from "./edition-ui";
import { OnboardingHelpCard } from "./onboarding-help-card";
import { BossAgentHome } from "./boss-agent-home";
import { WorkBoard, WorkflowHealth } from "./workflow-ui";
import { MissionAgentRoster, MissionTaskBoard } from "./mission-operations-ui";
import { ReportsView } from "./reports-ui";
import { formatDateTime as formatDateTimeShared } from "../lib/datetime";
import { fetchAuditSummary } from "../lib/audit";
import { emptyArtifactFeed, fetchArtifactFeed } from "../lib/artifacts";
import { fetchAgentModuleFeed } from "../lib/agent-modules";
import { fetchAgentStudioFeed } from "../lib/agent-studio";
import { AgentProcesses } from "./agent-process-ui";
import { ProcessManager } from "./process-manager-ui";
import { LogExplorer } from "./activity/log-explorer";
import { ActivityTabs } from "./activity/tool-calls";
import { GovernHome } from "./govern/govern-home";
import { SelfFixesHome } from "./self-fix/self-fixes-home";
import { AgentOpsHome } from "./agent-ops/agent-ops-home";
import { DeliveryWorkflows } from "./delivery-workflows-ui";
import { fetchWorkOrchestrationFeed } from "../lib/work-orchestration";
import { WorkOrchestration } from "./work-orchestration-ui";
import { PackExportButton, PackImportForm } from "./packs-import-ui";
import { DecisionInbox } from "./decision-inbox-ui";
import { emptyInboxFeed, fetchInboxFeed, fetchOutboxFeed } from "../lib/comms";
import {
  loadAssuranceAreaData,
  ASSURANCE_AREA_IDS,
} from "../lib/area-data";
import { fetchLatestCanary } from "../lib/canaries";
import { CanaryCard } from "./canary-ui";
import { fetchDashboard } from "../lib/dashboard";
import { DashboardPanel } from "./dashboard-ui";
import { fetchPolicyEvals, fetchRunTrace } from "../lib/safety";
import { PolicyEvalList, AnomalyScanCard, RunTraceViewer } from "./safety-ui";
import { fetchLatestEval } from "../lib/evals";
import { fetchSkillInvocations } from "../lib/skill-invocations";
import {
  EvalHarnessCard,
  AutonomyEvaluateCard,
  RouterHealthCard,
  SkillInvokeCard,
} from "./phase2-ui";
import { fetchAckState } from "../lib/comms-ack";
import { fetchWipStatus } from "../lib/factory";
import {
  InboxAckCard,
  SlackToolsCard,
  FactoryScaleCard,
} from "./phase3-ui";
import { fetchChaosRuns } from "../lib/chaos";
import { ChaosCard } from "./phase4-ui";
import { fetchPlans } from "../lib/plans";
import { PlansCard } from "./plans-ui";
import { fetchBreakGlassGrantFeed } from "../lib/break-glass";
import { fetchChangeJournalFeed } from "../lib/change-journal";
import { fetchDeadletterFeed } from "../lib/deadletters";
import { emptyDecisionFeed, fetchDecisionFeed, parseDecisionInboxFilter, type DecisionFeedItem } from "../lib/decisions";
import { emptyActivityFeed, fetchActivityFeed } from "../lib/events";
import { fetchHealthSnapshotFeed } from "../lib/health-snapshots";
import { fetchMemberFeed, fetchOrgMemberFeed } from "../lib/members";
import { emptyMeetingFeed, fetchMeetingFeed } from "../lib/meetings";
import { researchRunParam } from "../lib/research-panels";
import { fetchMetatronQuery } from "../lib/metatron";
import { fetchOpsQueueFeed } from "../lib/ops";
import { fetchLiveJobsFeed } from "../lib/live-jobs";
import { LiveJobsCard } from "./live-jobs-ui";
import { fetchQaScorecardFeed } from "../lib/qa-scorecard";
import { QaScorecardIsland } from "./qa-scorecard-ui";
import { fetchWorkflowFeed } from "../lib/workflows";
import { WorkflowRegistryView } from "./workflow-registry-ui";
import { fetchReportSummary } from "../lib/reports";
import { fetchAgentRuns } from "../lib/agent-runs";
import { fetchTaskOutputs } from "../lib/outputs";
import { fetchCapabilities } from "../lib/capabilities";
import { CapabilitiesView } from "./capabilities-ui";
import { fetchMeetingRooms } from "../lib/meeting-rooms";
import { MeetingsHome } from "./meeting-room-ui";
import { fetchCodeTasksFeed, slimRunForFactory, fetchPreviews, fetchQaBenchmarkApps, structuredCodeTaskTests } from "../lib/code-tasks";
import { CodeTasksHome } from "./code-tasks-ui";
import { WorkforceArea } from "./workforce-ui";
import { consoleParams, searchParamsFrom } from "./legacy-areas";
import { emptyOrgChart, emptyWorkforce, fetchOrgChart, fetchWorkforce } from "../lib/v2/workforce";
import { ShepherdConsole } from "./shepherd-ui";
import { getShepherdOverviewAction } from "./actions";
import { InfraHome } from "./infra/infra-home";
import { ProjectsHome } from "./projects/projects-home";
import { ProjectPage } from "./projects/project-page";
import { ObsHome } from "./observability/obs-home";
import { GraphArea } from "./knowledge/graph-area";
import { KgLifecycleCard } from "./knowledge/kg-lifecycle";
import { ProjectStartCard } from "./start-project/project-start";
import { fetchReliabilityFeed } from "../lib/reliability";
import { fetchAiSreCapabilities } from "../lib/ai-sre";
import { AiSreHome } from "./ai-sre-ui";
import { FoundationsScreen, ComponentsScreen } from "./design-system-showcase";
import { buildAgentRoster } from "../lib/roster";
import { TZ_COOKIE, fetchCommandCenterApps, fetchCommandCenterView } from "../lib/command-center-view-server";
import { CommandCenter } from "./command-center-ui";
import { BuildHome } from "./build-home";
import { ReliabilityHome } from "./reliability-ui";
import { HealthHome } from "./vigil/health-home";
import { TasksHome } from "./vigil/tasks-home";
import { AssuranceCenter } from "./assurance-ui";
import { fetchAssuranceFeed } from "../lib/assurance";
import { fetchDiscoveriesFeed } from "../lib/discoveries";
import { DiscoveriesHome } from "./discoveries-ui";
import { SetupBoard } from "./setup/setup-board";
import { SetupArea } from "./events/events-home";
import { fetchSetupSummary, landingArea } from "../lib/setup-server";
import { KitHome } from "./skills/kit-home";
import { MemoryHome } from "./memory-ui";
import { fetchPipelineData } from "../lib/pipeline-profiles";
import { fetchSandboxFeed } from "../lib/sandboxes";
import { SandboxesHome } from "./sandboxes-ui";
import { AreaLink } from "./area-link";
import { Suspense } from "react";
import { AreaStreaming } from "./area-streaming";
import { AreaFrame } from "./area-frame";
import { fetchOrgs } from "../lib/orgs";
import { OrgGate, OrgReconnect } from "./org-gate";
import { ORG_COOKIE, resolveConsoleOrg } from "../lib/console-org";
import { fetchApprovalRules } from "../lib/approval-rules";
import { ApprovalRulesView } from "./approval-rules-ui";
import { emptyPackFeed, fetchPackFeed } from "../lib/packs";
import { fetchGitHubOperationsFeed } from "../lib/github-operations";
import { GitHubOperations } from "./github-operations-ui";
import { fetchRepoActivity } from "../lib/repo-activity";
import { RepoActivityPanel } from "./repo-activity-ui";
import { fetchProjectFeed } from "../lib/projects";
import { emptyReceiptFeed, fetchReceiptFeed } from "../lib/receipts";
import { emptyRoleFeed, fetchRoleFeed } from "../lib/roles";
import { emptySelfImprovementFeed, fetchSelfImprovementFeed } from "../lib/self-improvement";
import { ImprovementProgramsPanel } from "./improvement-programs-ui";
import {
  extractSoftwareFactoryArtifactEvidence,
  extractSoftwareFactoryDecisionEvidence,
} from "../lib/software-factory";
import { emptySkillFeed, fetchSkillFeed } from "../lib/skills";
import { controlPlaneOnline, fetchStatus } from "../lib/status";
import { emptyTaskFeed, fetchTaskFeed } from "../lib/tasks";
import { API_URL, PROJECT_ID } from "../lib/client";
import { SubmitButton } from "./submit-button";
import { fetchIdentityProvidersFeed } from "../lib/identity-providers";
import { fetchIdentityRegistryFeed } from "../lib/identity-registry";
import { IdentityProvidersCatalogView } from "./identity-providers-ui";
import { fetchOncallSreStatus } from "../lib/oncall-sre";
import { OncallSreHome } from "./oncall-sre-ui";
import {
  fetchLatestSecurityScan,
  fetchSecurityScanners,
} from "../lib/security-scan";
import { SecurityScanCard } from "./security-scan-ui";
import {
  fetchReleaseBoard,
  fetchReleaseStatus,
  fetchReleases,
} from "../lib/release-planning";
import { ReleasePlanningPanel } from "./release-planning-ui";
import { fetchKnowledgeGraphFeed } from "../lib/knowledge-graph";
import { KnowledgeGraphPanel } from "./knowledge-graph-ui";
import { KnowledgeMovedCard } from "./knowledge/moved-card";
import { AskBossHero } from "./ask-boss-hero";
import { ActionForm } from "./client-forms";
import { actorWords } from "../lib/actor-words";
function formatMicros(amount: unknown): string {
  if (typeof amount !== "number") {
    return "n/a";
  }
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  }).format(amount / 1_000_000);
}

function metadataString(
  metadata: Record<string, unknown>,
  key: string,
): string | undefined {
  const value = metadata[key];
  return typeof value === "string" && value.trim() ? value : undefined;
}

// A decision's words come from decision-inbox-ui (recommendationLines): one place, one line
// per fact, never sentences joined with spaces (validation-review SPEC §0 #1).

function roleInitials(name: string): string {
  const words = name.replace(/[_-]+/g, " ").trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "CP";
  const initials =
    words.length === 1 ? words[0].slice(0, 3) : words.map((word) => word[0]).join("").slice(0, 3);
  return initials.toUpperCase();
}

// Relative "waited Xm" labels use ClientRelativeTime (absolute UTC on SSR,
// relative after mount) so decision-queue rows never trip React #418.

// Command Center coordination graph: the handoff's node positions (percent of
// the stage) with their SVG line endpoints (520x340 viewBox) and staggered
// animation periods.
const CC_NODE_SPOTS = [
  { left: 23, top: 24, lineX: 120, lineY: 80, spinSeconds: 3, flowSeconds: 1.1 },
  { left: 77, top: 23, lineX: 400, lineY: 78, spinSeconds: 3.4, flowSeconds: 1.3 },
  { left: 17, top: 68, lineX: 90, lineY: 230, spinSeconds: 2.8, flowSeconds: 1.5 },
  { left: 83, top: 71, lineX: 430, lineY: 240, spinSeconds: 3.2, flowSeconds: 1.2 },
  { left: 38, top: 85, lineX: 200, lineY: 290, spinSeconds: 3.6, flowSeconds: 1.6 },
] as const;

function formatMsDuration(ms?: number): string {
  if (!ms || ms <= 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${Math.round(s % 60)}s`;
}

function formatDateTime(value?: string): string {
  return formatDateTimeShared(value, "Unknown time");
}

function titleCaseToken(value: string): string {
  return value.replaceAll("_", " ");
}

function riskLabel(risk: Record<string, unknown>): string {
  const title = typeof risk.title === "string" ? risk.title : "Unspecified risk";
  const severity =
    typeof risk.severity === "string" ? risk.severity.toUpperCase() : "UNKNOWN";
  return `${severity} / ${title}`;
}

function entitlementBadge(
  source: {
    effectiveStatus: string;
    runtimeSupported: boolean;
    credentialPresent: boolean;
    capacityState?: string;
  },
): string {
  if (
    source.capacityState === "exhausted" ||
    source.capacityState === "rate_limited" ||
    source.capacityState === "blocked"
  ) {
    return titleCaseToken(source.capacityState);
  }
  if (source.effectiveStatus === "active") {
    return "active";
  }
  if (source.runtimeSupported && !source.credentialPresent) {
    return "credentials required";
  }
  if (source.runtimeSupported) {
    return "adapter ready";
  }
  return "registry only";
}

function entitlementDetail(
  source: {
    runtimeSupported: boolean;
    credentialPresent: boolean;
    credentialRef?: string;
    authMethod?: string;
    connectionStatus?: string;
    connectionRef?: string;
    capacityState?: string;
    capacityResetAt?: string;
  },
): string {
  const authMethod = titleCaseToken(source.authMethod ?? "unknown");
  const capacity = `Capacity ${titleCaseToken(source.capacityState ?? "unknown")}${
    source.capacityResetAt ? ` until ${formatDateTime(source.capacityResetAt)}` : ""
  }`;
  if (source.authMethod?.includes("oauth")) {
    if (source.connectionStatus === "connected" && source.credentialPresent) {
      return `${authMethod} connected through ${
        source.connectionRef ?? source.credentialRef ?? "official session"
      }. ${capacity}.`;
    }
    return `${authMethod} is available, but no active official session is connected. ${capacity}.`;
  }
  if (source.runtimeSupported && source.credentialPresent) {
    return `Adapter support is enabled and ${authMethod} credentials are present. ${capacity}.`;
  }
  if (source.runtimeSupported && !source.credentialPresent) {
    return source.credentialRef
      ? `Adapter support is enabled, but ${source.credentialRef} is not configured.`
      : "Adapter support is enabled, but credentials are missing.";
  }
  return "This source is currently registry inventory only and cannot execute work.";
}

function routingRejectionSummary(rejectedSources: Array<Record<string, unknown>>): string {
  const summary = rejectedSources
    .slice(0, 3)
    .map((source) => {
      const sourceId = typeof source.source_id === "string" ? source.source_id : "source";
      const reason = typeof source.reason === "string" ? source.reason : "rejected";
      const capacityState =
        typeof source.capacity_state === "string" ? ` / ${source.capacity_state}` : "";
      return `${sourceId}: ${reason}${capacityState}`;
    });
  return summary.length > 0 ? summary.join("; ") : "No rejected-source details recorded.";
}

type HomePageProps = {
  searchParams?: Promise<Record<string, string | string[] | undefined>>;
};

function getParam(value: string | string[] | undefined): string | undefined {
  if (typeof value === "string" && value.trim()) {
    return value.trim();
  }
  if (Array.isArray(value) && typeof value[0] === "string" && value[0].trim()) {
    return value[0].trim();
  }
  return undefined;
}

/** What a gated feed says when this render does not show its area: the same shape its unreachable
 *  path returns, and no round trip. */
const NOT_REQUESTED = "not requested";
function gate<T>(active: boolean, load: () => Promise<T>, empty: () => T): Promise<T> {
  return active ? load() : Promise.resolve(empty());
}

export default async function HomePage({ searchParams }: HomePageProps) {

  // START INDEPENDENT WORK TOGETHER.
  //
  // These were seven sequential awaits, each a full round-trip before the next began. Measured,
  // that is where the load time lived: cold TTFB 22s, but with every feed served from memory
  // the SAME page renders in 1.9s, so ~20 of the 22 seconds was waiting, not working. And the
  // waiting was not the API's fault: it serves 82 concurrent requests in 1.6s, and Node issues
  // 82 in 0.8s. The page simply asked for them one at a time.
  //
  // The delivery pipeline, deployment health, secrets, deployments and the observability stack
  // (an SSH probe to a host) used to be fetched here on EVERY render of EVERY area, ungated.
  // Infra and Observability fetch their own ETag'd views client-side now (infra-observability
  // spec §6.6), and one-area-per-fetch.test.ts fails if they come back.
  //
  // .catch(() => null) is preserved per-feed: one dead panel must never take the console with
  // it, and Promise.all would reject the batch if any of them threw.
  //
  // WHO IS ASKING AND WHICH ORGS EXIST ARE ASKED TOGETHER (console-latency fix, 2026-10-09). The
  // render opened with FIVE sequential round trips before its first feed: the Task Shepherd's
  // overview (read by one area), then /me + /me/permissions, then /v1/orgs, then the setup
  // summary, then the project's permissions. The overview now waits for `needs("shepherd")`; the
  // identity reads and the org list start at once; setup and the project's permissions together.
  // A dead session still signs in before anything is RENDERED from the org list (the
  // checks below come first), and the org list is a read the API refuses it anyway.
  const identityFirstP = loadIdentityCached(null);
  const orgsP = fetchOrgs();
  const [
    rawSearchParams,
    requestHeaders,
    requestCookies,
  ] = await Promise.all([
    searchParams ? Promise.resolve(searchParams).then((v) => v) : Promise.resolve(undefined),
    headers(),
    cookies(),
  ]);
  // A RETIRED SURFACE NEVER RENDERS. Agent Studio, Team structure and the Workflow area's old
  // tabs are rewritten to where they live now before anything is fetched for them; one table,
  // shared with the shell's link handler (app/legacy-areas.ts).
  //
  // RENDERED, NOT REDIRECTED. A redirect() here runs after the shell has started streaming and
  // reached the browser as a 500 on an existing install (`?area=govern`, `?area=workflows`). The page
  // renders what the URL MEANS (consoleParams: aliases resolved, an unknown area → the Command
  // Center); the middleware's 307 and the shell's URL sync rewrite the address bar.
  const resolvedSearchParams: Record<string, string> = Object.fromEntries(
    consoleParams(searchParamsFrom(rawSearchParams)).params);
  // AN ENROLMENT-ONLY SESSION sees the way to enrol, not a console of refusals (H1).
  const enrolment = await identityFirstP;
  if (needsEnrolment(enrolment.me, enrolment.problem)) {
    const enrolBack = new URLSearchParams(resolvedSearchParams).toString();
    return <EnrolmentGate href={enrolHref(enrolBack ? `/?${enrolBack}` : "/")} />;
  }
  // A DEAD SESSION SIGNS IN, before the org list is asked for (lib/identity/enrolment.ts
  // signInAgainHref). RENDERED, NOT REDIRECTED (see above): a page that sends the browser on,
  // keeping its place.
  const back = new URLSearchParams(resolvedSearchParams).toString();
  const signIn = signInAgainHref(enrolment.problem, back ? `/?${back}` : "/");
  if (signIn) {
    return (
      <main className="idn-auth" data-testid="sign-in-again">
        <meta httpEquiv="refresh" content={`0;url=${signIn}`} />
        <a className="idn-big p" href={signIn}>Sign in again</a>
      </main>
    );
  }
  // THE SESSION IS PROVEN LIVE FOR THIS REQUEST: /me and /me/permissions answered just now, fresh
  // (lib/feed-cache.ts never keeps an identity read). For the rest of this render a feed this
  // session fetched at this same identity epoch within the last few seconds may be reused , 
  // a revoked session never gets here, and a role change moves the epoch (lib/feed-cache.ts).
  if (enrolment.me && enrolment.org && !enrolment.problem) {
    enterLiveProof(await liveProofFor(requestHeaders.get("cookie"), enrolment.org.epoch));
  }
  const requestedProjectId =
    getParam(resolvedSearchParams?.project_id) ?? PROJECT_ID;
  const requestedArea = getParam(resolvedSearchParams?.area);
  // RENDER THE AREA THE OPERATOR ASKED FOR, AND NOT THE OTHER THIRTY-NINE.
  //
  // Measured on the live box: 8.3 MB of HTML and ~9s of server render per load, 78% of it an
  // RSC payload carrying every area at once, Discovery 949 KB, Task Shepherd 431 KB,
  // Decisions 326 KB, all of it parsed and hydrated by the operator's machine, all but one
  // hidden by a CSS rule. The data was never the problem: every feed answers in 83, 235 ms.
  //
  // This was only possible once the sidebar started navigating (see ConsoleShell.go): while it
  // switched areas with pushState and no server round-trip, whichever area the server happened
  // to render for decided what data existed for the session, so nothing could be left out.
  //
  // The default is `overview`, matching the rail's own default, so a URL with no `?area=` still
  // lands somewhere real.
  const shownArea = requestedArea && requestedArea.trim() ? requestedArea.trim() : "overview";

  // A CLICK ON THE RAIL DOES NO WORK. THAT IS THE REQUIREMENT, AND IT OUTRANKS PAYLOAD SIZE.
  //
  // Rendering one area per request cut this page from 8.3 MB to 25-235 KB, and it made every
  // menu click cost a server round trip AND a full React teardown, ~50 components unmounted
  // and ~50 mounted, every time. Reported over and over, in escalating terms, ending at "it is
  // taking really really horrible time to load". Three separate attempts to buy the latency
  // back (keeping the outgoing area painted, hover prefetch, a client router cache) each fixed
  // part of it and none fixed the cost that matters, because the cost that matters is React
  // rebuilding the screen, and no amount of caching the payload avoids that.
  //
  // Before the split, all forty areas were in the DOM and `main[data-active=X]` revealed one
  // with CSS. A click did no fetching, no unmounting and no mounting. It was instant, and the
  // operator says plainly that it was fine.
  //
  // So it goes back. `shows`/`needs` stay as the single seam this decision lives behind: this
  // is two lines to flip, not a rewrite to undo, if the trade is ever worth revisiting.
  //
  // What it costs, stated honestly rather than discovered later: the first load is ~8 MB again
  // and takes several seconds, and every area's feeds are fetched whether or not you open it.
  // That is one slow load per session instead of a slow response to every click.
  //
  // AND THEN IT WENT LAZY, WITHOUT GIVING THE CLICK BACK. Both ends of this trade were reported
  // as unusable, and neither is necessary (see lib/area-loading.ts). A browser load renders the
  // requested area alone, so the first paint is one area's worth instead of 6-9 seconds. The
  // first time the operator opens another area, the shell adds it to a session cookie, shows a
  // real loading state and refreshes; from then on this renders every area the session has
  // opened, at the same tree positions, so the ones on screen update rather than remount and a
  // second click on them is the old pure CSS reveal.
  const requestedDecisionFilter = parseDecisionInboxFilter(
    getParam(resolvedSearchParams?.decision_filter),
  );
  const requestedWorkTask = getParam(resolvedSearchParams?.task);
  // WHO THE OPERATOR CLICKED "ASK" ON. Without this the Agents area answers as BOSS in
  // general, however specific the name on the card was.
  const requestedRole = getParam(resolvedSearchParams?.role);
  // WHICH DOSSIER, not the shelf of dossiers. The research step links here knowing its
  // discovery id, but the page kept the open dossier in local state alone, so every link
  // landed on the list and the operator had to go and find the run they had just clicked.
  // `run` as well as `discovery`, because that is the name the workflow step already sends.
  // ONLY A DOSSIER'S ID. `run=` is shared: Panels reads a meeting run there (mrun_) and the
  // Factory a code task (crun_), and taking those as a dossier sent Research looking for a
  // dossier called mrun_…, a not-found it then kept asking about.
  const requestedDiscovery = researchRunParam(
    getParam(resolvedSearchParams?.discovery), getParam(resolvedSearchParams?.run));
  const metatronQuestion = getParam(resolvedSearchParams?.q);
  const metatronTaskId = getParam(resolvedSearchParams?.task_id);
  const metatronDecisionId = getParam(resolvedSearchParams?.decision_id);
  const requestedActorId = getParam(resolvedSearchParams?.actor);
  const traceRunId = getParam(resolvedSearchParams?.trace_run);
  // ---- Organization gate ----------------------------------------------------
  // An org must be selected before entering the console; all data is scoped to
  // the selected org's project. No org in the URL → show the org picker.
  // ACCEPT BOTH SPELLINGS.
  //
  // The console reads ?org=, but links and bookmarks carrying ?org_id= exist (one shipped from
  // the Ask BOSS panel). The failure is nasty out of proportion to the typo: the org resolves
  // to nothing, the operator is dropped on the picker mid-session, and OrgGate's stored-org
  // effect redirects back a second later, so it reads as the console randomly logging you out
  // and recovering. Treating org_id as an alias makes that class of link harmless.
  const requestedOrgId =
    getParam(resolvedSearchParams?.org) || getParam(resolvedSearchParams?.org_id);
  const orgs = await orgsP;
  // A URL WITHOUT AN ORG MEANS THE ORG THIS SESSION IS IN (lib/console-org.ts). Only a genuine
  // choice, `?pick=1`, or nothing remembered among several orgs, draws the picker; a link or
  // a page load that lost `?org=` no longer flashes it mid-session.
  const pickRequested = getParam(resolvedSearchParams?.pick) === "1";
  const rememberedOrgId = pickRequested ? undefined : requestCookies.get(ORG_COOKIE)?.value;
  const selectedOrg = resolveConsoleOrg({
    requested: requestedOrgId, pick: pickRequested, remembered: rememberedOrgId, orgs: orgs.items,
  });
  const heldOrgId = requestedOrgId || rememberedOrgId;
  if (!selectedOrg) {
    // A transient API failure must NOT dump an in-session operator back to the org
    // picker (it destroys their console state mid-work). URL names an org + the org
    // list didn't load => hold the session and retry, don't re-gate.
    // AN EMPTY ORG LIST IS NOT NEWS THAT YOUR ORG IS GONE.
    //
    // fetchOrgs reports apiReachable:true whenever the call returns at all, so a degraded read
    // that yields zero orgs looks identical to a genuinely empty account. OrgGate then opens
    // the ONBOARDING form, and an operator working mid-session is shown "Onboard a new
    // organization" where their workspace used to be. That is the screenshot, and it reads as
    // data loss rather than as a blip.
    //
    // If the URL names an org and the list came back EMPTY, the list is wrong, not the URL:
    // hold the session and retry. A non-empty list that simply lacks this org is a real
    // mismatch and still falls through to the picker, so a bad link cannot retry forever.
    if (heldOrgId && (!orgs.apiReachable || orgs.items.length === 0)) {
      return (
        <Suspense fallback={null}>
          <OrgReconnect
            orgId={heldOrgId}
            reason={orgs.blockedReason ?? (orgs.items.length === 0 ? "the org list came back empty" : undefined)}
          />
        </Suspense>
      );
    }
    // THE CARD MIRRORS THE API (POST /v1/orgs is `org:update`): a person who cannot onboard an
    // organization is not offered the form. Unknown (identity unreadable) offers it; the API decides.
    const gateIdentity = await loadIdentityCached(null);
    const onboard = gateIdentity.org ? checkWith(snapshotFrom(gateIdentity.org), null, null, ORG_ONBOARD_PERMISSION) : null;
    return (
      <Suspense fallback={null}>
        <OrgGate orgs={orgs.items} canOnboard={onboard ? { allowed: onboard.allowed, reason: onboard.reason } : undefined} />
      </Suspense>
    );
  }
  const activeOrgId = selectedOrg.org_id;
  const activeOrgName = selectedOrg.org_name;
  // ANOTHER PROJECT OF THIS ORG, BY LINK (?project_id=). A template's lab project (an
  // insecure-by-design training app, built apart from real apps) is a project of its own; with
  // only the org's own project reachable, its run was in no Workflows or Factory anyone could
  // open. Honoured only for a project the person can list in this org; anything else is the
  // org's own project, as before.
  // Build L: RESOLVE BEFORE FETCH. A deep link that opens an object by id (?build=, ?meeting=,
  // ?wfr=/?run=, ?decision=, ?self_fix=, ?escalation=, ?thread=) used to render against whichever
  // project happened to be selected, the wrong one, and then flip to "Can't reach BOSS" when
  // that object's feeds 404'd. Before the fan-out below reads activeProjectId, ask the control
  // plane which project the object actually belongs to and switch to it. Fails open (keeps the
  // current project) so a resolver hiccup never blocks the console.
  const explicitProjectId = getParam(resolvedSearchParams?.project_id)?.trim() || null;
  const currentSearch = `?${new URLSearchParams(resolvedSearchParams).toString()}`;
  const ownerResolution = await resolveDeepLinkOwnerOnServer(
    currentSearch, explicitProjectId ?? selectedOrg.project_id);
  const resolvedOwnerId = ownerResolution.switched && ownerResolution.projectId
    ? ownerResolution.projectId : null;
  const askedProjectId = resolvedOwnerId ?? explicitProjectId;
  // THE OPERATIONS PROJECT'S DECISIONS NEED A PERSON (re-test after #549: a health-skill approval
  // could not be answered from the console). Approvals, and a link that opens a decision, may open
  // that internal project; nothing else lists it.
  // A deep link the resolver traced to that project (a decision, a workflow run whose step needs a
  // retry) opens it too: the object lives there.
  // Workflows may open it too (BOSSAPP-1689): Operation Vigil's workflows live there, and the
  // Library's Operations section and every Vigil task and run link to them. Only a viewer who can
  // read that project gets it back from the project feed; anyone else stays where they were.
  // Skills & MCP too: Vigil's MCP servers (Atlassian, Grafana) are registered there, and a person
  // signs in to a per-person one from its drawer ("Use my own account"); Vigil's Connections (MCP)
  // and the Library's Operations section link to it. The same rule: a viewer who cannot read the
  // project never gets it back from the feed and stays where they were.
  const opensDecisions = ["approvals", "decisions", "delivery_workflows", "skills"].includes(String(requestedArea ?? ""))
    || Boolean(getParam(resolvedSearchParams?.decision)) || Boolean(resolvedOwnerId);
  // Vigil's MCP setup link targets its Operations project, which is hidden from the picker.
  const opensProjectMcp = requestedArea === "skills" && explicitProjectId === askedProjectId;
  const otherProjectFeed = askedProjectId && askedProjectId !== selectedOrg.project_id
    ? await fetchProjectFeed(askedProjectId, opensDecisions || opensProjectMcp ? askedProjectId : null) : null;
  const otherProject = otherProjectFeed?.items.find(
    (p) => p.id === askedProjectId && p.orgId === selectedOrg.org_id) ?? null;
  const activeProjectId = otherProject ? otherProject.id : selectedOrg.project_id;
  // FIRST SIGN-IN LANDS WHERE THE WORK IS. With no `area` asked for and setup not ready, the
  // console opens on Setup; once ready the default is the Command Center as before.
  // The same read feeds the rail badge, so the two cannot disagree.
  // Who may open what at this project is read alongside the setup summary, not after it.
  const identityP = loadIdentityCached(activeProjectId);
  // SETUP'S SUMMARY IS OFF THE CRITICAL PATH (console navigation perf, 2026-12-08). It was awaited
  // here, before a single feed started, on every render: GET /v1/setup answered in 0.2-3.7 s on
  // the laptop install (time-boxed at 1.5 s), so every rail click's first byte waited up to 1.5 s
  // for a rail badge. Only a URL that names no area needs it first (where to land); otherwise it
  // runs beside the feeds and is awaited with them, for the badge.
  const setupSummaryP = fetchSetupSummary(activeProjectId);
  const needsLanding = !(requestedArea && requestedArea.trim());
  // RENDERED, NOT REDIRECTED (same class as the aliases above): the landing area is the one
  // this render shows and the shell opens; no redirect() after the shell has streamed.
  const landing = needsLanding ? landingArea(requestedArea, await setupSummaryP) : null;
  const initialArea = landing ?? requestedArea;
  const loadedAreas = areasToRender({
    requested: landing ?? shownArea,
    cookie: requestCookies.get(LOADED_AREAS_COOKIE)?.value,
    fullDocument: isFullDocumentRequest((name) => requestHeaders.get(name)),
  });
  // WHO IS SIGNED IN, AND WHAT THEY MAY OPEN (IDENTITY.md §6.5). Read before any area's feeds:
  // an area the viewer cannot open is neither fetched nor rendered, the shell shows
  // <AccessDenied> for it, so no area loads and then 403s.
  const identity = await identityP;
  const identityUnavailable = !identity.org;
  const orgSnap = identity.org ? snapshotFrom(identity.org) : null;
  const projectSnap = identity.project ? snapshotFrom(identity.project) : null;
  const openable = (area: string) => {
    if (identityUnavailable || !isAreaId(area)) return true;
    const access = accessForArea(area);
    return !("permission" in access) || [access.permission, ...(access.alsoBy ?? [])]
      .some((p) => checkWith(orgSnap, projectSnap, activeProjectId, p).allowed);
  };
  // A SOFT MOVE RENDERS AND READS ONLY THE AREA ASKED FOR (1.4.1-pre: 11 of 13 moves over 2 s
  // waited on this render, which fetched every feed of the asked area AND of every kept
  // server-fed area, then shipped them all). The areas the session keeps are already in the
  // browser: each is a <KeptArea> placeholder here (no feed read, nothing rendered) and the client
  // shows what it already holds for it (app/kept-area.tsx). Rendered in full: the asked area, the
  // client-fed ones (they read nothing here), and one the shell asks for by name
  // (FULL_AREA_COOKIE: the draft-keeping refresh, whose URL still names the area left behind).
  const fullAreas = new Set<string>([landing ?? shownArea, ...CLIENT_FED_AREAS,
    ...parseLoadedAreas(requestCookies.get(FULL_AREA_COOKIE)?.value)]);
  const shows = (area: string) => loadedAreas.has(area) && openable(area) && fullAreas.has(area);
  const needs = (...areas: string[]) => areas.some((area) => shows(area));
  const keptOnly = (area: string) => loadedAreas.has(area) && openable(area) && !fullAreas.has(area);
  // HEALTH & REPORTS HOLDS WHAT RELIABILITY AND AI SRE WERE (BOSSAPP-1678): their feeds are read
  // only when the tab that shows them is open (`view=incidents`, `view=sre`), never for the fleet
  // overview. AI SRE's ledger is the slowest read in the console (~4.5 s).
  const healthView = getParam(resolvedSearchParams?.view) ?? "health";
  const needsIncidents = needs("health") && healthView === "incidents";
  const needsSre = needs("health") && healthView === "sre";
  // Held blocks are only ever shown to whom they were drawn for, as they were (app/kept-area.tsx):
  // the project, the person, and their org permission epoch (a role change bumps it).
  const keptScope = keptScopeOf(activeProjectId, identity.me?.principal_id, identity.org?.epoch);
  // LOAD ONLY WHAT THIS AREA NEEDS.
  //
  // Every area paid for every other: one render fetched ~70 feeds and shipped 8.38 MB in
  // 20-25s on a QUIET box, and the console's own fetches timing out is what produced several
  // "API unreachable" reports about a healthy API.
  //
  // These loaders were written in August and never wired in; the test asserting the wiring has
  // been red ever since. Substituted BY POSITION into the fan-out below rather than lifted out
  // of it: that array has 79 entries destructured positionally, and re-ordering it would
  // silently swap two feeds, a far worse failure than the one being fixed.
  // THE PACKS FOLLOW `needs`, NOT THE AREA THE SERVER WAS ASKED FOR.
  //
  // They were gated on `?area=` while every area renders and the rail switches client-side, so
  // the area you LANDED on decided what Govern and System Configuration could show for the whole
  // session. Seen live on boss-1: land on Skills and MCP, open Govern, "FinOps summary
  // unavailable"; land on Govern, open System Configuration, "MCP registry unavailable." while
  // Skills listed three servers. Data that was simply not requested rendered as a failure.
  // `needs` is the one seam that decides what a render fetches, so the packs ask it too.
  const assuranceActive = needs(...ASSURANCE_AREA_IDS);
  // Read by the Task Shepherd area alone; it was the render's first, sequential, round trip.
  const shepherdOverviewP = needs("shepherd")
    ? getShepherdOverviewAction().catch(() => null) : Promise.resolve(null);
  // ALWAYS FETCHED, deliberately.
  //
  // The sidebar switches area with history.pushState and NO server round-trip, so whichever
  // area the server happened to render for decides what data exists for the whole session.
  // Any conditional here means: land on Org Chart, click Workforce, and the panel says "Open
  // Workforce to load it" until you hard-reload. I tried gating on the requested area and then
  // on isAreaActive, and both left that hole open from a different starting point.
  //
  // These are two bounded single calls (~0.8s each, measured) running inside the same
  // Promise.all as the other ~30 feeds, so the cost is a rounding error against the render
  // they join. Correctness beats an optimisation nobody can see.
  // EVERYTHING BELOW NEEDS activeProjectId AND NOTHING ELSE, SO IT ALL STARTS NOW.
  //
  // Measured: 6.5 seconds to first byte, and the feeds themselves total only ~0.8 MB and under
  // a second each. The time was not fetch volume, it was EIGHT sequential `await Promise.all`
  // batches, each waiting for the slowest member of the one before it, when the only real
  // dependency in the chain is searchParams -> orgs -> activeProjectId -> everything.
  //
  // These are started here, together, and awaited where their values are used. The destructuring
  // below is unchanged; what changes is that the requests are in flight concurrently instead of
  // in four separate round trips. Nothing is reordered and nothing is dropped, a batch that
  // genuinely depends on an earlier result (costInsights, the assurance-derived feeds) still
  // waits for it.
  // Read by the Workforce area alone. "ALWAYS FETCHED, deliberately" above dates from when the rail
  // switched areas with no server round trip; areas load lazily now (lib/area-loading.ts), and an
  // area not in `loadedAreas` is neither rendered nor fetched, so this is an ordinary gate.
  const workforceP = gate(needs("workforce"), () => fetchWorkforce(activeProjectId),
                          () => emptyWorkforce(activeProjectId, NOT_REQUESTED));
  const orgChartP = gate(needs("workforce"), () => fetchOrgChart(activeProjectId),
                         () => emptyOrgChart(activeProjectId, NOT_REQUESTED));
  // No Infra pack: Infra › Cloud reads GET /v1/infra/cloud itself (infra-observability spec §6.6),
  // which replaced the 17-call ProviderOps fan-out this page made for System Configuration.
  const assuranceP = loadAssuranceAreaData({ projectId: activeProjectId, active: assuranceActive });
  const projectsP = otherProjectFeed
    ? Promise.resolve({ ...otherProjectFeed, activeProjectId })
    : fetchProjectFeed(activeProjectId);
  // Behind the 66-feed wave for no reason: these need the project id and nothing that wave
  // produces, so they were a whole round trip spent waiting.
  const ccZone = (() => {
    const raw = requestCookies.get(TZ_COOKIE)?.value;
    try { return raw ? decodeURIComponent(raw) : "UTC"; } catch { return "UTC"; }
  })();
  const reliabilityWaveP = Promise.all([
    gate(needs("health") && healthView === "incidents", () => fetchReliabilityFeed(activeProjectId),
         () => ({ projectId: activeProjectId, apiReachable: false, incidents: [], learning: null, policy: null })),
    gate(needs("health") && healthView === "sre", () => fetchAiSreCapabilities(activeProjectId),
         () => ({ projectId: activeProjectId, apiReachable: false, ledger: null })),
    // Was the delivery strip's feed. THIS WEEK reads the same numbers, relabelled honestly,
    // from the view below (command-center spec §4.12), so the position holds a settled value
    // rather than a second request.
    Promise.resolve(null),
    // The Command Center's ONE call (command-center spec §6.2), in this wave rather than after
    // it: an await on its own is a round trip every other feed waits behind. The zone is the
    // viewer's (the cookie the page writes), so the first paint's day is their day.
    fetchCommandCenterView(activeProjectId, ccZone, undefined, needs("overview")),
    // The Factory's apps for the hero's numbers and the shelf, in the same wave (cc v2).
    fetchCommandCenterApps(activeProjectId, needs("overview")),
  ] as const);

  // THE SHELL'S OWN READS (console perf audit 2027-01-01): the rail, the top bar and who is
  // acting need these five and nothing else, so they start here and the shell paints as soon
  // as they answer. Each still holds its position in the feed wave below (same promise).
  const statusP = fetchStatus(activeProjectId);
  const deadlettersP = fetchDeadletterFeed(activeProjectId);
  const membersP = fetchMemberFeed(activeProjectId);
  const orgMembersP = fetchOrgMemberFeed(activeOrgId, activeProjectId, requestedActorId ?? "ceo", needs("org"));
  const [shellStatus, shellDeadletters, shellMembers, shellOrgMembers, shellProjects, shellSetup] =
    await Promise.all([statusP, deadlettersP, membersP, orgMembersP, projectsP, setupSummaryP]);
  const shellActorOptions = [
    ...shellMembers.items.map((member) => member.memberId),
    ...shellOrgMembers.items.map((member) => member.memberId),
  ];
  const shellActorId = requestedActorId && shellActorOptions.includes(requestedActorId)
    ? requestedActorId
    : shellActorOptions.includes("executive_console") ? "executive_console"
      : shellActorOptions[0] ?? "executive_console";
  const shellActor = [...shellMembers.items, ...shellOrgMembers.items].find((m) => m.memberId === shellActorId);
  const shellProject = shellProjects.items.find((project) => project.id === activeProjectId);
  const editionId = process.env.BOSS_EDITION ?? "community";

  // EVERY AREA STREAMS (console perf audit 2027-01-01). Projects, the project page, the build
  // page, Approvals and Code Tasks waited for the whole feed wave, the slowest feed of it,
  // before the shell drew at all. The areas are this async component inside a Suspense
  // boundary: the shell (rail, top bar, project switcher) is on screen and usable while the
  // area's feeds land, and the area's place shows a skeleton (AreaStreaming).
  const Areas = async () => {
  const [workforceData, orgChartData] = await Promise.all([workforceP, orgChartP]);

  // GOVERN READS ITS OWN DATA (app/govern: one GET /v1/govern, then one per tab opened), so
  // nothing about spend is fetched by this render any more, eleven reads, one a POST, used to
  // run here on every render of every area that needed them.
  const [assuranceArea] = await Promise.all([assuranceP]);
  const assuranceFeed = assuranceArea.assuranceFeed;
  // The platform-ops feeds. They need the project id and `assuranceArea`, both of which exist
  // here, so waiting until after the 66-feed wave cost a third round trip for nothing.
  // Each of these 17 feeds is read by exactly one area's JSX (verified: every one has zero
  // uses outside a `shows(...)` block). `shows()` renders one area per request, so fetching
  // the other 16 is pure latency, and firing ~85 requests at once is what made a click cost
  // seconds: individually these endpoints answer in 0.2-0.8s, but they queue behind each
  // other in the API's worker pool. Each fetcher returns the same empty its unreachable path
  // already produced, so the positions below are unchanged and nothing is reordered.
  const platformOpsWaveP = Promise.all([
    fetchIdentityProvidersFeed(activeProjectId, needs("enterprise")),
    fetchIdentityRegistryFeed(activeProjectId, needs("enterprise")),
    fetchOncallSreStatus(activeProjectId, needs("health") && healthView === "incidents"),
    Promise.resolve(assuranceArea.securityScanners),
    Promise.resolve(assuranceArea.latestSecurityScan),
    fetchReleaseStatus(activeProjectId, needs("portfolio")),
    fetchReleaseBoard(activeProjectId, needs("portfolio")),
    fetchReleases(activeProjectId, needs("portfolio")),
    fetchKnowledgeGraphFeed(activeProjectId, needs("health") && healthView === "incidents"),
    fetchLiveJobsFeed(activeProjectId, 12, needs("work")),
    fetchQaScorecardFeed(activeProjectId, needs("reports")),
  ]);
  const projects = await projectsP;
  // THE PROJECT PAGE'S CARD (BOSSAPP-810) shows on a project of its own: not the org's home
  // project, not a knowledge graph's (its lifecycle card is its start).
  const activeProject = projects.items.find(
    (project) => project.id === activeProjectId,
  );
  const showsStartCard = activeProjectId !== selectedOrg.project_id && activeProject?.projectType !== "knowledge_graph";
  const [
    status,
    decisions,
    tasks,
    meetings,
    artifacts,
    events,
    healthSnapshots,
    opsQueue,
    deadletters,
    packs,
    roles,
    agentModules,
    skills,
    githubOperations,
    repoActivity,
    receipts,
    canaryRun,
    plansList,
    auditSummary,
    changeJournal,
    selfImprovement,
    outbox,
    inbox,
    members,
    orgMembers,
    metatron,
    authSession,
    breakGlassGrants,
    report,
    agentRuns,
    taskOutputs,
    capabilities,
    meetingRooms,
    approvalRules,
    codeTasksFeed,
    discoveryFeed,
    previewFeed,
    qaBenchmarkApps,
    sandboxFeed,
    pipelineData,
    dashboardSnapshot,
    policyEvals,
    runTrace,
    latestEval,
    skillInvocations,
    ackState,
    wipStatus,
    chaosRuns,
    workflowFeed,
    agentStudioFeed,
    workOrchestrationFeed,
  ] =
    await Promise.all([
      statusP,
      // EACH FEED BELOW IS READ ONLY INSIDE THE AREAS ITS `needs` NAMES (one-area-per-fetch.test.ts
      // keeps the map): the Factory render asked for twenty of them it never drew.
      gate(needs("work", "decisions"), () => fetchDecisionFeed(activeProjectId),
           () => emptyDecisionFeed(NOT_REQUESTED, activeProjectId)),
      gate(needs("org", "meetings", "work", "decisions"), () => fetchTaskFeed(activeProjectId, 50),
           () => emptyTaskFeed(NOT_REQUESTED, activeProjectId)),
      gate(needs("code_tasks", "meetings", "work"), () => fetchMeetingFeed(activeProjectId),
           () => emptyMeetingFeed(NOT_REQUESTED, activeProjectId)),
      gate(needs("ops", "work"), () => fetchArtifactFeed(activeProjectId),
           () => emptyArtifactFeed(NOT_REQUESTED, activeProjectId)),
      gate(needs("ops", "work"), () => fetchActivityFeed(activeProjectId, 40),
           () => emptyActivityFeed(NOT_REQUESTED, activeProjectId)),
      fetchHealthSnapshotFeed(activeProjectId, needs("ops")),
      fetchOpsQueueFeed(activeProjectId, 8, needs("ops", "work")),
      deadlettersP,
      gate(needs("org"), () => fetchPackFeed(activeProjectId),
           () => emptyPackFeed(NOT_REQUESTED, activeProjectId)),
      gate(needs("decisions", "meetings", "org"), () => fetchRoleFeed(activeProjectId),
           () => emptyRoleFeed(NOT_REQUESTED, activeProjectId)),
      fetchAgentModuleFeed(activeProjectId, needs("org")),
      gate(needs("agent", "capabilities", "ops", "org", "skills"), () => fetchSkillFeed(activeProjectId),
           () => emptySkillFeed(NOT_REQUESTED)),
      // Twelve and thirty sub-requests respectively, both read only by data-area="github".
      fetchGitHubOperationsFeed(activeProjectId, needs("github")),
      fetchRepoActivity(activeProjectId, 30, needs("github")),
      gate(needs("ops", "reports", "work"), () => fetchReceiptFeed(activeProjectId, 100),
           () => emptyReceiptFeed(NOT_REQUESTED, activeProjectId)),
      fetchLatestCanary(activeProjectId, needs("ops")),
      fetchPlans(activeProjectId, needs("work")),
      // Was the single biggest cost on this page, for eight numbers: it called
      // /v1/audit/export, which serialises the entire audit trail, 192 MB in 62 seconds on
      // this project, so the Ops screen could display eight counts. It now asks
      // /v1/audit/summary, which counts in SQL and answers in well under a second, so this is
      // an ordinary area gate like the rest.
      fetchAuditSummary(activeProjectId, needs("ops")),
      fetchChangeJournalFeed(activeProjectId, 8, needs("ops")),
      // Three SEQUENTIAL reads (edition, programs, proposals) for the Ops area alone.
      gate(needs("ops"), () => fetchSelfImprovementFeed(activeProjectId),
           () => emptySelfImprovementFeed(NOT_REQUESTED, activeProjectId)),
      fetchOutboxFeed(activeProjectId, 8, needs("comms")),
      gate(needs("comms", "decisions"), () => fetchInboxFeed(activeProjectId),
           () => emptyInboxFeed(NOT_REQUESTED, activeProjectId)),
      membersP,
      orgMembersP,
      fetchMetatronQuery(
        metatronQuestion,
        metatronTaskId,
        metatronDecisionId,
        activeProjectId,
      ),
      // Was GET /v1/auth/session on every render; nothing on the page reads it.
      Promise.resolve(null),
      fetchBreakGlassGrantFeed(activeProjectId, needs("org")),
      fetchReportSummary(activeProjectId, needs("ops", "reports")),
      fetchAgentRuns(activeProjectId, needs("work")),
      fetchTaskOutputs(activeProjectId, needs("work")),
      gate(needs("capabilities"), () => fetchCapabilities(activeProjectId),
           () => ({ apiReachable: false, blockedReason: NOT_REQUESTED, nativeTools: [], skills: [], mcpServers: [] })),
      fetchMeetingRooms(activeProjectId, needs("code_tasks", "meetings")),
      fetchApprovalRules(activeProjectId, needs("decisions")),
      fetchCodeTasksFeed(
        activeProjectId,
        requestedArea,
        needs("code_tasks", "reports"),
      ),
      fetchDiscoveriesFeed(activeProjectId, needs("discovery")),
      fetchPreviews(activeProjectId, needs("code_tasks")),
      fetchQaBenchmarkApps(activeProjectId, needs("code_tasks")),
      fetchSandboxFeed(needs("sandboxes")),
      fetchPipelineData(activeProjectId, false),
      fetchDashboard(activeProjectId, needs("dashboard", "ops")),
      fetchPolicyEvals(activeProjectId, 25, needs("ops")),
      // Already self-gating: returns null unless the URL carries a run to trace.
      fetchRunTrace(traceRunId),
      fetchLatestEval(activeProjectId, needs("ops")),
      fetchSkillInvocations(activeProjectId, 15, needs("ops")),
      fetchAckState(activeProjectId, 25, false, needs("comms")),
      fetchWipStatus(activeProjectId, 5, needs("code_tasks", "ops")),
      fetchChaosRuns(activeProjectId, 15, needs("ops")),
      fetchWorkflowFeed(activeProjectId, needs("ops")),
      // The Agents area reads it: Profile on an agent, Panels, and orphan definitions offered
      // as templates in New agent.
      fetchAgentStudioFeed(activeProjectId, needs("workforce")),
      fetchWorkOrchestrationFeed(activeProjectId, needs("portfolio")),
    ]);
  // These were two sequential awaits in the middle of an otherwise parallel render, so the
  // page paid for them one after the other: reliability ~0.8s THEN ai-sre ~4.5s. Nothing
  // depends on the first, and /v1/ai-sre/capabilities is the slowest endpoint the console
  // calls, so serialising it was pure waste on every single render.
  const [reliabilityFeed, aiSreFeed, , commandCenter, commandCenterApps] = await reliabilityWaveP;
  // Platform ops panels nested into existing Mission Control areas (no new nav).
  const [
    identityProvidersFeed,
    identityRegistry,
    oncallSreStatus,
    securityScanners,
    latestSecurityScan,
    releaseStatus,
    releaseBoard,
    releasePlans,
    knowledgeGraphFeed,
    liveJobs,
    qaScorecard,
  ] = await platformOpsWaveP;
  const shepherdOverview = await shepherdOverviewP;
  const setupSummary = await setupSummaryP;

  const deadletterCount = deadletters.items.length;
  const disableCommandEntry = !status.apiReachable || !status.databaseConnected;
  const installedCorePack = packs.items.find((pack) => pack.installed);
  const actorOptions = [
    ...members.items.map((member) => ({ ...member, source: "project" as const })),
    ...orgMembers.items
      .filter(
        (orgMember) =>
          !members.items.some((member) => member.memberId === orgMember.memberId),
      )
      .map((member) => ({ ...member, source: "org" as const })),
  ];
  const activeActorId =
    requestedActorId &&
    actorOptions.some((member) => member.memberId === requestedActorId)
      ? requestedActorId
      : actorOptions.some((member) => member.memberId === "executive_console")
        ? "executive_console"
        : actorOptions[0]?.memberId ?? "executive_console";
  const activeActor = actorOptions.find(
    (member) => member.memberId === activeActorId,
  );
  const canManageGitHub =
    activeActor?.status === "active" &&
    activeActor.permissions.includes("github_manage");
  const softwareFactoryDecisionEvidence = extractSoftwareFactoryDecisionEvidence(
    decisions.items,
  );
  const softwareFactoryArtifactEvidence = extractSoftwareFactoryArtifactEvidence(
    artifacts.items,
  );
  // Command Center (handoff format): live agent states for the coordination
  // graph, the busiest agents first so live work is what orbits the core.
  const ccRoster = buildAgentRoster(roles.items, tasks.items);
  const ccStateRank = { running: 0, blocked: 1, verified: 2, idle: 3 } as const;
  const ccGraphAgents = [...ccRoster]
    .sort((left, right) => ccStateRank[left.state] - ccStateRank[right.state])
    .slice(0, CC_NODE_SPOTS.length);
  const ccVerifiedToday = receipts.items.filter(
    (receipt) => Date.now() - Date.parse(receipt.createdAt) < 86_400_000,
  ).length;
  return (
      <>
      <AreaFrame>
        {resolvedOwnerId ? (
          <OwnerSwitchBanner
            projectId={resolvedOwnerId}
            projectName={otherProject?.name ?? null}
            objectType={ownerResolution.target?.type ?? "object"}
          />
        ) : null}
        {/* WHICH PROJECT IS OPEN is the top bar's breadcrumb now (with a Lab chip for a template's
            lab); the rail's list and the avatar menu switch projects. No "Project: X ← Back to Y". */}
        {/* ONE AGENT SURFACE.
            There were three: this chat area, a Metatron Captain page, and the Task Shepherd
            autopilot. The operator used one of them and did not like it, "I never used
            Metatron and Agent chat is not good", while praising the SAME agent everywhere
            else, because those screens hand it their facts before the first word. So the chat
            keeps its component and gains the whole factory in front of it; Metatron's page is
            gone (its `metatron_sessions` table does not exist in this database, so it was a
            shell); and the Shepherd's taxonomy survives as the diagnosis on each row, offered
            as a button rather than run unattended. */}
        <KeptArea area="agent" part={1} kept={keptOnly("agent")} scope={keptScope}>{shows("agent") ? (
        <section className="panel-stack" data-area="agent" aria-label="BOSS agent">
          <BossAgentHome projectId={activeProjectId} actor={activeActorId}
                         initialTaskId={requestedWorkTask || undefined}
                         roleName={requestedRole || undefined} />
          {/* WHAT BOSS KNOWS, lessons and rules it keeps between sessions, beside the agent
              that uses them (skills-mcp spec D-1; it used to sit inside Skills and MCP). */}
          <MemoryHome projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>
        <KeptArea area="dashboard" part={2} kept={keptOnly("dashboard")} scope={keptScope}>{shows("dashboard") ? (
        <section className="panel-stack" data-area="dashboard" aria-label="Live dashboard">
          <div className="section-head">
            <div>
              <h2>Live dashboard</h2>
            </div>
          </div>
          <DashboardPanel feed={dashboardSnapshot} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="assurance" part={3} kept={keptOnly("assurance")} scope={keptScope}>{shows("assurance") ? (
        <section className="panel-stack" data-area="assurance" aria-label="Assurance Center">
          <AssuranceCenter feed={assuranceFeed} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="assurance" part={4} kept={keptOnly("assurance")} scope={keptScope}>{shows("assurance") ? (
        <section className="panel-stack" data-area="assurance" aria-label="Security scanning">
          <div className="section-head">
            <div>
              <h2>Security scan</h2>
            </div>
            <p className="status-meta">
              Semgrep, Trivy, OSV, and Gitleaks. Receipted runs for project{" "}
              {activeProjectId}.
            </p>
          </div>
          <SecurityScanCard
            projectId={activeProjectId}
            initialRun={latestSecurityScan}
            scanners={securityScanners}
          />
        </section>
        ) : null}</KeptArea>

        {/* THESE RENDER THEIR OWN `<section data-area>`, so the gate has to go on the mount.
            Missed on the first pass and caught by measuring: a Discovery render still carried a
            GitHub panel and a Govern panel, because the marker the CSS keys on lives inside the
            component rather than in this file. */}
        <KeptArea area="github" part={5} kept={keptOnly("github")} scope={keptScope}>{shows("github") ? <RepoActivityPanel repos={repoActivity} /> : null}</KeptArea>

        <KeptArea area="github" part={6} kept={keptOnly("github")} scope={keptScope}>{shows("github") ? (
          <GitHubOperations
            feed={githubOperations}
            actor={activeActorId}
            canManage={canManageGitHub}
          />
        ) : null}</KeptArea>

        <KeptArea area="org" part={7} kept={keptOnly("org")} scope={keptScope}>{shows("org") ? (
        <section className="panel-stack mission-roster-section" data-area="org" aria-label="Agent roster">
          <div className="section-head">
            <div>
              <h2>Agent roster</h2>
            </div>
            <span className="ar-meta">
              {ccRoster.length} workers,{" "}
              <span className="ar-meta-active">
                {ccRoster.filter((agent) => agent.state !== "idle").length} active
              </span>
            </span>
          </div>
          <MissionAgentRoster roles={roles.items} tasks={tasks.items} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="portfolio" part={8} kept={keptOnly("portfolio")} scope={keptScope}>{shows("portfolio") ? (
        <section className="panel-stack" data-area="portfolio" aria-label="Work allocation">
          <WorkOrchestration
            feed={workOrchestrationFeed}
            actor={activeActorId}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="portfolio" part={9} kept={keptOnly("portfolio")} scope={keptScope}>{shows("portfolio") ? (
        <section className="panel-stack" data-area="portfolio" aria-label="Release planning">
          <div className="section-head">
            <div>
              <h2>Release planning</h2>
            </div>
          </div>
          <ReleasePlanningPanel
            snapshot={releaseStatus}
            board={releaseBoard}
            plans={releasePlans}
          />
        </section>
        ) : null}</KeptArea>

        {/* THE BRIDGE (command-center spec §4): one section, one read. Ask BOSS is still FIRST
            and still the agent that can act, the old entry point was a Metatron "Status Query"
            form far below the fold that could only answer, laid out as one line until used.
            The delivery strip is THIS WEEK now, counting workflow runs (it counted code tasks
            beside tiles that counted runs), and the help card is a `?` on the status line,
            inline before the first run. See command-center-ui.tsx. */}
        <KeptArea area="overview" part={10} kept={keptOnly("overview")} scope={keptScope}>{shows("overview") ? (
        <section className="ov-cc" data-area="overview" aria-label="Command center">
          {/* First once setup is ready and no area was asked for. Projects and Repo and models
              still own a first run — landingArea does not point those here. */}
          <BuildHome modelReady={setupSummary?.has_model}
                     projects={projects.items.filter((p) => p.orgId === activeOrgId && p.projectType === "app").map((p) => ({ id: p.id, name: p.name }))} />
          {/* The monthly check-in: renders nothing unless it is this person's month (≤ once in 30 days). */}
          <CheckinCard projectId={activeProjectId} actor={activeActorId} />
          {/* THE PROJECT PAGE (BOSSAPP-810): "What should we add?" for a project of its own (not the
              org's home project, not a knowledge graph's): its repo, Start, what happens, its work. */}
          {showsStartCard ? (
            <ProjectStartCard projectId={activeProjectId} orgId={activeOrgId} actor={activeActorId} />
          ) : null}
          {/* THE KNOWLEDGE GRAPH'S LIFECYCLE (indexed → rules → learnings) and its team. */}
          {/* Any project with a code graph (an app project too: NorthPeak Bank, boss-dogfood); the
              card decides from GET /v1/knowledge/setup and draws nothing for a project without one. */}
          <KgLifecycleCard projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId}
                           projectType={activeProject?.projectType} />
          <CommandCenter key={`${activeOrgId}:${activeProjectId}`} projectId={activeProjectId}
            orgId={activeOrgId} actor={activeActorId} viewer={activeActorId}
            initial={null} initialWire={commandCenter.wire} initialError={commandCenter.error} tz={ccZone}
            initialApps={commandCenterApps}
            composer={
              <AskBossHero projectId={activeProjectId} actor={activeActorId}
                orgId={activeOrgId} deploymentAvailable={true} layout="hero" />
            }
            help={<OnboardingHelpCard />} startCard={showsStartCard} />
        </section>
        ) : null}</KeptArea>

        {/* THE DIAGNOSTIC GRID IS GONE, DELIBERATELY.
            Eleven tiles: Project, Database "Connected", Auth Session "Ceo", Budget State,
            Pending Decisions, Active Jobs, Open Tasks, Blocking State "Clear", Artifacts,
            Events, Deadletters. Almost all of it answered a question an operator never asks , 
            whether Postgres is reachable and which auth method the console used are things
            they find out by the console working at all. Three were already duplicated by the
            KPI row above (pending decisions, open tasks, active jobs).

            The one line worth keeping was Deadletters, because a non-zero count is work that
            FAILED and is sitting unseen, so it survives as an alert that only appears when
            there is something to act on, rather than as a tile reading 0 forever. */}
        {/* The deadletter alert is gone too. "25 items failed and are waiting" floating
            above the fold says a number and nothing else, not what failed, not when, not
            whether it matters now. A count with no context is an anxiety generator, not a
            signal; failures belong next to the work they came from, which is Monitoring. */}

        <KeptArea area="org" part={11} kept={keptOnly("org")} scope={keptScope}>{shows("org") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Org delegation</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Add or update org delegate</h3>
              <ActionForm permission="role_binding:assign" action={upsertOrgMemberAction} className="composer compact">
                <input type="hidden" name="project_id" value={activeProjectId} />
                <input type="hidden" name="org_id" value={activeOrgId} />
                <input type="hidden" name="actor" value={activeActorId} />
                <div className="input-grid">
                  <label className="field">
                    <span>Member ID</span>
                    <input
                      className="input"
                      name="member_id"
                      placeholder="ops_delegate"
                      required
                    />
                  </label>
                  <label className="field">
                    <span>Display name</span>
                    <input
                      className="input"
                      name="display_name"
                      placeholder="Ops Delegate"
                      required
                    />
                  </label>
                </div>
                <div className="input-grid">
                  <label className="field">
                    <span>Member type</span>
                    <select className="input" name="member_type" defaultValue="human">
                      <option value="human">Human</option>
                      <option value="agent">Agent</option>
                      <option value="service">Service</option>
                    </select>
                  </label>
                  <label className="field">
                    <span>Roles</span>
                    <textarea
                      className="textarea"
                      name="role_keys"
                      rows={3}
                      placeholder={"One role per line\noperator\nprogram_manager"}
                    />
                  </label>
                </div>
                <label className="field">
                  <span>Permissions</span>
                  <textarea
                    className="textarea"
                    name="permissions"
                    rows={4}
                    placeholder={"One permission per line\ncommand_submit\ndecision_resolve\nmember_manage"}
                    required
                  />
                </label>
                <SubmitButton className="button secondary" type="submit">
                  Save org delegate
                </SubmitButton>
              </ActionForm>
            </article>

            <article className="stack-card">
              <h3>Delegates for {activeOrgId}</h3>
              {!orgMembers.apiReachable ? (
                <p className="detail">
                  {orgMembers.blockedReason ??
                    "Org-member API is unavailable for this actor."}
                </p>
              ) : orgMembers.items.length === 0 ? (
                <p className="detail">
                  No org-level delegates are configured for this organization.
                </p>
              ) : (
                <div className="feed-list">
                  {orgMembers.items.map((member) => (
                    <div className="feed-row" key={member.id}>
                      <div>
                        <h4>
                          {member.displayName} / {member.memberId}
                        </h4>
                        <p className="detail">
                          Scope {member.orgId}
                          {member.projectId ? ` / ${member.projectId}` : ""} /
                          status {member.status}
                        </p>
                        <p className="detail">
                          Roles: {member.roleKeys.join(", ") || "none"} /
                          permissions: {member.permissions.join(", ") || "none"}
                        </p>
                        <p className="detail">
                          Created by {actorWords(member.createdBy)} / updated{" "}
                          {formatDateTime(member.updatedAt)}
                        </p>
                      </div>
                      <code className="mono">org member</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="org" part={12} kept={keptOnly("org")} scope={keptScope}>{shows("org") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Break-glass access</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Grant temporary access</h3>
              <ActionForm permission="role_binding:assign" action={createBreakGlassGrantAction} className="composer compact">
                <input type="hidden" name="project_id" value={activeProjectId} />
                <input type="hidden" name="actor" value={activeActorId} />
                <label className="field">
                  <span>Target member</span>
                  <select className="input" name="target_member_id" required>
                    {actorOptions.map((member) => (
                      <option key={member.id} value={member.memberId}>
                        {member.displayName} ({member.memberId}, {member.source})
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>Granted permissions</span>
                  <textarea
                    name="granted_permissions"
                    rows={3}
                    className="textarea"
                    placeholder={"One permission per line\nmember_manage\naudit_export"}
                    required
                  />
                </label>
                <label className="field">
                  <span>Reason</span>
                  <textarea
                    name="reason"
                    rows={3}
                    className="textarea"
                    placeholder="Describe the incident, scope, and why normal access is insufficient."
                    required
                  />
                </label>
                <div className="input-grid">
                  <label className="field">
                    <span>TTL minutes</span>
                    <input
                      className="input"
                      name="ttl_minutes"
                      type="number"
                      min={5}
                      max={1440}
                      defaultValue={60}
                      required
                    />
                  </label>
                  <label className="field">
                    <span>Scope JSON</span>
                    <input
                      className="input"
                      name="scope_json"
                      placeholder='{"incident_id":"inc_123"}'
                    />
                  </label>
                </div>
                <SubmitButton className="button secondary" type="submit">
                  Grant break-glass access
                </SubmitButton>
              </ActionForm>
            </article>

            <article className="stack-card">
              <h3>Recent grants</h3>
              {!breakGlassGrants.apiReachable ? (
                <p className="detail">
                  {breakGlassGrants.blockedReason ??
                    "Break-glass API is unavailable."}
                </p>
              ) : breakGlassGrants.items.length === 0 ? (
                <p className="detail">
                  No break-glass grants have been created for this project.
                </p>
              ) : (
                <div className="feed-list">
                  {breakGlassGrants.items.map((grant) => (
                    <div className="feed-row" key={grant.id}>
                      <div>
                        <h4>
                          {grant.targetMemberId} / {grant.status}
                        </h4>
                        <p className="detail">
                          Permissions: {grant.grantedPermissions.join(", ")}
                        </p>
                        <p className="detail">
                          Expires {formatDateTime(grant.expiresAt)} / requested by{" "}
                          {actorWords(grant.requestedBy)}
                        </p>
                        <p className="detail">
                          Postmortem task: {grant.postmortemTaskId ?? "missing"}
                        </p>
                        <p className="detail">{grant.reason}</p>
                      </div>
                      {grant.status === "active" ? (
                        <ActionForm permission="role_binding:assign"
                          action={revokeBreakGlassGrantAction}
                          className="composer compact"
                        >
                          <input type="hidden" name="grant_id" value={grant.id} />
                          <input
                            type="hidden"
                            name="project_id"
                            value={activeProjectId}
                          />
                          <input type="hidden" name="actor" value={activeActorId} />
                          <label className="field">
                            <span>Revocation reason</span>
                            <input
                              className="input"
                              name="reason"
                              placeholder="Emergency access no longer needed."
                              required
                            />
                          </label>
                          <SubmitButton className="button secondary" type="submit">
                            Revoke
                          </SubmitButton>
                        </ActionForm>
                      ) : (
                        <code className="mono">{grant.id}</code>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="skills" part={13} kept={keptOnly("skills")} scope={keptScope}>{shows("skills") ? (
        <section className="panel-stack" data-area="skills" aria-label="Skills & MCP">
          {/* WHAT YOUR CREW CAN DO (skills-mcp spec §5): the Kit of abilities, Who can, and the
              Library of every skill and MCP server. Email, tickets, team chat, web search and
              YouTube are connected here; the GitHub repo stays in Setup and the Kit links to it. */}
          <KitHome projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        {/* REPO AND MODELS: where BOSS writes code and what it thinks with, one board over
            one server view (app/setup/setup-board.tsx). Outgoing email lives in Skills and MCP. */}
        <KeptArea area="setup" part={14} kept={keptOnly("setup")} scope={keptScope}>{shows("setup") ? (
        <section className="panel-stack" data-area="setup" aria-label="Setup">
          {/* Setup › Events (P9a-7): `&events=<tab>` shows what wakes the agents instead of the board. */}
          <SetupArea projectId={activeProjectId} actor={activeActorId} initialEvents={resolvedSearchParams.events || ""} />
        </section>
        ) : null}</KeptArea>

        {/* GET STARTED (BOSSAPP-808): the 3-step Welcome, its own area; steps link into Setup. */}
        <KeptArea area="welcome" part={15} kept={keptOnly("welcome")} scope={keptScope}>{shows("welcome") ? (
        <section className="panel-stack" data-area="welcome" aria-label="Get started">
          <SetupBoard projectId={activeProjectId} actor={activeActorId} layout="welcome" />
        </section>
        ) : null}</KeptArea>

        {/* PROJECTS (BOSSAPP-914): the list and the first run, and one project's page. Each reads
            its own data client-side (contract §1-§12); nothing for them is fetched here. */}
        <KeptArea area="projects" part={16} kept={keptOnly("projects")} scope={keptScope}>{shows("projects") ? (
        <section data-area="projects" aria-label="Projects">
          <ProjectsHome projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId}
                        projects={projects.items.filter((p) => p.orgId === activeOrgId).map((p) => ({ id: p.id, name: p.name }))}
                        homeId={selectedOrg.project_id}
                        setupUnfinished={Boolean(setupSummary?.get_started && setupSummary.ready === false)} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="project" part={17} kept={keptOnly("project")} scope={keptScope}>{shows("project") ? (
        <section data-area="project" aria-label="Project">
          <ProjectPage projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId} homeId={selectedOrg.project_id} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="agent_ops" part={18} kept={keptOnly("agent_ops")} scope={keptScope}>{shows("agent_ops") ? (
        <section className="panel-stack" data-area="agent_ops" aria-label="Agents at work">
          {/* AUTONOMOUS AGENTS (AUTONOMOUS_AGENTS_SPEC.md §7.1): reads its own data, client-side. */}
          <AgentOpsHome projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="self_fixes" part={19} kept={keptOnly("self_fixes")} scope={keptScope}>{shows("self_fixes") ? (
        <section className="panel-stack" data-area="self_fixes" aria-label="Self-fixes">
          {/* BOSS FIXES ITSELF (docs/product/BOSS_FIXES_ITSELF.md §10.3): reads its own data. */}
          <SelfFixesHome projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="budget" part={20} kept={keptOnly("budget")} scope={keptScope}>{shows("budget") ? (
        <section className="panel-stack" data-area="budget" aria-label="Govern">
          {/* GOVERN, AS ONE PAGE (activity-govern spec §4.4): the meter, then Limits, Spend ·
              Envelopes. It reads its own data client-side, one GET /v1/govern and one per tab , 
              so a rail switch never finds it "not loaded". */}
          <GovernHome projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={21} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Workflow health">
          <div className="section-head">
            <div>
              <h2>Workflow health</h2>
            </div>
          </div>
          <CanaryCard projectId={activeProjectId} run={canaryRun} />
          <EvalHarnessCard projectId={activeProjectId} actor={activeActorId} run={latestEval} />
          <FactoryScaleCard wip={wipStatus} />
          <WorkflowHealth
            jobStatusCounts={opsQueue.jobStatusCounts}
            jobKindCounts={opsQueue.jobKindCounts}
            staleLeaseJobIds={opsQueue.staleLeaseJobIds}
            blockerCount={opsQueue.blockerCount}
            recommendedActions={opsQueue.recommendedActions}
            deadletters={deadletters.items}
            openTasks={status.openTasks}
            pendingDecisions={status.pendingDecisions}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={22} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Reusable workflow registry">
          <div className="section-head">
            <div>
              <h2>Workflow runtime</h2>
            </div>
          </div>
          <WorkflowRegistryView
            apiReachable={workflowFeed.apiReachable}
            blockedReason={workflowFeed.blockedReason}
            definitions={workflowFeed.definitions}
            mappings={workflowFeed.mappings}
            runs={workflowFeed.runs}
            selectedRun={workflowFeed.selectedRun}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={23} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Health snapshots</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Live top risks</h3>
              <p className="detail">
                {status.latestSnapshotAt
                  ? `Latest snapshot at ${formatDateTime(status.latestSnapshotAt)}.`
                  : "No persisted health snapshot yet. Refresh one from the console."}
              </p>
              <ActionForm permission="system:operate" action={refreshHealthSnapshotAction}>
                <input type="hidden" name="project_id" value={activeProjectId} />
                <input type="hidden" name="actor" value={activeActorId} />
                <SubmitButton className="button secondary" type="submit">
                  Refresh snapshot
                </SubmitButton>
              </ActionForm>
              <div className="feed-list">
                {status.topRisks.length === 0 ? (
                  <p className="detail">No current risk summary available.</p>
                ) : (
                  status.topRisks.map((risk, index) => (
                    <div className="feed-row" key={`risk-${index}`}>
                      <div>
                        <h4>{riskLabel(risk)}</h4>
                        <p className="detail">
                          {typeof risk.detail === "string"
                            ? risk.detail
                            : "No additional risk detail."}
                        </p>
                      </div>
                      <span className="pill">
                        {typeof risk.category === "string"
                          ? risk.category
                          : "status"}
                      </span>
                    </div>
                  ))
                )}
              </div>
            </article>

            <article className="stack-card">
              <h3>COO queue inspection</h3>
              {!opsQueue.apiReachable ? (
                <p className="detail">
                  {opsQueue.blockedReason ?? "Ops queue API is unavailable."}
                </p>
              ) : (
                <>
                  <p className="detail">
                    Budget {opsQueue.budgetState} / blockers{" "}
                    {opsQueue.blockerCount} / ready jobs{" "}
                    {opsQueue.readyJobIds.length} / stale leases{" "}
                    {opsQueue.staleLeaseJobIds.length}
                  </p>
                  <ActionForm permission="system:operate" action={createOpsDigestAction}>
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <input type="hidden" name="limit" value={25} />
                    <SubmitButton className="button secondary" type="submit">
                      Create ops digest
                    </SubmitButton>
                  </ActionForm>
                  <div className="feed-list">
                    {opsQueue.recommendedActions.length === 0 ? (
                      <p className="detail">
                        No deterministic queue actions are currently recommended.
                      </p>
                    ) : (
                      opsQueue.recommendedActions.slice(0, 4).map((action, index) => (
                        <div className="feed-row" key={`ops-action-${index}`}>
                          <div>
                            <h4>{action}</h4>
                            <p className="detail">
                              Queue {Number(opsQueue.queueState.queued_jobs ?? 0)} /
                              retryable{" "}
                              {Number(opsQueue.queueState.retryable_jobs ?? 0)} /
                              active {Number(opsQueue.queueState.leased_jobs ?? 0)}
                            </p>
                          </div>
                          <span className="pill">COO</span>
                        </div>
                      ))
                    )}
                    {opsQueue.jobs.slice(0, 3).map((job) => (
                      <div className="feed-row" key={job.id}>
                        <div>
                          <h4>{job.kind}</h4>
                          <p className="detail">
                            {job.status} / attempt {job.attempt}/{job.max_attempts} /
                            run {formatDateTime(job.run_after)}
                          </p>
                          {job.task_title ? (
                            <p className="detail">{job.task_title}</p>
                          ) : null}
                        </div>
                        <code className="mono">{job.id}</code>
                      </div>
                    ))}
                  </div>
                </>
              )}
            </article>

            <article className="stack-card">
              <h3>Recent snapshots</h3>
              {!healthSnapshots.apiReachable ? (
                <p className="detail">
                  {healthSnapshots.blockedReason ?? "Health snapshot API is unavailable."}
                </p>
              ) : healthSnapshots.items.length === 0 ? (
                <p className="detail">No health snapshots have been persisted yet.</p>
              ) : (
                <div className="feed-list">
                  {healthSnapshots.items.map((snapshot) => (
                    <div className="feed-row" key={snapshot.id}>
                      <div>
                        <h4>
                          {snapshot.budgetState} / {formatDateTime(snapshot.createdAt)}
                        </h4>
                        <p className="detail">
                          {Number(snapshot.summary.open_tasks ?? 0)} open tasks /{" "}
                          {Number(snapshot.summary.pending_decisions ?? 0)} pending decisions /{" "}
                          {Number(snapshot.summary.deadletters ?? 0)} deadletters
                        </p>
                        <p className="detail">
                          Generated by {snapshot.generatedBy}
                        </p>
                      </div>
                      <code className="mono">{snapshot.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={24} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Safety & policy">
          <div className="section-head">
            <div>
              <h2>Safety and policy</h2>
            </div>
          </div>
          <div className="stack-grid">
            <PolicyEvalList items={policyEvals} />
            <AnomalyScanCard projectId={activeProjectId} actor={activeActorId} />
            <RunTraceViewer trace={runTrace} initialRunId={traceRunId} />
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={25} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Autonomy, router & skills">
          <div className="section-head">
            <div>
              <h2>Autonomy, router, and skills</h2>
            </div>
          </div>
          <div className="stack-grid">
            <AutonomyEvaluateCard projectId={activeProjectId} actor={activeActorId} />
            <RouterHealthCard
              projectId={activeProjectId}
              actor={activeActorId}
              providerHealth={dashboardSnapshot.snapshot?.providerHealth}
            />
            <SkillInvokeCard projectId={activeProjectId} invocations={skillInvocations} />
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={26} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Resilience">
          <div className="section-head">
            <div>
              <h2>Resilience</h2>
            </div>
          </div>
          <div className="stack-grid">
            <ChaosCard projectId={activeProjectId} runs={chaosRuns} />
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={27} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Audit and replay</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Audit export snapshot</h3>
              {!auditSummary.apiReachable ? (
                <p className="detail">
                  {auditSummary.blockedReason ?? "Audit export is unavailable."}
                </p>
              ) : (
                <>
                  <div className="feed-list">
                    <div className="feed-row">
                      <div>
                        <h4>{auditSummary.counts.tasks} tasks</h4>
                        <p className="detail">
                          {auditSummary.counts.jobs} jobs / {auditSummary.counts.decisions} decisions / {auditSummary.counts.artifacts} artifacts
                        </p>
                      </div>
                      <span className="pill">{auditSummary.counts.receipts} receipts</span>
                    </div>
                    <div className="feed-row">
                      <div>
                        <h4>{auditSummary.counts.budgetReservations} reservations</h4>
                        <p className="detail">
                          {auditSummary.counts.routingLogs} routing logs / {auditSummary.counts.events} events
                        </p>
                      </div>
                      <span className="pill">
                        {auditSummary.generatedAt
                          ? formatDateTime(auditSummary.generatedAt)
                          : "live"}
                      </span>
                    </div>
                  </div>
                  <ActionForm permission="activity:export" action={createReplayBundleAction}>
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <SubmitButton className="button secondary" type="submit">
                      Create replay bundle
                    </SubmitButton>
                  </ActionForm>
                  <ActionForm permission="activity:export" action={createComplianceEvidenceBundleAction}>
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <SubmitButton className="button secondary" type="submit">
                      Create compliance evidence
                    </SubmitButton>
                  </ActionForm>
                </>
              )}
            </article>

            <article className="stack-card">
              <h3>Change journal</h3>
              {!changeJournal.apiReachable ? (
                <p className="detail">
                  {changeJournal.blockedReason ?? "Change journal API is unavailable."}
                </p>
              ) : changeJournal.items.length === 0 ? (
                <p className="detail">
                  No change artifacts have been recorded yet.
                </p>
              ) : (
                <div className="feed-list">
                  {changeJournal.items.map((item) => (
                    <div className="feed-row" key={item.id}>
                      <div>
                        <h4>{item.title}</h4>
                        <p className="detail">
                          {titleCaseToken(item.changeKind)} / {item.artifactType} /{" "}
                          {formatDateTime(item.createdAt)}
                        </p>
                        {item.summary ? (
                          <p className="detail">{item.summary}</p>
                        ) : null}
                        {item.diffSummary ? (
                          <p className="detail">Diff: {item.diffSummary}</p>
                        ) : null}
                        {item.filesChanged.length > 0 ? (
                          <p className="detail">
                            Files: {item.filesChanged.slice(0, 4).join(", ")}
                          </p>
                        ) : null}
                        {item.rollbackPlan ? (
                          <p className="detail">Rollback: {item.rollbackPlan}</p>
                        ) : null}
                        {(() => {
                          const t = `${item.artifactType} ${item.changeKind}`.toLowerCase();
                          const area = t.includes("self_improvement")
                            ? "ops"
                            : t.includes("module")
                              ? "org"
                              : null;
                          return area ? (
                            <p className="detail">
                              <AreaLink
                                area={area}
                                orgId={activeOrgId}
                                title="Open the rollback control for this change"
                              >
                                ↩ Roll back
                              </AreaLink>
                            </p>
                          ) : null;
                        })()}
                      </div>
                      <code className="mono">{item.taskId ?? item.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Recent receipts</h3>
              {!receipts.apiReachable ? (
                <p className="detail">
                  {receipts.blockedReason ?? "Receipt API is unavailable."}
                </p>
              ) : receipts.items.length === 0 ? (
                <p className="detail">No side-effect receipts have been recorded yet.</p>
              ) : (
                <div className="feed-list">
                  {receipts.items.map((receipt) => (
                    <div className="feed-row" key={receipt.id}>
                      <div>
                        <h4>{titleCaseToken(receipt.effectKind)}</h4>
                        <p className="detail">
                          {receipt.status} / {formatDateTime(receipt.createdAt)}
                        </p>
                        <p className="detail">
                          {receipt.providerRef ?? receipt.dedupeKey}
                        </p>
                      </div>
                      <code className="mono">
                        {receipt.createdByJobId ?? receipt.id}
                      </code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="ops" part={28} kept={keptOnly("ops")} scope={keptScope}>{shows("ops") ? (
        <section className="panel-stack" data-area="ops" aria-label="Improvement programs" data-testid="improvement-programs-panel">
          <ImprovementProgramsPanel
            programs={selfImprovement.improvementPrograms}
            programsApiReachable={selfImprovement.programsApiReachable}
            programsBlockedReason={selfImprovement.programsBlockedReason}
            projectId={activeProjectId}
            actor={activeActorId}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="comms" part={29} kept={keptOnly("comms")} scope={keptScope}>{shows("comms") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Communications</h2>
            </div>
            <p className="status-meta">
              Slack sends stay policy-gated, and each send has a receipt.
            </p>
          </div>

          <div className="stack-grid">
            <InboxAckCard items={ackState} />
            <SlackToolsCard projectId={activeProjectId} />
            <article className="stack-card">
              <h3>Draft outbound message</h3>
              <ActionForm permission="comms:send" action={submitOutboxDraftAction} className="composer compact">
                <input type="hidden" name="project_id" value={activeProjectId} />
                <input type="hidden" name="actor" value={activeActorId} />
                <label className="field">
                  <span>Channel</span>
                  <input
                    name="channel"
                    className="input"
                    placeholder="slack:#ops or email:founder@example.com"
                    required
                  />
                </label>
                <label className="field">
                  <span>Subject</span>
                  <input
                    name="subject"
                    className="input"
                    placeholder="Daily BOSS digest"
                  />
                </label>
                <label className="field">
                  <span>Body</span>
                  <textarea
                    name="body"
                    rows={4}
                    className="textarea"
                    placeholder="Summarize what changed and what needs approval."
                    required
                  />
                </label>
                <SubmitButton className="button secondary" type="submit">
                  Create outbox draft
                </SubmitButton>
              </ActionForm>
            </article>

            <article className="stack-card">
              <h3>Channel rollout policies</h3>
              {!outbox.apiReachable ? (
                <p className="detail">
                  {outbox.blockedReason ?? "Outbox API is unavailable."}
                </p>
              ) : (
                <>
                  {outbox.policies.length === 0 ? (
                    <p className="detail">
                      No real-send policy exists. Slack and email delivery will block
                      after writing a receipt until a policy is approved.
                    </p>
                  ) : (
                    <div className="feed-list">
                      {outbox.policies.map((policy) => (
                        <div className="feed-row" key={policy.id}>
                          <div>
                            <h4>{titleCaseToken(policy.provider)}</h4>
                            <p className="detail">
                              {titleCaseToken(policy.deliveryMode)} / boundaries{" "}
                              {policy.allowedDataBoundaries.join(", ") || "none"}
                            </p>
                            <p className="detail">
                              Updated by {actorWords(policy.createdBy)} at{" "}
                              {formatDateTime(policy.updatedAt)}
                            </p>
                            {policy.rolloutNotes ? (
                              <p className="detail">{policy.rolloutNotes}</p>
                            ) : null}
                          </div>
                          <span
                            className={`pill${
                              policy.deliveryMode === "real_send_allowed"
                                ? ""
                                : " warn"
                            }`}
                          >
                            {titleCaseToken(policy.deliveryMode)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}

                  <ActionForm permission="comms:manage"
                    action={upsertCommsChannelPolicyAction}
                    className="composer compact"
                  >
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <label className="field">
                      <span>Provider</span>
                      <select className="input" name="provider" defaultValue="slack">
                        <option value="slack">Slack</option>
                        <option value="email">Email</option>
                      </select>
                    </label>
                    <label className="field">
                      <span>Delivery mode</span>
                      <select
                        className="input"
                        name="delivery_mode"
                        defaultValue="draft_only"
                      >
                        <option value="disabled">Disabled</option>
                        <option value="draft_only">Draft only</option>
                        <option value="real_send_allowed">Real send allowed</option>
                      </select>
                    </label>
                    <label className="field">
                      <span>Allowed data boundaries</span>
                      <textarea
                        className="textarea"
                        name="allowed_data_boundaries"
                        defaultValue={"public\ninternal"}
                      />
                    </label>
                    <label className="field">
                      <span>Rollout notes</span>
                      <textarea
                        className="textarea"
                        name="rollout_notes"
                        placeholder="Approval, environment, and credential rollout notes."
                      />
                    </label>
                    <label className="field">
                      <span>Metadata JSON</span>
                      <textarea
                        className="textarea"
                        name="metadata_json"
                        defaultValue={`{"source":"mission_control"}`}
                      />
                    </label>
                    <SubmitButton className="button secondary" type="submit">
                      Save channel policy
                    </SubmitButton>
                  </ActionForm>
                </>
              )}
            </article>

            <article className="stack-card">
              <h3>Recent outbox</h3>
              {!outbox.apiReachable ? (
                <p className="detail">
                  {outbox.blockedReason ?? "Outbox API is unavailable."}
                </p>
              ) : outbox.items.length === 0 ? (
                <p className="detail">No outbound messages have been drafted yet.</p>
              ) : (
                <div className="feed-list">
                  {outbox.items.map((message) => (
                    <div className="feed-row" key={message.id}>
                      <div>
                        <h4>{message.subject ?? message.channel}</h4>
                        <p className="detail">
                          {message.channel} / {message.status} / {formatDateTime(message.createdAt)}
                        </p>
                        <p className="detail">
                          {message.status === "dry_run"
                            ? "dry-run, no provider send"
                            : (message.receiptId ?? message.body)}
                        </p>
                      </div>
                      {message.status === "draft" || message.status === "dry_run" ? (
                        <div>
                          {message.status === "dry_run" ? (
                            <p className="detail">dry-run, no provider send</p>
                          ) : null}
                          <ActionForm permission="comms:send" action={dryRunOutboxMessageAction}>
                            <input type="hidden" name="message_id" value={message.id} />
                            <input type="hidden" name="project_id" value={activeProjectId} />
                            <input type="hidden" name="actor" value={activeActorId} />
                            <SubmitButton className="button secondary" type="submit">
                              Dry-run deliver
                            </SubmitButton>
                          </ActionForm>
                          <ActionForm permission="comms:send" action={queueOutboxMessageAction}>
                            <input type="hidden" name="message_id" value={message.id} />
                            <input type="hidden" name="project_id" value={activeProjectId} />
                            <input type="hidden" name="actor" value={activeActorId} />
                            <label className="field">
                              <span>Urgency</span>
                              <select
                                aria-label={`Delivery urgency for ${message.id}`}
                                className="input"
                                defaultValue="normal"
                                name="urgency"
                              >
                                <option value="low">Low</option>
                                <option value="normal">Normal</option>
                                <option value="urgent">Urgent</option>
                              </select>
                            </label>
                            <SubmitButton className="button secondary" type="submit">
                              Queue send
                            </SubmitButton>
                          </ActionForm>
                        </div>
                      ) : (
                        <code className="mono">{message.id}</code>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Recent inbox</h3>
              {!inbox.apiReachable ? (
                <p className="detail">
                  {inbox.blockedReason ?? "Inbox API is unavailable."}
                </p>
              ) : inbox.items.length === 0 ? (
                <p className="detail">No inbound messages have been ingested yet.</p>
              ) : (
                <div className="feed-list">
                  {inbox.items.map((message) => (
                    <div className="feed-row" key={message.id}>
                      <div>
                        <h4>{message.subject ?? message.channel}</h4>
                        <p className="detail">
                          {message.channel} / {message.status} / {formatDateTime(message.createdAt)}
                        </p>
                        <p className="detail">
                          {message.rawRef ?? "No provider reference"}
                        </p>
                      </div>
                      <code className="mono">{message.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="org" part={30} kept={keptOnly("org")} scope={keptScope}>{shows("org") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Company pack</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Installed packs</h3>
              {!packs.apiReachable ? (
                <p className="detail">
                  {packs.blockedReason ?? "Pack API is unavailable."}
                </p>
              ) : packs.items.length === 0 ? (
                <p className="detail">No packs are available.</p>
              ) : (
                <div className="feed-list">
                  {packs.items.map((pack) => (
                    <div className="feed-row" key={pack.packId}>
                      <div>
                        <h4>{pack.packId}</h4>
                        <p className="detail">
                          {pack.installed
                            ? `Installed by ${pack.installedBy ?? "system"}${pack.installedAt ? ` at ${formatDateTime(pack.installedAt)}` : ""}.`
                            : pack.description}
                        </p>
                        <p className="detail">
                          v{pack.version} / {pack.roles.length} roles / {pack.status}
                        </p>
                      </div>
                      {pack.installed ? (
                        <div>
                          <span className="pill">installed</span>
                          <PackExportButton
                            projectId={activeProjectId}
                            packId={pack.packId}
                            actor={activeActorId}
                          />
                        </div>
                      ) : (
                        <ActionForm permission="pack:install" action={installPackAction}>
                          <input type="hidden" name="pack_id" value={pack.packId} />
                          <input type="hidden" name="project_id" value={activeProjectId} />
                          <input type="hidden" name="actor" value={activeActorId} />
                          <SubmitButton className="button secondary" type="submit">
                            Install
                          </SubmitButton>
                        </ActionForm>
                      )}
                    </div>
                  ))}
                </div>
              )}
              <PackImportForm projectId={activeProjectId} actor={activeActorId} />
            </article>

            <article className="stack-card">
              <h3>Skill YAML</h3>
              {/* ONE HOME: importing and exporting skills is Skills & MCP › Library › ⋯. */}
              <a className="kit-link" href="?area=skills&tab=library" data-testid="org-skills-link">
                Import or export in Skills &amp; MCP 
              </a>
            </article>

            <article className="stack-card">
              <h3>Installed roles</h3>
              {!roles.apiReachable ? (
                <p className="detail">
                  {roles.blockedReason ?? "Role API is unavailable."}
                </p>
              ) : roles.items.length === 0 ? (
                <p className="detail">
                  {installedCorePack
                    ? "No installed roles were returned for the active pack."
                    : "Install a company pack to provision role specs."}
                </p>
              ) : (
                <div className="feed-list">
                  {roles.items.map((role) => (
                    <div className="feed-row" key={role.id}>
                      <div>
                        <h4>{role.displayName}</h4>
                        <p className="detail">
                          {titleCaseToken(role.roleKey)} / autonomy {role.autonomyLevel} / trust{" "}
                          {role.trustScore}
                        </p>
                        <p className="detail">
                          {role.successfulRuns} successful runs / {role.policyViolationCount} policy
                          {" "}violations / {role.scopeViolationCount} scope violations
                        </p>
                        {role.sourceModuleId ? (
                          <p className="detail">
                            Packaged from {role.sourceModuleId}
                            {role.sourceModuleVersion
                              ? ` v${role.sourceModuleVersion}`
                              : ""}
                          </p>
                        ) : null}
                        {role.lastReviewedAt ? (
                          <p className="detail">
                            Last reviewed {formatDateTime(role.lastReviewedAt)}
                            {role.lastViolationAt
                              ? ` / last violation ${formatDateTime(role.lastViolationAt)}`
                              : ""}
                          </p>
                        ) : null}
                      </div>
                      <code className="mono">{role.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="enterprise" part={31} kept={keptOnly("enterprise")} scope={keptScope}>{shows("enterprise") ? (
        <section
          className="panel-stack"
          data-area="enterprise"
          aria-label="Identity providers"
          data-testid="sso-identity-section"
          data-community-included="true"
        >
          <div className="section-head">
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <h2>Identity providers</h2>
              <CommunityIncludedBadge label="SSO, Community" />
            </div>
            <p className="status-meta">
              Records for project {activeProjectId}. Secrets are referenced by name,
              never shown. Included in Community.
            </p>
          </div>
          <IdentityProvidersCatalogView
            feed={identityProvidersFeed}
            projectId={activeProjectId}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="enterprise" part={32} kept={keptOnly("enterprise")} scope={keptScope}>{shows("enterprise") ? (
        <section className="panel-stack" data-area="enterprise" aria-label="Self-hosted SSO management">
          <div className="stack-grid">
            <article
              className="stack-card"
              data-testid="sso-enterprise-identity-card"
              data-community-included="true"
            >
              <SurfaceHeading
                title="Self-hosted identity providers"
                editionId={editionId}
                communityIncluded
              />
              <p className="detail" style={{ marginTop: 8 }}>
                Self-hosted OIDC, SAML, and SCIM IdP registry, included in Community.
              </p>
              {!identityRegistry.apiReachable ? (
                <p className="detail">
                  {identityRegistry.blockedReason ?? "Identity provider API is unavailable."}
                </p>
              ) : (
                <>
                  {identityRegistry.identityProviders.length === 0 ? (
                    <p className="detail">
                      No OIDC, SAML, or SCIM identity provider metadata has been
                      registered.
                    </p>
                  ) : (
                    <div className="feed-list">
                      {identityRegistry.identityProviders.slice(0, 6).map((provider) => (
                        <div className="feed-row" key={provider.id}>
                          <div>
                            <h4>{provider.displayName}</h4>
                            <p className="detail">
                              {provider.providerKey} /{" "}
                              {titleCaseToken(provider.providerType)} /{" "}
                              {provider.testStatus}
                            </p>
                            <p className="detail">
                              Ref{" "}
                              {provider.issuer ??
                                provider.entityId ??
                                provider.scimBaseUrl ??
                                "not configured"}{" "}
                              / SecretRef {provider.secretRef ?? "not required"}
                            </p>
                            {provider.blockingGaps.length > 0 ? (
                              <p className="detail">
                                Gaps: {provider.blockingGaps.join(", ")}
                              </p>
                            ) : null}
                          </div>
                          <span
                            className={`pill${
                              provider.status === "active" ? "" : " warn"
                            }`}
                          >
                            {titleCaseToken(provider.status)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}

                  <ActionForm permission="identity_provider:manage"
                    action={upsertEnterpriseIdentityProviderAction}
                    className="composer"
                    id="identity-provider-form"
                  >
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <label className="field">
                      <span>Provider key</span>
                      <input className="input" name="provider_key" required />
                    </label>
                    <label className="field">
                      <span>Provider type</span>
                      <select className="input" name="provider_type" defaultValue="oidc">
                        <option value="oidc">OIDC</option>
                        <option value="saml">SAML</option>
                        <option value="scim">SCIM</option>
                      </select>
                    </label>
                    <label className="field">
                      <span>Display name</span>
                      <input className="input" name="display_name" required />
                    </label>
                    <label className="field">
                      <span>Issuer</span>
                      <input className="input" name="issuer" placeholder="https://idp.example" />
                    </label>
                    <label className="field">
                      <span>Audience</span>
                      <input className="input" name="audience" placeholder="boss-api" />
                    </label>
                    <label className="field">
                      <span><abbr>JWKS</abbr> <abbr>URL</abbr></span>
                      <input className="input" name="jwks_url" placeholder="https://idp.example/.well-known/jwks.json" />
                    </label>
                    <label className="field">
                      <span>SAML entity ID</span>
                      <input className="input" name="entity_id" />
                    </label>
                    <label className="field">
                      <span><abbr>SAML</abbr> <abbr>SSO</abbr> <abbr>URL</abbr></span>
                      <input className="input" name="sso_url" />
                    </label>
                    <label className="field">
                      <span>SAML certificate fingerprint</span>
                      <input className="input" name="certificate_fingerprint" />
                    </label>
                    <label className="field">
                      <span>SCIM base URL</span>
                      <input className="input" name="scim_base_url" />
                    </label>
                    <label className="field">
                      <span>SecretRef</span>
                      <input className="input" name="secret_ref" placeholder="secretref:idp-token" />
                    </label>
                    <label className="field">
                      <span>Status</span>
                      <select className="input" name="status" defaultValue="planned">
                        <option value="planned">Planned</option>
                        <option value="active">Active</option>
                        <option value="disabled">Disabled</option>
                      </select>
                    </label>
                    <SubmitButton className="button secondary" type="submit">
                      Save identity provider
                    </SubmitButton>
                  </ActionForm>
                </>
              )}
            </article>

            <article
              className="stack-card"
              data-testid="sso-identity-rollout-card"
              data-community-included="true"
            >
              <SurfaceHeading
                title="Identity rollout policies"
                editionId={editionId}
                communityIncluded
              />
              {!identityRegistry.apiReachable ? (
                <p className="detail">
                  {identityRegistry.blockedReason ?? "Enterprise API is unavailable."}
                </p>
              ) : (
                <>
                  {identityRegistry.identityRolloutPolicies.length === 0 ? (
                    <p className="detail">
                      No identity rollout policy is configured. SAML login and SCIM
                      runtime provisioning stay blocked until a policy is approved.
                    </p>
                  ) : (
                    <div className="feed-list">
                      {identityRegistry.identityRolloutPolicies.map((policy) => (
                        <div className="feed-row" key={policy.id}>
                          <div>
                            <h4>{titleCaseToken(policy.providerType)}</h4>
                            <p className="detail">
                              {titleCaseToken(policy.runtimeMode)} / domains{" "}
                              {policy.allowedDomains.join(", ") || "not restricted"}
                            </p>
                            <p className="detail">
                              Updated by {actorWords(policy.createdBy)} at{" "}
                              {formatDateTime(policy.updatedAt)}
                            </p>
                            {policy.rolloutNotes ? (
                              <p className="detail">{policy.rolloutNotes}</p>
                            ) : null}
                          </div>
                          <span
                            className={`pill${
                              policy.runtimeMode === "auth_allowed" ||
                              policy.runtimeMode === "provisioning_allowed"
                                ? ""
                                : " warn"
                            }`}
                          >
                            {titleCaseToken(policy.runtimeMode)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}

                  <ActionForm permission="identity_provider:manage"
                    action={upsertEnterpriseIdentityRolloutPolicyAction}
                    className="composer compact"
                  >
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <label className="field">
                      <span>Provider type</span>
                      <select className="input" name="provider_type" defaultValue="saml">
                        <option value="oidc">OIDC</option>
                        <option value="saml">SAML</option>
                        <option value="scim">SCIM</option>
                      </select>
                    </label>
                    <label className="field">
                      <span>Runtime mode</span>
                      <select className="input" name="runtime_mode" defaultValue="disabled">
                        <option value="disabled">Disabled</option>
                        <option value="metadata_only">Metadata only</option>
                        <option value="auth_allowed">Auth allowed</option>
                        <option value="provisioning_allowed">Provisioning allowed</option>
                      </select>
                    </label>
                    <label className="field">
                      <span>Allowed domains</span>
                      <textarea
                        className="textarea"
                        name="allowed_domains"
                        placeholder="example.com"
                      />
                    </label>
                    <label className="field">
                      <span>Rollout notes</span>
                      <textarea
                        className="textarea"
                        name="rollout_notes"
                        placeholder="Approval, IdP environment, and rollback notes."
                      />
                    </label>
                    <label className="field">
                      <span>Metadata JSON</span>
                      <textarea
                        className="textarea"
                        name="metadata_json"
                        defaultValue={`{"source":"mission_control"}`}
                      />
                    </label>
                    <SubmitButton className="button secondary" type="submit">
                      Save rollout policy
                    </SubmitButton>
                  </ActionForm>
                </>
              )}
            </article>

            <article
              className="stack-card"
              data-testid="sso-scim-card"
              data-community-included="true"
            >
              <SurfaceHeading
                title="SCIM provisioning"
                editionId={editionId}
                communityIncluded
              />
              {!identityRegistry.apiReachable ? (
                <p className="detail">
                  {identityRegistry.blockedReason ?? "Enterprise API is unavailable."}
                </p>
              ) : (
                <>
                  <div className="feed-list">
                    {identityRegistry.scimGroups.length === 0 ? (
                      <p className="detail">No SCIM groups have been provisioned.</p>
                    ) : (
                      identityRegistry.scimGroups.slice(0, 4).map((group) => (
                        <div className="feed-row" key={group.id}>
                          <div>
                            <h4>{group.displayName}</h4>
                            <p className="detail">
                              {group.externalId ?? "no external id"} / {group.status}
                            </p>
                            <p className="detail">
                              Roles {group.roleKeys.join(", ") || "none"} / permissions{" "}
                              {group.permissions.length}
                            </p>
                          </div>
                          <span className="pill">{titleCaseToken(group.status)}</span>
                        </div>
                      ))
                    )}
                    {identityRegistry.scimUsers.length === 0 ? (
                      <p className="detail">No SCIM users have been provisioned.</p>
                    ) : (
                      identityRegistry.scimUsers.slice(0, 4).map((user) => (
                        <div className="feed-row" key={user.id}>
                          <div>
                            <h4>{user.displayName}</h4>
                            <p className="detail">
                              {user.userName} / member {user.memberId} /{" "}
                              {user.active ? "active" : "inactive"}
                            </p>
                            <p className="detail">
                              Roles {user.roleKeys.join(", ") || "none"} / groups{" "}
                              {user.groups.join(", ") || "none"}
                            </p>
                          </div>
                          <span className={`pill${user.active ? "" : " warn"}`}>
                            {user.active ? "active" : "inactive"}
                          </span>
                        </div>
                      ))
                    )}
                  </div>

                  <ActionForm permission="identity_provider:manage" action={upsertEnterpriseScimGroupAction} className="composer">
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <label className="field">
                      <span>Group display name</span>
                      <input className="input" name="display_name" required />
                    </label>
                    <label className="field">
                      <span>External group ID</span>
                      <input className="input" name="external_id" />
                    </label>
                    <label className="field">
                      <span>Role keys</span>
                      <textarea className="input" name="role_keys" placeholder="operator" />
                    </label>
                    <label className="field">
                      <span>Permissions</span>
                      <textarea
                        className="input"
                        name="permissions"
                        placeholder="command_submit&#10;enterprise_manage"
                      />
                    </label>
                    <SubmitButton className="button secondary" type="submit">
                      Upsert SCIM group
                    </SubmitButton>
                  </ActionForm>

                  <ActionForm permission="identity_provider:manage" action={upsertEnterpriseScimUserAction} className="composer">
                    <input type="hidden" name="project_id" value={activeProjectId} />
                    <input type="hidden" name="actor" value={activeActorId} />
                    <label className="field">
                      <span>User name</span>
                      <input className="input" name="user_name" required />
                    </label>
                    <label className="field">
                      <span>Display name</span>
                      <input className="input" name="display_name" required />
                    </label>
                    <label className="field">
                      <span>External user ID</span>
                      <input className="input" name="external_id" />
                    </label>
                    <label className="field">
                      <span>Role keys</span>
                      <textarea className="input" name="role_keys" placeholder="operator" />
                    </label>
                    <label className="field">
                      <span>Permissions</span>
                      <textarea
                        className="input"
                        name="permissions"
                        placeholder="command_submit&#10;enterprise_manage"
                      />
                    </label>
                    <label className="field">
                      <span>Groups</span>
                      <textarea className="input" name="groups" placeholder="ops" />
                    </label>
                    <label className="check-row">
                      <input type="hidden" name="active" value="false" />
                      <input type="checkbox" name="active" value="true" defaultChecked />
                      <span>Active user grants org-member access</span>
                    </label>
                    <SubmitButton className="button secondary" type="submit">
                      Upsert SCIM user
                    </SubmitButton>
                  </ActionForm>
                </>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="org" part={33} kept={keptOnly("org")} scope={keptScope}>{shows("org") ? (
        <section className="panel-stack" data-area="org" aria-label="Agent marketplace">
          <div className="section-head">
            <div>
              <h2>Agent marketplace</h2>
            </div>
          </div>

          <article className="stack-card">
            <h3>Available agent modules</h3>
            {!agentModules.apiReachable ? (
              <p className="detail">
                {agentModules.blockedReason ?? "Agent module API is unavailable."}
              </p>
            ) : agentModules.items.length === 0 ? (
              <p className="detail">No agent modules are available.</p>
            ) : (
              <div className="feed-list">
                {agentModules.items.map((module) => (
                  <div className="feed-row" key={module.moduleId}>
                    <div>
                      <h4>{module.displayName}</h4>
                      <p className="detail">
                        {module.moduleId} / {module.publisher} / {module.category}
                      </p>
                      <p className="detail">{module.description}</p>
                      <p className="detail">
                        v{module.version} / {module.roleKey ?? "no role"} /{" "}
                        {module.jobKinds.join(", ")}
                      </p>
                      <p className="detail">
                        {module.priceModel ?? "custom pricing"}
                        {module.priceUsdMicros
                          ? ` / ${formatMicros(module.priceUsdMicros)}`
                          : ""}
                      </p>
                      <p className="detail">
                        Required entitlements{" "}
                        {module.requiredEntitlements.length > 0
                          ? module.requiredEntitlements.join(", ")
                          : "none"}{" "}
                        / {titleCaseToken(module.entitlementStatus)}
                      </p>
                    </div>
                    {module.installed ? (
                      <div className="button-stack">
                        <span className="pill">
                          installed
                          {module.installedAt
                            ? ` ${formatDateTime(module.installedAt)}`
                            : ""}
                        </span>
                        <ActionForm permission="pack:install" action={uninstallAgentModuleAction}>
                          <input type="hidden" name="module_id" value={module.moduleId} />
                          <input type="hidden" name="project_id" value={activeProjectId} />
                          <input type="hidden" name="actor" value={activeActorId} />
                          <input
                            type="hidden"
                            name="reason"
                            value="Disabled from Mission Control marketplace."
                          />
                          <SubmitButton className="button ghost" type="submit">
                            Uninstall
                          </SubmitButton>
                        </ActionForm>
                        <ActionForm permission="pack:install" action={rollbackAgentModuleAction}>
                          <input type="hidden" name="module_id" value={module.moduleId} />
                          <input type="hidden" name="project_id" value={activeProjectId} />
                          <input type="hidden" name="actor" value={activeActorId} />
                          <input
                            type="hidden"
                            name="reason"
                            value="Rollback requested from Mission Control marketplace."
                          />
                          <SubmitButton className="button secondary" type="submit">
                            Roll back
                          </SubmitButton>
                        </ActionForm>
                      </div>
                    ) : (
                      <ActionForm permission="pack:install" action={installAgentModuleAction}>
                        <input type="hidden" name="module_id" value={module.moduleId} />
                        <input type="hidden" name="project_id" value={activeProjectId} />
                        <input type="hidden" name="actor" value={activeActorId} />
                        <SubmitButton className="button secondary" type="submit">
                          Install module
                        </SubmitButton>
                      </ActionForm>
                    )}
                  </div>
                ))}
              </div>
            )}
          </article>

          <article className="stack-card">
            <h3>Module install records</h3>
            {!agentModules.apiReachable ? (
              <p className="detail">
                {agentModules.blockedReason ?? "Agent module API is unavailable."}
              </p>
            ) : agentModules.installRecords.length === 0 ? (
              <p className="detail">
                No module install or denial records have been recorded yet.
              </p>
            ) : (
              <div className="feed-list">
                {agentModules.installRecords.slice(0, 8).map((record) => (
                  <div className="feed-row" key={record.id}>
                    <div>
                      <h4>{record.moduleId}</h4>
                      <p className="detail">
                        {record.action} / {record.status} / actor {actorWords(record.actor)}
                      </p>
                      <p className="detail">
                        {record.fromVersion ?? "none"} {"->"}{" "}
                        {record.toVersion ?? "none"} /{" "}
                        {formatDateTime(record.createdAt)}
                      </p>
                      <p className="detail">
                        Entitlement result{" "}
                        {typeof record.entitlementResult.status === "string"
                          ? titleCaseToken(record.entitlementResult.status)
                          : "recorded"}
                        {typeof record.entitlementResult.reason === "string"
                          ? ` / ${record.entitlementResult.reason}`
                          : ""}
                      </p>
                      {metadataString(record.metadata, "module_integrity_artifact_id") ? (
                        <p className="detail">
                          Integrity packet:{" "}
                          {metadataString(
                            record.metadata,
                            "module_integrity_artifact_id",
                          )}
                        </p>
                      ) : null}
                    </div>
                    <span
                      className={`pill${record.status === "applied" ? "" : " warn"}`}
                    >
                      {titleCaseToken(record.status)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </article>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="reports" part={34} kept={keptOnly("reports")} scope={keptScope}>{shows("reports") ? (
        <section className="panel-stack" data-area="reports" aria-label="Reports">
          <div className="section-head">
            <div>
              <h2>Reports</h2>
            </div>
          </div>
          {(() => {
            const receipt = receipts.items[0];
            // Prefer a governed code-task receipt: it carries the real changes /
            // tests / cost / files behind the effect. Match the latest receipt to
            // its run when possible, else fall back to any run with evidence.
            const codeTask =
              (receipt
                ? codeTasksFeed.items.find(
                    (ct) =>
                      (receipt.createdByJobId?.includes(ct.id) ?? false) ||
                      receipt.dedupeKey.includes(ct.id) ||
                      (ct.pull_request_url != null && receipt.providerRef === ct.pull_request_url),
                  )
                : undefined) ??
              codeTasksFeed.items.find(
                (ct) =>
                  ct.state &&
                  (ct.state.additions != null ||
                    ct.state.files_changed != null ||
                    (ct.state.tests?.length ?? 0) > 0),
              );
            if (codeTask) {
              const st = codeTask.state ?? {};
              const tests = structuredCodeTaskTests(st);
              const testTotal = tests.length;
              const testPass = tests.filter((t) => t.exit_code === 0).length;
              const testDurationMs = tests.reduce((acc, t) => acc + (t.duration_ms ?? 0), 0);
              const costMicros = st.cost_usd_micros ?? codeTask.usage?.cost_usd_micros;
              const testsGreen = testTotal > 0 ? testPass === testTotal : st.tests_passed === true;
              const verified = codeTask.status === "completed" && testsGreen;
              const failed = codeTask.status === "failed" || codeTask.status === "blocked";
              const modelName = st.model ?? codeTask.usage?.model;
              const paths = st.paths ?? [];
              const checks: { ok: boolean; label: string }[] = [];
              if (st.tests_passed != null || testTotal > 0)
                checks.push({
                  ok: testsGreen,
                  label: `Tests ${testTotal > 0 ? `pass (${testPass}/${testTotal})` : st.tests_passed ? "pass" : "did not pass"}`,
                });
              if (st.security_verdict)
                checks.push({ ok: /pass|clean|ok|none/i.test(st.security_verdict), label: `Security scan, ${st.security_verdict}` });
              if (st.reviewer_independent != null)
                checks.push({ ok: st.reviewer_independent, label: "Independent reviewer signed off" });
              if (st.regressions_ok != null)
                checks.push({ ok: st.regressions_ok, label: "No regressions detected" });
              if (st.consistency_verdict)
                checks.push({ ok: /pass|ok|consistent/i.test(st.consistency_verdict), label: `Consistency, ${st.consistency_verdict}` });
              if (checks.length === 0)
                checks.push({ ok: verified, label: verified ? "Governed pipeline completed" : `Status, ${codeTask.status}` });
              return (
                <article className="mission-evidence-receipt">
                  <header>
                    <span className="mission-receipt-avatar">CT</span>
                    <span>
                      <strong>{codeTask.title}</strong>
                      <small>
                        {codeTask.id}
                        {modelName ? `, ${modelName}` : ""}, {codeTask.phase}
                      </small>
                    </span>
                    <span className={`status-text ${verified ? "verified" : failed ? "blocked" : "running"}`}>
                      <span className={`dot ${verified ? "green" : failed ? "red" : "teal"}`} />
                      {verified ? "verified" : codeTask.status}
                    </span>
                  </header>
                  <div className="mission-receipt-metrics mission-receipt-metrics--four">
                    <span>
                      <small>Changes</small>
                      <strong className="mission-receipt-changes">
                        {st.additions != null || st.deletions != null ? (
                          <>
                            <span className="add">+{st.additions ?? 0}</span>{" "}
                            <span className="del">−{st.deletions ?? 0}</span>
                          </>
                        ) : st.files_changed != null ? (
                          // Not "—" beside "Files changed, 53": the files are known, the
                          // line counts are what was not recorded (console walk, 2026-10-02).
                          `${st.files_changed} files`
                        ) : (
                          "—"
                        )}
                      </strong>
                    </span>
                    <span>
                      <small>Tests</small>
                      <strong>
                        {testTotal > 0
                          ? `${testPass}/${testTotal} passed`
                          : st.tests_passed != null
                            ? st.tests_passed
                              ? "pass"
                              : "fail"
                            : "—"}
                      </strong>
                    </span>
                    <span><small>Cost</small><strong>{costMicros != null ? formatMicros(costMicros) : "—"}</strong></span>
                    <span><small>Test duration</small><strong>{formatMsDuration(testDurationMs)}</strong></span>
                  </div>
                  <div className="mission-receipt-verification">
                    <strong>Verification</strong>
                    {checks.map((c, i) => (
                      <p key={i}>{c.label}</p>
                    ))}
                  </div>
                  <div className="mission-receipt-files">
                    <strong>
                      Files changed{st.files_changed != null ? ` (${st.files_changed})` : ""}
                    </strong>
                    {paths.length > 0 ? (
                      paths.slice(0, 14).map((p, i) => <code key={i}>{p}</code>)
                    ) : (
                      <code>
                        {st.summary
                          ?? (st.files_changed
                            ? `${st.files_changed} files changed; this run did not record their paths, the pull request lists them.`
                            : "No file list recorded for this run.")}
                      </code>
                    )}
                    {codeTask.pull_request_url ? (
                      <a href={changeHref(codeTask.pull_request_url)} {...linkTarget(codeTask.pull_request_url)}>
                        {codeTask.pull_request_url}
                      </a>
                    ) : null}
                  </div>
                </article>
              );
            }
            if (receipt) {
              return (
                <article className="mission-evidence-receipt">
                  <header>
                    <span className="mission-receipt-avatar">RC</span>
                    <span>
                      <strong>{titleCaseToken(receipt.effectKind)}</strong>
                      <small>{receipt.id}, {formatDateTime(receipt.createdAt)}</small>
                    </span>
                    <span className="status-text verified"><span className="dot green" />{receipt.status}</span>
                  </header>
                  <div className="mission-receipt-metrics">
                    <span><small>Provider ref</small><strong>{receipt.providerRef ?? "Local control plane"}</strong></span>
                    <span><small>Job lineage</small><strong>{receipt.createdByJobId ?? "Canonical event"}</strong></span>
                    <span><small>Dedupe key</small><strong>{receipt.dedupeKey}</strong></span>
                  </div>
                  <div className="mission-receipt-verification">
                    <strong>Verification</strong>
                    <p>Durable receipt recorded in the control plane</p>
                    <p>Unique dedupe key prevents duplicate effects</p>
                    <p>Provider and job lineage remain auditable</p>
                  </div>
                </article>
              );
            }
            return (
              <p className="empty-state">No effect receipts have been recorded for this project yet.</p>
            );
          })()}
          <QaScorecardIsland feed={qaScorecard} />
          <ReportsView report={report} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="capabilities" part={35} kept={keptOnly("capabilities")} scope={keptScope}>{shows("capabilities") ? (
        <section className="panel-stack" data-area="capabilities" aria-label="Capabilities">
          <div className="section-head">
            <div>
              <h2>Capabilities</h2>
            </div>
          </div>
          <CapabilitiesView
            projectId={activeProjectId}
            actor={activeActorId}
            nativeTools={capabilities.nativeTools}
            skills={capabilities.skills}
            mcpServers={capabilities.mcpServers}
            apiReachable={capabilities.apiReachable}
            engineLabel={capabilities.engineLabel}
            engineModel={capabilities.engineModel}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="meetings" part={36} kept={keptOnly("meetings")} scope={keptScope}>{shows("meetings") ? (
        <section className="panel-stack" data-area="meetings" aria-label="Panels">
          {/* PANELS. Off the nav: a workflow's panel step opens its room inline and links here
              for the full view; the vote and maintenance live in each room's drawer. */}
          <MeetingsHome
            projectId={activeProjectId}
            orgId={activeOrgId}
            actor={activeActorId}
            meetings={meetingRooms.items}
            totals={meetingRooms.totals ?? null}
            roles={meetingRooms.roles}
            tasks={tasks.items.map((t) => ({ id: t.id, title: t.title }))}
            apiReachable={meetingRooms.apiReachable}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="workforce" part={37} kept={keptOnly("workforce")} scope={keptScope}>{shows("workforce") ? (
        <section className="panel-stack" data-area="workforce" aria-label="Agent Studio">
          <WorkforceArea workforce={workforceData} chart={orgChartData} studio={agentStudioFeed}
                         actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        {/* THE GRAPH (KNOWLEDGE_GRAPH_PRODUCT_SPEC.md §5). Fetches its own views client-side,
            scoped to the active project; nothing for it is fetched here. */}
        <KeptArea area="knowledge" part={38} kept={keptOnly("knowledge")} scope={keptScope}>{shows("knowledge") ? (
        <section className="panel-stack" data-area="knowledge" aria-label="Knowledge Graph">
          {/* Keyed on the project: another project's Graph starts fresh, never with this one's repos. */}
          <GraphArea key={activeProjectId} projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId}
                     projectType={activeProject?.projectType} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="processes" part={39} kept={keptOnly("processes")} scope={keptScope}>{shows("processes") ? (
        <section className="panel-stack" data-area="processes" aria-label="Agent processes">
          <AgentProcesses projectId={activeProjectId} actor={activeActorId} />
          <ProcessManager projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        {/* INFRA AND OBSERVABILITY (infra-observability spec §4). Two screens, two questions:
            where it runs and how it got there, and whether it is alive. Each fetches its own
            ETag'd views client-side, scoped to the active project, and never refreshes the
            console; nothing for them is fetched here. */}
        <KeptArea area="infra" part={40} kept={keptOnly("infra")} scope={keptScope}>{shows("infra") ? (
        <section className="panel-stack" data-area="infra" aria-label="Infra">
          <InfraHome projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="observability" part={41} kept={keptOnly("observability")} scope={keptScope}>{shows("observability") ? (
        <section className="panel-stack" data-area="observability" aria-label="Observability">
          <ObsHome projectId={activeProjectId} actor={activeActorId} orgId={activeOrgId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="shepherd" part={42} kept={keptOnly("shepherd")} scope={keptScope}>{shows("shepherd") ? (
        <section className="panel-stack" data-area="shepherd" aria-label="Task Shepherd">
          <div className="section-head">
            <div>
              <h2>Task shepherd</h2>
            </div>
          </div>
          <ShepherdConsole initial={shepherdOverview} />
        </section>
        ) : null}</KeptArea>

        {/* Apps, the object the console never had.
            A run is a job; an app is the thing a person has in mind. Its spec is under
            Meetings, its runs under Code Tasks, its preview under CI/CD and its health under
            Monitoring, so "where is my ApproveIt?" had no answer and was reconstructed by
            hand. This groups the runs into apps and puts each one's life on a single row. */}
        <KeptArea area="code_tasks" part={43} kept={keptOnly("code_tasks")} scope={keptScope}>{shows("code_tasks") ? (
        <section className="panel-stack" data-area="code_tasks" aria-label="Code Tasks">
          <CodeTasksHome
            projectId={activeProjectId}
            orgId={activeOrgId}
            codeTasks={codeTasksFeed.items.map(slimRunForFactory)}
            codeTaskTotal={codeTasksFeed.total}
            // A panel that is RUNNING has no code run yet, so Factory, which lists runs --
            // could not show it at all. The work existed and the page that tracks work said
            // nothing, which is why a convened meeting looked like a dead button.
            meetings={meetingRooms.items}
            apiReachable={codeTasksFeed.apiReachable}
            previews={previewFeed.items}
            previewBlockedReason={previewFeed.blockedReason}
            benchmarks={qaBenchmarkApps}
            actor={activeActorId}
            githubPlane={wipStatus?.githubPlane}
            githubPlaneLabel={wipStatus?.githubPlaneReason}
            githubFullName={wipStatus?.githubFullName}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="foundations" part={44} kept={keptOnly("foundations")} scope={keptScope}>{shows("foundations") ? (
        <section data-area="foundations" aria-label="Design foundations">
          <FoundationsScreen />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="components" part={45} kept={keptOnly("components")} scope={keptScope}>{shows("components") ? (
        <section data-area="components" aria-label="Component library">
          <ComponentsScreen />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="health" part={46} kept={keptOnly("health")} scope={keptScope}>{shows("health") ? (
        <section className="panel-stack" data-area="health" aria-label="Health & Reports">
          {/* OPERATION VIGIL (BOSSAPP-1678): the fleet overview, reports and problems, plus every
              capability Reliability and AI SRE had (operator, 2026-12-11), each a tab. The folded
              tabs are drawn here, on the server, only when open. */}
          <HealthHome
            projectId={activeProjectId}
            actor={activeActorId}
            incidents={needsIncidents ? (
              <>
                <section className="panel-stack" aria-label="On-call SRE">
                  <div className="section-head">
                    <div><h2>On-call</h2></div>
                    <p className="status-meta">Notify adapters default to dry-run until a token or webhook is configured.</p>
                  </div>
                  <OncallSreHome status={oncallSreStatus} />
                </section>
                <section className="panel-stack" aria-label="Incident board">
                  <div className="section-head"><div><h2>Incidents</h2></div></div>
                  <ReliabilityHome feed={reliabilityFeed} />
                </section>
                <section className="panel-stack" aria-label="Knowledge graph">
                  <div className="section-head"><div><h2>Knowledge graph</h2></div></div>
                  <KnowledgeGraphPanel feed={knowledgeGraphFeed} />
                  {/* Search, why, blast radius and the knowledge settings moved to Graph (KG spec §5.1). */}
                  <KnowledgeMovedCard to="explorer" orgId={activeOrgId} projectId={otherProject ? activeProjectId : null} />
                </section>
              </>
            ) : null}
            sre={needsSre ? (
              <section className="panel-stack" aria-label="AI SRE">
                <div className="section-head">
                  <div><h2>AI SRE</h2></div>
                  <p className="status-meta">Not public GA.</p>
                </div>
                <AiSreHome feed={aiSreFeed} />
              </section>
            ) : null}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="tasks" part={47} kept={keptOnly("tasks")} scope={keptScope}>{shows("tasks") ? (
        <section className="panel-stack" data-area="tasks" aria-label="Tasks">
          <TasksHome projectId={activeProjectId} actor={activeActorId} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="discovery" part={50} kept={keptOnly("discovery")} scope={keptScope}>{shows("discovery") ? (
        <section className="panel-stack" data-area="discovery" aria-label="Research">
          {/* RESEARCH. Off the nav: a workflow's research step opens its dossier inline and
              links here for the full view. */}
          <DiscoveriesHome
            projectId={activeProjectId}
            actor={activeActorId}
            orgId={activeOrgId}
            discoveries={discoveryFeed.items}
            totals={discoveryFeed.totals ?? null}
            apiReachable={discoveryFeed.apiReachable}
            initialDiscoveryId={requestedDiscovery}
          />
        </section>
        ) : null}</KeptArea>

        {/* The Coding Pipeline page folded into Setup › Model routing (its profiles are the
            floor presets); `?area=pipeline` redirects there (legacy-areas.ts). Its Factory scale
            card lives under Operations. */}

        <KeptArea area="sandboxes" part={51} kept={keptOnly("sandboxes")} scope={keptScope}>{shows("sandboxes") ? (
        <section className="panel-stack" data-area="sandboxes" aria-label="Sandboxes">
          <div className="section-head">
            <div>
              <h2>Sandboxes</h2>
            </div>
          </div>
          <SandboxesHome
            sandboxes={sandboxFeed.items}
            apiReachable={sandboxFeed.apiReachable}
            unavailable={sandboxFeed.unavailable}
            host={sandboxFeed.host}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="delivery_workflows" part={52} kept={keptOnly("delivery_workflows")} scope={keptScope}>{shows("delivery_workflows") ? (
        <section className="panel-stack" data-area="delivery_workflows" aria-label="Workflows">
          <DeliveryWorkflows projectId={activeProjectId} actor={activeActorId} homeProjectId={selectedOrg.project_id} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="activity" part={53} kept={keptOnly("activity")} scope={keptScope}>{shows("activity") ? (
        <section className="panel-stack" data-area="activity" aria-label="Activity log">
          {/* NO WORK BOARD HERE. The Factory flow board ("where official work is, and why it
              stalled") used to sit above this log. It is a status board, not a log: it answers
              where work stands, while this screen exists to answer what the machinery actually
              emitted, BOSS's own records, the workflow's steps, the deploys, and the
              containers' output. Mixing the two made the log look like a dashboard and pushed
              the first log line below the fold. */}
          {/* The viewer reads `?run=` and `?wfr=` itself. Neither can be passed from here: this is a server
              component, and the Factory links across with pushState, a client-side navigation
              that never re-runs it. Threading it through props would have worked on a reload
              and silently done nothing on the click that matters. */}
          <ActivityTabs projectId={activeProjectId}
                        log={<LogExplorer projectId={activeProjectId} actor={activeActorId} />} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="work" part={54} kept={keptOnly("work")} scope={keptScope}>{shows("work") ? (
        <section className="panel-stack" data-area="work" aria-label="Task runs">
          <div className="section-head">
            <div>
              <h2>Task runs</h2>
            </div>
          </div>
          <MissionTaskBoard
            tasks={tasks.items}
            jobs={opsQueue.jobs}
            receipts={receipts.items}
          />
          <LiveJobsCard feed={liveJobs} />
          <PlansCard projectId={activeProjectId} plans={plansList} />
          <WorkBoard
            tasks={tasks.items}
            jobs={opsQueue.jobs}
            events={events.items}
            artifacts={artifacts.items}
            decisions={decisions.items}
            agentRuns={agentRuns.items}
            outputs={taskOutputs.items}
            initialTaskId={requestedWorkTask}
          />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="work" part={55} kept={keptOnly("work")} scope={keptScope}>{shows("work") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Company workspace</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Recent tasks</h3>
              {!tasks.apiReachable ? (
                <p className="detail">
                  {tasks.blockedReason ?? "Task API is unavailable."}
                </p>
              ) : tasks.items.length === 0 ? (
                <p className="detail">No tasks have been created yet.</p>
              ) : (
                <div className="feed-list">
                  {tasks.items.map((task) => (
                    <div className="feed-row" key={task.id}>
                      <div>
                        <h4>{task.title}</h4>
                        <p className="detail">
                          {task.status} / {task.priority} / risk {task.riskTier}
                        </p>
                        <p className="detail">
                          Owner {task.ownerRoleId ?? "unassigned"} / parent{" "}
                          {task.parentTaskId ?? "root"} / dependencies{" "}
                          {task.dependencyTaskIds.length}
                        </p>
                        {task.dueAt ? (
                          <p className="detail">Due {formatDateTime(task.dueAt)}</p>
                        ) : null}
                      </div>
                      <code className="mono">{task.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Meeting timeline</h3>
              {!meetings.apiReachable ? (
                <p className="detail">
                  {meetings.blockedReason ?? "Meeting API is unavailable."}
                </p>
              ) : meetings.items.length === 0 ? (
                <p className="detail">
                  No structured meetings have been scheduled or run yet.
                </p>
              ) : (
                <div className="feed-list">
                  {meetings.items.map((meeting) => (
                    <div className="feed-row" key={meeting.id}>
                      <div>
                        <h4>{meeting.title}</h4>
                        <p className="detail">
                          {meeting.status} / participants{" "}
                          {meeting.participants.length} / agenda{" "}
                          {meeting.agenda.length}
                        </p>
                        <p className="detail">
                          Actions {meeting.actionTaskIds.length} / decisions{" "}
                          {meeting.decisions.length} / dissent{" "}
                          {meeting.dissentRecords.length}
                        </p>
                        {meeting.blockedState ? (
                          <p className="detail">
                            Blocked:{" "}
                            {String(
                              meeting.blockedState.reason ??
                                meeting.blockedState.next_action ??
                                "review required",
                            )}
                          </p>
                        ) : null}
                        {meeting.minutesArtifactId ? (
                          <p className="detail">
                            Minutes {meeting.minutesArtifactId} / transcript{" "}
                            {meeting.transcriptArtifactId ?? "not linked"}
                          </p>
                        ) : (
                          <p className="detail">{meeting.purpose}</p>
                        )}
                      </div>
                      <code className="mono">{meeting.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Recent artifacts</h3>
              {!artifacts.apiReachable ? (
                <p className="detail">
                  {artifacts.blockedReason ?? "Artifact API is unavailable."}
                </p>
              ) : artifacts.items.length === 0 ? (
                <p className="detail">No artifacts have been created yet.</p>
              ) : (
                <div className="feed-list">
                  {artifacts.items.map((artifact) => (
                    <div className="feed-row" key={artifact.id}>
                      <div>
                        <h4>{artifact.title}</h4>
                        <p className="detail">
                          {titleCaseToken(artifact.artifactType)} /{" "}
                          {formatDateTime(artifact.createdAt)}
                        </p>
                      </div>
                      <code className="mono">{artifact.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Software Factory evidence</h3>
              {!decisions.apiReachable || !artifacts.apiReachable ? (
                <p className="detail">
                  {decisions.blockedReason ??
                    artifacts.blockedReason ??
                    "Decision or artifact evidence is unavailable."}
                </p>
              ) : softwareFactoryDecisionEvidence.length === 0 &&
                softwareFactoryArtifactEvidence.length === 0 ? (
                <p className="detail">
                  No Software Factory release evidence has been recorded yet.
                </p>
              ) : (
                <div className="feed-list">
                  {softwareFactoryDecisionEvidence.map((evidence) => (
                    <div className="feed-row" key={`decision:${evidence.decisionId}`}>
                      <div>
                        <h4>{evidence.title}</h4>
                        <p className="detail">
                          Release gate{" "}
                          {titleCaseToken(evidence.releaseGoNoGoStatus ?? "unknown")}{" "}
                          / validation{" "}
                          {titleCaseToken(evidence.validationStatus ?? "unknown")}
                        </p>
                        <p className="detail">
                          Review {evidence.reviewPacketArtifactId ?? "not linked"} / test{" "}
                          {evidence.testReportArtifactId ?? "not linked"}
                        </p>
                        <p className="detail">
                          Security {evidence.securityReviewArtifactId ?? "not linked"} /{" "}
                          go-no-go {evidence.releaseGoNoGoArtifactId ?? "not linked"}
                        </p>
                        {evidence.localValidationReceiptId ? (
                          <p className="detail">
                            Local validation receipt {evidence.localValidationReceiptId}
                          </p>
                        ) : null}
                        {evidence.pullRequestUrl ? (
                          <a href={changeHref(evidence.pullRequestUrl)} {...linkTarget(evidence.pullRequestUrl)}>
                            Open sandbox PR
                          </a>
                        ) : null}
                      </div>
                      <code className="mono">{evidence.decisionId}</code>
                    </div>
                  ))}
                  {softwareFactoryArtifactEvidence.map((artifact) => (
                    <div className="feed-row" key={`artifact:${artifact.id}`}>
                      <div>
                        <h4>{artifact.title}</h4>
                        <p className="detail">
                          {titleCaseToken(artifact.artifactType)} /{" "}
                          {formatDateTime(artifact.createdAt)}
                        </p>
                      </div>
                      <code className="mono">{artifact.id}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="work" part={56} kept={keptOnly("work")} scope={keptScope}>{shows("work") ? (
        <section className="panel-stack">
          <div className="section-head">
            <div>
              <h2>Recent events and failures</h2>
            </div>
          </div>

          <div className="stack-grid">
            <article className="stack-card">
              <h3>Recent events</h3>
              {!events.apiReachable ? (
                <p className="detail">
                  {events.blockedReason ?? "Event feed is unavailable."}
                </p>
              ) : events.items.length === 0 ? (
                <p className="detail">No events have been emitted yet.</p>
              ) : (
                <div className="feed-list">
                  {events.items.map((event) => (
                    <div className="feed-row" key={event.id}>
                      <div>
                        <h4>{titleCaseToken(event.eventType)}</h4>
                        <p className="detail">
                          {actorWords(event.actor)} / {event.entityType} / {formatDateTime(event.createdAt)}
                        </p>
                      </div>
                      <code className="mono">{event.entityId}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>

            <article className="stack-card">
              <h3>Deadletters</h3>
              {!deadletters.apiReachable ? (
                <p className="detail">
                  {deadletters.blockedReason ?? "Deadletter API is unavailable."}
                </p>
              ) : deadletters.items.length === 0 ? (
                <p className="detail">
                  No failed jobs or effects are currently isolated for review.
                </p>
              ) : (
                <div className="feed-list">
                  {deadletters.items.map((deadletter) => (
                    <div className="feed-row" key={deadletter.id}>
                      <div>
                        <h4>{deadletter.reason}</h4>
                        <p className="detail">
                          {deadletter.sourceKind} / {deadletter.status} /{" "}
                          {formatDateTime(deadletter.createdAt)}
                        </p>
                        {deadletter.incidentArtifactId ? (
                          <p className="detail">
                            Incident {deadletter.incidentArtifactId} / task{" "}
                            {deadletter.incidentTaskId ?? "not linked"}
                          </p>
                        ) : null}
                        {deadletter.requeuedJobId ? (
                          <p className="detail">
                            Requeued as {deadletter.requeuedJobId} by{" "}
                            {deadletter.resolvedBy ?? "unknown"}
                          </p>
                        ) : null}
                        {deadletter.latestRemediation ? (
                          <p className="detail">
                            Last remediation {deadletter.latestRemediation.action} /{" "}
                            {deadletter.latestRemediation.status}
                            {deadletter.latestRemediation.error
                              ? `, ${deadletter.latestRemediation.error}`
                              : ""}
                          </p>
                        ) : null}
                        {deadletter.relatedEntityId ? (
                          <p className="muted">
                            Related {deadletter.relatedEntityType ?? "entity"}: {" "}
                            <code className="mono">{deadletter.relatedEntityId}</code>
                            {deadletter.relatedStatus
                              ? ` / ${deadletter.relatedStatus}`
                              : ""}
                          </p>
                        ) : null}
                        <div className="inline-actions">
                          <ActionForm permission="deadletter:manage" action={createDeadletterIncidentAction}>
                            <input
                              type="hidden"
                              name="deadletter_id"
                              value={deadletter.id}
                            />
                            <input
                              type="hidden"
                              name="project_id"
                              value={activeProjectId}
                            />
                            <input
                              type="hidden"
                              name="actor"
                              value={activeActorId}
                            />
                            <input type="hidden" name="severity" value="high" />
                            <SubmitButton className="button secondary" type="submit">
                              Incident packet
                            </SubmitButton>
                          </ActionForm>
                          {deadletter.sourceKind === "job" &&
                          !deadletter.requeuedJobId ? (
                            <ActionForm permission="deadletter:manage" action={createDeadletterRemediationAction}>
                              <input
                                type="hidden"
                                name="deadletter_id"
                                value={deadletter.id}
                              />
                              <input
                                type="hidden"
                                name="project_id"
                                value={activeProjectId}
                              />
                              <input
                                type="hidden"
                                name="actor"
                                value={activeActorId}
                              />
                              <input
                                type="hidden"
                                name="remediation_action"
                                value="retry"
                              />
                              <input
                                type="hidden"
                                name="reason"
                                value="operator_requested_retry"
                              />
                              <SubmitButton className="button secondary" type="submit">
                                Retry
                              </SubmitButton>
                            </ActionForm>
                          ) : null}
                          <ActionForm permission="deadletter:manage" action={createDeadletterRemediationAction}>
                            <input
                              type="hidden"
                              name="deadletter_id"
                              value={deadletter.id}
                            />
                            <input
                              type="hidden"
                              name="project_id"
                              value={activeProjectId}
                            />
                            <input
                              type="hidden"
                              name="actor"
                              value={activeActorId}
                            />
                            <input
                              type="hidden"
                              name="remediation_action"
                              value="escalate"
                            />
                            <input
                              type="hidden"
                              name="reason"
                              value="operator_requested_escalate"
                            />
                            <SubmitButton className="button secondary" type="submit">
                              Escalate
                            </SubmitButton>
                          </ActionForm>
                          <ActionForm permission="deadletter:manage" action={createDeadletterRemediationAction}>
                            <input
                              type="hidden"
                              name="deadletter_id"
                              value={deadletter.id}
                            />
                            <input
                              type="hidden"
                              name="project_id"
                              value={activeProjectId}
                            />
                            <input
                              type="hidden"
                              name="actor"
                              value={activeActorId}
                            />
                            <input
                              type="hidden"
                              name="remediation_action"
                              value="hold"
                            />
                            <input
                              type="hidden"
                              name="reason"
                              value="operator_requested_hold"
                            />
                            <SubmitButton className="button secondary" type="submit">
                              Hold
                            </SubmitButton>
                          </ActionForm>
                        </div>
                      </div>
                      <code className="mono">{deadletter.sourceId}</code>
                    </div>
                  ))}
                </div>
              )}
            </article>
          </div>
        </section>
        ) : null}</KeptArea>

        <KeptArea area="decisions" part={57} kept={keptOnly("decisions")} scope={keptScope}>{shows("decisions") ? (
        <section data-area="decisions" aria-label="Decision inbox">
          <DecisionInbox
            feed={decisions}
            tasks={tasks.items}
            roles={roles.items}
            projectId={activeProjectId}
            actorId={activeActorId}
            orgId={activeOrgId}
            initialFilter={requestedDecisionFilter}
          />
          {/* Fact promotion moved to Graph › Rules review › Facts (KG spec §5.1). */}
          <KnowledgeMovedCard to="facts" orgId={activeOrgId} projectId={otherProject ? activeProjectId : null} />
        </section>
        ) : null}</KeptArea>

        <KeptArea area="decisions" part={58} kept={keptOnly("decisions")} scope={keptScope}>{shows("decisions") ? (
        <section className="panel-stack approval-rules-section" aria-label="Approval rules">
          <div className="section-head">
            <div>
              <h2>What needs your approval</h2>
            </div>
          </div>
          <ApprovalRulesView rules={approvalRules.rules} apiReachable={approvalRules.apiReachable} />
        </section>
        ) : null}</KeptArea>
      </AreaFrame>
      </>
  );
  };

  return (
    <ConsoleShell
      status={{
        // Online when the API answered at all: a refused status read is not an outage (lib/status).
        apiReachable: controlPlaneOnline(shellStatus),
        budgetState: shellStatus.budgetState,
        deadletters: shellDeadletters.items.length,
        pendingDecisions: shellStatus.pendingDecisions,
        setup: shellSetup?.badge ?? null,
        getStarted: shellSetup?.get_started ?? false,
        // Read here, on the server, because this is the URL the page's fetches actually use.
        controlPlane: API_URL,
      }}
      scope={{
        project: shellProject?.name ?? activeProjectId,
        actor: shellActor?.displayName ?? shellActorId,
        // The header shows names; anything that CALLS the API needs ids. The agent dock was
        // handed the display name ("BOSS dogfood bootstrap") and every request came back
        // "project not found", a label and an identifier are not interchangeable just
        // because both are strings.
        projectId: activeProjectId,
        actorId: shellActorId,
      }}
      org={{ id: activeOrgId, name: activeOrgName }}
      projects={{
        items: shellProjects.items.filter((p) => p.orgId === activeOrgId).map((p) => ({ id: p.id, name: p.name, type: p.projectType })),
        homeId: selectedOrg.project_id,
      }}
      editionId={editionId}
      initialArea={initialArea}
      // Sign out only means something when the console has a password; without one the button
      // led to a sign-in page that could only say authentication is not configured.
      signOutAvailable={!networkTrustedConsole()}
      identity={{ me: identity.me, org: identity.org, project: identity.project, stub: identityStubEnabled(), unavailable: identityUnavailable }}
      loadedAreas={[...loadedAreas]}
      renderedAreas={[...loadedAreas].filter((a) => fullAreas.has(a))}
      keptScope={keptScope}
      // Fresh on every render: the shell's signal that a refresh landed (ConsoleShell).
      renderToken={`${Date.now().toString(36)}.${Math.random().toString(36).slice(2, 8)}`}
    >
      <Suspense fallback={<AreaStreaming area={initialArea ?? shownArea} />}>
        <Areas />
      </Suspense>
    </ConsoleShell>
  );
}
