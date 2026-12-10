"use client";

/**
 * THE REPO TAB (BOSSAPP-1577, T14; wireframes W3a-W3d, decisions G1-G5): the project's repository
 * the way GitHub or Bitbucket shows it, inside the project.
 *
 *   bar      repository (multi-repo only) · branch/tag picker · Code Commits Branches Compare
 *            Pull requests · Go to file (T)
 *   Code     file tree + the file (or the folder's README), the latest commit, Code/Blame,
 *            History, Change
 *   Blame    lines grouped by commit, an age edge, each commit opens its diff
 *   Commits  by day, filtered to a file (a removable chip), paged; sha → its diff, </> → the code
 *   Compare  base ↔ compare (or one commit: base = its parent), files + unified/split diff;
 *            Review PR #n when an open PR covers it (the change page; review is never rebuilt)
 *   Branches · Pull requests   lists that open Code, Compare and the change page
 *
 * Every view is a link (repo-state.ts). One click from the tab: files; two: a commit (latest
 * commit's sha), blame (the README's Blame, or a file's), a diff between two refs (Compare opens
 * on the default branch against the newest other branch).
 *
 * Reuses the change page's tree (file-tree.tsx), dock (review-dock.tsx) and diff
 * (review-panes.tsx DiffBrowser); nothing of review is copied here.
 */
import { loadedCountWords } from "../../../lib/loaded-count";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowClockwise, ArrowsLeftRight, CaretDown, ClockCounterClockwise, Code, Copy, FileCode, FolderOpen, GearSix, GitBranch, Key, GitCommit, Hammer, Info, TestTube,
  GitPullRequest, MagnifyingGlass, PencilSimple, Tag, User, UserList, X, CheckCircle, XCircle, CircleNotch, MinusCircle,
  AppWindow, GitMerge,
} from "@phosphor-icons/react";
import { AnchoredPop } from "../../../components/anchored-pop";
import { GatedButton } from "../../../components/gated";
import type {
  RepoBlameResponse, RepoCommit, RepoCommitsResponse, RepoCompareResponse, RepoFileResponse, RepoRefsResponse, RepoSearchResponse, RepoTreeResponse,
} from "@boss/api-client";

import { useAreaKeydown } from "../../../lib/area-keys";
import { IdentityError, idGet } from "../../../lib/identity/api";
import { formatDateTime } from "../../../lib/datetime";
import { colourise, type Tok } from "../../../lib/local-review";
import { changedFiles, totals } from "../../../lib/change-review";
import { parseUnifiedDiff } from "../../../lib/diff-view";
import { changeHref, changeViewPath, parseChangeSet } from "../../../lib/repo-links";
import { pxHref, writePxUrl } from "../../../lib/project-experience";
import { Breadcrumb, FileTree, GoToFile } from "../../changes/[projectId]/[number]/file-tree";
import { DiffBrowser, LayoutToggle, useLayoutPref } from "../../changes/[projectId]/[number]/review-panes";
import { DockPane, FullScreenButton, ReviewLayoutProvider, useReviewLayout } from "../../changes/[projectId]/[number]/review-dock";
import { CopyButton } from "../../changes/[projectId]/[number]/local-review";
import type { PxCtx } from "../project-page";
import { Face } from "../kit";
import "../../changes/[projectId]/[number]/change-set.css";
import "./repo.css";
import {
  ageBucket, ageWords, byDay, byFile, defaultCompare, filterRefs, initials, parentOf, prCounts, prForCompare, prFromRow, readmeOf,
  readRepoState, repoApi, EMPTY_TREE, distinctRepos, filterMessages, markHits, repoCommitHref, repoHref, repoPatch, repoRefusal, sizeWords, type RepoPr, type RepoState,
  type RepoView, changeLabel, headerComment, mergeCommits, prFromMessage, provenanceApi, relatedTests,
  type RepoAbout, type RepoChange, type RepoLink, type RepoLinks,
  commitSize, factsFor, pullsApi, mergedPrFor, shownLayout, NARROW_DIFF, type PullChecks, type RepoPulls, type SizedCommit,
  branchWords, mergePrs, shared, liveCue, livePrPath, withinDeadline, repoWords, type OpenedPull,
} from "./repo-state";

const VIEWS: { key: RepoView; label: string; icon: typeof Code; tip: string }[] = [
  { key: "code", label: "Code", icon: Code, tip: "Files at any branch or tag" },
  { key: "commits", label: "Commits", icon: GitCommit, tip: "The branch's history, or one file's" },
  { key: "branches", label: "Branches", icon: GitBranch, tip: "Branches and tags" },
  { key: "compare", label: "Compare", icon: ArrowsLeftRight, tip: "Two refs, or one commit, as a diff" },
  { key: "pulls", label: "Pull requests", icon: GitPullRequest, tip: "This project's pull requests and changes" },
];

/** The browser's clock, read once after mount: ages ("2h") are empty in the server's render. */
const NowCtx = createContext(0);
function useAge(): (iso: string | null | undefined) => string {
  const now = useContext(NowCtx);
  return (iso) => ageWords(iso, now);
}

/** The URL is the state: read it, and follow Back/Forward. */
function useRepoUrl(): [RepoState, (s: Partial<RepoState>, mode?: "push" | "replace") => void] {
  const [st, setSt] = useState<RepoState>(() => readRepoState(typeof window === "undefined" ? "" : window.location.search));
  useEffect(() => {
    const read = () => setSt(readRepoState(window.location.search));
    read();
    window.addEventListener("popstate", read);
    return () => window.removeEventListener("popstate", read);
  }, []);
  const go = useCallback((s: Partial<RepoState>, mode: "push" | "replace" = "push") => {
    // THE REF STAYS UNLESS A MOVE NAMES ONE (walk R-6): Compare, a commit's diff and back to
    // Commits are all still on the branch the person picked. `ref: null` is the default branch.
    // A COMPARE THAT NAMES ITS BRANCH IS ON THAT BRANCH (UI re-walk 4, R4-11): the bar's branch
    // picker read the old `ref` ("7a89ce6") while comparing another branch.
    const next = "ref" in s ? s
      : s.view === "compare" && s.head && !s.sha ? { ...s, ref: s.head }
      : { ...s, ref: readRepoState(window.location.search).ref };
    writePxUrl(repoPatch(next), mode);
    setSt(readRepoState(window.location.search));
  }, []);
  return [st, go];
}

/** True at 768 px and under (NARROW_DIFF), following the window; false before mount. */
function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return undefined;
    const mq = window.matchMedia(NARROW_DIFF);
    const on = () => setNarrow(mq.matches);
    on();
    mq.addEventListener?.("change", on);
    return () => mq.removeEventListener?.("change", on);
  }, []);
  return narrow;
}

type Read<T> = { data: T | null; error: string | null; code: string | null; loading: boolean };
function useRead<T>(key: string | null, load: () => Promise<T>): Read<T> & { reload: () => void } {
  const [r, setR] = useState<Read<T>>({ data: null, error: null, code: null, loading: !!key });
  const [n, setN] = useState(0);
  useEffect(() => {
    if (!key) { setR({ data: null, error: null, code: null, loading: false }); return undefined; }
    let alive = true;
    setR((was) => ({ ...was, loading: true, error: null, code: null }));
    load().then((data) => { if (alive) setR({ data, error: null, code: null, loading: false }); })
      .catch((e: unknown) => { if (alive) { const f = repoRefusal(e); setR({ data: null, error: f.sentence, code: f.code, loading: false }); } });
    return () => { alive = false; };
  }, [key, n]); // eslint-disable-line react-hooks/exhaustive-deps
  return { ...r, reload: () => setN((x) => x + 1) };
}

export function RepoTab({ ctx, fallback = null }: { ctx: PxCtx; fallback?: React.ReactNode }) {
  const [now, setNow] = useState(0);
  useEffect(() => { setNow(Date.now()); }, []);
  return (
    <NowCtx.Provider value={now}>
      <ReviewLayoutProvider page="project-repo">
        <RepoInner ctx={ctx} fallback={fallback} />
      </ReviewLayoutProvider>
    </NowCtx.Provider>
  );
}

