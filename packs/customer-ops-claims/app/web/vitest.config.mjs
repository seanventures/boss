// The claims screens' unit tests. No package imports here: inside the BOSS repo these tests
// borrow apps/web's vitest and happy-dom (no second install); the screens themselves are plain
// ES modules with no dependencies and no build step.
export default {
  test: { environment: "happy-dom", include: ["tests/**/*.test.mjs"] },
};
