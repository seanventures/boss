"use client";

/**
 * THE FILE TREE (BOSSAPP-954, wireframe 6 §1; the operator's Code-tab notes): a real folder tree,
 * the same in Files changed and Code.
 *
 *   rows        folders before files, collapsible, an icon by file type, NAMES only (never full
 *               paths); a chain of single-child folders is one row ("local_x/helpdesk")
 *   open        the folders of the open file and of changed files start expanded
 *   changed     +/− and a dot for open comments
 *   width       the pane (review-dock.tsx) is resized by dragging its edge, remembered per person;
 *               the NAME keeps priority: its start shrinks to an ellipsis while the extension and
 *               the end of the name always show (nameParts); the +/− counts give way first,
 *               compact then hidden (treeRowFit), and the row's title always carries them
 *   go to file  fuzzy on the full path; results are the name and a faint folder; ↑ ↓ ↵
 *   breadcrumb  above the file: each folder segment opens that folder in the tree
 */
import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  CaretDown, CaretRight, File, FileC, FileCode, FileCpp, FileCSharp, FileCss, FileCsv, FileHtml, FileImage, FileJs,
  FileJsx, FileMd, FilePy, FileRs, FileSql, FileSvg, FileTs, FileTsx, FileTxt, FileVue, Folder, FolderOpen, MagnifyingGlass,
} from "@phosphor-icons/react";

import {
  ancestorsOf, buildTree, crumbs, defaultExpanded, fuzzyFiles, nameParts, treeRowFit, type TreeFile, type TreeNode,
} from "../../../../lib/change-review";

const LETTER: Record<string, string> = { added: "A", removed: "D", deleted: "D", renamed: "R", modified: "M",
                                         A: "A", D: "D", R: "R", M: "M" };

type Icon = typeof FileCode;
const BY_EXT: Record<string, Icon> = {
  ts: FileTs, tsx: FileTsx, js: FileJs, mjs: FileJs, cjs: FileJs, jsx: FileJsx, py: FilePy, css: FileCss, scss: FileCss,
  html: FileHtml, htm: FileHtml, md: FileMd, mdx: FileMd, sql: FileSql, svg: FileSvg, png: FileImage, jpg: FileImage,
  jpeg: FileImage, gif: FileImage, webp: FileImage, ico: FileImage, csv: FileCsv, txt: FileTxt, vue: FileVue, rs: FileRs,
  c: FileC, h: FileC, cpp: FileCpp, cs: FileCSharp,
};
export function iconFor(name: string): Icon {
  const ext = name.includes(".") ? name.split(".").pop()!.toLowerCase() : "";
  return BY_EXT[ext] ?? (/^(dockerfile|makefile|\..+rc|.*\.(json|ya?ml|toml|sh|go|java|kt|rb|php|swift|xml))$/i.test(name) ? FileCode : File);
}

/** The name: a head that shrinks to "…" and a tail (extension + end) that never does. */
function Name({ name, testid }: { name: string; testid?: string }) {
  const { head, tail } = nameParts(name);
  return (
    <span className="gr-name" data-testid={testid}>
      {head ? <span className="gr-name-h" data-testid="gr-name-head">{head}</span> : null}
      <span className="gr-name-t" data-testid="gr-name-tail">{tail}</span>
    </span>
  );
}

