#!/usr/bin/env python3
"""Run the whole LearnGuard stack from local sources on one amd64 machine (WSL2).

Usage: lg_local.py up|down|check|status|urls|demo [options]. See docs/demo/LOCAL-TEST.md.
"""

import argparse
import base64
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLATFORM = HERE.parents[1]
PROJECT = "lg-local"
WORKTREES = PLATFORM.parent
DEFAULT_SOURCES = {"api": WORKTREES / "BE-09", "ml": WORKTREES / "ML-new", "fe": WORKTREES / "FE-ai"}
PORTS = {
    "HTTP_PORT": 18188, "GRAFANA_PORT": 18300, "MLFLOW_PORT": 18500,
    "PROMETHEUS_PORT": 18909, "AIRFLOW_PORT": 18808, "KAFKA_UI_PORT": 18809,
}
CORE = ["postgres"]
APP = ["api", "frontend", "llm-stub"]
MLOPS = [
    "mlflow", "mlflow-demo-registry", "db-stats", "ml-exporter", "github-stub", "alert-relay",
    "alertmanager", "prometheus", "grafana", "node-exporter", "cadvisor",
]
DEMO = [
    "kafka", "kafka-ui", "stream-producer", "stream-consumer", "airflow-db",
    "airflow-apiserver", "airflow-scheduler", "airflow-dag-processor",
]
LEARNGUARD_DAGS = ("learnguard_drift_retrain", "learnguard_label_arrival",
                   "learnguard_demo_scheduler", "learnguard_weekly_batch")
FORBIDDEN_SOURCES = {"/", "/run", "/var/run", "/var/lib/docker", "/sys"}


def say(message):
    print(f"[lg-local] {message}", flush=True)


def fail(message):
    raise SystemExit(f"[lg-local] {message}")


class Stack:
    def __init__(self, home=None):
        self.home = Path(home or os.environ.get("LG_LOCAL_HOME")
                         or Path.home() / ".local/state/learnguard-local").resolve()
        self.base = self.home / "base"
        self.repo = self.base / "repo"
        self.live = self.base / "deploy/digitalocean"
        self.data = self.base / "data"
        self.env_file = self.live / ".env"
        self.accounts = self.live / ".app-accounts"
        self.marker = self.home / ".lg-local-state"
        self.pid_file = self.home / "container-metrics.pid"

    # --- configuration -----------------------------------------------------
    def env(self):
        values = {}
        if self.env_file.is_file():
            for line in self.env_file.read_text().splitlines():
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key] = value.strip("'")
        return values

    def socket_mode(self):
        return self.env().get("LG_LOCAL_DOCKER_SOCKET") == "true"

    def clean_env(self, **extra):
        """Shell variables override --env-file in compose, so pass only what docker needs."""
        keep = ("PATH", "HOME", "USER", "LANG", "TERM", "XDG_RUNTIME_DIR")
        env = {k: v for k, v in os.environ.items() if k in keep or k.startswith(("DOCKER_", "BUILDKIT_"))}
        values = self.env()
        env.update(LG_DATA_ROOT=str(self.data), LG_DEMO_REPO=str(self.repo), LG_DEMO_BASE=str(self.base),
                   COMPOSE_IGNORE_ORPHANS="true")
        if "HTTP_PORT" in values:
            env["LG_DEMO_BASE_URL"] = f"http://127.0.0.1:{values['HTTP_PORT']}"
        env.update(extra)
        return env

    def compose(self):
        directory = self.repo / "deploy/digitalocean"
        local = self.repo / "scripts/local/compose"
        command = ["docker", "compose", "--project-name", PROJECT, "--project-directory", str(directory),
                   "--env-file", str(self.env_file)]
        files = [directory / "docker-compose.prod.yml", local / "local.prod.yml",
                 directory / "docker-compose.mlops.yml", directory / "docker-compose.demo-stream.yml",
                 directory / "docker-compose.demo-airflow.yml", local / "local.overlay.yml"]
        if not self.socket_mode():
            files.append(local / "local.nosocket.yml")
        for path in files:
            command += ["-f", str(path)]
        return command + ["--profile", "mlops", "--profile", "demo"]

    def run(self, command, *, check=True, capture=False, env=None, **kwargs):
        result = subprocess.run(
            [str(part) for part in command], env=env or self.clean_env(), text=True,
            capture_output=capture, **kwargs,
        )
        if check and result.returncode != 0:
            detail = (result.stderr or "")[-2000:] if capture else ""
            fail(f"command failed ({result.returncode}): {' '.join(map(str, command[:6]))} ... {detail}")
        return result

    def dc(self, *args, **kwargs):
        return self.run(self.compose() + list(args), **kwargs)


