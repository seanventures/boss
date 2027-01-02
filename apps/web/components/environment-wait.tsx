"use client";

/**
 * WAITING ON THE ENVIRONMENT (BOSSAPP-1561; engine services/environment_blockers.py).
 *
 * No internet, DNS, a usage limit, no credit, a login that expired, a full disk, a host that
 * slept, a provider outage: the work is parked, never failed, and resumes by itself the moment
 * the blocker clears. THE ONE DRAWING every surface uses: the build card and Project › Work (via
 * WhyLine, wait code `environment:<cause>`), the run card, and the Command Center's banners
 * (one per blocker, in the host-advice banner the console already draws). Words come from the
 * server; this adds only the cause's icon and the tooltip.
 */
import React, { useCallback, useEffect, useState } from "react";
import {
  CloudSlash, CreditCard, Gauge, GlobeSimple, HardDrives, Key, Moon, Target, WifiSlash,
  type Icon,
} from "@phosphor-icons/react";

import { AdviceText, HostAdviceBanner, type HostAdvice } from "../app/host-advice";
import { useOnScreen } from "../lib/area-shown";
import { useLiveRefetch } from "../app/use-live";
import "./stuck-work.css";

export const ENVIRONMENT_WAIT_PREFIX = "environment";

const ICONS: Record<string, Icon> = {
  network_down: WifiSlash, dns: GlobeSimple, not_logged_in: Key, auth_expired: Key,
  auth_invalid: Key, model_rate_limited: Gauge, model_quota_exhausted: CreditCard,
  disk_full: HardDrives, host_asleep: Moon, provider_outage: CloudSlash, no_deploy_target: Target,
};

/** The cause in a wait code (`environment:network_down` → `network_down`), or null. */
export function environmentCause(code: string | null | undefined): string | null {
  const s = String(code ?? "");
  return s.startsWith(`${ENVIRONMENT_WAIT_PREFIX}:`) ? s.slice(ENVIRONMENT_WAIT_PREFIX.length + 1) : null;
}

export function EnvironmentIcon({ cause, size = 14 }: { cause: string | null | undefined; size?: number }) {
  const Glyph = ICONS[String(cause ?? "")] ?? CloudSlash;
  return <Glyph size={size} weight="bold" aria-hidden data-testid="env-wait-icon" data-cause={cause ?? ""} />;
}

/** "Waiting on the network · since 13:02 UTC" with its icon; the fix beside it (commands as
 *  code with Copy) and both in the tooltip. */
export function EnvironmentWait({ cause, words, detail, compact = false, testId = "env-wait" }: {
  cause: string | null; words: string; detail?: string; compact?: boolean; testId?: string;
}) {
  return (
    <span className="sw-why sw-why-env" data-who="boss" data-code={`${ENVIRONMENT_WAIT_PREFIX}:${cause ?? ""}`}
          data-testid={testId} role="status" title={[words, detail].filter(Boolean).join("\n")}>
      <EnvironmentIcon cause={cause} />
      <span className="sw-why-words">{words}</span>
      {!compact && detail ? <span className="sw-why-detail"><AdviceText text={detail} /></span> : null}
    </span>
  );
}

export type EnvironmentBanner = HostAdvice & { key?: string; since?: string; waiting?: number };

/** The Command Center's blockers: ONE banner per blocker, however many runs wait on it. Read
 *  again when the live stream says a blocker was raised or cleared (never on a timer while the
 *  stream is up; tests/polling-sites-only-go-down.test.ts). */
/** The banners' read. `fed` (the Command Center's view carried them, `environment_blockers`):
 *  no read of its own (console perf audit 2027-01-01). */
export function useEnvironmentBlockers(projectId: string, fed?: { part: unknown } | null): EnvironmentBanner[] {
  const [blockers, setBlockers] = useState<EnvironmentBanner[]>([]);
  const onScreen = useOnScreen() && !fed;
  const load = useCallback(async () => {
    if (fed) return;
    try {
      const res = await fetch(`/api/environment-blockers?project_id=${encodeURIComponent(projectId)}`,
                              { cache: "no-store" });
      if (!res.ok) return;
      const body = (await res.json()) as { blockers?: EnvironmentBanner[] };
      setBlockers(Array.isArray(body?.blockers) ? body.blockers : []);
    } catch {
      /* a hint about the environment never breaks the page */
    }
  }, [projectId, fed]);
  useEffect(() => { void load(); }, [load]);
  useLiveRefetch(load, {
    sources: ["event"], enabled: onScreen,
    match: (row) => ENVIRONMENT_EVENT.test(String(row.event_type ?? "")),
  });
  const part = fed?.part;
  const fromView = React.useMemo(() => (Array.isArray(part) ? (part as EnvironmentBanner[]) : []), [part]);
  return fed ? fromView : blockers;
}

/** The events that raise, clear or keep a blocker (environment_blockers, work_hold). */
const ENVIRONMENT_EVENT = /^environment\.|_on_environment$|resumed_from_environment$|^infra\.hold\./;

export function EnvironmentBanners({ blockers }: { blockers: EnvironmentBanner[] }) {
  const shown = blockers.filter((b) => b?.show);
  if (!shown.length) return null;
  return (
    <div className="env-banners" data-testid="env-banners">
      {shown.map((b) => (
        <div key={b.key ?? b.headline} data-testid="env-banner" data-cause={b.cause}
             title={[b.headline, b.detail, b.action,
                     b.waiting ? `${b.waiting} waiting on it; each resumes by itself when it clears.` : ""]
                     .filter(Boolean).join("\n")}>
          <HostAdviceBanner advice={b} />
        </div>
      ))}
    </div>
  );
}
