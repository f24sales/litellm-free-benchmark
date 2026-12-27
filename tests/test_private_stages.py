"""Private project prompts stay available independently of workspace storage."""
import pytest
from fastapi import HTTPException

from app.candidate_runner import stage_files


@pytest.mark.parametrize("configured", ["stages", "custom/site/stages"])
def test_private_stages_without_workspace(tmp_path, configured):
    folder = tmp_path / "projects/site/stages"
    folder.mkdir(parents=True)
    (folder / "stage0.txt").write_text("Plan")
    (folder / "stage2.txt").symlink_to(folder / "stage0.txt")
    project = dict(name="site", stages_dir=configured, roots={"git": str(tmp_path)})
    assert stage_files(project) == {0: folder / "stage0.txt"}


def test_other_stage_path_stays_in_workspace(tmp_path):
    folder = tmp_path / "projects/site/stages"
    folder.mkdir(parents=True)
    (folder / "stage0.txt").write_text("Plan")
    other = tmp_path / "workspace/alternate"
    other.mkdir(parents=True)
    (other / "stage1.txt").write_text("Build")
    project = dict(name="site", stages_dir="alternate",
                   roots={"git": str(tmp_path), "workspace": str(other.parent)})
    assert stage_files(project) == {1: other / "stage1.txt"}
    project["stages_dir"] = "../projects/site/stages"
    with pytest.raises(HTTPException):
        stage_files(project)


def test_private_stage_directory_cannot_escape(tmp_path):
    folder = tmp_path / "projects/site"
    folder.mkdir(parents=True)
    (folder / "stages").symlink_to(tmp_path)
    project = dict(name="site", stages_dir="stages", roots={"git": str(tmp_path)})
    with pytest.raises(HTTPException):
        stage_files(project)
