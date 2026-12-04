"""A `docker` stand-in for the demo cases: only the daemon and Airflow's scheduler are fake.

Replays go through the real producer and consumer, and DAG runs call the real quality
gate, ML pipeline and outcome functions in the order `airflow/dags/lg_dag.py` wires them.
Set STUB_FORCE_STATUS to make every notification report that status (mismatch tests).
"""

import hashlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for entry in (REPO_ROOT / "tests" / "data_pipeline", REPO_ROOT / "airflow" / "dags"):
    sys.path.insert(0, str(entry))

import pipeline_support

DAG_ID = "learnguard_drift_retrain"
STATE = Path(os.environ["STUB_STATE"])
DATA = Path(os.environ["LG_DATA_ROOT"])
ARTIFACTS = DATA / "artifacts-demo"


def load(name, default):
    path = STATE / f"{name}.json"
    return json.loads(path.read_text()) if path.is_file() else default


def save(name, value):
    (STATE / f"{name}.json").write_text(json.dumps(value))


def option(args, name):
    return args[args.index(name) + 1]


def pipeline(mode, dataset, run_id, conf):
    from deploy.ml import retrain_pipeline

    os.environ["LG_REPLAY_RUN_ID"] = conf["sim_run_id"]
    code, _ = retrain_pipeline.run_continual_pipeline(
        dataset, ARTIFACTS, mode=mode, run_id=run_id,
        labels_pending=conf.get("labels") == "pending",
    )
    history = (ARTIFACTS / "pipeline-runs" / "history.jsonl").read_text().splitlines()
    record = next(item for item in map(json.loads, history) if item["run_id"] == run_id)
    assert code == 0 or record["outcome"] == "rejected", record
    return record


def champion():
    pointer = json.loads((ARTIFACTS / "model-releases" / "active_release.json").read_text())
    return pointer["current_release"]["release_id"]


def execute_dag(dag_run_id, conf):
    import lg_common

    lg_common.DATA_ROOT = DATA
    sim_run_id = conf["sim_run_id"]
    dataset = DATA / "oulad_sim" / sim_run_id
    token = hashlib.sha256(f"{DAG_ID}:{dag_run_id}".encode()).hexdigest()[:20]
    quality = lg_common.quality_report(dataset, sim_run_id, conf["scenario"], demo=True)
    if quality["status"] != "passed":
        outcome = "quarantined"
    else:
        drift = pipeline("detect-only", dataset, f"af-{token}-drift_check-1", conf)
        route = lg_common.drift_route(drift, force_retrain=conf["force_retrain"])
        if route == "retrain":
            before = champion()
            record = pipeline(
                "force-retrain" if conf["force_retrain"] else "auto",
                dataset, f"af-{token}-retrain-1", conf,
            )
            record.update(champion_before=before, champion_after=champion())
            outcome = lg_common.release_result(record)[1]
        else:
            outcome = "quarantined" if route == "quarantine" else "no_action"
    receipt = ARTIFACTS / "demo-notifications" / f"{token}.json"
    lg_common.write_json(receipt, {"event": {"status": os.environ.get("STUB_FORCE_STATUS", outcome)}})


def airflow(args):
    runs = load("runs", [])
    if args[:2] == ["dags", "list-runs"]:
        print(json.dumps(runs))
    elif args[:2] == ["dags", "trigger"]:
        runs.append({"run_id": option(args, "--run-id"), "state": "queued",
                     "conf": json.loads(option(args, "--conf"))})
        save("runs", runs)
    elif args[:2] == ["variables", "get"]:
        print(load("schedule", "true"))
    elif args[:2] == ["variables", "set"]:
        save("schedule", args[3])
    else:
        raise ValueError(f"unexpected airflow call: {args}")


def finish(run_id):
    runs = load("runs", [])
    run = next(item for item in runs if item["run_id"] == run_id)
    execute_dag(run_id, run["conf"])
    run["state"] = "success"
    save("runs", runs)


def replay_cohort(args):
    run_id = option(args, "--run-id")
    pipeline_support.replay(DATA, option(args, "--scenario"), run_id)
    finish(run_id)


def labels_arrive(sim_run_id):
    import lg_labels

    lg_labels.publish_label_batch(sim_run_id, data_root=DATA)
    triggers = lg_labels.pending_label_batches(data_root=DATA)
    for trigger in triggers:
        airflow([
            "dags", "trigger", DAG_ID, "--run-id", trigger["trigger_run_id"],
            "--conf", json.dumps(trigger["conf"]),
        ])
        finish(trigger["trigger_run_id"])
    lg_labels.mark_processed(triggers, data_root=DATA)


def container(args):
    states = load("containers", {})
    if args[0] == "inspect":
        status = states.get(args[-1], "running")
        fmt = args[2]
        if "State.Running" in fmt:
            print("true" if status == "running" else "false")
        elif "State.Health" in fmt:
            print("healthy" if status == "running" else status)
        else:
            print(status)
    else:
        states[args[1]] = "exited" if args[0] == "stop" else "running"
        save("containers", states)


def main(args):
    with (STATE / "calls.log").open("a") as log:
        log.write(" ".join(args) + "\n")
    if args[0] in ("inspect", "stop", "start"):
        container(args)
    elif args[:3] == ["exec", "lg-airflow-scheduler", "airflow"]:
        airflow(args[3:])
    elif args[:3] == ["exec", "lg-airflow-scheduler", "python"]:
        labels_arrive(args[4])
    elif args[:2] == ["exec", "lg-stream-producer"]:
        if "test" not in args:
            replay_cohort(args)
    elif args[0] == "run" and "rollback" in args:
        from deploy.ml import retrain_pipeline

        code, _ = retrain_pipeline.run_continual_pipeline(ARTIFACTS, ARTIFACTS, mode="rollback")
        assert code == 0, code
    else:
        raise ValueError(f"unexpected docker call: {args}")


if __name__ == "__main__":
    # demo.sh redirects stdout to its log; pipeline chatter belongs there too.
    main(sys.argv[1:])
