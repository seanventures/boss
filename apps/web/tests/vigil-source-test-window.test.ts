/**
 * A source Test reads the hour before "at" (default now): a pinned sample week with no recent
 * data is tested at a time it has data, and the answer says which hour it read.
 */
import { describe, expect, it } from "vitest";
import { sourceTestBody, sourceTestWords } from "../lib/vigil";

describe("source Test window", () => {
  it("an empty 'at' is now: the server's default hour", () => {
    expect(sourceTestBody("")).toEqual({});
  });

  it("an 'at' time is the hour before it, read as UTC", () => {
    const end = Date.UTC(2026, 10, 30, 14, 0) / 1000;
    expect(sourceTestBody("2026-11-30T14:00")).toEqual({ start: end - 3600, end });
  });

  it("says which hour it read", () => {
    const end = Date.UTC(2026, 10, 30, 14, 0) / 1000;
    const base = { ok: true, query: "count(up)", series: 3, points: 180 };
    expect(sourceTestWords({ ...base, start: end - 3600, end }, end + 60)).toContain("in the last hour");
    expect(sourceTestWords({ ...base, start: end - 3600, end }, end + 86400))
      .toContain("in the hour to 30 Nov, 14:00 UTC");
  });
});
