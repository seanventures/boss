// The browser only ever calls this web server; /v1/packs/case-mgmt/* is proxied to the pack API,
// which binds 127.0.0.1 on the first internal port (docs/community/APP_RUNTIME_CONTRACT.md).
const apiPort = process.env.CASE_API_PORT || process.env.BOSS_SANDBOX_LOOPBACK_PORT_START || "4100";

export default {
  reactStrictMode: true,
  async rewrites() {
    return [{ source: "/v1/packs/case-mgmt/:path*", destination: `http://127.0.0.1:${apiPort}/v1/packs/case-mgmt/:path*` }];
  },
};
