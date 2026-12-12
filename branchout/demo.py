"""Acceptance test for the two adapters, with no paid model calls."""

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sprout.worker.run.journal import journal_events

from .fixture import HINT, PRELUDE, TASK, scripted
from .relay import rebase
from .runner import CONTROL, launch
from .state import load, lookup, points, save, tool_pairs, tree_id

SCORER = Path(__file__).resolve().parents[1] / "examples" / "score_requests.py"


def check(value, what):
    if not value:
        raise AssertionError(what)


def score(directory, pytest=False):
    workspace = directory / "workspace"
    result = json.loads(
        subprocess.check_output(
            [sys.executable, "-I", "-B", str(SCORER), "utf-8"], text=True, cwd=workspace, timeout=20
        )
    )
    if pytest:
        tests = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-o",
                "addopts=",
                "tests/test_utils.py",
                "-k",
                "TestSuperLen",
                "-rs",
                "--tb=short",
            ],
            timeout=50,
            cwd=workspace,
            env=dict(
                PATH=os.environ["PATH"],
                HOME=str(directory),
                PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                LANG="C.UTF-8",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        (directory / "pytest.txt").write_text(tests.stdout)
        check(tests.returncode == 0, tests.stdout[-700:])
        result["upstream"] = tests.stdout.strip().splitlines()[-1]
    save(directory / "score.json", result)
    return result


def exercise(store, repo, agent, live):
    m = "gpt-5.4" if agent == "codex" else "claude-sonnet-4-6"
    key = "messages" if agent == "claude" else "input"

    def path(suffix):
        return store / "runs" / (agent + "-" + suffix)

    def invoke(suffix, *, gate=None, **kw):
        name = agent + "-" + suffix
        with scripted(store / "fixture-inputs" / name, gate) as (api, requests):
            result = launch(
                store, name=name, api_base=api, timeout=125, max_steps=12, skip_docs=True, **kw
            )
        check(result["requests"] == len(requests), "unexpected model call count")
        return requests, result

    parent = agent + "-bad"

    def bad(gate=None):
        return invoke(
            "bad",
            gate=gate,
            repo=repo,
            agent=agent,
            model=m,
            prompts=[PRELUDE, TASK],
            check_argv=[sys.executable, "-I", "-B", str(SCORER), "utf-8"],
        )

    def fork():
        return invoke("fix", parent=parent, at=4, hint=HINT)

    if live:
        gate = threading.Event(), threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(bad, gate)
            try:
                for _ in range(450):
                    if gate[0].wait(0.1):
                        break
                    if job.done():
                        job.result()
                check(gate[0].is_set(), "no live point")
                during = tree_id(path("bad") / "workspace")
                repaired, good = fork()
                check(
                    not job.done() and tree_id(path("bad") / "workspace") == during,
                    "live parent changed",
                )
            finally:
                gate[1].set()
            original, old = job.result()
    else:
        original, old = bad()
        repaired, good = fork()
    check(len(original) == 6 and len(repaired) == 3, "unexpected trajectory")
    parent_snapshot = tree_id(path("bad") / "workspace")
    first = score(path("bad"))
    second = score(path("fix"), True)
    check(not first["passed"] and len(first["cases"]) == 7, "parent should fail length assertions")
    check(second["passed"], "repair should pass all byte and stream cases")
    check(
        "exit_code" in str(repaired[-1][key]) and "nonascii" in str(repaired[-1][key]),
        "missing real operator check output",
    )
    before = original[3][key]
    rebased = rebase(before, old["workspace"], good["workspace"])
    check(HINT not in str(rebased) and "utf-16" not in str(rebased), "bad suffix in source cut")
    check([HINT in str(q[key]) for q in repaired] == [True, False, False], "hint lifetime")
    check(
        all("utf-16" not in str(q[key]) and CONTROL not in str(q[key]) for q in repaired),
        "stale suffix or control prompt",
    )
    check("wire-helper-724" in str(repaired[0][key]), "missing observation")
    observed = json.loads(json.dumps(repaired[0][key]))
    if agent == "claude":
        added = observed[-1]["content"].pop()
        check(added["text"] == HINT, "bad hint")
    else:
        added = observed.pop()
        check(added["content"][0]["text"] == HINT, "bad hint")
    check(observed == rebased, "upstream model saw the wrong prefix")
    anchor, history = lookup(path("bad"), 4)
    check(
        lookup(path("fix"), 1)[0]["disk"] == anchor["disk"] == good["initial"],
        "wrong initial snapshot",
    )
    check(
        (store / "objects" / anchor["disk"] / "requests/_wire.py").is_file(),
        "missing untracked file",
    )
    check(len(tool_pairs(history["items"], agent)) == 2, "missing closed tool pairs")
    check(old["session"] != good["session"], "parent session reused")
    events = journal_events(path("fix") / "events.jsonl")
    kinds = [e["type"] for e in events]
    check("client.fork" in kinds, "native fork missing")
    if agent == "codex":
        check("client.inject" in kinds, "Codex tool replay missing")
    check(kinds.count("tool.started") == 2, "a prefix action was rerun")
    check(any(e["type"] == "model.turn.completed" for e in events), "SPROUT turn missing")
    # A no-hint branch receives the exact same cut and should fail independently.
    sibling, sib = invoke("control", parent=parent, at=4)
    check(
        sib["initial"] == anchor["disk"] and not score(path("control"))["passed"],
        "control should fail",
    )
    check(all(HINT not in str(r[key]) for r in sibling), "hint leaked to sibling")
    # Exercise a branch of a branch and a new user turn after final completion.
    nested, nest = invoke("nested", parent=agent + "-fix", at=2)
    check(len(nested) == 2 and score(path("nested"))["passed"], "nested branch failed")
    check(all(HINT not in str(r[key]) for r in nested), "hint persisted in re-fork")
    follow, final = invoke(
        "follow", parent=agent + "-fix", at="end", prompts=["FOLLOWUP_AFTER_END"]
    )
    check(
        len(follow) == 1 and "FINISHED" in str(follow[0][key]) and "FOLLOWUP_OK" in final["output"],
        "lost thread end",
    )
    check(
        HINT not in str(follow[0][key]) and CONTROL not in str(follow[0][key]),
        "internal prompt leaked",
    )
    check(
        tree_id(path("bad") / "workspace") == parent_snapshot == old["disk"], "parent was modified"
    )
    check(tree_id(path("fix") / "workspace") == good["disk"], "sibling modified the repair")
    summaries = {}
    for name in ("bad", "fix", "control", "nested", "follow"):
        d = path(name)
        run = load(d / "run.json")
        ids = points(d)
        check(len(ids) == run["requests"] + 1, "missing checkpoints")
        for row in ids:
            cp, record = lookup(d, row["at"])
            check(tree_id(store / "objects" / cp["disk"]) == cp["disk"], "corrupt stored copy")
        summaries[name] = dict(
            model_requests=run["requests"], snapshots=len(ids), status=run["status"]
        )
    return dict(
        agent=agent,
        live_fork=live,
        independent_sessions=True,
        native_fork=True,
        checkpoint=anchor["disk"],
        prefix_matches=True,
        hint_visibility=[True, False, False],
        parent_nonascii=first["cases"]["nonascii"]["actual"],
        fixed_nonascii=second["cases"]["nonascii"]["actual"],
        checks_passed=len(second["cases"]),
        requests_pytest=second["upstream"],
        child_pass=True,
        parent_pass=False,
        sibling_pass=False,
        grandchild_pass=True,
        followup_pass=True,
        runs=summaries,
    )


def check_demo_repo(repo):
    repo = repo.resolve()
    if (
        subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        != "147c8511ddbfa5e8f71bbf5c18ede0c4ceb3bba4"
    ):
        raise ValueError("Demo needs the pinned Requests checkout")
    if subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"]):
        raise ValueError("Demo checkout has changes")
    return repo


def demo(store, repo, agent="both", live_fork=False):
    repo = check_demo_repo(repo)
    before = tree_id(repo)
    if store.is_relative_to(repo) or (store.exists() and any(store.iterdir())):
        raise ValueError("Choose an empty demo store outside the source repository")
    agents = ["claude", "codex"] if agent == "both" else [agent]
    rows = [exercise(store, repo, a, live_fork) for a in agents]
    check(tree_id(repo) == before, "source changed")
    result = {"scripted_responses": True, "source_unchanged": True, "clients": rows}
    save(store / "report.json", result)
    return result
