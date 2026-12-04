"""Relay tests: no network; the GitHub call is replaced or served on loopback."""

import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "alert_relay", ROOT / "deploy/mlops/alert_relay.py"
)
relay_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(relay_module)


def alert(**overrides):
    labels = {
        "alertname": "LearnGuardDataDrift",
        "incident_kind": "data_drift",
        "scope": "demo",
        "severity": "warning",
        "run_id": "demo-1",
        "instance": "ml-exporter:9108",
    }
    labels.update(overrides.pop("labels", {}))
    value = {
        "status": "firing",
        "labels": labels,
        "annotations": {"summary": "must not be forwarded"},
        "fingerprint": "0123456789abcdef",
    }
    value.update(overrides)
    return value


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.sent = []
        self.results = []
        self.sleeps = []

    def send(self, payload):
        self.sent.append(payload)
        return self.results.pop(0) if self.results else 204

    def relay(self, **options):
        options.setdefault("token", "test-token")
        options.setdefault("repo", "owner/repo")
        return relay_module.Relay(
            send=self.send, clock=self.clock, sleep=self.sleeps.append, **options
        )

    def count(self, relay, outcome):
        return sum(v for k, v in relay.events.items() if k[3] == outcome)

    def test_payload_contains_only_contract_fields(self):
        self.assertEqual(self.relay().handle({"alerts": [alert()]}), 200)
        self.assertEqual(
            self.sent,
            [
                {
                    "event_type": "ml_incident",
                    "client_payload": {
                        "kind": "data_drift",
                        "severity": "warning",
                        "alertname": "LearnGuardDataDrift",
                        "scope": "demo",
                        "run_id": "demo-1",
                        "fingerprint": "0123456789abcdef",
                        "status": "firing",
                    },
                }
            ],
        )

    def test_missing_run_id_is_sent_as_none(self):
        item = alert()
        del item["labels"]["run_id"]
        self.relay().handle({"alerts": [item]})
        self.assertEqual(self.sent[0]["client_payload"]["run_id"], "none")

    def test_invalid_alerts_are_rejected(self):
        relay = self.relay()
        bad = [
            alert(labels={"incident_kind": "other"}),
            alert(labels={"scope": "staging"}),
            alert(labels={"alertname": "LearnGuardServiceDown"}),
            alert(labels={"run_id": "x; rm -rf /"}),
            alert(labels={"severity": "x\ny"}),
            alert(fingerprint="not hex"),
            alert(status="pending"),
            "junk",
        ]
        self.assertEqual(relay.handle({"alerts": bad}), 200)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.count(relay, "rejected"), len(bad))

    def test_cooldown_deduplicates_by_fingerprint_and_status(self):
        relay = self.relay(cooldown=600)
        relay.handle({"alerts": [alert()]})
        relay.handle({"alerts": [alert()]})
        relay.handle({"alerts": [alert(status="resolved")]})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.count(relay, "deduplicated"), 1)
        self.clock.now += 601
        relay.handle({"alerts": [alert()]})
        self.assertEqual(len(self.sent), 3)

    def test_empty_token_or_repo_disables_but_counts_and_logs(self):
        for options in ({"token": ""}, {"repo": ""}):
            relay = self.relay(**options)
            with self.assertLogs(relay_module.LOG, "INFO") as logs:
                self.assertEqual(relay.handle({"alerts": [alert()]}), 200)
            self.assertEqual(self.count(relay, "disabled"), 1)
            self.assertIn("data_drift", "".join(logs.output))
            self.assertIn("learnguard_relay_enabled 0", relay.render())
        self.assertEqual(self.sent, [])

    def test_transient_failures_are_retried_a_bounded_number_of_times(self):
        self.results = [503, 0, 429]
        relay = self.relay(attempts=3)
        self.assertEqual(relay.handle({"alerts": [alert()]}), 503)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len(self.sleeps), 2)
        # A failed delivery must not be remembered as a duplicate.
        self.assertEqual(relay.handle({"alerts": [alert()]}), 200)
        self.assertEqual(self.count(relay, "sent"), 1)

    def test_permanent_failure_is_not_retried_and_token_is_not_logged(self):
        self.results = [401]
        relay = self.relay()
        with self.assertLogs(relay_module.LOG, "INFO") as logs:
            self.assertEqual(relay.handle({"alerts": [alert()]}), 200)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.count(relay, "failed"), 1)
        self.assertNotIn("test-token", "".join(logs.output) + relay.render())

    def test_invalid_repo_is_disabled(self):
        self.assertFalse(self.relay(repo="owner/repo/../../x").enabled)

    def test_metrics_exposition(self):
        relay = self.relay()
        relay.handle({"alerts": [alert()]})
        self.assertIn(
            'learnguard_relay_events_total{kind="data_drift",scope="demo",'
            'status="firing",outcome="sent"} 1',
            relay.render(),
        )


def serve(testcase, server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    testcase.addCleanup(server.server_close)
    testcase.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


class RelayHttpTests(unittest.TestCase):
    def start(self, handler):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            self.skipTest("loopback sockets are not permitted")
        return server, serve(self, server)

    def test_real_dispatch_request_and_no_redirect_following(self):
        seen = []
        status = [204]

        class GitHub(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, self.headers["Authorization"], body))
                self.send_response(status[0])
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        _, url = self.start(GitHub)
        relay = relay_module.Relay(token="test-token", repo="owner/repo", api_url=url)
        self.assertEqual(relay.handle({"alerts": [alert()]}), 200)
        self.assertEqual(seen[0][0], "/repos/owner/repo/dispatches")
        self.assertEqual(seen[0][1], "Bearer test-token")
        self.assertEqual(json.loads(seen[0][2])["event_type"], "ml_incident")
        status[0] = 307
        relay.handle({"alerts": [alert(status="resolved")]})
        self.assertEqual(len(seen), 2)

    def test_webhook_and_metrics_endpoints(self):
        server, url = self.start(relay_module.Handler)
        server.relay = relay_module.Relay(token="", repo="")
        request = urllib.request.Request(
            url + "/alert", data=json.dumps({"alerts": [alert()]}).encode()
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
        with urllib.request.urlopen(url + "/metrics", timeout=5) as response:
            self.assertIn(b'outcome="disabled"} 1', response.read())
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(
                urllib.request.Request(url + "/alert", data=b"not json"), timeout=5
            )
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
