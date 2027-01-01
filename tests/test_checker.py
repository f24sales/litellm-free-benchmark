"""Checked builds use only synthetic scenes, temporary workspaces and mocked endpoints."""
from collections import Counter
import json
from pathlib import Path
from unittest.mock import Mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app import (audit, broker, candidate_job, candidate_render, checker, checker_blender,
                 checker_config, checker_judge, checker_profiles, checker_store, gallery_publish, main, oneshot, runner)

BASE = "Build\n\nStart from /instructions/previous.blend. Save a separate new delivery."
RUN = "plot-20270101T120000Z"
NEXT = "plot-20270101T120001Z"
OPTIONS = checker_config.Policy(enabled=True, model="vision").resolve("plot", 1)


def reply(winner):
    return json.dumps(dict(winner=winner, criteria=["roof", "walls", "symmetry"],
                           reason="Clearer facade.", task="Align the two east windows."))


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "projects" / "island"
    folder.mkdir(parents=True)
    (folder / "project.json").write_text('{"name":"island","candidates":[]}')
    monkeypatch.setattr(runner, "PROJECTS", folder.parent)
    monkeypatch.setattr(runner, "DATA", tmp_path / "private")
    monkeypatch.setattr(audit, "ROOT", tmp_path / "audits")
    monkeypatch.setattr(runner, "_running", {})
    return folder


@pytest.fixture
def judge_profiles(project, monkeypatch):
    root = project.parents[1]
    monkeypatch.setattr(runner, "ROOT", root)
    project.joinpath("project.json").write_text(json.dumps(dict(name="island", image="fixture", candidates=[])))
    template = root / "custom/island/templates/litellm-free"
    template.mkdir(parents=True)
    env = root / "shared.env"
    env.write_text("PI_PROVIDER_ALIAS=test\nOPENAI_V1_URL=http://gateway:4000/v1\nOPENAI_V1_KEY=private-key\n")
    env.chmod(0o600)
    # Template env is a real file. An installed Pi access may link the same private credentials.
    template.joinpath(".env").write_bytes(env.read_bytes())
    template.joinpath(".env").chmod(0o600)
    profile = root / "second"
    profile.mkdir()
    profile.joinpath(".env").symlink_to(env)
    profile.joinpath("settings.json").write_text('{"defaultProvider":"test","defaultModel":"vision"}')
    profile.joinpath("access.json").write_text('{"pi":{"litellm_api":{"label":"Second"}}}')
    models = [dict(id="vision", input=["text","image"]), dict(id="text", input=["text"]), dict(id="mixed")]
    profile.joinpath("models.json").write_text(json.dumps(dict(providers=dict(test=dict(models=models)))))
    template.joinpath("profile.json").write_text(json.dumps(dict(models=str(profile / "models.json"),
        vibe_image="vibe", pi_profiles=dict(other=str(profile)))))
    runner.DATA.mkdir()
    runner.DATA.joinpath("profile-origins.json").write_text('{"http://gateway:4000/v1":"https://proxy.test/v1"}')
    def send(client, path, timeout, body=None):
        assert client.base == "https://proxy.test/v1" and client.key == "private-key"
        assert path == "/model/info" and body is None
        return dict(data=[dict(model_name=name, model_info=dict(supports_vision=ok))
                          for name, ok in [("vision",True), ("mixed",True), ("mixed",False), ("text",True)]])
    monkeypatch.setattr(checker_profiles.Connection, "send", send)
    return runner.load_project("island")


