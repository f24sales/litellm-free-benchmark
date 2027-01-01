"""Authenticated web frontend for the local benchmark runner."""
from hashlib import sha256
import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import APIKeyCookie, HTTPBearer
from fastapi_offline import FastAPIOffline
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .prompt_options import SCHEME_PROMPT
from .rpc import call
from .run_map import direct_jobs
from . import checker_config, api_docs, mode_handoff, gallery_api
from .plot_setup import NewPlot, StagePlan

ROOT = Path(__file__).resolve().parent.parent
BEARER = os.environ.get("ORCHESTRATOR_BEARER", "")
ACTIVITY = Path("/run/benchmark-live/activity.json")
@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    threading.Thread(target=mode_handoff.watch, args=(stop,), daemon=True).start()
    try:
        yield
    finally:
        stop.set()


app = FastAPIOffline(
    title="F24 SALES Benchmark", lifespan=lifespan, favicon_url="/favicon.svg",
    description=(
        "Use your signed-in Benchmark session or choose **Authorize** and enter the token "
        "without the Bearer prefix. Start with GET /api/projects. "
        "POST and PUT requests change the live benchmark."
    ),
    swagger_ui_parameters={"docExpansion": "none", "filter": True, "validatorUrl": None},
)


# Citadel refuses upstream redirects. Serve aliases with the original handlers.
for alias, canonical in (("/api/openapi.json", "/openapi.json"),
                         ("/api/docs", "/docs"), ("/swagger", "/docs")):
    handler = next(route.endpoint for route in app.routes if route.path == canonical)
    app.add_route(alias, handler, methods=["GET"], include_in_schema=False)


def authed(request: Request) -> bool:
    return bool(BEARER) and (
        request.headers.get("authorization") == f"Bearer {BEARER}"
        or request.cookies.get("orchestrator_bearer") == BEARER)


def auth(request: Request):
    if not authed(request):
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})


# Describe both credentials as alternatives. Keep the same check as the WebUI.
api = APIRouter(dependencies=[
    Depends(HTTPBearer(auto_error=False, scheme_name="Bearer")),
    Depends(APIKeyCookie(name="orchestrator_bearer", auto_error=False, scheme_name="Session")),
    Depends(auth),
], responses={
    401: {"description": "A valid bearer token or Benchmark session is required"},
    503: {"description": "Benchmark runner unavailable"},
})
api.include_router(gallery_api.router)


class CandidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    plot: str
    model: str
    workspace: str


class RuntimeIn(BaseModel):
    max_containers: int = Field(ge=1, le=100)
    preview: bool = False
    expected: dict | None = None
    additions: list[tuple[str, str]] = Field(default_factory=list, max_length=100)
    waiting: list[tuple[str, str]] | None = Field(default=None, max_length=100)
    loop_id: str | None = None