function RepoInner({ ctx, fallback }: { ctx: PxCtx; fallback: React.ReactNode }) {
  const pid = ctx.projectId;
  const [st, go] = useRepoUrl();
  const refs = useRead<RepoRefsResponse>(`refs:${pid}:${st.repo ?? ""}`, () => repoApi.refs(pid, st.repo));
  const ref = st.ref ?? refs.data?.default_branch ?? null;
  const want = refs.data && (st.view === "code" || st.view === "blame") ? `tree:${pid}:${st.repo ?? ""}:${ref ?? ""}` : null;
  const tree = useRead<RepoTreeResponse>(want, () => repoApi.tree(pid, st.repo, ref));
  const paths = useMemo(() => (tree.data?.items ?? []).filter((i) => i.type !== "tree").map((i) => i.path), [tree.data]);
  const gotoRef = useRef<HTMLDivElement>(null);
  // What BOSS records about the repository: Clone, the app's own folders, and where each branch
  // came from (its change and build). A refusal only hides them.
  const about = useRead<RepoAbout>(refs.data ? `about:${pid}:${st.repo ?? ""}` : null, () => provenanceApi.about(pid, st.repo));
  const branchNames = useMemo(() => (refs.data?.branches ?? []).map((b) => b.name), [refs.data]);
  const blinks = useRead<RepoLinks>(refs.data && branchNames.length ? `blinks:${pid}:${st.repo ?? ""}:${branchNames.join("\n")}` : null,
    () => provenanceApi.links(pid, st.repo, [], branchNames));
  // T: Go to file (GitHub's key), unless the person is typing; only while the tab is on screen.
  useAreaKeydown((e) => {
    const t = e.target as HTMLElement | null;
    if (e.key !== "t" || e.metaKey || e.ctrlKey || e.altKey) return;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    const input = gotoRef.current?.querySelector("input");
    if (input) { e.preventDefault(); input.focus(); }
  });

  if (refs.code === "repo_browse_off") return <>{fallback}</>;
  if (refs.error) {
    return (
      <section className="px-card rp" data-testid="rp-refused" aria-label="Repository">
        <div className="px-card-h"><GitBranch size={15} aria-hidden /><b>Repository</b></div>
        <p className="px-faint" role="alert">{refs.error}</p>
        <div className="rp-refused-acts">
          <button type="button" className="lr-btn" data-kind="primary" onClick={refs.reload} data-testid="rp-retry"
                  title="Read the repository again">
            <ArrowClockwise size={13} aria-hidden />Try again</button>
          {refs.code === "repository_access_refused" || refs.code === "repository_unreachable" ? (
            <button type="button" className="lr-btn" data-kind="ghost" onClick={() => ctx.tab("settings", { section: "repos" })} data-testid="rp-settings-repos"
                    title="This project's repositories and their GitHub connection: test it, or save its credential again">
              <GearSix size={13} aria-hidden />Settings › Repos</button>) : null}
        </div>
      </section>
    );
  }
  if (!refs.data) return <section className="px-card rp" aria-label="Repository"><div className="cs-loading" role="status" aria-label="Reading the repository"><i /><i /></div></section>;
  const r = refs.data;
  const nav = (view: RepoView, extra: Partial<RepoState> = {}) => go({ repo: st.repo, ref: st.ref, view, ...extra });
  // A commit opened from a file (its blame, history or latest) keeps that file (walk R-6).
  const openCommit = (sha: string) => go({ repo: st.repo, view: "compare", sha,
    path: st.view === "code" || st.view === "blame" || st.view === "commits" ? st.path : "" });
  return (
    <section className="rp" aria-label="Repository" data-testid="rp" data-view={st.view}>
      <div className="rp-bar" role="toolbar" aria-label="Repository">
        {distinctRepos(r.repositories).length > 1 ? (
          <RepoPicker repos={distinctRepos(r.repositories)} current={st.repo ?? r.repository.id ?? r.repository.full_name}
                      onPick={(v) => go({ view: st.view === "blame" ? "code" : st.view, repo: v, ref: null })} />)
          : <span className="rp-name" data-testid="rp-name" title={repoWords(r.repository.full_name).tip}>{repoWords(r.repository.full_name).name}</span>}
        {st.view !== "pulls" ? (
          // THE PICKER STAYS ON COMPARE (walk R-6): picking a branch there compares it with the
          // default branch; on one commit's diff it browses that branch's code.
          <RefPicker refs={r} current={ref} links={blinks.data?.branches ?? {}}
                     onPick={(name) => {
                       const kept = name === r.default_branch ? null : name;
                       if (st.view === "compare" && !st.sha) go({ repo: st.repo, view: "compare", ref: kept, ...(defaultCompare(r, name) ?? {}) });
                       else go({ ...st, view: st.view === "branches" || st.view === "compare" ? "code" : st.view, ref: kept, sha: null });
                     }} />) : null}
        {about.data ? <ClonePop about={about.data} /> : null}
        {(r as { credential_kind?: string }).credential_kind === "build" ? (
          <span className="cs-faint cs-small rp-cred" data-testid="rp-cred-build"
                title="This project's GitHub connection has no credential BOSS can read, so this copy was fetched with the one its builds use. Fix the connection in Settings › Repos.">
            <Key size={12} aria-hidden />read with the build credential</span>) : null}
        {r.stale ? <span className="lr-tag" data-tone="amber" title="The host did not answer; this is the last copy BOSS read" data-testid="rp-stale">last copy</span> : null}
        <nav className="px-seg rp-views" aria-label="Repo views">
          {VIEWS.map((v) => {
            const I = v.icon;
            const on = st.view === v.key || (v.key === "code" && (st.view === "blame" || st.view === "search"));
            return (
              <button key={v.key} type="button" aria-pressed={on} title={v.tip} data-testid={`rp-view-${v.key}`}
                      onClick={() => (v.key === "compare" ? go({ repo: st.repo, view: "compare", ...(defaultCompare(r, st.ref) ?? {}) })
                        : nav(v.key, v.key === "code" || v.key === "commits" ? { path: st.view === "code" || st.view === "blame" || st.view === "commits" ? st.path : "" } : {}))}>
                <I size={14} aria-hidden /><span className="rp-vl">{v.label}</span></button>);
          })}
        </nav>
        <span className="cs-spacer" />
        {st.view === "code" || st.view === "blame" || st.view === "search" ? (
          <SearchBox initial={st.view === "search" ? st.q ?? "" : ""}
                     onSearch={(q) => go({ repo: st.repo, ref: st.ref, view: "search", q })} />) : null}
        {st.view === "code" || st.view === "blame" ? (
          <div className="rp-goto" ref={gotoRef} title="Go to file (T)">
            <GoToFile paths={paths} onPick={(p) => go({ repo: st.repo, ref: st.ref, view: "code", path: p })} placeholder="Go to file  T" testid="rp-goto"
                      hitAction={(p, done) => (
                        <button type="button" className="lr-icon rp-row-act" aria-label={`Blame ${p}`} title="Blame: who changed each line"
                                data-testid="rp-goto-blame" onClick={() => { done(); go({ repo: st.repo, ref: st.ref, view: "blame", path: p }); }}>
                          <UserList size={13} aria-hidden /></button>)} />
          </div>) : null}
      </div>
      {st.view === "code" || st.view === "blame"
        ? <CodeView ctx={ctx} st={st} go={go} refName={ref} tree={tree} paths={paths} onCommit={openCommit} />
        : st.view === "commits" ? <CommitsView pid={pid} st={st} go={go} refName={ref} onCommit={openCommit} about={about.data} repository={r.repository.full_name} />
        : st.view === "branches" ? <BranchesView pid={pid} refs={r} st={st} go={go} links={blinks.data?.branches ?? {}} />
        : st.view === "compare" ? <CompareView ctx={ctx} refs={r} st={st} go={go} onCommit={openCommit} />
        : st.view === "search" ? <SearchView pid={pid} st={st} go={go} refName={ref} />
        : <PullsView ctx={ctx} repo={st.repo} />}
    </section>
  );
}

// ── where it came from: the change or PR, and the build (W3c ②, W3a ①) ───────────────────────

/** The change (or PR) and the BOSS build behind a commit or branch. `plain`: words only, for a
 *  row that is itself a button (the branch picker). */
function ProvChips({ link, fallback = null, plain = false }: { link?: RepoLink; fallback?: RepoChange | null; plain?: boolean }) {
  const change = link?.change ?? fallback;
  const run = link?.run ?? null;
  if (!change && !run) return null;
  const word = change ? changeLabel(change) : "";
  const tip = change ? `${word}${change.title ? `: ${change.title}` : ""} · ${change.state}` : "";
  return (
    <span className="rp-prov" data-testid="rp-prov">
      {change ? (plain
        ? <span className="lr-tag" data-tone={change.state === "open" ? "green" : "violet"} title={tip} data-testid="rp-chip-change">{word}</span>
        : <a className="lr-tag" data-tone={change.state === "open" ? "green" : "violet"} href={change.href} title={`${tip} — its review`} data-testid="rp-chip-change">{word}</a>) : null}
      {run ? (plain
        ? <span className="lr-tag" data-tone="grey" title={`Built by BOSS: ${run.title}`} data-testid="rp-chip-run"><Hammer size={10} aria-hidden /> build</span>
        : <a className="lr-tag" data-tone="grey" href={pxHref(run.href)} title={`Built by BOSS: ${run.title} (${run.status}) — open the build`} data-testid="rp-chip-run">
            <Hammer size={10} aria-hidden /> build</a>) : null}
    </span>
  );
}

// ── Clone (W3a bar) ──────────────────────────────────────────────────────────────────────────

function ClonePop({ about }: { about: RepoAbout }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const c = about.clone;
  return (
    <div className="rp-ref" ref={box}>
      <button type="button" className="lr-btn" data-kind="ghost" aria-expanded={open} aria-haspopup="dialog" data-testid="rp-clone"
              title="Clone: the URL and the command" onClick={() => setOpen((v) => !v)}><Copy size={13} aria-hidden /><span className="rp-vl">Clone</span></button>
      {open ? (
        <AnchoredPop anchor={box} align="end" onClose={() => setOpen(false)} className="gr-pop rp-refpop rp-clonepop" role="dialog" aria-label="Clone" data-testid="rp-clonepop">
          <b className="cs-small">Clone {about.repository}</b>
          <div className="rp-cl-row"><code className="cs-ell" data-testid="rp-clone-url" title={c.url}>{c.url}</code><CopyButton value={c.url} label="Copy the URL" testid="rp-clone-copy" /></div>
          <div className="rp-cl-row"><code className="cs-ell" data-testid="rp-clone-cmd" title={c.command}>{c.command}</code><CopyButton value={c.command} label="Copy the command" /></div>
          {c.web_url ? <a className="cs-small" href={c.web_url} target="_blank" rel="noreferrer" data-testid="rp-clone-web">Open on the host ↗</a> : null}
        </AnchoredPop>) : null}
    </div>
  );
}

// ── About this file (W3a, right column) ──────────────────────────────────────────────────────

