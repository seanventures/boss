"use client";

/**
 * METRIC SOURCES (v1.5.3): every source with the tasks that read it, and Edit, Archive/Restore and
 * Delete on its row. Edit is the Add form in place (PATCH /v1/vigil/sources/{id}: name, config,
 * profile and its options, secret reference; never the kind). An archived source is kept for the
 * tasks that read it (each says so) and is never offered to a new task. Delete is refused while a
 * live task reads it; the row says which.
 */
import React, { useState } from "react";
import { Archive, ArrowCounterClockwise, PencilSimple, Plug, Plus, Trash, X } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import { SOURCE_KINDS, sourceUrl, sourcesUrl, type VigilSource } from "../../lib/vigil";
import { AddSource } from "./new-task";
import { Btn, Card, Pill, ReadError, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { ConnectionsButton } from "./ops-connections";

/** A confirm step for a consequential press (archive a task or a source): what happens, in words. */
export function ConfirmSheet({ title, children, confirm, onConfirm, onClose, testId, busy = false }: {
  title: string; children: React.ReactNode; confirm: string; onConfirm: () => void; onClose: () => void; testId: string; busy?: boolean;
}) {
  return (
    <Sheet title={title} testId={testId} onClose={onClose}>
      <div className="vg-col" style={{ gap: 12 }}>
        <div className="vg-note">{children}</div>
        <div className="vg-acts">
          <Btn icon={Archive} primary permission="vigil:manage" busy={busy} testId={`${testId}-yes`} onClick={onConfirm}>{confirm}</Btn>
          <Btn icon={X} onClick={onClose} testId={`${testId}-no`}>Cancel</Btn>
        </div>
      </div>
    </Sheet>
  );
}

function summary(x: VigilSource): string {
  const c = x.config ?? {};
  const v = (k: string) => (typeof c[k] === "string" ? (c[k] as string) : "");
  const opts = (c.profile_options ?? {}) as Record<string, unknown>;
  if (x.kind === "mcp") {
    return [`server ${v("server_id")}`, `profile ${v("profile") || "standard"}`,
            typeof opts.datasource_uid === "string" ? `datasource ${opts.datasource_uid}` : ""].filter(Boolean).join(" · ");
  }
  if (x.kind === "boss_floor") return `project ${v("project_id")}`;
  return [v("base_url"), v("datasource_uid") ? `datasource ${v("datasource_uid")}` : ""].filter(Boolean).join(" · ");
}

export function MetricSources() {
  const got = useVigilRead<{ sources: VigilSource[] }>(sourcesUrl(), 60_000);
  const [editing, setEditing] = useState<VigilSource | null>(null);
  const [adding, setAdding] = useState(false);
  const [archiving, setArchiving] = useState<VigilSource | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const list = got.data?.sources ?? [];
  const act = async (x: VigilSource, what: "archive" | "restore" | "delete") => {
    setBusy(`${what}:${x.id}`);
    const ok = what === "delete"
      ? await vgWrite(sourceUrl(x.id), {}, `Delete ${x.name}`, "DELETE", { done: `${x.name} deleted` })
      : await vgWrite(`${sourceUrl(x.id)}/${what}`, {}, `${what === "archive" ? "Archive" : "Restore"} ${x.name}`, "POST",
                      { done: what === "archive" ? `${x.name} archived: new tasks cannot pick it` : `${x.name} restored` });
    setBusy(null);
    setArchiving(null);
    if (ok.ok) got.refresh();
  };
  return (
    <Card title={<><Plug size={15} aria-hidden /> Metric sources</>} sub="where tasks read metrics; edit one in place, archive one no new task should use"
          testId="vg-sources" actions={<>
            <ConnectionsButton testId="vg-sources-connections" />
            <Btn icon={Plus} permission="vigil:manage" testId="vg-sources-add" onClick={() => setAdding(true)}>Add a source</Btn>
          </>}>
      <ReadError error={got.error} onRetry={got.refresh} what="Metric sources" />
      {!list.length && !got.loading ? <p className="vg-note">No metric source yet.</p> : null}
      <div className="vg-col" style={{ gap: 6 }}>
        {list.map((x) => {
          const users = x.used_by ?? [];
          return (
            <div key={x.id} className="vg-head" style={{ gap: 8, flexWrap: "wrap" }} data-testid={`vg-source-${x.id}`} data-archived={x.archived || undefined}>
              <b>{x.name}</b>
              <Pill tone="mut">{SOURCE_KINDS.find((k) => k.kind === x.kind)?.label ?? x.kind}</Pill>
              {x.archived ? <Pill tone="warn" testId={`vg-source-archived-${x.id}`}>Archived</Pill> : null}
              <span className="vg-s vg-mono">{summary(x)}</span>
              <span className="vg-s" data-testid={`vg-source-users-${x.id}`}>
                {users.length ? `read by ${users.length} task${users.length === 1 ? "" : "s"}: ${users.slice(0, 3).map((u) => u.name).join(", ")}${users.length > 3 ? "…" : ""}` : "no task reads it"}</span>
              <span className="vg-spacer" />
              <Btn icon={PencilSimple} permission="vigil:manage" testId={`vg-source-edit-${x.id}`} onClick={() => setEditing(x)}>Edit</Btn>
              {x.archived ? (
                <Btn icon={ArrowCounterClockwise} permission="vigil:manage" busy={busy === `restore:${x.id}`} testId={`vg-source-restore-${x.id}`}
                     onClick={() => act(x, "restore")}>Restore</Btn>
              ) : (
                <Btn icon={Archive} permission="vigil:manage" testId={`vg-source-archive-${x.id}`} onClick={() => setArchiving(x)}>Archive</Btn>
              )}
              <Btn icon={Trash} permission="vigil:manage" busy={busy === `delete:${x.id}`} disabled={users.length > 0} testId={`vg-source-delete-${x.id}`}
                   title={users.length ? "Live tasks read it: archive it instead, or move them to another source first" : "Delete it for good"}
                   onClick={() => act(x, "delete")}>Delete</Btn>
            </div>
          );
        })}
      </div>
      {editing ? (
        <Sheet title={`Edit ${editing.name}`} testId="vg-source-edit-sheet" onClose={() => setEditing(null)} wide>
          <AddSource editing={editing} onDone={() => { setEditing(null); got.refresh(); }} />
        </Sheet>
      ) : null}
      {adding ? (
        <Sheet title="Add a metric source" testId="vg-source-add-sheet" onClose={() => setAdding(false)} wide>
          <AddSource onDone={() => { setAdding(false); got.refresh(); }} />
        </Sheet>
      ) : null}
      {archiving ? (
        <ConfirmSheet title={`Archive ${archiving.name}?`} testId="vg-source-archive-confirm" confirm="Archive" busy={busy === `archive:${archiving.id}`}
                      onConfirm={() => act(archiving, "archive")} onClose={() => setArchiving(null)}>
          No new task can pick it. {(archiving.used_by ?? []).length
            ? `The ${(archiving.used_by ?? []).length} task${(archiving.used_by ?? []).length === 1 ? " that reads it keeps" : "s that read it keep"} it and say${(archiving.used_by ?? []).length === 1 ? "s" : ""} so.`
            : "No task reads it."} You can restore it any time.
        </ConfirmSheet>
      ) : null}
    </Card>
  );
}
