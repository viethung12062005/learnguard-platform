"""Topic retention is configurable and applied to existing topics too."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

TOPICS = Path(__file__).resolve().parents[2] / "deploy" / "streaming" / "topics.sh"
STUB = '#!/bin/sh\nprintf \'%s %s\\n\' "${0##*/}" "$*" >> "$STUB_LOG"\n'


class TopicRetentionTest(unittest.TestCase):
    def run_topics(self, **settings):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("kafka-topics.sh", "kafka-configs.sh"):
                (root / name).write_text(STUB, encoding="utf-8")
                (root / name).chmod(0o755)
            log = root / "calls"
            log.touch()
            result = subprocess.run(
                ["sh", str(TOPICS)], capture_output=True, text=True, check=False,
                env={**os.environ, "KAFKA_BIN": temporary, "STUB_LOG": str(log), **settings},
            )
            return result.returncode, log.read_text(encoding="utf-8").splitlines()

    def retention(self, calls, command, topic):
        line = next(line for line in calls if line.startswith(command) and f" {topic} " in line)
        return line.rsplit("retention.ms=", 1)[1]

    def test_default_keeps_the_demo_topics_for_seven_days(self):
        code, calls = self.run_topics()
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 8)
        for topic in ("lg.vle.events", "lg.registrations", "lg.pipeline.events", "lg.vle.events.dlq"):
            for command in ("kafka-topics.sh", "kafka-configs.sh"):
                self.assertEqual(self.retention(calls, command, topic).split()[0], "604800000")

    def test_retention_is_configurable_and_validated(self):
        code, calls = self.run_topics(DEMO_TOPIC_RETENTION_MS="3600000")
        self.assertEqual(code, 0)
        self.assertEqual(self.retention(calls, "kafka-configs.sh", "lg.vle.events.dlq"), "3600000")
        self.assertEqual(self.retention(calls, "kafka-configs.sh", "lg.pipeline.events"), "604800000")
        for bad in ("-1", "0", "1d"):
            with self.subTest(value=bad):
                self.assertEqual(self.run_topics(DEMO_TOPIC_RETENTION_MS=bad), (2, []))


if __name__ == "__main__":
    unittest.main()
