"use client";

/**
 * The Secrets sheet (spec §4.3 `+ Add › Secret`, §4.6 Deploys `⋯ › Secrets`; parity P-I-53):
 * the old SecretsPanel, name, kind, backend, write-only value, `Upload`, `Generate keypair`,
 * and the list with `Verify`. BOSS keeps a reference, never the value: the value field is
 * cleared the moment it is written through, and the only key material shown is a public half.
 */
import { GatedButton } from "../../components/gated";
import { CheckRow } from "../../components/form-kit";
import { PickSelect } from "../../components/pick-select";
import { Database, Globe, Key } from "@phosphor-icons/react";
import React, { useCallback, useEffect, useState } from "react";

import { showToast } from "../client-forms";
import { localFull } from "../../lib/local-time";
import {
  afterWrite, generateKeypair, listSecrets, putSecret, secretAccessLog, verifySecret,
  type SecretAccessLog, type SecretRow,
} from "./infra-actions";
import { CopyButton, ErrorLine } from "./infra-util";
import { Sheet } from "./kit";

/** Each kind in words; the stored value is the tooltip (re-walk 4, R4-9: the picker listed
 *  `api_token`, `ssh_private_key` …). */
export const KINDS: { key: string; label: string; tip: string }[] = [
  { key: "api_token", label: "API token", tip: "A token an API takes (api_token)" },
  { key: "ssh_private_key", label: "SSH private key", tip: "The private half of an SSH key (ssh_private_key)" },
  { key: "kubeconfig", label: "Kubeconfig", tip: "A Kubernetes config file (kubeconfig)" },
  { key: "access_key", label: "Access key", tip: "A cloud access key (access_key)" },
];
export const BACKENDS: { key: string; label: string; tip: string }[] = [
  { key: "platform_secret_store", label: "Secret store", tip: "BOSS's secret store (platform_secret_store)" },
  { key: "database", label: "Database", tip: "Encrypted in BOSS's database (database)" },
  { key: "file", label: "File", tip: "A file on the BOSS host (file)" },
  { key: "env", label: "Env (read only)", tip: "An environment variable on the BOSS host; read only (env)" },
];
/** A stored kind or backend in words; an unknown one as it is. */
export function kindWords(k: string): string { return KINDS.find((x) => x.key === k)?.label ?? k; }
export function backendWords(b: string): string { return BACKENDS.find((x) => x.key === b)?.label ?? b; }

export function useSecrets(projectId: string): { secrets: SecretRow[]; error: string | null; reload: () => void } {
  const [secrets, setSecrets] = useState<SecretRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(() => {
    if (!projectId) return;
    void listSecrets(projectId).then((r) => {
      if (r.ok) { setSecrets(r.data.secrets ?? []); setError(null); } else setError(r.error);
    });
  }, [projectId]);
  useEffect(() => { reload(); }, [reload]);
  return { secrets, error, reload };
}