function AboutFile({ ctx, st, go, refName, path, paths, changed, onCommit }: {
  ctx: PxCtx; st: RepoState; go: (s: Partial<RepoState>) => void; refName: string | null; path: string; paths: string[];
  changed: RepoCommit[]; onCommit: (sha: string) => void;
}) {
  const file = useRead<RepoFileResponse>(`file:${ctx.projectId}:${st.repo ?? ""}:${refName ?? ""}:${path}`,
    () => repoApi.file(ctx.projectId, st.repo, refName, path));
  const said = headerComment(file.data?.text);
  const tests = relatedTests(paths, path);
  const { prs } = usePrs(ctx, st.repo);
  const open = prs.filter((p) => p.state === "open" && p.branch).slice(0, 5);
  const touching = useRead<RepoPr[]>(open.length ? `touch:${ctx.projectId}:${st.repo ?? ""}:${path}:${open.map((p) => p.href).join("|")}` : null,
    () => Promise.all(open.map((p) => repoApi.compare(ctx.projectId, st.repo, p.base_branch ?? refName ?? "main", p.branch!)
      .then((c) => (c.files.some((f) => f.path === path || f.previous_path === path) ? p : null)).catch(() => null)))
      .then((xs) => xs.filter((x): x is RepoPr => !!x)));
  return (
    <aside className="rp-about" aria-label="About this file" data-testid="rp-about">
      <section>
        <h4 className="rp-about-h"><Info size={13} aria-hidden />About this file</h4>
        <p className="cs-small" data-testid="rp-about-said">{said ?? <span className="cs-faint">No summary in its opening comment.</span>}</p>
      </section>
      <section>
        <h4 className="rp-about-h"><GitCommit size={13} aria-hidden />Changed in</h4>
        <ul className="rp-about-l">{changed.map((c) => (
          <li key={c.sha}><button type="button" className="lr-link cs-mono" onClick={() => onCommit(c.sha)} data-testid="rp-about-commit" title="Its diff">{c.short}</button>
            <span className="cs-ell cs-small" title={c.message}>{c.message}</span></li>))}</ul>
        <button type="button" className="lr-link cs-small" onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits", path })} data-testid="rp-about-history">All its history</button>
      </section>
      <section>
        <h4 className="rp-about-h"><GitPullRequest size={13} aria-hidden />Pull requests</h4>
        {touching.loading ? <span className="cs-faint cs-small">Checking open ones…</span> : null}
        <ul className="rp-about-l">{(touching.data ?? []).map((p) => (
          <li key={p.href}><a href={p.href} className="cs-ell cs-small" data-testid="rp-about-pr" title="Its review">#{p.number} {p.title}</a>
            <span className="lr-tag" data-tone="green">open</span></li>))}</ul>
        {!touching.loading && !(touching.data ?? []).length ? <span className="cs-faint cs-small" data-testid="rp-about-nopr">No open one changes it.</span> : null}
      </section>
      <section>
        <h4 className="rp-about-h"><TestTube size={13} aria-hidden />Tests</h4>
        <ul className="rp-about-l">{tests.map((t) => (
          <li key={t}><button type="button" className="lr-link cs-mono cs-ell cs-small" onClick={() => go({ repo: st.repo, ref: st.ref, view: "code", path: t })}
                              data-testid="rp-about-test" title={t}>{t.split("/").pop()}</button></li>))}</ul>
        {!tests.length ? <span className="cs-faint cs-small" data-testid="rp-about-notests">No test file is named for it.</span> : null}
      </section>
    </aside>
  );
}

// ── Search code (W3a): lines matching a regex at the ref ─────────────────────────────────────

function SearchBox({ initial, onSearch }: { initial: string; onSearch: (q: string) => void }) {
  const [q, setQ] = useState(initial);
  useEffect(() => { setQ(initial); }, [initial]);
  return (
    <form className="rp-search" role="search" onSubmit={(e) => { e.preventDefault(); if (q.trim()) onSearch(q.trim()); }}>
      <label className="lr-goto" title="Search the code at this branch or tag (a regular expression)">
        <MagnifyingGlass size={13} aria-hidden />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search code" aria-label="Search code" data-testid="rp-search" /></label>
    </form>
  );
}

function SearchView({ pid, st, go, refName }: { pid: string; st: RepoState; go: (s: Partial<RepoState>) => void; refName: string | null }) {
  const q = st.q ?? "";
  const hits = useRead<RepoSearchResponse>(q ? `search:${pid}:${st.repo ?? ""}:${refName ?? ""}:${q}` : null, () => repoApi.search(pid, st.repo, refName, q));
  const groups = byFile(hits.data?.matches ?? []);
  return (
    <div className="rp-commits" data-testid="rp-search-results">
      {hits.error ? <p className="cs-error" role="alert">{hits.error}</p> : null}
      {hits.loading ? <div className="cs-loading" role="status" aria-label="Searching"><i /><i /></div> : null}
      {hits.data ? <p className="cs-faint cs-small" data-testid="rp-search-count">{hits.data.matches.length}{hits.data.truncated ? "+" : ""} line{hits.data.matches.length === 1 ? "" : "s"} in {groups.length} file{groups.length === 1 ? "" : "s"} match <code>{q}</code>{hits.data.stopped && hits.data.stopped !== "limit" ? " (stopped early: a large repository)" : ""}</p> : null}
      {groups.map((g) => (
        <section key={g.file} className="rp-day" aria-label={g.file}>
          <h3 className="rp-day-h"><FileCode size={13} aria-hidden />
            <button type="button" className="lr-link cs-mono cs-ell" onClick={() => go({ repo: st.repo, ref: st.ref, view: "code", path: g.file })} data-testid="rp-search-file">{g.file}</button></h3>
          <ul className="rp-clist">{g.items.map((m) => (
            <li key={`${m.line}`} className="rp-crow cs-mono" data-testid="rp-search-hit">
              <button type="button" className="rp-hit" title={`Open ${g.file} at line ${m.line}`} data-testid="rp-search-open"
                      onClick={() => go({ repo: st.repo, ref: st.ref, view: "code", path: g.file, line: m.line })}>
                <span className="cs-faint rp-hit-n">{m.line}</span>
                <span className="cs-ell">{markHits(m.text, q).map((part, i) => (part.hit ? <mark key={i} className="rp-hitmark">{part.t}</mark> : <React.Fragment key={i}>{part.t}</React.Fragment>))}</span>
              </button></li>))}</ul>
        </section>))}
      {hits.data && !groups.length ? <p className="cs-empty">Nothing matches at {refName ?? "this ref"}.</p> : null}
    </div>
  );
}

// ── the branch and tag picker (W3a ①) ───────────────────────────────────────────────────────

/** ONE STYLED PICKER FOR EVERY CHOICE ON THE REPO TAB (re-walk 2 M-13, re-walk 3 Q-12): the
 *  branch picker's pop-over, never a native select — the repository, the commits' author. Each
 *  option is in words with its raw value in the tooltip. A guard test keeps native selects off the tab. */
