"""Local stand-in for GitHub repository_dispatch. Records payloads, never forwards them."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RECEIVED = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/dispatches":
            return self.reply(404, b"")
        self.reply(200, json.dumps(RECEIVED[-500:]).encode())

    def do_POST(self):
        if not self.path.endswith("/dispatches"):
            return self.reply(404, b"")
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        RECEIVED.append({"received_at": time.time(), "path": self.path, "body": body})
        print(json.dumps(body), flush=True)
        self.reply(204, b"")

    def reply(self, status, data):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