export function FileTree({ files, current, onPick, testid = "gr-tree-file", stats = false, reveal = null, width = 260, rowAction }: {
  files: TreeFile[]; current: string | null; onPick: (path: string) => void; testid?: string;
  /** Show +/− (Files changed); the Code tab shows the status letter. */
  stats?: boolean;
  /** A folder (or file) to open the tree at: its folders expand and the row scrolls into view. */
  reveal?: { path: string; n: number } | null;
  width?: number;
  /** One more control beside each file's row (the Repo tab's Blame), never inside its button. */
  rowAction?: (path: string) => React.ReactNode;
}) {
  const nodes = useMemo(() => buildTree(files), [files]);
  const [open, setOpen] = useState<Set<string>>(() => defaultExpanded(nodes, current));
  const keyOfFiles = files.map((f) => f.path).join("\n");
  useEffect(() => { setOpen((was) => new Set([...was, ...defaultExpanded(nodes, current)])); }, [keyOfFiles]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!current) return;
    setOpen((was) => new Set([...was, ...ancestorsOf(nodes, current)]));
  }, [current, nodes]);
  const ref = useRef<HTMLUListElement>(null);
  useEffect(() => {
    if (!reveal) return;
    setOpen((was) => new Set([...was, ...ancestorsOf(nodes, reveal.path), reveal.path]));
    // Focus follows the reveal only if the person has not moved on meanwhile: a key pressed on
    // another control in those 30 ms (a resize handle) must not land on the tree.
    const from = document.activeElement;
    window.setTimeout(() => {
      const el = ref.current?.querySelector(`[data-path="${CSS.escape(reveal.path)}"]`);
      if (!el) return;
      (el as HTMLElement).scrollIntoView({ block: "nearest" });
      if (document.activeElement === from || document.activeElement === document.body) (el as HTMLElement).focus();
    }, 30);
  }, [reveal]); // eslint-disable-line react-hooks/exhaustive-deps
  const toggle = (p: string) => setOpen((s) => { const n = new Set(s); if (n.has(p)) n.delete(p); else n.add(p); return n; });
  return <ul className="gr-tree-l" role="tree" data-testid="gr-tree" ref={ref}>{nodes.map((n) =>
    <Node key={`${n.kind}:${n.path}`} node={n} depth={0} current={current} onPick={onPick} testid={testid} stats={stats}
          open={open} toggle={toggle} width={width} rowAction={rowAction} />)}</ul>;
}

function Node({ node, depth, current, onPick, testid, stats, open, toggle, width, rowAction }: {
  node: TreeNode; depth: number; current: string | null; onPick: (p: string) => void; testid: string; stats: boolean;
  open: Set<string>; toggle: (p: string) => void; width: number; rowAction?: (path: string) => React.ReactNode;
}) {
  const pad = { paddingLeft: `${0.5 + depth * 0.75}rem` };
  if (node.kind === "dir") {
    const isOpen = open.has(node.path);
    const Icon = isOpen ? FolderOpen : Folder;
    return (
      <li role="treeitem" aria-expanded={isOpen}>
        <button type="button" className="gr-tree-row" data-k="dir" style={pad} onClick={() => toggle(node.path)}
                data-testid="gr-tree-dir" data-path={node.path} title={node.path}>
          {isOpen ? <CaretDown size={11} aria-hidden /> : <CaretRight size={11} aria-hidden />}
          <Icon size={13} aria-hidden /><Name name={node.name} />
        </button>
        {isOpen ? <ul role="group">{node.children.map((c) =>
          <Node key={`${c.kind}:${c.path}`} node={c} depth={depth + 1} current={current} onPick={onPick} testid={testid}
                stats={stats} open={open} toggle={toggle} width={width} rowAction={rowAction} />)}</ul> : null}
      </li>
    );
  }
  const st = node.status ? LETTER[node.status] ?? node.status.slice(0, 1).toUpperCase() : "";
  const Icon = iconFor(node.name);
  const fit = treeRowFit(node.name, { width, depth, stats: stats && node.changed, additions: node.additions,
                                      deletions: node.deletions, status: !!st, open: !!(node.open || node.comments) });
  const counts = stats && node.changed ? ` · ${fit.full}` : "";
  return (
    <li role="treeitem" aria-selected={node.path === current} data-act={rowAction ? true : undefined}>
      <button type="button" className="gr-tree-row" data-k="file" data-changed={node.changed || undefined} style={pad}
              aria-current={node.path === current ? "true" : undefined} title={node.path + counts}
              onClick={() => onPick(node.path)} data-testid={testid} data-path={node.path}>
        <span className="gr-caret-gap" aria-hidden /><Icon size={13} aria-hidden />
        <Name name={node.name} testid="gr-tree-name" />
        {node.open ? <span className="gr-dot" title={`${node.open} open comment${node.open === 1 ? "" : "s"}`}
                           data-testid="gr-comment-dot">●<i>{node.open}</i></span>
          : node.comments ? <span className="lr-count" title={`${node.comments} comment thread${node.comments === 1 ? "" : "s"}`}>{node.comments}</span> : null}
        <span className="cs-spacer" />
        {fit.counts === "full" ? <span className="gr-pm" data-testid="gr-tree-pm" data-mode="full"><span className="cs-add">+{node.additions}</span>
          {node.deletions ? <span className="cs-del">−{node.deletions}</span> : null}</span>
          : fit.counts === "compact" ? <span className="gr-pm" data-testid="gr-tree-pm" data-mode="compact" aria-label={fit.full}>
            <span className={node.deletions ? "cs-faint" : "cs-add"}>{fit.compact}</span></span> : null}
        {st ? <span className="lr-st" data-s={st}>{st}</span> : null}
      </button>
      {rowAction ? rowAction(node.path) : null}
    </li>
  );
}

