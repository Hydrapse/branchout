"""Directory-backed SPROUT snapshots and append-only recovery points.

A point is published immediately BEFORE sending one model request. Each point's
prefix is a standalone JSON record so it can survive a later native-client exit.
"""

from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import threading
import uuid
from pathlib import Path

from sprout.contract.mini_history import read_prefix
from sprout.worker.checkpoint.checkpointer import Checkpointer
from sprout.worker.checkpoint.rollback import branch_checkpoints, load_checkpoints
from sprout.worker.run.journal import JournalWriter, journal_events
from sprout_sandbox import Snapshot


def encode(data):
    return (
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def atomic(path: Path, data: bytes):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.parent / (".writing-" + uuid.uuid4().hex)
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, data):
    atomic(path, encode(data))


def load(path):
    return json.loads(path.read_bytes())


def run_path(store, run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", run_id):
        raise ValueError("Use a simple run name, no paths")
    return store / "runs" / run_id


def tree_id(root):
    if not root.is_dir():
        raise FileNotFoundError(root)
    if (root / ".git").is_file():
        raise ValueError("Use an independent checkout, not a linked Git worktree")
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        rel = path.relative_to(root).as_posix()
        if stat.S_ISLNK(mode):
            value = os.readlink(path)
            if os.path.isabs(value) or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"External or absolute symlink unsupported: {rel}")
        elif stat.S_ISREG(mode):
            with path.open("rb") as f:
                value = hashlib.file_digest(f, "sha256").hexdigest()
        elif stat.S_ISDIR(mode):
            value = ""
        else:
            raise ValueError(f"Not a regular file: {rel}")
        h.update(encode([rel, mode, value]))
    return h.hexdigest()


def copy_file(src, dst):
    """Try a Linux copy-on-write extent clone, keeping separate writable inodes."""
    try:
        with open(src, "rb") as reader, open(dst, "xb") as writer:
            fcntl.ioctl(writer.fileno(), getattr(fcntl, "FICLONE", 0x40049409), reader.fileno())
    except OSError as error:
        if error.errno not in {
            errno.EXDEV,
            errno.EOPNOTSUPP,
            errno.ENOTTY,
            errno.EINVAL,
            errno.EPERM,
            errno.ENOSYS,
        }:
            raise
        return shutil.copy2(src, dst)
    shutil.copystat(src, dst)
    return dst


class DirectorySession:
    """The three methods required by the SPROUT Checkpointer for a disk-only backend."""

    def __init__(self, store, work):
        self.objects = store / "objects"
        self.objects.mkdir(exist_ok=True, parents=True)
        self.work = work

    def supports_snapshot(self):
        return True

    def swap_sandbox(self, snapshot):
        return False

    def snapshot(self, *, disk_only):
        if not disk_only:
            raise ValueError("Only disk state can be copied")
        key = tree_id(self.work)
        dest = self.objects / key
        if dest.exists():
            if tree_id(dest) != key:
                raise ValueError("Corrupt stored snapshot")
        else:
            tmp = self.objects / (".partial-" + uuid.uuid4().hex)
            try:
                shutil.copytree(self.work, tmp, symlinks=True, copy_function=copy_file)
                if tree_id(tmp) != key or tree_id(self.work) != key:
                    raise RuntimeError("Workspace changed during checkpoint")
                try:
                    tmp.rename(dest)
                except OSError:
                    if not dest.is_dir() or tree_id(dest) != key:
                        raise
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp)
        return Snapshot(id=key, disk_only=True)

    def restore(self, key):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("Invalid snapshot ID")
        if self.work.exists():
            raise FileExistsError(self.work)
        tmp = self.work.parent / (".restore-" + uuid.uuid4().hex)
        try:
            shutil.copytree(self.objects / key, tmp, symlinks=True, copy_function=copy_file)
            if tree_id(tmp) != key:
                raise ValueError("Snapshot integrity check failed")
            tmp.rename(self.work)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)


def copy_repo(repo, work, store):
    repo = repo.resolve(strict=True)
    if store.resolve().is_relative_to(repo) or repo.is_relative_to(store.resolve()):
        raise ValueError("Keep the state store and source repository in separate trees")
    key = tree_id(repo)
    shutil.copytree(repo, work, symlinks=True, copy_function=copy_file)
    if tree_id(work) != key:
        raise ValueError("Source changed during initial copy")
    return key


def tool_pairs(items, agent):
    """Reject half turns, including a parallel batch missing even one result."""
    current = {}
    closed = {}
    for row in items:
        if agent == "claude":
            blocks = row.get("content", [])
            if not isinstance(blocks, list):
                continue
        else:
            blocks = [row]
        for part in blocks:
            kind = part.get("type")
            if kind in ("tool_use", "function_call", "custom_tool_call"):
                key = part.get("id") if kind == "tool_use" else part.get("call_id")
                if not key or key in current or key in closed:
                    raise ValueError("Missing or duplicate tool call id")
                current[key] = part
            elif kind in ("tool_result", "function_call_output", "custom_tool_call_output"):
                key = part.get("tool_use_id") if kind == "tool_result" else part.get("call_id")
                if key not in current:
                    raise ValueError(f"Orphaned tool output: {key}")
                closed[key] = (current.pop(key), part)
    if current:
        raise ValueError("Pending tool calls: " + ", ".join(current))
    return closed


