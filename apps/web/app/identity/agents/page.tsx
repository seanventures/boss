import { pageAllowed } from "../../../components/identity/route-shell";
import { ErrorState } from "../../../components/identity/states";
import { serverGet } from "../../../lib/identity/server";
import type { AgentsPage, Delegation } from "../../../lib/identity/types";
import { AgentsScreen } from "./agents-screen";

export const dynamic = "force-dynamic";

/** Identity › Agents (§9.6): the first page of agent identities (one per role, BOSSAPP-1538), and
 *  every grant that lets an agent act for someone. Search, filters and more pages read the API. */
export default async function IdentityAgentsPage() {
  if (!(await pageAllowed("/identity/agents"))) return null;
  const [agents, delegations] = await Promise.all([
    serverGet<AgentsPage>("/v1/identity/agents"),
    serverGet<{ delegations: Delegation[] }>("/v1/identity/delegations"),
  ]);
  // A failed read is said, never drawn as "no agents".
  if (!agents.ok) return <ErrorState what="agents" failure={agents} />;
  return (
    <AgentsScreen
      page={agents.data}
      delegations={delegations.ok ? delegations.data.delegations : null}
      delegationsFailure={!delegations.ok && delegations.status !== 403 ? delegations : null}
    />
  );
}
