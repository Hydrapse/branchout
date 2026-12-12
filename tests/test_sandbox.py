"""Bridge tests. A directory double exercises transport without claiming container isolation."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sprout.worker.tools.result import ToolResult
from sprout_sandbox import Snapshot
from sprout_sandbox.btrfs_store import config_path

from branchout import sandbox
from branchout.demo import SCORER
from branchout.fanout import branch_many
from branchout.fixture import HINT, TASK, scripted
from branchout.runner import launch
from branchout.state import load, lookup

ROOT = Path(__file__).resolve().parents[1]


class StubSession:
    def __init__(self, *, backend, quiet):
        assert backend["backend"] == "podman" and not backend["podman"]["allow_internet"]
        self.root = Path(backend["podman"]["store"])
        self.sandbox_id = "sprout-" + uuid.uuid4().hex[:12]
        self.work = self.root / self.sandbox_id
        self.seq = 0

    def create(self, image, resources):
        assert resources == {"cpu": 1, "memory_mb": 1024}
        source = Path(image) if image.startswith("/") else self.root / "snapshots" / image
        shutil.copytree(source, self.work)
        return True

    def execute(self, tool, args, timeout):
        assert tool == "shell"
        argv = shlex.split(args["command"])
        assert argv[:4] == ["python3", "-I", "-B", "-c"] and argv[5] == "/workspace"
        argv[0] = sys.executable
        argv[5] = str(self.work)
        result = subprocess.run(
            argv, cwd=self.work, timeout=timeout, check=True, text=True, capture_output=True
        )
        return ToolResult(success=True, output=result.stdout)

    def supports_snapshot(self):
        return True

    def snapshot(self, *, disk_only):
        assert disk_only
        self.seq += 1
        key = f"{self.sandbox_id}-{self.seq:04d}"
        obj = self.root / "snapshots" / key
        shutil.copytree(self.work, obj)
        config_path(obj).write_text("{}")
        return Snapshot(id=key, disk_only=True)

    def destroy(self):
        if self.work.exists():
            shutil.rmtree(self.work)


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "SandboxSession", StubSession)
    return {
        "store": str(tmp_path / "btrfs"),
        "runtime_bin": "/runtime",
        "workdir": "/workspace",
        "image": str(ROOT / "deps/requests"),
        "cpus": 1,
        "memory_mb": 1024,
    }


def test_missing_snapshot_aborts(config):
    guest = sandbox.Guest(config)
    with pytest.raises(FileNotFoundError):
        guest.start("sprout-123456abcdef-0001")
    assert not guest.session.work.exists()
    with pytest.raises(ValueError):
        guest.start("../outside")


def test_guest_tool_and_fresh_restore(config, tmp_path):
    path = tmp_path / "image"
    path.mkdir()
    config["image"] = str(path)
    first = sandbox.Guest(config)
    second = sandbox.Guest(config)
    try:
        seed = first.start()
        text = "quote ' / $ and a newline\n你好"
        assert not first.call(
            {"name": "write_file", "arguments": {"path": "note", "text": text}}, None
        )["isError"]
        key = first.session.snapshot(disk_only=True).id
        assert key != seed and second.start(key) == key
        result = second.call({"name": "read_file", "arguments": {"path": "note"}}, None)
        assert result["content"][0]["text"] == text
        assert second.call({"name": "run_check", "arguments": {}}, None)["isError"]
        assert not (path / "note").exists()
    finally:
        first.close()
        second.close()


@pytest.mark.skipif(os.environ.get("BRANCHOUT_INTEGRATION") != "1", reason="real clients")
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_client_to_guest_bridge(config, tmp_path, agent, monkeypatch):
    monkeypatch.setenv("PATH", str(ROOT / "node_modules/.bin") + os.pathsep + os.environ["PATH"])
    store = tmp_path / "state"
    argv = [sys.executable, "-I", "-B", str(SCORER), "utf-8"]
    with scripted(tmp_path / "service") as (url, _):
        old = launch(
            store,
            name="base",
            podman=config,
            agent=agent,
            model="gpt-5.4" if agent == "codex" else "claude-sonnet-4-6",
            prompts=[TASK],
            api_base=url,
            check_argv=argv,
        )
        report = branch_many(
            store,
            parent="base",
            at=3,
            api_base=url,
            count=2,
            parallel=2,
            hints=[HINT, None],
            batch="new",
            grade_argv=argv + ["--exit-code"],
        )
    assert old["workspace"] is None and not any((store / "runs/base/workspace").iterdir())
    assert [r["passed"] for r in report["children"]] == [True, False]
    assert not list(Path(config["store"]).glob("sprout-*"))
    anchor = lookup(store / "runs/base", 3)[0]["disk"]
    assert anchor == load(store / "runs/new-0001/run.json")["initial"]
    assert anchor == load(store / "runs/new-0002/run.json")["initial"]


@pytest.mark.skipif(
    not os.getenv("BRANCHOUT_PODMAN_TEST"), reason="needs a configured Podman/Btrfs host"
)
def test_real_podman():
    spec = json.loads(Path(os.environ["BRANCHOUT_PODMAN_TEST"]).read_text())
    a, b = sandbox.Guest(spec), sandbox.Guest(spec)
    try:
        a.start()
        name = "branchout-" + uuid.uuid4().hex

        def write(guest, text):
            result = guest.call(
                {"name": "write_file", "arguments": {"path": name, "text": text}}, None
            )
            assert not result["isError"]

        write(a, "first")
        snap = a.session.snapshot(disk_only=True)
        b.start(snap.id)
        write(b, "second")
        for guest, expected in [(a, "first"), (b, "second")]:
            res = guest.call({"name": "read_file", "arguments": {"path": name}}, None)
            assert not res["isError"] and res["content"][0]["text"] == expected
    finally:
        a.close()
        b.close()
