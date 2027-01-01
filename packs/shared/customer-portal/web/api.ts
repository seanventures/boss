/**
 * The portal web app's client for server/http.mjs. Same origin, cookie session (HttpOnly, so
 * this code never sees it), JSON only.
 */

export type Branding = {
  orgName: string;
  logoUrl: string;
  primaryColor: string;
  supportEmail: string;
  labels: { item: string; items: string };
};

export type ItemSummary = {
  ref: string;
  kind: string;
  title: string;
  status: string;
  status_label: string;
  updated_at: string | null;
};

export type TimelineEntry = { at: string | null; status: string; label: string; note: string | null };

export type RequestedDocument = {
  id: string;
  label: string;
  description: string | null;
  due_at: string | null;
  status: "requested" | "received" | "accepted" | "rejected";
  filename: string | null;
};

export type Message = { id: string; at: string | null; from: "customer" | "team"; body: string };

export type Item = ItemSummary & {
  status_text: string;
  terminal: boolean;
  opened_at: string | null;
  timeline: TimelineEntry[];
  requested_documents: RequestedDocument[];
  messages: Message[];
};

export type Notification = {
  id: string;
  item_ref: string;
  event: string;
  title: string;
  body: string;
  created_at: string;
  read: boolean;
};

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) {
    super(message);
  }
}

export type PortalApi = {
  branding(): Promise<Branding>;
  requestSignIn(contact: string): Promise<{ message: string }>;
  redeemLink(token: string): Promise<void>;
  redeemCode(contact: string, code: string): Promise<void>;
  signOut(): Promise<void>;
  items(): Promise<ItemSummary[]>;
  item(ref: string): Promise<Item>;
  upload(ref: string, documentId: string, file: { filename: string; content_type: string; data_base64: string }): Promise<RequestedDocument>;
  postMessage(ref: string, body: string): Promise<Message>;
  notifications(): Promise<Notification[]>;
  markRead(id: string): Promise<void>;
};

export function httpApi(base = "/portal/api", fetchImpl: typeof fetch = fetch): PortalApi {
  async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
    const res = await fetchImpl(base + path, {
      method,
      credentials: "same-origin",
      headers: body === undefined ? {} : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(res.status, data.error || "error", data.message || "Something went wrong.");
    return data as T;
  }
  const e = encodeURIComponent;
  return {
    branding: () => call("GET", "/branding"),
    requestSignIn: (contact) => call("POST", "/sign-in", { contact }),
    redeemLink: async (token) => { await call("POST", "/sign-in/link", { token }); },
    redeemCode: async (contact, code) => { await call("POST", "/sign-in/code", { contact, code }); },
    signOut: async () => { await call("POST", "/sign-out", {}); },
    items: async () => (await call<{ items: ItemSummary[] }>("GET", "/items")).items,
    item: (ref) => call("GET", `/items/${e(ref)}`),
    upload: (ref, id, file) => call("POST", `/items/${e(ref)}/documents/${e(id)}`, file),
    postMessage: (ref, body) => call("POST", `/items/${e(ref)}/messages`, { body }),
    notifications: async () => (await call<{ notifications: Notification[] }>("GET", "/notifications")).notifications,
    markRead: async (id) => { await call("POST", `/notifications/${e(id)}/read`, {}); },
  };
}

/** A File as base64, in chunks (a large scan must not blow the call stack). */
export async function fileToBase64(file: Blob): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}