# --- state preparation -----------------------------------------------------
def free_port(start, taken):
    for port in range(start, start + 400):
        if port in taken:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                continue
        return port
    fail(f"No free port from {start}.")


def generate_env(stack, ports):
    """Throwaway values for a fresh state directory."""
    token = secrets.token_hex
    values = {
        "POSTGRES_ADMIN_PASSWORD": token(24), "LG_API_PASSWORD": token(24),
        "LG_ML_WRITER_PASSWORD": token(24), "LG_DEMO_ML_WRITER_PASSWORD": token(24),
        "JWT_SECRET": token(32), "GRAFANA_ADMIN_PASSWORD": token(16),
        "AIRFLOW_ADMIN_PASSWORD": token(16), "AIRFLOW_DB_PASSWORD": token(24),
        "AIRFLOW_SECRET_KEY": token(32), "AIRFLOW_JWT_SECRET": token(32),
        "AIRFLOW_FERNET_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "SEED_ADVISOR_EMAIL": "advisor@learnguard.vn", "SEED_ADVISOR_PASSWORD": token(12),
        "SEED_ADMIN_EMAIL": "admin@learnguard.vn", "SEED_ADMIN_PASSWORD": token(12),
        "LLM_MODEL": "openai/local-stub", "LLM_API_BASE": "http://llm-stub:8080/v1",
        "LLM_API_KEY": "local-stub", "LLM_FALLBACK_MODEL": "", "LLM_FALLBACK_API_BASE": "",
        "LLM_TIMEOUT_SECONDS": "10", "LLM_MAX_RETRIES": "0",
        "ENABLE_MLOPS": "true", "ENABLE_DEMO": "true", "ENABLE_TLS": "false",
        "LEARNGUARD_CUTOFF_DAY": "27", "LG_DATA_ROOT": str(stack.data),
        "LG_DEMO_REPO": str(stack.repo), "LG_DEMO_BASE": str(stack.base),
        **{key: str(port) for key, port in ports.items()},
    }
    values["SERVER_NAME"] = f"127.0.0.1:{ports['MLFLOW_PORT']}"
    values["CORS_ORIGINS"] = (
        f"http://127.0.0.1:{ports['HTTP_PORT']},http://localhost:{ports['HTTP_PORT']}")
    return values


def write_env(stack, values):
    stack.env_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = stack.env_file.with_suffix(".tmp")
    temporary.touch(mode=0o600)
    temporary.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    temporary.replace(stack.env_file)


def replace_exact(text, old, new, name):
    if old not in text:
        fail(f"{name} changed upstream of the local tooling: expected snippet {old!r} not found.")
    return text.replace(old, new)


