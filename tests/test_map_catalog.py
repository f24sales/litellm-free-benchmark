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
