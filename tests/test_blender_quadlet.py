from pathlib import Path
from unittest.mock import patch

import pytest

from app import blender_quadlet
from app.candidate_render import DeliveryError, RenderPass


def test_quadlet_uses_existing_container_and_mounts_only():
    plan = ["plot_05", "project/plot_05", "abc", [
        "--pull=never", "--name", "plot_05", "--env-file", "/host/credentials.env",
        "-v", "/host/input:/instructions:ro", "localhost/image:latest"], ["pi", "PRIVATE"]]
    unit = blender_quadlet.unit_text(plan)
    assert "PRIVATE" not in unit
    assert "Pull=never" in unit and "--replace=false" in unit
    assert "--env-file /host/credentials.env" in unit
    assert "BLENDER_MCP_ENABLED=1" in unit and "/host/input:/instructions:ro" in unit
    plan[3][5] = "/tmp/%n\n[Service]"
    with pytest.raises(ValueError):
        blender_quadlet.unit_text(plan)


def test_open_scene_uses_existing_service_and_audits_the_delivered_file():
    job = RenderPass("plot_05", Path("/workspace/export"), Path("/host/export"),
                     {}, (), True, "project/plot_05", "stage5.txt", "model")
    with patch("app.candidate_render.subprocess.run") as run:
        run.return_value.returncode = 0
        job.open_scene("podman", "container")
        assert run.call_args.args[0][:2] == ["podman", "exec"]
        assert b"/instructions/base.blend" in run.call_args.kwargs["input"]
        job.previous = ("previous", {})
        job.open_scene("podman", "container")
        assert b"/instructions/previous.blend" in run.call_args.kwargs["input"]
        run.return_value.returncode = 1
        with pytest.raises(DeliveryError, match="audit failed"):
            job.open_scene("podman", "container", "build.blend")
        assert b"'/workspace/export/build.blend', audit=True" in run.call_args.kwargs["input"]
