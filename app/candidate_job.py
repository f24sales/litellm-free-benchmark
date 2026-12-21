"""Execute one disposable candidate inside its transient user service."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from .candidate_render import prepare_render
from .candidate_runner import RUN_SESSION, ensure_runner
from .live_activity import Activity, VibeActivity


def relay_activity(podman, container, argv, destination):
    """Stream tool events while the disposable container exists. Never copy a journal."""
    vibe = argv[0] != "pi"
    activity = VibeActivity(datetime.fromtimestamp(0, timezone.utc)) if vibe else Activity()
    script = Path(__file__).with_name("journal_stream.py").read_text()
    command = [podman, "exec", "--user", "builder", container, "python3", "-I", "-u",
               "-c", script, RUN_SESSION, argv[2] if vibe else ""]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as reader:
        for line in reader.stdout:
            try:
                activity.consume(json.loads(line))
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                continue
            temp = destination.with_suffix(".tmp")
            temp.write_text(json.dumps(list(activity.events)))
            temp.replace(destination)


def pi_command(podman, container, argv):
    return [podman, "exec", "--user", "builder", "-e", "HOME=/home/builder",
            "-e", "PI_CODING_AGENT_DIR=/home/builder/.pi/agent",
            "--workdir", "/workspace", container, "flock", "-n",
            "/tmp/benchmark-pi-run.lock", *argv]


def main():
    podman = sys.argv[1]
    plan = json.load(sys.stdin)
    cidfile = Path(os.environ["RUNTIME_DIRECTORY"]) / "container.id"
    ephemeral = sys.argv[2:] == ["--ephemeral"]
    feed = cidfile.with_name("activity.json")
    if ephemeral:
        feed.write_text("[]")
    render = prepare_render(plan[3], cidfile.parent, plan[1], plan[4])
    ensure_runner(podman, plan, cidfile=cidfile)
    container = cidfile.read_text().strip()
    relay = None
    try:
        code = render.preview(podman, container) if render else 0
        if code == 0:
            if ephemeral:
                relay = Thread(target=relay_activity, args=(podman, container, plan[4], feed),
                               daemon=True)
                relay.start()
            code = subprocess.run(pi_command(podman, container, plan[4])).returncode
        if code == 0 and render and render.render_export:
            code = render.run(podman, container)
    finally:
        # Reap conmon before the user manager waits for the service cgroup.
        # ExecStopPost remains responsible if this process is interrupted.
        cleanup = subprocess.run([podman, "rm", "--force", "--ignore", container], timeout=60)
        if relay:
            relay.join(timeout=2)
    return code or cleanup.returncode


if __name__ == "__main__":
    sys.exit(main())