def test_policy_api_revisions_and_sparse_inheritance(project, monkeypatch, judge_profiles):
    monkeypatch.setattr(main, "BEARER", "fixture")
    monkeypatch.setattr(main, "call", lambda action, **params: broker.ACTIONS[action](**params))
    client = TestClient(main.app)
    path = "/api/projects/island/checker"
    assert client.get(path).status_code == 401
    client.headers["authorization"] = "Bearer fixture"
    initial = client.get(path).json()
    assert {(c["platform"],c["access"]) for c in initial["choices"]} == {
        ("pi","litellm_api"), ("pi","other"), ("vibe","litellm_api")}
    assert all(c["models"] == ["vision"] for c in initial["choices"])
    assert "private-key" not in json.dumps(initial) and "proxy.test" not in json.dumps(initial)
    assert not initial["config"]["enabled"] and not (project / "checker.json").exists()
    body = dict(expected=initial["revision"], config=dict(enabled=True, model="vision", rounds=1,
        criteria={"2":"Window spacing"}, stages={"2":{"thinking":"high"}},
        candidates={"plot":{"stages":{"2":{"timeout_seconds":10}}}}))
    for override in ({"platform":"vibe","access":"other"}, {"model":"mixed"}, {"model":"text"}):
        bad = dict(body, config=dict(body["config"], stages={"2":override}))
        assert client.put(path, json=bad).status_code == 400
    assert not (project / "checker.json").exists()
    saved = client.put(path, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["config"]["stages"]["2"] == {"thinking":"high"}
    assert client.put(path, json=body).status_code == 409
    effective = checker_config.effective("island", "plot", 2)
    assert effective == dict(OPTIONS, thinking="high", timeout_seconds=10, criteria="Window spacing", rounds=1)
    body["config"]["rounds"] = 3
    assert client.put(path, json=body).status_code == 422
    paths = client.get("/openapi.json").json()["paths"]
    assert set(paths["/api/projects/{name}/checker"]) == {"get", "put"}
    assert "post" in paths["/api/projects/{name}/candidates/{cand}/checker/{run_id}/recheck"]


@pytest.fixture
def job(project, monkeypatch):
    root = checker_store.directory("island", "plot")
    workspace = project.parents[1] / "work" / "plot"
    export = workspace / "exports"
    export.mkdir(parents=True)
    for name in ("spec.json", "passfile.json", "PROGRESS.md"):
        (workspace / name).write_text("unchanged")
    (export / "old.blend").write_bytes(b"BLENDER")
    (export / "old_audit.json").write_text('{"id":1}')
    project.joinpath("stage1.txt").write_text("Private instruction.")
    project.joinpath("spec.json").write_text('{"area":"plot"}')
    calls = []
    def build(podman, plan, ephemeral, run_id, *, check):
        calls.append(plan[4][-1])
        with pytest.raises(HTTPException):
            checker_store.preflight("island", "plot")
        assert "Private instruction." not in calls[-1]
        work = Path(next(arg.split(":")[0] for arg in plan[3] if arg.endswith(":/workspace:rw")))
        assert work != workspace
        for name in ("spec.json", "passfile.json", "PROGRESS.md"):
            (work / name).write_text("changed")
        stem = check["stem"]
        check["views"] = ["front"]
        (work / "exports" / (stem + ".blend")).write_bytes(b"BLENDER-new")
        (work / "exports" / (stem + "_audit.json")).write_text('{"id":2}')
        (work / "exports" / (stem + "_build.py")).write_text("# test")
        Image.new("RGB", (4,4)).save(work / "exports" / (stem + "_front.png"))
        return 0
    monkeypatch.setattr(candidate_job, "execute", build)
    monkeypatch.setattr(candidate_render, "previous_build", lambda *args: (
        export / "old.blend", export / "old_audit.json", {}))
    monkeypatch.setattr(oneshot.results, "private_repo", lambda project: runner.DATA / "repo")
    publish = Mock(return_value="0123456789ab")
    monkeypatch.setattr(oneshot.results, "publish_snapshot", publish)
    gallery = Mock()
    monkeypatch.setattr(gallery_publish, "publish_pass", gallery)
    def run(identifier=RUN, retry=None):
        path = runner.DATA / "oneshots" / (identifier + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        (runner.DATA / "logs").mkdir(exist_ok=True)
        oneshot.write(path, dict(run_id=identifier, checking=True, judge_model="vision", phase="Preparing",
            started="2027-01-01T12:00:00+00:00", candidate="plot", assignment=dict(loop_id="x", round=1),
            settings=dict(project="island", stage="stage1.txt", platform="pi", model="builder")))
        oneshot.write(path.with_suffix(".plan"), dict(candidate=dict(name="plot", workspace=str(workspace)),
            roots=dict(workspace=str(workspace.parent), git="unused"), checker=OPTIONS, recheck=retry,
            plan=["container", "island/plot", "digest", ["-v", f"{workspace}:/workspace:rw", "-v",
                  f"{project}/stage1.txt:/instructions/stage1.txt:ro", "-v", f"{project}:/data:ro", "image"],
                  ["pi", "--print", "Build"]], podman="unused", ephemeral=True))
        code = oneshot.run(path)
        oneshot.finalize(path)
        row = json.loads(path.read_bytes())
        assert row["exit_code"] == code == int(row["checker"]["status"] != "accepted")
        assert audit.page(identifier)["summary"]["checker"] == row["checker"]
        assert "Private instruction." not in audit.location(identifier).read_text()
        return row["checker"]
    return run, root, workspace, calls, publish, gallery


def test_rejected_then_accepted(job, monkeypatch):
    run, root, workspace, calls, publish, gallery = job
    monkeypatch.setattr(checker, "inspect_build", lambda *args: ("rejected", "Broken roof.", "Repair the roof."))
    first = run()
    assert first["status"] == "rejected" and not first["stop"]
    assert (root / "rejected" / RUN / (first["stem"] + ".blend")).exists()
    assert len(list((workspace / "exports").glob("*.blend"))) == 1
    for name in ("spec.json", "passfile.json", "PROGRESS.md"):
        assert (workspace / name).read_text() == "unchanged"
    publish.assert_not_called()
    gallery.assert_not_called()
    monkeypatch.setattr(checker, "inspect_build", lambda *args: ("accepted", "Roof fixed.", "Align doors."))
    second = run(NEXT)
    assert second["status"] == "accepted" and second["rejects_in_row"] == 0
    assert first["stem"] != second["stem"]
    assert calls == [BASE, BASE + "\n\nFix now: Repair the roof.\nAlready rejected: Broken roof."]
    assert len(list((workspace / "exports").glob("*.blend"))) == 2
    for name in ("spec.json", "passfile.json", "PROGRESS.md"):
        assert (workspace / name).read_text() == "changed"
    publish.assert_called_once()
    gallery.assert_called_once()


def test_timeout_pending_and_recheck(job, monkeypatch):
    run, root, workspace, calls, publish, gallery = job
    monkeypatch.setattr(checker, "inspect_build", Mock(side_effect=TimeoutError("Private instruction.")))
    record = run()
    assert record["status"] == "error" and record["stop"] and record["rejects_in_row"] == 0
    assert (workspace / "PROGRESS.md").read_text() == "unchanged"
    assert (root / "pending" / RUN / "ready.json").is_file()
    with pytest.raises(HTTPException):
        checker_store.preflight("island", "plot")
    assert checker_store.preflight("island", "plot", RUN)["previous"]
    publish.assert_not_called()
    gallery.assert_not_called()
    monkeypatch.setattr(checker, "inspect_build", lambda *args: ("accepted", "Better.", "Align doors."))
    verdict = run(NEXT, RUN)
    assert verdict["recheck_of"] == RUN and verdict["status"] == "accepted"
    assert not (root / "pending" / RUN).exists()
    assert len(calls) == 1 and (workspace / "PROGRESS.md").read_text() == "changed"
    publish.assert_called_once()


def test_recovery_between_renames(tmp_path, monkeypatch):
    dest = tmp_path / "plot"
    dest.mkdir()
    (dest / "test").write_text("old")
    root = tmp_path / "private"
    source = root / "build"
    (source / "workspace").mkdir(parents=True)
    (source / "workspace" / "test").write_text("new")
    record = dict(run_id=RUN, status="accepted")
    rename = Path.rename
    def crash(path, target):
        if target == dest:
            raise OSError("power failure")
        return rename(path, target)
    with checker_store.locked(root) as store:
        store.begin(dest, record, source)
        monkeypatch.setattr(Path, "rename", crash)
        with pytest.raises(OSError):
            store.finish(record, dict(accepted=RUN))
    assert not dest.exists()
    monkeypatch.setattr(Path, "rename", rename)
    with checker_store.locked(root) as store:
        assert (dest / "test").read_text() == "new"
        assert checker_store.load(store.state)["accepted"] == RUN
        store.recover()
        assert not store.journal.exists()


def test_geometry_and_material_stage(monkeypatch):
    judge = Mock()
    monkeypatch.setattr(checker_judge, "compare", judge)
    record = checker.empty_record(RUN, OPTIONS, 4)
    old = {(0,0,0):Counter({("stone", 0):1})}
    report = dict(changed=checker_blender.changes(old, old), violations=[])
    def result(previous=True):
        return checker.evaluate(OPTIONS, record, report, previous, "", {})[0]
    assert result() == "no_change"
    assert result(False) == "accepted"
    report["changed"] = checker_blender.changes(old, {(2,0,0):Counter({("stone",0):1})})
    assert report["changed"] == dict(added=1, removed=1, replaced=0)
    assert result() == "rejected"
    report["changed"] = checker_blender.changes(old, {(0,0,0):Counter({("wood",0):1})})
    assert report["changed"]["replaced"] == 1
    report["violations"] = ["Scaled object"]
    assert result(False) == "rejected"
    judge.assert_not_called()
    report["violations"] = []
    judge.return_value = ("accepted", "Better.", "Align doors.")
    assert result() == "accepted"
    judge.assert_called_once()


@pytest.mark.parametrize("order, expected", [(("B","A"), "accepted"), (("B","B"), "rejected"),
                                            (("EQUAL","A"), "rejected")])
def test_two_fresh_comparisons(tmp_path, monkeypatch, order, expected):
    images = {}
    for key in ["old", "new"]:
        path = tmp_path / key
        Image.new("RGB", (768,768), "red" if key == "old" else "blue").save(path, "PNG")
        images[key] = [path]
    monkeypatch.setattr(checker_judge, "select", lambda project, options: Mock())
    monkeypatch.setattr(checker_judge.secrets, "choice", lambda choices: "B")
    request = Mock(side_effect=[reply(w) for w in order])
    monkeypatch.setattr(checker_judge, "request", request)
    answers = []
    assert checker_judge.compare(dict(OPTIONS, project="island"), "instructions", images, answers)[0] == expected
    assert request.call_count == 2 and [a["proposed"] for a in answers] == ["B","A"]
    first, second = [call.args[1] for call in request.call_args_list]
    assert first[2] == second[4] and first[4] == second[2]
    assert first[1]["text"] == "A" and first[3]["text"] == "B"


def test_reject_limit_and_short_history():
    state = {}
    for i in range(7):
        record = dict(status="no_change", reason=str(i), task="Replace a block.")
        checker.decide(state, record, OPTIONS)
        assert record["stop"] == (i >= 1)
    assert state["rejected"] == ["2", "3", "4", "5", "6"]
    with pytest.raises(ValueError):
        checker_judge.answer('{"winner":"A"}')


def test_disabled_and_checked_launch_paths(project, monkeypatch):
    stage = project / "stage1.txt"
    stage.write_text("test-only instructions")
    proj = dict(name="island", roots={}, candidates=[dict(name="plot", stage=1, model="builder")])
    plan = ("test", "island/plot", "digest", [], ["pi", "--print", "test"], stage)
    monkeypatch.setattr(runner, "prepare", Mock(return_value=plan))
    monkeypatch.setattr(runner, "validate_assignment", Mock())
    monkeypatch.setattr(runner, "runtime", lambda: {"max_containers":2})
    assert not runner.start_candidate("island", "plot", True, project_snapshot=proj)[0]["remove_container_after_run"]
    assert not runner.DATA.exists()
    (project / "checker.json").write_text('{"enabled":true,"model":"vision"}')
    assert runner.start_candidate("island", "plot", True, project_snapshot=proj)[0]["remove_container_after_run"]
    assert runner.prepare.call_args.args[1]["session_mode"] == "ephemeral"
    with pytest.raises(HTTPException):
        runner.start_candidate("island", "plot", True, project_snapshot=proj, sequence=True)


def test_stage_zero_and_new_stage_reset(job, monkeypatch):
    run, root, workspace, calls, publish, gallery = job
    root.mkdir(parents=True)
    oneshot.write(root / "state.json", dict(stage=0, task="Old plan.", rejected=["Old plan."], count=3))
    monkeypatch.setattr(checker, "inspect_build", lambda *args: ("no_change", "Unchanged.", "Align doors."))
    assert run()["rejects_in_row"] == 1
    assert calls == [BASE]


def test_text_only_judge_is_an_error(judge_profiles):
    with pytest.raises(checker_judge.VisionError):
        checker_judge.compare(dict(OPTIONS, project="island", model="text"), "instructions", {}, [])
    client = checker_profiles.select("island", dict(OPTIONS, access="other"))
    assert "private-key" not in repr(client)


@pytest.mark.parametrize("responses", [True, False])
def test_judge_uses_selected_protocol_and_prompt_controls(responses):
    client = Mock(responses=responses)
    options = dict(OPTIONS, thinking="high", include_stage_prompt=False,
                   instructions="Compare the roof.", decision="stage_priority")
    prompt = checker_judge.comparison_prompt(options, "Sensitive stage text")
    assert "Sensitive stage text" not in prompt and "<stage_prompt>" not in prompt
    assert "Compare the roof." in prompt and "minor tradeoffs" in prompt
    assert "Sensitive stage text" in checker_judge.comparison_prompt(OPTIONS, "Sensitive stage text")
    content = [dict(type="text", text=prompt), dict(type="image_url", image_url={"url":"data:image/png;base64,test"})]
    client.send.return_value = (dict(status="completed", output=[dict(type="message",
        content=[dict(type="output_text", text=reply("A"))])]) if responses else
        dict(choices=[dict(message=dict(content=reply("A")))]))
    assert checker_judge.request(options, content, client) == reply("A")
    path, timeout, body = client.send.call_args.args
    assert timeout == 300 and body["model"] == "vision"
    if responses:
        assert path == "/v1/responses" and body["store"] is False
        assert body["reasoning"]["effort"] == "high" and body["input"][0]["content"][1]["type"] == "input_image"
    else:
        assert path == "/v1/chat/completions" and body["reasoning_effort"] == "high"
        assert body["messages"] == [dict(role="user",content=content)]


def test_loop_stops_only_after_rejection_limit(project, monkeypatch):
    from app import loops
    from types import SimpleNamespace
    monkeypatch.setattr(loops, "_state_file", project / "loop.json")
    monkeypatch.setattr(loops, "_cancel_loop", False)
    monkeypatch.setattr(loops, "_active", False)
    monkeypatch.setattr(runner, "runtime", lambda: {"max_containers":1})
    monkeypatch.setattr(runner, "health", lambda: {"running":[]})
    (project / "checker.json").write_text('{"enabled":true,"model":"vision"}')
    proj = dict(name="island", candidates=[dict(name=c, model="model", stage=1) for c in ("plot", "peer")])
    monkeypatch.setattr(runner, "load_project", lambda name: proj)
    seen = []
    def launch(name, cand, **kwargs):
        seen.append(cand)
        n = seen.count(cand)
        record = dict(status="rejected" if cand == "plot" else "accepted", stop=n>=2 and cand=="plot")
        data = dict(settings=dict(platform="pi", model="model", stage="stage1.txt", thinking=None, access="test"),
                    started=loops.now(), run_id=RUN, unit="unit", detail="Roof.", checker=record,
                    entry=dict(path="test", checker=record), phase="Checking delivery")
        return dict(run_id=RUN, log="test.log", unit="unit"), SimpleNamespace(
            state=data, wait=lambda progress: int(cand=="plot"))
    monkeypatch.setattr(runner, "start_candidate", launch)
    loops.start(3, ["island"])
    with loops._changed:
        assert loops._changed.wait_for(lambda: not loops._active, timeout=4)
    state = loops.status()
    assert seen == ["plot","peer","plot","peer","peer"]
    assert state["completed"] == 3 and state["failed_runs"][-1]["checker"]["stop"]
    assert state["recent"][-1]["checker"]["status"] == "accepted"


def test_stage_zero_uses_plan_only():
    result = checker.inspect_build("unused", None, {}, OPTIONS, {"stage":0})
    assert result[0] == "accepted"


def test_recover_before_decision_keeps_complete_delivery(project):
    root = checker_store.directory("island", "plot")
    workspace = project.parents[1] / "work"
    workspace.mkdir()
    folder = root / ("build-" + RUN)
    with checker_store.locked(root) as store:
        store.begin(workspace, checker.empty_record(RUN, OPTIONS, 1), folder)
        folder.mkdir()
        oneshot.write(folder / "ready.json", dict(stem="saved"))
    with checker_store.locked(root) as store:
        state = checker_store.load(store.state)
        assert state["pending"] == RUN and state["last"]["status"] == "error"
        assert state["last"]["stem"] == "saved"
        assert workspace.exists() and not folder.exists()


def test_checked_builder_cannot_bind_state(project):
    root = checker_store.directory("island", "plot")
    with pytest.raises(ValueError):
        checker.isolate(["test","island/plot","digest",["-v", f"{root}:/cheat:rw","image"]],
                        root / "build", project, 1)
