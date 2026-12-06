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
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowsLeftRight, CaretDown, ClockCounterClockwise, Code, FileCode, FolderOpen, GitBranch, GitCommit,
  GitPullRequest, MagnifyingGlass, PencilSimple, Tag, UserList, X,
} from "@phosphor-icons/react";
import type {
  RepoBlameResponse, RepoCommit, RepoCommitsResponse, RepoCompareResponse, RepoFileResponse, RepoRefsResponse, RepoSearchResponse, RepoTreeResponse,
} from "@boss/api-client";

import { useAreaKeydown } from "../../../lib/area-keys";
import { idGet } from "../../../lib/identity/api";
import { colourise, type Tok } from "../../../lib/local-review";
import { changedFiles, totals } from "../../../lib/change-review";
import { parseUnifiedDiff } from "../../../lib/diff-view";
import { changeHref, changeViewPath, parseChangeSet } from "../../../lib/repo-links";
import { writePxUrl } from "../../../lib/project-experience";
import { Breadcrumb, FileTree, GoToFile } from "../../changes/[projectId]/[number]/file-tree";
import { DiffBrowser, LayoutToggle, useLayoutPref } from "../../changes/[projectId]/[number]/review-panes";
import { DockPane, FullScreenButton, ReviewLayoutProvider, useReviewLayout } from "../../changes/[projectId]/[number]/review-dock";
import { CopyButton } from "../../changes/[projectId]/[number]/local-review";
import type { PxCtx } from "../project-page";
import "../../changes/[projectId]/[number]/change-set.css";
import "./repo.css";
import {
  ageBucket, ageWords, byDay, byFile, defaultCompare, filterRefs, initials, parentOf, prCounts, prForCompare, prFromRow, readmeOf,
  readRepoState, repoApi, repoCommitHref, repoHref, repoPatch, repoRefusal, sizeWords, type RepoPr, type RepoState,
  type RepoView,
} from "./repo-state";

