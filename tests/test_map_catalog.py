"""Cross-project plot allocation, runtime input selection and API parity."""
from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from fastapi import HTTPException

from app import broker, candidate_runner, control_mcp, main, map_catalog, runner
from app.candidate_render import base_input


@pytest.fixture
def maps(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PROJECTS", projects)
    monkeypatch.setattr(main, "call", lambda action, **args: broker.ACTIONS[action](**args))
    for key in ["Island", "Coast"]:
        folder = tmp_path / "maps" / key
        for plot in ["plot_01", "plot_02", "plot_03"]:
            area = folder / "plots" / plot
            area.mkdir(parents=True)
            (area / "spec.json").write_text("{}")
        (folder / "map.json").write_text(json.dumps({"name": f"The {key}"}))
        (folder / "terrain.blend").write_bytes(b"test")
    for number, name in enumerate(["first", "second"], 1):
        folder = projects / name
        (folder / "stages").mkdir(parents=True)
        (folder / "stages/stage0.txt").write_text("Plan")
        workspace = tmp_path / name
        (workspace / "workspace_seed").mkdir(parents=True)
        project = dict(name=name, maps=["Island", "Coast"], stages_dir="stages",
                       roots={"workspace": str(workspace), "git": str(tmp_path)}, image="test",
                       candidates=[dict(name="seed", plot=f"plot_0{number}", map_id="Island", stage=0, model="test")])
        (folder / "project.json").write_text(json.dumps(project))
        (tmp_path / "pi-env" / name).mkdir(parents=True)
        (tmp_path / "pi-env" / name / "seed.env").write_text(
            "PI_PROVIDER_ALIAS=p\nOPENAI_V1_KEY=test\nOPENAI_V1_URL=https://example.test\n")
        custom = tmp_path / "custom" / name
        custom.mkdir(parents=True)
        catalog = custom / "models.json"
        catalog.write_text('{"providers":{"p":{"models":[{"id":"test"}]}}}')
        (custom / "podman.json").write_text(json.dumps({"seed":{"models":str(catalog),"options":[]}}))
    return tmp_path


def test_free_plots_and_mcp_assignment(maps):
    options = control_mcp.invoke("plot_options", {"name":"second"})
    island, coast = options["maps"]
    assert island["name"] == "The Island"
    assert island["plots"] == ["plot_03"]
    assert coast["plots"] == ["plot_01", "plot_02", "plot_03"]
    args = dict(name="second", cand="seed", stages={}, map_id="Island", plot="plot_01")
    with pytest.raises(HTTPException) as error:
        control_mcp.invoke("set_stage_plan", args)
    assert error.value.status_code == 409
    args["map_id"] = "Coast"
    control_mcp.invoke("set_stage_plan", args)
    p = runner.load_project("second")
    area = candidate_runner.area_path(maps, p, p["candidates"][0])
    assert area == maps / "maps/Coast/plots/plot_01"
    tasks = {"before_agent":{"base_scene":"terrain.blend"}}
    assert base_input(runner.PROJECTS / "second", area, tasks, previous=False) == maps / "maps/Coast/terrain.blend"
    assert broker.plot_options("first")["maps"][0]["plots"] == ["plot_02", "plot_03"]


def test_two_projects_cannot_claim_one_plot(maps):
    def claim(project):
        try:
            control_mcp.invoke("create_plot", dict(project=project, name="new", profile="seed",
                               model="test", stage=0, map_id="Island", plot="plot_03"))
            return 201
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ["first", "second"])) == [201, 409]
    assert len(list((maps / "pi-env").glob("*/new.env"))) == 1
    assert broker.plot_options("first")["maps"][0]["plots"] == []