// ── go to file ───────────────────────────────────────────────────────────────────────────────

export function GoToFile({ paths, onPick, placeholder = "Go to file", testid = "lr-goto", hitAction }: {
  paths: string[]; onPick: (path: string) => void; placeholder?: string; testid?: string;
  /** One more control beside each result (the Repo tab's Blame); it gets the choose-and-clear. */
  hitAction?: (path: string, done: () => void) => React.ReactNode;
}) {
  const [q, setQ] = useState("");
  const [at, setAt] = useState(0);
  const hits = useMemo(() => (q.trim() ? fuzzyFiles(paths, q) : []), [paths, q]);
  useEffect(() => { setAt(0); }, [q]);
  const choose = (p: string) => { onPick(p); setQ(""); };
  return (
    <div className="gr-goto">
      <label className="lr-goto"><MagnifyingGlass size={13} aria-hidden />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder={placeholder} aria-label={placeholder} data-testid={testid}
               role="combobox" aria-expanded={hits.length > 0} aria-controls="gr-goto-list" aria-autocomplete="list"
               aria-activedescendant={hits[at] ? `gr-goto-${at}` : undefined}
               onKeyDown={(e) => {
                 if (e.key === "ArrowDown") { e.preventDefault(); setAt((i) => Math.min(hits.length - 1, i + 1)); }
                 else if (e.key === "ArrowUp") { e.preventDefault(); setAt((i) => Math.max(0, i - 1)); }
                 else if (e.key === "Enter" && hits[at]) { e.preventDefault(); choose(hits[at].path); }
                 else if (e.key === "Escape") setQ("");
               }} /></label>
      {hits.length ? (
        <ul className="gr-goto-l" id="gr-goto-list" role="listbox" data-testid="gr-goto-results">
          {hits.map((h, i) => (
            <li key={h.path} id={`gr-goto-${i}`} role="option" aria-selected={i === at} data-act={hitAction ? true : undefined}>
              <button type="button" onMouseEnter={() => setAt(i)} onClick={() => choose(h.path)} title={h.path} data-testid="gr-goto-hit">
                <b className="gr-name">{h.name}</b>{h.folder ? <span className="cs-faint gr-name">{h.folder}</span> : null}</button>
              {hitAction ? hitAction(h.path, () => setQ("")) : null}
            </li>))}
        </ul>) : q.trim() ? <p className="cs-empty gr-goto-none">No file matches.</p> : null}
    </div>
  );
}

// ── the breadcrumb above a file ──────────────────────────────────────────────────────────────

export function Breadcrumb({ path, onFolder }: { path: string; onFolder: (folder: string) => void }) {
  return (
    <nav className="gr-crumb" aria-label="Path" data-testid="gr-breadcrumb">
      {crumbs(path).map((c, i) => (
        <React.Fragment key={c.path}>
          {i ? <span className="cs-faint" aria-hidden>/</span> : null}
          {c.file ? <b className="cs-mono" data-testid="lr-file-path-name">{c.name}</b>
            : <button type="button" className="lr-link" onClick={() => onFolder(c.path)} data-testid="gr-crumb">{c.name}</button>}
        </React.Fragment>))}
    </nav>
  );
}
