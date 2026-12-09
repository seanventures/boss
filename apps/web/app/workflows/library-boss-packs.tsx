"use client";

/**
 * BOSS WORKFLOWS IN THE LIBRARY (sample setup wireframes A–F, BOSSAPP-1589/1590).
 *
 *     "all those banking use case we added, I dont see anything available in the workflow
 *      library"
 *
 * Every pack BOSS ships, in the Library's main view, from GET …/marketplace (engine
 * workflow_marketplace.list_packs). A project with no workflows of its own gets the full grid
 * ("Start with a BOSS workflow", A); one that has its own gets one "From BOSS" strip (B), and
 * See all opens the grid in place. Each card says its state: Ready (Add), Needs a sample (one
 * action loads the sample and adds the pack), Added (Start, Try example), Waiting (what is still
 * missing). Add always opens the confirm (C/D): what it adds, from the real install preview
 * (POST …/marketplace/install {dry_run}), and one button. A toast says what landed, with Undo
 * (E). Errors keep the dialog open with Retry; a name clash is Keep both or Replace mine; without
 * workflow:install the cards show and Add is locked (F).
 *
 * The org's "BOSS samples" switch (Setup › Features) off: none of this shows.
 */
// React by name: the suite renders with renderToStaticMarkup (classic runtime).
import { loadedCount } from "../../lib/loaded-count";
import React, { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import {
  ArrowArcLeft, ArrowClockwise, ArrowUpRight, BookOpen, CaretDown, CaretRight, Check, CheckCircle, Database, Detective,
  DotsThree, DownloadSimple, EyeSlash, FolderSimple, Rocket, FileText, Flask, Heartbeat, Hourglass, Info, Lightning, ListChecks,
  LockSimple, Package, Play, Plug, PlugsConnected, Robot, Scales, ShieldCheck, Trash, TreeStructure, UsersThree,
  Warning, X,
} from "@phosphor-icons/react";

import { AreaLink } from "../area-link";
import { KG_FOCUS } from "../../lib/arrival-focus";
import { useKeptFlag, useKeptState } from "../../lib/kept-view-state";
import { Popover } from "./editor/inspector/popover";
import { notifyChanged, onChanged } from "../changed";
import { useCan } from "../../components/identity/identity-provider";
import { GatedButton } from "../../components/gated";
import { couldNot, reasonOf } from "../../lib/action-result";
import {
  PackAddError, addPack, fetchLibraryShelf, previewPack, undoPackAdd, uninstallPack,
} from "../../lib/workflow-api";
import type { MarketPack, PackAdded, PackPreview } from "../../lib/workflow-editor-types";

const ICONS: Record<string, typeof Package> = {
  "plugs-connected": PlugsConnected, heartbeat: Heartbeat, database: Database, detective: Detective,
  scales: Scales, "file-text": FileText, "list-checks": ListChecks, "users-three": UsersThree,
};

const count = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** Ready first, then locked, then waiting/added: what can be added now leads. */
const STATE_ORDER: Record<string, number> = { ready: 0, needs: 1, waiting: 2, update: 3, added: 4 };

/** Best fit for this project first, then ready, then locked (wireframes B3). */
export function orderPacks(packs: MarketPack[]): MarketPack[] {
  return [...packs].sort((a, b) => (b.fit_score ?? 0) - (a.fit_score ?? 0)
    || (STATE_ORDER[a.state ?? "ready"] ?? 0) - (STATE_ORDER[b.state ?? "ready"] ?? 0));
}

/**
 * A CARD STAYS WHERE IT WAS DRAWN (re-walk 3 Q-11). Adding a pack re-sorts it (added sorts last),
 * so the card the person just pressed Add on jumped from slot 2 to the end and another card slid
 * under the pointer. Packs already on screen keep their places for as long as the list is open;
 * a pack that is new to it goes after them, in `orderPacks` order. A fresh visit sorts afresh.
 */
/** Each project's pack order as last drawn in this document (BossPacks, Q-11). */
export const DRAWN_PLACES = new Map<string, string[]>();

export function keepPlaces(drawn: readonly string[], next: readonly MarketPack[]): MarketPack[] {
  const at = new Map(drawn.map((id, i) => [id, i]));
  const known = next.filter((p) => at.has(p.id)).sort((a, b) => at.get(a.id)! - at.get(b.id)!);
  return [...known, ...next.filter((p) => !at.has(p.id))];
}

/** "1 workflow · 9 steps · 20 rules" — what the card's meta line says. */
export function packFacts(p: MarketPack): string[] {
  const steps = p.workflows.reduce((n, w) => n + (w.step_count ?? w.steps.length), 0);
  return [
    count(p.workflows.length, "workflow"),
    p.workflows.length === 1 && steps ? count(steps, "step") : "",
    p.rules?.count ? count(p.rules.count, "rule") : "",
    p.agents.length ? count(p.agents.length, "agent") : "",
  ].filter(Boolean);
}

/** The connectors a pack still waits for (its unmet needs). */
export function missingConnectors(p: { needs: MarketPack["needs"] }): string[] {
  return p.needs.filter((n) => !n.ok && n.key.startsWith("mcp:")).map((n) => n.key.slice(4));
}

/** What the SERVER says this pack still needs here and is a lock (not an optional note). */
export function unmetNeeds(p: { needs: MarketPack["needs"] }): MarketPack["needs"] {
  return p.needs.filter((n) => !n.ok && !n.optional);
}

/** The Knowledge Graph documents the server says this pack runs on and the project lacks. */
function unmetKnowledge(p: { needs: MarketPack["needs"] }): MarketPack["needs"] {
  return unmetNeeds(p).filter((n) => n.key.startsWith("knowledge:"));
}

/**
 * The card's state, as the server says it (`state`, which says "needs" for a missing document
 * since UI walk L-2). One guard stays on the client, and only for the document needs: a server
 * that still lists such a pack as ready while its own `needs` say the document is missing is
 * shown locked, never as a plain Add. A connector need never turns a card locked here: without a
 * sample its card would offer "Load sample & add" with nothing to load (review of #488).
 */
export function cardState(p: MarketPack): string {
  const state = p.state ?? (p.installed ? "added" : "ready");
  return state === "ready" && unmetKnowledge(p).length ? "needs" : state;
}

/** The Knowledge Graph step a locked pack's need asks for, when that is its fix. */
export function knowledgeFix(p: { needs: MarketPack["needs"] }) {
  for (const n of unmetKnowledge(p)) {
    if (n.fix && n.fix.kind === "knowledge") return { ...n.fix, detail: n.detail ?? n.label };
  }
  return null;
}

/** The locked card's one line: "Needs the AML sample", "Needs kyc", "Needs a rulebook in
 *  Knowledge Graph". Connectors by name, as the server keys them; documents in words. */
export function lockLine(p: MarketPack): string {
  const samples = p.samples ?? [];
  if (samples.length === 1) return `Needs the ${samples[0].label}`;
  if (samples.length > 1) return `Needs ${samples.length} samples: ${samples.map((s) => s.label).join(", ")}`;
  const missing = [
    ...missingConnectors(p),
    ...unmetKnowledge(p).map((n) => n.label.replace(/^(A|An) /, (a) => a.toLowerCase())),
  ];
  return missing.length ? `Needs ${missing.join(", ")}` : "Needs setup";
}

/**
 * A FLOATING LAYER LIVES ON document.body. The Library renders inside an area section, and any
 * ancestor with a transform, filter or containment is the containing block of position:fixed:
 * the Add confirm centred itself on the 3,340px panel and its Undo toast scrolled away with it
 * (UI walk L-1). Portalled, the dialog and toast are always the viewport's.
 */
function OnBody({ children }: { children: ReactNode }) {
  if (typeof document === "undefined") return <>{children}</>;
  return createPortal(children, document.body);
}

/** The toast after an Add: "Added X · 1 workflow · 3 agents · AML sample loaded". */
export function addedLine(done: PackAdded, preview: PackPreview | null): string {
  const agentsNew = preview?.adds.agents.filter((a) => a.new).length ?? 0;
  const skillsNew = preview?.adds.skills.filter((s) => s.new).length ?? 0;
  return [`Added ${done.name || preview?.name || done.pack_id}`, count(done.keys.length, "workflow"),
          agentsNew ? count(agentsNew, "agent") : "", skillsNew ? count(skillsNew, "skill") : "",
          ...done.samples.map((s) => `${s} loaded`),
          done.created.replaced?.length ? "yours retired (Undo puts it back)" : "",
          done.owner_needs?.length ? `${count(done.owner_needs.length, "skill")} wait for an Owner`
            : done.state === "waiting" ? "waiting for connectors" : ""].filter(Boolean).join(" · ");
}

/** What Undo takes back, and what stays (it never pretends to undo more). */
export function undoTip(done: PackAdded): string {
  return ["Removes the workflows this added", done.created.ontology_packs.length ? "and its knowledge kinds" : "",
          done.created.replaced?.length ? "and puts yours back" : "",
          "· agents, skills turned on, steps and sample data stay"].filter(Boolean).join(" ");
}

const HIDE_KEY = (projectId: string) => `boss:library:hide-boss-packs:${projectId}`;
function readHidden(projectId: string): boolean {
  try { return window.localStorage.getItem(HIDE_KEY(projectId)) === "1"; } catch { return false; }
}
function writeHidden(projectId: string, hidden: boolean) {
  try {
    if (hidden) window.localStorage.setItem(HIDE_KEY(projectId), "1");
    else window.localStorage.removeItem(HIDE_KEY(projectId));
  } catch { /* private window: the strip just shows */ }
}

export type BossPacksProps = {
  projectId: string;
  /** The project has workflows of its own: one strip (B), not the page (A). */
  hasOwn: boolean;
  examples: Record<string, { title?: string; directive?: string } | null | undefined>;
  onStart: (key: string, example?: { title?: string; directive?: string } | null) => void;
  onOpen: (key: string) => void;
  /** The Library re-reads its workflows (an Add or Undo changed them). */
  onLibraryChanged: () => void;
  /** Flow 2 (sample projects): set up the sample project this pack has (its `sample_project`
   *  key). Absent: no button. */
  onSetupSample?: (sampleKey: string) => void;
  /** The org's BOSS samples switch, once read (the Library opens Standards when it is off). */
  onEnabled?: (enabled: boolean) => void;
};

export function BossPacks(props: BossPacksProps) {
  const { projectId, hasOwn, onLibraryChanged } = props;
  const [packs, setPacks] = useState<MarketPack[] | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [failed, setFailed] = useState("");
  // KEPT ACROSS THE START FORM (lib/kept-view-state): Start opens the form in place of the
  // Library; closing it brings See all back open, on the same filter (UI re-walk 2 M-8).
  const [tag, setTag] = useKeptState(`library.packs.tag.${projectId}`, null);
  const [expanded, setExpanded] = useKeptFlag(`library.packs.all.${projectId}`);
  const [hidden, setHidden] = useState(false);
  const [menu, setMenu] = useState(false);
  const stripMenuRef = useRef<HTMLButtonElement | null>(null);
  const [adding, setAdding] = useState<MarketPack | null>(null);
  const [toast, setToast] = useState<{ done: PackAdded; text: string } | null>(null);
  const [toastError, setToastError] = useState("");
  const installGate = useCan("workflow:install");
  const lockedReason = installGate.allowed ? null
    : (installGate.reason || "Needs workflow:install · owners and admins can add");

  const enabledRef = useRef(props.onEnabled);
  enabledRef.current = props.onEnabled;
  const load = useCallback(async () => {
    try {
      const shelf = await fetchLibraryShelf(projectId);
      setPacks(shelf.items.filter((p) => p.source === "boss"));
      setEnabled(shelf.bossSamples);
      enabledRef.current?.(shelf.bossSamples);
      setFailed("");
    } catch (e) {
      setFailed(couldNot("load BOSS workflows", reasonOf(e)));
    }
  }, [projectId]);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => onChanged(() => { void load(); }, "marketplace"), [load]);
  useEffect(() => { setHidden(readHidden(projectId)); }, [projectId]);
  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 10_000);
    return () => window.clearTimeout(t);
  }, [toast]);

  // THE PLACES OUTLIVE THIS MOUNT (UI re-walk 4, Q-11): the card kept its slot on Add, then
  // moved to the last slot when the pack list re-mounted (the start form closed), because the
  // places lived in this instance. They live per project for the document now (DRAWN_PLACES).
  const ordered = useMemo(() => {
    if (!packs) return [];
    const next = keepPlaces(DRAWN_PLACES.get(projectId) ?? [], orderPacks(packs));
    DRAWN_PLACES.set(projectId, next.map((p) => p.id));
    return next;
  }, [packs, projectId]);
  const tags = useMemo(() => {
    const counts = new Map<string, number>();
    for (const p of ordered) for (const t of p.tags ?? []) counts.set(t, (counts.get(t) ?? 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6);
  }, [ordered]);

  if (!enabled) return null;
  const grid = !hasOwn || expanded;
  const shown = grid
    ? ordered.filter((p) => !tag || (p.tags ?? []).includes(tag))
    : ordered.filter((p) => p.state !== "added");
  const toAdd = ordered.filter((p) => p.state !== "added").length;

  const changed = async () => {
    notifyChanged("marketplace");
    await load();
    onLibraryChanged();
  };

  const undo = async () => {
    if (!toast) return;
    try {
      await undoPackAdd(projectId, toast.done.pack_id, toast.done.add_id);
      setToast(null);
      setToastError("");
      await changed();
    } catch (e) {
      setToastError(couldNot("undo it", reasonOf(e)));
    }
  };

  const toastNode = toast || toastError ? (
    <OnBody>
    <div className="wf-boss-toast-host">
    <div className="wf-boss-toast" role="status" data-testid="wf-boss-toast">
      {toastError ? <Warning size={16} aria-hidden /> : <CheckCircle size={16} weight="fill" aria-hidden />}
      <span className="wf-boss-toast-text" data-user-text>{toastError || toast?.text}</span>
      <span className="wf-lib-spacer" />
      {toast && toast.done.state === "added" && toast.done.keys.length === 1 ? (
        <button type="button" className="wf-btn wf-btn-sm" data-testid="wf-boss-toast-start"
                onClick={() => props.onStart(toast.done.keys[0])}>
          <Play size={13} aria-hidden /> Start
        </button>
      ) : null}
      {toast ? (
        <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid="wf-boss-toast-undo"
                title={undoTip(toast.done)} onClick={() => void undo()}>
          <ArrowArcLeft size={13} aria-hidden /> Undo
        </button>
      ) : null}
      <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm wf-btn-icon" aria-label="Close"
              title="Close" onClick={() => { setToast(null); setToastError(""); }}>
        <X size={13} aria-hidden />
      </button>
    </div>
    </div>
    </OnBody>
  ) : null;

  if (hasOwn && hidden && !expanded) {
    return (
      <>
        {toastNode}
        <div className="wf-lib-divider" data-testid="wf-boss-hidden">
          <button type="button" className="wf-link" data-testid="wf-boss-show"
                  title="Show the workflows BOSS ships" onClick={() => { writeHidden(projectId, false); setHidden(false); }}>
            BOSS workflows <CaretRight size={11} weight="bold" aria-hidden />
          </button>
        </div>
      </>
    );
  }

  const cards = shown.map((p) => (
    <PackCard key={p.id} pack={p} projectId={projectId} mini={!grid} lockedReason={lockedReason}
              examples={props.examples} onStart={props.onStart} onOpen={props.onOpen}
              onAdd={() => setAdding(p)} onSetupSample={props.onSetupSample}
              onRemoved={changed} />
  ));

  return (
    <section className="wf-boss" data-testid="wf-boss-packs" data-mode={grid ? "grid" : "strip"}
             aria-label="BOSS workflows">
      {toastNode}
      {grid ? (
        <div className="wf-boss-hero">
          <Package size={20} aria-hidden />
          <h3 className="wf-boss-title">Start with a BOSS workflow</h3>
          {packs ? <span className="wf-tag" data-testid="wf-boss-count">{count(ordered.length, "pack")}</span> : null}
          {lockedReason ? (
            <span className="wf-tag" title={lockedReason} data-testid="wf-boss-viewonly">
              <LockSimple size={12} aria-hidden /> View only
            </span>
          ) : null}
          <span className="wf-lib-spacer" />
          {hasOwn ? (
            <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid="wf-boss-less"
                    title="Back to one strip of what is left to add" onClick={() => setExpanded(false)}>
              <CaretDown size={12} weight="bold" aria-hidden /> Fewer
            </button>
          ) : null}
          {tags.length ? (
            <div className="wf-shelf-tags wf-boss-tags" role="group" aria-label="Filter BOSS workflows">
              {[null, ...tags.map(([t]) => t)].map((t) => (
                <button key={t ?? "all"} type="button" className="wf-shelf-tag" aria-pressed={tag === t}
                        data-testid={`wf-boss-tag-${t ?? "all"}`} onClick={() => setTag(t)}>
                  {t ?? "All"} {t ? tags.find(([x]) => x === t)?.[1] : ordered.length}
                </button>
              ))}
            </div>
          ) : null}
        </div>
      ) : (
        <div className="wf-lib-divider wf-boss-stripbar" data-testid="wf-boss-strip-head">
          <span>From BOSS{loadedCount(toAdd, packs !== null) === null ? "" : ` · ${toAdd} to add`}</span>
          <button type="button" className="wf-link" data-testid="wf-boss-see-all"
                  title="Every workflow BOSS ships" onClick={() => setExpanded(true)}>
            See all <CaretRight size={11} weight="bold" aria-hidden />
          </button>
          <span className="wf-boss-menu">
            <button ref={stripMenuRef} type="button" className="wf-btn wf-btn-ghost wf-btn-sm wf-btn-icon" aria-label="More"
                    aria-haspopup="menu" aria-expanded={menu} title="More" data-testid="wf-boss-strip-menu"
                    onClick={() => setMenu(!menu)}>
              <DotsThree size={14} weight="bold" aria-hidden />
            </button>
            <Popover anchor={stripMenuRef} open={menu} onClose={() => setMenu(false)} label="BOSS workflows"
                     role="menu" width={220} testId="wf-boss-strip-pop">
              <div className="wf-boss-menu-list">
                <button type="button" role="menuitem" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid="wf-boss-hide"
                        title="Hide the strip in this project; a BOSS workflows link stays"
                        onClick={() => { writeHidden(projectId, true); setHidden(true); setMenu(false); }}>
                  <EyeSlash size={13} aria-hidden /> Hide for this project
                </button>
              </div>
            </Popover>
          </span>
        </div>
      )}

      {failed ? (
        <p className="wf-lib-error" role="alert" data-testid="wf-boss-error">
          <Warning size={14} aria-hidden /> <span data-user-text>{failed}</span>
          <button type="button" className="wf-link" onClick={() => void load()}>
            <ArrowClockwise size={12} aria-hidden /> Retry
          </button>
        </p>
      ) : packs === null ? (
        <p className="wf-lib-muted" data-testid="wf-boss-loading">Loading…</p>
      ) : (
        <div className={grid ? "wf-boss-grid" : "wf-boss-strip"} data-testid={grid ? "wf-boss-grid" : "wf-boss-strip"}>
          {cards}
        </div>
      )}

      {adding ? (
        <AddPackDialog key={adding.id} pack={adding} projectId={projectId}
                       onSetupSample={props.onSetupSample}
                       onClose={() => setAdding(null)}
                       onAdded={async (done, preview) => {
                         setAdding(null);
                         setToastError("");
                         setToast({ done, text: addedLine(done, preview) });
                         await changed();
                       }} />
      ) : null}
    </section>
  );
}