def test_existing_work_and_untrusted_locations(maps):
    (maps / "first/workspace_seed/spec.json").write_text("{}")
    with pytest.raises(HTTPException, match="existing work"):
        broker.set_stage_plan("first", "seed", {}, map_id="Coast", plot="plot_01")
    for key, plot in [("Island", "../bad"), ("missing", "plot_02"), ("Island", "missing")]:
        with pytest.raises(HTTPException):
            broker.set_stage_plan("first", "seed", {}, map_id=key, plot=plot)
    p = runner.load_project("first")
    assert map_catalog.location(p, p["candidates"][0]) == ("Island", "plot_01")
    with pytest.raises(HTTPException) as error:
        broker.candidate("first", dict(name="new", map_id="Island", plot="plot_02", model="test", workspace="invalid"))
    assert error.value.status_code == 409


def test_empty_project_first_candidate_api(maps, monkeypatch):
    from fastapi.testclient import TestClient

    source = runner.PROJECTS / "first/project.json"
    project = json.loads(source.read_text())
    project["candidates"] = []
    source.write_text(json.dumps(project))
    custom = maps / "custom/first"
    podman = custom / "podman.json"
    template = custom / "templates/litellm-free"
    template.mkdir(parents=True)
    (template / "profile.json").write_text(json.dumps(json.loads(podman.read_text())["seed"]))
    podman.write_text("{}")
    env = (maps / "pi-env/first/seed.env").rename(template / ".env")
    env.write_text(env.read_text() + "OTHER_SECRET=never-copy\n")
    env.chmod(0o600)
    monkeypatch.setattr(main, "BEARER", "fixture")
    client = TestClient(main.app)
    client.cookies.set("orchestrator_bearer", "fixture")
    url = "/api/projects/first"
    options = client.get(url + "/plot-options")
    assert options.status_code == 200, options.text
    assert "never-copy" not in options.text and str(maps) not in options.text
    profile, = options.json()["profiles"]
    assert profile["template"] and profile["name"] == "litellm-free"
    body = dict(name="plot_03", map_id="Island", plot="plot_03", profile=profile["name"],
                stage=0, platform="pi", model="test", thinking="medium", access="litellm_api")
    assert client.post(url + "/plots", json=dict(body, access="missing")).status_code == 400
    assert not (maps / "first/workspace_plot_03").exists()
    response = client.post(url + "/plots", json=body)
    assert response.is_success, response.text
    assert (maps / "first/workspace_plot_03").is_dir()
    created = maps / "pi-env/first/plot_03.env"
    assert "never-copy" not in created.read_text() and created.stat().st_mode & 0o077 == 0
    candidate, = runner.load_project("first")["candidates"]
    assert candidate["model"] == "" and candidate["stage_model"] == {"0": "test"}
    assert candidate["stage_thinking"] == {"0": "medium"}
    assert "plot_03" not in control_mcp.invoke("plot_options", {"name":"second"})["maps"][0]["plots"]
    assert client.post("/api/projects/second/plots", json=dict(body, profile="seed")).status_code == 409


def test_all_maps_is_project_specific_and_dynamic(maps):
    path = runner.PROJECTS / "first/project.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), maps=["*"])))
    assert len(broker.plot_options("first")["maps"]) == 2
    new = maps / "maps/Delta"
    (new / "plots/plot_01").mkdir(parents=True)
    (new / "map.json").write_text('{"name": "The Delta"}')
    (new / "plots/plot_01/spec.json").write_text("{}")
    (maps / "maps/Linked").symlink_to(new, target_is_directory=True)
    available = {m["id"]: m["plots"] for m in broker.plot_options("first")["maps"]}
    assert available == {"Island": ["plot_03"], "Coast": ["plot_01", "plot_02", "plot_03"], "Delta": ["plot_01"]}
    assert [m["id"] for m in broker.plot_options("second")["maps"]] == ["Island", "Coast"]
    broker.set_stage_plan("first", "seed", {}, map_id="Delta", plot="plot_01")
    assert json.loads(path.read_text())["maps"] == ["*"]
    assert runner.load_project("first")["candidates"][0]["map_id"] == "Delta"


