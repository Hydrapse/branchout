"""Bounded fan-out from one published, verified model boundary."""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .fileserver import run_check
from .runner import launch
from .state import DirectorySession, load, lookup, run_path, save


def hint_list(count: int, hints=None) -> list[str | None]:
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive integer")
    if isinstance(hints, (str, bytes)):
        raise ValueError("Pass a sequence of hints, not a single string")
    values = list(hints or [None])
    if len(values) not in (1, count):
        raise ValueError("Give one shared hint or exactly one per child")
    if not all(x is None or isinstance(x, str) for x in values):
        raise ValueError("Hints must be strings or None")
    return [(x if x and x.strip() else None) for x in values] * (count if len(values) == 1 else 1)


def wait_for_point(store, parent, at, wait=0):
    """Wait only for publication. A missing prefix or a bad binding must never be retried."""
    directory = run_path(Path(store), parent)
    if str(at) == "end" or not str(at).isascii() or not str(at).isdigit() or int(at) < 1:
        raise ValueError("Batch branching needs a positive request number")
    if not 0 <= wait < float("inf"):
        raise ValueError("wait must be finite and nonnegative")
    at = int(at)
    deadline = time.monotonic() + wait
    while not (directory / "points" / f"{at}.json").is_file():
        state = directory / "run.json"
        if state.is_file() and load(state)["status"] != "running":
            if (directory / "points" / f"{at}.json").is_file():
                break
            raise ValueError(f"{parent} ended without publishing point {at}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Point {parent} #{at} is not published")
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    return lookup(directory, at)[0]


def grade_copy(store, run, argv):
    """Run a trusted exit-code verifier on a disposable restoration, never on a training prefix."""
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
        raise ValueError("Expected a fixed, nonempty JSON argv list")
    src = run_path(store, run)
    final, _ = lookup(src, "end")
    if final["execution"].get("podman"):
        from .sandbox import grade_guest

        result = grade_guest(final["execution"]["podman"], final["disk"], argv)
    else:
        with tempfile.TemporaryDirectory(prefix="grade-", dir=src) as tmp:
            work = Path(tmp) / "workspace"
            DirectorySession(store, work).restore(final["disk"])
            result = json.loads(run_check(work, argv, {}))
    result["passed"] = result["exit_code"] == 0
    result["disk"] = final["disk"]
    save(src / "grade.json", result)
    return result["passed"]


def branch_many(
    store,
    *,
    parent,
    at,
    count,
    api_base,
    parallel=2,
    hints=None,
    batch=None,
    wait=0,
    key_env=None,
    timeout=300,
    max_steps=40,
    grade_argv=None,
):
    """Run N local children, retaining each outcome even if another child fails.

    Returns a JSON-ready batch report in input order. A completed child can fail its verifier.
    Child IDs and manifests are never overwritten by a repeated batch name.
    """
    store = Path(store).resolve()
    if type(parallel) is not int or parallel < 1 or timeout <= 0 or max_steps <= 0:
        raise ValueError("parallel, timeout and max_steps must be positive")
    if not api_base:
        raise ValueError("An explicit model endpoint is required")
    if grade_argv is not None and (
        not isinstance(grade_argv, list)
        or not grade_argv
        or not all(isinstance(x, str) and x for x in grade_argv)
    ):
        raise ValueError("Invalid verifier argv")
    hints = hint_list(count, hints)
    point = wait_for_point(store, parent, at, wait)
    batch = batch or "b-" + uuid.uuid4().hex[:12]
    run_path(store, batch)
    names = [f"{batch}-{i + 1:04d}" for i in range(count)]
    for name in names:
        if run_path(store, name).exists():
            raise FileExistsError(f"Run ID already taken: {name}")
    out = store / "batches" / batch
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    rows = [
        dict(run=name, status="pending", has_hint=bool(hints[i]), passed=None)
        for i, name in enumerate(names)
    ]
    report = dict(
        batch=batch,
        parent=parent,
        at=point["at"],
        binding=point["binding"],
        disk=point["disk"],
        count=count,
        parallel=min(parallel, count),
        children=rows,
        status="running",
    )
    save(out / "report.json", report)

    def one(i):
        name = names[i]
        row = rows[i].copy()
        started = time.monotonic()
        try:
            child = launch(
                store,
                name=name,
                parent=parent,
                at=point["at"],
                hint=hints[i],
                api_base=api_base,
                key_env=key_env,
                timeout=timeout,
                max_steps=max_steps,
                expected_binding=point["binding"],
            )
            if child["initial"] != point["disk"]:
                raise RuntimeError("Child started from the wrong snapshot")
            row.update(status="completed", requests=child["requests"], disk=child["disk"])
            if grade_argv is not None:
                row["passed"] = grade_copy(store, name, grade_argv)
        except Exception as exc:
            status = "grade_error" if row["status"] == "completed" else "failed"
            row.update(status=status, error=type(exc).__name__)
            save(out / (name + ".error.json"), dict(error=str(exc)))
        row["wall_seconds"] = round(time.monotonic() - started, 3)
        return row

    with ThreadPoolExecutor(max_workers=min(count, parallel)) as pool:
        pending = {pool.submit(one, i): i for i in range(count)}
        try:
            for future in as_completed(pending):
                rows[pending[future]] = future.result()
                save(out / "report.json", report)
        except BaseException:
            for job in pending:
                job.cancel()
            report["status"] = "interrupted"
            save(out / "report.json", report)
            raise
    report["completed"] = sum(r["status"] == "completed" for r in rows)
    report["graded"] = sum(r["passed"] is not None for r in rows)
    report["passed"] = sum(r["passed"] is True for r in rows)
    report["status"] = "completed" if report["completed"] == count else "incomplete"
    save(out / "report.json", report)
    return report