def lookup(directory, at):
    label = "end" if str(at) == "end" else str(int(at))
    point = load(directory / "points" / (label + ".json"))
    core = {k: v for k, v in point.items() if k != "binding"}
    if (
        sha(encode(core)) != point["binding"]
        or point["run"] != directory.name
        or str(point["at"]) != label
    ):
        raise ValueError("Checkpoint binding mismatch")
    if point.get("execution"):
        meta = load(directory / "run.json")
        if any(meta[k] != v for k, v in point["execution"].items()):
            raise ValueError("Parent execution settings changed")
    ref = {
        "path": str(directory / "prefix" / f"{label}.json"),
        "sha256": point["sha256"],
        "byte_length": point["size"],
    }
    if Path(ref["path"]).stat().st_size != point["size"]:
        raise ValueError("Immutable prefix size changed")
    prefix = json.loads(read_prefix(ref))
    journal = directory / "events.jsonl"
    events = journal_events(journal)
    records = load_checkpoints(journal, events=events)
    matching = [
        p for p in records if p.session_ckpt == point["binding"] and p.snapshot_id == point["disk"]
    ]
    if len(matching) != 1 or matching[0].reason != "captured":
        raise ValueError("Point has no matching capture in SPROUT journal")
    if point["new_calls"]:
        confirmed = branch_checkpoints(journal, events=events).get(point["step"])
        if not confirmed or confirmed.session_ckpt != point["binding"]:
            raise ValueError("SPROUT did not confirm a closed turn")
    return point, prefix


class Recorder:
    def __init__(self, store, directory, agent, guest=None):
        self.path = directory
        self.agent = agent
        self.work = directory / "workspace"
        self.guest = guest
        self.session = guest.session if guest else DirectorySession(store, self.work)
        self.cp = Checkpointer(self.session, tracker=None, disk_only=True)
        self.journal = JournalWriter(
            directory / "events.jsonl",
            run_id=directory.name,
            agent_id=agent,
            sandbox_id="podman" if guest else "directory",
        )
        self.seen = set()
        self.number = 0
        self.lock = threading.RLock()
        self.last = None
        self.active = {}
        self.completed = []
        self.previous_cut = 0
        self.error = None
        self.execution = {}

    def native(self, event):
        with self.lock:
            name = event["event"]
            if name == "begin":
                self.active = event
                save(self.path / "session.json", event)
            elif name == "complete":
                self.completed.append(event)
                self.active = {}
                self.previous_cut = self.number
            self.journal.emit("client." + name, detail=event)

    def capture(self, prefix, *, end=False):
        with self.lock:
            items = prefix.get("items", [])
            pairs = tool_pairs(items, self.agent)
            # Replayed actions have already happened in the parent. Never journal them as new calls.
            fresh = [key for key in pairs if key not in self.seen]
            if not end:
                self.number += 1
            at = "end" if end else self.number
            turn_id = f"{self.path.name}.{at}"
            for key in fresh:
                call, res = pairs[key]
                self.journal.emit(
                    "tool.started",
                    call_id=key,
                    turn_id=turn_id,
                    tool=call.get("name"),
                    args=call.get("input", call.get("arguments")),
                )
                self.journal.emit("tool.finished", call_id=key, turn_id=turn_id, observation=res)
                self.seen.add(key)
            step = len(self.journal.tool_calls())
            if fresh:
                self.journal.emit(
                    "model.turn.completed", turn_id=turn_id, step=step, call_ids=fresh
                )
            record = self.cp.after_step(step)
            # A failed capture can map to a prior disk in SPROUT. That is never a valid branchout.
            if (
                not record
                or record.reason != "captured"
                or not record.captured
                or not record.snapshot_id
            ):
                raise RuntimeError("No new, exact snapshot. Refusing to publish this point")
            if self.guest:
                from .sandbox import verify_snapshot

                verify_snapshot(self.guest.spec, record.snapshot_id)
            data = encode(prefix)
            atomic(self.path / "prefix" / f"{at}.json", data)
            point = dict(
                version=1,
                run=self.path.name,
                agent=self.agent,
                execution=copy.deepcopy(self.execution),
                at=at,
                step=step,
                disk=record.snapshot_id,
                sha256=sha(data),
                size=len(data),
                new_calls=fresh,
                last_call=next(reversed(pairs), None),
                native=copy.deepcopy(self.active),
                preceding=copy.deepcopy(self.completed[-1]) if self.completed else None,
            )
            point["binding"] = sha(encode(point))
            self.journal.emit(
                "checkpoint.captured",
                step=step,
                snapshot_id=record.snapshot_id,
                session_ckpt=point["binding"],
                turn_id=turn_id,
                reason=record.reason,
                captured=True,
                disk_only=True,
                final=end,
                at=at,
            )
            if fresh:
                valid = branch_checkpoints(self.journal.path).get(step)
                if not valid or valid.session_ckpt != point["binding"]:
                    raise RuntimeError("SPROUT rejected the cut")
            save(self.path / "points" / f"{at}.json", point)
            self.last = point
            return point

    def close(self):
        try:
            self.journal.close()
        finally:
            if self.guest:
                self.guest.close()


def points(directory):
    return [
        event
        for event in journal_events(directory / "events.jsonl")
        if event["type"] == "checkpoint.captured"
        and (directory / "points" / f"{event['at']}.json").exists()
    ]