def test_blank_candidate_has_no_inherited_model_or_extra_stages(maps):
    from app import loops

    folder = runner.PROJECTS / "first"
    (folder / "stages/stage1.txt").write_text("Build")
    body = dict(name="plot_03", map_id="Island", plot="plot_03", profile="seed")
    with pytest.raises(HTTPException):
        broker.create_plot("first", dict(body, stage=1))
    with pytest.raises(HTTPException):
        broker.create_plot("first", dict(body, profile="unknown"))
    result = control_mcp.invoke("create_plot", dict(body, project="first"))
    row = result["candidates"][-1]
    assert row["stage"] == 0 and row["planned_stages"] == [0]
    assert row["model"] == "" and not any(k.startswith("stage_") for k in row)
    assert "PI_MODEL=" not in (maps / "pi-env/first/plot_03.env").read_text()
    with pytest.raises(HTTPException, match="needs a model"):
        loops.require_model(row)
    result = broker.set_stage_plan("first", "plot_03", {0: {"model": "test"}})
    assigned = result["candidates"][-1]
    assert assigned["stage_model"] == {"0": "test"}
    assert assigned["planned_stages"] == [0]


def test_disabled_candidate_releases_plot_and_reclaims_only_when_free(maps, monkeypatch):
    from app import loops
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "BEARER", "fixture")
    client = TestClient(main.app)
    client.cookies.set("orchestrator_bearer", "fixture")
    url = "/api/projects/first/candidates/seed/enabled"
    original = runner.load_project("first")["candidates"][0]
    assert client.put(url, json={"enabled": "false"}).status_code == 422
    response = client.put(url, json={"enabled": False})
    assert response.status_code == 200 and not response.json()["candidates"][0]["enabled"]
    assert "plot_01" in broker.plot_options("second")["maps"][0]["plots"]
    with pytest.raises(HTTPException, match="disabled"):
        runner.run_candidate("first", "seed", dry_run=True)
    with pytest.raises(HTTPException, match="disabled"):
        loops.start(1, ["first"], candidates={"first": ["seed"]})
    broker.set_stage_plan("second", "seed", {}, map_id="Island", plot="plot_01")
    assert client.put(url, json={"enabled": True}).status_code == 409
    assert runner.load_project("first")["candidates"][0]["enabled"] is False
    broker.set_candidate_enabled("second", "seed", False)
    result = control_mcp.invoke("set_candidate_enabled", dict(name="first", cand="seed", enabled=True))
    assert result["candidates"][0]["enabled"]
    assert "plot_01" not in broker.plot_options("second")["maps"][0]["plots"]
    restored = runner.load_project("first")["candidates"][0]
    assert restored == dict(original, enabled=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        broker.set_candidate_enabled("first", "seed", False)
        futures = [pool.submit(broker.set_candidate_enabled, project, "seed", True)
                   for project in ("first", "second")]
    assert sum(f.exception() is None for f in futures) == 1
    assert next(f.exception() for f in futures if f.exception()).status_code == 409


def test_disable_removes_only_waiting_turns_and_protects_active_runs(maps, monkeypatch):
    from app import loops

    monkeypatch.setattr(loops, "_state_file", maps / "loop.json")
    monkeypatch.setattr(loops, "_active", True)
    loops._save(dict(status="running", id="active", position=1, total=6, queue_size=2,
                     queue=[["first", "seed"], ["second", "seed"]],
                     active_runs=[dict(project="first", candidate="seed")]))
    with pytest.raises(HTTPException, match="finish"):
        broker.set_candidate_enabled("first", "seed", False)
    broker.set_candidate_enabled("second", "seed", False)
    state = loops._read()
    assert state["queue"] == [["first", "seed"]] and state["total"] == 3
    assert "deselected" not in state
    broker.set_candidate_enabled("second", "seed", True)
    assert loops._read() == state
