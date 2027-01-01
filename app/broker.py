"""Serve fixed benchmark operations over a systemd-owned Unix socket."""
import inspect
import json
import logging
import socket
import socketserver

from fastapi import HTTPException
from pydantic import ValidationError

from . import checker_config, map_catalog, audit, blender_clients, loops, runner, plot_setup, project_prompt, gallery, gallery_job
from .candidate_runner import validate_access
from .rpc import MAX_MESSAGE


def candidate(name, candidate):
    with runner._lock:
        return runner.add_candidate(name, runner.CandidateIn(**candidate))


def runtime(maximum, preview=False, expected=None, additions=(), loop_id=None, waiting=None):
    return loops.capacity(maximum, preview, expected, additions, loop_id, waiting)


def plot_options(name):
    project = runner.load_project(name)
    if project.get("maps"):
        maps = runner.public_project(project)["maps"]
        return {"profiles": plot_setup.choices(runner.ROOT, project, runner.PROJECTS / name),
                "maps": maps, "areas": maps[0]["plots"] if len(maps) == 1 else []}
    areas = runner.ROOT / "data/areas" / name
    used = {c.get("plot", c["name"]) for c in project["candidates"]}
    return {"profiles": plot_setup.choices(runner.ROOT, project, runner.PROJECTS / name),
            "areas": sorted(p.name for p in areas.iterdir() if p.is_dir() and p.name not in used)
            if areas.is_dir() else None}


def create_plot(name, candidate):
    with runner._lock:
        project = runner.load_project(name)
        source = runner.PROJECTS / name / "project.json"
        if not source.is_file():
            raise HTTPException(409, "Project directory required")
        item = plot_setup.NewPlot(**candidate)
        maps = map_catalog.enabled_maps(project)
        if not item.map_id and len(maps) == 1:
            item.map_id = maps[0]
        runner.validate_assignment(project, dict(name=item.name, map_id=item.map_id, plot=item.plot or item.name))
        plot_setup.create(runner.ROOT, source, project, item)
        return runner.public_project(runner.load_project(name))


def set_candidate_enabled(name, cand, enabled):
    """Serialize release and reacquisition with candidate creation and dispatch."""
    if type(enabled) is not bool:
        raise HTTPException(400, "Expected a boolean enabled flag")
    with loops._changed, runner._lock:
        project = runner.load_project(name)
        current = next((c for c in project["candidates"] if c["name"] == cand), None)
        if current is None:
            raise HTTPException(404, "Unknown project candidate")
        if current.get("enabled", True) == enabled:
            return runner.public_project(project)
        pair = (name, cand)
        state = loops._read() if loops._active else {}
        if enabled:
            runner.validate_assignment(project, current)
        else:
            direct = runner._running.get(cand)
            busy = direct and direct.get("project") == name and direct["proc"].poll() is None
            if busy or gallery_job._active == pair or any(
                    (job["project"], job["candidate"]) == pair for job in state.get("active_runs", [])):
                raise HTTPException(409, "Wait for the candidate to finish or cancel its run before disabling it")
        source = runner.PROJECTS / name / "project.json"
        if not source.exists():
            source = runner.PROJECTS / f"{name}.json"
        raw = json.loads(source.read_bytes())
        row = next((c for c in raw["candidates"] if c["name"] == cand), None)
        if row is None:
            raise HTTPException(409, "This candidate is missing from the project definition")
        row["enabled"] = enabled
        plot_setup.write_json(source, raw)
        if not enabled and any(tuple(item) == pair for item in state.get("queue", [])):
            loops.remove_from_queue(state, pair)
            loops._save(state)
            loops._changed.notify_all()
        return runner.public_project(runner.load_project(name))


