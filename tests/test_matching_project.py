import json
import subprocess

from app.results import adopt_matching_project


def test_remote_policy_already_applied_with_local_plot_settings(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), "-c", "user.name=Test",
                                        "-c", "user.email=test@localhost", *args], text=True).strip()

    git("init", "-q", "-b", "main")
    path = tmp_path / "projects" / "demo" / "project.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"plots": [1]}')
    git("add", ".")
    git("commit", "-qm", "Base")
    tip = git("rev-parse", "HEAD")
    git("switch", "-qc", "upstream")
    path.write_text('{"plots": [1], "pixels": 512}')
    git("commit", "-qam", "Add scaling")
    latest = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    path.write_text('{"plots": [4], "pixels": 256}')
    assert not adopt_matching_project(tmp_path, tip, latest, "demo")
    path.write_text(json.dumps({"plots": [4], "pixels": 512}))
    before = path.read_bytes()
    git("add", ".")
    assert not adopt_matching_project(tmp_path, tip, latest, "demo")
    git("restore", "--staged", ".")
    assert adopt_matching_project(tmp_path, tip, latest, "demo")
    assert git("rev-parse", "HEAD") == latest
    assert path.read_bytes() == before and not git("diff", "--cached")