const VIEWS: { key: RepoView; label: string; icon: typeof Code; tip: string }[] = [
  { key: "code", label: "Code", icon: Code, tip: "Files at any branch or tag" },
  { key: "commits", label: "Commits", icon: GitCommit, tip: "The branch's history, or one file's" },
  { key: "branches", label: "Branches", icon: GitBranch, tip: "Branches and tags" },
  { key: "compare", label: "Compare", icon: ArrowsLeftRight, tip: "Two refs, or one commit, as a diff" },
  { key: "pulls", label: "Pull requests", icon: GitPullRequest, tip: "This project's pull requests and changes" },
];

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
    writePxUrl(repoPatch(s), mode);
    setSt(readRepoState(window.location.search));
  }, []);
  return [st, go];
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
  return (
    <ReviewLayoutProvider page="project-repo">
      <RepoInner ctx={ctx} fallback={fallback} />
    </ReviewLayoutProvider>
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
        <button type="button" className="px-btn" onClick={refs.reload} data-testid="rp-retry">Try again</button>
      </section>
    );
  }
  if (!refs.data) return <section className="px-card rp" aria-label="Repository"><div className="cs-loading" role="status" aria-label="Reading the repository"><i /><i /></div></section>;
  const r = refs.data;
  const nav = (view: RepoView, extra: Partial<RepoState> = {}) => go({ repo: st.repo, ref: st.ref, view, ...extra });
  const openCommit = (sha: string) => go({ repo: st.repo, view: "compare", sha });
  return (
    <section className="rp" aria-label="Repository" data-testid="rp" data-view={st.view}>
      <div className="rp-bar" role="toolbar" aria-label="Repository">
        {r.repositories.length > 1 ? (
          <label className="rp-repo" title="Which repository of this project">
            <FolderOpen size={14} aria-hidden />
            <select className="gr-select" aria-label="Repository" data-testid="rp-repo" value={st.repo ?? r.repository.id ?? r.repository.full_name}
                    onChange={(e) => go({ view: st.view === "blame" ? "code" : st.view, repo: e.target.value })}>
              {r.repositories.map((x) => <option key={x.id ?? x.full_name} value={x.id ?? x.full_name}>{x.full_name}{x.role ? ` · ${x.role}` : ""}</option>)}
            </select>
          </label>) : <span className="rp-name cs-mono" data-testid="rp-name" title={r.repository.full_name}>{r.repository.full_name.split("/").pop()}</span>}
        {st.view !== "compare" && st.view !== "pulls" ? (
          <RefPicker refs={r} current={ref} onPick={(name) => go({ ...st, view: st.view === "branches" ? "code" : st.view, ref: name === r.default_branch ? null : name })} />) : null}
        {r.stale ? <span className="lr-tag" data-tone="amber" title="The host did not answer; this is the last copy BOSS read" data-testid="rp-stale">last copy</span> : null}
        <nav className="px-seg rp-views" aria-label="Repo views">
          {VIEWS.map((v) => {
            const I = v.icon;
            const on = st.view === v.key || (v.key === "code" && (st.view === "blame" || st.view === "search"));
            return (
              <button key={v.key} type="button" aria-pressed={on} title={v.tip} data-testid={`rp-view-${v.key}`}
                      onClick={() => (v.key === "compare" ? go({ repo: st.repo, view: "compare", ...(defaultCompare(r) ?? {}) })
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
            <GoToFile paths={paths} onPick={(p) => go({ repo: st.repo, ref: st.ref, view: "code", path: p })} placeholder="Go to file  T" testid="rp-goto" />
          </div>) : null}
      </div>
      {st.view === "code" || st.view === "blame"
        ? <CodeView ctx={ctx} st={st} go={go} refName={ref} tree={tree} paths={paths} onCommit={openCommit} />
        : st.view === "commits" ? <CommitsView pid={pid} st={st} go={go} refName={ref} onCommit={openCommit} />
        : st.view === "branches" ? <BranchesView pid={pid} refs={r} st={st} go={go} />
        : st.view === "compare" ? <CompareView ctx={ctx} refs={r} st={st} go={go} onCommit={openCommit} />
        : st.view === "search" ? <SearchView pid={pid} st={st} go={go} refName={ref} />
        : <PullsView ctx={ctx} />}
    </section>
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
              <span className="cs-faint">{m.line}</span><span className="cs-ell">{m.text}</span></li>))}</ul>
        </section>))}
      {hits.data && !groups.length ? <p className="cs-empty">Nothing matches at {refName ?? "this ref"}.</p> : null}
    </div>
  );
}

// ── the branch and tag picker (W3a ①) ───────────────────────────────────────────────────────

function RefPicker({ refs, current, onPick }: { refs: RepoRefsResponse; current: string | null; onPick: (name: string) => void }) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<"branches" | "tags">("branches");
  const [q, setQ] = useState("");
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return undefined;
    const off = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setOpen(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", off);
    document.addEventListener("keydown", esc);
    return () => { document.removeEventListener("mousedown", off); document.removeEventListener("keydown", esc); };
  }, [open]);
  const list = filterRefs(kind === "branches" ? refs.branches : refs.tags, q);
  const isTag = refs.tags.some((t) => t.name === current);
  const isSha = !!current && !refs.branches.some((b) => b.name === current) && !isTag;
  const label = isSha ? current!.slice(0, 7) : current ?? "—";
  return (
    <div className="rp-ref" ref={box}>
      <button type="button" className="lr-btn" data-kind="ghost" aria-expanded={open} aria-haspopup="dialog" data-testid="rp-ref"
              title={`Switch branch or tag · ${refs.branches.length} branches, ${refs.tags.length} tags`} onClick={() => setOpen((v) => !v)}>
        {isTag ? <Tag size={13} aria-hidden /> : isSha ? <GitCommit size={13} aria-hidden /> : <GitBranch size={13} aria-hidden />}
        <span className="cs-mono rp-ref-n" data-testid="rp-ref-name">{label}</span><CaretDown size={11} aria-hidden /></button>
      {open ? (
        <div className="gr-pop rp-refpop" role="dialog" aria-label="Switch branch or tag" data-testid="rp-refpop">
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
                <button type="button" onClick={() => { setOpen(false); setQ(""); onPick(x.name); }} data-testid="rp-ref-item" title={x.message || x.name}>
                  <span className="cs-mono cs-ell">{x.name}</span>
                  {x.default ? <span className="lr-tag" data-tone="green">default</span> : null}
                  <span className="cs-spacer" /><span className="cs-faint cs-small">{ageWords(x.date)}</span>
                </button>
              </li>))}
            {!list.length ? <li className="cs-empty">Nothing matches.</li> : null}
          </ul>
        </div>) : null}
    </div>
  );
}

