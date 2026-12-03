// @vitest-environment happy-dom
/** STOPPING A RUN ASKS FIRST, AND THE CREDITS WAIT FOR A FINISH (video 2, round 4): one press of
 *  "Stop this run" cancelled the run, and then "Made by / Credits" opened over the screen — the
 *  Credits open by themselves when a watched run stops being live, and a stopped run qualified. */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { shipItChain } from "./_helpers/run-acts-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;
vi.mock("../app/workflows/studio-parts", () => import("./_helpers/studio-parts-stub"));

const { RunActionsBar } = await import("../app/delivery-workflows-ui");
const { toChain } = await import("../app/agents/act-wire");
const { CreditsButton } = await import("../app/agents/run-credits");

let root: Root | null = null;
let host: HTMLElement | null = null;
beforeEach(() => { try { window.sessionStorage.clear(); } catch { /* none */ } });
afterEach(() => { act(() => root?.unmount()); host?.remove(); root = null; host = null; });
function render(node: React.ReactNode): HTMLElement {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  act(() => root!.render(node));
  return host;
}
const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLButtonElement | null;

function liveRun() {
  return { id: "wfr_1", status: "running", workflow_key: "onboard_config_file", workflow_name: "Onboard a config file",
           version: 2, steps: [], step_count: 0, steps_done: 0, current_step: null, waiting_on: null,
           blocked_reason: null, error: null, updated_at: null,
           actions: [{ key: "stop", label: "Stop this run", enabled: true, reason: null },
                     { key: "stop_and_rerun", label: "Stop and run again", enabled: true, reason: null }] };
}

describe("Stop this run", () => {
  it("asks in place; nothing is sent until the second press", () => {
    const stop = vi.fn();
    const handlers = { recheck: vi.fn(), stop, stop_and_rerun: vi.fn(), rerun: vi.fn(), remove: vi.fn(),
                       build_on_research: vi.fn(), accept_code_change: vi.fn(), migrate_to_running_code: vi.fn() };
    render(<RunActionsBar run={liveRun() as never} busy={null} handlers={handlers} />);
    act(() => q("dw-stop")!.click());
    expect(stop).not.toHaveBeenCalled();
    expect(q("dw-stop-confirm")).not.toBeNull();
    act(() => q("dw-stop-keep")!.click());
    expect(q("dw-stop-confirm")).toBeNull();
    expect(stop).not.toHaveBeenCalled();
    act(() => q("dw-stop")!.click());
    act(() => q("dw-stop-yes")!.click());
    expect(stop).toHaveBeenCalledTimes(1);
  });
});

describe("the Credits", () => {
  const CHAIN = toChain(shipItChain());

  it("do not open by themselves when a watched run is stopped", () => {
    render(<CreditsButton chain={CHAIN} runId="wfr_s" projectId="p1" viewer="ceo" title="T" live />);
    act(() => root!.render(<CreditsButton chain={CHAIN} runId="wfr_s" projectId="p1" viewer="ceo" title="T"
                                          live={false} endedHow="cancelled" />));
    expect(q("ag-credits")).toBeNull();
    expect(q("ag-credits-open")).not.toBeNull();       // still one press away
  });

  it("still open by themselves when a watched run completes", () => {
    render(<CreditsButton chain={CHAIN} runId="wfr_c" projectId="p1" viewer="ceo" title="T" live />);
    act(() => root!.render(<CreditsButton chain={CHAIN} runId="wfr_c" projectId="p1" viewer="ceo" title="T"
                                          live={false} endedHow="completed" />));
    expect(q("ag-credits")).not.toBeNull();
  });
});
