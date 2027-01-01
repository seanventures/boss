// No package imports here: inside the BOSS repo the portal borrows apps/web's node_modules (no
// second install); copied into a pack app, that app's own node_modules win. Server tests run
// in node (`// @vitest-environment node` at their top), the web tests in happy-dom.
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const own = join(here, "node_modules");
const borrowed = resolve(here, "../../../apps/web/node_modules");
const modules = existsSync(join(own, "react")) ? own : borrowed;

export default {
  root: here,
  esbuild: { jsx: "automatic" },
  resolve: {
    alias: [
      { find: /^react-dom(\/.*)?$/, replacement: join(modules, "react-dom") + "$1" },
      { find: /^react(\/.*)?$/, replacement: join(modules, "react") + "$1" },
    ],
  },
  test: { environment: "happy-dom", include: ["tests/**/*.test.{mjs,ts,tsx}"] },
};
