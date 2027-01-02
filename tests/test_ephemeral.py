"""Per-run session isolation, tool-based image review and live monitoring."""
from datetime import datetime, timezone
import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import candidate_runner, live_activity, runner
from app import candidate_job, journal_stream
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
    pi_settings = tmp_path / "settings.json"
    pi_settings.write_text('{"httpIdleTimeoutMs":1200000,"retry":{"baseDelayMs":120000}}')
    mount = f"{pi_settings}:/home/builder/.pi/agent/settings.json:ro"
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
    assert args.count(mount) == int(agent == "pi")
    assert not any(v.startswith(("demo_plot:", "/saved/sessions:")) for v in args)
    assert "--continue" not in argv and "--resume" not in argv
    assert profile["vibe_session"] not in argv
    assert not any(":/tmp/benchmark-session" in v or ":/home/builder/.vibe/logs/session" in v for v in args)
    assert not (runtime / "session").exists()
    assert not any(v.startswith("demo_plot_vibe:") for v in args)
    persistent = candidate_runner.prepare(tmp_path, {**project, "session_mode": "persistent"}, candidate)
    assert persistent[3].count(mount) == int(agent == "pi")
    assert "demo_plot:/home/builder/.pi:nocopy" in persistent[3]
    assert not any("benchmark-session" in value for value in persistent[3] + persistent[4])
    if agent == "pi":
        assert "--continue" in persistent[4]
        replacement = tmp_path / "updated.json"
        replacement.write_text(pi_settings.read_text())
        replacement.replace(pi_settings)
        renewed = candidate_runner.prepare(tmp_path, {**project, "session_mode": "persistent"}, candidate)
        assert renewed[2] != persistent[2]
        profile["options"] = ["-v", mount]
        (settings / "podman.json").write_text(json.dumps({"plot": profile}))
        assert candidate_runner.prepare(tmp_path, project, candidate)[3].count(mount) == 1
    else:
        assert profile["vibe_session"] in persistent[4]
        if access == "mistral_oauth":
            assert "/saved/sessions:/home/builder/.vibe/logs/session:rw" in persistent[3]
            assert "credentials:/home/builder/.vibe:nocopy" in args
            monkeypatch.setenv("ORCHESTRATOR_PROJECTS", str(settings.parent))
            (settings / "tasks.json").write_text(json.dumps({"agent": {"vibe_subscription_default": "test"}}))
            fresh = candidate_runner.prepare(tmp_path, project, candidate)
            assert fresh[4][3:5] == ["", "medium"]
            assert any("vibe_subscription.toml:/home/builder/.vibe/config.toml:ro" in arg for arg in fresh[3])
            assert "--env-file" not in fresh[3]
            resumed = candidate_runner.prepare(tmp_path, {**project, "session_mode": "persistent"}, candidate)
            assert resumed[4][3] == "test"
            assert "/profile/config.toml:/home/builder/.vibe/config.toml:ro" in resumed[3]
        else:
            assert "demo_plot_vibe:/home/builder/.vibe:nocopy" in persistent[3]
    config = dict(review_prompt="review.txt", attach_images=[],
                  pi_vision_tiers={"gateway": {"test": ["medium"]}})
    views = ("lake", "entrance", "garden", "top")
    configure_review(settings, args, argv, runtime, config, views, "stage1.txt")
    assert "@/review/" not in " ".join(argv)
    assert all(f"/review/{view}.png" in " ".join(argv) for view in views)
    state = dict(project="demo", candidate="plot", stage="stage1.txt", access=access)
    start = datetime.fromtimestamp(10, timezone.utc)
    assert live_activity.live_feed(state, start) is None
    journal = tmp_path / "inside-container"
    session = ""
    if agent == "pi":
        assert argv[argv.index("--session-dir") + 1] == "/tmp/benchmark-session"
        assert (runtime / "models.json").is_file()
        path = journal / "current.jsonl"
        record = dict(timestamp=start.isoformat(), message=dict(role="assistant", content=[
            dict(type="thinking", thinking="private"),
            dict(type="toolCall", id="a", name="read", arguments=dict(path="file.py"))]))
    else:
        assert argv[-1] == "--review"
        assert "VIBE_SESSION_LOGGING__SAVE_DIR=/tmp/benchmark-session" in args
        assert candidate_runner.prepare(tmp_path, project, candidate)[4][2] != argv[2]
        session = argv[2]
        path = journal / "unified" / session / "journal" / "0001.jsonl"
        entry = dict(id="a", updatedAt=10001, state=dict(status="running"),
                     detail=dict(kind="tool", toolName="file_system.read_file",
                                 input=dict(path="file.py", contents="private")))
        record = dict(type="projection_delta", payload=dict(delta=[dict(entry=entry)]))
    path.parent.mkdir(parents=True)
    offsets = {}
    path.write_text(json.dumps(record))
    assert not list(journal_stream.read_events(journal, session, offsets))
    with path.open("a") as stream:
        stream.write("\n")
    events = list(journal_stream.read_events(journal, session, offsets))
    assert len(events) == 1 and "private" not in json.dumps(events)
    assert not list(journal_stream.read_events(journal, session, offsets))
    with patch("subprocess.Popen") as popen:
        popen.return_value.__enter__.return_value.stdout = [json.dumps(events[0])]
        candidate_job.relay_activity("podman", "container", argv, runtime / "activity.json")
    feed = live_activity.live_feed(state, start)
    assert [(e["action"], e["status"]) for e in feed] == [("read file.py", "requested")]
    assert not (runtime / "session").exists()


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


