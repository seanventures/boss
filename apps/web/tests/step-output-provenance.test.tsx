// @vitest-environment happy-dom
/**
 * BOSSAPP-1541: Console shows who wrote each output chunk (writer_principal + writer_provenance).
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;

const { StepOutputChunks, parseWriterProvenance } = await import(
  "../app/workflows/step-output-chunks"
);
const { StepOutputFacts } = await import("../app/workflows/step-run");

let root: Root | null = null;
let host: HTMLElement | null = null;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null;
  host = null;
});

async function render(el: React.ReactElement) {
  await act(async () => root!.render(el));
  return host!;
}

describe("StepOutputChunks provenance display (BOSSAPP-1541)", () => {
  it("parses canonical principal:step:id#attempt provenance including colons in principal", () => {
    const parsed = parseWriterProvenance("agent:coder:step:write#2", "agent:coder");
    expect(parsed).toEqual({
      principal: "agent:coder",
      stepId: "write",
      attempt: 2,
      raw: "agent:coder:step:write#2",
    });

    const fallback = parseWriterProvenance("custom-label", "worker:w1");
    expect(fallback.principal).toBe("worker:w1");
    expect(fallback.stepId).toBeNull();
    expect(fallback.attempt).toBeNull();
  });

  it("renders a visible writer badge and canonical provenance on every output chunk", async () => {
    const chunks = [
      {
        id: "sout_1",
        seq: 1,
        attempt: 1,
        stream: "stdout",
        content: "Running pytest suite...",
        writer_principal: "agent:coder",
        writer_provenance: "agent:coder:step:test#1",
      },
      {
        id: "sout_2",
        seq: 2,
        attempt: 1,
        stream: "stderr",
        content: "1 warning emitted",
        writer_principal: "worker:runner-2",
        writer_provenance: "worker:runner-2:step:test#1",
      },
    ];

    const container = await render(<StepOutputChunks chunks={chunks} />);
    const rows = container.querySelectorAll('[data-testid="dw-step-output-chunk"]');
    expect(rows.length).toBe(2);

    const writers = Array.from(
      container.querySelectorAll('[data-testid="dw-step-output-writer"]'),
    ).map((el) => ({
      text: el.textContent,
      principal: el.getAttribute("data-principal"),
      provenance: el.getAttribute("data-provenance"),
      title: el.getAttribute("title"),
    }));
    expect(writers).toEqual([
      {
        text: "agent:coder",
        principal: "agent:coder",
        provenance: "agent:coder:step:test#1",
        title: "Written by agent:coder:step:test#1",
      },
      {
        text: "worker:runner-2",
        principal: "worker:runner-2",
        provenance: "worker:runner-2:step:test#1",
        title: "Written by worker:runner-2:step:test#1",
      },
    ]);

    const provenances = Array.from(
      container.querySelectorAll('[data-testid="dw-step-output-provenance"]'),
    ).map((el) => el.textContent);
    expect(provenances).toEqual([
      "agent:coder:step:test#1",
      "worker:runner-2:step:test#1",
    ]);

    const contents = Array.from(
      container.querySelectorAll('[data-testid="dw-step-output-content"]'),
    ).map((el) => el.textContent);
    expect(contents).toEqual(["Running pytest suite...", "1 warning emitted"]);
  });

  it("renders empty state when no chunks exist", async () => {
    const container = await render(<StepOutputChunks chunks={[]} />);
    expect(container.textContent).toContain("No output recorded");
    expect(container.querySelectorAll('[data-testid="dw-step-output-chunk"]').length).toBe(0);
  });

  it("wires into StepOutputFacts when chunks are provided without breaking existing callers", async () => {
    const containerWithoutChunks = await render(
      <StepOutputFacts facts={[{ label: "Summary", value: "All green" }]} details={[]} />,
    );
    expect(containerWithoutChunks.querySelector('[data-testid="dw-step-output-chunks"]')).toBeNull();

    const containerWithChunks = await render(
      <StepOutputFacts
        facts={[{ label: "Summary", value: "All green" }]}
        details={[]}
        chunks={[
          {
            id: "sout_9",
            seq: 1,
            attempt: 2,
            stream: "event",
            content: "checkpoint saved",
            writer_principal: "capability:build",
            writer_provenance: "capability:build:step:write#2",
          },
        ]}
      />,
    );
    const writer = containerWithChunks.querySelector('[data-testid="dw-step-output-writer"]');
    expect(writer?.textContent).toBe("capability:build");
    expect(writer?.getAttribute("data-provenance")).toBe("capability:build:step:write#2");
  });
});
