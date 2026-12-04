"""ML model cases against the local stack.

Default mode runs the same steps as airflow/dags/lg_dag.py without a Docker socket in any
container: the DAG's own Python callables run inside lg-airflow-scheduler, and this host process
starts the ML worker container with the DockerOperator's mounts. Expectations mirror
scripts/oci/demo.sh. In socket mode the real DAG runs through `demo.sh run <case>`.
"""

import hashlib
import json
import time
from urllib.parse import quote

import lg_local

DAG_ID = "learnguard_drift_retrain"
CASES = ("baseline", "drift-no-labels", "late-labels", "bad-feed", "gate-rejection", "promotion", "rollback")

CALL = """
import json, sys
sys.path.insert(0, "/opt/airflow/dags")
import lg_common as c
request = json.loads(sys.argv[1])
name, a = request["name"], request["args"]
if name == "gate":
    report = c.quality_report(c.DATA_ROOT / "oulad_sim" / a["run_id"], a["run_id"], a["scenario"], demo=True)
    c.write_report(report, c.DEMO_ARTIFACTS)
    result = report
elif name == "route":
    result = c.drift_route(a["record"], force_retrain=a["force"])
elif name == "release":
    result = c.release_result(a["record"])
elif name == "notify":
    c.deliver_notification(a["event"], a["token"], c.DEMO_ARTIFACTS)
    result = "ok"
elif name == "labels":
    import lg_labels as l
    l.publish_label_batch(a["run_id"])
    result = [t for t in l.pending_label_batches() if t["trigger_run_id"] == "labels-" + a["run_id"]]
    l.mark_processed(result)
print(json.dumps(result))
"""


class Mismatch(Exception):
    pass


def run_token(run_id):
    return hashlib.sha256(f"{DAG_ID}:{run_id}".encode()).hexdigest()[:20]


