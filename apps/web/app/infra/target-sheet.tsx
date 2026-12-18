"use client";

/**
 * The `App target` sheet (spec §4.5): one form where there were three (the stack-target form,
 * the OnboardWizard, the registry's Register deployment target). Step 1 is `Kind`:
 *
 *   On a machine   VM, Name, Environment, Repository, Public URL, Manifest
 *                  → POST /v1/deployments/stack/targets (bound to its VM in one write)
 *                  `More` (the OnboardWizard's fields: health scheme, port, publishable ports,
 *                  app entry, credential) → then PATCH /v1/deployment-targets/{id} (merged, never
 *                  replacing what the target declared) and the credential bound as `ssh_key`
 *   Cloud account  App, Repository, Environment, Account, Kind, Ref, Domains, Secrets
 *                  → POST /v1/deployments (the registry target)
 *   Config folder  App, Environment, Directory, Health URL, Reload command, Reload URL, VM (this
 *                  machine unless a verified VM is picked; its host id shown with Copy, for
 *                  `boss targets add config --host`) → POST /v1/projects/{id}/config-targets —
 *                  where a system's CONFIGURATION deploys ("Onboard a config file"); the same
 *                  route as `boss targets add config`. A run waiting on "No production target
 *                  for <app>" resumes by itself once it exists (Demo video 2 practice run).
 *
 * All the routes stay; only the console converges. The stack-target rules are the old form's
 * (lib/stack-deploy targetFormProblem), said in the operator's words.
 */
import { GatedButton } from "../../components/gated";
import React, { useEffect, useState } from "react";
import { Copy, Plus } from "@phosphor-icons/react";

import type { Rack } from "../../lib/infra-view";
import { hostLabel } from "../../lib/host-label";
import { healthUrlHint, reloadUrlProblem } from "../../lib/config-target";
import { DEFAULT_MANIFEST_PATH, targetFormProblem } from "../../lib/stack-deploy";
import { showToast } from "../client-forms";
import {
  afterWrite, bindSecret, createConfigTarget, createRegistryTarget, createStackTarget, listRepositories, read, updateTarget,
} from "./infra-actions";
import { CopyButton, ErrorLine } from "./infra-util";
import { Sheet } from "./kit";
import { useSecrets } from "./secrets-sheet";

export type Kind = "machine" | "cloud" | "config";
const lines = (s: string) => s.split("\n").map((x) => x.trim()).filter(Boolean);

