# Local full-stack test (WSL2, amd64)

Owner: MLOps. Last reviewed: 2026-12-04.

Builds the API, ML and frontend images from local source directories and runs the production
application, the MLOps overlay and the Kafka/Airflow demo profile as compose project `lg-local`.
Data is simulated OULAD. The LLM is a deterministic stub. GitHub dispatch goes to a local stub.

## Prerequisites

- Docker with compose v2.24 or newer, `jq`, `flock`, `curl`, Python 3.11 or newer.
- About 10 GB of free RAM, and internet access for base images and the stream producer's packages.
- No other LearnGuard stack on this Docker engine: container and network names (`lg-*`, `lg_*`) are
  the production ones, and `up` refuses to start if another project owns them.

## Start, check, stop

Run from the platform repository root.

```bash
python3 scripts/local/lg_local.py up       # build, start, seed; prints URLs and credential paths
python3 scripts/local/lg_local.py check    # end-to-end checks; exits non-zero on any FAIL
python3 scripts/local/lg_local.py down     # remove only project lg-local and its volumes
python3 scripts/local/lg_local.py down --purge   # also delete the state directory and secrets
```

| Option | Effect |
| --- | --- |
| `up --api DIR --ml DIR --fe DIR` | Source directories. Default: the last used, else `../BE-09`, `../ML-new`, `../FE-ai` next to this worktree |
| `up --no-build` | Reuse the images of the last `up` |
| `check --list`, `check --only ml-,grafana` | List items, or run a subset by name prefix |
| `status`, `urls` | Compose state, URLs and credential paths |
| `demo <args>` | The staged `scripts/oci/demo.sh` against this stack, for example `demo llm-fail on` |

`up` is safe to repeat. It keeps the generated secrets, ports and data, and rebuilds the images.

### Testing the pinned revisions

The default directories are the backend and frontend feature worktrees. To test what
`deploy/releases/sources.yaml` pins, export those revisions to directories and pass them with
`--api` and `--fe`; the choice is remembered, so keep the directories or pass the options again.
Backend `3f1f90e` serves no `/metrics` and no prompt-injection refusal, so `injection-block`,
`prometheus-targets` (job `api`) and the proxied-metrics assertion at the end of `login-rbac` fail
against it. Backend `f6eca32` (not merged upstream on 2026-12-04) passes them.

## State and credentials

Everything generated lives in `~/.local/state/learnguard-local` (override with `LG_LOCAL_HOME`),
outside git:

| Path | Content |
| --- | --- |
| `base/deploy/digitalocean/.env` | Throwaway secrets, ports, image tags (mode 0600) |
| `base/deploy/digitalocean/.app-accounts` | `email:password` for the advisor and admin accounts |
| `base/repo` | Staged copy of `deploy/`, `airflow/` and `scripts/`; the worktree is never written |
| `base/data` | Artifacts, lake, MLflow, Grafana and Prometheus data |
| `reports/`, `logs/` | Check reports (JSON) and `demo.sh` logs |

Ports are chosen on the first `up` (from 18188, 18300, 18500, 18808, 18809, 18909) and bound to
`127.0.0.1`. `urls` prints them. Grafana user `admin`, password `GRAFANA_ADMIN_PASSWORD` in `.env`.
Airflow user `admin`, password `AIRFLOW_ADMIN_PASSWORD`.

To use a real LLM, edit `LLM_MODEL`, `LLM_API_BASE` and `LLM_API_KEY` in that `.env` and run
`up --no-build`. The `brief-lifecycle` and `chat` checks expect the stub.

## Differences from the VM deployment

| Area | Local behaviour |
| --- | --- |
| Staged `demo.sh`, `seed_demo.sh` | Patched in the copy only: project `lg-local`, local overrides, no root; data directories are world-writable instead of owned by container uids |
| Platform | The `linux/arm64` demo services run as `linux/amd64` |
| Airflow database URL | The override drops the trailing newline that `AIRFLOW__DATABASE__SQL_ALCHEMY_CONN_CMD` in `docker-compose.demo-airflow.yml` prints; without this, `airflow-init` fails with database `airflow\n` does not exist |
| TLS and `/grafana/` style routes | No TLS. Grafana, Prometheus, MLflow, Airflow and Kafka UI have their own loopback ports; the nginx Basic Auth routes are not tested |
| Docker socket | No container gets the socket, `/var/run` or the host root |
| cAdvisor | Replaced by a host process that writes `container_last_seen` from `docker ps`. No container resource metrics |
| node-exporter | Reports its own container, not the host |
| Airflow ML tasks | The LearnGuard DAGs are paused. The ML checks run the DAG's own Python callables in `lg-airflow-scheduler` and start the ML worker from the host with the DockerOperator's mounts. The DAG scheduling and DockerOperator themselves are not tested |
| Alerts | `alert-relay` runs unchanged code with its API URL set to `github-stub`; neither it nor Alertmanager has an egress network. No email |

### Docker socket mode (run it yourself)

`up --with-docker-socket` starts the real cAdvisor, node-exporter host mounts and the
`docker-socket-proxy`, and the ML checks then use `demo.sh run <case>` through Airflow. This gives
containers control of your Docker engine and read access to host paths, so it is a decision for the
person who owns the machine; automated agent sessions must not use it. This mode is not verified yet.
Switch modes with `down` followed by `up`.

## Verification and troubleshooting

`check` prints one `PASS` or `FAIL` line per item, then a summary, and writes
`reports/check-<time>.json`. A full run takes about 20 minutes, mostly waiting for alert rules.

| Symptom | Action |
| --- | --- |
| `Refusing to start, these names are in use` | Another stack owns `lg-*` names; stop it yourself |
| `changed upstream of the local tooling` | `demo.sh` or `seed_demo.sh` changed; update the patch in `scripts/local/lg_local.py` |
| `ml-exporter` or `cadvisor` target down | `status` shows whether the container-metrics process runs; `up --no-build` restarts it. It also stops on a WSL restart |
| `A service stays unhealthy` | `docker logs <container>`; the stream producer needs internet on every start |

Unit tests that need no Docker: `pytest tests/local`.

## Rollback

`down --purge` removes the project, its volumes and the state directory. Built images stay under
`learnguard-local/*`; remove them with `docker image rm` if you want the space back.
