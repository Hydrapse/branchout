"""Audited fan-out with deterministic model responses and real client processes."""

import json
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sprout.worker.run.journal import journal_events

from .demo import SCORER, check, check_demo_repo, score
from .fanout import branch_many
from .fixture import HINT, PRELUDE, TASK, scripted
from .relay import rebase
from .runner import launch
from .state import encode, load, lookup, save, sha, tree_id


def demo_batch(store, agent, count, parallel, live_fork=False):
    store = Path(store).resolve()
    repo = Path(__file__).resolve().parents[1] / "deps" / "requests"
    check_demo_repo(repo)
    if (
        count < 1
        or parallel < 1
        or store.is_relative_to(repo)
        or (store.exists() and any(store.iterdir()))
    ):
        raise ValueError("Choose an empty store outside Requests and positive counts")
    source = tree_id(repo)
    argv = [sys.executable, "-I", "-B", str(SCORER), "utf-8"]
    ready, release = threading.Event(), threading.Event()
    parent = store / "runs" / "parent"

    def root():
        with scripted(
            store / "fixture-inputs" / "parent", (ready, release) if live_fork else None
        ) as (url, records):
            result = launch(
                store,
                name="parent",
                repo=repo,
                agent=agent,
                model="gpt-5.4" if agent == "codex" else "claude-sonnet-4-6",
                prompts=[PRELUDE, TASK],
                check_argv=argv,
                api_base=url,
                timeout=210,
                skip_docs=True,
                max_steps=12,
            )
        check(len(records) == 6, "wrong parent request count")
        return result

    started = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(root)
        try:
            if live_fork:
                for _ in range(450):
                    if ready.wait(0.1):
                        break
                    if job.done():
                        job.result()
                        break
                check(ready.is_set(), "parent did not reach point 4")
            else:
                job.result()
            before = tree_id(parent / "workspace")
            cut, prefix = lookup(parent, 4)
            if live_fork:
                check(cut["disk"] == before, "gate was late")
            with scripted(store / "fixture-inputs" / "children") as (url, requests):
                report = branch_many(
                    store,
                    parent="parent",
                    at=4,
                    count=count,
                    parallel=parallel,
                    api_base=url,
                    hints=[None if i % 2 else HINT for i in range(count)],
                    batch="branch",
                    grade_argv=argv + ["--exit-code"],
                    max_steps=8,
                )
            check(report["completed"] == count, "incomplete batch, see batches/branch/report.json")
            check(not live_fork or not job.done(), "parent finished early")
            check(tree_id(parent / "workspace") == before, "branches changed the parent")
        finally:
            release.set()
        original = job.result()
    check(
        tree_id(repo) == source and tree_id(parent / "workspace") == original["disk"],
        "source or parent changed",
    )
    check(not score(parent)["passed"], "control parent unexpectedly passed")
    key = "messages" if agent == "claude" else "input"
    seen = Counter(sha(encode(q[key])) for q in requests)
    expected = Counter()
    sessions = {original["session"]}
    spans = []
    for row in report["children"]:
        directory = store / "runs" / row["run"]
        meta = load(directory / "run.json")
        sessions.add(meta["session"])
        first, history = lookup(directory, 1)
        check(first["disk"] == meta["initial"] == cut["disk"], "wrong starting tree")
        check(
            history["items"] == rebase(prefix["items"], prefix["cwd"], meta["workspace"]),
            "wrong prefix",
        )
        events = journal_events(directory / "events.jsonl")
        calls = [e for e in events if e["type"] == "model.request"]
        expected.update(e["input_sha256"] for e in calls)
        check([e["hint_applied"] for e in calls] == [row["has_hint"], False, False], "hint leaked")
        check(sum(e["type"] == "tool.started" for e in events) == 2, "prefix tools rerun")
        check(row["passed"] == row["has_hint"], "unexpected verdict")
        value = json.loads(load(directory / "grade.json")["output"])
        check(
            sum(c["ok"] for c in value["cases"].values()) == (7 if row["has_hint"] else 2),
            "wrong case count",
        )
        check(tree_id(directory / "workspace") == row["disk"], "verifier modified workspace")
        for e in events:
            if e["type"] in ("client.started", "run.finished"):
                spans.append((e["ts"], 1 if e["type"] == "client.started" else -1))
    check(seen == expected, "upstream payloads differ from journal")
    check(sum(HINT in str(q[key]) for q in requests) == (count + 1) // 2, "wrong number of hints")
    check(len(sessions) == count + 1, "session ID reused")
    peak = active = 0
    for _, change in sorted(spans):
        active += change
        peak = max(active, peak)
    check(0 < peak <= parallel, "worker bound exceeded")
    result = dict(
        agent=agent,
        scripted_responses=True,
        point=4,
        live_fork=live_fork,
        children=count,
        peak_children=peak,
        parallel_limit=parallel,
        distinct_sessions=len(sessions),
        child_requests=len(requests),
        parent_and_source_unchanged=True,
        prefix_matches=True,
        hinted_passed=report["passed"],
        hinted_total=(count + 1) // 2,
        control_passed=0,
        control_total=count // 2,
        wall_seconds=round(time.monotonic() - started, 2),
    )
    save(store / "summary.json", result)
    return result