export function AppTargetSheet({ projectId, actor, racks, hostId, environment = "staging", initialKind = "machine", onClose, onCreated }: {
  projectId: string; actor: string; racks: Rack[]; hostId?: string | null;
  /** The kind the sheet opens on (`config` from a run's "No production target" link). */
  initialKind?: Kind;
  /** The environment the opener asks for; a new target is staging unless someone says otherwise. */
  environment?: string;
  onClose: () => void; onCreated: (targetId: string | null) => void;
}) {
  const vms = racks.filter((r) => r.state.tone === "green" && r.id !== "this");
  const [vm, setVm] = useState(() => (hostId && vms.some((h) => h.id === hostId) ? hostId : vms[0]?.id ?? ""));
  const [kind, setKind] = useState<Kind>(initialKind);
  const port = useSuggestedPort(projectId, kind === "machine" ? vm : "");
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [repos, setRepos] = useState<{ full_name: string }[]>([]);
  const [suggested, setSuggested] = useState("");
  const [accounts, setAccounts] = useState<{ id: string; provider: string; account_label: string }[]>([]);
  const { secrets } = useSecrets(more ? projectId : "");
  // Config folder: the VM picked (its host id is shown for the CLI) and the health URL as typed
  // (a loopback address is said before Create).
  const [cfgVm, setCfgVm] = useState("");
  const [health, setHealth] = useState("");

  useEffect(() => {
    void listRepositories(projectId).then((r) => {
      if (r.ok) { setRepos((r.data.repositories ?? []).filter((x) => x.full_name && !x.archived)); setSuggested(r.data.suggested ?? ""); }
    });
  }, [projectId]);
  useEffect(() => {
    if (kind !== "cloud" || accounts.length) return;
    void read<{ items?: { id: string; provider: string; account_label: string }[] }>(`/v1/providers?project_id=${encodeURIComponent(projectId)}`)
      .then((r) => { if (r.ok) setAccounts(r.data.items ?? []); });
  }, [kind, projectId, accounts.length]);

  const submit = async (f: FormData) => {
    const v = (k: string) => String(f.get(k) ?? "").trim();
    setError(null);
    if (kind === "machine") {
      // ONLY THE VM IS REQUIRED: the name defaults to the repository's, the environment to
      // staging, the manifest to boss.deploy.yaml (which the build writes); port, URL and health
      // are chosen at the first deploy. Everything here is an override.
      const repository = v("repository") || initialRepo;
      const input = { hostId: v("host_id"), name: v("name") || defaultStackName(repository),
                      environment: v("environment") || "staging", repository,
                      publicUrl: v("public_url"), manifestPath: v("manifest_path") || DEFAULT_MANIFEST_PATH };
      const problem = targetFormProblem(input);
      if (problem) { setError(problem); return; }
      const wantedPort = v("app_port") ? Number(v("app_port")) : null;
      if (wantedPort !== null && !(Number.isInteger(wantedPort) && wantedPort >= 1 && wantedPort <= 65535)) {
        setError("Port is a number from 1 to 65535, or blank."); return;
      }
      setBusy(true);
      const r = await createStackTarget(projectId, actor, { host_id: input.hostId, app_name: input.name, environment: input.environment,
        repository: input.repository, public_url: input.publicUrl || null, manifest_path: input.manifestPath, port: wantedPort });
      if (!r.ok) { setBusy(false); setError(r.error); return; }
      const id = r.data.id ? String(r.data.id) : null;
      if (id && more) {
        const patch: Record<string, unknown> = {};
        if (v("publishable_ports")) patch.publishable_ports = v("publishable_ports");
        if (v("app_entry")) patch.app_entry = v("app_entry");
        if (v("scheme")) patch.health_checks = [{ kind: "http", path: "/", expect: 200, scheme: v("scheme") }];
        if (Object.keys(patch).length) {
          const p = await updateTarget(id, actor, patch);
          if (!p.ok) { setBusy(false); setError(`Created, but More was not saved: ${p.error}`); afterWrite(); return; }
        }
        if (v("secret_ref_id")) {
          const b = await bindSecret(projectId, id, actor, "ssh_key", v("secret_ref_id"));
          if (!b.ok) { setBusy(false); setError(`Created, but the credential was not bound: ${b.error}`); afterWrite(); return; }
        }
      }
      setBusy(false);
      showToast("success", "Target created");
      afterWrite();
      onCreated(id);
      return;
    }
    if (kind === "config") {
      if (!v("app_name") || !v("directory") || !v("health_url")) { setError("App, directory and health URL"); return; }
      if (!v("directory").startsWith("/")) { setError("Directory is an absolute path, such as /srv/gateway/tenants."); return; }
      const reloadProblem = reloadUrlProblem(v("reload_url"));
      if (reloadProblem) { setError(reloadProblem); return; }
      setBusy(true);
      const r = await createConfigTarget(projectId, actor, {
        app_name: v("app_name"), environment: v("environment") || "staging", directory: v("directory"),
        health_url: v("health_url"), reload_command: v("reload_command") || null, reload_url: v("reload_url") || null,
        host_id: v("host_id") || null,
      });
      setBusy(false);
      if (!r.ok) { setError(r.error); return; }
      showToast("success", (r.data.resumed ?? []).length ? "Target created; the waiting run resumes" : "Target created");
      afterWrite();
      onCreated(r.data.target_id ? String(r.data.target_id) : null);
      return;
    }
    if (!v("app_name") || !v("repo") || !v("target_kind") || !v("target_ref")) { setError("App, repository, kind and ref"); return; }
    setBusy(true);
    const r = await createRegistryTarget(projectId, actor, {
      app_name: v("app_name"), repo: v("repo"), environment: v("environment"),
      provider_account_id: v("provider_account_id") || undefined, target_kind: v("target_kind"), target_ref: v("target_ref"),
      domains: lines(v("domains")), secret_refs: lines(v("secret_refs")),
    });
    setBusy(false);
    if (!r.ok) { setError(r.error); return; }
    showToast("success", "Target created");
    afterWrite();
    onCreated(r.data.id ? String(r.data.id) : null);
  };

  const initialRepo = repos.some((r) => r.full_name === suggested) ? suggested : repos[0]?.full_name ?? "";
  return (
    <Sheet title="App target" testId="inf-target-sheet" onClose={onClose}>
      <div className="inf-seg" role="radiogroup" aria-label="Kind">
        <button type="button" role="radio" aria-checked={kind === "machine"} className="inf-seg-btn" data-testid="inf-target-kind-machine"
                title="A stack on a machine BOSS manages" onClick={() => setKind("machine")}>On a machine</button>
        <button type="button" role="radio" aria-checked={kind === "cloud"} className="inf-seg-btn" data-testid="inf-target-kind-cloud"
                title="An app a cloud provider runs" onClick={() => setKind("cloud")}>Cloud account</button>
        <button type="button" role="radio" aria-checked={kind === "config"} className="inf-seg-btn" data-testid="inf-target-kind-config"
                title="A folder a system reads, like a gateway's tenants; Onboard deploys there" onClick={() => setKind("config")}>Config folder</button>
      </div>
      <form className="inf-form" key={kind} onSubmit={(e) => { e.preventDefault(); void submit(new FormData(e.currentTarget)); }}>
        {kind === "machine" ? (
          <>
            <div className="inf-form-row">
              <label className="inf-field"><span>VM</span>
                {vms.length ? (
                  <select name="host_id" value={vm} onChange={(e) => setVm(e.target.value)} data-testid="inf-target-vm">
                    {vms.map((h) => <option key={h.id} value={h.id}>{hostLabel(h)}</option>)}
                  </select>
                ) : <span className="inf-muted" title="A stack runs on a verified machine">No ready machine</span>}
              </label>
              <label className="inf-field" title="Lowercase letters, digits and dashes"><span>Name</span>
                <input name="name" placeholder="optional, from the repository" autoComplete="off" spellCheck={false} data-testid="inf-target-name" /></label>
              <label className="inf-field"><span>Environment</span>
                <input name="environment" defaultValue={environment} autoComplete="off" data-testid="inf-target-env" /></label>
              <label className="inf-field" title="The port the app listens on: the first free one in the machine's range"><span>Port</span>
                <input name="app_port" key={`${vm}:${port ?? ""}`} type="number" min={1} max={65535} defaultValue={port ?? undefined}
                       placeholder={port === undefined ? "finding a free port…" : "chosen at the first deploy"} data-testid="inf-target-port" /></label>
            </div>
            <div className="inf-form-row">
              <label className="inf-field"><span>Repository</span>
                {repos.length ? (
                  <select name="repository" key={initialRepo} defaultValue={initialRepo} data-testid="inf-target-repo">
                    {repos.map((r) => <option key={r.full_name} value={r.full_name}>{r.full_name}</option>)}
                  </select>
                ) : <input name="repository" placeholder="owner/name" autoComplete="off" spellCheck={false} data-testid="inf-target-repo" />}
              </label>
              <label className="inf-field"><span>Public URL</span>
                <input name="public_url" placeholder="https://app.example.com" autoComplete="off" spellCheck={false} data-testid="inf-target-url" /></label>
              <label className="inf-field" title="A file inside the repository"><span>Manifest</span>
                <input name="manifest_path" defaultValue={DEFAULT_MANIFEST_PATH} autoComplete="off" spellCheck={false} data-testid="inf-target-manifest" /></label>
            </div>
            <button type="button" className="inf-link" aria-expanded={more} data-testid="inf-target-more" onClick={() => setMore((m) => !m)}
                    title="Port, health check, app entry, credential">More {more ? "▴" : "▾"}</button>
            {more ? (
              <div className="inf-form-row" data-testid="inf-target-more-fields">
                <label className="inf-field" title="Comma-separated, ranges allowed, e.g. 3003,4000,10000-10001"><span>Publishable ports</span>
                  <input name="publishable_ports" placeholder="3003,4000" autoComplete="off" data-testid="inf-target-publish" /></label>
                <label className="inf-field" title="Health check scheme"><span>Health</span>
                  <select name="scheme" defaultValue="" data-testid="inf-target-scheme">
                    <option value="">Default</option><option value="http">http</option><option value="https">https</option>
                  </select></label>
                <label className="inf-field" title="The file or directory that serves this app, when the repo has several"><span>App entry</span>
                  <input name="app_entry" placeholder="apps/web" autoComplete="off" spellCheck={false} data-testid="inf-target-entry" /></label>
                <label className="inf-field" title="Bound as ssh_key; blank falls back to the machine's key"><span>Credential</span>
                  <select name="secret_ref_id" defaultValue="" data-testid="inf-target-credential">
                    <option value="">Machine key</option>
                    {secrets.filter((s) => s.secret_kind.includes("private_key")).map((s) => (
                      <option key={s.secret_ref_id} value={s.secret_ref_id}>{s.name.split("/").pop()}</option>
                    ))}
                  </select></label>
              </div>
            ) : null}
          </>
        ) : kind === "config" ? (
          <>
            <div className="inf-form-row">
              <label className="inf-field" title="The system's name, as runs name it"><span>App</span>
                <input name="app_name" required placeholder="Northgate Gateway" autoComplete="off" data-testid="inf-target-config-app" /></label>
              <label className="inf-field"><span>Environment</span>
                <select name="environment" defaultValue={environment === "production" ? "production" : "staging"} data-testid="inf-target-config-env">
                  {["staging", "production"].map((e) => <option key={e} value={e}>{e}</option>)}
                </select></label>
              <label className="inf-field" title="Files travel over SSH under the VM's pinned key; this machine writes locally"><span>VM</span>
                <select name="host_id" value={cfgVm} onChange={(e) => setCfgVm(e.target.value)} data-testid="inf-target-config-vm">
                  <option value="">This machine</option>
                  {vms.map((h) => <option key={h.id} value={h.id}>{hostLabel(h)}</option>)}
                </select></label>
            </div>
            <div className="inf-form-row">
              <label className="inf-field" title="Absolute path of the config directory on the target"><span>Directory</span>
                <input name="directory" required placeholder="/srv/gateway/tenants" autoComplete="off" spellCheck={false} data-testid="inf-target-config-dir" /></label>
              <label className="inf-field" title="Must answer 200 after the reload; the only host contract tests and the Acceptance Agent may reach"><span>Health URL</span>
                <input name="health_url" required placeholder="https://gateway.example.com/readyz" autoComplete="off" spellCheck={false}
                       onChange={(e) => setHealth(e.target.value)} data-testid="inf-target-config-health" /></label>
            </div>
            {healthUrlHint(health) ? (
              <div className="inf-muted" role="note" data-testid="inf-target-config-health-hint">{healthUrlHint(health)}</div>
            ) : null}
            <div className="inf-form-row">
              <label className="inf-field" title="Optional: must be one of BOSS_CONFIG_RELOAD_COMMANDS; run in the directory after the files are written"><span>Reload command</span>
                <input name="reload_command" placeholder="optional" autoComplete="off" spellCheck={false} data-testid="inf-target-config-reload" /></label>
              <label className="inf-field" title="Optional: BOSS POSTs here after writing the files. Loopback, the target's own host, or one of BOSS_CONFIG_RELOAD_URLS"><span>Reload URL</span>
                <input name="reload_url" placeholder="optional, https://192.0.2.10:8443/-/reload" autoComplete="off" spellCheck={false} data-testid="inf-target-config-reload-url" /></label>
            </div>
            {cfgVm ? (
              <div className="inf-muted" data-testid="inf-target-config-host-id">
                <span title="For boss targets add config --host">Host id </span>
                <code className="inf-mono" data-copy="data">{cfgVm}</code>{" "}
                <CopyButton text={cfgVm} label="Copy" icon={<Copy size={13} aria-hidden />} testId="inf-target-config-host-copy" tip="Copy the host id for boss targets add config --host" />
              </div>
            ) : null}
          </>
        ) : (
          <>
            <div className="inf-form-row">
              <label className="inf-field"><span>App</span>
                <input name="app_name" required placeholder="billing" autoComplete="off" data-testid="inf-target-app" /></label>
              <label className="inf-field"><span>Repository</span>
                <input name="repo" required placeholder="owner/repository" defaultValue={initialRepo} autoComplete="off" spellCheck={false} data-testid="inf-target-reg-repo" /></label>
              <label className="inf-field"><span>Environment</span>
                <select name="environment" defaultValue="staging" data-testid="inf-target-reg-env">
                  {["local", "preview", "staging", "production"].map((e) => <option key={e} value={e}>{e}</option>)}
                </select></label>
            </div>
            <div className="inf-form-row">
              <label className="inf-field"><span>Account</span>
                <select name="provider_account_id" defaultValue="" data-testid="inf-target-account">
                  <option value="">None</option>
                  {accounts.map((a) => <option key={a.id} value={a.id}>{a.provider}, {a.account_label}</option>)}
                </select></label>
              <label className="inf-field" title="The provider's deploy kind, such as digitalocean_app"><span>Kind</span>
                <input name="target_kind" required placeholder="digitalocean_app" autoComplete="off" spellCheck={false} data-testid="inf-target-reg-kind" /></label>
              <label className="inf-field" title="The app id or service name at the provider"><span>Ref</span>
                <input name="target_ref" required placeholder="app-id" autoComplete="off" spellCheck={false} data-testid="inf-target-reg-ref" /></label>
            </div>
            <div className="inf-form-row">
              <label className="inf-field" title="One per line"><span>Domains</span>
                <textarea name="domains" rows={2} placeholder="staging.example.com" data-testid="inf-target-domains" /></label>
              <label className="inf-field" title="One secret name per line"><span>Secrets</span>
                <textarea name="secret_refs" rows={2} placeholder="sec_database_url" data-testid="inf-target-secret-refs" /></label>
            </div>
          </>
        )}
        <div className="inf-actions">
          <GatedButton permission="deployment_target:manage" type="submit" className="ag-btn ag-btn-primary" disabled={busy || (kind === "machine" && !vms.length)} data-testid="inf-target-create">
            <Plus size={14} weight="bold" aria-hidden />
            {busy ? "Creating…" : "Create"}
          </GatedButton>
          <ErrorLine error={error} testId="inf-target-sheet-error" />
        </div>
      </form>
    </Sheet>
  );
}

/** The first free port on a machine for a new target (GET …/hosts/{id}/free-port): `undefined`
 *  while asking, `null` when there is none to suggest (the first deploy then chooses). */
export function useSuggestedPort(projectId: string, hostId: string): number | null | undefined {
  const [port, setPort] = useState<{ host: string; port: number | null } | null>(null);
  useEffect(() => {
    if (!hostId) return undefined;
    let live = true;
    void read<{ port?: number | null }>(`/v1/projects/${encodeURIComponent(projectId)}/hosts/${encodeURIComponent(hostId)}/free-port`)
      .then((r) => { if (live) setPort({ host: hostId, port: r.ok && typeof r.data.port === "number" ? r.data.port : null }); });
    return () => { live = false; };
  }, [projectId, hostId]);
  if (!hostId) return null;
  return port && port.host === hostId ? port.port : undefined;
}

/** A stack's default name: the repository's name, lower-case with dashes ("Shift_Swap" → "shift-swap"). */
export function defaultStackName(repository: string): string {
  const base = (repository.split("/").pop() ?? "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  return base || "app";
}
