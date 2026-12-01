// The Findings table shows the item id in its own column: a gap's title says what is missing,
// once ("AC-3 missing: gwlint CLI …" read the id twice on camera).
import { describe, expect, it } from "vitest";

import { findingTitle } from "../lib/acceptance";

describe("a gap finding's title", () => {
  it("drops its item id and keeps the word for what is wrong", () => {
    expect(findingTitle("AC-3 missing: gwlint CLI validates tenant YAML")).toBe("Missing: gwlint CLI validates tenant YAML");
    expect(findingTitle("Must-have 2 partial: rate limits per tenant")).toBe("Partial: rate limits per tenant");
    expect(findingTitle("AC-12 not judged: hot reload keeps the last good config")).toBe("Not judged: hot reload keeps the last good config");
  });
  it("leaves every other title as it was", () => {
    expect(findingTitle("Shipped file config/tenants/a.yaml fails the project's own check gwlint — E2 exit 1"))
      .toBe("Shipped file config/tenants/a.yaml fails the project's own check gwlint");
    expect(findingTitle("AC-3 is about the CLI")).toBe("AC-3 is about the CLI");
  });
});