/* ── One pack card ─────────────────────────────────────────────────────────────── */

function PackCard({ pack: p, projectId, mini, lockedReason, examples, onStart, onOpen, onAdd, onSetupSample, onRemoved }: {
  pack: MarketPack; projectId: string; mini: boolean; lockedReason: string | null;
  examples: BossPacksProps["examples"];
  onStart: BossPacksProps["onStart"]; onOpen: (key: string) => void;
  onAdd: () => void; onSetupSample?: (sampleKey: string) => void; onRemoved: () => Promise<void>;
}) {
  const state = cardState(p);
  const Icon = state === "needs" ? LockSimple : (ICONS[p.icon ?? ""] ?? Package);
  const first = p.workflows[0]?.key ?? "";
  // A template (API partner onboarding) starts with its standard's example brief.
  const briefKey = p.workflows[0]?.brief_key ?? "";
  const example = first ? (examples[first] ?? (briefKey ? examples[briefKey] : null)) : null;
  // Locked on a document the Knowledge Graph lacks: the one action goes there (no sample to add).
  const kgFix = state === "needs" && !(p.samples ?? []).length ? knowledgeFix(p) : null;
  const [menu, setMenu] = useState(false);
  const menuRef = useRef<HTMLButtonElement | null>(null);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState("");
  const missing = missingConnectors(p);
  const ownerWaiting = p.waiting.some((w) => w.includes("Needs an Owner"));
  // FINISHING TURNS SKILLS ON AND GIVES THEM TO AGENTS: an Owner's act.
  const skillGate = useCan("skill:manage");
  const assignGate = useCan("agent_ability:assign");
  const finishBlocked = lockedReason ?? (skillGate.allowed && assignGate.allowed ? null
    : "Needs skill:manage and agent_ability:assign · an Owner or Admin can finish this");
  const canRemove = (state === "added" || state === "waiting" || state === "update") && p.kind !== "standards";

  const remove = async () => {
    setBusy(true);
    setSaid("");
    try {
      await uninstallPack(projectId, p.id);
      setAsking(false);
      await onRemoved();
    } catch (e) {
      setSaid(couldNot("remove it", reasonOf(e)));
    } finally {
      setBusy(false);
    }
  };

  return (
    <article className="wf-boss-card" data-state={state} data-mini={mini || undefined}
             data-testid={`wf-boss-card-${p.id}`} aria-label={p.name}>
      <div className="wf-boss-card-top">
        <span className="wf-boss-icon" aria-hidden><Icon size={16} /></span>
        <span className="wf-boss-name" data-user-text title={p.name}>{p.name}</span>
        <span className="wf-lib-spacer" />
        {state === "added" || state === "update" ? (
          <span className="wf-tag" data-kind="yours" data-testid={`wf-boss-added-${p.id}`}>
            <Check size={12} weight="bold" aria-hidden /> Added
          </span>
        ) : state === "waiting" ? (
          <span className="wf-tag" data-kind="modified" data-testid={`wf-boss-waiting-${p.id}`}
                title={missing.length ? `Added. Runs once ${missing.join(", ")} exist` : (p.waiting[0] ?? "Added; waiting")}>
            <Hourglass size={12} aria-hidden /> Waiting
          </span>
        ) : (
          <span className="wf-tag" data-kind="standard" title={`From BOSS · v${p.version}`}>BOSS</span>
        )}
      </div>
      <p className="wf-boss-line" data-user-text title={p.summary}>{p.summary}</p>
      {mini ? null : (
        <div className="wf-card-meta" data-testid={`wf-boss-facts-${p.id}`}>
          {packFacts(p).map((f) => <span key={f}>{f}</span>)}
        </div>
      )}
      {state === "needs" && !mini ? (
        <div className="wf-boss-need" data-testid={`wf-boss-need-${p.id}`}
             title={p.needs.filter((n) => !n.ok).map((n) => n.detail || n.label).join(" · ")}>
          <LockSimple size={12} aria-hidden /> <span>{lockLine(p)}</span>
        </div>
      ) : null}
      {state === "waiting" && missing.length ? (
        <div className="wf-boss-need" data-testid={`wf-boss-togo-${p.id}`}>
          <Plug size={12} aria-hidden />
          <span>{count(missing.length, "connector")} to go · {missing.map((m, i) => (
            <React.Fragment key={m}>{i ? ", " : ""}
              <AreaLink area="skills" className="wf-link" title={`Add the ${m} connector in Skills and MCP`}>{m}</AreaLink>
            </React.Fragment>
          ))}</span>
        </div>
      ) : null}
      <div className="wf-boss-acts">
        {state === "ready" || state === "needs" ? (
          lockedReason ? (
            <button type="button" className="wf-btn wf-btn-sm" disabled aria-disabled="true"
                    title={lockedReason} data-testid={`wf-boss-add-${p.id}`}>
              <LockSimple size={13} aria-hidden /> Add
            </button>
          ) : state === "ready" ? (
            <button type="button" className="wf-btn wf-btn-primary wf-btn-sm" data-testid={`wf-boss-add-${p.id}`}
                    title="See what it adds, then add" onClick={onAdd}>
              <DownloadSimple size={13} aria-hidden /> Add
            </button>
          ) : kgFix ? (
            <AreaLink area="knowledge" params={{ kg_tab: kgFix.tab ?? "documents", ...(kgFix.focus ? { [KG_FOCUS]: kgFix.focus } : {}) }}
                      className="wf-btn wf-btn-sm" testId={`wf-boss-kg-${p.id}`}
                      title={`${kgFix.detail} Add comes back here once it is in.`}>
              <BookOpen size={13} aria-hidden /> {kgFix.label ?? "Open Knowledge Graph"}
            </AreaLink>
          ) : (
            <button type="button" className="wf-btn wf-btn-sm" data-testid={`wf-boss-add-${p.id}`}
                    title="Loads the sample, then adds the pack" onClick={onAdd}>
              <DownloadSimple size={13} aria-hidden /> {mini ? "Get sample & add" : `Load ${p.samples?.[0]?.label ?? "sample"} & add`}
            </button>
          )
        ) : state === "waiting" && ownerWaiting ? (
          <button type="button" className="wf-btn wf-btn-sm" data-testid={`wf-boss-finish-${p.id}`}
                  disabled={Boolean(finishBlocked)}
                  title={finishBlocked ?? `${p.waiting.find((w) => w.includes("Owner"))} · finishing turns them on`}
                  onClick={onAdd}>
            <LockSimple size={13} aria-hidden /> Finish adding
          </button>
        ) : state === "waiting" ? (
          p.kind === "standards" ? null : (
            <button type="button" className="wf-btn wf-btn-sm" data-testid={`wf-boss-open-${p.id}`}
                    disabled={!first} onClick={() => onOpen(first)}>
              <ArrowUpRight size={13} aria-hidden /> Open
            </button>
          )
        ) : (
          <>
            {p.workflows.length === 1 ? (
              <button type="button" className="wf-btn wf-btn-primary wf-btn-sm" data-testid={`wf-boss-start-${p.id}`}
                      onClick={() => onStart(first)}>
                <Play size={13} aria-hidden /> Start
              </button>
            ) : (
              <button type="button" className="wf-btn wf-btn-sm" data-testid={`wf-boss-open-${p.id}`}
                      title="Its workflows are in Yours" onClick={() => onOpen(first)}>
                <ArrowUpRight size={13} aria-hidden /> Open
              </button>
            )}
            {example && p.workflows.length === 1 ? (
              <button type="button" className="wf-btn wf-btn-sm" data-testid={`wf-boss-example-${p.id}`}
                      title="Starts it with its own example brief" onClick={() => onStart(first, example)}>
                <Flask size={13} aria-hidden /> Try example
              </button>
            ) : null}
          </>
        )}
        {onSetupSample && p.sample_project && state !== "added" && !mini ? (
          <GatedButton permission="project:create" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid={`wf-boss-sample-${p.id}`}
                       title="A new project with this pack, its sample data and targets"
                       onClick={() => onSetupSample(p.sample_project!)}>
            <Rocket size={13} aria-hidden /> Set up the sample project
          </GatedButton>
        ) : null}
        {canRemove ? (
          <span className="wf-boss-menu">
            <button ref={menuRef} type="button" className="wf-btn wf-btn-ghost wf-btn-sm wf-btn-icon" aria-label={`More for ${p.name}`}
                    title="More" aria-haspopup="menu" aria-expanded={menu} data-testid={`wf-boss-menu-${p.id}`}
                    onClick={() => setMenu(!menu)}>
              <DotsThree size={14} weight="bold" aria-hidden />
            </button>
            <Popover anchor={menuRef} open={menu} onClose={() => setMenu(false)} label={`More for ${p.name}`}
                     role="menu" width={220} testId={`wf-boss-pop-${p.id}`}>
              <div className="wf-boss-menu-list">
                {first ? (
                  <button type="button" role="menuitem" className="wf-btn wf-btn-ghost wf-btn-sm"
                          onClick={() => { setMenu(false); onOpen(first); }}>
                    <ArrowUpRight size={13} aria-hidden /> Open
                  </button>
                ) : null}
                <button type="button" role="menuitem" className="wf-btn wf-btn-ghost wf-btn-sm"
                        data-testid={`wf-boss-remove-${p.id}`} disabled={Boolean(lockedReason)}
                        title={lockedReason ?? "Its workflows leave this project; ones that ran are retired"}
                        onClick={() => { setMenu(false); setAsking(true); }}>
                  <Trash size={13} aria-hidden /> Remove from project
                </button>
              </div>
            </Popover>
          </span>
        ) : null}
      </div>
      {asking ? (
        <div className="wf-pack-ask" role="alertdialog" aria-label="Remove?">
          Remove {p.name}?
          <button type="button" className="wf-btn wf-btn-danger wf-btn-sm" autoFocus disabled={busy}
                  data-testid={`wf-boss-remove-go-${p.id}`} onClick={() => void remove()}>
            <Trash size={13} aria-hidden /> {busy ? "Removing…" : "Remove"}
          </button>
          <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" title="Keep it in this project"
                  onClick={() => setAsking(false)}><X size={13} aria-hidden /> Cancel</button>
        </div>
      ) : null}
      {said ? <p className="wf-pack-said" role="alert" data-tone="error">{said}</p> : null}
    </article>
  );
}

