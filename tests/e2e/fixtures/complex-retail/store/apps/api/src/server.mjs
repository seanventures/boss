import http from "node:http";
import { handle } from "./app.mjs";

const host = process.env.HOST || "127.0.0.1";
const port = Number(process.env.PORT || 4100);
http.createServer((req, res) => { handle(req, res); }).listen(port, host, () => {
  console.log(`[api] listening on http://${host}:${port}`);
});
