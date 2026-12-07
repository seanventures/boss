"use client";

import React, { useState } from "react";
import { CaretDown, CaretUp, Warning } from "@phosphor-icons/react";

import { tidyIds } from "../../lib/work-links";

/** WHY A RUN STOPPED, QUIETLY (UI walk 2026-12-07, P-9): the first sentence, raw ids shortened
 *  ("build ad50ce9f", never `crun_…`), the rest one press away — never a wall of amber prose. */
export function stopReasonParts(text: string): { lead: string; rest: string } {
  const tidy = tidyIds(String(text || "").trim());
  const cut = tidy.search(/[.!?](\s|$)/);
  const lead = cut >= 0 && cut < 220 ? tidy.slice(0, cut + 1) : tidy.length > 220 ? `${tidy.slice(0, 200).replace(/\s+\S*$/, "")}…` : tidy;
  const rest = tidy.slice(lead.endsWith("…") ? lead.length - 1 : lead.length).trim();
  return { lead, rest };
}

export function StopReason({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const { lead, rest } = stopReasonParts(text);
  return (
    <p className="dw-stop-reason" data-testid="dw-run-stop-reason">
      <Warning size={13} aria-hidden className="dw-stop-ico" />
      <span>{lead}{rest && open ? <> {rest}</> : null}</span>
      {rest ? (
        <button type="button" className="wf-link dw-stop-more" aria-expanded={open} onClick={() => setOpen((v) => !v)}
                data-testid="dw-run-stop-more" title={open ? "Show less" : "The whole reason"}>
          {open ? <CaretUp size={11} aria-hidden /> : <CaretDown size={11} aria-hidden />} {open ? "Less" : "More"}</button>
      ) : null}
    </p>
  );
}