/* ── The confirm (wireframes C/D) ──────────────────────────────────────────────── */

type Choice = "sample" | "connectors";

function AddPackDialog({ pack, projectId, onClose, onAdded, onSetupSample }: {
  pack: MarketPack; projectId: string; onClose: () => void;
  onAdded: (done: PackAdded, preview: PackPreview | null) => Promise<void>;
  onSetupSample?: (sampleKey: string) => void;
}) {
  const [preview, setPreview] = useState<PackPreview | null>(null);
  const [loadError, setLoadError] = useState("");
  // LOADING A SAMPLE WRITES THE KNOWLEDGE GRAPH (knowledge:manage); REPLACE MINE RETIRES A
  // TEAM'S WORKFLOW (workflow:delete). Without them the choice is locked, and says who can.
  const sampleGate = useCan("knowledge:manage");
  const deleteGate = useCan("workflow:delete");
  const [choice, setChoice] = useState<Choice>(sampleGate.allowed ? "sample" : "connectors");
  const [clash, setClash] = useState<"keep_both" | "replace">("keep_both");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ text: string; samplesLoaded: string[] } | null>(null);
  const loaded = useRef<string[]>([]);

  const read = useCallback(async () => {
    setLoadError("");
    try {
      setPreview(await previewPack(projectId, pack.id));
    } catch (e) {
      setLoadError(couldNot("read what it adds", reasonOf(e)));
    }
  }, [projectId, pack.id]);
  useEffect(() => { void read(); }, [read]);
  useEffect(() => {
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape" && !busy) onClose(); };
    document.addEventListener("keydown", esc);
    return () => document.removeEventListener("keydown", esc);
  }, [busy, onClose]);

  const samples = preview?.samples ?? pack.samples ?? [];
  const locked = (preview?.state ?? pack.state) === "needs" && samples.length > 0;
  const withSamples = locked && choice === "sample"
    ? samples.map((s) => s.key).filter((k) => !loaded.current.includes(k)) : [];
  const clashes = preview?.clash ?? [];

  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      const done = await addPack(projectId, pack.id, {
        withSamples, ...(clashes.length ? { onClash: clash } : {}),
      });
      done.samples = [...loaded.current.map((k) => samples.find((s) => s.key === k)?.label ?? k), ...done.samples];
      await onAdded(done, preview);
    } catch (e) {
      const failed = e instanceof PackAddError ? e : null;
      if (failed?.samplesLoaded.length) loaded.current = [...loaded.current, ...failed.samplesLoaded];
      setError({ text: reasonOf(e) || String((e as Error)?.message ?? e),
                 samplesLoaded: loaded.current });
    } finally {
      setBusy(false);
    }
  };

  const label = busy ? "Adding…"
    : error ? (error.samplesLoaded.length && !withSamples.length ? "Retry install" : "Retry")
      : locked && choice === "sample" ? (withSamples.length > 1 ? `Load ${withSamples.length} samples and add` : "Load sample and add")
        : locked ? "Add as Waiting" : "Add to project";

  return (
    <OnBody>
    <div className="wf-modal-backdrop" role="presentation"
         onMouseDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <div className="wf-modal wf-boss-dialog" role="dialog" aria-modal="true" aria-labelledby="wf-boss-dialog-title"
           data-testid="wf-boss-dialog">
        <div className="wf-modal-head">
          <h2 id="wf-boss-dialog-title"><Package size={18} aria-hidden /> {pack.name}</h2>
          <span className="wf-tag" data-kind="standard">BOSS v{pack.version}</span>
          {locked ? <span className="wf-tag" data-kind="modified">Needs a sample</span> : null}
          <span className="wf-lib-spacer" />
          <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm wf-btn-icon" aria-label="Close"
                  title="Close (Esc)" disabled={busy} onClick={onClose}>
            <X size={14} aria-hidden />
          </button>
        </div>

        {loadError ? (
          <p className="wf-lib-error" role="alert" data-testid="wf-boss-preview-error">
            <Warning size={14} aria-hidden /> <span data-user-text>{loadError}</span>
            <button type="button" className="wf-link" title="Read what it adds again" onClick={() => void read()}>
              <ArrowClockwise size={12} aria-hidden /> Retry
            </button>
          </p>
        ) : !preview ? (
          <p className="wf-lib-muted" data-testid="wf-boss-preview-loading">Reading what it adds…</p>
        ) : (
          <div className="wf-boss-body">
            <div className="wf-boss-col">
              <span className="wf-boss-lbl">Adds</span>
              <div className="wf-boss-adds" data-testid="wf-boss-adds">
                {preview.adds.workflows.length <= 3 ? preview.adds.workflows.map((w) => (
                  <AddRow key={w.key} icon={<TreeStructure size={14} />} label="Workflow"
                          tag={w.new ? "NEW" : "HAVE"} title={w.steps.map((s) => s.title).join(" › ")}>
                    <span className="wf-boss-wfname" data-user-text>{w.name}</span>
                    <span className="wf-boss-flow" data-user-text>
                      {w.steps.map((s, i) => (
                        <React.Fragment key={`${s.title}-${i}`}>
                          {i ? <span className="wf-boss-arrow" aria-hidden>›</span> : null}
                          <span className="wf-boss-step" data-person={s.person || undefined}
                                title={s.person ? "A person does or decides this step" : undefined}>{s.title}</span>
                        </React.Fragment>
                      ))}
                    </span>
                  </AddRow>
                )) : (
                  <AddRow icon={<TreeStructure size={14} />} label="Workflows"
                          tag={`NEW ${preview.adds.workflows.filter((w) => w.new).length}`}
                          title={preview.adds.workflows.map((w) => w.name).join(", ")}>
                    <span data-user-text>{preview.adds.workflows.map((w) => w.name).join(" · ")}</span>
                  </AddRow>
                )}
                {preview.adds.agents.length ? (
                  <AddRow icon={<Robot size={14} />} label="Agents"
                          tag={tagOf(preview.adds.agents.filter((a) => a.new).length, preview.adds.agents.length)}
                          title={preview.adds.agents.map((a) => `${a.name}${a.new ? " (new)" : ""}`).join(", ")}>
                    <span data-user-text>{preview.adds.agents.map((a) => a.name).join(" · ")}</span>
                  </AddRow>
                ) : null}
                {preview.adds.skills.length ? (
                  <AddRow icon={<Lightning size={14} />} label="Skills"
                          tag={tagOf(preview.adds.skills.filter((s) => s.new).length, preview.adds.skills.length)}
                          title={preview.adds.skills.map((s) => s.id).join(", ")}>
                    <span className="wf-boss-skills">
                      {preview.adds.skills.slice(0, 6).map((s) => (
                        <span key={s.id} className="wf-boss-skill" data-owner={s.owner || undefined}
                              title={s.owner ? "Needs an Owner to turn on; workflows using it wait" : undefined}>
                          {s.id}{s.owner ? " · needs an Owner" : ""}
                        </span>
                      ))}
                      {preview.adds.skills.length > 6 ? <span className="wf-boss-skill">+{preview.adds.skills.length - 6}</span> : null}
                    </span>
                  </AddRow>
                ) : null}
                {preview.adds.rules ? (
                  <AddRow icon={<ShieldCheck size={14} />} label="Rules" tag="NEW"
                          title={`${preview.adds.rules.name}: ${preview.adds.rules.includes.join(", ")}`}>
                    <span data-user-text>{preview.adds.rules.name} · {preview.adds.rules.count} · {preview.adds.rules.includes.filter((x) => x !== "rules").join(", ")}</span>
                  </AddRow>
                ) : null}
                {preview.needs.map((n) => (
                  <AddRow key={n.key} icon={n.key.startsWith("mcp:") ? <Plug size={14} /> : <Database size={14} />}
                          label={n.optional ? "To run" : "Needs"} warn={!n.ok}
                          tag={n.ok ? (n.note === "added" ? "ADDED" : "READY") : n.optional ? "YOURS" : "NEEDS"}
                          title={n.detail ?? n.label}>
                    <span data-user-text>{n.label}{n.ok ? "" : ` · ${n.note ?? "not set up"}`}</span>
                  </AddRow>
                ))}
              </div>
            </div>

            <div className="wf-boss-col">
              {locked ? (
                <>
                  <span className="wf-boss-lbl">Get what it needs</span>
                  <div className="wf-boss-opts" role="radiogroup" aria-label="Get what it needs">
                    <label className="wf-boss-opt" data-on={choice === "sample" || undefined}
                           title={sampleGate.allowed ? undefined
                             : "Needs knowledge:manage · owners and admins can load a sample"}>
                      <input type="radio" name="wf-boss-choice" checked={choice === "sample"}
                             disabled={!sampleGate.allowed}
                             data-testid="wf-boss-choice-sample" onChange={() => setChoice("sample")} />
                      <span><b>{samples.length > 1 ? `Load ${samples.length} samples` : `Load the ${samples[0]?.label ?? "sample"}`}</b>
                        <em data-user-text>{samples.map((s) => s.detail).join(" ")}</em></span>
                    </label>
                    <label className="wf-boss-opt" data-on={choice === "connectors" || undefined}>
                      <input type="radio" name="wf-boss-choice" checked={choice === "connectors"}
                             data-testid="wf-boss-choice-connectors" onChange={() => setChoice("connectors")} />
                      <span><b>Use my connectors</b><em>Adds it as Waiting until they exist</em></span>
                    </label>
                  </div>
                </>
              ) : null}
              {clashes.length ? (
                <>
                  <span className="wf-boss-lbl">
                    <Warning size={13} aria-hidden /> {clashes.map((c) => `"${c.name}"`).join(", ")} is already here
                  </span>
                  <div className="wf-boss-opts" role="radiogroup" aria-label="Name clash">
                    <label className="wf-boss-opt" data-on={clash === "keep_both" || undefined}>
                      <input type="radio" name="wf-boss-clash" checked={clash === "keep_both"}
                             data-testid="wf-boss-clash-keep" onChange={() => setClash("keep_both")} />
                      <span><b>Keep both</b><em>Adds BOSS's copy as {clashes[0].key}_2</em></span>
                    </label>
                    <label className="wf-boss-opt" data-on={clash === "replace" || undefined}
                           title={!clashes.every((c) => c.replaceable !== false)
                             ? "A standard or BOSS workflow is never replaced: Keep both"
                             : deleteGate.allowed ? undefined
                               : "Needs workflow:delete · owners and admins can replace"}>
                      <input type="radio" name="wf-boss-clash" checked={clash === "replace"}
                             disabled={!deleteGate.allowed || !clashes.every((c) => c.replaceable !== false)}
                             data-testid="wf-boss-clash-replace" onChange={() => setClash("replace")} />
                      <span><b>Replace mine</b><em>Yours is retired and kept; Undo puts it back</em></span>
                    </label>
                  </div>
                </>
              ) : null}
              <span className="wf-boss-lbl">Set for you</span>
              <div className="wf-boss-chips" data-testid="wf-boss-chips">
                <span className="wf-tag" data-kind="yours" data-testid="wf-boss-chip-project"
                      title={`Adds to the project you are in (${preview.project?.name || projectId}). Open the Library in another project to add it there.`}>
                  <FolderSimple size={12} aria-hidden /> Project · <span data-user-text>{preview.project?.name || projectId}</span>
                </span>
                <span className="wf-tag" data-kind="standard" data-testid="wf-boss-chip-updates"
                      title="Takes BOSS's newer versions by itself until you change it; then an update waits for you">
                  <ArrowClockwise size={12} aria-hidden /> Updates · from BOSS
                </span>
                <span className="wf-tag" data-kind="yours" data-testid="wf-boss-chip-agents"
                      title={preview.adds.agents.length
                        ? preview.adds.agents.map((a) => `${a.name}${a.new ? " (new)" : " (here)"}`).join(", ")
                        : "Its steps use the agents this project already has"}>
                  <Robot size={12} aria-hidden /> Agents · {preview.adds.agents.length
                    ? `${preview.adds.agents.filter((a) => a.new).length} new, ${preview.adds.agents.filter((a) => !a.new).length} here`
                    : "yours"}
                </span>
              </div>
              {preview.adds.skills.some((k) => k.owner) ? (
                <p className="wf-boss-note" data-testid="wf-boss-owner-note">
                  <LockSimple size={13} aria-hidden /> Skills marked "needs an Owner" stay off; the workflows using them wait for an Owner.
                </p>
              ) : null}
              <p className="wf-boss-note"><Info size={13} aria-hidden /> Adds to this project. Takes BOSS updates until you change it. Nothing runs until you start it.</p>
            </div>
          </div>
        )}

        {error ? (
          <p className="wf-lib-error" role="alert" data-testid="wf-boss-add-error">
            <Warning size={14} aria-hidden /> <span data-user-text>{error.text}</span>
          </p>
        ) : null}

        <div className="wf-boss-foot">
          {onSetupSample && pack.sample_project ? (
            <GatedButton permission="project:create" className="wf-btn wf-btn-ghost wf-btn-sm" disabled={busy} data-testid="wf-boss-add-sample"
                         title="A new project with this pack, its sample data and targets"
                         onClick={() => { onClose(); onSetupSample(pack.sample_project!); }}>
              <Rocket size={13} aria-hidden /> Set up the sample project instead
            </GatedButton>
          ) : null}
          <span className="wf-lib-spacer" />
          <button type="button" className="wf-btn wf-btn-primary" data-testid="wf-boss-add-go"
                  disabled={busy || !preview} onClick={() => void go()}>
            {error ? <ArrowClockwise size={14} aria-hidden /> : <DownloadSimple size={14} aria-hidden />}
            {label}
          </button>
        </div>
      </div>
    </div>
    </OnBody>
  );
}

function tagOf(fresh: number, all: number): string {
  if (!fresh) return `HAVE ${all}`;
  return fresh === all ? `NEW ${fresh}` : `NEW ${fresh} · HAVE ${all - fresh}`;
}

function AddRow({ icon, label, tag, title, warn, children }: {
  icon: React.ReactNode; label: string; tag: string; title?: string; warn?: boolean; children: React.ReactNode;
}) {
  return (
    <div className="wf-boss-row" data-warn={warn || undefined} title={title}>
      <span className="wf-boss-row-icon" aria-hidden>{icon}</span>
      <span className="wf-boss-row-k">{label}</span>
      <span className="wf-boss-row-v">{children}</span>
      <span className="wf-tag" data-kind={warn ? "modified" : tag.startsWith("NEW") ? "standard" : "yours"}>{tag}</span>
    </div>
  );
}
