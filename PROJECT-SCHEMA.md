# Project JSON schema

Projects are never created via API. Place `<name>.json` by hand into
the projects mount bind (`ORCHESTRATOR_PROJECTS`). The API only reads.

```json
{
  "name": "blender",
  "image": "localhost/blender-pi:latest",
  "volumes": [
    {"source": "/srv/benchmark/workspaces/shared", "target": "/shared", "mode": "ro"}
  ],
  "exec_command": "pi \"%stage_txt%\"",
  "candidates": [
    {
      "name": "plot_01",
      "plot": "plot_01",
      "model": "blender-mistral-large-4",
      "workspace": "/srv/benchmark/workspaces/workspace_plot1"
    }
  ]
}
```

Fields:

- `name` (string, required): project name, file is `<name>.json`
- `image` (string, required): container image for candidates
- Mount bind paths are NOT in the SOT. They supplement it from
  `local.json` beside `project.json`, placed by hand on the host:
  `roots.workspace`, `roots.pi_env` (read-only, n8n-maintained),
  `roots.git` (private candidate repo checkout)
- `volumes` (list, optional): extra mounts, source must be below a root
- `exec_command` (string, required): podman exec command template,
  set by hand in this file only, never via API.
  `%stage_txt%` = highest stage prompt from the candidate passfile
- `remove_container_after_run` (optional boolean, default false) belongs to the project JSON. When true, the runner removes the candidate container after Pi exits, including failed runs. Bind mounts and named volumes persist.
- `render_command` (string, optional): compose/render step after build
  runs, assembles all candidate objects into one map. Set by hand in
  this file only. Default `blender -b --python render.py`
- `candidates[].name` (string): candidate id, container `blender_<name>`
- `candidates[].plot` (string): plot id
- `candidates[].model` (string): LiteLLM route for this candidate
- `candidates[].workspace` (path): below `roots.workspace`

Set `"session_mode": "ephemeral"` in the private `project.json` with
`"remove_container_after_run": true` for fresh context on each launch.
The runner ignores stored session IDs and volumes for history. Pi and Vibe
write journals only inside the disposable container at `/tmp/benchmark-session`.
There is no session bind mount. Removing the container discards the journals,
including on cancellation. The dashboard reads a rolling list of sanitized tool
events. Workspace files, credentials and existing histories are separate.
The default `"persistent"` keeps the existing profile behavior.

In the project's `tasks.json`, set `agent.attach_images` to `[]` to send
only the local read-only PNG paths through `$REVIEW_IMAGES`. Agents can
open them with a tool during the run. The optional `pi_vision_tiers` map
still applies. Include `"pi"` or `"vibe"` in the list for automatic attachments.

In persistent mode, set a Pi candidate's `session_volume` to `<project_name>_<candidate_name>`
to continue its session named `default` across turns and stages. The runner
creates a Podman named volume backed by `data/pi-sessions/<volume>/` and
mounts it at `/home/builder/.pi`. The existing agent profile and model
catalog mounts remain in use. On first use, the newest workspace session
from the installed candidate profile is copied into the volume. An empty
history starts a fresh session. Restart the benchmark runner after updating
its code, once the current loop finishes.

For operator-controlled stages, set project `stages_dir` relative to the
host workspace root and set an initial numeric `stage` on each candidate.
The private stage directory supplies the prompt. The API lists available prompts under project `stages`.
A new candidate starts at stage 0 by default. Candidate `planned_stages` lists
stage 0, the selected stage and explicitly saved per-stage settings, excluding
removed stages. Adding a prompt never extends a candidate plan. Use **+ Add stage** to fill the first gap or append a stage.
The starting stage stays selected until you select another stage or remove it.
Select a stage by its title, then choose **Save stages**. API clients can use PUT `/api/projects/{name}/candidates/{cand}/stage-plan`
with `{"stages":{"1":{"platform":"pi","model":"solar"}}}` to add a stage.
Only consecutive planned stages with prompts and models can run as a sequence.
The stage plan is saved in the candidate entry in `project.json`. Legacy
projects may save the selected stage in `custom/<project>/local.json`. Future stage copies in
the mounted workspace are masked for that run. Lowering a stage changes
file access; reset the Pi session if earlier conversation context must be
cleared as well. Reset removes the candidate's saved session files and
disables reimport from the old profile.

