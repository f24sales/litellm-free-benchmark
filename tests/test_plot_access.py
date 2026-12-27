"""Creation must use the same Pi model catalog as the stage runner."""
import json

import pytest
from fastapi import HTTPException

from app import candidate_runner, plot_setup, run_map


@pytest.fixture
def project(tmp_path):
    base = tmp_path / "base"
    custom = tmp_path / "custom/example"
    for folder in (base, custom, tmp_path / "pi-env", tmp_path / "stages"):
        folder.mkdir(parents=True)
    (base / "models.json").write_text('{"providers":{"base":{"models":[{"id":"solar"}]}}}')
    (tmp_path / "pi-env/plot_02.env").write_text(
        "PI_PROVIDER_ALIAS=base\nOPENAI_V1_URL=https://example.test\nOPENAI_V1_KEY=test\n")
    for stage in (0, 1):
        (tmp_path / f"stages/stage{stage}.txt").write_text("Build")
    profile = dict(models=str(base / "models.json"), options=[], pi_profiles={})
    for key, model in (("chatgpt", "gpt-test"), ("grok", "grok-test")):
        folder = tmp_path / key
        folder.mkdir()
        (folder / "settings.json").write_text(json.dumps(dict(defaultProvider=key, defaultModel=model)))
        (folder / "models.json").write_text(json.dumps({"providers": {key: {"models": [{"id": model}]}}}))
        (folder / "access.json").write_text('{"pi":{"litellm_api":{"label":"Example"}}}')
        (folder / ".env").write_text("OPENAI_V1_KEY=test")
        (folder / ".env").chmod(0o600)
        profile["pi_profiles"][key + "_litellm"] = str(folder)
    (custom / "podman.json").write_text(json.dumps({"plot_02": profile}))
    data = dict(name="example", roots={"workspace": str(tmp_path)}, stages_dir="stages",
                candidates=[dict(name="plot_02", model="solar")], exec_command='pi "%stage_txt%"',
                image="local", session_mode="ephemeral", remove_container_after_run=True)
    (tmp_path / "project.json").write_text(json.dumps(data))
    return data


@pytest.mark.parametrize("profile,access,model,expected", [
    ("plot_02", "grok_litellm", "grok-test", "grok"),
    ("plot_02", None, "gpt-test", "chatgpt"),
    ("chatgpt_litellm", None, "gpt-test", "chatgpt"),
    ("grok", None, "grok-test", "grok"),
    ("plot_02", None, "solar", "base"),
])
def test_create_and_prepare(tmp_path, project, profile, access, model, expected):
    source = tmp_path / "project.json"
    item = plot_setup.NewPlot(name="plot_05", profile=profile, access=access, model=model, stage=0)
    plot_setup.create(tmp_path, source, project, item)
    entry = json.loads(source.read_text())["candidates"][-1]
    assert "KEY" not in str(entry)
    for stage in (0, 1):
        entry["stage"] = stage
        args, argv = candidate_runner.prepare(tmp_path, project, entry)[3:5]
        assert argv[1:5] == ["--provider", expected, "--model", model]
        if expected != "base":
            assert args[args.index("--env-file") + 1] == str(tmp_path / expected / ".env")
            assert run_map.launch_settings("example", entry, stage)["access"] == expected + "_litellm"


def test_invalid_access_does_not_create_workspace(tmp_path, project):
    item = plot_setup.NewPlot(name="plot_06", profile="plot_02", access="grok_litellm", model="gpt-test", stage=0)
    with pytest.raises(HTTPException) as error:
        plot_setup.create(tmp_path, tmp_path / "project.json", project, item)
    assert error.value.status_code == 400
    assert not (tmp_path / "workspace_plot_06").exists()


