import { test } from "node:test";
import assert from "node:assert/strict";
import { apiBase } from "../lib/api.mjs";

test("apiBase reads LUMEN_API_URL without a trailing slash", () => {
  assert.equal(apiBase({ LUMEN_API_URL: "http://127.0.0.1:21000/" }), "http://127.0.0.1:21000");
});

test("apiBase falls back to the API's local default", () => {
  assert.equal(apiBase({}), "http://127.0.0.1:4100");
});
