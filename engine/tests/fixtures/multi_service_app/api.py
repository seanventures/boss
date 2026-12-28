"""The fixture's internal API: binds 127.0.0.1 on the contract's first internal port."""
import http.server
import json
import os

PORT = int(os.environ.get("BOSS_SANDBOX_LOOPBACK_PORT_START") or 4100)
SEEDED = os.path.join(os.environ.get("HOME", "."), "seeded.txt")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            status, body = 200, b"ok"
        elif self.path == "/readyz":
            ready = os.path.exists(SEEDED)
            status, body = (200, b"ready") if ready else (503, b"not seeded")
        elif self.path == "/data":
            status, body = 200, json.dumps({"categories": ["mugs", "lamps"]}).encode()
        else:
            status, body = 404, b"no route"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        return


with open(os.path.join(os.environ.get("HOME", "."), "api.pid"), "w") as f:
    f.write(str(os.getpid()))
http.server.HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
