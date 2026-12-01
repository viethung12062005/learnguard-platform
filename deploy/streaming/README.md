# Run the Kafka demo and verify the OULAD dataset

**Owner** LearnGuard Data Engineering

The `demo` profile runs Kafka in KRaft mode, the read-only Kafbat UI, and two
streaming services on the ARM64 VM. Kafka listens at `kafka:9092` inside Docker.
Nginx serves the UI at `/kafka/` after the Basic Auth location is configured.
The producer and consumer need outbound HTTPS to install pinned wheels from PyPI
into temporary virtual environments at startup.

## Run a scenario

1. Once the app and MLOps stack are ready, use the VM CLI to start the demo and
   give each scenario a unique run ID.

   ```bash
   bash scripts/oci/demo.sh up
   bash scripts/oci/demo.sh scenario gradual_covariate_drift --week 3 --magnitude 1 --run-id demo-drift-01
   ```

   The producer uses the batch simulator by default and replays four weeks at
   five seconds per simulated week. When invoking a running producer directly,
   use `--fast` to skip the delay or `--source oulad` to replay CSVs from
   `/mnt/data/oulad`. The new-cohort and rejected-challenger scenarios require
   the simulator so their cohort and labels match the batch scenarios.

   ```bash
   docker exec lg-stream-producer /tmp/lg-stream-venv/bin/python \
     /opt/learnguard/streaming/producer.py --fast --source oulad \
     --scenario baseline_no_drift --run-id demo-oulad-01
   ```

   `--drift-week` sets the first week with changed VLE behavior.
   `--drift-magnitude 1` applies the simulator's full click shift from that week.
   Registration, student, and assessment rows use the full scenario cohort.
   For original CSV replay, gradual drift scales click counts by `1 + magnitude`
   from the selected week onward.

2. Open `/kafka/` and filter messages by run ID. The VLE topic contains one record
   per source click row in the demo window. The registration topic contains one
   record per source enrollment row. Kafka uses a 16-character hex key derived
   from the student ID to partition both streams.

   | Topic | Partitions | Time retention |
   | --- | ---: | ---: |
   | `lg.vle.events` | 3 | 24 hours |
   | `lg.registrations` | 1 | 24 hours |
   | `lg.pipeline.events` | 1 | 7 days |
   | `lg.vle.events.dlq` | 1 | 24 hours |

3. Check `/mnt/data/lake/manifests/<run-id>.json`. Once the consumer receives
   the counts reported by the producer, it publishes all seven CSVs in
   `/mnt/data/oulad_sim/<run-id>/` and marks the manifest `complete`. Raw
   records appear in `/mnt/data/lake/raw/<run-id>/week=NN/`, with registration
   records under `week=01`. Zero-click events remain in the lake and are
   omitted from the VLE CSV to meet the M1 schema.

   For `corrupted_feed_quarantine`, look for the per-record reason in the DLQ.
   When the invalid share of VLE and registration records exceeds
   `DLQ_MAX_RATIO` (default 2%), the manifest becomes `quarantined` and Airflow
   blocks the ML tasks. See the [JSON schemas](schemas/) for the payload layouts.

## Diagnose and stop the demo

If the manifest still says `running`, compare the `ingest/finished` marker
counts with the records in Kafka. The consumer flushes its buffers and commits
offsets once all active snapshots have a terminal manifest. On restart it
replays from the last commit to rebuild unfinished snapshots. A run that never
finishes holds the commit point until its completion or a demo reset. DLQ
messages can recur during recovery. Their `source_offset` identifies the
original topic, partition, and offset. The first start with no committed
offsets reads from the earliest retained record.

`bash scripts/oci/demo.sh down` stops the demo services and keeps the Kafka
volume and lake data. Run the contract and rebuild tests without a broker.

```bash
python3 -I -m unittest discover -s tests/streaming
```
