/**
 * The customer status portal: sign in with the emailed link or code, see your items, follow the
 * status timeline, upload the documents asked for, and message the team. Mobile-first (one
 * column from 320 px up), WCAG 2.2 AA: every control labelled, one h1 per view, status and
 * errors announced (role=status / role=alert), 44 px targets, visible focus (portal.css).
 *
 * Mount it in the pack app's web: <PortalApp api={httpApi()} token={tokenFromUrl} />.
 */
import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";

import { ApiError, fileToBase64 } from "./api";
import type { Branding, Item, ItemSummary, Notification, PortalApi } from "./api";

const FALLBACK: Branding = {
  orgName: "Customer services", logoUrl: "", primaryColor: "#1e4f8c", supportEmail: "",
  labels: { item: "case", items: "cases" },
};

const ACCEPT = "application/pdf,image/jpeg,image/png,image/heic,image/webp";

function when(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function message(err: unknown): string {
  return err instanceof ApiError || err instanceof Error ? err.message : "Something went wrong.";
}

function capital(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}

function Shell({ branding, children, onSignOut }: { branding: Branding; children: ReactNode; onSignOut?: () => void }) {
  return (
    <div className="portal" style={{ ["--portal-primary" as string]: branding.primaryColor }}>
      <header className="portal-header">
        {branding.logoUrl
          ? <img className="portal-logo" src={branding.logoUrl} alt={branding.orgName} />
          : <span className="portal-org">{branding.orgName}</span>}
        {onSignOut ? <button type="button" className="portal-link-button" onClick={onSignOut}>Sign out</button> : null}
      </header>
      <main className="portal-main" id="portal-main">{children}</main>
      {branding.supportEmail ? (
        <footer className="portal-footer">
          Need help? Write to <a href={`mailto:${branding.supportEmail}`}>{branding.supportEmail}</a>.
        </footer>
      ) : null}
    </div>
  );
}

function Alert({ text }: { text: string }) {
  return text ? <p className="portal-alert" role="alert">{text}</p> : null;
}

// --- signing in -------------------------------------------------------------------------------

function SignIn({ api, branding, onSignedIn }: { api: PortalApi; branding: Branding; onSignedIn: () => void }) {
  const [contact, setContact] = useState("");
  const [code, setCode] = useState("");
  const [sent, setSent] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const emailId = useId();
  const codeId = useId();

  async function request(e: FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const out = await api.requestSignIn(contact.trim());
      setSent(out.message);
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }

  async function redeem(e: FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await api.redeemCode(contact.trim(), code.trim());
      onSignedIn();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="portal-signin-h">
      <h1 id="portal-signin-h">Check the status of your {branding.labels.item}</h1>
      <p>We will email you a sign-in link and a code. No password needed.</p>
      <form onSubmit={request} className="portal-form">
        <label htmlFor={emailId}>Email address</label>
        <input id={emailId} name="email" type="email" autoComplete="email" required value={contact}
          onChange={(e) => setContact(e.target.value)} />
        <button type="submit" className="portal-button" disabled={busy}>Email me a sign-in link</button>
      </form>
      <p role="status" className="portal-status">{sent}</p>
      {sent ? (
        <form onSubmit={redeem} className="portal-form">
          <label htmlFor={codeId}>Or enter the 6-digit code from the email</label>
          <input id={codeId} name="code" inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}"
            maxLength={6} required value={code} onChange={(e) => setCode(e.target.value)} />
          <button type="submit" className="portal-button" disabled={busy}>Sign in</button>
        </form>
      ) : null}
      <Alert text={error} />
    </section>
  );
}

