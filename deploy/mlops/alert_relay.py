"""Forward LearnGuard incident alerts from Alertmanager to GitHub repository_dispatch.

POST /alert    Alertmanager webhook payload
GET  /metrics  Prometheus text exposition

GITHUB_DISPATCH_TOKEN and GITHUB_DISPATCH_REPO (owner/name) enable delivery; when either
is empty the relay only logs and counts events. Only the allowlisted, validated fields of
the shared incident contract leave this process. The token is never logged.
"""

import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

LOG = logging.getLogger("alert_relay")
ALERT_NAMES = {
    "data_drift": "LearnGuardDataDrift",
    "data_quarantine": "LearnGuardDataQuarantine",
    "gate_rejected": "LearnGuardGateRejected",
    "llm_degraded": "LearnGuardLLMDegraded",
    "uncertainty_spike": "LearnGuardUncertaintySpike",
    "service_down": "LearnGuardServiceDown",
}
SCOPES = ("prod", "demo")
SEVERITIES = ("critical", "warning", "info")
STATUSES = ("firing", "resolved")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
FINGERPRINT = re.compile(r"[0-9a-f]{8,64}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
MAX_BODY = 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Following a redirect would forward the Authorization header to another URL.
    def redirect_request(self, *args, **kwargs):
        return None


def client_payload(alert):
    """Return the contract payload for a valid incident alert, otherwise None."""
    if not isinstance(alert, dict) or not isinstance(alert.get("labels"), dict):
        return None
    labels = alert["labels"]
    payload = {
        "kind": labels.get("incident_kind"),
        "severity": labels.get("severity"),
        "alertname": labels.get("alertname"),
        "scope": labels.get("scope"),
        "run_id": labels.get("run_id") or "none",
        "fingerprint": alert.get("fingerprint"),
        "status": alert.get("status"),
    }
    if not all(isinstance(value, str) for value in payload.values()):
        return None
    valid = (
        payload["kind"] in ALERT_NAMES
        and payload["alertname"] == ALERT_NAMES[payload["kind"]]
        and payload["scope"] in SCOPES
        and payload["severity"] in SEVERITIES
        and payload["status"] in STATUSES
        and RUN_ID.fullmatch(payload["run_id"])
        and FINGERPRINT.fullmatch(payload["fingerprint"])
    )
    return payload if valid else None


class Relay:
    def __init__(
        self,
        token="",
        repo="",
        cooldown=600.0,
        attempts=3,
        backoff=1.0,
        timeout=5.0,
        api_url="https://api.github.com",
        send=None,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        self.token = token.strip()
        self.repo = repo.strip()
        self.enabled = bool(self.token) and bool(REPO.fullmatch(self.repo))
        self.cooldown = cooldown
        self.attempts = max(1, attempts)
        self.backoff = backoff
        self.timeout = timeout
        self.api_url = api_url.rstrip("/")
        self.send = send or self.post
        self.clock = clock
        self.sleep = sleep
        self.events = Counter()
        self.seen = {}
        self.last_success = None
        self.lock = Lock()

    def post(self, body):
        """One delivery attempt. Returns the HTTP status, or 0 for a transport error."""
        request = urllib.request.Request(
            f"{self.api_url}/repos/{self.repo}/dispatches",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "learnguard-alert-relay",
            },
            method="POST",
        )
        try:
            with urllib.request.build_opener(_NoRedirect).open(
                request, timeout=self.timeout
            ) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code
        except (OSError, http.client.HTTPException, ValueError):
            return 0

    def deliver(self, payload):
        """Return sent, failed (permanent) or retry (transient, attempts exhausted)."""
        body = {"event_type": "ml_incident", "client_payload": payload}
        for attempt in range(self.attempts):
            if attempt:
                self.sleep(self.backoff * 2 ** (attempt - 1))
            status = self.send(body)
            if 200 <= status < 300:
                return "sent"
            LOG.warning(
                "dispatch attempt %d/%d failed: status=%d", attempt + 1, self.attempts, status
            )
            if status and status != 429 and status < 500:
                return "failed"
        return "retry"

    def count(self, payload, outcome):
        key = (payload["kind"], payload["scope"], payload["status"], outcome)
        with self.lock:
            self.events[key] += 1
        LOG.info(
            "incident kind=%s scope=%s status=%s outcome=%s",
            *key,
        )

    def process(self, alert):
        """Handle one alert. Returns False when Alertmanager should retry it."""
        payload = client_payload(alert)
        if payload is None:
            with self.lock:
                self.events[("unknown", "unknown", "unknown", "rejected")] += 1
            LOG.warning("rejected an alert that does not match the incident contract")
            return True
        key = (payload["fingerprint"], payload["status"], payload["run_id"])
        with self.lock:
            now = self.clock()
            self.seen = {k: t for k, t in self.seen.items() if now - t < self.cooldown}
            duplicate = key in self.seen
            if not duplicate:
                # Reserve before sending so concurrent webhooks cannot dispatch twice.
                self.seen[key] = now
        if duplicate:
            self.count(payload, "deduplicated")
            return True
        if not self.enabled:
            self.count(payload, "disabled")
            return True
        outcome = self.deliver(payload)
        if outcome == "sent":
            self.last_success = time.time()
        else:
            with self.lock:
                self.seen.pop(key, None)
        self.count(payload, "sent" if outcome == "sent" else "failed")
        return outcome != "retry"

    def handle(self, body):
        alerts = body.get("alerts") if isinstance(body, dict) else None
        if not isinstance(alerts, list):
            return 400
        results = [self.process(alert) for alert in alerts]
        return 200 if all(results) else 503

    def render(self):
        lines = [
            "# HELP learnguard_relay_enabled GitHub dispatch is configured.",
            "# TYPE learnguard_relay_enabled gauge",
            f"learnguard_relay_enabled {int(self.enabled)}",
            "# HELP learnguard_relay_events_total Incident alerts handled by outcome.",
            "# TYPE learnguard_relay_events_total counter",
        ]
        with self.lock:
            events = sorted(self.events.items())
        for (kind, scope, status, outcome), value in events:
            lines.append(
                f'learnguard_relay_events_total{{kind="{kind}",scope="{scope}",'
                f'status="{status}",outcome="{outcome}"}} {value}'
            )
        if self.last_success is not None:
            lines.append("# TYPE learnguard_relay_last_success_timestamp_seconds gauge")
            lines.append(f"learnguard_relay_last_success_timestamp_seconds {self.last_success}")
        return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self):
        if self.path == "/metrics":
            self.reply(200, self.server.relay.render().encode())
        elif self.path == "/healthz":
            self.reply(200, b"ok\n")
        else:
            self.reply(404, b"")

    def do_POST(self):
        if self.path != "/alert":
            self.reply(404, b"")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= MAX_BODY:
                raise ValueError("body size")
            body = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            self.reply(400, b"")
            return
        self.reply(self.server.relay.handle(body), b"")

    def reply(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    relay = Relay(
        token=os.environ.get("GITHUB_DISPATCH_TOKEN", ""),
        repo=os.environ.get("GITHUB_DISPATCH_REPO", ""),
        cooldown=float(os.environ.get("INCIDENT_COOLDOWN_SECONDS") or 600),
    )
    LOG.info("relay started, dispatch %s", "enabled" if relay.enabled else "disabled")
    with ThreadingHTTPServer(("0.0.0.0", 9109), Handler) as server:
        server.relay = relay
        server.serve_forever()


if __name__ == "__main__":
    main()
