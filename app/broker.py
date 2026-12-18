"""Serve fixed benchmark operations over a systemd-owned Unix socket."""
import inspect
import json
import logging
import socket
import socketserver

from fastapi import HTTPException
from pydantic import ValidationError

from . import loops, runner, plot_setup
from .candidate_runner import validate_access
from .rpc import MAX_MESSAGE


def candidate(name, candidate):
    return runner.add_candidate(name, runner.CandidateIn(**candidate))


def runtime(maximum):
    return runner.set_runtime(runner.RuntimeIn(max_containers=maximum))


def plot_options(name):
    project = runner.load_project(name)
    areas = runner.ROOT / "data/areas" / name
    used = {c.get("plot", c["name"]) for c in project["candidates"]}
    return {"profiles": plot_setup.choices(runner.ROOT, project),
            "areas": sorted(p.name for p in areas.iterdir() if p.is_dir() and p.name not in used)
            if areas.is_dir() else None}


def create_plot(name, candidate):
    with runner._lock:
        project = runner.load_project(name)
        source = runner.PROJECTS / name / "project.json"
        if not source.is_file():
            raise HTTPException(409, "Project directory required")
        plot_setup.create(runner.ROOT, source, project, plot_setup.NewPlot(**candidate))
        return runner.public_project(runner.load_project(name))


def set_stage_plan(name, cand, stages, starting_stage=None):
    with loops._guard, runner._lock:
        if loops._active or any(row["proc"].poll() is None for row in runner._running.values()):
            raise HTTPException(409, "Wait for the current run to finish")
        project = runner.load_project(name)
        profiles = plot_setup.profiles(runner.ROOT, project)
        if cand not in profiles:
            raise HTTPException(404, "Unknown candidate profile")
        env, _ = plot_setup.catalog(runner.ROOT, profiles[cand], cand)
        provider = env["PI_PROVIDER_ALIAS"].strip("\"'")
        default = next(c["model"] for c in project["candidates"] if c["name"] == cand)
        plan = plot_setup.StagePlan(stages=stages).stages
        if any(row.platform == "vibe" for row in plan.values()) and not profiles[cand].get("vibe_image"):
            raise HTTPException(400, "No Vibe image installed for this candidate")
        if plan.keys() != runner.stage_files(project).keys():
            raise HTTPException(409, "Reload the available stages")
        catalogs = {platform: plot_setup.image_models(profiles[cand], provider, platform)
                    for platform in {row.platform for row in plan.values()}}
        for row in plan.values():
            validate_access(profiles[cand], row.platform, row.access, row.model or default, row.thinking)
        if any(row.access == "litellm_api" and (row.model or default) not in catalogs[row.platform] for row in plan.values()):
            raise HTTPException(400, "Select a model available for the stage image")
        source = runner.PROJECTS / name / "project.json"
        raw = json.loads(source.read_bytes())
        candidate = next((c for c in raw["candidates"] if c["name"] == cand), None)
        if candidate is None:
            raise HTTPException(404, "Unknown project candidate")
        if starting_stage is not None:
            if starting_stage not in plan:
                raise HTTPException(400, "Select an available starting stage")
            candidate["starting_stage"] = starting_stage
        for field in ("model", "thinking", "platform", "access"):
            candidate["stage_" + field] = {str(n): getattr(row, field) for n, row in plan.items()
                                           if getattr(row, field) is not None}
        plot_setup.write_json(source, raw)
        return runner.public_project(runner.load_project(name))


ACTIONS = {
    "setStagePlan": set_stage_plan, "plotOptions": plot_options, "createPlot": create_plot,
    "cancel": loops.cancel, "settings": loops.settings,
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
                reply = {"result": action(**params)}
            except HTTPException as error:
                reply = {"status": error.status_code, "error": error.detail}
            except (TypeError, ValidationError):
                reply = {"status": 400, "error": "Invalid operation parameters"}
            except Exception as error:
                logging.error("Runner operation failed (%s)", type(error).__name__)
                reply = {"status": 500, "error": "Benchmark operation failed"}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


if __name__ == "__main__":
    with socketserver.ThreadingUnixStreamServer("", Request, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = socket.socket(fileno=3)
        server.serve_forever()
