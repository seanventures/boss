// The browser only ever calls this web server. /v1/packs/case-mgmt/* is a route handler
// (app/v1/packs/case-mgmt/[...path]/route.ts) that adds the session's bearer token and forwards
// to the pack API on its loopback port (lib/proxy.ts; docs/community/APP_RUNTIME_CONTRACT.md).
export default {
  reactStrictMode: true,
};
