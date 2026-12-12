"""Shell entry point for the standalone SPROUT client adapters."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from sprout.worker.run.journal import journal_events

from .runner import launch
from .state import load, lookup, points, run_path, tree_id


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parse(argv=None):
    root = argparse.ArgumentParser(
        prog="branchout", description="Checkpoint and fork Claude Code or Codex."
    )
    modes = root.add_subparsers(dest="mode", required=True)
    queue = modes.add_parser("queue", help="Submit branches of an existing native SPROUT job")
    queue.add_argument("--url", required=True)
    queue.add_argument("--from", dest="parent", required=True)
    queue.add_argument("--point-id", required=True)
    queue.add_argument("--id", dest="batch", required=True)
    queue.add_argument("--count", type=int, required=True)
    queue.add_argument("--hint", action="append", dest="hints")
    harbor = modes.add_parser(
        "harbor-info", help="Read a Harbor task using SPROUT, without running it"
    )
    harbor.add_argument("task_dir", type=Path)

    def mode(name, help):
        p = modes.add_parser(name, help=help)
        p.add_argument(
            "--store", required=True, type=Path, help="Private state directory, outside the project"
        )
        return p

    new = mode("start", "Create and run an independent repository copy")
    source = new.add_mutually_exclusive_group(required=True)
    source.add_argument("--repo", type=Path)
    source.add_argument(
        "--podman-config", type=Path, help="Experimental SPROUT Podman JSON configuration"
    )
    new.add_argument("--agent", choices=["claude", "codex"], required=True)
    new.add_argument("--model", required=True)
    new.add_argument(
        "--check-argv",
        type=json.loads,
        help="Optional trusted project check as a JSON argv list, inherited by branches",
    )
    new.add_argument(
        "--skip-docs",
        action="store_true",
        help="Codex only, turn off project instructions in the test checkout",
    )
    fork = mode("fork", "Continue a completed session or replace a decision")
    fork.add_argument("--from", dest="parent", required=True)
    fork.add_argument(
        "--at", required=True, help="Request number (before generation), or end (new user turn)"
    )
    fork.add_argument("--hint", help="Hint visible to the first model request in this branch only")
    for p in (new, fork):
        p.add_argument("--id", dest="name")
        p.add_argument(
            "--prompt",
            dest="prompts",
            action="append",
            required=p is new,
            help="Repeat for distinct user turns. On fork, use only with --at end",
        )
        p.add_argument(
            "--api-base", required=True, help="Anthropic Messages or OpenAI Responses provider base"
        )
        p.add_argument("--key-env", help="Name of environment variable used by the relay only")
        p.add_argument("--timeout", type=int, default=300)
        p.add_argument("--max-steps", type=int, default=40)
    batch = mode("batch", "Run bounded parallel branches from one model request")
    batch.add_argument("--from", dest="parent", required=True)
    batch.add_argument("--at", type=int, required=True)
    batch.add_argument("--id", dest="batch")
    batch.add_argument("--wait", type=float, default=0, help="Seconds to wait for publication")
    batch.add_argument("--api-base", required=True)
    batch.add_argument("--key-env")
    batch.add_argument(
        "--hint",
        dest="hints",
        action="append",
        help="One shared hint or one per child, empty for control",
    )
    batch.add_argument("--timeout", type=int, default=300)
    batch.add_argument("--max-steps", type=int, default=40)
    batch.add_argument(
        "--grade-argv", type=json.loads, help="Trusted JSON argv to grade a disposable final copy"
    )
    many = mode("demo-batch", "Branch a scripted parent and verify every child")
    many.add_argument("--agent", choices=["codex", "claude"], required=True)
    many.add_argument("--live-fork", action="store_true")
    for p in (batch, many):
        p.add_argument("--count", type=int, required=True)
        p.add_argument("--parallel", type=int, default=2)
    mode("list", "Show runs and their status")
    inspect = mode("points", "List committed model boundaries and snapshot IDs")
    inspect.add_argument("run")
    verify = mode("verify", "Check saved history, journal bindings and snapshot digests")
    verify.add_argument("run")
    trace = mode(
        "trace", "Export a trajectory as JSON, optionally including the model-visible prefix"
    )
    trace.add_argument("run")
    trace.add_argument("--at", help="Specific model request number or end")
    demo = mode("demo", "Offline scripted model with real clients, tools and Requests tests")
    demo.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1] / "deps" / "requests"
    )
    demo.add_argument("--agent", choices=["claude", "codex", "both"], default="both")
    demo.add_argument(
        "--live-fork",
        action="store_true",
        help="Fork a published checkpoint before the parent finishes",
    )
    return vars(root.parse_args(argv))


def main(argv=None):
    os.umask(0o077)
    cfg = parse(argv)
    mode = cfg.pop("mode")
    if mode == "queue":
        from .runstore import enqueue

        show(enqueue(**cfg))
        return
    if mode == "harbor-info":
        from .runstore import harbor_info

        show(harbor_info(**cfg))
        return
    store = cfg["store"] = cfg["store"].resolve()
    if mode == "batch":
        from .fanout import branch_many

        report = branch_many(**cfg)
        show(report)
        if report["status"] != "completed":
            sys.exit(2)
        return
    if mode == "demo-batch":
        from .batch_demo import demo_batch

        show(demo_batch(**cfg))
        return
    if mode in ("start", "fork"):
        path = cfg.pop("podman_config", None)
        if path is not None:
            cfg["podman"] = load(path)
        show(launch(**cfg))
        return
    if mode == "demo":
        from .demo import demo

        show(demo(**cfg))
        return
    if mode == "list":
        show(
            [
                {k: run.get(k) for k in ["run", "agent", "parent", "at", "status", "requests"]}
                for run in (load(x) for x in sorted((store / "runs").glob("*/run.json")))
            ]
        )
        return
    directory = run_path(store, cfg["run"])
    info = load(directory / "run.json")
    if mode == "trace":
        if cfg["at"] is None:
            show(dict(run=info, events=journal_events(directory / "events.jsonl")))
        else:
            point, context = lookup(directory, cfg["at"])
            show(
                dict(
                    point=point,
                    context=context,
                    one_turn_hint=info["hint"] if str(cfg["at"]) == "1" else None,
                )
            )
        return
    output = []
    if mode == "verify":
        recorded = {str(e["at"]) for e in points(directory)}
        expected = {str(x) for x in range(1, info.get("requests", 0) + 1)} | {"end"}
        if info["status"] == "completed" and expected != recorded:
            raise ValueError("Missing or unexpected points")
    for event in points(directory):
        point, prefix = lookup(directory, event["at"])
        if mode == "verify":
            if point["execution"].get("podman"):
                from .sandbox import verify_snapshot

                verify_snapshot(point["execution"]["podman"], point["disk"])
            elif tree_id(store / "objects" / point["disk"]) != point["disk"]:
                raise ValueError("Damaged snapshot")
        output.append(
            dict(
                at=point["at"],
                tools_completed_here=point["new_calls"],
                disk=point["disk"],
                prefix_entries=len(prefix["items"]),
            )
        )
    show(output if mode == "points" else dict(run=info["run"], verified=len(output)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
