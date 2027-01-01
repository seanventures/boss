// @vitest-environment node
// The store contract (store-contract.mjs) on the memory store. The same cases run on the
// Postgres store over a real database in CI's P0 tier, through tests/pg-bridge.mjs
// (engine/tests/packs/test_customer_portal_pg_store.py).
import { describe, expect, it } from "vitest";

import { createMemoryStore, createPgStore } from "../server/store.mjs";
import { STORE_CASES } from "./store-contract.mjs";

describe("memory store", () => {
  it.each(STORE_CASES)("%s", async (_name, run) => {
    await run(createMemoryStore());
  });
});

it("the Postgres store refuses to start without a query function", () => {
  expect(() => createPgStore({})).toThrow(/query/);
});