@pytest.mark.parametrize("alias", ["", "pinned"])
def test_subscription_command_preserves_effort_and_uses_no_api_key(tmp_path, monkeypatch, alias):
    from app import vibe_stage

    session = str(uuid4())
    monkeypatch.setenv("BENCHMARK_VIBE_OAUTH", "1")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("MISTRAL_API_KEY", "unused")
    monkeypatch.setattr(vibe_stage.sys, "argv", ["stage", session, alias, "high", "build", "--review"])
    with patch.object(vibe_stage.os, "execvp") as execute:
        vibe_stage.main()
        _, argv = execute.call_args.args
        assert ("--model" in argv) == bool(alias)
        if alias:
            assert argv[argv.index("--model") + 1] == alias
        assert argv[argv.index("--thinking") + 1] == "high"
        assert "--resume" not in argv and "/review" in argv
        assert "MISTRAL_API_KEY" not in vibe_stage.os.environ


def test_separate_pi_access_is_scoped_to_the_selected_stage(tmp_path):
    project = dict(name="example", roots={"workspace": str(tmp_path)}, stages_dir="stages",
                   exec_command='pi "%stage_txt%"', image="local", session_mode="ephemeral",
                   remove_container_after_run=True)
    workspace = tmp_path / "workspace_plot"
    profile = tmp_path / "isolated"
    base = tmp_path / "base"
    custom = tmp_path / "custom/example"
    for folder in (workspace, profile, base, custom, tmp_path / "stages", tmp_path / "pi-env"):
        folder.mkdir(parents=True)
    (tmp_path / "stages/stage1.txt").write_text("Build")
    env = tmp_path / "pi-env/plot.env"
    env.write_text("PI_PROVIDER_ALIAS=base")
    env.chmod(0o600)
    (base / "models.json").write_text('{"providers":{"base":{"models":[{"id":"solar"}]}}}')
    (base / "settings.json").write_text('{"defaultProvider":"base"}')
    (profile / "settings.json").write_text('{"defaultProvider":"isolated","defaultModel":"model-a"}')
    (profile / "models.json").write_text('{"providers":{"isolated":{"models":[{"id":"model-a"}]}}}')
    (profile / "access.json").write_text('{"pi":{"litellm_api":{"label":"Isolated","thinking":["high"]}}}')
    secret = profile / ".env"
    secret.write_text("PI_PROVIDER_ALIAS=isolated\nOPENAI_V1_KEY=private-token\n")
    secret.chmod(0o600)
    original = dict(models=str(base / "models.json"), workspace=str(workspace), name="container",
                    options=["--network", "shared", "-v", f"{base}:/home/builder/.pi/agent:rw",
                             "-v", "old:/root/.pi/agent:rw", "-v", "custom:/custom:ro"],
                    pi_profiles={"isolated_access": str(profile)})
    (custom / "podman.json").write_text(json.dumps({"plot": original}))
    candidate = dict(name="plot", stage=1, model="solar", stage_model={"1": "model-a"},
                     stage_thinking={"1": "high"}, stage_access={"1": "isolated_access"})
    choices = candidate_runner.profile_access(original, "base", "pi")
    assert choices["isolated_access"]["models"] == ["model-a"]
    assert "private-token" not in json.dumps(choices) and str(tmp_path) not in json.dumps(choices)
    assert "isolated_access" not in candidate_runner.profile_access(original, "base", "vibe")
    args, argv = candidate_runner.prepare(tmp_path, project, candidate)[3:5]
    assert args[args.index("--env-file") + 1] == str(secret)
    assert argv[1:5] == ["--provider", "isolated", "--model", "model-a"]
    assert "custom:/custom:ro" in args and "shared" in args
    assert not any(str(base) in arg or "old:" in arg or "private-token" in arg for arg in args)
    for name in ("models.json", "settings.json"):
        assert f"{profile}/{name}:/home/builder/.pi/agent/{name}:ro" in args
    with pytest.raises(HTTPException):
        candidate_runner.prepare(tmp_path, project, {**candidate, "stage_model": {}})
    secret.chmod(0o644)
    assert "isolated_access" not in candidate_runner.profile_access(original, "base", "pi")
    assert "litellm_api" in candidate_runner.profile_access(original, "base", "pi")
