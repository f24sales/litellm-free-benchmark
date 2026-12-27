"""Generate one short-lived user Quadlet from the existing trusted candidate plan."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4


def unit_text(plan):
    name, owner, digest, args = plan[:4]
    if args[:3] != ["--pull=never", "--name", name]:
        raise ValueError("Unexpected candidate container plan")
    # Only the host broker supplies options. Never interpolate agent prompts,
    # command strings, env contents or systemd specifiers into the unit.
    values = [name, owner, digest, *args[3:]]
    if any(not re.fullmatch(r"[a-zA-Z0-9_/.@:=+,~-]+", v) for v in values):
        raise ValueError("Unsupported argument in candidate Quadlet")
    options = ["--replace=false", "--label", "benchmark.owner=" + owner,
               "--label", "benchmark.config=" + digest, *args[3:-1], "-e", "BLENDER_MCP_ENABLED=1"]
    return ("[Container]\n" + f"Image={args[-1]}\nContainerName={name}\nPull=never\n"
            + "PodmanArgs=" + " ".join(options) + "\n[Service]\nRestart=no\nTimeoutStartSec=180\n")


def generate(plan, runtime, stem):
    # Podman 4.9 reads XDG_CONFIG_HOME rather than XDG_RUNTIME_DIR for Quadlets.
    inputs = runtime / "containers/systemd"
    inputs.mkdir(parents=True, mode=0o700, exist_ok=True)
    (inputs / (stem + ".container")).write_text(unit_text(plan))
    subprocess.run(["/usr/libexec/podman/quadlet", "-user", str(runtime)],
                   env={**os.environ, "XDG_CONFIG_HOME": str(runtime)}, capture_output=True,
                   check=True, timeout=30)
    return (runtime / (stem + ".service")).read_bytes()


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], timeout=200, capture_output=True, check=True)


def stop(runtime):
    marker = runtime / "benchmark-quadlet"
    if not marker.exists():
        return
    name = marker.read_text()
    if not re.fullmatch(r"benchmark-blender-[0-9a-f]{32}\.service", name):
        raise ValueError("Invalid benchmark unit name")
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user" / name
    if path.exists():
        systemctl("stop", name)
        path.unlink()
        systemctl("daemon-reload")
    marker.unlink()


def start(podman, plan, cidfile):
    runtime = cidfile.parent
    root = Path(os.environ["XDG_RUNTIME_DIR"])
    lease = (root / "benchmark-blender.lock").open("a")
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stem = "benchmark-blender-" + uuid4().hex
        unit = root / "systemd/user" / (stem + ".service")
        unit.parent.mkdir(parents=True, exist_ok=True)
        data = generate(plan, runtime, stem)
        (runtime / "benchmark-quadlet").write_text(unit.name)
        with unit.open("xb") as stream:
            stream.write(data)
        systemctl("daemon-reload")
        systemctl("start", unit.name)
        cid = (root / (stem + ".cid")).read_text().strip()
        if not re.fullmatch("[a-f0-9]{64}", cid):
            raise RuntimeError("No Blender container ID")
        info = json.loads(subprocess.check_output([podman, "inspect", cid], timeout=30))[0]
        if info["Config"]["Labels"].get("benchmark.config") != plan[2]:
            raise RuntimeError("Unexpected Blender candidate")
        cidfile.write_text(cid)
        return lease
    except BaseException:
        lease.close()
        stop(runtime)
        raise
