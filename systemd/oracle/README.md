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
LiteLLM Free profiles, set `catalog_mount` to the absolute host
`pi-env/litellm-free` directory followed by `:/opt/benchmark/litellm-free:ro`.
The whole directory is mounted so atomic replacements of models.json become
visible inside existing containers. Plot 1 uses its dedicated Mistral profile.

An authenticated POST to
`/api/projects/<project>/candidates/<candidate>/run?dry_run=true`
checks the stage and model before starting any work.