def set_stage_plan(name, cand, stages, starting_stage=None, removed_stages=(), map_id=None, plot=None):
    with loops._guard, runner._lock:
        project = runner.load_project(name)
        profiles = plot_setup.profiles(runner.ROOT, project)
        if cand not in profiles:
            raise HTTPException(404, "Unknown candidate profile")
        env, _ = plot_setup.catalog(runner.ROOT, project, profiles[cand], cand)
        provider = env["PI_PROVIDER_ALIAS"].strip("\"'")
        current = next(c for c in project["candidates"] if c["name"] == cand)
        runner.require_enabled(current)
        default = current["model"]
        plan = plot_setup.StagePlan(stages=stages).stages
        if any(row.platform == "vibe" for row in plan.values()) and not profiles[cand].get("vibe_image"):
            raise HTTPException(400, "No Vibe image installed for this candidate")
        removed = set(removed_stages)
        excluded = set(current.get("excluded_stages", []))
        available = set(runner.stage_files(project))
        existing = runner.planned_stages(current)
        active = runner._running.get(cand)
        floor = 1
        if active and active.get("project") == name and active["proc"].poll() is None:
            floor = max(floor, active.get("stage") or 0)
        for job in loops._read().get("active_runs", []) if loops._active else []:
            if job["project"] == name and job["candidate"] == cand and job.get("stage"):
                number = job["stage"].removeprefix("stage").removesuffix(".txt")
                if number.isdigit():
                    floor = max(floor, int(number))
        if any(stage <= floor for stage in removed):
            raise HTTPException(409, f"Stages through {floor} are protected")
        if removed & plan.keys() or any(stage < 0 for stage in plan):
            raise HTTPException(409, "Reload the available stages")
        for stage, row in plan.items():
            blender_clients.validate(project, runner.PROJECTS / name, stage, row.platform, row.blender_mcp)
            validate_access(profiles[cand], provider, row.platform, row.access, row.model or default, row.thinking)
        source = runner.PROJECTS / name / "project.json"
        raw = json.loads(source.read_bytes())
        candidate = next((c for c in raw["candidates"] if c["name"] == cand), None)
        if candidate is None:
            raise HTTPException(404, "Unknown project candidate")
        if map_id is not None or plot is not None:
            if not (project.get("maps") and map_id and plot):
                raise HTTPException(400, "Select a map and a plot together")
            if (active and active["proc"].poll() is None) or any(
                    job["project"] == name and job["candidate"] == cand
                    for job in loops._read().get("active_runs", []) if loops._active):
                raise HTTPException(409, "Wait for the candidate to finish before changing its plot")
            runner.validate_assignment(project, dict(current, map_id=map_id, plot=plot), current)
            candidate.update(map_id=map_id, plot=plot)
        candidate["excluded_stages"] = sorted(((excluded | removed) - plan.keys()) & available)
        selected = current.get("stage") if starting_stage is None else starting_stage
        if selected not in (existing | plan.keys()) - removed:
            raise HTTPException(400, "Select an available starting stage")
        if starting_stage is not None:
            candidate["starting_stage"] = starting_stage
        # Replace submitted rows only. A null value restores the candidate default.
        touched = {str(n) for n in plan.keys() | removed}
        for field in ("model", "thinking", "platform", "access", "blender_mcp"):
            if field == "blender_mcp" and "stage_blender_mcp" not in candidate and not any(r.blender_mcp for r in plan.values()):
                continue
            values = candidate.setdefault("stage_" + field, {})
            for key in touched:
                values.pop(key, None)
            for n, row in plan.items():
                value = getattr(row, field)
                if value is not None:
                    values[str(n)] = value
        plot_setup.write_json(source, raw)
        return runner.public_project(runner.load_project(name))


def project_prompt_settings(name, text=None, expected=None, variables=None):
    runner.load_project(name)
    folder = runner.PROJECTS / name
    with runner._lock:
        if text is not None:
            project_prompt.save(folder, text, expected)
        if variables is not None:
            project_prompt.save_env(folder, variables, expected)
        values = project_prompt.read_env(folder)
        current = project_prompt.read(folder)
        return {"text": current, "revision": project_prompt.revision(current), "variables": values,
                "env_revision": project_prompt.revision(project_prompt.env_text(values))}


def run_audit(run_id, offset=None, limit=100):
    try:
        return audit.page(run_id, offset, limit)
    except FileNotFoundError:
        raise HTTPException(404, "Run audit not found or expired") from None
    except ValueError:
        raise HTTPException(400, "Invalid run ID or audit page") from None


ACTIONS = {
    "run_audit": run_audit,
    "render_now": gallery_job.render_now, "render_status": gallery_job.status,
    "list_renderings": gallery.list_renderings, "get_rendering": gallery.get_rendering,
    "checker": checker_config.settings,
    "recheck": runner.recheck_run,
    "projectPrompt": project_prompt_settings,
    "setCandidateEnabled": set_candidate_enabled,
    "setStagePlan": set_stage_plan, "plotOptions": plot_options, "createPlot": create_plot,
    "continueCompleted": loops.continue_completed, "changeMode": loops.change_mode, "cancel": loops.cancel, "settings": loops.settings,
    "loop": loops.start, "loopStatus": loops.status,
    "health": runner.health, "projects": runner.list_projects, "log": runner.run_log,
    "runtime": runtime, "candidate": candidate, "run": runner.run_candidate,
    "render": runner.render_project, "publish": runner.publish,
}


class Request(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            raw = self.rfile.readline(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE:
                raise ValueError("Oversized request")
            msg = json.loads(raw)
            action = ACTIONS[msg["action"]]
            params = msg["params"]
            inspect.signature(action).bind(**params)
        except (ValueError, KeyError, TypeError, OSError):
            reply = {"status": 400, "error": "Invalid runner request"}
        else:
            try:
                value = action(**params)
                if isinstance(value, bytes):
                    self.wfile.write(json.dumps({"image_bytes": len(value)}).encode() + b"\n")
                    self.wfile.write(value)
                    return
                reply = {"result": value}
            except HTTPException as error:
                reply = {"status": error.status_code, "error": error.detail}
            except (TypeError, ValidationError):
                reply = {"status": 400, "error": "Invalid operation parameters"}
            except Exception as error:
                logging.error("Runner operation failed (%s)", type(error).__name__)
                reply = {"status": 500, "error": "Benchmark operation failed"}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


def serve():
    loops.recover()
    with socketserver.ThreadingUnixStreamServer("", Request, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = socket.socket(fileno=3)
        server.serve_forever()


if __name__ == "__main__":
    serve()