/** The emailed link lands here. A button spends the token, so a mail scanner's visit cannot. */
function LinkLanding({ api, token, onSignedIn, onRestart }:
  { api: PortalApi; token: string; onSignedIn: () => void; onRestart: () => void }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function go() {
    setBusy(true);
    setError("");
    try {
      await api.redeemLink(token);
      onSignedIn();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-labelledby="portal-link-h">
      <h1 id="portal-link-h">Sign in</h1>
      <p>Continue to see your status. The link works once.</p>
      <button type="button" className="portal-button" onClick={go} disabled={busy}>Continue</button>
      <Alert text={error} />
      {error ? <button type="button" className="portal-link-button" onClick={onRestart}>Ask for a new link</button> : null}
    </section>
  );
}

// --- signed in --------------------------------------------------------------------------------

function Updates({ api, onOpen }: { api: PortalApi; onOpen: (ref: string) => void }) {
  const [list, setList] = useState<Notification[]>([]);
  useEffect(() => {
    let live = true;
    api.notifications().then((n) => { if (live) setList(n); }).catch(() => {});
    return () => { live = false; };
  }, [api]);
  if (!list.length) return null;
  const unread = list.filter((n) => !n.read).length;
  async function open(n: Notification) {
    if (!n.read) await api.markRead(n.id).catch(() => {});
    setList((l) => l.map((x) => (x.id === n.id ? { ...x, read: true } : x)));
    onOpen(n.item_ref);
  }
  return (
    <section aria-labelledby="portal-updates-h" className="portal-card">
      <h2 id="portal-updates-h">Updates{unread ? <span className="portal-badge"> ({unread} new)</span> : null}</h2>
      <ul className="portal-list">
        {list.map((n) => (
          <li key={n.id}>
            <button type="button" className="portal-row" onClick={() => open(n)}>
              <span className="portal-row-title">{n.read ? "" : <span className="portal-dot" aria-label="New" role="img" />}{n.title}</span>
              <span className="portal-muted">{n.item_ref} · {when(n.created_at)}</span>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

function ItemList({ api, branding, onOpen }: { api: PortalApi; branding: Branding; onOpen: (ref: string) => void }) {
  const [items, setItems] = useState<ItemSummary[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api.items().then(setItems).catch((err) => setError(message(err)));
  }, [api]);
  return (
    <>
      <h1>Your {branding.labels.items}</h1>
      <Alert text={error} />
      {items === null && !error ? <p role="status">Loading…</p> : null}
      {items && items.length === 0 ? <p>You have no open {branding.labels.items}.</p> : null}
      {items && items.length > 0 ? (
        <ul className="portal-list">
          {items.map((i) => (
            <li key={i.ref}>
              <button type="button" className="portal-row" onClick={() => onOpen(i.ref)}>
                <span className="portal-row-title">{i.title}</span>
                <span className="portal-muted">{i.ref} · <span className="portal-pill">{i.status_label}</span></span>
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      <Updates api={api} onOpen={onOpen} />
    </>
  );
}

function DocumentRow({ api, itemRef, doc, onDone }:
  { api: PortalApi; itemRef: string; doc: Item["requested_documents"][number]; onDone: () => void }) {
  const inputId = useId();
  const hintId = useId();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const open = doc.status === "requested" || doc.status === "rejected";
  async function choose(file: File | undefined) {
    if (!file) return;
    setBusy(true);
    setError("");
    try {
      await api.upload(itemRef, doc.id, { filename: file.name, content_type: file.type, data_base64: await fileToBase64(file) });
      onDone();
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <li className="portal-doc">
      <p className="portal-row-title">{doc.label}</p>
      <p className="portal-muted" id={hintId}>
        {doc.status === "requested" ? "Needed" : doc.status === "rejected" ? "Please upload again" : doc.status === "accepted" ? "Accepted" : "Received, thank you"}
        {doc.due_at ? ` · by ${when(doc.due_at)}` : ""}
        {doc.description ? ` · ${doc.description}` : ""}
      </p>
      {open ? (
        <>
          <label htmlFor={inputId} className="portal-button portal-upload">
            {busy ? "Uploading…" : `Upload ${doc.label}`}
          </label>
          <input id={inputId} type="file" accept={ACCEPT} className="portal-file" aria-describedby={hintId}
            disabled={busy} onChange={(e) => choose(e.target.files?.[0])} />
        </>
      ) : null}
      <Alert text={error} />
    </li>
  );
}

function ItemView({ api, branding, itemRef, onBack }:
  { api: PortalApi; branding: Branding; itemRef: string; onBack: () => void }) {
  const [item, setItem] = useState<Item | null>(null);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState("");
  const [note, setNote] = useState("");
  const msgId = useId();
  const heading = useRef<HTMLHeadingElement>(null);

  const load = useCallback(() => api.item(itemRef).then(setItem).catch((err) => setError(message(err))), [api, itemRef]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => { if (item) heading.current?.focus(); }, [item?.ref]);

  async function send(e: FormEvent) {
    e.preventDefault();
    setError("");
    try {
      await api.postMessage(itemRef, draft);
      setDraft("");
      setNote("Message sent.");
      await load();
    } catch (err) {
      setError(message(err));
    }
  }

  const back = (
    <button type="button" className="portal-link-button" onClick={onBack}>← All your {branding.labels.items}</button>
  );
  if (!item) {
    return <>{back}<Alert text={error} />{error ? null : <p role="status">Loading…</p>}</>;
  }
  return (
    <>
      {back}
      <h1 ref={heading} tabIndex={-1}>{item.title}</h1>
      <p className="portal-muted">{capital(branding.labels.item)} {item.ref}{item.opened_at ? ` · opened ${when(item.opened_at)}` : ""}</p>
      <section aria-labelledby="portal-status-h" className="portal-card">
        <h2 id="portal-status-h">Status: {item.status_label}</h2>
        <p>{item.status_text}</p>
      </section>

      <section aria-labelledby="portal-timeline-h" className="portal-card">
        <h2 id="portal-timeline-h">Progress</h2>
        <ol className="portal-timeline">
          {item.timeline.map((t, i) => (
            <li key={`${t.status}-${i}`} aria-current={i === item.timeline.length - 1 ? "step" : undefined}>
              <span className="portal-row-title">{t.label}</span>
              {t.at ? <time dateTime={t.at} className="portal-muted">{when(t.at)}</time> : null}
              {t.note ? <p>{t.note}</p> : null}
            </li>
          ))}
        </ol>
      </section>

      {item.requested_documents.length ? (
        <section aria-labelledby="portal-docs-h" className="portal-card">
          <h2 id="portal-docs-h">Documents we need</h2>
          <p className="portal-muted">PDF or photo (JPEG, PNG, HEIC, WebP).</p>
          <ul className="portal-list">
            {item.requested_documents.map((d) => (
              <DocumentRow key={d.id} api={api} itemRef={item.ref} doc={d}
                onDone={() => { setNote(`${d.label} uploaded.`); load(); }} />
            ))}
          </ul>
        </section>
      ) : null}

      <section aria-labelledby="portal-msgs-h" className="portal-card">
        <h2 id="portal-msgs-h">Messages</h2>
        {item.messages.length ? (
          <ul className="portal-list portal-messages">
            {item.messages.map((m) => (
              <li key={m.id} className={m.from === "customer" ? "portal-msg-me" : "portal-msg-team"}>
                <p className="portal-muted">{m.from === "customer" ? "You" : branding.orgName}{m.at ? ` · ${when(m.at)}` : ""}</p>
                <p>{m.body}</p>
              </li>
            ))}
          </ul>
        ) : <p>No messages yet.</p>}
        {item.terminal ? null : (
          <form onSubmit={send} className="portal-form">
            <label htmlFor={msgId}>Your message</label>
            <textarea id={msgId} name="message" rows={3} maxLength={4000} required value={draft}
              onChange={(e) => setDraft(e.target.value)} />
            <button type="submit" className="portal-button">Send</button>
          </form>
        )}
      </section>
      <p role="status" className="portal-status">{note}</p>
      <Alert text={error} />
    </>
  );
}

export type PortalAppProps = {
  api: PortalApi;
  /** The `token` query parameter of the emailed link, when the page was opened from it. */
  token?: string | null;
  /** Called once the link's token is spent, so the host can drop it from the address bar. */
  onTokenUsed?: () => void;
  /** Start signed in (the host already knows a session exists). */
  signedIn?: boolean;
  initialRef?: string | null;
};

export function PortalApp({ api, token = null, onTokenUsed, signedIn = false, initialRef = null }: PortalAppProps) {
  const [branding, setBranding] = useState<Branding>(FALLBACK);
  const [view, setView] = useState<"signin" | "link" | "home" | "item">(
    token ? "link" : signedIn ? (initialRef ? "item" : "home") : "signin");
  const [ref, setRef] = useState<string | null>(initialRef);

  useEffect(() => { api.branding().then(setBranding).catch(() => {}); }, [api]);

  const signedInNow = () => { onTokenUsed?.(); setView("home"); };
  const open = (r: string) => { setRef(r); setView("item"); };
  const signOut = async () => { await api.signOut().catch(() => {}); setView("signin"); };

  if (view === "signin") return <Shell branding={branding}><SignIn api={api} branding={branding} onSignedIn={signedInNow} /></Shell>;
  if (view === "link" && token) {
    return (
      <Shell branding={branding}>
        <LinkLanding api={api} token={token} onSignedIn={signedInNow} onRestart={() => { onTokenUsed?.(); setView("signin"); }} />
      </Shell>
    );
  }
  return (
    <Shell branding={branding} onSignOut={signOut}>
      {view === "item" && ref
        ? <ItemView api={api} branding={branding} itemRef={ref} onBack={() => setView("home")} />
        : <ItemList api={api} branding={branding} onOpen={open} />}
    </Shell>
  );
}

export default PortalApp;