// ── Code and Blame (W3a, W3b) ────────────────────────────────────────────────────────────────

function CodeView({ ctx, st, go, refName, tree, paths, onCommit }: {
  ctx: PxCtx; st: RepoState; go: (s: Partial<RepoState>, mode?: "push" | "replace") => void; refName: string | null;
  tree: Read<RepoTreeResponse>; paths: string[]; onCommit: (sha: string) => void;
}) {
  const { layout, picked } = useReviewLayout();
  const isFile = !!st.path && paths.includes(st.path);
  const folder = isFile ? "" : st.path;
  const shown = isFile ? st.path : readmeOf(paths, folder);
  const [reveal, setReveal] = useState<{ path: string; n: number } | null>(null);
  const latest = useRead<RepoCommitsResponse>(`latest:${ctx.projectId}:${st.repo ?? ""}:${refName ?? ""}:${st.path}`,
    () => repoApi.commits(ctx.projectId, st.repo, refName, st.path, 0, 1));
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
          <FileTree files={files} current={shown} onPick={open} testid="rp-tree-file" reveal={reveal} width={layout.treeW} />
          {tree.data?.truncated ? <p className="cs-faint cs-small" data-testid="rp-tree-cut">The first {files.length} files; Go to file finds the rest by name.</p> : null}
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
            <span className="cs-faint cs-small">{ageWords(c.date)}</span>
            <button type="button" className="lr-link" onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits", path: st.path })}
                    data-testid="rp-latest-history" title={st.path ? "Commits that touched this" : "The branch's commits"}>
              <ClockCounterClockwise size={12} aria-hidden />History</button>
          </div>) : null}
        {!isFile && st.path ? (
          <div className="lr-file-h"><FolderOpen size={14} aria-hidden />
            <span className="gr-crumb-w"><Breadcrumb path={`${st.path}/`} onFolder={(f) => open(f)} /></span></div>) : null}
        {shown ? <FileOrBlame ctx={ctx} st={st} go={go} refName={refName} path={shown} blame={st.view === "blame"} readme={!isFile}
                              onFolder={(f) => { setReveal({ path: f, n: Date.now() }); }} onCommit={onCommit} />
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
      {!blame && f && f.text != null ? <FileBody text={f.text} toks={toks} label={`${path} at ${refName ?? ""}`} /> : null}
      {blame && bl.data ? <BlameBody b={bl.data} onCommit={onCommit} onBefore={(sha) => go({ repo: st.repo, view: "blame", ref: sha, path })} /> : null}
    </div>
  );
}

function FileBody({ text, toks, label }: { text: string; toks: Tok[][] | null; label: string }) {
  const lines = useMemo(() => text.replace(/\n$/, "").split("\n"), [text]);
  return (
    <div className="cs-diff lr-filebody" role="region" aria-label={label} tabIndex={0} data-testid="rp-file-body">
      <table><tbody>
        {lines.map((t, i) => (
          <tr key={i} className="cs-ln" id={`L${i + 1}`}>
            <td className="cs-no">{i + 1}</td>
            <td className="cs-code">{toks?.[i] ? toks[i].map((k, ki) => (
              <span key={ki} className="lr-tok" style={{ ["--tk-light" as string]: k.light, ["--tk-dark" as string]: k.dark ?? k.light } as React.CSSProperties}>{k.content}</span>)) : t}</td>
          </tr>))}
      </tbody></table>
    </div>
  );
}