type PickOption = { key: string; name: string; where?: string; tag?: string | null; tagTone?: string; tip?: string };
function PickPop({ options, current, onPick, testid, icon: Icon, label, tip, listLabel }: {
  options: PickOption[]; current: string; onPick: (key: string) => void;
  /** Test ids: the button `testid`, its words `${testid}-name`, the pop-over `${testid}pop`, each option `${testid}-item`. */
  testid: string; icon: React.ComponentType<{ size?: number; "aria-hidden"?: boolean }>;
  /** The button's accessible name, before the current option's words ("Repository", "Author"). */
  label: string; tip: string; listLabel: string;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const now = options.find((x) => x.key === current) ?? options[0];
  return (
    <div className="rp-ref rp-repo" ref={box}>
      <button type="button" className="lr-btn" data-kind="ghost" aria-expanded={open} aria-haspopup="dialog" data-testid={testid} data-value={now?.key ?? ""}
              aria-label={`${label}: ${now?.name ?? ""}`} title={now?.tip ? `${tip} · ${now.tip}` : tip} onClick={() => setOpen((v) => !v)}>
        <Icon size={13} aria-hidden /><span className="rp-ref-n" data-testid={`${testid}-name`}>{now?.name ?? ""}</span><CaretDown size={11} aria-hidden /></button>
      {open ? (
        <AnchoredPop anchor={box} onClose={() => setOpen(false)} className="gr-pop rp-refpop" role="dialog" aria-label={listLabel} data-testid={`${testid}pop`}>
          <ul className="rp-reflist" role="listbox" aria-label={listLabel}>
            {options.map((x) => (
              <li key={x.key} role="option" aria-selected={x === now}>
                <button type="button" data-pop-item="" onClick={() => { setOpen(false); onPick(x.key); }} data-testid={`${testid}-item`} data-value={x.key} data-repo={x.key} title={x.tip ?? x.name}>
                  <span className="cs-ell">{x.name}</span>
                  {x.where ? <span className="cs-faint cs-small cs-ell">{x.where}</span> : null}
                  <span className="cs-spacer" />
                  {x.tag ? <span className="lr-tag" data-tone={x.tagTone ?? "grey"}>{x.tag}</span> : null}
                </button>
              </li>))}
          </ul>
        </AnchoredPop>) : null}
    </div>
  );
}

/** THE REPOSITORY PICKER (re-walk 2, M-13): each repository in words (repoWords), its slug in the tooltip. */
function RepoPicker({ repos, current, onPick }: {
  repos: { id?: string | null; full_name: string; role?: string | null }[]; current: string; onPick: (v: string) => void;
}) {
  const key = (x: { id?: string | null; full_name: string }) => x.id ?? x.full_name;
  const now = repos.find((x) => key(x) === current || x.full_name === current) ?? repos[0];
  const options = repos.map((x): PickOption => {
    const w = repoWords(x.full_name, x.role);
    return { key: key(x), name: w.name, where: w.where, tag: x.role ?? null, tagTone: x.role === "primary" ? "green" : "grey", tip: w.tip };
  });
  return <PickPop options={options} current={now ? key(now) : current} onPick={onPick} testid="rp-repo" icon={FolderOpen}
                  label="Repository" tip="Which repository of this project" listLabel="Switch repository" />;
}

/** THE COMMITS' AUTHOR (re-walk 3, Q-12): Anyone, or one author — the same styled picker. */
function AuthorPicker({ authors, current, onPick }: { authors: string[]; current: string; onPick: (v: string) => void }) {
  const options: PickOption[] = [{ key: "", name: "Anyone", tip: "Every author's commits" },
                                 ...authors.map((a) => ({ key: a, name: a, tip: `Only ${a}'s commits` }))];
  return <PickPop options={options} current={current} onPick={onPick} testid="rp-author" icon={User}
                  label="Author" tip="Only one author's commits" listLabel="Commits by" />;
}

function RefPicker({ refs, current, onPick, links, testid = "rp-ref", label = null, tip }: {
  refs: RepoRefsResponse; current: string | null; onPick: (name: string) => void; links: Record<string, RepoLink>;
  /** Compare's two pickers: their own test ids, and the word before the name ("base", "compare"). */
  testid?: string; label?: string | null; tip?: string;
}) {
  const age = useAge();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<"branches" | "tags">("branches");
  const [q, setQ] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const list = filterRefs(kind === "branches" ? refs.branches : refs.tags, q);
  const isTag = refs.tags.some((t) => t.name === current);
  const isSha = !!current && !refs.branches.some((b) => b.name === current) && !isTag;
  const name = isSha ? current!.slice(0, 7) : current ?? "Pick…";
  return (
    <div className="rp-ref" ref={box}>
      <button type="button" className="lr-btn" data-kind="ghost" aria-expanded={open} aria-haspopup="dialog" data-testid={testid}
              aria-label={label ? `${label}: ${name}` : undefined}
              title={tip ?? `Switch branch or tag · ${refs.branches.length} branches, ${refs.tags.length} tags`} onClick={() => setOpen((v) => !v)}>
        {isTag ? <Tag size={13} aria-hidden /> : isSha ? <GitCommit size={13} aria-hidden /> : <GitBranch size={13} aria-hidden />}
        {label ? <span className="cs-faint cs-small">{label}</span> : null}
        <span className="cs-mono rp-ref-n" data-testid={`${testid}-name`}>{name}</span><CaretDown size={11} aria-hidden /></button>
      {open ? (
        <AnchoredPop anchor={box} onClose={() => { setOpen(false); setQ(""); }} className="gr-pop rp-refpop" role="dialog" aria-label="Switch branch or tag" data-testid="rp-refpop">
          <label className="lr-goto"><MagnifyingGlass size={13} aria-hidden />
            <input autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder="Find a branch or tag" aria-label="Find a branch or tag" data-testid="rp-ref-find" /></label>
          <div className="lr-seg" role="tablist" aria-label="Branches or tags">
            <button type="button" role="tab" aria-selected={kind === "branches"} aria-checked={kind === "branches"} onClick={() => setKind("branches")} data-testid="rp-ref-branches">
              Branches {refs.branches.length}</button>
            <button type="button" role="tab" aria-selected={kind === "tags"} aria-checked={kind === "tags"} onClick={() => setKind("tags")} data-testid="rp-ref-tags">
              Tags {refs.tags.length}</button>
          </div>
          <ul className="rp-reflist" role="listbox" aria-label={kind}>
            {list.map((x) => (
              <li key={x.name} role="option" aria-selected={x.name === current}>
                <button type="button" data-pop-item="" onClick={() => { setOpen(false); setQ(""); onPick(x.name); }} data-testid="rp-ref-item"
                        title={kind === "branches" && branchWords(x.name).machine ? `${branchWords(x.name).tip}${x.message ? ` · ${x.message}` : ""}` : x.message || x.name}>
                  {/* THE BRANCH'S NAME IS THE ROW (re-walk 5, R5-5: five rows read "BOSS build branch"
                      alike, the name only in the tooltip); a BOSS branch's words follow it, quieter. */}
                  <span className="cs-mono cs-ell rp-ref-bn" data-testid="rp-ref-item-name">{x.name}</span>
                  {kind === "branches" && branchWords(x.name).machine
                    ? <span className="cs-faint cs-small cs-ell rp-ref-bw" data-testid="rp-ref-item-words">{branchWords(x.name, links[x.name]?.run?.title).words}</span> : null}
                  {x.default ? <span className="lr-tag" data-tone="green">default</span> : null}
                  {kind === "branches" ? <ProvChips link={links[x.name]} plain /> : null}
                  <span className="cs-spacer" /><span className="cs-faint cs-small">{age(x.date)}</span>
                </button>
              </li>))}
            {!list.length ? <li className="cs-empty" data-testid="rp-ref-none">{q.trim() ? "Nothing matches." : kind === "tags" ? "No tags yet." : "No branches yet."}</li> : null}
          </ul>
        </AnchoredPop>) : null}
    </div>
  );
}

// ── Code and Blame (W3a, W3b) ────────────────────────────────────────────────────────────────

function CodeView({ ctx, st, go, refName, tree, paths, onCommit }: {
  ctx: PxCtx; st: RepoState; go: (s: Partial<RepoState>, mode?: "push" | "replace") => void; refName: string | null;
  tree: Read<RepoTreeResponse>; paths: string[]; onCommit: (sha: string) => void;
}) {
  const age = useAge();
  const { layout, picked } = useReviewLayout();
  const isFile = !!st.path && paths.includes(st.path);
  const folder = isFile ? "" : st.path;
  const shown = isFile ? st.path : readmeOf(paths, folder);
  const [reveal, setReveal] = useState<{ path: string; n: number } | null>(null);
  const latest = useRead<RepoCommitsResponse>(`latest:${ctx.projectId}:${st.repo ?? ""}:${refName ?? ""}:${st.path}`,
    () => repoApi.commits(ctx.projectId, st.repo, refName, st.path, 0, 3));
  const files = useMemo(() => (tree.data?.items ?? []).filter((i) => i.type !== "tree").map((i) => ({
    path: i.path, name: i.name, status: null, additions: 0, deletions: 0, changed: false, comments: 0, open: 0,
  })), [tree.data]);
  const open = (p: string) => { picked("tree"); go({ repo: st.repo, ref: st.ref, view: st.view, path: p }); };
  const c = latest.data?.items[0] ?? null;
  return (
    <div className="lr-code rp-code" data-testid="rp-code">
      <DockPane pane="tree" label="Files" icon={<FolderOpen size={15} aria-hidden />} testid="rp-dock-tree">
        <nav className="lr-tree gr-tree" aria-label="Files">
          {tree.error ? <p className="cs-error" role="alert">{tree.error}</p> : null}
          {!tree.data && !tree.error ? <div className="cs-loading" role="status" aria-label="Reading the files"><i /><i /></div> : null}
          <FileTree files={files} current={shown} onPick={open} testid="rp-tree-file" reveal={reveal} width={layout.treeW}
                    rowAction={(p) => (
                      <button type="button" className="lr-icon rp-row-act" aria-label={`Blame ${p}`} title="Blame: who changed each line"
                              data-testid="rp-tree-blame" onClick={() => { picked("tree"); go({ repo: st.repo, ref: st.ref, view: "blame", path: p }); }}>
                        <UserList size={12} aria-hidden /></button>)} />
          {tree.data?.truncated ? <p className="cs-faint cs-small" data-testid="rp-tree-cut">The first {files.length} files; Search code reaches the rest.</p> : null}
          {tree.data && !files.length ? <p className="cs-empty">No files at this ref.</p> : null}
        </nav>
      </DockPane>
      <div className="lr-file">
        {c ? (
          <div className="rp-latest" data-testid="rp-latest">
            <span className="cs-initials rp-av" aria-hidden>{initials(c.author)}</span>
            <b className="cs-small">{c.author}</b>
            <span className="cs-ell rp-latest-m" title={c.message}>{c.message}</span>
            <button type="button" className="lr-link cs-mono" onClick={() => onCommit(c.sha)} data-testid="rp-latest-sha"
                    title="Open this commit's diff">{c.short}</button>
            <span className="cs-faint cs-small">{age(c.date)}</span>
            <button type="button" className="lr-link" onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits", path: st.path })}
                    data-testid="rp-latest-history" title={st.path ? "Commits that touched this" : "The branch's commits"}>
              <ClockCounterClockwise size={12} aria-hidden />History</button>
          </div>) : null}
        {!isFile && st.path ? (
          <div className="lr-file-h"><FolderOpen size={14} aria-hidden />
            <span className="gr-crumb-w"><Breadcrumb path={`${st.path}/`} onFolder={(f) => open(f)} /></span></div>) : null}
        {shown ? (
          <div className="rp-filewrap" data-rail={isFile || undefined}>
            <FileOrBlame ctx={ctx} st={st} go={go} refName={refName} path={shown} blame={st.view === "blame"} readme={!isFile}
                         onFolder={(f) => { setReveal({ path: f, n: Date.now() }); }} onCommit={onCommit} />
            {isFile ? <AboutFile ctx={ctx} st={st} go={go} refName={refName} path={shown} paths={paths}
                                 changed={latest.data?.items ?? []} onCommit={onCommit} /> : null}
          </div>)
          : tree.data ? <p className="cs-empty" data-testid="rp-pick">{st.path && !isFile && !paths.some((p) => p.startsWith(`${st.path}/`))
            ? `There is no ${st.path} at ${refName ?? "this ref"}.` : "Pick a file in the tree, or press T to find one."}</p> : null}
      </div>
    </div>
  );
}

function FileOrBlame({ ctx, st, go, refName, path, blame, readme, onFolder, onCommit }: {
  ctx: PxCtx; st: RepoState; go: (s: Partial<RepoState>) => void; refName: string | null; path: string; blame: boolean; readme: boolean;
  onFolder: (f: string) => void; onCommit: (sha: string) => void;
}) {
  const file = useRead<RepoFileResponse>(!blame ? `file:${ctx.projectId}:${st.repo ?? ""}:${refName ?? ""}:${path}` : null,
    () => repoApi.file(ctx.projectId, st.repo, refName, path));
  const bl = useRead<RepoBlameResponse>(blame ? `blame:${ctx.projectId}:${st.repo ?? ""}:${refName ?? ""}:${path}` : null,
    () => repoApi.blame(ctx.projectId, st.repo, refName, path));
  const [toks, setToks] = useState<Tok[][] | null>(null);
  useEffect(() => {
    let alive = true;
    setToks(null);
    const f = file.data;
    if (f?.text) void colourise(f.text, f.language).then((t) => { if (alive) setToks(t); });
    return () => { alive = false; };
  }, [file.data]);
  const at = (view: RepoView) => go({ repo: st.repo, ref: st.ref, view, path });
  const f = file.data;
  return (
    <div className="rp-file" data-testid={blame ? "rp-blame" : "rp-file"} data-path={path}>
      <div className="lr-file-h">
        <FileCode size={14} aria-hidden />
        <span className="gr-crumb-w" data-testid="rp-file-path">
          {readme ? <b className="cs-mono">{path.split("/").pop()}</b> : <Breadcrumb path={path} onFolder={onFolder} />}</span>
        <span className="lr-seg" role="radiogroup" aria-label="Code or blame">
          <button type="button" role="radio" aria-checked={!blame} onClick={() => at("code")} data-testid="rp-mode-code" title="The file's text">
            <Code size={13} aria-hidden />Code</button>
          <button type="button" role="radio" aria-checked={blame} onClick={() => at("blame")} data-testid="rp-mode-blame" title="Who changed each line, and why">
            <UserList size={13} aria-hidden />Blame</button>
        </span>
        <button type="button" className="lr-btn" data-kind="ghost" onClick={() => at("commits")} data-testid="rp-file-history" title="Commits that touched this file (follows renames)">
          <ClockCounterClockwise size={13} aria-hidden />History</button>
        {ctx.newWork ? (
          <button type="button" className="lr-btn" data-kind="ghost" data-testid="rp-file-change" title="Ask for a change to this file (the New work composer)"
                  onClick={() => ctx.newWork?.({ text: `In ${path}: ` })}><PencilSimple size={13} aria-hidden />Change</button>) : null}
        <span className="cs-spacer" />
        {f && f.text != null ? <span className="cs-faint cs-small" data-testid="rp-file-meta">{f.lines} lines · {sizeWords(f.size)}{f.language ? ` · ${f.language}` : ""}</span> : null}
        <CopyButton value={path} label="Copy the path" testid="rp-copy-path" />
        <FullScreenButton />
      </div>
      {(blame ? bl.error : file.error) ? <p className="cs-error" role="alert" data-testid="rp-file-error">{blame ? bl.error : file.error}</p> : null}
      {(blame ? bl.loading : file.loading) ? <div className="cs-loading" role="status" aria-label="Reading the file"><i /><i /></div> : null}
      {!blame && f && f.text == null ? <p className="cs-empty" data-testid="rp-file-note">{f.message ?? (f.binary ? "A binary file." : "Too large to show.")}</p> : null}
      {!blame && f && f.text != null ? <FileBody text={f.text} toks={toks} label={`${path} at ${refName ?? ""}`} line={readme ? null : st.line ?? null} /> : null}
      {blame && bl.data ? <BlameBody b={bl.data} onCommit={onCommit} onBefore={(before) => go({ repo: st.repo, view: "blame", ref: before.sha, path: before.path })} /> : null}
    </div>
  );
}

function FileBody({ text, toks, label, line = null }: { text: string; toks: Tok[][] | null; label: string; line?: number | null }) {
  const lines = useMemo(() => text.replace(/\n$/, "").split("\n"), [text]);
  const box = useRef<HTMLDivElement>(null);
  // A search hit opens the file AT its line (walk R-12): scrolled into the pane and marked.
  useEffect(() => {
    if (!line) return;
    const row = box.current?.querySelector<HTMLElement>(`#L${line}`);
    if (row && typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "center" });
  }, [line, text]);
  return (
    <div className="cs-diff lr-filebody" role="region" aria-label={label} tabIndex={0} data-testid="rp-file-body" ref={box}>
      <table><tbody>
        {lines.map((t, i) => (
          <tr key={i} className="cs-ln" id={`L${i + 1}`} data-hit={line === i + 1 || undefined}>
            <td className="cs-no">{i + 1}</td>
            <td className="cs-code">{toks?.[i] ? toks[i].map((k, ki) => (
              <span key={ki} className="lr-tok" style={{ ["--tk-light" as string]: k.light, ["--tk-dark" as string]: k.dark ?? k.light } as React.CSSProperties}>{k.content}</span>)) : t}</td>
          </tr>))}
      </tbody></table>
    </div>
  );
}