def last_json(text):
    for line in reversed(text.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


class HostDag:
    def __init__(self, stack):
        self.stack = stack

    def call(self, name, **args):
        result = self.stack.run(
            ["docker", "exec", "lg-airflow-scheduler", "python", "-c", CALL,
             json.dumps({"name": name, "args": args})], capture=True, check=False)
        if result.returncode:
            raise Mismatch(f"{name} failed: {result.stderr.strip()[-400:]}")
        return last_json(result.stdout)

    def worker(self, run_id, task, mode, labels):
        stack, values = self.stack, self.stack.env()
        ml_run = f"af-{run_token(run_id[0])}-{task}-1"
        cohort = run_id[1]
        dsn = (f"postgresql://lg_demo_ml_writer:{quote(values['LG_DEMO_ML_WRITER_PASSWORD'], safe='')}"
               "@postgres:5432/learnguard_demo")
        mounts = [
            (stack.data / "artifacts-demo", "/mnt/data/artifacts", ""),
            (stack.repo / "deploy/ml", "/opt/learnguard/deploy/ml", ":ro"),
            (stack.repo / "airflow/config", "/opt/airflow-worker", ":ro"),
            (stack.base / ".ml.lock", "/opt/learnguard/.ml.lock", ":ro"),
            (stack.data / "oulad_sim", "/mnt/data/oulad_sim", ":ro"),
        ]
        environment = {
            "LEARNGUARD_DATA_DIR": f"/mnt/data/oulad_sim/{cohort}",
            "LEARNGUARD_ARTIFACTS_DIR": "/mnt/data/artifacts",
            "LEARNGUARD_CUTOFF_DAY": values.get("LEARNGUARD_CUTOFF_DAY", "27"),
            "LG_REPLAY_RUN_ID": cohort, "LEARNGUARD_LABELS": labels,
            "MPLCONFIGDIR": "/tmp/learnguard-matplotlib", "MLFLOW_TRACKING_URI": "http://mlflow:5000",
            "MLFLOW_REGISTRY_URI": "http://mlflow-demo-registry:5000",
            "MLFLOW_EXPERIMENT_NAME": "learnguard-demo", "LG_ML_IMAGE": values["LG_ML_IMAGE"],
        }
        command = ["docker", "run", "--rm", "--name", f"lg-local-ml-{run_token(run_id[0])}-{task}",
                   "--network", "lg_backend_net", "--memory", "6g", "--cpus", "2",
                   "--security-opt", "no-new-privileges:true"]
        for source, target, suffix in mounts:
            command += ["-v", f"{source}:{target}{suffix}"]
        for key, value in environment.items():
            command += ["-e", f"{key}={value}"]
        command += ["-e", "LEARNGUARD_PG_DSN", "--entrypoint", "python", values["LG_ML_IMAGE"],
                    "/opt/airflow-worker/run_worker.py", "--mode", mode, "--run-id", ml_run]
        result = stack.run(command, env=stack.clean_env(LEARNGUARD_PG_DSN=dsn), capture=True,
                           check=False, timeout=1800)
        record = last_json(result.stdout)
        if result.returncode or not isinstance(record, dict):
            raise Mismatch(f"ML worker {task} exit={result.returncode}: "
                           f"{(result.stderr or result.stdout).strip()[-600:]}")
        return record

    def replay(self, scenario, cohort):
        self.stack.run(
            ["docker", "exec", "lg-stream-producer", "/tmp/lg-stream-venv/bin/python",
             "/opt/learnguard/streaming/producer.py", "--source", "simulator", "--scenario", scenario,
             "--run-id", cohort, "--weeks", "4", "--drift-week", "3", "--drift-magnitude", "1.0"],
            capture=True, timeout=600)
        manifest = self.stack.data / "lake/manifests" / f"{cohort}.json"
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                value = json.loads(manifest.read_text())
                if value.get("status") not in {"pending", "running", "in_progress"}:
                    return value
            except (OSError, ValueError):
                pass
            time.sleep(3)
        raise Mismatch("the consumer did not publish a final manifest")

    def pipeline(self, dag_run, cohort, scenario, labels):
        """One DAG run. Returns (outcome, drift_check record, retrain record)."""
        token = run_token(dag_run)
        force = scenario == "rejected_challenger_guard"
        drift = retrain = None
        quality = self.call("gate", run_id=cohort, scenario=scenario)
        if quality["status"] != "passed":
            chosen = ["quarantine", "quarantined", "; ".join(quality["errors"])]
        else:
            drift = self.worker((dag_run, cohort), "drift_check", "detect-only", labels)
            route = self.call("route", record=drift, force=force)
            if route == "retrain":
                retrain = self.worker((dag_run, cohort), "retrain",
                                      "force-retrain" if force else "auto", labels)
                chosen = self.call("release", record=retrain)
            elif route == "quarantine":
                chosen = ["quarantine", "quarantined", "Drift monitor detected a quality or semantic failure"]
            else:
                chosen = ["drift_check", "no_action", f"Drift decision={drift['drift_status']}"]
        stage, status, detail = chosen
        self.call("notify", token=token,
                  event={"sim_run_id": cohort, "stage": stage, "status": status, "detail": detail})
        return status, drift, retrain


def champion(stack):
    path = stack.data / "artifacts-demo/model-releases/active_release.json"
    return json.loads(path.read_text()).get("current_release") or {}


def run_host_case(stack, case):
    """Return (ok, detail)."""
    dag = HostDag(stack)
    observed = []
    wrong = []

    def expect(name, expected, actual):
        observed.append(f"{name}={actual}")
        if expected != actual:
            wrong.append(f"{name}: expected {expected}, observed {actual}")

    run_id = f"local-{case}-{time.strftime('%m%dT%H%M%S')}"
    try:
        lg_local.seed_demo(stack, "restore", str(stack.data), capture=True)
        start = champion(stack).get("release_id")
        scenario, labels = {
            "baseline": ("baseline_no_drift", "available"),
            "drift-no-labels": ("gradual_covariate_drift", "pending"),
            "late-labels": ("gradual_covariate_drift", "pending"),
            "bad-feed": ("corrupted_feed_quarantine", "available"),
            "gate-rejection": ("rejected_challenger_guard", "available"),
            "promotion": ("gradual_covariate_drift", "available"),
            "rollback": ("gradual_covariate_drift", "available"),
        }[case]
        manifest = dag.replay(scenario, run_id)
        outcome, drift, retrain = dag.pipeline(run_id, run_id, scenario, labels)

        def promoted(dag_run, drift, retrain, outcome):
            expect("drift", "DRIFT_RETRAIN_RECOMMENDED", (drift or {}).get("drift_status"))
            expect("outcome", "promoted", outcome)
            expect("champion", f"release-af-{run_token(dag_run)}-retrain-1", champion(stack).get("release_id"))
            expect("lineage", run_id, (retrain or {}).get("replay_run_id"))

        if case in ("baseline", "drift-no-labels", "late-labels"):
            expect("cohort", "complete", manifest.get("status"))
            expect("drift", "NO_DRIFT" if case == "baseline" else "WARN_MONITOR",
                   (drift or {}).get("drift_status"))
            expect("outcome", "no_action", outcome)
            expect("champion_kept", start, champion(stack).get("release_id"))
        if case == "late-labels" and not wrong:
            triggers = dag.call("labels", run_id=run_id)
            expect("label_trigger", 1, len(triggers))
            if triggers:
                labelled = triggers[0]["trigger_run_id"]
                outcome, drift, retrain = dag.pipeline(labelled, run_id, scenario, "available")
                promoted(labelled, drift, retrain, outcome)
        if case == "bad-feed":
            expect("cohort", "quarantined", manifest.get("status"))
            expect("dead_letters", True, manifest.get("counts", {}).get("dlq", 0) > 0)
            expect("outcome", "quarantined", outcome)
            expect("champion_kept", start, champion(stack).get("release_id"))
        if case == "gate-rejection":
            expect("ml_outcome", "rejected", (retrain or {}).get("outcome"))
            expect("outcome", "rejected", outcome)
            expect("champion_kept", start, champion(stack).get("release_id"))
        if case in ("promotion", "rollback"):
            promoted(run_id, drift, retrain, outcome)
        if case == "rollback" and not wrong:
            new = champion(stack).get("release_id")
            values = stack.env()
            for step in ("after_rollback", "after_repeat"):
                lg_local.seed_demo(stack, "rollback", str(stack.data), values["LG_ML_IMAGE"],
                                   str(stack.repo), capture=True)
                expect(f"champion_{step}", start, champion(stack).get("release_id"))
                if step == "after_rollback":
                    expect("rolled_back_from", new, champion(stack).get("rolled_back_from"))
    except (Mismatch, SystemExit, OSError, ValueError, KeyError) as exc:
        wrong.append(f"{type(exc).__name__}: {str(exc)[-600:]}")
    return not wrong, f"{run_id}: " + ("; ".join(wrong) if wrong else ", ".join(observed))


def run_case(stack, case):
    if not stack.socket_mode():
        return run_host_case(stack, case)
    result = lg_local.demo_sh(stack, "run", case, check=False, capture=True)
    return result.returncode == 0, " ".join((result.stdout + result.stderr).split())[-800:]
