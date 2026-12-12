import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from branchout import fanout
from branchout.batch_demo import demo_batch
from branchout.runstore import harbor_info, submit_branches
from branchout.state import Recorder, lookup, save, tree_id


@pytest.fixture
def parent(tmp_path):
    rec = Recorder(tmp_path, tmp_path / "runs" / "parent", "codex")
    rec.work.mkdir()
    (rec.work / "f").write_text("one")
    rec.execution = {
        "model": "m",
        "check_argv": None,
        "skip_docs": False,
        "agent": "codex",
        "podman": None,
    }
    save(rec.path / "run.json", {**rec.execution, "status": "running"})
    try:
        yield rec
    finally:
        rec.close()


def publish(rec, end=False):
    return rec.capture({"cwd": str(rec.work), "items": [], "meta": {}}, end=end)


def test_batch_cap_and_failures(tmp_path, parent, monkeypatch):
    cut = publish(parent)
    active = peak = 0
    lock = threading.Lock()

    def fake(store, *, name, expected_binding, **kwargs):
        nonlocal active, peak
        assert expected_binding == cut["binding"]
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.06)
        with lock:
            active -= 1
        if name.endswith("2"):
            raise TimeoutError("trial failed")
        return {"initial": cut["disk"], "requests": 3, "disk": "end"}

    monkeypatch.setattr(fanout, "launch", fake)

    def grade(store, name, argv):
        if name.endswith("3"):
            raise OSError("grade failed")
        return name.endswith("1")

    monkeypatch.setattr(fanout, "grade_copy", grade)
    params = dict(
        parent="parent",
        at=1,
        api_base="http://localhost",
        count=5,
        parallel=2,
        batch="group",
        grade_argv=["check"],
        hints=["fix", None, None, "fix", "fix"],
    )
    result = fanout.branch_many(tmp_path, **params)
    assert peak == 2
    assert [x["status"] for x in result["children"]] == [
        "completed",
        "failed",
        "grade_error",
        "completed",
        "completed",
    ]
    assert result["status"] == "incomplete" and result["graded"] == 3 and result["passed"] == 1
    assert result == json.loads((tmp_path / "batches/group/report.json").read_bytes())
    with pytest.raises(FileExistsError):
        fanout.branch_many(tmp_path, **params)


def test_wait_for_real_publication(tmp_path, parent):
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(fanout.wait_for_point, tmp_path, "parent", 1, 3)
        check = publish(parent)
        assert pending.result() == check
    with pytest.raises(TimeoutError):
        fanout.wait_for_point(tmp_path, "parent", 2)
    save(parent.path / "run.json", {**parent.execution, "status": "failed"})
    with pytest.raises(ValueError, match="ended"):
        fanout.wait_for_point(tmp_path, "parent", 2, 2)


def test_metadata_is_bound(parent):
    publish(parent)
    save(parent.path / "run.json", {**parent.execution, "check_argv": ["modified"]})
    with pytest.raises(ValueError, match="settings"):
        lookup(parent.path, 1)


def test_disposable_verifier(tmp_path, parent):
    cut = publish(parent, end=True)
    assert fanout.grade_copy(
        tmp_path, "parent", [sys.executable, "-c", "open('f','w').write('two')"]
    )
    assert not fanout.grade_copy(tmp_path, "parent", [sys.executable, "-c", "raise SystemExit(7)"])
    assert tree_id(parent.work) == tree_id(tmp_path / "objects" / cut["disk"]) == cut["disk"]
    assert not list(parent.path.glob("grade-*"))


@pytest.mark.parametrize("count,hints", [(0, None), (3, ["one", "two"]), (1, [2]), (2, "xy")])
def test_bad_hints(count, hints):
    with pytest.raises(ValueError):
        fanout.hint_list(count, hints)


def test_repeat_hint():
    assert fanout.hint_list(3, ["x"]) == ["x"] * 3
    assert fanout.hint_list(2, ["", "x"]) == [None, "x"]


def test_unavailable_remote():
    class NoPoint:
        def recovery_points(self, parent):
            return [{"id": "p", "available": False}]

    with pytest.raises(ValueError, match="available"):
        submit_branches(NoPoint(), parent="job", point_id="p", count=4, batch="group")


def test_read_harbor(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test.sh").write_text("exit 0")
    (tmp_path / "task.toml").write_text(
        'schema_version="1.4"\n[environment]\ndocker_image="example/image"\ncpus=2\n'
    )
    (tmp_path / "instruction.md").write_text("Fix it")
    info = harbor_info(tmp_path)
    assert (
        info["cpus"] == 2
        and info["instruction"] == "Fix it"
        and info["docker_image"] == "example/image"
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").touch()
    with pytest.raises(ValueError, match="multi-service"):
        harbor_info(tmp_path)


@pytest.mark.skipif(os.environ.get("BRANCHOUT_INTEGRATION") != "1", reason="real clients")
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_live_batch(tmp_path, agent, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv(
        "PATH",
        str(Path(__file__).resolve().parents[1] / "node_modules/.bin")
        + os.pathsep
        + os.environ["PATH"],
    )
    stats = demo_batch(tmp_path / "store", agent, 2, 2, live_fork=True)
    assert stats["peak_children"] == 2 and stats["distinct_sessions"] == 3