def test_stage_clients_api_and_launch_plan(tmp_path, project, monkeypatch):
    from fastapi.testclient import TestClient
    from app import blender_clients, broker, control_mcp, main, runner

    instructions = tmp_path / "data/projects/example"
    instructions.mkdir(parents=True)
    (tmp_path / "data/areas/example/plot_05").mkdir(parents=True)
    source = instructions / "project.json"
    source.write_text(json.dumps(project))
    (instructions / "tasks.json").write_text(json.dumps({
        "from_stage": 1, "before_agent": {"load_scene": True, "render_previous": True},
        "agent": {"blender_mcp_clients": ["pi", "hermes"]},
    }))
    plot_setup.create(tmp_path, source, project,
                      plot_setup.NewPlot(name="plot_05", profile="plot_02", model="solar", stage=1))
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", instructions.parent)
    monkeypatch.setenv("ORCHESTRATOR_PROJECTS", str(instructions.parent))
    monkeypatch.setattr(main, "call", lambda action, **args: broker.ACTIONS[action](**args))
    monkeypatch.setattr(main, "BEARER", "fixture")
    client = TestClient(main.app)
    client.cookies.set("orchestrator_bearer", "fixture")
    options = client.get("/api/projects/example/plot-options").json()
    assert options == control_mcp.invoke("plot_options", {"name": "example"})
    profile = next(p for p in options["profiles"] if p["name"] == "plot_05")
    assert profile["blender_mcp"]["hermes"] == {"required": True, "from_stage": 1}
    assert profile["access"]["hermes"]["grok_litellm"]["models"] == ["grok-test"]

    url = "/api/projects/example/candidates/plot_05/stage-plan"

    def change(platform, enabled=True, stage=1):
        choice = {"platform": platform, "blender_mcp": enabled, "model": "solar", "thinking": "low"}
        return client.put(url, json={"stages": {str(stage): choice}})

    for agent in ("pi", "hermes"):
        assert change(agent).status_code == 200
        configured = client.get("/api/projects").json()[0]["candidates"][-1]
        assert configured["stage_blender_mcp"] == {"1": True}
        assert configured["stage_platform"] == {"1": agent}
        saved = runner.load_project("example")
        candidate = saved["candidates"][-1]
        plan = candidate_runner.prepare(tmp_path, saved, candidate)
        assert "BLENDER_MCP_ENABLED=1" in plan[3]
        assert plan[4][0] == agent
        assert "execute_blender_code" in plan[4][-1]
        assert run_map.launch_settings("example", candidate, 1)["blender_mcp"]
        if agent == "pi":
            assert blender_clients.PI_EXTENSION in plan[4]
        else:
            argv = blender_clients.hermes_command("podman", "abc", plan[3], plan[4], tmp_path / "client.cid")
            assert "--network=container:abc" in argv and "--pull=never" in argv
            assert "--read-only" in argv and "--rm" in argv
            assert not any("/.pi/" in value or value.endswith(".env") for value in argv)
            assert any(value.endswith(":/workspace:rw") for value in argv)
            assert any(value.endswith(":/instructions/stage1.txt:ro") for value in argv)
            assert argv[-2:] == ["solar", "low"]

    snapshot = source.read_bytes()
    assert change("pi", True, 0).status_code == 400
    assert change("hermes", False).status_code == 400
    assert change("hermes", "false").status_code == 422
    assert change("arbitrary").status_code == 422
    assert source.read_bytes() == snapshot
    assert change("pi", False).status_code == 200
    updated = runner.load_project("example")
    plan = candidate_runner.prepare(tmp_path, updated, updated["candidates"][-1])
    assert "BLENDER_MCP_ENABLED=1" not in plan[3]
    assert blender_clients.PI_EXTENSION not in plan[4]


def test_prompts_do_not_create_candidate_stages(tmp_path, project, monkeypatch):
    from app import broker, loops, runner

    folder = tmp_path / "projects/example"
    folder.mkdir(parents=True)
    source = folder / "project.json"
    source.write_text(json.dumps(project))
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", folder.parent)
    (tmp_path / "data/areas/example/plot_05").mkdir(parents=True)
    item = plot_setup.NewPlot(name="plot_05", profile="plot_02", model="solar")
    plot_setup.create(tmp_path, source, project, item)
    current = runner.public_project(runner.load_project("example"))
    assert current["stages"] == [0, 1]
    assert current["candidates"][-1]["planned_stages"] == [0]
    with pytest.raises(HTTPException, match="stage plan"):
        runner.configure_candidate("example", "plot_05", 1)
    with pytest.raises(HTTPException, match="starting stage"):
        broker.set_stage_plan("example", "plot_05", {}, starting_stage=1)
    with pytest.raises(HTTPException, match="Add stage 1"):
        loops.start(1, ["example"], candidates={"example": ["plot_05"]}, stage_range={"first": 0, "last": 1})
    updated = broker.set_stage_plan("example", "plot_05", {1: {"model": "solar"}}, starting_stage=1)
    assert updated["candidates"][-1]["planned_stages"] == [0, 1]
    (tmp_path / "stages/stage2.txt").write_text("Build")
    reloaded = runner.public_project(runner.load_project("example"))
    assert reloaded["stages"] == [0, 1, 2]
    assert reloaded["candidates"][-1]["planned_stages"] == [0, 1]