def patch_demo_sh(text):
    """Point the staged demo.sh at the local project and drop its root requirement."""
    text = replace_exact(
        text, '--project-name learnguard-prod --project-directory "$compose_dir"',
        f'--project-name {PROJECT} --project-directory "$compose_dir"', "demo.sh")
    text = replace_exact(
        text, 'compose=(\n  "${base_compose[@]}"\n',
        'base_compose+=(-f "$repo/scripts/local/compose/local.prod.yml")\n'
        'compose=(\n  "${base_compose[@]}"\n', "demo.sh")
    text = replace_exact(
        text, '  --profile mlops --profile demo\n)',
        '  -f "$repo/scripts/local/compose/local.overlay.yml"\n'
        '  --profile mlops --profile demo\n)\n'
        'if [[ "$(awk -F= \'$1 == "LG_LOCAL_DOCKER_SOCKET" {print $2}\' "$env_file")" != true ]]; then\n'
        '  compose+=(-f "$repo/scripts/local/compose/local.nosocket.yml")\n'
        'fi', "demo.sh")
    return replace_exact(
        text, 'if [[ "$EUID" -ne 0 ]]; then SUDO=(sudo -n); fi', ': # local stack: no root needed', "demo.sh")


def patch_seed_sh(text):
    """Without root the demo directories are world-writable instead of owned by uid 10001."""
    text = replace_exact(text, "install -d -m 0755 -o 10001 -g 10001", "mkdir -p --", "seed_demo.sh")
    return replace_exact(text, "install -m 0644 -o 10001 -g 10001", "install -m 0644", "seed_demo.sh")


def ensure_dir(path, mode):
    path.mkdir(parents=True, exist_ok=True)
    if path.stat().st_uid == os.getuid():
        path.chmod(mode)


def stage(stack):
    """Copy what compose bind-mounts into the state directory; the worktree is never written."""
    for directory in (stack.home, stack.base, stack.repo, stack.live, stack.home / "logs",
                      stack.home / "reports"):
        ensure_dir(directory, 0o755)
    stack.marker.touch()
    (stack.home / ".gitignore").write_text("*\n")
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".env*", ".htpasswd", ".mlops-*", ".app-*")
    for name in ("deploy", "airflow", "scripts"):
        shutil.copytree(PLATFORM / name, stack.repo / name, dirs_exist_ok=True,
                        ignore=ignore, copy_function=shutil.copyfile)
    for path in stack.repo.rglob("*"):
        path.chmod(0o755 if path.is_dir() or path.suffix == ".sh" else 0o644)
    for relative, patch in (("scripts/oci/demo.sh", patch_demo_sh),
                            ("airflow/config/seed_demo.sh", patch_seed_sh)):
        target = stack.repo / relative
        target.write_text(patch((PLATFORM / relative).read_text()))
    compose_dir = stack.repo / "deploy/digitalocean"
    # nginx mounts these in the mlops overlay; the local UI ports do not go through them.
    (compose_dir / ".htpasswd").write_text("local:!\n")
    (compose_dir / ".mlops-allowlist.conf").write_text("# local stack: no IP restriction\n")
    ensure_dir(stack.data, 0o755)
    for name in ("artifacts", "artifacts/evaluations", "artifacts-demo", "artifacts-demo/model-releases",
                 "artifacts-demo/mlflow-registry", "oulad", "oulad_sim", "lake", "mlflow",
                 "mlflow/artifacts", "grafana", "prometheus", "alertmanager", "mlops-dbstats",
                 "incidents"):
        ensure_dir(stack.data / name, 0o777)
    ensure_dir(stack.data / "container-metrics", 0o755)
    lock = stack.base / ".ml.lock"
    lock.touch()
    lock.chmod(0o644)


def source_tag(path):
    def git(*args):
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else ""

    revision = git("rev-parse", "--short=12", "HEAD") or "nogit"
    return revision + ("-dirty" if git("status", "--porcelain", "--untracked-files=no") else "")


def image_names(sources):
    tags = {name: source_tag(path) for name, path in sources.items()}
    if "api" in tags and "ml" in tags:  # the API image also ships the ML rescore code
        tags["api"] += f"-ml{tags['ml']}"
    return {f"LG_{name.upper()}_IMAGE": f"learnguard-local/{name}:{tag}" for name, tag in tags.items()}


