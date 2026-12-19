"""Execute one disposable candidate inside its transient user service."""
import json
import os
from pathlib import Path
import subprocess
import sys

from .candidate_render import prepare_render
from .candidate_runner import ensure_runner


def pi_command(podman, container, argv):
    return [podman, "exec", "--user", "builder", "-e", "HOME=/home/builder",
            "-e", "PI_CODING_AGENT_DIR=/home/builder/.pi/agent",
            "--workdir", "/workspace", container, "flock", "-n",
            "/tmp/benchmark-pi-run.lock", *argv]


def main():
    podman = sys.argv[1]
    plan = json.load(sys.stdin)
    cidfile = Path(os.environ["RUNTIME_DIRECTORY"]) / "container.id"
    render = prepare_render(plan[3], cidfile.parent, plan[1], plan[4])
    ensure_runner(podman, plan, cidfile=cidfile)
    container = cidfile.read_text().strip()
    try:
        code = render.preview(podman, container) if render else 0
        if code == 0:
            code = subprocess.run(pi_command(podman, container, plan[4])).returncode
        if code == 0 and render and render.render_export:
            code = render.run(podman, container)
    finally:
        # Reap conmon before the user manager waits for the service cgroup.
        # ExecStopPost remains responsible if this process is interrupted.
        cleanup = subprocess.run([podman, "rm", "--force", "--ignore", container], timeout=60)
    return code or cleanup.returncode


if __name__ == "__main__":
    sys.exit(main())
