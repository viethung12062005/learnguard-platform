"""`demo.sh up` from an empty data root, with a stub Docker daemon."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_seed_demo_sh import INSTALL_STUB

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = REPO_ROOT / "scripts" / "oci" / "demo.sh"

DOCKER_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
case "$1" in
  inspect) exit 1 ;;
  image) [[ -f "$STUB_STATE/pulled" ]] ;;
  pull) touch "$STUB_STATE/pulled" ;;
  network) echo '[{"IPAM":{"Config":[{"Subnet":"172.18.0.0/16"}]}}]' ;;
  exec) cat >/dev/null ;;
  compose)
    if [[ "$*" == *"config --format json"* ]]; then
      echo '{"services":{"airflow-scheduler":{"profiles":["demo"],"environment":{"LG_DEMO_ML_WRITER_PASSWORD":"x"}}}}'
    fi
    ;;
  run)
    for arg in "$@"; do
      [[ "$arg" != *:/mnt/data/artifacts ]] || volume="${arg%:/mnt/data/artifacts}"
    done
    echo '{"current_release":{"release_id":"release-demo-seed-stub"}}' > "$volume/model-releases/active_release.json"
    ;;
esac
"""


class DemoUpTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        bin_dir, state = root / "bin", root / "state"
        self.base = root / "opt" / "learnguard"
        live = self.base / "deploy" / "digitalocean"
        for directory in (bin_dir, state, live):
            directory.mkdir(parents=True)
        stubs = {
            "docker": DOCKER_STUB,
            "install": INSTALL_STUB,
            "sudo": '#!/usr/bin/env bash\n[[ "$1" != -n ]] || shift\nexec "$@"\n',
            "free": "#!/usr/bin/env bash\necho Mem:\n",
        }
        for name, body in stubs.items():
            (bin_dir / name).write_text(body, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        keys = (
            "AIRFLOW_ADMIN_PASSWORD", "AIRFLOW_FERNET_KEY", "AIRFLOW_SECRET_KEY",
            "AIRFLOW_JWT_SECRET", "AIRFLOW_DB_PASSWORD", "LG_DEMO_ML_WRITER_PASSWORD",
        )
        (live / ".env").write_text(
            "".join(f"{key}=placeholder-{key}\n" for key in keys)
            + "LG_ML_IMAGE=registry.invalid/ml@sha256:" + "0" * 64 + "\n",
            encoding="utf-8",
        )
        (root / "meminfo").write_text("MemAvailable: 33554432 kB\n", encoding="utf-8")
        self.log = root / "docker.log"
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "LG_BASE": str(self.base),
            "LG_DATA_ROOT": str(self.base / "data"),
            "LG_LOG_DIR": str(root / "logs"),
            "LG_MEMINFO_FILE": str(root / "meminfo"),
            "STUB_LOG": str(self.log),
            "STUB_STATE": str(state),
        }

    def up(self):
        self.log.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", str(DEMO_SCRIPT), "up"], env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_up_from_empty_state_seeds_in_order_and_is_idempotent(self):
        first = self.up()

        def position(fragment):
            return next(i for i, line in enumerate(first) if fragment in line)

        self.assertLess(position("--wait mlflow mlflow-demo-registry"), position("seed_demo_champion.py"))
        self.assertLess(position("pull registry.invalid/ml"), position("seed_demo_champion.py"))
        self.assertLess(position("seed_demo_champion.py"), position("up -d airflow-scheduler"))
        # No production champion exists, and none is needed.
        self.assertFalse((self.base / "data" / "artifacts").exists())
        second = self.up()
        self.assertFalse([line for line in second if line.startswith(("run ", "pull "))])
        self.assertTrue([line for line in second if line.endswith("up -d airflow-scheduler")])


if __name__ == "__main__":
    unittest.main()
