# Project JSON schema

Projects are never created via API. Place `<name>.json` by hand into
the projects mount bind (`ORCHESTRATOR_PROJECTS`). The API only reads.

```json
{
  "name": "blender",
  "image": "localhost/blender-pi:latest",
  "roots": {
    "workspace": "/srv/benchmark/workspaces",
    "pi_env": "/srv/benchmark/pi-env",
    "git": "/srv/benchmark/litellm-free-benchmark-private"
  },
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
- `roots.workspace` (path, required): candidate workspaces live below
- `roots.pi_env` (path, required): Pi .env files, maintained by n8n,
  mounted read-only
- `roots.git` (path, required): checkout of the private candidate
  repo, commits go to `candidates/<candidate>`
- `volumes` (list, optional): extra mounts, source must be below a root
- `exec_command` (string, required): podman exec command template,
  set by hand in this file only, never via API.
  `%stage_txt%` = highest stage prompt from the candidate passfile
- `render_command` (string, optional): compose/render step after build
  runs, assembles all candidate objects into one map. Set by hand in
  this file only. Default `blender -b --python render.py`
- `candidates[].name` (string): candidate id, container `blender_<name>`
- `candidates[].plot` (string): plot id
- `candidates[].model` (string): LiteLLM route for this candidate
- `candidates[].workspace` (path): below `roots.workspace`
