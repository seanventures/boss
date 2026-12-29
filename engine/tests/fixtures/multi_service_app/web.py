"""The fixture's web server: binds $PORT and renders data it reads from the internal API at
request time (never at build time), with an 'unavailable' state when the API does not answer."""
import http.server
import os
import urllib.request

PORT = int(os.environ["PORT"])
API = f"http://127.0.0.1:{os.environ.get('BOSS_SANDBOX_LOOPBACK_PORT_START') or 4100}"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            body = b"ok"
        else:
            try:
                with urllib.request.urlopen(API + "/data", timeout=2) as r:
                    body = b"<html><body>" + r.read() + b"</body></html>"
            except OSError as exc:
                print(f"api fetch failed: connect ECONNREFUSED 127.0.0.1:{API.rsplit(':', 1)[1]} ({exc})",
                      flush=True)
                body = b"<html><body>Categories are unavailable right now</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        return


http.server.HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
