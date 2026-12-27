"""Join runner-owned launches to the loop by log URL, never by display name."""
from pathlib import Path
import re

from .run_history import read_event


def launch_settings(name, candidate, stage):
    key = str(stage)
    return dict(project=name, stage=f"stage{key}.txt",
                blender_mcp=candidate.get("stage_blender_mcp", {}).get(key, False),
                platform=candidate.get("stage_platform", {}).get(key, "pi"),
                access=candidate.get("stage_access", {}).get(key, candidate.get("default_access", "litellm_api")),
                model=candidate.get("stage_model", {}).get(key, candidate["model"]),
                thinking=candidate.get("stage_thinking", {}).get(key, candidate.get("thinking")))


def recover_settings(job, data, projects):
    """Adopt a job launched before the runner included a settings snapshot."""
    path = data / "logs" / Path(job["log_url"]).name
    event = read_event(path.with_suffix(".event"), {})
    if not event or event["candidate"] != job["candidate"]:
        return {}
    matches = [(p["name"], c) for p in projects for c in p["candidates"]
               if c["name"] == job["candidate"]]
    if len(matches) != 1:
        return {"stage": event["stage"]}
    return launch_settings(*matches[0], event["stage"][5:-4])


def direct_jobs(health, active, known):
    owned = {job.get("log_url") for job in active}
    for item in health["running"]:
        url = item["log_url"]
        if url in owned or not re.fullmatch(r"[a-zA-Z0-9_-]+", item["candidate"]):
            continue
        job = {**known.get(url, {}), **item}
        job.update(direct=True, status="running", step_started=job["started"])
        job["phase"] = {"pi": "Running Pi", "vibe": "Running Vibe", "hermes": "Running Hermes"}.get(job.get("platform"), "Running")
        yield job