function BlameBody({ b, onCommit, onBefore }: { b: RepoBlameResponse; onCommit: (sha: string) => void; onBefore: (sha: string) => void }) {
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
                  <span className="cs-faint cs-small rp-hide-phone">{ageWords(c.date)}</span>
                  {!c.boundary ? <button type="button" className="lr-icon" onClick={() => onBefore(`${l.sha}`)} data-testid="rp-blame-at"
                                         title="Blame at this commit" aria-label="Blame at this commit"><ClockCounterClockwise size={12} aria-hidden /></button> : null}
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

function CommitsView({ pid, st, go, refName, onCommit }: {
  pid: string; st: RepoState; go: (s: Partial<RepoState>) => void; refName: string | null; onCommit: (sha: string) => void;
}) {
  const [items, setItems] = useState<RepoCommit[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [who, setWho] = useState("");
  const key = `${pid}:${st.repo ?? ""}:${refName ?? ""}:${st.path}`;
  const load = useCallback((skip: number) => {
    setLoading(true); setErr(null);
    return repoApi.commits(pid, st.repo, refName, st.path, skip, 30).then((r) => {
      setItems((was) => (skip ? [...was, ...r.items] : r.items)); setNext(r.next_skip ?? null);
    }).catch((e: unknown) => setErr(repoRefusal(e).sentence)).finally(() => setLoading(false));
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setItems([]); setWho(""); void load(0); }, [load]);
  const authors = useMemo(() => [...new Set(items.map((c) => c.author))].sort(), [items]);
  const shown = who ? items.filter((c) => c.author === who) : items;
  return (
    <div className="rp-commits" data-testid="rp-commits">
      <div className="rp-filters">
        {st.path ? (
          <span className="lr-tag rp-chip" data-testid="rp-path-chip" title="Only commits that touched this (follows renames)">
            <FileCode size={12} aria-hidden /><span className="cs-mono cs-ell">{st.path}</span>
            <button type="button" className="lr-icon" aria-label="Show the whole branch's history" title="Remove the file filter"
                    onClick={() => go({ repo: st.repo, ref: st.ref, view: "commits" })} data-testid="rp-path-clear"><X size={11} aria-hidden /></button>
          </span>) : null}
        <select className="gr-select" aria-label="Author" value={who} onChange={(e) => setWho(e.target.value)} data-testid="rp-author">
          <option value="">Anyone</option>
          {authors.map((a) => <option key={a} value={a}>{a}</option>)}
        </select>
        {st.path ? <span className="cs-faint cs-small">follows renames</span> : null}
      </div>
      {err ? <p className="cs-error" role="alert">{err}</p> : null}
      {byDay(shown).map((g) => (
        <section key={g.day} className="rp-day" aria-label={`Commits on ${g.day}`}>
          <h3 className="rp-day-h"><GitCommit size={13} aria-hidden />Commits on {g.day}</h3>
          <ul className="rp-clist">
            {g.items.map((c) => (
              <li key={c.sha} className="rp-crow" data-testid="rp-commit">
                <span className="cs-initials rp-av" title={c.author} aria-hidden>{initials(c.author)}</span>
                <span className="rp-crow-t">
                  <button type="button" className="lr-link cs-ell rp-crow-m" onClick={() => onCommit(c.sha)} title="Open this commit's diff"
                          data-testid="rp-commit-open">{c.message}</button>
                  <span className="cs-faint cs-small">{c.author} committed {ageWords(c.date)} ago{(c.parents?.length ?? 0) > 1 ? " · merge" : ""}</span>
                </span>
                <button type="button" className="lr-btn cs-mono" data-kind="ghost" onClick={() => onCommit(c.sha)} title="The commit's diff" data-testid="rp-commit-sha">{c.short}</button>
                <CopyButton value={c.sha} label="Copy the full sha" />
                <button type="button" className="lr-icon" aria-label="Browse the code at this commit" title="Browse the code at this commit"
                        onClick={() => go({ repo: st.repo, view: "code", ref: c.sha, path: "" })} data-testid="rp-commit-browse"><Code size={13} aria-hidden /></button>
              </li>))}
          </ul>
        </section>))}
      {loading ? <div className="cs-loading" role="status" aria-label="Reading the commits"><i /><i /></div> : null}
      {!loading && !items.length && !err ? <p className="cs-empty">No commits{st.path ? " touch this file" : ""}.</p> : null}
      <div className="rp-more">
        <span className="cs-faint cs-small" data-testid="rp-commit-count">{shown.length} commit{shown.length === 1 ? "" : "s"}{next != null ? " so far" : ""}</span>
        {next != null ? <button type="button" className="lr-btn" onClick={() => void load(next)} disabled={loading} data-testid="rp-older">Older</button> : null}
      </div>
    </div>
  );
}

// ── Branches ─────────────────────────────────────────────────────────────────────────────────

function BranchesView({ refs, st, go }: { pid: string; refs: RepoRefsResponse; st: RepoState; go: (s: Partial<RepoState>) => void }) {
  const main = refs.default_branch;
  const row = (name: string, date: string | null | undefined, msg: string, isTag: boolean, isDefault: boolean) => (
    <li key={`${isTag ? "t" : "b"}:${name}`} className="rp-crow" data-testid={isTag ? "rp-tag" : "rp-branch"}>
      {isTag ? <Tag size={14} aria-hidden /> : <GitBranch size={14} aria-hidden />}
      <span className="rp-crow-t">
        <button type="button" className="lr-link cs-mono cs-ell" onClick={() => go({ repo: st.repo, view: "code", ref: name })} title="Browse the code">{name}</button>
        <span className="cs-faint cs-small cs-ell" title={msg}>{msg} · {ageWords(date)}</span>
      </span>
      {isDefault ? <span className="lr-tag" data-tone="green">default</span> : null}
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

function usePrs(ctx: PxCtx): { prs: RepoPr[]; loading: boolean } {
  const [prs, setPrs] = useState<RepoPr[]>([]);
  const [loading, setLoading] = useState(true);
  const linked = useMemo(() => {
    const seen = new Map<string, number>();
    for (const w of ctx.work?.items ?? []) {
      for (const pr of [w.links.pr, w.links.merge_pr]) if (pr?.external_url && !seen.has(pr.external_url)) seen.set(pr.external_url, pr.number);
    }
    return [...seen.entries()].slice(0, 12);
  }, [ctx.work]);
  const key = linked.map(([u]) => u).join("|");
  useEffect(() => {
    let alive = true;
    setLoading(true);
    const pid = ctx.projectId;
    const local = idGet<{ items: unknown[] }>(`/v1/projects/${encodeURIComponent(pid)}/local-changes`)
      .then((r) => (r.items ?? []).map((x) => prFromRow(x, changeViewPath(pid, Number((x as { number?: unknown }).number)))))
      .catch(() => [] as (RepoPr | null)[]);
    // A PR linked from the project's work that is not a local change: its change page's own view
    // names its branch, base and state.
    const remote = Promise.all(linked.map(([url, n]) => {
      const href = changeHref(url);
      const m = /github\.com\/([^/]+)\/([^/]+)\/pull\/(\d+)/.exec(url);
      if (!m) return Promise.resolve(null);
      return idGet<unknown>(`/v1/projects/${encodeURIComponent(pid)}/github-changes/${encodeURIComponent(m[1])}/${encodeURIComponent(m[2])}/${n || m[3]}`)
        .then((raw) => { const cs = parseChangeSet(raw); return prFromRow({ ...cs, number: cs.number || n }, href); })
        .catch(() => null);
    }));
    void Promise.all([local, remote]).then(([a, b]) => {
      if (!alive) return;
      const all = [...a, ...b].filter((x): x is RepoPr => !!x);
      const seen = new Set<string>();
      setPrs(all.filter((p) => (seen.has(p.href) ? false : (seen.add(p.href), true))).sort((x, y) => y.number - x.number));
      setLoading(false);
    });
    return () => { alive = false; };
  }, [ctx.projectId, key]); // eslint-disable-line react-hooks/exhaustive-deps
  return { prs, loading };
}

function PullsView({ ctx }: { ctx: PxCtx }) {
  const { prs, loading } = usePrs(ctx);
  const [state, setState] = useState<"open" | "merged" | "closed">("open");
  const n = prCounts(prs);
  const shown = prs.filter((p) => (state === "closed" ? p.state !== "open" && p.state !== "merged" : p.state === state));
  return (
    <div className="rp-commits" data-testid="rp-pulls">
      <div className="rp-filters">
        <span className="lr-seg" role="radiogroup" aria-label="Which pull requests">
          {(["open", "merged", "closed"] as const).map((s) => (
            <button key={s} type="button" role="radio" aria-checked={state === s} onClick={() => setState(s)} data-testid={`rp-pulls-${s}`}>
              {s[0].toUpperCase() + s.slice(1)} {n[s]}</button>))}
        </span>
      </div>
      {loading ? <div className="cs-loading" role="status" aria-label="Reading the pull requests"><i /><i /></div> : null}
      <ul className="rp-clist">
        {shown.map((p) => (
          <li key={p.href} className="rp-crow" data-testid="rp-pr">
            <GitPullRequest size={14} aria-hidden />
            <span className="rp-crow-t">
              <a className="cs-ell" href={p.href} title="Open its review: conversation, checks, comments">{p.title} <span className="cs-faint">#{p.number}</span></a>
              <span className="cs-faint cs-small cs-ell">{p.branch ? <><span className="cs-mono">{p.branch}</span> → <span className="cs-mono">{p.base_branch ?? "default"}</span></> : null}</span>
            </span>
            <span className="lr-tag" data-tone={p.state === "open" ? "green" : p.state === "merged" ? "violet" : "grey"}>{p.state}</span>
            <a className="lr-btn" data-kind="ghost" href={p.href} data-testid="rp-pr-review" title="The change page">Review</a>
          </li>))}
      </ul>
      {!loading && !shown.length ? <p className="cs-empty" data-testid="rp-pulls-none">No {state} pull requests.</p> : null}
    </div>
  );
}

// ── Compare: two refs, or one commit (W3d) ───────────────────────────────────────────────────

function CompareView({ ctx, refs, st, go, onCommit }: {
  ctx: PxCtx; refs: RepoRefsResponse; st: RepoState; go: (s: Partial<RepoState>, mode?: "push" | "replace") => void; onCommit: (sha: string) => void;
}) {
  const pid = ctx.projectId;
  // One commit (G4): base = its parent.
  const parent = useRead<string | null>(st.sha ? `parent:${pid}:${st.repo ?? ""}:${st.sha}` : null, () => parentOf(pid, st.repo, st.sha!));
  const dflt = defaultCompare(refs);
  const b = st.sha ? parent.data ?? null : st.base ?? dflt?.base ?? refs.default_branch ?? null;
  const h = st.sha ? st.sha : st.head ?? dflt?.head ?? null;
  const cmp = useRead<RepoCompareResponse>(b && h ? `cmp:${pid}:${st.repo ?? ""}:${b}:${h}` : null, () => repoApi.compare(pid, st.repo, b!, h!));
  const { prs } = usePrs(ctx);
  const [layout, setLayout] = useLayoutPref();
  const d = cmp.data;
  const files = useMemo(() => (d ? changedFiles(d.files.map((f) => ({ path: f.path, status: f.status, additions: f.additions, deletions: f.deletions })),
    parseUnifiedDiff(d.diff)) : []), [d]);
  const sum = totals(files);
  const pr = b && h ? prForCompare(prs, b, h, d?.head_sha) : null;
  const cs = useMemo(() => parseChangeSet({ repository: refs.repository.full_name }), [refs.repository.full_name]);
  const at = useMemo(() => ({ projectId: pid, number: 0 }), [pid]);
  const names = [...refs.branches.map((x) => x.name), ...refs.tags.map((x) => x.name)];
  const pick = (which: "base" | "head", v: string) => go({ repo: st.repo, view: "compare", base: which === "base" ? v : b, head: which === "head" ? v : h });
  const refSelect = (which: "base" | "head", value: string | null) => (
    <label className="rp-cmp-l" title={which === "base" ? "What it is compared against" : "What it brings"}>
      <span className="cs-faint cs-small">{which === "base" ? "base" : "compare"}</span>
      <select className="gr-select cs-mono" aria-label={which === "base" ? "Base" : "Compare"} value={value ?? ""} data-testid={`rp-cmp-${which}`}
              onChange={(e) => pick(which, e.target.value)}>
        {value && !names.includes(value) ? <option value={value}>{value.slice(0, 12)}</option> : null}
        {!value ? <option value="">Pick…</option> : null}
        {names.map((x) => <option key={x} value={x}>{x}</option>)}
      </select>
    </label>);
  const toolbar = (
    <div className="gr-cmp rp-cmp" role="toolbar" aria-label="What the diff shows" data-testid="rp-cmp-bar">
      {st.sha ? (
        <span className="rp-onecommit" data-testid="rp-onecommit"><GitCommit size={14} aria-hidden />
          <b className="cs-ell">{d?.commits[0]?.message ?? "Commit"}</b><code className="cs-chip">{st.sha.slice(0, 7)}</code>
          {b ? <button type="button" className="lr-link cs-small" onClick={() => onCommit(b)} data-testid="rp-parent" title="The parent commit's own diff">parent <code>{b.slice(0, 7)}</code></button> : null}
          <button type="button" className="lr-icon" onClick={() => go({ repo: st.repo, view: "code", ref: st.sha!, path: "" })}
                  aria-label="Browse the code at this commit" title="Browse the code at this commit"><Code size={13} aria-hidden /></button>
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
        : <span className="cs-faint cs-small" data-testid="rp-no-pr" title="Open a PR from the branch's build or change; the Repo tab never rebuilds review">No open PR for this compare</span>) : null}
      <LayoutToggle layout={layout} setLayout={setLayout} />
      <FullScreenButton />
    </div>);
  return (
    <div className="rp-compare" data-testid="rp-compare">
      {!st.sha && !dflt && !st.base && !st.head ? <p className="cs-empty" data-testid="rp-cmp-one">This repository has one branch. Pick a tag or a commit to compare.</p> : null}
      {st.sha && parent.data === null && !parent.loading && !parent.error ? <p className="cs-empty" data-testid="rp-root-commit">This is the first commit; it has no parent to compare with.</p> : null}
      {parent.error ? <p className="cs-error" role="alert">{parent.error}</p> : null}
      {cmp.error ? <p className="cs-error" role="alert" data-testid="rp-cmp-error">{cmp.error}</p> : null}
      {d && !st.sha && d.commits.length ? (
        <details className="rp-cmp-commits" open={d.commits.length <= 5}>
          <summary className="cs-small"><GitCommit size={12} aria-hidden /> {d.commits.length}{d.commits_truncated ? "+" : ""} commit{d.commits.length === 1 ? "" : "s"}</summary>
          <ul className="rp-clist">{d.commits.map((c) => (
            <li key={c.sha} className="rp-crow" data-testid="rp-cmp-commit">
              <button type="button" className="lr-link cs-mono" onClick={() => onCommit(c.sha)} title="This commit alone">{c.short}</button>
              <span className="cs-ell">{c.message}</span><span className="cs-faint cs-small">{c.author} · {ageWords(c.date)}</span>
            </li>))}</ul>
        </details>) : null}
      {d && (d.diff_truncated || d.files_truncated) ? <p className="cs-faint cs-small" data-testid="rp-cmp-cut">The diff is long; BOSS shows its first part.</p> : null}
      {cmp.loading ? <>{toolbar}<div className="cs-loading" role="status" aria-label="Comparing"><i /><i /></div></> : null}
      {d ? <DiffBrowser cs={cs} at={at} files={files} diff={d.diff} inline={new Map()} layout={layout} toolbar={toolbar} allowAll={false}
                        emptyWords={b === h ? "Base and compare are the same." : "No file changes."}
                        onViewFile={(p) => go({ repo: st.repo, view: "code", ref: h, path: p })} /> : !cmp.loading ? toolbar : null}
    </div>
  );
}

export { repoCommitHref, repoHref };