def configure(stack, args):
    values = stack.env()
    if not values:
        taken = set()
        ports = {}
        for key, start in PORTS.items():
            ports[key] = free_port(start, taken)
            taken.add(ports[key])
        values = generate_env(stack, ports)
    sources = {name: Path(getattr(args, name) or values.get(f"LG_LOCAL_{name.upper()}_SRC")
                          or DEFAULT_SOURCES[name]).resolve() for name in DEFAULT_SOURCES}
    for name, path in sources.items():
        if not path.is_dir():
            fail(f"--{name} source directory not found: {path}")
        values[f"LG_LOCAL_{name.upper()}_SRC"] = str(path)
    if not args.no_build:
        values.update(image_names(sources))
    elif "LG_API_IMAGE" not in values:
        fail("--no-build needs images from an earlier up.")
    values["LG_AIRFLOW_IMAGE"] = "learnguard-local/airflow:3.4.0-python3.12"
    values["LG_LOCAL_DOCKER_SOCKET"] = "true" if args.with_docker_socket else "false"
    write_env(stack, values)
    stack.accounts.touch(mode=0o600)
    stack.accounts.write_text("".join(
        f"{values[f'SEED_{role}_EMAIL']}:{values[f'SEED_{role}_PASSWORD']}\n"
        for role in ("ADVISOR", "ADMIN")))
    return sources


# --- safety ----------------------------------------------------------------
def unsafe_settings(config, *, socket_mode):
    """Problems in a rendered compose config: dangerous mounts, public ports, GitHub egress."""
    problems = []
    for name, service in config.get("services", {}).items():
        for volume in service.get("volumes", []):
            source = str(volume.get("source", ""))
            if volume.get("type") == "bind" and (source in FORBIDDEN_SOURCES or source.endswith(".sock")):
                if not socket_mode:
                    problems.append(f"{name} mounts {source}")
        for port in service.get("ports", []):
            if port.get("host_ip") != "127.0.0.1":
                problems.append(f"{name} publishes {port.get('published')} beyond loopback")
        if name in ("alert-relay", "alertmanager") and "lg_mlops_egress" in service.get("networks", {}):
            problems.append(f"{name} has the GitHub egress network")
    return problems


def foreign_resources(rows):
    """rows: (kind, name, compose project). LearnGuard names owned by anything else."""
    return [f"{kind} {name} (project {project or 'none'})" for kind, name, project in rows
            if name.startswith(("lg-", "lg_")) and project != PROJECT]


def preflight(stack):
    rows = []
    for kind, command in (
        ("container", ["docker", "ps", "-a", "--format", '{{.Names}}\t{{.Label "com.docker.compose.project"}}']),
        ("network", ["docker", "network", "ls", "--format", '{{.Name}}\t{{.Label "com.docker.compose.project"}}']),
    ):
        for line in stack.run(command, capture=True).stdout.splitlines():
            name, _, project = line.partition("\t")
            rows.append((kind, name, project))
    conflicts = foreign_resources(rows)
    if conflicts:
        fail("Refusing to start, these names are in use by something else: " + "; ".join(conflicts))


# --- container metrics sidecar ----------------------------------------------
def sidecar_pid(stack):
    try:
        pid = int(stack.pid_file.read_text())
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return None
    return pid if b"container_metrics.py" in command else None


def stop_sidecar(stack):
    pid = sidecar_pid(stack)
    if pid:
        os.kill(pid, signal.SIGTERM)
    stack.pid_file.unlink(missing_ok=True)


def start_sidecar(stack):
    stop_sidecar(stack)
    with (stack.home / "logs/container-metrics.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, str(stack.repo / "scripts/local/container_metrics.py"), PROJECT,
             str(stack.data / "container-metrics/containers.prom")],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
    stack.pid_file.write_text(str(process.pid))


