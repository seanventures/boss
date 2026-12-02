/**
 * A machine marker BOSS writes into a body it posts (`<!-- boss:notify:wfr_…:not_passing -->`,
 * one comment per run and step) is an HTML comment: GitHub hides it, and so does every renderer
 * BOSS ships (video 2, round 3: change #29's conversation showed it raw). Fenced code is kept.
 */
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { Markdown, withoutHtmlComments } from "../app/markdown";

const BODY = "**Not onboarded: Lumen Pay**\n\n| ID | Level |\n|---|---|\n| V-05 | P0 |\n\n"
  + "Run: wfr_43a1aa046b3c45ea9736\n\n<!-- boss:notify:wfr_43a1aa046b3c45ea9736:not_passing -->";

describe("an HTML comment in a posted body", () => {
  it("is never rendered, the rest is", () => {
    const out = renderToStaticMarkup(<Markdown text={BODY} />);
    expect(out).not.toContain("boss:notify");
    expect(out).not.toContain("&lt;!--");
    expect(out).toContain("V-05");
    expect(out).toContain("wfr_43a1aa046b3c45ea9736");
  });

  it("hides a multi-line comment inline too, and keeps one inside fenced code", () => {
    expect(withoutHtmlComments("a <!-- x\ny --> b")).toBe("a  b");
    const fenced = "```\n<!-- keep -->\n```";
    expect(withoutHtmlComments(fenced)).toBe(fenced);
  });
});
