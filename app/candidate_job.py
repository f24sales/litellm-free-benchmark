"""Execute one disposable candidate inside its transient user service."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread

from . import audit, blender_clients, blender_quadlet

from .candidate_render import DeliveryError, prepare_render
from .candidate_runner import RUN_SESSION, ensure_runner
from .live_activity import Activity, VibeActivity


def relay_activity(podman, container, argv, destination, run_id=None, stop=None):
    """Stream tool events while the disposable container exists. Never copy a journal."""
    vibe = argv[0] != "pi"
    activity = VibeActivity(datetime.fromtimestamp(0, timezone.utc), run_id) if vibe else Activity(run_id)
    script = Path(__file__).with_name("journal_stream.py").read_text()
    command = [
        podman,
        "exec",
        "-i",
        "--user",
        "builder",
        container,
        "python3",
        "-I",
        "-u",
        "-c",
        script,
        RUN_SESSION,
        argv[2] if vibe else "",
    ]
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as reader:
        if stop is not None:

            def finish():
                stop.wait()
                try:
                    reader.stdin.close()
                except OSError:
                    pass

            Thread(target=finish, daemon=True).start()
        for line in reader.stdout:
            try:
                activity.consume(json.loads(line))
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                continue
            if run_id:
                continue
            temp = destination.with_suffix(".tmp")
            temp.write_text(json.dumps(list(activity.events)))
            temp.replace(destination)
        if run_id and (reader.wait() or not activity.events):
            audit.record(
                run_id,
                "capture",
                "No tool events captured" if not activity.events else "Tool journal interrupted",
                "incomplete",
                partial=True,
            )


def pi_command(podman, container, argv):
    return [
        podman,
        "exec",
        "--user",
        "builder",
        "-e",
        "HOME=/home/builder",
        "-e",
        "PI_CODING_AGENT_DIR=/home/builder/.pi/agent",
        "--workdir",
        "/workspace",
        container,
        "flock",
        "-n",
        "/tmp/benchmark-pi-run.lock",
        *argv,
    ]


def main():
    podman = sys.argv[1]
    plan = json.load(sys.stdin)
    ephemeral = "--ephemeral" in sys.argv
    run_id = sys.argv[sys.argv.index("--run-id") + 1] if "--run-id" in sys.argv else None
    return execute(podman, plan, ephemeral, run_id)


def execute(podman, plan, ephemeral, run_id, *, check=None):
    cidfile = Path(os.environ["RUNTIME_DIRECTORY"]) / "container.id"
    feed = cidfile.with_name("activity.json")
    if ephemeral:
        feed.write_text(json.dumps({"audit": run_id} if run_id else []))
    try:
        render = prepare_render(plan[3], cidfile.parent, plan[1], plan[4], **({"check": check} if check else {}))
        if check and check["stage"] and not (render and render.render_export):
            raise DeliveryError("Checked buildings require a configured export renderer.")
    except Exception as error:
        audit.record(run_id, "phase", "Prepare renderer", "failed", error_type=type(error).__name__)
        raise
    argv = plan[4]
    prompt = (
        argv[5]
        if argv[1:2] == ["/usr/local/lib/benchmark-vibe-stage.py"]
        else argv[-1]
        if "--print" in argv
        else json.dumps(argv)
    )
    audit.record(
        run_id,
        "prompt",
        "Agent prompt fingerprint",
        "recorded",
        prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
    )
    lease = None
    try:
        if render and getattr(render, "blender_mcp_quadlet", False) is True:
            lease = blender_quadlet.start(podman, plan, cidfile)
        else:
            ensure_runner(podman, plan, cidfile=cidfile)
    except Exception as error:
        audit.record(run_id, "phase", "Start container", "failed", error_type=type(error).__name__)
        raise
    container = cidfile.read_text().strip()
    relay = None
    stop = Event()
    phase = "Preview"
    try:
        code = 0
        if render and render.review:
            audit.record(run_id, "phase", phase, "started")
            code = render.preview(podman, container)
            audit.record(run_id, "phase", phase, "failed" if code else "completed", code=code)
        if code == 0 and render and getattr(render, "load_scene", False) is True:
            phase = "Load scene"
            audit.record(run_id, "phase", phase, "started")
            render.open_scene(podman, container)
            audit.record(run_id, "phase", phase, "completed")
        if code == 0 and "BLENDER_MCP_ENABLED=1" in plan[3]:
            phase = "Connect Blender MCP"
            audit.record(run_id, "phase", phase, "started")
            try:
                blender_clients.preflight(podman, container)
            except (subprocess.SubprocessError, OSError):
                raise DeliveryError("Cannot read the Blender MCP scene.", phase=phase) from None
            audit.record(run_id, "phase", phase, "completed")
        if code == 0:
            if ephemeral and argv[0] != "hermes":
                relay = Thread(
                    target=relay_activity, args=(podman, container, plan[4], feed, run_id, stop), daemon=True
                )
                relay.start()
            phase = {"pi": "Run Pi", "hermes": "Run Hermes"}.get(argv[0], "Run Vibe")
            audit.record(run_id, "phase", phase, "started")
            if argv[0] == "hermes":
                code = blender_clients.run_hermes(podman, container, plan[3], argv, cidfile.with_name("hermes.cid"), run_id)
            else:
                code = subprocess.run(pi_command(podman, container, argv)).returncode
            stop.set()
            if relay:
                relay.join(timeout=5)
                if relay.is_alive():
                    audit.record(
                        run_id, "capture", "Tool journal drain timed out", "incomplete", partial=True
                    )
            audit.record(run_id, "phase", phase, "failed" if code else "completed", code=code)
        if code == 0 and render and render.render_export:
            phase = "Check delivery"
            audit.record(run_id, "phase", phase, "started")
            scene = render.check_delivery()
            if getattr(render, "audit_scene", False) is True:
                render.open_scene(podman, container, scene)
            audit.record(run_id, "phase", phase, "completed")
            phase = "Render export"
            audit.record(run_id, "phase", phase, "started")
            code = render.run(podman, container, scene)
            audit.record(run_id, "phase", phase, "failed" if code else "completed", code=code)
    except DeliveryError as error:
        audit.record(run_id, "phase", phase, "failed", error_type="DeliveryError")
        audit.record(run_id, "error", str(error), "failed")
        print(str(error), flush=True)
        raise
    except Exception as error:
        audit.record(run_id, "phase", phase, "failed", error_type=type(error).__name__)
        raise
    finally:
        stop.set()
        # Reap conmon before the user manager waits for the service cgroup.
        # ExecStopPost remains responsible if this process is interrupted.
        if argv[0] == "hermes":
            blender_clients.stop_hermes(podman, cidfile.parent)
        if lease is not None:
            try:
                blender_quadlet.stop(cidfile.parent)
            finally:
                lease.close()
        cleanup = subprocess.run([podman, "rm", "--force", "--ignore", container], timeout=60)
        audit.record(
            run_id,
            "phase",
            "Container cleanup",
            "failed" if cleanup.returncode else "completed",
            code=cleanup.returncode,
        )
        if relay:
            relay.join(timeout=2)
    return code or cleanup.returncode


if __name__ == "__main__":
    sys.exit(main())
