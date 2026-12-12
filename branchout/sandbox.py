"""Optional SPROUT Podman/Btrfs backend. Only disk state crosses the boundary."""

import json
import re
import shlex
from pathlib import Path, PurePosixPath

from sprout.worker.sandbox.commands import checked
from sprout.worker.sandbox.session import SandboxSession
from sprout_sandbox.btrfs_store import config_path


def config(data):
    keys = {"store", "runtime_bin", "image", "workdir", "cpus", "memory_mb"}
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("Podman JSON keys must be " + ", ".join(sorted(keys)))
    for key in ("store", "runtime_bin", "workdir"):
        if not isinstance(data[key], str) or not PurePosixPath(data[key]).is_absolute():
            raise ValueError(f"{key} must be an absolute path")
    if not isinstance(data["image"], str) or not data["image"].strip():
        raise ValueError("Provide an OCI image with the project already present")
    if any(type(data[k]) is not int or data[k] < 1 for k in ("cpus", "memory_mb")):
        raise ValueError("Provide positive integer cpus and memory_mb")
    return data.copy()


def verify_snapshot(spec, key):
    if not re.fullmatch(r"sprout-[0-9a-f]{12}-[0-9]{4,}", key):
        raise ValueError("Invalid SPROUT snapshot ID")
    snapshot = Path(spec["store"]) / "snapshots" / key
    if not snapshot.is_dir() or not config_path(snapshot).is_file():
        raise FileNotFoundError("Missing SPROUT snapshot or image config " + key)


class Guest:
    """One fresh, offline container per run or grade, with a trusted tool bridge."""

    def __init__(self, spec):
        self.spec = config(spec)
        backend = {
            "backend": "podman",
            "podman": {
                "store": spec["store"],
                "runtime_bin": spec["runtime_bin"],
                "allow_internet": False,
            },
        }
        self.session = SandboxSession(backend=backend, quiet=True)

    def start(self, key=None):
        if key is not None:
            verify_snapshot(self.spec, key)
        shape = {"cpu": self.spec["cpus"], "memory_mb": self.spec["memory_mb"]}
        if not self.session.create(key or self.spec["image"], resources=shape):
            raise RuntimeError("SPROUT could not start Podman: " + self.session.create_error)
        command = shlex.join(
            [
                "python3",
                "-I",
                "-B",
                "-c",
                "import os,sys; os.chdir(sys.argv[1])",
                self.spec["workdir"],
            ]
        )
        checked(self.session, command, timeout=15)
        if key is not None:
            return key
        snapshot = self.session.snapshot(disk_only=True)
        if not snapshot:
            raise RuntimeError("No initial Podman snapshot")
        verify_snapshot(self.spec, snapshot.id)
        return snapshot.id

    def call(self, params, argv):
        # JSON is data, never Python or shell source. Only the registered guest tools
        # and the operator-defined check are available through this channel.
        code = (
            Path(__file__)
            .with_name("fileserver.py")
            .read_text()
            .split('if __name__ == "__main__":')[0]
        )
        code += "\nprint(json.dumps(dispatch(Path(sys.argv[1]), json.loads(sys.argv[2]),json.loads(sys.argv[3]))))"
        command = shlex.join(
            [
                "python3",
                "-I",
                "-B",
                "-c",
                code,
                self.spec["workdir"],
                json.dumps(argv),
                json.dumps(params, ensure_ascii=False),
            ]
        )
        return json.loads(checked(self.session, command, timeout=75))

    def close(self):
        self.session.destroy()


def grade_guest(spec, key, argv):
    guest = Guest(spec)
    try:
        guest.start(key)
        output = guest.call({"name": "run_check", "arguments": {}}, argv)
        if output["isError"]:
            raise RuntimeError(output["content"][0]["text"])
        return json.loads(output["content"][0]["text"])
    finally:
        guest.close()
