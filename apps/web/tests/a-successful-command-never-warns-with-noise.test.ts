/** A command that SUCCEEDED never puts its output's chance words on the step log (video 2,
 *  round 4: "Review panel: a shell command warned — package config"); a real diagnostic line
 *  does, said as itself; a failure still says what failed. */
import { describe, expect, it } from "vitest";
import { stepLogSentence, warningLine } from "../app/workflows/step-run";

const turn = (level: string, body: string) => ({
  source: "agent_turn", kind: "turn.tool_result.Bash", level, title: "", body,
  data: { tool: "Bash", stage: "review_panel" },
}) as unknown as Parameters<typeof stepLogSentence>[0];

describe("a successful command's warning line", () => {
  it("drops tool noise: a go vet package header, an 'error' inside printed code", () => {
    expect(stepLogSentence(turn("warn", "# package config\nok  northgate/config 0.2s"))).toBeNull();
    expect(stepLogSentence(turn("warn", 'if err != nil { return errors.New("error") }'))).toBeNull();
    expect(warningLine("package config")).toBeNull();
  });

  it("keeps a real diagnostic, said as itself", () => {
    const line = stepLogSentence(turn("warn", "building…\nmain.go:12:2: warning: unused variable x"));
    expect(line).toMatch(/warned — main\.go:12:2: warning: unused variable x$/);
    expect(warningLine("npm WARN deprecated left-pad@1.0.0")).toBeNull();      // not at line start
    expect(warningLine("DeprecationWarning: x is deprecated")).toMatch(/^DeprecationWarning/);
  });

  it("a failure still says what failed", () => {
    expect(stepLogSentence(turn("error", "curl: (5) Could not resolve proxy"))).toMatch(/failed — curl/);
  });
});
