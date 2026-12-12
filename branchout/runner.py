"""Run isolated clients. A branch is a new process, new ID and new repository."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from .relay import Boundary, rebase, relay
from .state import Recorder, copy_repo, load, lookup, run_path, save

HERE = Path(__file__).resolve().parent
RULES = (
    "Only use the repo MCP tools read_file, list_files, write_file and replace_text. "
    "All filenames must be relative to this workspace. Do not run commands or delegate. "
    "Read relevant files before editing. Work only on the requested task."
)
CONTROL = "Continue after the last completed tool response. Do not repeat completed work."


def recovery(parent, point, prefix, agent, work):
    end = point["at"] == "end"
    previous = point["preceding"]
    active = point["native"] or previous or {}
    if not active and (parent / "session.json").exists():
        active = load(parent / "session.json")
    seed = {
        "dir": str(parent / "workspace"),
        "sessionId": active.get("sessionId"),
        "lastCall": point["last_call"],
        "atEnd": end,
    }
    if agent == "codex":
        if previous:
            seed.update(lastTurnId=previous["turnId"], sessionId=previous["sessionId"])
        if not end:
            items = prefix["items"]
            # A Codex turn spans multiple tools. Fork previous completed turns
            # natively, then add just the currently unfinished user turn.
            start = next(
                (i for i in reversed(range(len(items))) if items[i].get("role") == "user"),
                len(items),
            )
            seed["partial"] = rebase(items[start:], prefix["cwd"], str(work))
    return seed


def run_client(job, store, rec, timeout):
    agent = rec.agent
    home = store / "clients" / agent
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config"
    config.mkdir(exist_ok=True)
    env = dict(
        HOME=str(home),
        PATH=os.environ["PATH"],
        LANG="C.UTF-8",
        NO_PROXY="127.0.0.1,localhost",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
    )
    if agent == "claude":
        env["CLAUDE_CONFIG_DIR"] = str(config)
        cmd = ["node", str(HERE / "claude.mjs")]
    else:
        env["CODEX_HOME"] = str(config)
        cmd = [sys.executable, "-u", str(HERE / "codex.py")]
    log = rec.path / "client.log"
    with log.open("w") as err:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            cwd=rec.work,
            text=True,
            env=env,
            start_new_session=True,
        )
        rec.journal.emit("client.started", pid=proc.pid)
        failure = []

        def consume():
            try:
                for line in proc.stdout:
                    event = json.loads(line)
                    rec.native(event)
            except Exception as exc:
                failure.append(exc)
                if proc.poll() is None:
                    proc.terminate()

        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        try:
            proc.stdin.write(json.dumps(job))
            proc.stdin.close()
            code = proc.wait(timeout=timeout)
        finally:
            # These processes have their own group. Never signal any other client.
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            reader.join(timeout=4)
            proc.stdout.close()
    if rec.error:
        raise RuntimeError(rec.error)
    if failure:
        raise failure[0]
    if reader.is_alive() or code != 0 or len(rec.completed) != len(job["prompts"]):
        raise RuntimeError(f"{agent} client failed (exit {code}). See {log}")
    return rec.completed[-1]


def launch(
    store,
    *,
    name=None,
    agent=None,
    repo=None,
    model=None,
    prompts=None,
    api_base=None,
    key_env=None,
    parent=None,
    at=None,
    hint=None,
    timeout=240,
    max_steps=40,
    skip_docs=False,
    codex="codex",
    check_argv=None,
    expected_binding=None,
    podman=None,
):
    store = Path(store).resolve()
    name = name or uuid.uuid4().hex[:12]
    directory = run_path(store, name)
    point = prefix = seed = None
    prompts = list(prompts or [])
    if timeout <= 0 or max_steps <= 0:
        raise ValueError("Timeout and model request budget must be positive")
    if parent:
        if repo is not None or podman is not None:
            raise ValueError("A fork inherits its storage backend")
        src = run_path(store, parent)
        meta = load(src / "run.json")
        agent, model = meta["agent"], meta["model"]
        skip_docs = meta["skip_docs"]
        check_argv = meta.get("check_argv")
        podman = meta.get("podman")
        point, prefix = lookup(src, at)
        if expected_binding is not None and point["binding"] != expected_binding:
            raise ValueError("Batch checkpoint changed")
        if point["agent"] != agent:
            raise ValueError("Agent mismatch")
        if point["at"] != "end":
            if prompts:
                raise ValueError("Use --hint at a decision point, --prompt at end")
            prompts = [CONTROL]
            seed = prefix
        elif not prompts:
            raise ValueError("At end, provide the next user prompt")
        else:
            seed = prefix
    else:
        if (
            (repo is None) == (podman is None)
            or not prompts
            or agent not in ("claude", "codex")
            or not model
        ):
            raise ValueError(
                "A start requires agent, model, prompt and either repo or podman config"
            )
        if repo is not None and store.is_relative_to(Path(repo).resolve()):
            raise ValueError("Store must be outside the source repository")
    guest = None
    if podman is not None:
        from .sandbox import Guest

        guest = Guest(podman)
        skip_docs = True
    if check_argv is not None and (
        not isinstance(check_argv, list)
        or not check_argv
        or not all(isinstance(x, str) and x for x in check_argv)
    ):
        raise ValueError("Check must be a non-empty JSON list of argument strings")
    if not api_base:
        raise ValueError("Specify --api-base on each run")
    if not all(p.strip() for p in prompts):
        raise ValueError("Empty user prompt")
    info = dict(
        run=name,
        agent=agent,
        model=model,
        prompts=prompts,
        parent=parent,
        at=at,
        skip_docs=skip_docs,
        podman=podman,
        status="running",
        check_argv=check_argv,
        hint=hint,
    )
    execution = {k: info[k] for k in ("agent", "model", "skip_docs", "check_argv", "podman")}
    if point and point.get("execution") != execution:
        raise ValueError("Parent execution settings changed")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    rec = Recorder(store, directory, agent, guest)
    rec.execution = execution
    save(directory / "run.json", info)
    try:
        if guest:
            rec.work.mkdir()
            initial = guest.start(point["disk"] if point else None)
            rec.journal.emit("guest.started", container=guest.session.sandbox_id)
        elif point:
            rec.session.restore(point["disk"])
            initial = point["disk"]
        else:
            initial = copy_repo(Path(repo), rec.work, store)
        if point:
            restore = recovery(src, point, prefix, agent, rec.work)
            rec.journal.emit(
                "branch.restored", source=parent, point=point["binding"], snapshot_id=initial
            )
        else:
            restore = None
        rec.journal.emit("run.started", agent=agent, initial=initial, model=model)
        info["initial"] = initial
        save(directory / "run.json", info)
        gateway = Boundary(rec, seed=seed, hint=hint, max_steps=max_steps)
        with relay(gateway, api_base, key_env) as url:
            job = dict(
                work=str(rec.work),
                model=model,
                instructions=RULES
                + (" Use run_check after editing to see the project check." if check_argv else ""),
                check=check_argv,
                python=sys.executable,
                fileserver=str(HERE / "fileserver.py"),
                guestArgs=[url + "/repo"] if guest else [],
                maxSteps=max_steps,
                url=url,
                prompts=prompts,
                recovery=restore,
                skipDocs=skip_docs,
                codex=codex,
            )
            result = run_client(job, store, rec, timeout)
        if not gateway.latest:
            raise RuntimeError("No model requests reached the gateway")
        # A new prompt at "end" uses the native fully completed session.
        final = rec.capture({**gateway.latest, "native_completion": result}, end=True)
        info.update(
            status="completed",
            session=result["sessionId"],
            output=result.get("text", ""),
            requests=rec.number,
            disk=final["disk"],
            workspace=str(rec.work) if not guest else None,
        )
        rec.journal.emit("run.finished", status="completed", requests=rec.number)
        return info
    except BaseException as exc:
        info.update(status="failed", error=str(exc))
        rec.journal.emit("run.finished", status="failed", error=str(exc))
        raise
    finally:
        rec.close()
        save(directory / "run.json", info)
