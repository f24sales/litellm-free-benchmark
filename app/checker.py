"""Run a checked delivery after the builder has exited and before publication."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import uuid4

from . import audit, candidate_job, candidate_render, checker_judge, gallery, project_prompt, runner
from .checker_store import load, sync, verify_tree
from .oneshot import write


def empty_record(run, options, stage):
    return dict(run_id=run, stage=stage, model=options["model"], status="error", reason="Checker interrupted.",
                **{key: options[key] for key in ("profile", "platform", "access", "thinking", "decision",
                                                  "include_stage_prompt", "rounds") if key in options},
                task="", changed=dict(added=0, removed=0, replaced=0), answers=[], stop=True, pending=False)


def feedback(state):
    lines = []
    if state.get("task"):
        lines.append("Fix now: " + state["task"])
    if state.get("rejected"):
        lines.append("Already rejected: " + " | ".join(state["rejected"][-5:]))
    return "\n".join(lines)


def decide(state, record, options):
    status = record["status"]
    if status != "error":
        state.pop("pending", None)
        state["task"] = record["task"]
        if status == "accepted":
            state.update(count=0, accepted=record["run_id"])
        else:
            state["count"] = state.get("count", 0) + 1
            state["rejected"] = (state.get("rejected", []) + [record["reason"][:140]])[-5:]
    elif record["pending"]:
        state["pending"] = record["run_id"]
    record["rejects_in_row"] = state.get("count", 0)
    record["stop"] = status == "error" or record["rejects_in_row"] >= options["max_rejects_in_row"]


def evaluate(options, record, report, previous, prompt, images):
    record["changed"] = report["changed"]
    counts = record["changed"]
    if report["violations"]:
        return "rejected", " ".join(report["violations"]), report["violations"][0]
    if not previous:
        return "accepted", "Initial building passed structural checks.", ""
    if not sum(counts.values()):
        return "no_change", "No block changed.", "Change the building to address the current stage."
    if record["stage"] == 4 and (counts["added"] or counts["removed"]):
        return "rejected", "Block positions changed.", "Restore all positions and change only block materials."
    if sum(counts.values()) < options["min_changed_blocks"]:
        return "rejected", "Below the changed block minimum.", "Meet the configured block minimum for this stage."
    return checker_judge.compare(options, prompt, images, record["answers"])


def inspect_build(podman, folder, meta, options, record):
    if not record["stage"]:
        return "accepted", "Valid stage 0 plan. No comparison required.", ""
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        output = Path(temp)
        args = [podman, "run", "--rm", "--pull=never", "--network=none", "--read-only",
                "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", "0:0",
                "-e", "HOME=/tmp", "-v", f"{Path(__file__).with_name('checker_blender.py')}:/verify.py:ro",
                "-v", f"{folder}/spec.json:/input/spec.json:ro", "-v", f"{output}:/output:rw",
                "-v", f"{folder}/workspace/{meta['scene']}:/input/new.blend:ro"]
        if meta["previous"]:
            args += ["-v", f"{folder}/old.blend:/input/old.blend:ro"]
        args += ["--entrypoint", "blender", meta["image"], "--background", "--factory-startup",
                 "--disable-autoexec", "--python-exit-code", "1", "--python", "/verify.py", "--", "/input", "/output"]
        cid = Path(os.environ.get("RUNTIME_DIRECTORY", folder)) / "checker.cid"
        args[2:2] = ["--cidfile", str(cid)]
        try:
            subprocess.run(args, timeout=options["timeout_seconds"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            if cid.is_file():
                subprocess.run([podman, "rm", "--force", "--ignore", "--cidfile", str(cid)],
                               timeout=60, capture_output=True)
                cid.unlink(missing_ok=True)
        verify_tree(output)
        report = json.loads((output / "report.json").read_bytes())
        images = {key: [output / f"{key}-{n}.png" for n in range(4)] for key in ("old", "new")}
        if meta["previous"] and not report["violations"] and not all(
                gallery.valid_png(p) for paths in images.values() for p in paths):
            raise ValueError("Incomplete comparison renders")
        return evaluate(options, record, report, meta["previous"], (folder / "stage.txt").read_text(), images)


def isolate(plan, folder, workspace, stage):
    args = plan[3]
    mounts = {}
    bound = set()
    if any(arg.split("=")[0] in ("--mount", "--volume", "--volumes-from", "--privileged", "--pid",
                                "--env-host", "--env-merge") for arg in args):
        raise ValueError("Unsupported builder mount or namespace")
    for i, flag in enumerate(args[:-1]):
        if flag != "-v":
            continue
        value = args[i + 1]
        host, target, *flags = value.split(":")
        mounts[target] = Path(host)
        if target == "/workspace":
            if Path(host).resolve() != workspace or target in bound:
                raise ValueError("Unexpected workspace bind")
            args[i + 1] = f"{folder}/workspace:/workspace:rw"
            bound.add(target)
        elif target == f"/instructions/stage{stage}.txt":
            shutil.copyfile(host, folder / "stage.txt")
            args[i + 1] = f"{folder}/stage.txt:{target}:ro"
            bound.add(target)
        elif host.startswith("/") and "ro" not in flags:
            source = Path(host).resolve()
            protected = (workspace, runner.DATA.resolve(), runner.PROJECTS.resolve(), runner.ROOT / "app",
                         (runner.PROJECTS / plan[1].split("/")[0]).resolve())
            if any(path.is_relative_to(source) or source.is_relative_to(path) for path in protected):
                raise ValueError("Unsafe builder mount")
    if len(bound) != 2:
        raise ValueError("Checked builds need a workspace and a private stage")
    plan[2] = uuid4().hex
    return mounts


def reserve(store, state, export, stage):
    month = datetime.now(timezone.utc).strftime("%Y.%m")
    names = [path.name for path in export.iterdir()] if export.exists() else []
    passes = state.setdefault("passes", {})
    stem = candidate_render.next_delivery_stem(f"stage{stage}.txt", month, names + list(passes.values()))
    passes[f"{stage}-{month}"] = stem
    write(store.state, state)
    sync(store.root)
    return stem


def fingerprint(workspace):
    digest = sha256()
    for path in sorted(workspace.rglob("*")):
        if path.is_file():
            info = path.stat()
            digest.update(json.dumps([str(path.relative_to(workspace)), info.st_size, info.st_mtime_ns]).encode())
    return digest.hexdigest()


def build(store, folder, state, payload, workspace, record, settings):
    from .floor_plan import draw
    stage = record["stage"]
    plan = payload["plan"]
    if folder.is_relative_to(workspace) or workspace.is_relative_to(store.root):
        raise ValueError("Workspace and private state must be disjoint")
    verify_tree(workspace)
    baseline = fingerprint(workspace)
    shutil.copytree(workspace, folder / "workspace")
    mounts = isolate(plan, folder, workspace, stage)
    project = runner.PROJECTS / settings["project"]
    relative = Path(project_prompt.render("$EXPORT", settings["stage"],
                   project_prompt.read_env(project))).relative_to("/workspace")
    if not relative.parts or ".." in relative.parts:
        raise ValueError("Invalid export location")
    export = workspace / relative
    stem = reserve(store, state, export, stage)
    record["stem"] = stem
    previous = None
    if stage:
        # Bootstrap once from the last published delivery. Subsequently only the
        # accepted pointer can select a predecessor, regardless of modification times.
        if state.get("scene"):
            scene = workspace / state["scene"]
            previous = (scene, scene.with_name(scene.stem + "_audit.json"), state["builder"])
        else:
            previous = candidate_render.previous_build(project, payload["candidate"]["name"], relative,
                                                       candidate_render.snapshots(export))
        if previous:
            shutil.copyfile(previous[0], folder / "old.blend")
            previous = (folder / "old.blend", *previous[1:])
            plan[4][-1] += "\n\nStart from /instructions/previous.blend. Save a separate new delivery."
        shutil.copyfile(mounts["/data"] / "spec.json", folder / "spec.json")
    if extra := feedback(state):
        plan[4][-1] += "\n\n" + extra
    check = dict(stem=stem, previous=previous, stage=stage)
    code = candidate_job.execute(payload["podman"], plan, payload["ephemeral"], record["run_id"], check=check)
    if code:
        raise candidate_render.DeliveryError("Build or rendering failed.")
    work = folder / "workspace"
    verify_tree(work)
    if stage:
        # Keep accepted exports immutable, including when a builder deletes a file.
        for path in export.glob("*.blend"):
            copy = work / relative / path.name
            if not copy.is_file() or copy.stat().st_mtime_ns != path.stat().st_mtime_ns:
                raise candidate_render.DeliveryError("Do not remove or overwrite earlier deliveries.")
    item = payload["candidate"]
    meta = dict(workspace=item["workspace"], location=[item.get("map_id"), item.get("plot")],
                image=plan[3][-1], previous=bool(previous),
                baseline=baseline, stem=stem, builder=settings, scene=None, views=[])
    if not stage:
        # A planning run must never introduce an unchecked scene.
        if fingerprint(work / relative) != fingerprint(export):
            raise candidate_render.DeliveryError("Stage 0 cannot change building exports.")
        draw(load(work / "spec.json"), payload["candidate"]["name"], folder / "plan.png")
    else:
        meta.update(scene=str(relative / (stem + ".blend")), views=check["views"])
        path = work / meta["scene"]
        for view in meta["views"]:
            if not gallery.valid_png(path.with_name(stem + "_" + view + ".png")):
                raise candidate_render.DeliveryError("Incomplete render set.")
    write(folder / "ready.json", meta)
    return meta


def execute(store, payload, workspace, row, update):
    options = dict(payload["checker"], project=row["settings"]["project"])
    run = row["run_id"]
    settings = row["settings"]
    stage = int(settings["stage"][5:-4])
    state = load(store.state)
    retry = payload.get("recheck")
    if state.get("pending") != retry:
        raise ValueError("Pending run changed")
    if state.get("stage") != stage:
        state.update(stage=stage, task="", rejected=[], count=0)
    record = empty_record(run, options, stage)
    if retry:
        record["recheck_of"] = retry
        record["stem"] = load(store.root / "pending" / retry / "ready.json")["stem"]
    folder = store.root / "pending" / retry if retry else store.root / ("build-" + run)
    store.begin(workspace, record, folder)
    meta = None
    try:
        if retry:
            meta = load(folder / "ready.json")
        else:
            folder.mkdir(mode=0o700)
            meta = build(store, folder, state, payload, workspace, record, settings)
        update(phase="Checking delivery")
        audit.record(run, "phase", "Checking delivery", "started")
        status, reason, task = inspect_build(payload["podman"], folder, meta, options, record)
        if status == "accepted" and fingerprint(workspace) != meta["baseline"]:
            raise ValueError("Workspace changed outside the build")
        record.update(status=status, reason=reason, task=task)
    except checker_judge.VisionError:
        record.update(pending=True, reason="Image input could not be verified for every judge deployment.")
    except Exception as exc:
        record.update(pending=bool(meta or retry), reason=(
            str(exc) if isinstance(exc, candidate_render.DeliveryError)
            else f"{'Checker' if meta else 'Build'} failed ({type(exc).__name__})."))
    decide(state, record, options)
    if record["status"] == "accepted" and meta["scene"]:
        state.update(scene=meta["scene"], builder=meta["builder"])
    store.finish(record, state)
    return record, meta
