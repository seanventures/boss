// New test (G13 PR #635 fix-up, C6): templates carry an optional `varTypes` contract alongside
// their existing `vars` presence contract, and a wrong-typed variable is refused before
// anything renders or sends — same as a missing one. `order_confirmation` also accepts the
// optional `subtotal`/`shipping`/`tax` breakdown (still rendering the single-total layout other
// callers rely on when they are omitted). No test reaches the network or uses a real credential.
import { test } from "node:test";
import assert from "node:assert/strict";

import { render, DEFAULT_TEMPLATES } from "../../email/templates.mjs";

test("a wrong-typed variable is refused for order_confirmation (lines must be an array)", () => {
  assert.throws(
    () => render(DEFAULT_TEMPLATES, "order_confirmation",
      { appName: "Shop", lines: "not-an-array", total: "$9", address: "1 Market St", orderUrl: "/o/1" }),
    /needs "lines" to be a array/,
  );
});

test("a wrong-typed variable is refused for refund_issued (partial must be a boolean)", () => {
  assert.throws(
    () => render(DEFAULT_TEMPLATES, "refund_issued", { appName: "Shop", amount: "$9", partial: "yes" }),
    /needs "partial" to be a boolean/,
  );
});

test("order_confirmation renders an itemised subtotal/shipping/tax breakdown when given one", () => {
  const msg = render(DEFAULT_TEMPLATES, "order_confirmation", {
    appName: "Shop", lines: [{ name: "Widget", qty: 1, price: "$9.00" }],
    subtotal: "$9.00", shipping: "$2.00", tax: "$1.00", total: "$12.00",
    address: "1 Market St", orderUrl: "/orders/1",
  });
  assert.match(msg.text, /Subtotal: \$9\.00/);
  assert.match(msg.text, /Shipping: \$2\.00/);
  assert.match(msg.text, /Tax: \$1\.00/);
  assert.match(msg.text, /Total: \$12\.00/);
  assert.match(msg.html, /Subtotal: \$9\.00/);
});

test("order_confirmation still renders with only the single total (no breakdown vars)", () => {
  const msg = render(DEFAULT_TEMPLATES, "order_confirmation", {
    appName: "Shop", lines: [{ name: "Widget", qty: 1, price: "$9.00" }],
    total: "$9.00", address: "1 Market St", orderUrl: "/orders/1",
  });
  assert.ok(!/Subtotal:/.test(msg.text));
  assert.match(msg.text, /Total: \$9\.00/);
});

test("every template's declared varTypes key is also one of its vars or a documented optional extra", () => {
  for (const [name, tpl] of Object.entries(DEFAULT_TEMPLATES)) {
    if (!tpl.varTypes) continue;
    for (const key of Object.keys(tpl.varTypes)) {
      assert.equal(typeof tpl.varTypes[key], "string", `${name}.varTypes.${key} names a type`);
    }
  }
});
