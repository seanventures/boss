"use client";

/**
 * SETUP › FEATURES (sample setup wireframes G11): the org's "BOSS samples" switch, on by default.
 * On: the Workflow library shows every workflow BOSS ships in place (the grid on an empty
 * Library, the "From BOSS" strip) and sample projects set up in one click. Off: they are hidden;
 * the Shared library and Hello world stay. Writes PUT /v1/settings/boss_samples
 * (settings:update): the org's for an Owner or org Admin, this project's own pin otherwise.
 */
import React, { useCallback, useEffect, useState } from "react";
import { Package } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { couldNot, reasonOf } from "../../lib/action-result";
import { setupWrite } from "../../lib/setup-client";
import { fetchLibraryShelf } from "../../lib/workflow-api";
import { SectionLabel } from "../section-label";
import { toast } from "./parts";

const SHORT_TIP = "BOSS workflows, packs and sample projects, banking included. Off hides them.";
const TIP = "The workflows and packs BOSS ships (banking included) in Workflows › Library, and the "
  + "sample projects in Get started's gallery, one click each. Off hides them; the Shared library "
  + "and Hello World stay.";

export function FeaturesRow({ projectId, onSummary }: { projectId: string; onSummary?: (words: string) => void }) {
  const [on, setOn] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);

  const read = useCallback(async () => {
    try {
      const shelf = await fetchLibraryShelf(projectId);
      setOn(shelf.bossSamples);
    } catch {
      setOn(null);
    }
  }, [projectId]);
  useEffect(() => { void read(); }, [read]);
  useEffect(() => { if (on !== null) onSummary?.(`BOSS samples ${on ? "on" : "off"}`); }, [on, onSummary]);

  const set = async (next: boolean) => {
    setBusy(true);
    try {
      await setupWrite(projectId, "boss_samples", { value: next ? "on" : "off" },
                       { label: `BOSS samples: ${next ? "on" : "off"}` });
      await read();
      toast(`BOSS samples ${next ? "on" : "off"}`);
    } catch (error) {
      toast(couldNot("change BOSS samples", reasonOf(error), "Nothing changed."), "error");
    } finally { setBusy(false); }
  };

  return (
    <section className="su-row" data-testid="su-row-features" aria-label="Features" id="su-features">
      <div className="su-row-label"><SectionLabel as="span" tip={SHORT_TIP}>BOSS samples</SectionLabel></div>
      <div className="su-row-body su-stack">
        <div className="su-line" role="radiogroup" aria-label="BOSS samples">
          {([true, false] as const).map((value) => {
            const pressed = on === value;
            return (
              <GatedButton key={String(value)} permission="settings:update" type="button" role="radio"
                           aria-checked={pressed} disabled={busy || on === null}
                           className={`su-btn su-btn-sm${pressed ? " su-btn-primary" : ""}`}
                           data-testid={`su-boss-samples-${value ? "on" : "off"}`}
                           title={value ? "Show the workflows BOSS ships and sample projects" : "Hide them"}
                           onClick={() => { if (!pressed) void set(value); }}>
                <Package size={14} weight={pressed ? "fill" : "regular"} aria-hidden /> {value ? "On" : "Off"}
              </GatedButton>
            );
          })}
        </div>
        <span className="su-qb-line" data-testid="su-boss-samples-line" title={TIP} data-tip={SHORT_TIP}>
          {on === null ? "Reading…" : on ? "Shown in Workflows › Library" : "Hidden; Shared library stays"}
        </span>
      </div>
    </section>
  );
}
