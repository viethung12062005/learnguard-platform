"""Run the real alert relay with its GitHub API URL pointed at the local stub."""

import functools
import os
import sys

sys.path.insert(0, "/opt/learnguard/deploy/mlops")

import alert_relay  # noqa: E402

url = os.environ["LG_STUB_GITHUB_URL"]
if "github.com" in url:
    raise SystemExit("The local stack must not call real GitHub.")
alert_relay.Relay = functools.partial(alert_relay.Relay, api_url=url)
alert_relay.main()
