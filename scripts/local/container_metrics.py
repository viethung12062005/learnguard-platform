"""Host process: write container_last_seen for the local project's running containers."""

import os
import subprocess
import sys
import time
from pathlib import Path


def render(names, now):
    lines = ["# TYPE container_last_seen gauge"]
    lines += [f'container_last_seen{{name="{name}"}} {int(now)}' for name in sorted(names)]
    return "\n".join(lines) + "\n"


def main(project, target):
    target = Path(target)
    temporary = target.with_suffix(".tmp")
    while True:
        result = subprocess.run(
            ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
             "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            temporary.write_text(render(result.stdout.split(), time.time()))
            os.chmod(temporary, 0o644)
            temporary.replace(target)
        time.sleep(5)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