function BlameBody({ b, onCommit, onBefore }: { b: RepoBlameResponse; onCommit: (sha: string) => void; onBefore: (before: { sha: string; path: string }) => void }) {
  const age = useAge();
  const dates = useMemo(() => Object.values(b.commits).map((c) => c.date), [b.commits]);
  const firstOf = useMemo(() => new Set(b.ranges.map((r) => r.start)), [b.ranges]);
  return (
    <div className="cs-diff lr-filebody rp-blame-b" role="region" aria-label={`Blame of ${b.path}`} tabIndex={0} data-testid="rp-blame-body">
      <table><tbody>
        {b.lines.map((l) => {
          const c = b.commits[l.sha];
          const first = firstOf.has(l.line);
          return (
            <tr key={l.line} className="cs-ln rp-bl" data-first={first || undefined} data-age={ageBucket(c?.date ?? l.date, dates)}>
              <td className="rp-bl-c">{first && c ? (
                <span className="rp-bl-who" data-testid="rp-blame-commit">
                  <span className="cs-initials rp-av" title={l.author}>{initials(l.author)}</span>
                  <button type="button" className="lr-link cs-ell" onClick={() => onCommit(l.sha)} title={`${c.message} — open this commit's diff`}
                          data-testid="rp-blame-open">{c.message || l.sha.slice(0, 7)}</button>
                  <span className="cs-faint cs-small rp-hide-phone">{age(c.date)}</span>
                  {/* ↺ THE FILE BEFORE THIS COMMIT (W3b): blame at the commit's PARENT, at the
                      file's path there (a rename keeps its old name) — never at the commit itself,
                      which only repeats this blame. The first commit has no "before". */}
                  {!c.boundary && c.previous_sha ? <button type="button" className="lr-icon" data-testid="rp-blame-at"
                                         onClick={() => onBefore({ sha: c.previous_sha!, path: c.previous_path || b.path })}
                                         title={`The file before this commit (blame at ${c.previous_sha.slice(0, 7)})`}
                                         aria-label="The file before this commit"><ClockCounterClockwise size={12} aria-hidden /></button> : null}
                </span>) : null}</td>
              <td className="cs-no">{l.line}</td>
              <td className="cs-code">{l.content}</td>
            </tr>);
        })}
      </tbody></table>
    </div>
  );
}

// ── Commits, and a file's history (W3c) ──────────────────────────────────────────────────────

