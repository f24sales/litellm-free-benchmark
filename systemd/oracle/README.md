# Oracle benchmark services

The web process authenticates requests and sends typed operations over
`/run/litellm-free-benchmark-runner.sock`. It runs as `benchmark-web`.
The socket-activated runner runs as `ubuntu`, owns rootless Podman access,
and reads the installed project, profile, and candidate environment.
Only the runner resolves commands from the project JSON and local overrides.
The API accepts a project and candidate ID for a run. Its log endpoint
returns start and completion events. Raw agent output stays in `data/logs/`.

The public unit uses `60-isolate-web.conf` and expects a read-only copy of
the installed venv's site-packages in `/usr/local/lib/benchmark-web-dependencies`.
Refresh that copy when updating dependencies. Only the application and static
directory are mounted into the web process. Keep model credentials in the
individual mode-0600 `pi-env/<candidate>.env` files.

Each hand-installed `custom/<project>/podman.json` maps a candidate ID to
its container name, workspace, Pi model file and Podman options (including
its dedicated volumes). The workspace is mounted at `/workspace`. For
LiteLLM Free runs, the shared catalog lives in
`~/data/pi-profiles/litellm-free/models.json`. Set `catalog_mount` to its
absolute path followed by `:/home/builder/.pi/agent/models.json:ro`. The
runner refreshes the bind on the next run after n8n replaces the catalog.
Plot 1 uses the separate `~/data/pi-profiles/mistral/` profile.

An authenticated POST to
`/api/projects/<project>/candidates/<candidate>/run?dry_run=true`
checks the stage and model before starting any work.

Enable `litellm-free-benchmark-live.service` alongside the web service for
live Pi tool activity. The observer follows the workspace session matching
the candidate's start time and stage prompt. It keeps the latest twelve
tool events in a replaceable snapshot under `/run/benchmark-live/`.
The web process reads that snapshot and matches its loop and log IDs.
Prompt text, reasoning, tool output, and arbitrary shell arguments stay out
of the snapshot. The observer can start while a benchmark is running.

For Citadel publication, merge the port 6019 route from the adjacent
`CLOUDFLARE-API_discovery.json` into the host discovery file, replacing the
existing rule for that port and base path. Run the full Citadel scan.
With the benchmark bearer, `GET /health` returns the active candidate's
`log_url`. Use GET on that exact path for its run events, `GET /api/logs`
for the latest log, or `GET /api/loop` for current loop activity.