Authenticated clients can read `GET /api/projects` and `GET /api/loop`,
set `PUT /api/projects/{name}/candidates/{cand}/stage` with an integer
`stage`, or reset a session with `POST /api/projects/{name}/candidates/{cand}/session/reset`.
Send `POST /api/loop/cancel` with the current `loop_id` and a `scope` of
`loop` or `candidate`. Candidate cancellation requires the current
`log_url`; it skips that run and continues the queue. Loop cancellation
stops dispatch and lets any in-progress artifact publication finish.
The same controls are available as tools through authenticated MCP at
`/mcp`.

For Pi candidates, `thinking` sets the default CLI thinking level and
`stage_thinking` overrides it for the selected numeric stage. For example,
`"thinking": "medium", "stage_thinking": {"0": "high"}` runs stage 0 at high
and every later stage at medium, including a resumed session.

## Rendering gallery

Opt in per project with `gallery.json` next to `project.json`. Views are
ordered suffixes with display labels. Use an absolute container path within
the workspace or a variable from the project environment.

```json
{
  "directory": "$EXPORT",
  "views": {"west": "West", "east": "East"},
  "companions": [".blend", "_audit.json"],
  "preview_directory": "renderings",
  "render_now": true
}
```

With `$EXPORT` set to `/workspace/exports`, the gallery looks under
`candidates/<candidate>/runs/<run>/files/exports/` for a complete set
like `house_west.png` and `house_east.png`. Both files and the optional
companions must share a stem and appear in that run's manifest. The newest
complete run wins. Within a run, the highest natural filename wins.
An optional `candidates/<candidate>/renderings/<run>/<view>.png` set
overrides only the matching run, keeping its original outputs intact.

The runner also publishes a complete local gallery immediately after a
successful renderer exit, even for standalone API runs without a Git commit.
A pre-run review is eligible only when its input matches the latest workspace
scene. Full exports take precedence over a preview of the same snapshot.
The last ground plan remains available until the first complete 3D set.

The authenticated web app and MCP share the same gallery. Use
`list_renderings` to discover available projects, candidates, views and
revisions. `get_rendering` takes `name`, `cand`, `view` and an optional
`revision`. It returns an MCP image. Pass the revision to avoid mixing
images from different builds. Fetch one view at a time.

`render_status` and `render_now` take `name` and `cand`. Manual previews
require `render_now` enabled, a project renderer supporting `--preview`
and a saved Blender file in the configured directory. The runner compares
the latest save time with the completed run or previous preview's source
time. Only a newer save starts an isolated preview. Use `render_status`
to follow it. The previous complete set stays visible until all views
pass validation. On-demand images live under the runner data directory
in `renderings/<project>/<candidate>/` and stay out of build commits.
The preview worker allows one concurrent job with one CPU and up to 5 GiB
of memory. It has no model credentials or network access.

### Stage 0 ground plans

Set `"floor_plan": true` in the project's `gallery.json` to draw a north-up
PNG from the candidate's working `spec.json` after a successful Stage 0 pass.
The regular gallery API and MCP tools expose the view as `plan`. Render now
checks the content hash. Other stages keep the configured Blender views.
The source is data only. No workspace scripts are executed by this renderer.

Use `plot.centre_m` and `plot.size_m` (two numbers each), plus
`ground_plan.volumes` with a name and a `polygon_global_m` array of east/north
coordinate pairs in meters per volume. The drawing shows footprint extents,
not interior measurements. Preview files stay in the local rendering cache.

### Creating candidates in an empty project

Start with `"candidates": []`. The operator can install reusable runner profiles
under `custom/<project>/templates/<profile>/` on the runner host. Each folder
contains a `profile.json` with the same `models`, `options` and optional
`pi_profiles`, `vibe_image` and `access.mistral_oauth` fields as a Podman
profile, plus a private `.env` (mode 0600) with `OPENAI_V1_URL`,
`OPENAI_V1_KEY` and `PI_PROVIDER_ALIAS`. Keep these files outside Git.
A template reserves no plots. New candidates get their own workspace and
listener credential. The WebUI creates a blank stage 0 and opens Stage
settings. The candidate cannot run until a model has been assigned.

