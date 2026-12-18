// @vitest-environment happy-dom
import React, { act } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { BackgroundReadsSetup } from "../app/skills/mcp-background-reads";
import { cleanup, click, render } from "./_helpers/kit-render";
import { clone, installKitApi, KITS, SERVERS } from "./_helpers/kit-api";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("authorizes only the chosen agents and the reviewed reads displayed in setup", async () => {
  let saved = false;
  const calls = installKitApi(clone(KITS.fresh), (url, body) => {
    if (body?.action === "background_reads") { saved = true; return {id: "g1", expires_at: null}; }
    if (url.includes("view=background_reads")) return { connected: true, default_days: 30, needs_invocation: [], default_roles: ["validator", "other"],
      tools: ["dashboard", "sample"], grants: saved ? [{id:"g1", roles:["validator"], tools:["dashboard","sample"], expires_at:"2027-01-15"}] : [] };
  });
  const crew = ["validator", "other"].map(role_key => ({role_key, display_name:role_key}));
  const host = await render(<BackgroundReadsSetup projectId="p1" actor="owner" server={SERVERS[0]} crew={crew} onChanged={() => {}}/>);
  const details = host.querySelector("details")!;
  await act(async () => { details.open = true; details.dispatchEvent(new Event("toggle")); });
  const choices = host.querySelectorAll<HTMLInputElement>("input");
  expect(choices.length).toBe(2);
  expect([...choices].map(input => input.checked)).toEqual([true, true]);
  expect(host.textContent).toContain("30 days");
  await click(choices[1]); await click(host.querySelector("button")!);
  expect(calls.find(c => c.body?.action === "background_reads")?.body).toMatchObject({
    roles:["validator"], tools:["dashboard","sample"], project_id:"p1", server_id:SERVERS[0].id });
  expect(host.textContent).toContain("Expires");
});

it("summarizes multiple Passport changes and exposes every name in an expandable list", async () => {
  const keys = ["engineer", "validator", "reviewer"];
  installKitApi(clone(KITS.fresh), url => url.includes("view=background_reads") ?
    { connected:true, default_days:30, default_roles:keys, needs_invocation:keys, tools:["sample"], grants:[] } : undefined);
  const crew = keys.map(role_key => ({role_key, display_name:role_key}));
  const host = await render(<BackgroundReadsSetup projectId="p1" actor="owner" server={SERVERS[0]} crew={crew} onChanged={() => {}}/>);
  const main = host.querySelector("details")!;
  await act(async () => { main.open = true; main.dispatchEvent(new Event("toggle")); });
  const affected = main.querySelector(".mcp-passport-note details") as HTMLDetailsElement;
  expect(main.textContent).toContain("3 organization Passports");
  expect(affected.open).toBe(false);
  expect(affected.querySelector("summary")?.textContent).toBe("View affected agents");
  expect(affected.querySelector("p")?.textContent?.split(", ")).toHaveLength(3);
});
