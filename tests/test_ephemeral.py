"""Per-run session isolation, tool-based image review and live monitoring."""
from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import candidate_runner, live_activity, runner
from app.candidate_job import mount_run_session
from app.candidate_render import configure_review


@pytest.mark.parametrize("agent,access", [
    ("pi", "litellm_api"), ("vibe", "litellm_api"), ("vibe", "mistral_oauth"),
])
def test_fresh_context_with_live_journal_and_review_paths(tmp_path, monkeypatch, agent, access):
    monkeypatch.setattr(live_activity, "ROOT", tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    workspace = tmp_path / "workspace_plot"
    settings = tmp_path / "custom/demo"
    stages = tmp_path / "stages"
    runtime = tmp_path / "benchmark-pi-container"
    for folder in (workspace, settings, stages, runtime, tmp_path / "pi-env"):
        folder.mkdir(parents=True)
    (stages / "stage1.txt").write_text("Build")
    (settings / "review.txt").write_text("Inspect:\n$REVIEW_IMAGES")
    env = tmp_path / "pi-env/plot.env"
    env.write_text("PI_PROVIDER_ALIAS=gateway")
    env.chmod(0o600)
    models = tmp_path / "models.json"
    models.write_text('{"providers":{"gateway":{"models":[{"id":"test"}]}}}')
    oauth = dict(models={"test": "test"}, thinking=["medium"], volume="credentials",
                 sessions="/saved/sessions", config="/profile/config.toml")
    profile = dict(models=str(models), workspace=str(workspace), name="container", options=[],
                   vibe_image="vibe", vibe_session=str(uuid4()), access={"mistral_oauth": oauth})
    (settings / "podman.json").write_text(json.dumps({"plot": profile}))
    candidate = dict(name="plot", stage=1, session_volume="demo_plot", model="test",
                     thinking="medium", stage_platform={"1": agent}, stage_access={"1": access})
    project = dict(name="demo", roots={"workspace": str(tmp_path)}, stages_dir="stages",
                   exec_command='pi "%stage_txt%"', image="local", session_mode="ephemeral",
                   remove_container_after_run=True)
    plan = candidate_runner.prepare(tmp_path, project, candidate)
    args, argv = plan[3:5]
    assert not any(v.startswith(("demo_plot:", "/saved/sessions:")) for v in args)
    assert "--continue" not in argv and "--resume" not in argv
    assert profile["vibe_session"] not in argv
    mount_run_session(plan, runtime)
    journal = runtime / "session"
    assert not list(journal.iterdir())
    with pytest.raises(FileExistsError):
        mount_run_session(plan, runtime)
    config = dict(review_prompt="review.txt", attach_images=[],
                  pi_vision_tiers={"gateway": {"test": ["medium"]}})
    views = ("lake", "entrance", "garden", "top")
    configure_review(settings, args, argv, runtime, config, views, "stage1.txt")
    assert "@/review/" not in " ".join(argv)
    assert all(f"/review/{view}.png" in " ".join(argv) for view in views)
    state = dict(project="demo", candidate="plot", stage="stage1.txt", access=access)
    start = datetime.now(timezone.utc)
    if agent == "pi":
        target = argv[argv.index("--session-dir") + 1]
        assert f"{journal}:{target}:rw" in args
        assert (runtime / "models.json").is_file()
        path = journal / "current.jsonl"
        path.write_text(json.dumps(dict(timestamp=start.isoformat(), message={"role": "user"})) + "\n")
        assert live_activity.session_for(state, start, live_activity.Activity()) == path
    else:
        assert argv[-1] == "--review"
        assert f"{journal}:/home/builder/.vibe/logs/session:rw" in args
        assert candidate_runner.prepare(tmp_path, project, candidate)[4][2] != argv[2]
        path = journal / "unified" / argv[2] / "journal"
        path.mkdir(parents=True)
        assert live_activity.vibe_journal(state, start) == path


def test_project_owns_session_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", tmp_path / "projects")
    project = runner.PROJECTS / "demo"
    project.mkdir(parents=True)
    (project / "local.json").write_text('{"session_mode":"persistent"}')
    (project / "project.json").write_text(
        '{"name":"demo","session_mode":"ephemeral","remove_container_after_run":true}')
    assert runner.public_project(runner.load_project("demo"))["session_mode"] == "ephemeral"
    assert runner.session_mode({}) == "persistent"
    with pytest.raises(HTTPException):
        runner.session_mode({"session_mode": "ephemeral"})
    with pytest.raises(HTTPException):
        runner.session_mode({"session_mode": "typo"})