# --- commands ----------------------------------------------------------------
def build(stack, sources):
    values = stack.env()
    for name, path in sources.items():
        say(f"Building {name} from {path}")
        extra = ["--build-context", f"ml={sources['ml']}"] if name == "api" else []
        stack.run(["docker", "build", "--quiet", "-f", PLATFORM / f"deploy/docker/Dockerfile.{name}",
                   "-t", values[f"LG_{name.upper()}_IMAGE"], *extra, path])
    say("Building the Airflow image")
    stack.run(["docker", "build", "--quiet", "-t", values["LG_AIRFLOW_IMAGE"], PLATFORM / "airflow"])


def demo_sh(stack, *args, check=True, capture=False):
    env = stack.clean_env(LG_BASE=str(stack.base), LG_LOG_DIR=str(stack.home / "logs"))
    return stack.run(["bash", stack.repo / "scripts/oci/demo.sh", *args], env=env, check=check, capture=capture)


def seed_demo(stack, *args, check=True, capture=False):
    return stack.run(["bash", stack.repo / "airflow/config/seed_demo.sh", *args], check=check, capture=capture)


def psql_count(stack):
    result = stack.run(
        ["docker", "exec", "lg-postgres", "sh", "-c",
         'psql -X -Atq -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT count(*) FROM public.ml_predictions"'],
        capture=True, check=False)
    return int(result.stdout.strip() or 0) if result.returncode == 0 else 0


def seed_production(stack):
    """Score a simulated OULAD cohort into the local 'production' database."""
    if psql_count(stack):
        say("Predictions already present; keeping them.")
        return
    values = stack.env()
    say("Generating a simulated OULAD cohort (not real student data)")
    stack.run(["docker", "run", "--rm", "--name", "lg-local-simulate", "--network", "none",
               "-v", f"{stack.data / 'oulad'}:/out",
               "-v", f"{stack.repo / 'deploy/ml'}:/opt/learnguard/deploy/ml:ro",
               "--entrypoint", "python", values["LG_ML_IMAGE"],
               "/opt/learnguard/deploy/ml/data_simulator.py", "--output-dir", "/out"],
              capture=True)
    say("Training and scoring with the ML worker")
    stack.dc("--profile", "batch", "run", "--rm", "--no-deps", "ml-worker", "--mode", "auto")
    if not psql_count(stack):
        fail("The ML worker finished but wrote no predictions.")


def up(stack, args):
    preflight(stack)
    stage(stack)
    sources = configure(stack, args)
    if not args.no_build:
        build(stack, sources)
    rendered = json.loads(stack.dc("config", "--format", "json", capture=True).stdout)
    problems = unsafe_settings(rendered, socket_mode=args.with_docker_socket)
    if problems:
        fail("Unsafe compose configuration: " + "; ".join(problems))
    wait = ["up", "-d", "--wait", "--wait-timeout", "420"]
    say("Starting database, migrations, accounts and application")
    stack.dc(*wait, *CORE)
    stack.dc("run", "--rm", "--no-deps", "db-migrate")
    # Again after the migrations: some grants apply to tables that Alembic creates.
    stack.dc("exec", "-T", "postgres", "bash", "/docker-entrypoint-initdb.d/10-init-db.sh")
    stack.dc("--profile", "ops", "run", "--rm", "--no-deps", "seed-users")
    stack.dc("up", "-d", "--wait", "--wait-timeout", "300", *APP)
    demo_sh(stack, "init-db")
    say("Starting the MLOps services")
    start_sidecar(stack)
    stack.dc(*wait, *MLOPS)
    seed_production(stack)
    say("Seeding the demo champion")
    seed_demo(stack, "ensure", str(stack.data), stack.env()["LG_ML_IMAGE"], str(stack.repo))
    say("Starting Kafka and Airflow (demo profile)")
    demo = DEMO + (["docker-socket-proxy"] if args.with_docker_socket else [])
    stack.dc("up", "-d", "--wait", "--wait-timeout", "600", *demo)
    if not args.with_docker_socket:
        pause_dags(stack)
    # Single-file bind mounts and edited configs only apply to recreated containers.
    say("Stack is up")
    urls(stack)


