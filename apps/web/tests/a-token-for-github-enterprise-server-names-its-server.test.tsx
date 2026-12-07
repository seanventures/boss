// @vitest-environment happy-dom
/**
 * A TOKEN FOR GITHUB ENTERPRISE SERVER NAMES ITS SERVER (BOSSAPP-1593, gap 10).
 *
 * A design partner's gateway repository is on their GitHub Enterprise Server. The console had no
 * field for its address: the guide sent them to .env or the API. Setup › GitHub › Add a GitHub
 * account › Paste an access token now has "GitHub Enterprise Server" with the server's address:
 *   Server address → POST /v1/setup/repository/token  body.server_url
 * (the engine checks the token there and keeps the connection on that server:
 * setup_actions.server_api_base). Empty, the body carries no server_url, as before; and the
 * github.com "Create token" link gives way to where the token is made on their server.
 */
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AreaShownContext } from "../lib/area-shown";
import type { SetupView } from "../lib/setup-types";
import { click, fakeApi, flush, q, type, type Mounted } from "./_helpers/setup-board";
import { board } from "./_helpers/setup-fixtures";

let mounted: Mounted | null = null;
afterEach(() => { mounted?.unmount(); mounted = null; vi.unstubAllGlobals(); });

async function mount(view: SetupView): Promise<Mounted> {
  window.history.replaceState(null, "", "/?area=setup");
  const { SetupBoard } = await import("../app/setup/setup-board");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<AreaShownContext.Provider value={true}><SetupBoard projectId="p" initialView={view} layout="setup" /></AreaShownContext.Provider>);
  });
  await flush();
  mounted = { root, container, unmount: () => { act(() => root.unmount()); container.remove(); } };
  return mounted;
}

async function openTokenForm(view: SetupView) {
  const { container } = await mount(view);
  await click(q(container, "su-add-account-open"));
  const panel = q(document.body, "su-add-account")!;
  await click(q(panel, "ga-other-token"));
  return panel;
}

const FOUND = { status: 200, body: { account_login: "gw-bot", expires_at: null, connection_id: "ghc9",
  repos: [{ full_name: "platform/gateway", private: true, default_branch: "main", owner_type: "Organization" }] } };

describe("Paste an access token › GitHub Enterprise Server", () => {
  it("sends the server's address with the token", async () => {
    const view = board();
    const api = fakeApi(view);
    api.answer = (call) => (call.op === "repo_token" ? FOUND : null);
    const panel = await openTokenForm(view);
    expect(q(panel, "su-account-create-token")).not.toBeNull();
    await type(q(panel, "su-account-ghes-url"), "https://github.example.com");
    expect(q(panel, "su-account-create-token")).toBeNull();
    expect(q(panel, "su-account-ghes-token-hint")!.textContent).toContain("Personal access tokens");
    await type(q(panel, "su-account-token"), "ghp_not_a_real_token_000000000000");
    await click(q(panel, "su-account-continue"));
    const sent = api.calls.find((c) => c.op === "repo_token")!;
    expect(sent.body.server_url).toBe("https://github.example.com");
    expect(q(panel, "su-add-account-body")!.getAttribute("data-step")).toBe("2");
    expect(document.body.innerHTML).not.toContain("ghp_not_a_real_token");
  });

  it("sends no server_url when the field is empty", async () => {
    const view = board();
    const api = fakeApi(view);
    api.answer = (call) => (call.op === "repo_token" ? FOUND : null);
    const panel = await openTokenForm(view);
    await type(q(panel, "su-account-token"), "ghp_not_a_real_token_000000000000");
    await click(q(panel, "su-account-continue"));
    const sent = api.calls.find((c) => c.op === "repo_token")!;
    expect("server_url" in sent.body).toBe(false);
  });
});
