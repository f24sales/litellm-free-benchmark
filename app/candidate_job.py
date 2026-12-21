"""Execute one disposable candidate inside its transient user service."""
import json
import os
from pathlib import Path
import subprocess
import sys

from .candidate_render import prepare_render
from .candidate_runner import PI_RUN_SESSION, ensure_runner


def mount_run_session(plan, runtime):
    """Keep live journals only for the lifetime of the transient systemd unit."""
    directory = runtime / "session"
    directory.mkdir(mode=0o700)
    target = PI_RUN_SESSION if plan[4][0] == "pi" else "/home/builder/.vibe/logs/session"
    plan[3][-1:-1] = ["-v", f"{directory}:{target}:rw"]


def pi_command(podman, container, argv):
    return [podman, "exec", "--user", "builder", "-e", "HOME=/home/builder",
            "-e", "PI_CODING_AGENT_DIR=/home/builder/.pi/agent",
            "--workdir", "/workspace", container, "flock", "-n",
            "/tmp/benchmark-pi-run.lock", *argv]


def main():
    podman = sys.argv[1]
    plan = json.load(sys.stdin)
    cidfile = Path(os.environ["RUNTIME_DIRECTORY"]) / "container.id"
    if sys.argv[2:] == ["--ephemeral"]:
        mount_run_session(plan, cidfile.parent)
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