function CommitsView({ pid, st, go, refName, onCommit, about, repository }: {
  pid: string; st: RepoState; go: (s: Partial<RepoState>) => void; refName: string | null; onCommit: (sha: string) => void;
  about: RepoAbout | null; repository: string;
}) {
  const age = useAge();
  const [items, setItems] = useState<SizedCommit[]>([]);
  // One page cursor per folder read: a file, the app's own folders (This app), or the whole repo.
  const [skips, setSkips] = useState<Record<string, number | null>>({});
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [who, setWho] = useState("");
  const [words, setWords] = useState("");
  const [links, setLinks] = useState<Record<string, RepoLink>>({});
  const roots = about?.scope.scoped ? about.scope.roots : [];
  const appOnly = !st.path && roots.length > 0 && st.scope !== "repo";
  const reads = st.path ? [st.path] : appOnly ? roots : [""];
  const key = `${pid}:${st.repo ?? ""}:${refName ?? ""}:${reads.join("|")}`;
  const load = useCallback((first: boolean) => {
    setLoading(true); setErr(null);
    const todo = reads.filter((p) => first || skips[p] != null);
    return Promise.all(todo.map((p) => repoApi.commits(pid, st.repo, refName, p, first ? 0 : skips[p] ?? 0, 30).then((r) => [p, r] as const)))
      .then((got) => {
        setItems((was) => mergeCommits([first ? [] : was, ...got.map(([, r]) => r.items)]));
        setSkips((was) => ({ ...(first ? {} : was), ...Object.fromEntries(got.map(([p, r]) => [p, r.next_skip ?? null])) }));
      }).catch((e: unknown) => setErr(repoRefusal(e).sentence)).finally(() => setLoading(false));
  }, [key, skips]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setItems([]); setWho(""); void load(true); }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  // Where each commit came from (its change or PR, and the build), asked once per new sha.
  useEffect(() => {
    const ask = items.map((c) => c.sha).filter((s) => !(s in links)).slice(0, 100);
    if (!ask.length) return undefined;
    let alive = true;
    provenanceApi.links(pid, st.repo, ask, []).then((r) => {
      if (alive) setLinks((was) => ({ ...was, ...Object.fromEntries(ask.map((s) => [s, r.commits[s] ?? { change: null, run: null }])) }));
    }).catch(() => { if (alive) setLinks((was) => ({ ...was, ...Object.fromEntries(ask.map((s) => [s, { change: null, run: null }])) })); });
    return () => { alive = false; };
  }, [items]); // eslint-disable-line react-hooks/exhaustive-deps
  const next = reads.some((p) => skips[p] != null) ? 1 : null;
  const authors = useMemo(() => [...new Set(items.map((c) => c.author))].sort(), [items]);
  const shown = filterMessages(who ? items.filter((c) => c.author === who) : items, words);
  return (
    <div className="rp-commits" data-testid="rp-commits">
      <div className="rp-filters">
        {st.path ? (
          <span className="lr-tag rp-chip" data-testid="rp-path-chip" title="Only commits that touched this (follows renames)">
            <FileCode size={12} aria-hidden /><span className="cs-mono cs-ell">{st.path}</span>
            <button type="button" className="lr-icon" aria-label="Show the whole branch's history" title="Remove the file filter"
                    onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits" })} data-testid="rp-path-clear"><X size={11} aria-hidden /></button>
          </span>) : null}
        <label className="lr-goto rp-msg-find" title="Show the commits whose message holds these words (of the ones loaded)">
          <MagnifyingGlass size={13} aria-hidden />
          <input value={words} onChange={(e) => setWords(e.target.value)} placeholder="Search messages" aria-label="Search messages" data-testid="rp-msg-find" /></label>
        <AuthorPicker authors={authors} current={who} onPick={setWho} />
        {st.path ? <span className="cs-faint cs-small">follows renames</span> : null}
        {!st.path && roots.length ? (
          <span className="lr-seg" role="radiogroup" aria-label="Which commits" title={`This app: ${about?.scope.label ?? ""}`}>
            <button type="button" role="radio" aria-checked={appOnly} data-testid="rp-scope-app"
                    title={`Only commits that touch this app's own folders${about?.scope.label ? ` (${about.scope.label})` : ""}`}
                    onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits" })}><AppWindow size={13} aria-hidden />This app</button>
            <button type="button" role="radio" aria-checked={!appOnly} data-testid="rp-scope-repo"
                    title="Every commit in the repository, whichever app it touches"
                    onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits", scope: "repo" })}><FolderOpen size={13} aria-hidden />Whole repo</button>
          </span>) : null}
        {appOnly ? <span className="cs-faint cs-small cs-mono" data-testid="rp-scope-roots">{about?.scope.label}</span> : null}
      </div>
      {err ? <p className="cs-error" role="alert">{err}</p> : null}
      {byDay(shown).map((g) => (
        <section key={g.day} className="rp-day" aria-label={`Commits on ${g.day}`}>
          <h3 className="rp-day-h"><GitCommit size={13} aria-hidden />Commits on {g.day}</h3>
          <ul className="rp-clist">
            {g.items.map((c) => (
              <li key={c.sha} className="rp-crow rp-commit" data-testid="rp-commit">
                <span className="cs-initials rp-av" title={c.author} aria-hidden>{initials(c.author)}</span>
                <span className="rp-crow-t">
                  <button type="button" className="lr-link cs-ell rp-crow-m" onClick={() => onCommit(c.sha)} title={`${c.message}\n\nOpen this commit's diff`}
                          data-testid="rp-commit-open">{c.message}</button>
                  <span className="cs-faint cs-small">{c.author} committed {age(c.date)} ago{(c.parents?.length ?? 0) > 1 ? " · merge" : ""}</span>
                </span>
                {commitSize(c) ? (
                  <span className="rp-size cs-mono cs-small" data-testid="rp-commit-size"
                        title={`${st.path ? "Its change to this file" : "Its change"}: ${c.additions ?? 0} lines added, ${c.deletions ?? 0} removed${c.files ? ` in ${c.files} file${c.files === 1 ? "" : "s"}` : ""}`}>
                    <span className="cs-add">+{c.additions ?? 0}</span> <span className="cs-del">−{c.deletions ?? 0}</span></span>) : null}
                <ProvChips link={links[c.sha]} fallback={prFromMessage(pid, repository, c.message)} />
                <button type="button" className="lr-btn cs-mono" data-kind="ghost" onClick={() => onCommit(c.sha)} title="The commit's diff" data-testid="rp-commit-sha">{c.short}</button>
                <CopyButton value={c.sha} label="Copy the full sha" />
                <button type="button" className="lr-icon" aria-label={st.path ? `${st.path} at this commit` : "Browse the code at this commit"} title={st.path ? `${st.path} at this commit` : "Browse the code at this commit"}
                        onClick={() => go({ repo: st.repo, view: "code", ref: c.sha, path: st.path })} data-testid="rp-commit-browse"><Code size={13} aria-hidden /></button>
              </li>))}
          </ul>
        </section>))}
      {loading ? <div className="cs-loading" role="status" aria-label="Reading the commits"><i /><i /></div> : null}
      {!loading && !items.length && !err ? <p className="cs-empty">No commits{st.path ? " touch this file" : ""}.</p> : null}
      <div className="rp-more">
        {/* Said once the list has answered, never "0 commits" beside its own skeleton (R4-5). */}
        {loadedCountWords(shown.length, !loading || shown.length > 0, "commit") ? (
          <span className="cs-faint cs-small" data-testid="rp-commit-count">
            {loadedCountWords(shown.length, true, "commit")}{next != null ? " so far" : ""}</span>
        ) : null}
        {next != null ? <button type="button" className="lr-btn" onClick={() => void load(false)} disabled={loading} data-testid="rp-older"
                                title="Load the next page of older commits"><CaretDown size={13} aria-hidden />Older</button> : null}
      </div>
    </div>
  );
}

// ── Branches ─────────────────────────────────────────────────────────────────────────────────

function BranchesView({ refs, st, go, links }: {
  pid: string; refs: RepoRefsResponse; st: RepoState; go: (s: Partial<RepoState>) => void; links: Record<string, RepoLink>;
}) {
  const age = useAge();
  const main = refs.default_branch;
  const row = (name: string, date: string | null | undefined, msg: string, isTag: boolean, isDefault: boolean) => (
    <li key={`${isTag ? "t" : "b"}:${name}`} className="rp-crow" data-testid={isTag ? "rp-tag" : "rp-branch"}>
      {isTag ? <Tag size={14} aria-hidden /> : <GitBranch size={14} aria-hidden />}
      <span className="rp-crow-t">
        {(() => {
          const bw = branchWords(name, isTag ? null : links[name]?.run?.title);
          return (
            <button type="button" className={`lr-link cs-ell${bw.machine ? "" : " cs-mono"}`} onClick={() => go({ repo: st.repo, view: "code", ref: name })}
                    title={`Browse the code · ${bw.tip}`} data-testid="rp-branch-name">{bw.words}</button>);
        })()}
        <span className="cs-faint cs-small cs-ell" title={msg}>{msg} · {age(date)}</span>
      </span>
      {isDefault ? <span className="lr-tag" data-tone="green">default</span> : null}
      {!isTag ? <ProvChips link={links[name]} /> : null}
      <button type="button" className="lr-icon" onClick={() => go({ repo: st.repo, view: "commits", ref: name })} aria-label={`Commits on ${name}`} title="Commits"><GitCommit size={13} aria-hidden /></button>
      {main && name !== main ? <button type="button" className="lr-btn" data-kind="ghost" onClick={() => go({ repo: st.repo, view: "compare", base: main, head: name })}
                                       data-testid="rp-branch-compare" title={`What ${name} has that ${main} does not`}><ArrowsLeftRight size={13} aria-hidden />Compare</button> : null}
    </li>);
  return (
    <div className="rp-commits" data-testid="rp-branches">
      <h3 className="rp-day-h"><GitBranch size={13} aria-hidden />Branches {refs.branches.length}</h3>
      <ul className="rp-clist">{refs.branches.map((b) => row(b.name, b.date, b.message, false, !!b.default))}</ul>
      <h3 className="rp-day-h"><Tag size={13} aria-hidden />Tags {refs.tags.length}</h3>
      <ul className="rp-clist">{refs.tags.map((t) => row(t.name, t.date, t.message, true, false))}</ul>
      {!refs.tags.length ? <p className="cs-empty">No tags yet.</p> : null}
    </div>
  );
}

// ── Pull requests and local changes, from the project (provider-neutral) ────────────────────

type PrList = { prs: RepoPr[]; facts: RepoPulls | null; known: boolean; enriching: boolean; slow: number };

/** THE PULL REQUESTS LIST (walk N-1): ONE fast source of truth, enrichment optional.
 *  /repo/pulls answers the rows (change sets and the PRs BOSS builds opened) and their facts in
 *  one read of what BOSS records; the list and its counts draw from it at once. Slower reads only
 *  refine it, each merged as it lands and in parallel, never gating a row or a count: the local
 *  change sets' own list (it reconciles branches moved outside BOSS), and with `live`, each
 *  GitHub PR's live view (its title, state and branch on the host; seconds each). */