def pause_dags(stack):
    """Without a Docker endpoint the DAG ML tasks cannot run; keep schedules from failing."""
    exec_ = ["docker", "exec", "lg-airflow-scheduler", "airflow"]
    stack.run(exec_ + ["variables", "set", "demo_schedule_enabled", "false"], capture=True)
    deadline = time.time() + 180
    for dag in LEARNGUARD_DAGS:
        while stack.run(exec_ + ["dags", "pause", "--yes", dag], capture=True, check=False).returncode:
            if time.time() > deadline:
                say(f"WARNING: could not pause {dag}")
                break
            time.sleep(10)


def urls(stack):
    values = stack.env()
    if not values:
        fail("No local state; run 'up' first.")
    local = "http://127.0.0.1:"
    print(f"""
  App        {local}{values['HTTP_PORT']}/           ({values['SEED_ADVISOR_EMAIL']} / {values['SEED_ADMIN_EMAIL']})
  Grafana    {local}{values['GRAFANA_PORT']}/grafana/   (admin)
  Prometheus {local}{values['PROMETHEUS_PORT']}/
  MLflow     {local}{values['MLFLOW_PORT']}/mlflow/
  Airflow    {local}{values['AIRFLOW_PORT']}/airflow/   (admin)
  Kafka UI   {local}{values['KAFKA_UI_PORT']}/kafka/

  Throwaway credentials (mode 0600, outside git):
    {stack.accounts}
    {stack.env_file}
  Docker socket mode: {values.get('LG_LOCAL_DOCKER_SOCKET')}
""")


def down(stack, args):
    if not stack.env_file.is_file():
        fail(f"No local state at {stack.home}; nothing to tear down.")
    stop_sidecar(stack)
    stack.dc("--profile", "ops", "--profile", "batch", "--profile", "docker-socket",
             "down", "--volumes", "--remove-orphans")
    if args.purge:
        if not stack.marker.is_file():
            fail(f"{stack.home} is not a local stack state directory; not deleting it.")
        # Containers wrote these files with their own uids.
        stack.run(["docker", "run", "--rm", "--network", "none", "--user", "0", "-v", f"{stack.data}:/state",
                   "python:3.12.16-slim-bookworm", "find", "/state", "-mindepth", "1", "-delete"])
        shutil.rmtree(stack.home)
        say(f"Removed {stack.home}")
    else:
        say(f"Project {PROJECT} removed. State kept in {stack.home} (use --purge to delete it).")
        say("The database volume is gone, so the next 'up' seeds it again.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["check"]:
        import check
        return check.main(argv[1:])
    if argv[:1] == ["demo"]:
        stack = Stack()
        return demo_sh(stack, *argv[1:], check=False).returncode
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("up", help="build from local sources and start everything")
    for name, path in DEFAULT_SOURCES.items():
        start.add_argument(f"--{name}", help=f"{name} source directory (default: last used, else {path})")
    start.add_argument("--no-build", action="store_true", help="reuse the images of the last up")
    start.add_argument("--with-docker-socket", action="store_true",
                       help="real cAdvisor and Airflow DockerOperator: mounts the Docker socket and host "
                            "paths into containers; only for a person to run on their own machine")
    stop = commands.add_parser("down", help=f"remove only the {PROJECT} compose project")
    stop.add_argument("--purge", action="store_true", help="also delete the state directory and secrets")
    commands.add_parser("status")
    commands.add_parser("urls")
    args = parser.parse_args(argv)
    stack = Stack()
    if args.command == "up":
        up(stack, args)
    elif args.command == "down":
        down(stack, args)
    elif args.command == "status":
        stack.dc("ps", "--all")
        say(f"container-metrics process: {sidecar_pid(stack) or 'not running'}")
    else:
        urls(stack)
    return 0


if __name__ == "__main__":
    sys.exit(main())
