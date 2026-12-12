"""Opt-in integration of the public CLI, first-turn recovery and both API formats."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from branchout.fixture import HINT, TASK, scripted

HERE = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(
    os.environ.get("BRANCHOUT_INTEGRATION") != "1",
    reason="set BRANCHOUT_INTEGRATION=1 to run official clients",
)
@pytest.mark.parametrize("agent,model", [("claude", "claude-sonnet-4-6"), ("codex", "gpt-5.4")])
def test_cli_inside_first_user_turn(tmp_path, agent, model):
    root = tmp_path / "state"

    def cli(cmd, *args):
        proc = subprocess.run(
            [str(HERE / "branchout.sh"), cmd, "--store", str(root), *args],
            text=True,
            capture_output=True,
            timeout=75,
        )
        assert proc.returncode == 0, proc.stderr[-700:]
        return json.loads(proc.stdout)

    with scripted(tmp_path / "parent") as (base, orig):
        result = cli(
            "start",
            "--api-base",
            base,
            "--repo",
            str(HERE / "deps" / "requests"),
            "--skip-docs",
            "--agent",
            agent,
            "--model",
            model,
            "--prompt",
            TASK,
            "--id",
            "old",
        )
    assert len(orig) == 5
    cuts = cli("points", "old")
    assert len(cuts[2]["tools_completed_here"]) == 1
    with scripted(tmp_path / "branch") as (base, branch):
        good = cli(
            "fork", "--api-base", base, "--from", "old", "--at", "3", "--hint", HINT, "--id", "new"
        )
    assert good["initial"] == cuts[2]["disk"]
    assert result["session"] != good["session"]
    assert [HINT in str(x) for x in branch] == [True, False, False]
    assert all("utf-16" not in str(x) for x in branch)
    assert (
        "utf-8"
        in (Path(good["workspace"]) / "requests" / "utils.py")
        .read_text()
        .split("def super_len(o):", 1)[1][:110]
    )
    assert cli("verify", "new")["verified"] == 4
    assert len(cli("list")) == 2
    assert cli("trace", "new", "--at", "1")["one_turn_hint"] == HINT
    assert cli("trace", "new")["run"]["status"] == "completed"
