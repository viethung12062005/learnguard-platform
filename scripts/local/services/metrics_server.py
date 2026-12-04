"""Serve the container metrics file written by scripts/local/container_metrics.py."""

import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SOURCE = Path("/metrics/containers.prom")
MAX_AGE = 60


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            return self.reply(200, b"ok\n")
        try:
            # A dead writer must read as a failed scrape, not as every container being gone.
            if time.time() - SOURCE.stat().st_mtime > MAX_AGE:
                return self.reply(503, b"stale\n")
            self.reply(200, SOURCE.read_bytes())
        except OSError:
            self.reply(503, b"missing\n")

    def reply(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
