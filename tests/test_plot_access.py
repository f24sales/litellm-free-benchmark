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