To do the same via POST `/api/projects/{name}/plots` or MCP `create_plot`,
supply just the location, candidate ID and runner profile.

```json
{"name":"plot_07","map_id":"Mainau","plot":"plot_07","profile":"litellm-free"}
```

To explicitly configure a stage during creation, follow the steps below.

Read `GET /api/projects/{name}/plot-options` or MCP `plot_options`.
Choose a free plot under `maps[].plots`, a profile marked `template: true`,
and a model from its `access[platform][access].models`. Use the advertised
thinking levels and Blender MCP stage requirements. Send the selection to
`POST /api/projects/{name}/plots` or MCP `create_plot` (include `project` for MCP).

```json
{"name":"plot_07","map_id":"Mainau","plot":"plot_07","profile":"litellm-free","platform":"pi","access":"litellm_api","model":"performance","stage":0}
```

Projects without reusable templates can use an existing candidate profile.
They retain the default model and access behavior. A registered Pi profile
ID can also be used as `profile`. Stage-specific overrides take precedence.

For Pi API runs, the runner mounts the selected profile's `settings.json`
beside `models.json` read-only when present. This includes the default profile
and ephemeral runs. Changing the settings file applies to the next container
without retaining a previous session.

## Maps and plot ownership

The private repository is organized by project and by reusable map.

```text
maps/<map_id>/map.json
maps/<map_id>/terrain.blend
maps/<map_id>/plots/<plot>/spec.json
maps/<map_id>/plots/<plot>/passfile.json
projects/<project>/project.json
projects/<project>/stages/
```

Set `name` in map.json for the visible map label. The folder name is the stable
map ID. The plot directory is the read-only input at `/data`. Store the clean
scene at the map root when the project's tasks request a base scene.

In project.json, set `display_name` and an ordered `maps` array of allowed map
IDs. Set `"maps": ["*"]` to discover all prepared maps and their free plots
on each request, including future additions. Each candidate has its own `name`, `map_id` and `plot`. Use a unique
candidate name within a project. A plot belongs to at most one candidate
across projects on that map. Different maps may reuse a plot ID.

Read `GET /api/projects/{name}/plot-options` for available `maps[].plots`.
Send `map_id` and `plot` with the candidate creation or stage plan request.
The current plot remains selected in the editor. Moving a candidate requires
an idle, empty workspace and no archived deliveries. A duplicate claim returns
HTTP 409. Projects without a map catalog retain the previous area layout.

Give each new project a separate workspace root. Set the local `roots.git`
to the private checkout and use `pi-env/<project>/<candidate>.env` for new
profiles. Keep credentials and host mounts outside the private map catalog.

### Candidate availability

A candidate's optional `enabled` flag in `project.json` defaults to true.
The switch in Stage settings controls this flag independently of loop selection.
Use PUT `/api/projects/{name}/candidates/{cand}/enabled` with
`{"enabled":false}` or the MCP tool `set_candidate_enabled` to disable a
candidate. This releases its map and plot across all projects, removes future
turns, and keeps its workspace, stage plan, and saved renders. Finish or cancel
an active run first. Enabling requires the original plot to be free and does
not queue a run. A conflicting run or reservation returns HTTP 409.

### Preparing an earlier scene for the next agent

Set `before_agent.prepare_previous` to true with `render_previous` to give the
agent a prepared, read-only copy of the previous build. The project renderer
receives the standard `--preview` arguments. When the runner provides the
`/run/benchmark-preview/prepare-input/` directory, the renderer must write a
nonempty `prepared.blend` there before adding any review cameras or
lights. The runner updates the temporary bind mount before loading the scene
or starting the agent. Archived deliveries stay unchanged.

## Optional building checker

Place `checker.json` beside `project.json` or use the Checker dialog. Omission disables checking.
The project sets defaults. Project stages, candidates and candidate stages override individual
fields in that order. Stage numbers are decimal strings. Candidate criteria override project
criteria for the same number. An empty criterion uses the stage prompt alone.

