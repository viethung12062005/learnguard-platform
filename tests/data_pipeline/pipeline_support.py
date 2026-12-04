"""Shared fakes: replay a demo scenario through the real producer and consumer."""

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for entry in (REPO_ROOT, REPO_ROOT / "deploy" / "ml", REPO_ROOT / "deploy" / "streaming"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))


class DeadLetters:
    def __init__(self):
        self.count = 0

    def send(self, *args):
        self.count += 1

    def flush(self):
        pass


class LoopbackBroker:
    """Hand every produced record straight to the lake consumer."""

    def __init__(self, consumer):
        self.consumer = consumer

    def send(self, topic, key, value, run_id):
        self.consumer.handle(topic, json.dumps(value).encode(), run_id, key, f"{topic}:0:0")

    def flush(self):
        pass


def replay(root: Path, scenario: str, run_id: str):
    """Return (manifest, rebuilt dataset directory, dead-letter count)."""
    import consumer
    import producer

    lake, output, dead_letters = root / "lake", root / "oulad_sim", DeadLetters()
    sink = consumer.LakeConsumer(lake, output, dead_letters, 0.02)
    with tempfile.TemporaryDirectory() as temporary:
        source, baseline = producer.generate_source(Path(temporary), scenario)
        producer.publish_run(
            LoopbackBroker(sink), source, lake, run_id, scenario, 4, 3, 1.0, 0, baseline=baseline,
        )
    manifest = json.loads((lake / "manifests" / f"{run_id}.json").read_text(encoding="utf-8"))
    return manifest, output / run_id, dead_letters.count
