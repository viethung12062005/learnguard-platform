"""The API metrics target is scraped without turning its absence into a down alert."""

import re
import unittest
from pathlib import Path

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - installed in CI Platform
    yaml = None

MLOPS = Path(__file__).resolve().parents[2] / "deploy" / "mlops"


@unittest.skipIf(yaml is None, "Requires PyYAML")
class ApiScrapeTest(unittest.TestCase):
    def test_api_metrics_are_scraped(self):
        config = yaml.safe_load((MLOPS / "prometheus.yml").read_text(encoding="utf-8"))
        jobs = {job["job_name"]: job for job in config["scrape_configs"]}
        self.assertEqual(jobs["api"]["metrics_path"], "/metrics")
        self.assertEqual(jobs["api"]["static_configs"], [{"targets": ["api:8000"]}])

    def test_no_alert_rule_can_fire_on_the_missing_endpoint(self):
        rules = yaml.safe_load((MLOPS / "alerts.yml").read_text(encoding="utf-8"))
        expressions = [rule["expr"] for group in rules["groups"] for rule in group["rules"]]
        selectors = [
            selector for expr in expressions
            for selector in re.findall(r"(?<![\w:])up(?![\w:])\s*(\{[^}]*\})?", expr)
        ]
        self.assertTrue(selectors)
        for selector in selectors:
            # Every `up` selector pins one job by equality, and never the API.
            self.assertRegex(selector, r'job="[^"]+"')
            self.assertNotIn('job="api"', selector)


if __name__ == "__main__":
    unittest.main()