function usePrs(ctx: PxCtx, repo: string | null, opts: { live?: boolean } = {}): PrList {
  const pid = ctx.projectId;
  const [facts, setFacts] = useState<RepoPulls | null>(null);
  const [failed, setFailed] = useState(false);
  const [extra, setExtra] = useState<Record<string, RepoPr[]>>({});
  const [localDone, setLocalDone] = useState(false);
  const [live, setLive] = useState(0);
  const [slow, setSlow] = useState(0);
  const linked = useMemo(() => {
    const seen = new Map<string, number>();
    for (const w of ctx.work?.items ?? []) {
      for (const pr of [w.links.pr, w.links.merge_pr]) if (pr?.external_url && !seen.has(pr.external_url)) seen.set(pr.external_url, pr.number);
    }
    return [...seen.entries()];
  }, [ctx.work]);
  // The fast read: rows + facts.
  useEffect(() => {
    let alive = true;
    setFacts(null); setFailed(false); setExtra({}); setLocalDone(false);
    pullsApi.facts(pid, repo).then((r) => { if (alive) setFacts(r); }).catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [pid, repo]);
  const repository = facts?.repository ?? null;
  const settled = !!facts || failed;
  // The local change sets' own list: this repository's only (all of them when it is unknown).
  useEffect(() => {
    if (!settled) return undefined;
    let alive = true;
    const path = `/v1/projects/${encodeURIComponent(pid)}/local-changes`;
    shared(path, () => idGet<{ items: unknown[] }>(path))
      .then((r) => {
        if (!alive) return;
        const rows = (r.items ?? []).map((x) => prFromRow(x, changeViewPath(pid, Number((x as { number?: unknown }).number))))
          .filter((p): p is RepoPr => !!p && (!repository || !p.repository || p.repository.toLowerCase() === repository.toLowerCase()));
        setExtra((was) => ({ ...was, local: rows }));
      })
      .catch(() => undefined)
      .finally(() => { if (alive) setLocalDone(true); });
    return () => { alive = false; };
  }, [pid, settled, repository]);
  // Each GitHub PR's live view, in parallel, one row at a time as each lands.
  const liveKey = opts.live && settled ? `${repository ?? ""}|${linked.map(([u]) => u).join("|")}|${(facts?.items ?? []).filter((p) => p.source === "github" && p.state === "open").map((p) => p.href).join("|")}` : null;
  useEffect(() => {
    if (!liveKey) return undefined;
    let alive = true;
    const want = new Map<string, number>();
    const inRepo = (owner: string, name: string) => !repository || `${owner}/${name}`.toLowerCase() === repository.toLowerCase();
    for (const [url, n] of linked) {
      const m = /github\.com\/([^/]+)\/([^/]+)\/pull\/(\d+)/.exec(url);
      if (m && inRepo(m[1], m[2])) want.set(`${m[1]}/${m[2]}/${n || m[3]}`, Number(n || m[3]));
    }
    for (const p of facts?.items ?? []) {
      const m = p.source === "github" && p.state === "open" ? /^\/changes\/github\/([^/]+)\/([^/]+)\/(\d+)/.exec(p.href) : null;
      if (m) want.set(`${decodeURIComponent(m[1])}/${decodeURIComponent(m[2])}/${m[3]}`, Number(m[3]));
    }
    const asks = [...want.entries()].slice(0, 12);
    setLive(asks.length);
    setSlow(0);
    for (const [key, n] of asks) {
      const [owner, name] = key.split("/");
      const path = livePrPath(pid, owner, name, n);
      // BOUNDED (M-10): past LIVE_CHECK_MS the row keeps its last known state; a late answer
      // still refines it.
      const read = shared(path, () => idGet<unknown>(path));
      const land = (raw: unknown) => {
        if (!alive) return;
        const cs = parseChangeSet(raw);
        const row = prFromRow({ ...cs, number: cs.number || n }, changeHref(`https://github.com/${owner}/${name}/pull/${n}`), "github");
        if (row) setExtra((was) => ({ ...was, [key]: [row] }));
      };
      void withinDeadline(read).then((got) => {
        if (!alive) return;
        if (got === "slow") {
          setSlow((x) => x + 1);
          read.then((raw) => { land(raw); if (alive) setSlow((x) => Math.max(0, x - 1)); }, () => undefined);
        } else if (got !== "failed") land(got.value);
        setLive((x) => Math.max(0, x - 1));
      });
    }
    return () => { alive = false; setLive(0); setSlow(0); };
  }, [liveKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const prs = useMemo(() => mergePrs(facts?.items ?? [], ...Object.values(extra)), [facts, extra]);
  // Counts are known once the fast read answered (or, refused, once the change sets' list did):
  // never a 0 drawn while nothing is known.
  return { prs, facts, known: !!facts || (failed && localDone), enriching: live > 0, slow };
}

const CHECK_ICON: Record<PullChecks["state"], typeof CheckCircle> = { passing: CheckCircle, failing: XCircle, running: CircleNotch, none: MinusCircle };
const CHECK_TONE: Record<PullChecks["state"], string> = { passing: "green", failing: "red", running: "amber", none: "grey" };

/** W3d ②: a PR's checks, in a word with its icon; the sentence in the tooltip. */
function ChecksChip({ checks, testid }: { checks: PullChecks; testid?: string }) {
  const I = CHECK_ICON[checks.state];
  const word = { passing: "passing", failing: "failing", running: "running", none: "no checks" }[checks.state];
  return (
    <span className="lr-tag rp-checks" data-tone={CHECK_TONE[checks.state]} data-state={checks.state} title={checks.words} data-testid={testid}>
      <I size={11} weight={checks.state === "none" ? "regular" : "fill"} aria-hidden />{word}</span>);
}

const PR_STATE_ICON = { open: GitPullRequest, merged: GitMerge, closed: XCircle } as const;
const PR_STATE_TIP = { open: "Pull requests still open", merged: "Pull requests merged into their base", closed: "Pull requests closed without a merge" } as const;

function PullsView({ ctx, repo }: { ctx: PxCtx; repo: string | null }) {
  const age = useAge();
  // The rows, their counts and their facts (checks, agents, age: walk R-14) from one fast read;
  // the hosts' live views refine rows as they land (walk N-1).
  const { prs, facts, known, enriching, slow } = usePrs(ctx, repo, { live: true });
  const cue = liveCue(enriching ? 1 : 0, slow);
  const [state, setState] = useState<"open" | "merged" | "closed">("open");
  const n = prCounts(prs);
  const shown = prs.filter((p) => (state === "closed" ? p.state !== "open" && p.state !== "merged" : p.state === state));
  return (
    <div className="rp-commits" data-testid="rp-pulls">
      <div className="rp-filters">
        <span className="lr-seg" role="radiogroup" aria-label="Which pull requests">
          {(["open", "merged", "closed"] as const).map((s) => (
            <button key={s} type="button" role="radio" aria-checked={state === s} onClick={() => setState(s)} data-testid={`rp-pulls-${s}`}
                    title={PR_STATE_TIP[s]}>
              {React.createElement(PR_STATE_ICON[s], { size: 13, "aria-hidden": true })}
              {s[0].toUpperCase() + s.slice(1)} {known ? n[s] : <span className="cs-faint" aria-label="counting" title="Counting…">…</span>}</button>))}
        </span>
        {known && cue.kind ? (
          <span className="cs-faint cs-small rp-pulls-live" data-testid="rp-pulls-live" data-cue={cue.kind} title={cue.tip}>
            {cue.kind === "checking" ? <CircleNotch size={12} aria-hidden className="rp-spin" /> : <ClockCounterClockwise size={12} aria-hidden />}
            {cue.words}</span>) : null}
      </div>
      {!known ? <div className="cs-loading" role="status" aria-label="Reading the pull requests"><i /><i /></div> : null}
      <ul className="rp-clist">
        {shown.map((p) => {
          const f = factsFor(p, facts);
          const opened = p.created_at ?? f?.created_at ?? null;
          const head = branchWords(p.branch, f?.run?.title);
          return (
          <li key={p.href} className="rp-crow rp-pr" data-testid="rp-pr">
            <GitPullRequest size={14} aria-hidden />
            <span className="rp-crow-t">
              <a className="cs-ell" href={p.href} title="Open its review: conversation, checks, comments">{p.title} <span className="cs-faint">#{p.number}</span></a>
              <span className="cs-faint cs-small cs-ell">
                {p.branch ? (
                  <span data-testid="rp-pr-branch" title={`${head.tip} → ${p.base_branch ?? "the default branch"}`}>
                    <span className={head.machine ? undefined : "cs-mono"}>{head.words}</span> → {p.base_branch ? <span className="cs-mono">{p.base_branch}</span> : "the default branch"}</span>) : null}
                {opened && age(opened) ? <span data-testid="rp-pr-age" title={`Opened ${formatDateTime(opened)}`}>{p.branch ? " · " : ""}opened {age(opened)} ago</span> : null}
              </span>
            </span>
            {f ? <ChecksChip checks={f.checks} testid="rp-pr-checks" /> : null}
            {f?.agents.length ? (
              <span className="px-faces rp-pr-faces" data-testid="rp-pr-agents" role="img"
                    title={`Built by ${f.agents.map((a) => a.name).join(", ")}`} aria-label={`Agents: ${f.agents.map((a) => a.name).join(", ")}`}>
                {f.agents.slice(0, 3).map((a, i) => <Face key={`${a.role_key}-${i}`} agent={a} size={18} />)}</span>) : null}
            <span className="lr-tag" data-tone={p.state === "open" ? "green" : p.state === "merged" ? "violet" : "grey"}>{p.state}</span>
            {f?.run ? <a className="lr-icon" href={pxHref(f.run.href)} data-testid="rp-pr-build" aria-label="Open its build"
                         title={`The build that made it: ${f.run.title} (${f.run.status})`}><Hammer size={13} aria-hidden /></a> : null}
            <a className="lr-btn" data-kind="ghost" href={p.href} data-testid="rp-pr-review" title="The change page: conversation, checks, comments">
              <GitPullRequest size={13} aria-hidden />Review</a>
          </li>);
        })}
      </ul>
      {known && !shown.length ? <p className="cs-empty" data-testid="rp-pulls-none">No {state} pull requests{enriching ? " so far" : ""}.</p> : null}
    </div>
  );
}

// ── Compare: two refs, or one commit (W3d) ───────────────────────────────────────────────────

/** W3d-1: NO PR COVERS THIS COMPARE — "Open a PR" (repository:push), the repository host's own
 *  create (a change set on a local repository); then its review is one press away. Only a branch
 *  can be a PR's head: a tag or a commit says so instead. */
function OpenPull({ ctx, repo, base, head, canOpen }: { ctx: PxCtx; repo: string | null; base: string | null; head: string | null; canOpen: boolean }) {
  const [busy, setBusy] = useState(false);
  const [opened, setOpened] = useState<OpenedPull | null>(null);
  // An open PR for this head into ANOTHER base (409 pull_open_elsewhere): its link, never a refresh.
  const [elsewhere, setElsewhere] = useState<{ href: string; number: number } | null>(null);
  const [error, setError] = useState("");
  useEffect(() => { setOpened(null); setError(""); setElsewhere(null); }, [repo, base, head]);
  if (opened) {
    return <a className="lr-btn" data-kind="primary" href={pxHref(opened.href)} data-testid="rp-opened-pr" title="Its review: conversation, checks, comments">
      <GitPullRequest size={13} aria-hidden />Review PR #{opened.number}</a>;
  }
  if (!canOpen || !base || !head) {
    return <span className="cs-faint cs-small" data-testid="rp-no-pr" title="A PR's head is a branch; pick a branch to compare">No open PR for this compare</span>;
  }
  const open = async () => {
    setBusy(true); setError("");
    try { setOpened(await repoApi.openPull(ctx.projectId, repo, base, head)); }
    catch (e) {
      setError(repoRefusal(e).sentence);
      const b = e instanceof IdentityError ? (e.body ?? {}) as Record<string, unknown> : {};
      if (b.error === "pull_open_elsewhere" && typeof b.href === "string") setElsewhere({ href: b.href, number: Number(b.number) });
    }
    finally { setBusy(false); }
  };
  return (
    <>
      {error ? <span className="cs-error cs-small" role="alert" data-testid="rp-open-pr-error">{error}</span> : null}
      {elsewhere ? <a className="lr-btn" href={pxHref(elsewhere.href)} data-testid="rp-open-pr-elsewhere" title="The PR already open for this branch">
        <GitPullRequest size={13} aria-hidden />Review PR #{elsewhere.number}</a> : null}
      <GatedButton permission="repository:push" projectId={ctx.projectId} className="lr-btn" data-kind="primary" data-testid="rp-open-pr"
                   disabled={busy} title={`No open PR for this compare: open one from ${head} into ${base}`} onClick={() => void open()}>
        {busy ? <CircleNotch size={13} aria-hidden className="rp-spin" /> : <GitPullRequest size={13} aria-hidden />}{busy ? "Opening…" : "Open a PR"}</GatedButton>
    </>
  );
}

function CompareView({ ctx, refs, st, go, onCommit }: {
  ctx: PxCtx; refs: RepoRefsResponse; st: RepoState; go: (s: Partial<RepoState>, mode?: "push" | "replace") => void; onCommit: (sha: string) => void;
}) {
  const age = useAge();
  const pid = ctx.projectId;
  // One commit (G4): base = its parent.
  const parent = useRead<string | null>(st.sha ? `parent:${pid}:${st.repo ?? ""}:${st.sha}` : null, () => parentOf(pid, st.repo, st.sha!));
  const { prs, facts: prFacts, known: prsKnown } = usePrs(ctx, st.repo);
  // The default head waits for the PR list (R5-6: never a merged PR's branch while one is open).
  const dflt = defaultCompare(refs, null, prsKnown ? prs : null);
  const pickingDefault = !st.sha && !st.head && !prsKnown && !!dflt;
  // The first commit has no parent: it is compared with the empty tree, so its diff is every
  // file it added (GitHub's view of a root commit), never "nothing to compare with".
  const root = !!st.sha && parent.data === null && !parent.loading && !parent.error;
  const b = st.sha ? (root ? EMPTY_TREE : parent.data ?? null) : st.base ?? dflt?.base ?? refs.default_branch ?? null;
  const h = st.sha ? st.sha : st.head ?? (pickingDefault ? null : dflt?.head ?? null);
  const cmp = useRead<RepoCompareResponse>(b && h ? `cmp:${pid}:${st.repo ?? ""}:${b}:${h}` : null, () => repoApi.compare(pid, st.repo, b!, h!));
  const [picked, setLayout] = useLayoutPref();
  const narrow = useNarrow();
  const layout = shownLayout(picked, narrow);
  const d = cmp.data;
  // The file this commit was opened from: open and scrolled to (walk R-6).
  const focus = useMemo(() => (st.sha && st.path && d?.files.some((f) => f.path === st.path) ? { path: st.path, n: 1 } : null), [st.sha, st.path, d]);
  const files = useMemo(() => (d ? changedFiles(d.files.map((f) => ({ path: f.path, status: f.status, additions: f.additions, deletions: f.deletions })),
    parseUnifiedDiff(d.diff)) : []), [d]);
  const sum = totals(files);
  const pr = b && h ? prForCompare(prs, b, h, d?.head_sha) : null;
  const merged = !pr && b && h ? mergedPrFor(prs, b, h, d?.head_sha) : null;
  const cs = useMemo(() => parseChangeSet({ repository: refs.repository.full_name }), [refs.repository.full_name]);
  const at = useMemo(() => ({ projectId: pid, number: 0 }), [pid]);
  const pick = (which: "base" | "head", v: string) => go({ repo: st.repo, view: "compare", base: which === "base" ? v : b, head: which === "head" ? v : h });
  // The same picker as the bar's (find-as-you-type, branches and tags, BOSS chips), never a
  // native select (walk R-10).
  const refSelect = (which: "base" | "head", value: string | null) => (
    <RefPicker refs={refs} current={value} links={{}} onPick={(v) => pick(which, v)} testid={`rp-cmp-${which}`}
               label={which === "base" ? "base" : "compare"}
               tip={which === "base" ? "Base: what it is compared against" : "Compare: what it brings"} />);
  const toolbar = (
    <div className="gr-cmp rp-cmpbar" role="toolbar" aria-label="What the diff shows" data-testid="rp-cmp-bar">
      {st.sha ? (
        <span className="rp-onecommit" data-testid="rp-onecommit"><GitCommit size={14} aria-hidden />
          <b className="cs-ell">{d?.commits[0]?.message ?? "Commit"}</b><code className="cs-chip">{st.sha.slice(0, 7)}</code>
          {b && b !== EMPTY_TREE ? <button type="button" className="lr-link cs-small" onClick={() => onCommit(b)} data-testid="rp-parent" title="The parent commit's own diff">parent <code>{b.slice(0, 7)}</code></button> : null}
          {root ? <span className="lr-tag" data-tone="grey" data-testid="rp-root-commit" title="The repository's first commit: every file it added">first commit</span> : null}
          <button type="button" className="lr-icon" onClick={() => go({ repo: st.repo, view: "code", ref: st.sha!, path: st.path })} data-testid="rp-onecommit-browse"
                  aria-label={st.path ? `${st.path} at this commit` : "Browse the code at this commit"}
                  title={st.path ? `${st.path} at this commit` : "Browse the code at this commit"}><Code size={13} aria-hidden /></button>
        </span>) : (
        <>
          {refSelect("base", b)}
          <button type="button" className="lr-icon" aria-label="Swap base and compare" title="Swap" data-testid="rp-cmp-swap"
                  onClick={() => go({ repo: st.repo, view: "compare", base: h, head: b })}><ArrowsLeftRight size={13} aria-hidden /></button>
          {refSelect("head", h)}
        </>)}
      {d ? <span className="cs-small" data-testid="rp-cmp-sum">{st.sha ? "" : `${d.ahead} ahead · ${d.behind} behind · `}{sum.files} file{sum.files === 1 ? "" : "s"}{" "}
        <span className="cs-add">+{sum.additions}</span> <span className="cs-del">−{sum.deletions}</span></span> : null}
      <span className="cs-spacer" />
      {!st.sha && d ? (pr ? <a className="lr-btn" data-kind="primary" href={pr.href} data-testid="rp-review-pr" title="Its review: conversation, checks, comments">
        <GitPullRequest size={13} aria-hidden />Review PR #{pr.number}</a>
        // MERGED ALREADY (R5-6): the PR that carried it, never "Open a PR" for a duplicate.
        : merged ? <a className="lr-tag" data-tone="violet" href={merged.href} data-testid="rp-merged-pr"
                      title={`This branch's work already merged in PR #${merged.number}: ${merged.title}`}>
            <GitMerge size={12} aria-hidden /> Merged in PR #{merged.number}</a>
        // OPEN A PR ONLY ONCE THE PR LIST HAS ANSWERED (#503 review): while it loads, or when it
        // failed, "no PR found" is not known, so nothing is offered.
        : !prFacts ? <span className="cs-faint cs-small" data-testid="rp-pr-checking" title="Reading this repository's pull requests">Checking for an open PR…</span>
        : <OpenPull ctx={ctx} repo={st.repo} base={b} head={h} canOpen={!!h && !!b && h !== b && refs.branches.some((x) => x.name === h)} />) : null}
      {/* At 768 px and under the diff is unified (walk R-5): no Split to pick there. */}
      {narrow ? null : <LayoutToggle layout={picked} setLayout={setLayout} />}
      <FullScreenButton />
    </div>);
  return (
    <div className="rp-compare" data-testid="rp-compare">
      {!st.sha && !dflt && !st.base && !st.head ? <p className="cs-empty" data-testid="rp-cmp-one">This repository has one branch. Pick a tag or a commit to compare.</p> : null}
      {parent.error ? <p className="cs-error" role="alert">{parent.error}</p> : null}
      {cmp.error ? <p className="cs-error" role="alert" data-testid="rp-cmp-error">{cmp.error}</p> : null}
      {d && !st.sha && d.commits.length ? (
        <details className="rp-cmp-commits" open={d.commits.length <= 5}>
          <summary className="cs-small"><GitCommit size={12} aria-hidden /> {d.commits.length}{d.commits_truncated ? "+" : ""} commit{d.commits.length === 1 ? "" : "s"}</summary>
          <ul className="rp-clist">{d.commits.map((c) => (
            <li key={c.sha} className="rp-crow" data-testid="rp-cmp-commit">
              <button type="button" className="lr-link cs-mono" onClick={() => onCommit(c.sha)} title="This commit alone">{c.short}</button>
              <span className="cs-ell" title={c.message}>{c.message}</span><span className="cs-faint cs-small">{c.author} · {age(c.date)}</span>
            </li>))}</ul>
        </details>) : null}
      {d && (d.diff_truncated || d.files_truncated) ? <p className="cs-faint cs-small" data-testid="rp-cmp-cut">The diff is long; BOSS shows its first part.</p> : null}
      {cmp.loading || pickingDefault ? <>{toolbar}<div className="cs-loading" role="status" aria-label={pickingDefault ? "Picking the branch to compare" : "Comparing"} data-testid={pickingDefault ? "rp-cmp-picking" : undefined}><i /><i /></div></> : null}
      {d ? <DiffBrowser cs={cs} at={at} files={files} diff={d.diff} inline={new Map()} layout={layout} toolbar={toolbar} allowAll={false} focus={focus}
                        emptyWords={b === h ? "Base and compare are the same." : "No file changes."}
                        onViewFile={(p) => go({ repo: st.repo, view: "code", ref: h, path: p })} /> : !cmp.loading && !pickingDefault ? toolbar : null}
    </div>
  );
}

export { repoCommitHref, repoHref };
