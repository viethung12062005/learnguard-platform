import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/streaming"))

from consumer import LakeConsumer, commit_flushed
from contract import (
    EVENTS,
    PIPELINE,
    REGISTRATIONS,
    Catalog,
    invalid_ratio,
    student_key,
)
from producer import publish_run

RUN = "demo-test"


class MemoryBroker:
    def __init__(self):
        self.records = []

    def send(self, topic, key, payload, run_id):
        self.records.append((topic, json.dumps(payload).encode(), run_id, key))

    def flush(self):
        pass


class StreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "base"
        self.source.mkdir()
        tables = {
            "courses": "code_module,code_presentation,module_presentation_length\nAAA,2013B,240\n",
            "vle": "code_module,code_presentation,id_site,activity_type\nAAA,2013B,10,resource\n",
            "studentInfo": "code_module,code_presentation,id_student\nAAA,2013B,42\n",
            "assessments": "id_assessment\n1\n",
            "studentAssessment": "id_assessment,id_student\n1,42\n",
            "studentRegistration": (
                "code_module,code_presentation,id_student,date_registration,date_unregistration\n"
                "AAA,2013B,42,-3,\n"
            ),
            "studentVle": (
                "code_module,code_presentation,id_student,id_site,date,sum_click\n"
                "AAA,2013B,42,10,1,4\nAAA,2013B,42,10,22,8\nAAA,2013B,42,10,29,9\n"
            ),
        }
        for name, contents in tables.items():
            (self.source / f"{name}.csv").write_text(contents)
        self.lake = self.root / "lake"
        self.output = self.root / "output"
        self.broker = MemoryBroker()
        self.dlq = MemoryBroker()

    def produce(self, scenario="baseline_no_drift"):
        clock = []
        publish_run(self.broker, self.source, self.lake, RUN, scenario, 4, 3, 1.0, 5,
                    sleep=clock.append)
        self.assertEqual(clock, [5, 5, 5, 5])
        return self.broker.records

    def consume(self, handler, record):
        topic, value, run_id, key = record
        handler.handle(topic, value, run_id, key)

    def manifest(self):
        return json.loads((self.lake / "manifests" / f"{RUN}.json").read_text())

    def test_contract_types_window_and_references(self):
        records = self.produce()
        topic, raw, _, key = next(row for row in records if row[0] == EVENTS)
        item = json.loads(raw)
        self.assertEqual(topic, EVENTS)
        self.assertEqual(key, student_key(42))
        catalog = Catalog(self.source)
        self.assertIsNone(catalog.validate(EVENTS, item, 4))
        for field, value in (
            ("sum_click", -1), ("sum_click", True), ("sum_click", "5"),
            ("sim_week", 4), ("date", 28), ("student_key", "xyz"),
            ("student_key", "aaaaaaaaaaaaaaaa"), ("code_presentation", "2014A"),
            ("id_site", 99), ("event_ts", "2026-09-01T00:00:00"),
        ):
            self.assertIsNotNone(catalog.validate(EVENTS, item | {field: value}, 4), field)

    def test_flush_wait_for_all_topics_and_rebuild(self):
        records = self.produce()
        self.assertEqual([row[0] for row in records],
                         [PIPELINE, REGISTRATIONS, EVENTS, EVENTS, PIPELINE])
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        for record in [records[2], records[0], records[4], records[1]]:
            self.consume(handler, record)
        self.assertEqual(self.manifest()["status"], "running")
        self.assertTrue((self.lake / "raw" / RUN / "week=01" / "events.jsonl").is_file())
        self.consume(handler, records[3])
        self.assertEqual(self.manifest()["status"], "complete")
        self.assertEqual(self.manifest()["counts"],
                         {"events": 2, "registrations": 1, "invalid": 0, "dlq": 0})
        result = self.output / RUN
        self.assertEqual(len(list(result.glob("*.csv"))), 7)
        with (result / "studentVle.csv").open() as file:
            rows = list(csv.DictReader(file))
        self.assertEqual([(r["date"], r["id_student"], r["sum_click"]) for r in rows],
                         [("1", "42", "4"), ("22", "42", "8")])
        for record in records:
            self.consume(LakeConsumer(self.lake, self.output, self.dlq, 0.02), record)
        self.assertEqual(self.manifest()["counts"]["events"], 2)

    def test_restart_replays_partial_run(self):
        records = self.produce()
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        for record in records[:-1]:
            self.consume(handler, record)
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        for record in records:
            self.consume(handler, record)
        self.assertEqual(self.manifest()["status"], "complete")
        self.assertEqual(self.manifest()["counts"]["events"], 2)

    def test_offsets_wait_for_terminal_snapshot_and_successful_flush(self):
        records = self.produce()
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        consumer = Mock()
        consumer.commit.return_value = []
        for record in records[:-1]:
            self.consume(handler, record)
        self.assertFalse(commit_flushed(consumer, handler))
        consumer.commit.assert_not_called()
        self.consume(handler, records[-1])
        flush = handler.flush
        handler.flush = Mock(side_effect=OSError("disk full"))
        with self.assertRaises(OSError):
            commit_flushed(consumer, handler)
        consumer.commit.assert_not_called()
        handler.flush = flush
        self.assertTrue(commit_flushed(consumer, handler))
        consumer.commit.assert_called_once_with(asynchronous=False)

    def test_invalid_ratio_counts_each_rejection_once(self):
        self.assertEqual(invalid_ratio({"events": 3, "registrations": 3, "invalid": 2, "dlq": 2}), 0.25)
        self.assertIsNone(invalid_ratio({"events": 0, "registrations": 0, "invalid": 0, "dlq": 0}))

    def test_corrupted_feed_quarantines_without_publishing_dataset(self):
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        for record in self.produce("corrupted_feed_quarantine"):
            self.consume(handler, record)
        self.assertEqual(self.manifest()["status"], "quarantined")
        self.assertEqual(self.manifest()["counts"]["invalid"], 1)
        self.assertEqual(len(self.dlq.records), 1)
        self.assertIn("sum_click", json.loads(self.dlq.records[0][1])["reason"])
        self.assertFalse((self.output / RUN).exists())

    def test_malformed_json_goes_to_dlq_with_run_header(self):
        records = self.produce()
        handler = LakeConsumer(self.lake, self.output, self.dlq, 0.02)
        for topic, raw, run_id, key in records:
            handler.handle(topic, b"{" if topic == EVENTS else raw, run_id, key)
        self.assertEqual(self.manifest()["status"], "quarantined")
        self.assertEqual(self.manifest()["counts"]["dlq"], 2)


if __name__ == "__main__":
    unittest.main()
