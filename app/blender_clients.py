"""Per-stage Blender clients. Endpoints, images and commands stay runner-owned."""
import json
import os
import subprocess
from pathlib import Path
import shlex

from fastapi import HTTPException

PI_EXTENSION = "/usr/local/lib/benchmark-blender.mjs"
HERMES_IMAGE = "docker.io/nousresearch/hermes-agent:latest"


def options(project, instructions):
    path = instructions / "tasks.json"
    if (not path.is_file() or path.is_symlink() or not project.get("remove_container_after_run")
            or project.get("session_mode") != "ephemeral" or shlex.split(project.get("exec_command", "")) != ["pi", "%stage_txt%"]):
        return {}
    tasks = json.loads(path.read_bytes())
    before = tasks.get("before_agent", {})
    if not before.get("load_scene") or not before.get("render_previous"):
        return {}
    clients = tasks.get("agent", {}).get("blender_mcp_clients", [])
    return {agent: {"from_stage": tasks["from_stage"], "required": agent == "hermes"}
            for agent in ("pi", "hermes") if agent in clients}


def validate(project, instructions, stage, platform, enabled):
    if type(enabled) is not bool:
        raise HTTPException(400, "Expected a boolean for blender_mcp")
    if not enabled:
        if platform == "hermes":
            raise HTTPException(400, "Hermes requires Blender MCP")
        return
    client = options(project, instructions).get(platform)
    if not client or stage < client["from_stage"]:
        raise HTTPException(400, "Blender MCP is unavailable for this stage or agent")


def preflight(podman, container):
    """Probe the real tool list, not just the listening socket."""
    script = f"""
import {{connect}} from '{PI_EXTENSION}';
const client = await connect();
try {{
  const info = await client.call("get_scene_info", {{}}, AbortSignal.timeout(30000));
  if (info.isError) throw Error("Cannot read the active Blender scene");
}} finally {{ await client.close(); }}
"""
    subprocess.run([podman, "exec", "--user", "builder", container,
                    "/opt/competition/pi-node/bin/node", "--input-type=module", "-e", script],
                   timeout=65, check=True)


def hermes_command(podman, container, args, argv, cidfile):
    """Share Blender's loopback and scoped mounts. No host sockets or agent homes."""
    # Rootless UID 0 maps to the workspace owner. Use the existing image mapping
    # with all capabilities dropped and a read-only root filesystem.
    command = [podman, "run", "--pull=never", "--rm", "-i", "--cidfile", str(cidfile),
               "--network=container:" + container, "--image-volume=ignore",
               "--user=0:0", "--read-only",
               "--cap-drop=ALL", "--security-opt=no-new-privileges", "--workdir=/workspace",
               "--env", "HOME=/tmp", "--env", "HERMES_HOME=/tmp/benchmark-hermes",
               "--env", "OPENAI_V1_URL", "--env", "OPENAI_V1_KEY",
               "-v", f"{Path(__file__).with_name('hermes_stage.py')}:/benchmark-hermes.py:ro"]
    for flag, value in zip(args, args[1:]):
        if flag in ("-v", "--tmpfs"):
            parts = value.split(":")
            dest = parts[1] if flag == "-v" else parts[0]
            if dest.split("/", 2)[1] in ("workspace", "instructions", "data", "review"):
                command.extend([flag, value])
    command.extend(["--entrypoint=/opt/hermes/.venv/bin/python", HERMES_IMAGE,
                    "-I", "/benchmark-hermes.py", argv[2], argv[4]])
    return command


def run_hermes(podman, container, args, argv, cidfile, run_id):
    from . import audit

    env = Path(args[args.index("--env-file") + 1])
    if env.stat().st_mode & 0o077:
        raise ValueError("Hermes credentials must be private")
    settings = dict(line.split("=", 1) for line in env.read_text().splitlines() if "=" in line)
    connection = {key: settings[key].strip("\"'") for key in ("OPENAI_V1_URL", "OPENAI_V1_KEY")}
    if not all(connection.values()):
        raise ValueError("Missing Hermes API configuration")
    command = hermes_command(podman, container, args, argv, cidfile)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={**os.environ, **connection}) as process:
        with process.stdin:
            process.stdin.write(argv[-1].encode())
        for line in process.stdout:
            if line.startswith(b"benchmark-tool "):
                name = line[15:].strip().decode(errors="replace")
                if name in {"terminal", "read_file", "write_file", "patch", "search_files",
                            "mcp__blender__look", "mcp__blender__get_addon_status",
                            "mcp__blender__get_scene_info", "mcp__blender__get_object_info",
                            "mcp__blender__get_viewport_screenshot", "mcp__blender__execute_blender_code"}:
                    audit.record(run_id, "tool", name.replace("mcp__blender__", "Blender · "), "requested", tool=name)
        return process.wait()


def stop_hermes(podman, runtime):
    path = runtime / "hermes.cid"
    if path.is_file():
        subprocess.run([podman, "rm", "--force", "--ignore", "--cidfile", str(path)], timeout=60, check=True)
        path.unlink(missing_ok=True)