class CandidateEnabled(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(strict=True)


@api.put("/api/projects/{name}/candidates/{cand}/enabled", tags=["Projects"],
         responses={200: {"model": api_docs.Project}, 409: {"description": "Candidate running or plot occupied"}})
def set_candidate_enabled(name: str, cand: str, body: CandidateEnabled):
    """Release the plot and drop pending turns, or reclaim the original map and plot.

    Disabled candidates keep their ID, workspace and stage plan. Re-enabling does
    not queue a run. Another active candidate holding the plot prevents reactivation.
    """
    return call("setCandidateEnabled", name=name, cand=cand, enabled=body.enabled)


class StageIn(BaseModel):
    stage: int = Field(strict=True, ge=0)


class CancelIn(BaseModel):
    loop_id: str
    scope: Literal["loop", "candidate", "direct"]
    log_url: str | None = None


@api.post("/api/loop/cancel", tags=["Loops"])
def cancel(body: CancelIn):
    """Cancel a loop or candidate by ID. For a standalone job use scope and loop_id "direct" and its exact log_url."""
    return call("cancel", **body.model_dump())


@api.put("/api/projects/{name}/candidates/{cand}/stage", tags=["Projects"])
def set_stage(name: str, cand: str, body: StageIn):
    """Select a planned stage. Use stage-plan to add new stages."""
    return call("settings", name=name, cand=cand, stage=body.stage)


@api.post("/api/projects/{name}/candidates/{cand}/session/reset", tags=["Projects"])
def reset_session(name: str, cand: str):
    """Delete the saved session of an idle candidate."""
    return call("settings", name=name, cand=cand, reset=True)


@api.get("/health", tags=["Monitoring"], responses={200: {"model": api_docs.Health}})
def health():
    """Check runner health and find the log URL of each active candidate."""
    return call("health")


@api.get("/api/logs", tags=["Monitoring"], responses={200: {"model": api_docs.EventLog}})
def latest_log(lines: int = 100, history: bool = False):
    """Set history=true to include all retained runs, newest first, with individual log URLs."""
    result = call("log", lines=lines)
    if history:
        try:
            result["runs"] = json.loads(Path("/run/benchmark-live/runs.json").read_bytes())
        except (OSError, ValueError):
            raise HTTPException(503, "Run history unavailable") from None
    return result


@api.get("/api/runs/{run_id}/audit", tags=["Monitoring"], response_model=api_docs.RunAudit, response_model_exclude_unset=True)
def run_audit(run_id: str, offset: int | None = Query(None, ge=0), limit: int = Query(100, ge=1, le=200)):
    """Read the sanitized audit for a live or retained run. Find run_id in GET /api/logs?history=true.
    Omit offset for the latest page. Start at offset=0 and follow next_offset for chronological export.
    For checked runs summary.checker contains status (accepted, rejected, no_change or error),
    reason, next task, block counts, judge answers and pending status. Only accepted returns exit 0.
    A partial audit does not contain every tool event. Timestamps are UTC.
    """
    return call("run_audit", run_id=run_id, offset=offset, limit=limit)


@api.get("/api/logs/{cand}", tags=["Monitoring"], responses={200: {"model": api_docs.EventLog}})
def run_log(cand: str, lines: int = 100):
    """Read up to 200 events by candidate name or the log filename returned by health."""
    if cand.endswith((".log", ".event")):
        try:
            page = call("run_audit", run_id=Path(cand).stem if "/" not in cand else cand,
                        limit=max(1, min(200, lines)))
        except HTTPException as error:
            if error.status_code != 404:
                raise
        else:
            from .audit import describe
            return dict(candidate=page["run_id"].rsplit("-", 1)[0], log=cand,
                        lines=[describe(e) for e in page["events"]], run_id=page["run_id"])
    return call("log", cand=cand, lines=lines)


@api.get("/api/projects", tags=["Projects"], responses={200: {"model": list[api_docs.Project]}})
def projects():
    return call("projects")


@api.put("/api/projects/{name}/candidates/{cand}/stage-plan", tags=["Projects"])
def set_stage_plan(name: str, cand: str, body: StagePlan):
    """Set map_id and plot together to change an unused candidate's location.
    Each map and plot pair is exclusive across projects. Conflicts return HTTP 409.
    Add stages explicitly by number in stages. Project prompt files do not create rows.
    Replace submitted stage rows only. Use removed_stages for explicit deletions.

    Set blender_mcp=true with platform pi or hermes to use the scene in the
    candidate container. Choose a compatible access and model from plot-options.
    Omitted blender_mcp on a submitted row selects direct execution.
    """
    return call("setStagePlan", name=name, cand=cand, **body.model_dump(exclude_unset=True))


@api.get("/api/projects/{name}/checker", tags=["Projects"], responses={200: {"model": checker_config.Settings}})
def get_checker(name: str):
    """Read the policy, revision and available runner profiles with verified vision models.
    Use a matching profile, platform, access and model from choices. Disabled by default."""
    return call("checker", name=name)


@api.put("/api/projects/{name}/checker", tags=["Projects"], responses={200: {"model": checker_config.Settings}})
def put_checker(name: str, body: checker_config.Edit):
    """Replace the policy for future launches using the GET revision as expected. Conflicts return 409.
    The judge makes a fresh request with the selected access. A tie or split vote rejects the build.
    Precedence increases from project to stage to candidate to candidate stage. Use numeric stage keys.
    """
    return call("checker", name=name, expected=body.expected, config=body.config.public())


@api.post("/api/projects/{name}/candidates/{cand}/checker/{run_id}/recheck", tags=["Projects"],
          status_code=202, responses={202: {"model": api_docs.Recheck}})
def recheck(name: str, cand: str, run_id: str):
    """Re-check the pending delivery without running the builder. Use the returned run_id to read its audit.
    A superseded or non-pending ID returns 409. Only an accepted delivery can be published.
    """
    return call("recheck", name=name, cand=cand, run_id=run_id)


class PromptEdit(BaseModel):
    text: str = Field(min_length=1, max_length=16000)
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


@api.get("/api/projects/{name}/prompt", tags=["Projects"], responses={200: {"model": api_docs.ProjectPrompt}})
def get_project_prompt(name: str):
    """Read the prompt, variables and separate revisions for optimistic updates."""
    return call("projectPrompt", name=name)


@api.put("/api/projects/{name}/prompt", tags=["Projects"], responses={200: {"model": api_docs.ProjectPrompt}})
def edit_project_prompt(name: str, body: PromptEdit):
    """Supply the current prompt revision as expected to avoid overwriting concurrent edits."""
    return call("projectPrompt", name=name, **body.model_dump())


class ProjectVariables(BaseModel):
    variables: dict[str, str] = Field(max_length=100)
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


@api.put("/api/projects/{name}/prompt/variables", tags=["Projects"], responses={200: {"model": api_docs.ProjectPrompt}})
def edit_project_variables(name: str, body: ProjectVariables):
    """Supply env_revision as expected to update the project variables."""
    return call("projectPrompt", name=name, **body.model_dump())


@api.get("/api/projects/{name}/plot-options", tags=["Projects"], responses={200: {"model": api_docs.PlotOptions}})
def plot_options(name: str):
    """List project maps, free plots by map and installed agent profiles.
    Select maps[].id as map_id and one of its plots as plot. Occupied plots are omitted.
    """
    return call("plotOptions", name=name)


@api.post("/api/projects/{name}/plots", tags=["Projects"], status_code=201)
def create_plot(name: str, body: NewPlot):
    """Create one candidate without starting a run.

    For a mapped project select map_id and plot from plot-options. The candidate
    name is independent of the plot ID. An occupied plot returns HTTP 409.
    Use a profiles[].name from plot-options with template=true as profile, even
    when the project has no candidates. Omit model and execution settings to
    create an empty stage 0. Configure it later through PUT stage-plan.
    To set a model now, select platform and an access key from
    access[platform]. Use an exact model ID from that access. Hermes requires
    blender_mcp=true. A template configures only the selected stage.
    Projects without templates can still use their installed Pi profiles.
    An installed Pi profile ID can also be supplied directly as profile.
    """
    return call("createPlot", name=name, candidate=body.model_dump())


@api.post("/api/projects/{name}/candidates", tags=["Projects"])
def add_candidate(name: str, cand: CandidateIn):
    return call("candidate", name=name, candidate=cand.model_dump())


@api.put("/api/runtime", tags=["Loops"])
def runtime(body: RuntimeIn):
    return call("runtime", maximum=body.max_containers, preview=body.preview, expected=body.expected,
                additions=body.additions, loop_id=body.loop_id, waiting=body.waiting)


@api.post("/api/projects/{name}/candidates/{cand}/run", tags=["Runs"])
def run(name: str, cand: str, dry_run: bool = False):
    return call("run", name=name, cand=cand, dry_run=dry_run)


@api.post("/api/projects/{name}/candidates/{cand}/publish", tags=["Runs"])
def publish(name: str, cand: str):
    return call("publish", name=name, cand=cand)


class ModeIn(BaseModel):
    loop_id: str
    mode: Literal["loop", "once", "infinite"]
    runs: int = Field(ge=0, le=100, description="Use 0 with mode=loop and remaining=true to finish active runs only.")
    remaining: bool = False

    @model_validator(mode="after")
    def check_zero_turns(self):
        if self.runs == 0 and not (self.mode == "loop" and self.remaining):
            raise ValueError("Zero turns requires mode=loop and remaining=true")
        return self


@api.put("/api/loop/mode", tags=["Loops"])
def change_loop_mode(body: ModeIn):
    """Change how the loop continues after the current run."""
    state = call("loopStatus")
    if mode_handoff.supported(state):
        turns = body.runs if body.remaining else max(0, body.runs - 1)
        return mode_handoff.choose(body.loop_id, "once" if body.runs == 0 else body.mode, turns)
    return call("changeMode", **body.model_dump())


class StageRange(BaseModel):
    first: int = Field(strict=True, ge=0)
    last: int = Field(strict=True, ge=0)


class LoopIn(BaseModel):
    stage_range: StageRange | None = Field(None, description="Inclusive first and last stage for each candidate. Loop mode only. Overrides runs.")
    mode: Literal["loop", "once", "infinite"] = "loop"
    scheme: bool = False
    runs: int = 1
    commit: bool = True
    projects: list[str] = []
    candidates: dict[str, list[str]] | None = None


@api.get("/api/loop", tags=["Loops"], responses={200: {"model": api_docs.LoopState | api_docs.BenchmarkMap}})
def loop_status(map: bool = False):
    """Use ?map=true for live setup, all running candidates and their controlling loop."""
    health = call("health")
    state = mode_handoff.view(call("loopStatus"))
    active = state.get("active_runs", []) if state["status"] == "running" else []
    try:
        snapshot = json.loads(ACTIVITY.read_bytes())
    except (OSError, ValueError):
        snapshot = {}
    standalone = list(direct_jobs(health, active, snapshot.get("direct", {})))
    launches = {item["log_url"]: item for item in health["running"]}
    for job in active:
        launched = launches.get(job.get("log_url"), {})
        for key in ("started", "duration_s", "container", "thinking"):
            if key in launched:
                job[key] = launched[key]
    if snapshot.get("loop") == state.get("id"):
        for result in state.get("recent", []):
            parts = Path(result["path"]).parts
            if len(parts) >= 2:
                key = f"{parts[1]}/{result['candidate']}/{result['round']}"
                result["events"] = snapshot.get("history", {}).get(key, [])
    for job in [state, *active, *standalone]:
        url = job.get("log_url")
        if not url:
            continue
        waiting = snapshot.get("waiting", {}).get(url)
        if waiting and job.get("phase") == "Collecting output":
            job["collection_progress"] = f"Waiting for {waiting} to finish before saving to the private repository."
        if url in snapshot.get("views", {}):
            job["render_view"] = snapshot["views"][url]
        job["live_events"] = snapshot.get("logs", {}).get(url, [])
        job["run_id"] = Path(url).stem
        job["audit_url"] = f"/api/runs/{job['run_id']}/audit"
    if not map:
        return dict(state, direct_runs=standalone)
    runs = [dict(job, status="running", direct=False) for job in active] + standalone
    return {"status": "running" if runs or state["status"] == "running" else "idle",
            "setup": {"projects": call("projects"), "runtime": health["runtime"]},
            "runs": runs, "loop": state}


@api.post("/api/loop", tags=["Loops"], status_code=202)
def loop(body: LoopIn):
    """Run each selected candidate once, for several rounds, or until stopped."""
    if body.runs < 1 or body.runs > 100:
        raise HTTPException(400, "runs must be 1..100")
    if mode_handoff.pending():
        try:
            mode_handoff.reconcile()
        except HTTPException as error:
            raise HTTPException(409, "The selected continuation is being applied") from error
    options = body.model_dump(exclude_none=True)
    if body.mode == "loop":
        options.pop("mode")
    if not body.scheme:
        options.pop("scheme")
    return call("loop", **options)


@api.post("/api/projects/{name}/render", tags=["Runs"])
def render(name: str):
    return call("render", name=name)


@app.post("/login", include_in_schema=False)
async def login(request: Request):
    body = await request.json()
    if not BEARER or body.get("bearer") != BEARER:
        raise HTTPException(401, "unauthorized")
    resp = JSONResponse({"status": "ok"})
    max_age = 90 * 24 * 3600 if body.get("remember_90d") else None
    resp.set_cookie("orchestrator_bearer", BEARER, httponly=True,
                    samesite="strict", secure=True, max_age=max_age)
    return resp


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index(request: Request):
    if not authed(request):
        return HTMLResponse((ROOT / "static" / "login.html").read_text(),
                            status_code=401)
    assets = ROOT / "static"
    html = (assets / "index.html").read_text().replace("{{scheme_prompt}}", SCHEME_PROMPT)
    for filename in ("benchmark.js", "benchmark.css", "gallery.js", "gallery.css"):
        version = sha256((assets / filename).read_bytes()).hexdigest()[:16]
        html = html.replace(f'"/static/{filename}"', f'"/static/{filename}?v={version}"')
    return HTMLResponse(html, headers={"Cache-Control": "private, no-store"})


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    return FileResponse(ROOT / "static" / "favicon.svg", media_type="image/svg+xml")


@api.post("/mcp", tags=["MCP"])
def benchmark_mcp(message: dict, request: Request):
    """Send a JSON-RPC request. Use tools/list to discover benchmark tools."""
    from urllib.parse import urlsplit
    from .control_mcp import dispatch
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Invalid origin")
    return dispatch(message)


app.include_router(api)
