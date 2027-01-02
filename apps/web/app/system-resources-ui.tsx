"use client";

/**
 * Admission control (back-pressure), shown where people look (Phase 0b-C):
 *
 *   Observability › System   ADMISSION CONTROL   ● Elevated
 *                            Memory 1.0 GB free of 8.0 GB · Swap 0.6 GB of 1.0 GB · Disk 42.0 GB free
 *                            Running 1 build · 2 previews
 *                            Admission control (back-pressure): one build at a time while memory is elevated.
 *                            What to do: Stop a preview you are not using, or raise Docker's memory.
 *   Command Center header    [▣ One build at a time: memory elevated]  → Observability › System
 *
 * The words are the API's (memory_pressure.DOES / TODO); this file adds labels only. A reading
 * the API did not send is left out, never drawn as zero.
 */
import React, { useEffect, useState } from "react";
import { Memory } from "@phosphor-icons/react";

import { useOnScreen } from "../lib/area-shown";
import {
  chipWords, gb, levelTone, levelWord, parseResources, resourceLines, workWords,
  type ResourcesView,
} from "../lib/system-resources";
import { Go } from "./command-center/hero";

/** GET /api/system-resources every `pollMs` while on screen; null until (or unless) it reads. */
export function useSystemResources(pollMs = 30_000, fed?: { part: unknown } | null): ResourcesView | null {
  const [view, setView] = useState<ResourcesView | null>(null);
  const onScreen = useOnScreen();
  const isFed = !!fed;
  useEffect(() => {
    // Fed by the Command Center's view (`resources`): no read of its own (perf audit 2027-01-01).
    if (isFed) return undefined;
    let alive = true;
    const read = async () => {
      try {
        const res = await fetch("/api/system-resources", { cache: "no-store" });
        if (!res.ok || !alive) return;
        const parsed = parseResources(await res.json());
        if (alive && parsed) setView(parsed);
      } catch {
        /* A reading that fails leaves the last one; it never breaks the page it sits on. */
      }
    };
    read();
    const timer = onScreen ? setInterval(read, pollMs) : undefined;
    return () => { alive = false; if (timer) clearInterval(timer); };
  }, [pollMs, onScreen, isFed]);
  const part = fed?.part;
  const fromView = React.useMemo(() => (part ? parseResources(part) : null), [part]);
  return fed ? fromView : view;
}

function Reading({ k, v, testId }: { k: string; v: string; testId: string }) {
  return <span data-testid={testId}><span className="inf-muted">{k}</span> <span className="inf-num">{v}</span></span>;
}

/** The System Doctor's zone (Observability › System). */
export function ResourcesZone({ view }: { view: ResourcesView | null }) {
  if (!view) return null;
  const tone = levelTone(view.level);
  return (
    <section className="obs-zone" aria-labelledby="obs-resources-head" data-testid="obs-resources" data-level={view.level}>
      <div className="obs-line">
        <span id="obs-resources-head" className="obs-strong">ADMISSION CONTROL</span>
        <span className="obs-chip" data-tone={tone} data-testid="obs-resources-level"
              title={view.reasons.length ? view.reasons.join("\n") : "Nothing is short"}>
          <Memory size={12} weight="bold" aria-hidden /> {levelWord(view.level)}
        </span>
      </div>
      <span className="obs-line obs-work">
        {view.memory ? <Reading k="Memory" testId="obs-resources-memory"
                                v={`${gb(view.memory.availableMb)} free of ${gb(view.memory.totalMb)}`} /> : null}
        {view.swap ? <Reading k="Swap" testId="obs-resources-swap"
                              v={`${gb(view.swap.usedMb)} used of ${gb(view.swap.totalMb)}`} /> : null}
        {view.disk ? <Reading k="Disk" testId="obs-resources-disk"
                              v={`${view.disk.freeGb.toFixed(1)} GB free${view.disk.usedPct !== null ? ` (${Math.round(view.disk.usedPct)}% used)` : ""}`} /> : null}
        <Reading k="Running" testId="obs-resources-work" v={workWords(view)} />
      </span>
      {view.does ? <span className="inf-muted" data-testid="obs-resources-does" data-copy="data">{view.does}</span> : null}
      {view.todo ? (
        <span className="obs-line" data-testid="obs-resources-todo">
          <span className="obs-strong">What to do</span>
          <span data-copy="data">{view.todo}</span>
        </span>
      ) : null}
    </section>
  );
}

/** The Command Center header's chip: the level in a few words, every reading in its tooltip;
 *  opens Observability › System. */
export function ResourcesChip({ view, orgId }: { view: ResourcesView | null; orgId?: string }) {
  if (!view) return null;
  const text = chipWords(view);
  const tip = `${resourceLines(view).join("\n")}\nOpens Observability › System.`;
  return (
    <Go patch={{ area: "observability", view: "system" }} orgId={orgId} className="cc-chip cc-headroom"
        testId="cc-resources" title={tip} ariaLabel={`Admission control: ${text}. ${resourceLines(view).join(". ")}`}>
      <span className="cc-headroom-in" data-tone={levelTone(view.admission === "ok" ? view.level : view.admission)}
            data-level={view.admission}>
        <Memory size={12} weight="bold" aria-hidden />
        <span className="cc-headroom-text" data-testid="cc-resources-text">{text}</span>
      </span>
    </Go>
  );
}