export function SecretsSheet({ projectId, actor, onClose, canWrite = true }: {
  projectId: string; actor: string; onClose: () => void; canWrite?: boolean;
}) {
  const { secrets, error: loadError, reload } = useSecrets(projectId);
  const [name, setName] = useState("");
  const [kind, setKind] = useState("api_token");
  const [backend, setBackend] = useState("platform_secret_store");
  const [value, setValue] = useState("");
  const [httpAuth, setHttpAuth] = useState(false);
  // The one server an HTTP auth header secret is sent to, saved with its value (contract tests
  // send it nowhere else — contract_tests.http_auth_problem).
  const [httpAuthOrigin, setHttpAuthOrigin] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [publicKey, setPublicKey] = useState<string | null>(null);
  const [verdict, setVerdict] = useState<Record<string, string>>({});
  // BOSSAPP-865: one secret's access log, open beneath its row.
  const [logFor, setLogFor] = useState<string | null>(null);
  const [log, setLog] = useState<SecretAccessLog | null>(null);
  const [logError, setLogError] = useState<string | null>(null);
  const toggleLog = async (s: SecretRow) => {
    if (logFor === s.secret_ref_id) { setLogFor(null); return; }
    setLogFor(s.secret_ref_id); setLog(null); setLogError(null);
    const r = await secretAccessLog(projectId, s.secret_ref_id);
    if (r.ok) setLog(r.data); else setLogError(r.error);
  };

  const upload = async () => {
    if (!name.trim() || !value) { setError("Name and value"); return; }
    if (httpAuth && !/^https?:\/\/[^/\s]+/i.test(httpAuthOrigin.trim())) { setError("Server it is sent to (https://…)"); return; }
    setBusy("upload"); setError(null); setPublicKey(null);
    const r = await putSecret(projectId, actor, { name: name.trim(), value, secret_kind: kind, backend,
      ...(httpAuth ? { http_auth: true, http_auth_origin: httpAuthOrigin.trim() } : {}) });
    setValue("");   // written through: never kept in the browser
    setBusy(null);
    if (!r.ok) { setError(r.error); return; }
    showToast("success", `Stored ${name.trim()}`);
    afterWrite(reload);
  };
  const keygen = async () => {
    if (!name.trim()) { setError("Name it first"); return; }
    setBusy("keygen"); setError(null);
    const r = await generateKeypair(projectId, actor, { name: name.trim(), backend });
    setBusy(null);
    if (!r.ok) { setError(r.error); return; }
    setPublicKey(r.data.public_key ?? null);
    afterWrite(reload);
  };
  const verify = async (s: SecretRow) => {
    setBusy(`v-${s.secret_ref_id}`);
    const r = await verifySecret(s.secret_ref_id, actor);
    setBusy(null);
    const word = !r.ok ? "Can't verify" : r.data.resolvable ? (r.data.fingerprint_unchanged === false ? "Changed" : "Resolves") : "Unresolvable";
    setVerdict((v) => ({ ...v, [s.secret_ref_id]: word }));
    if (r.ok && r.data.resolvable) showToast("success", "Verified");
  };

  return (
    <Sheet title="Secrets" testId="inf-secrets-sheet" onClose={onClose}>
      {canWrite ? (
        <form className="inf-form" onSubmit={(e) => { e.preventDefault(); void upload(); }}>
          <div className="inf-form-row">
            <label className="inf-field"><span>Name</span>
              <input value={name} onChange={(e) => setName(e.target.value)} placeholder="ssh_key" data-testid="inf-secret-name"
                     autoComplete="off" spellCheck={false} /></label>
            <div className="inf-field"><span>Kind</span>
              <PickSelect value={kind} label="Kind" testId="inf-secret-kind" tip="What the secret is" wide icon={<Key size={13} aria-hidden />}
                          choices={KINDS.map((k) => ({ value: k.key, label: k.label, tip: k.tip }))} onChange={setKind} /></div>
            <div className="inf-field"><span>Backend</span>
              <PickSelect value={backend} label="Backend" testId="inf-secret-backend" tip="Where BOSS keeps it" wide icon={<Database size={13} aria-hidden />}
                          choices={BACKENDS.map((b) => ({ value: b.key, label: b.label, tip: b.tip }))} onChange={setBackend} /></div>
          </div>
          <label className="inf-field" title="Write only. Never shown again.">
            <span>Value</span>
            <input type="password" value={value} onChange={(e) => setValue(e.target.value)} autoComplete="off"
                   data-testid="inf-secret-value" placeholder="Never shown again" />
          </label>
          {/* The console's styled check row, not a bare native box (re-walk 4, R4-9). */}
          <CheckRow label="Use as an HTTP auth header" checked={httpAuth} onChange={() => setHttpAuth((v) => !v)}
                    tip="Lets a contract test send this secret as a request header. Never shown." testId="inf-secret-http-auth" />
          {httpAuth ? (
            <label className="inf-field" title="Sent only to this server (scheme, host and port). Another server needs the value typed again.">
              <span><Globe size={14} weight="bold" aria-hidden /> Only sent to</span>
              <input type="url" value={httpAuthOrigin} onChange={(e) => setHttpAuthOrigin(e.target.value)} autoComplete="off"
                     spellCheck={false} required placeholder="https://api.example.com" data-testid="inf-secret-http-auth-origin" />
            </label>
          ) : null}
          <div className="inf-actions">
            <GatedButton permission="secret:manage" type="submit" className="ag-btn ag-btn-primary" disabled={busy !== null} data-testid="inf-secret-upload">
              {busy === "upload" ? "Uploading…" : "Upload"}
            </GatedButton>
            <GatedButton permission="secret:manage" type="button" className="ag-btn" disabled={busy !== null} data-testid="inf-secret-keygen"
                    title="BOSS keeps the private half and shows you the public one" onClick={() => void keygen()}>
              {busy === "keygen" ? "Generating…" : "Generate keypair"}
            </GatedButton>
            <ErrorLine error={error} testId="inf-secret-error" />
          </div>
        </form>
      ) : null}
      {publicKey ? (
        <div className="inf-keyblock" data-testid="inf-secret-public">
          <code className="inf-mono inf-code" data-copy="data">{publicKey}</code>
          <CopyButton text={publicKey} label="Copy key" />
        </div>
      ) : null}
      <ErrorLine error={loadError} />
      {/* STACKED, NEVER WIDER THAN THE SHEET (re-walk 4, R4-10: an 8-column table was 987 px in
          a 519 px sheet; Fingerprint, Bound to, Status, Verify and Access log sat behind a
          sideways scroll and names were cut). One card per secret: its name (wrapping), status
          and actions; then kind · backend · fingerprint · bound to on a line that wraps. */}
      <ul className="inf-secrets" data-testid="inf-secrets-table" aria-label="Secrets">
        {secrets.length === 0 ? <li className="inf-muted">No secrets yet</li> : null}
        {secrets.map((s) => (
          <li key={s.secret_ref_id} className="inf-secret" data-testid={`inf-secret-row-${s.secret_ref_id}`}>
            <div className="inf-secret-head">
              <span className="inf-mono inf-secret-name" data-copy="data" title={s.name}>{s.name.split("/").pop()}</span>
              <span className="inf-chip" data-testid={`inf-secret-status-${s.secret_ref_id}`}>{verdict[s.secret_ref_id] ?? s.status}</span>
              {s.http_auth ? (s.http_auth_origin
                ? <span className="inf-chip" title={`HTTP auth header, sent only to ${s.http_auth_origin}`}
                        data-testid={`inf-secret-http-auth-${s.secret_ref_id}`}>HTTP auth</span>
                : <span className="inf-notice" title="Marked for HTTP auth before servers were recorded: upload the value again with Only sent to"
                        data-testid={`inf-secret-needs-server-${s.secret_ref_id}`}>Needs server</span>) : null}
              <span className="ag-spacer" />
              <span className="inf-secret-acts">
                <button type="button" className="ag-btn" disabled={busy !== null} data-testid={`inf-secret-verify-${s.secret_ref_id}`}
                        title="Check BOSS can still read it" onClick={() => void verify(s)}>Verify</button>
                <button type="button" className="ag-btn" aria-expanded={logFor === s.secret_ref_id}
                        data-testid={`inf-secret-log-${s.secret_ref_id}`} title="Who read it, and when"
                        onClick={() => void toggleLog(s)}>Access log</button>
              </span>
            </div>
            <div className="inf-secret-meta inf-muted">
              <span title={s.secret_kind}>{kindWords(s.secret_kind)}</span>
              <span title={s.backend}>{backendWords(s.backend)}</span>
              <span className="inf-mono" data-copy="data" title={s.fingerprint ?? undefined}>
                {s.fingerprint ? `${s.fingerprint.slice(0, 18)}…` : s.last4 ? `…${s.last4}` : "no fingerprint"}
              </span>
              <span data-copy="data">{s.bound_to.length ? `Bound to ${s.bound_to.join(", ")}` : "Not bound"}</span>
            </div>
            {logFor === s.secret_ref_id ? (
              <div className="inf-secret-log" data-testid="inf-secret-access-log">
                <ErrorLine error={logError} />
                {!log && !logError ? <span className="inf-muted">Loading…</span> : null}
                {log ? (
                  <>
                    <div className="inf-muted" data-testid="inf-secret-versions">
                      {log.version ? `Version ${log.version}` : "Version —"}
                      {log.versions.length > 1 ? ` · ${log.versions.length} versions` : ""}
                    </div>
                    {log.events.length === 0 ? <div className="inf-muted">Not read yet</div> : (
                      <div className="inf-table-wrap">
                        <table className="inf-table">
                          <thead><tr><th scope="col">When</th><th scope="col">Result</th><th scope="col">Run</th>
                            <th scope="col">Person</th><th scope="col">Agent</th><th scope="col">Version</th></tr></thead>
                          <tbody>
                            {log.events.map((e) => (
                              <tr key={e.id} data-testid="inf-secret-access-row">
                                <td className="inf-muted">{e.accessed_at ? localFull(e.accessed_at) : "—"}</td>
                                <td title={e.reason ?? undefined}>{e.outcome === "resolved" ? "Read" : "Refused"}</td>
                                <td className="inf-mono" data-copy="data">{e.run_id ?? "—"}</td>
                                <td className="inf-mono">{e.person_id ?? "—"}</td>
                                <td>{e.agent_role ?? "—"}</td>
                                <td>{e.version ?? "—"}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </>
                ) : null}
              </div>
            ) : null}
          </li>
        ))}
      </ul>
    </Sheet>
  );
}
