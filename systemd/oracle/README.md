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

Create the private audit directory before enabling the observer or updating its unit.

```sh
install -d -m 0700 /home/ubuntu/data/benchmark-audits
```

The runner, disposable job and `litellm-free-benchmark-live.service` append sanitized events to the same per-launch JSONL file. The observer publishes a recent window under `/run/benchmark-live/` for the dashboard. The web service has no filesystem access to the journals. It requests pages through the authenticated application's local broker. Restart the runner only at an idle boundary.

For Citadel publication, merge the port 6019 route from the adjacent
`CLOUDFLARE-API_discovery.json` into the host discovery file, replacing the
existing rule for that port and base path. Run the full Citadel scan.
With the benchmark bearer, `GET /health` returns the active candidate's
`log_url`. Use GET on that exact path for its run events, `GET /api/logs`
for the latest log, or `GET /api/loop` for current loop activity.

For external OpenAPI clients use GET /openapi.json or /api/openapi.json with
the benchmark bearer. Citadel requires the header on each request, including
the assets under /static-offline-docs/. Use /docs over Tailscale for an
interactive browser session. /api/docs and /swagger serve the same page
directly because the API gateway refuses upstream redirects.

Put optional access definitions in `access.json` beside each profile's
`models.json`. Keys under `pi` and `vibe` are the IDs used in
`stage_access`. Each entry has a display `label`. The built-in
`litellm_api` uses the candidate environment. For an additional API key
on the same gateway, map its access ID to a private environment file in
the installed candidate's `podman.json` under `key_files`; that file
supplies the complete candidate environment. Native Pi entries specify
a `provider` and a list of model IDs in `models` and appear when the
profile's `auth.json` contains that provider's credential. Mistral Vibe
subscription access uses the installed `mistral_oauth` connection.
The access list returned to the browser contains labels and model choices.

For a generic subscription choice, set `agent.vibe_subscription_default`
in the private project's `tasks.json` to the logical model label. New
ephemeral OAuth sessions using that label load the signed-in account's
catalog and retain the stage's thinking effort. Other model pins,
resumed sessions and API connections keep their existing settings.

To reconcile existing closed audits after fetching the private repository,
run `python3 -m app.reconcile_audits ../litellm-free-benchmark-private`
from this checkout as the runner user. This appends verified commit IDs
and known diagnoses only. Historical timelines remain marked partial.

For another isolated Pi access option, add `"pi_profiles": {"access_id":
"/absolute/profile/path"}` to an operator-managed candidate in
`custom/<project>/podman.json`. The directory holds a private `.env`,
single-provider `models.json`, `settings.json` with that provider and a
valid default model, and `access.json` with a `pi.litellm_api` label
and optional thinking levels. Use the access ID in `stage_access`.
Only the selected environment is injected. Only the two Pi configuration
files are mounted read-only. Vibe keeps its existing access options.

### Project-owned user OneShots

Use this block alongside `"remove_container_after_run": true` in the private
`projects/<project>/project.json` to run a disposable candidate independently
of the broker. Omit the block to keep the previous execution behavior.

```json
{
  "execution": {
    "type": "systemd-oneshot",
    "user": true,
    "collect": true,
    "resume_monitoring": true
  }
}
```

The runner validates this exact preset. Host overrides cannot replace it.
The project does not supply a unit command. The user manager must be running
and linger must be enabled for the deployment account. Each launch creates
`benchmark-<project>-<candidate>-<UTC timestamp>.service` via
`systemd-run --user --collect --service-type=oneshot`. The user unit owns
the agent, configured renders, container cleanup, snapshot, private Git
commit and push. This also applies to direct candidate launches. Failed
agents skip publication. A shared file lock serializes private Git writes.
The configured session mode is independent of the unit lifetime.

Use `systemctl --user list-units 'benchmark-*.service'` to see active jobs.
A running OneShot can show as activating. Read the unit name and launch ID
from the health response. The private control records are in
`data/oneshots/<run_id>.json`. A separate mode-0600 plan is consumed at
worker startup. No prompt or key is passed in the unit command line.
Audit events and commit receipts remain available after unit collection.

When the broker restarts, it restores direct runs and matches loop slots to
worker records before serving requests. Loops made entirely of OneShot
projects can resume scheduling, including when a job finished during downtime.
Jobs from the previous runner version must finish before the first upgrade.
Stopping a unit or rebooting the host interrupts the corresponding job.
A missing worker without a final receipt is reported as failed.

### Host access for visual comparisons

The runner uses the same profile credentials as the selected agent. If the Podman
hostname or public gateway is unavailable from the host, place an exact base URL
mapping in the runner's private `$ORCHESTRATOR_DATA/profile-origins.json` (default
`data/profile-origins.json`). Use the HTTPS endpoint of the **same** LiteLLM proxy.
The mapping is host-owned and contains no credentials. For example:

```json
{"http://litellm-free-litellm:4000/v1": "https://litellm.example.org:6002/v1"}
```

Only loopback allows plain HTTP. Redirects are disabled. The project and web process
cannot specify the origin or retrieve the bearer.
