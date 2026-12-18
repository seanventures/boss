// @vitest-environment happy-dom
import React from "react";
import {afterEach, expect, it, vi} from "vitest";
import {TaskConnectorAccess} from "../app/vigil/task-connector-access";
import type {VigilTask} from "../lib/vigil";
import {cleanup, click, render} from "./_helpers/kit-render";

const api = vi.hoisted(() => ({authorize: vi.fn(), refresh: vi.fn(), standing: "none", granted: false, optedOut: false, needsPassport: true}));
vi.mock("../lib/kit-api", () => ({mcpApi:{authorizeReads:api.authorize}}));
vi.mock("../components/gated", () => ({useGate:()=>({allowed:true})}));
vi.mock("../app/vigil/kit", () => ({
  Btn: ({children,onClick,disabled}: any) => <button disabled={disabled} onClick={onClick}>{children}</button>,
  Card: ({children}: any) => <section>{children}</section>, ReadError: () => null, useHere: () => () => "/settings",
  useVigilRead: (url: string) => {
    const roles = ["vigil_validator","vigil_root_cause"];
    const tools = ["dashboard","query"];
    const data = url?.includes("/sources") ? {sources:[{id:"source",kind:"mcp",config:{server_id:"server",dashboard_tool:tools[0],query_tool:tools[1]}}]} :
      url?.includes("background_reads") ? {vigil_delegation_state:api.standing,connected:true, default_days:30,tools:[...tools,"other"],default_roles:api.optedOut ? roles.slice(1) : roles,
        needs_invocation:api.needsPassport ? roles : [],grants:api.granted ? [{roles,tools,expires_at:"2027-01-14"}] : []} :
      {items:[{id:"server",name:"Metrics",credential_policy:"per_user",references:{agents:roles.map(role_key=>({role_key,tools}))}}]};
    return {data,error:null,refresh:api.refresh};
  }
}));
const task = {id:"task",project_id:"project",definition:{source_id:"source"},schedule:null} as VigilTask;
afterEach(()=>{cleanup(); vi.clearAllMocks(); api.standing="none"; api.granted=false; api.optedOut=false; api.needsPassport=true;});

it("authorizes only the task roles and the metric tools even when the connector exposes more", async () => {
  api.authorize.mockResolvedValue({ok:true,data:{id:"grant"}});
  const host=await render(<TaskConnectorAccess task={task} actor="person" onChanged={()=>{}}/>);
  expect(host.textContent).toContain("30 days");
  expect(host.textContent).toContain("organization Passports");
  await click(host.querySelector("button")!);
  expect(api.authorize).toHaveBeenCalledWith("project","person","server",["vigil_validator","vigil_root_cause"],["dashboard","query"],true);
});

it("reuses the live grant for another on-demand task", async () => {
  api.granted=true; api.needsPassport=false;
  const host=await render(<TaskConnectorAccess task={task} actor="person" onChanged={()=>{}}/>);
  expect(host.textContent).toContain("Reads authorized");
  expect(host.querySelector("button")).toBeNull();
});
it("preserves an explicit project opt-out", async () => {
  api.optedOut=true;
  const host=await render(<TaskConnectorAccess task={task} actor="person" onChanged={()=>{}}/>);
  expect(host.textContent).toContain("Enable the task agents");
  expect(host.querySelector("button")).toBeNull();
});

it("recognizes a standing Vigil delegation without another authorization", async () => {
  api.standing="ok"; api.needsPassport=false;
  const host=await render(<TaskConnectorAccess task={task} actor="person" onChanged={()=>{}}/>);
  expect(host.textContent).toContain("Reads authorized");
  expect(host.querySelector("button")).toBeNull();
});
it("respects an explicitly restricted standing Vigil delegation", async () => {
  api.standing="restricted";
  const host=await render(<TaskConnectorAccess task={task} actor="person" onChanged={()=>{}}/>);
  expect(host.textContent).toContain("delegation is restricted");
  expect(host.querySelector("button")).toBeNull();
});
