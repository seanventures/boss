import { test } from "node:test";
import assert from "node:assert/strict";
import { formatPrice } from "../src/index.mjs";

test("formatPrice reads cents as dollars", () => {
  assert.equal(formatPrice(4999), "$49.99");
  assert.equal(formatPrice(0), "$0.00");
});

test("formatPrice refuses what is not a number", () => {
  assert.throws(() => formatPrice("lots"), TypeError);
});