```json
{
  "enabled": false,
  "profile": "litellm-free",
  "platform": "pi",
  "access": "litellm_api",
  "model": "vision-model-id",
  "include_stage_prompt": true,
  "instructions": "Check the main roofline in every view.",
  "decision": "strict",
  "thinking": null,
  "rounds": 2,
  "min_changed_blocks": 1,
  "max_rejects_in_row": 2,
  "timeout_seconds": 300,
  "criteria": {"4": "Preserve the footprint and improve material continuity."},
  "stages": {"4": {"min_changed_blocks": 3}},
  "candidates": {
    "plot_07": {
      "enabled": true,
      "stages": {"2": {"thinking": "medium", "rounds": 1}}
    }
  }
}
```

- `GET /api/projects/{name}/checker` returns `config`, `revision` and `choices`.
  PUT the new config with the revision under `expected`. A stale revision returns 409.
- `GET /api/runs/{run_id}/audit` includes the decision under `summary.checker`.
  The record includes the judge model, reason, next task, block counts and individual votes.
  A two-round decision requires two wins for the proposed state with reversed image order.
- `POST /api/projects/{name}/candidates/{cand}/checker/{run_id}/recheck` starts a new
  monitored job for the current pending delivery. It uses the original stage text, scenes
  and workspace snapshot with the current policy for that stage. It never calls the builder.
  Use the returned run ID for monitoring. An obsolete request returns 409.

Select a row from `choices` and use its `profile`, `platform`, `access`, one of its
`models` and an optional `thinking` level. Runner templates take priority over legacy
candidate profiles. Pi, Vibe and Hermes provide their installed API access. Each vote
uses a fresh LiteLLM request without agent sessions, tools or interactive OAuth.
The runner checks the model against the profile and GET `/model/info`. All deployments
must support image input. It uses POST `/v1/responses` for Responses profiles and
POST `/v1/chat/completions` otherwise. Each HTTP operation and the isolated Blender
process use the configured timeout in seconds.

Set `include_stage_prompt` to false to omit the builder's stage text. The fixed blind
comparison instructions, matched images, optional `instructions` and stage criteria
still apply. The default `strict` rule requires improvement without important
regressions. `stage_priority` allows minor tradeoffs outside the current objective.
Neither rule changes the hard checks or allows a tie to pass.

Checked jobs use a disposable systemd user unit and an ephemeral builder session.
They require the private stage mount, a writable parent of a regular candidate directory,
and enough room for a working copy and a temporary replacement. Workspace links and
special files are refused. Stage 0 uses the floor-plan renderer and cannot modify exports.
Building stages use the project's existing delivery and render tasks, the read-only
`/data/spec.json` survey and the locally installed Blender image. The fixed inspection
script uses the BUILDING collection and tagged `mcprep_block` meshes. Without BUILDING
it checks the scene. The plot's center and size constrain horizontal coordinates.
An explicit `bbox` with `min` and `max` arrays can also constrain height.
The first building needs a structural check only. Subsequent comparisons use four
matched views in a separate network-disabled Blender process with auto-execution off.

The runner locks each candidate and journals decisions under
`$ORCHESTRATOR_DATA/checker/<project>/<candidate>/`. The workspace stays at the
accepted version while the agent builds its copy. Recovery finishes an interrupted
promotion before another launch. A reserved pass within a stage and UTC month remains
consumed after a rejection. The next prompt receives the current task and at most
five rejection reasons. Changing stages clears this feedback. Only manual stage
selection is supported for checked runs.

Only `accepted` returns 0 and permits gallery and Git publication. A later Git
transport failure is reported separately as a publication error and stops the candidate.
Both `rejected` and `no_change` return 1, keep the new set in `rejected/<run_id>/`
and count toward the consecutive rejection limit. An `error` returns 1 and stops
that candidate immediately without incrementing the counter. Completed deliveries
with checker errors stay in `pending/<run_id>/` until rechecked. Incomplete builds
are quarantined and require a new launch.
