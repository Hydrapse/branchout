"""Small workspace-only MCP server over stdio. Intended for a private, trusted checkout."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


def schema(name, description, **args):
    return dict(
        name=name,
        description=description,
        inputSchema=dict(
            type="object",
            properties={k: {"type": "string", "description": v} for k, v in args.items()},
            required=list(args),
            additionalProperties=False,
        ),
        annotations={"readOnlyHint": name in ("read_file", "list_files"), "openWorldHint": False},
    )


TOOLS = [
    schema("read_file", "Read a UTF-8 text file in this workspace.", path="Relative file path"),
    schema(
        "list_files",
        "List direct children in this workspace.",
        path="Relative folder, use . for root",
    ),
    schema(
        "write_file",
        "Create or replace a UTF-8 text file in this workspace.",
        path="Relative file path",
        text="Full new file contents",
    ),
    schema(
        "replace_text",
        "Replace exactly one occurrence in a UTF-8 file.",
        path="Relative file path",
        old="Nonempty exact original",
        new="Replacement",
    ),
]


def inside(root: Path, name: str) -> Path:
    root = root.resolve()
    if not name or Path(name).is_absolute() or any(x in ("..", ".git") for x in Path(name).parts):
        raise ValueError("expected a relative workspace path")
    p = root / name
    if (
        p.is_symlink()
        or not p.resolve().is_relative_to(root)
        or ".git" in p.resolve().relative_to(root).parts
    ):
        raise ValueError("path outside project or symlink")
    return p


def perform(root: Path, name: str, args: dict) -> str:
    path = inside(root, args["path"])
    if name == "list_files":
        return "\n".join(
            sorted(x.name + ("/" if x.is_dir() else "") for x in path.iterdir() if x.name != ".git")
        )[:64000]
    if name == "read_file":
        with path.open("r", encoding="utf-8", newline="") as f:
            return f.read(64000)
    if name == "write_file":
        text = args["text"]
    elif name == "replace_text":
        text = path.read_bytes().decode()
        if not args["old"] or text.count(args["old"]) != 1:
            raise ValueError("expected exactly one match")
        text = text.replace(args["old"], args["new"], 1)
    else:
        raise ValueError("unknown tool")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".branchout-" + uuid.uuid4().hex)
    try:
        tmp.write_bytes(text.encode())
        if path.is_file():
            tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return f"Saved {args['path']} ({len(text.encode())} bytes)"


def run_check(root, argv, args):
    """One operator-defined command. The client cannot supply or edit its argv."""
    if not argv or args:
        raise ValueError("No check configured or unexpected arguments")
    with tempfile.TemporaryFile() as output:
        env = dict(
            LANG="C.UTF-8",
            PATH=os.environ["PATH"],
            PYTHONDONTWRITEBYTECODE="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        )
        proc = subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise ValueError("Check exceeded 60s") from None
        output.seek(0)
        text = output.read(32001).decode(errors="replace")
    return json.dumps(
        {"exit_code": rc, "output": text[:32000], "truncated": len(text) > 32000},
        ensure_ascii=False,
    )


def dispatch(root, check, params):
    try:
        args = params.get("arguments", {})
        if params["name"] == "run_check":
            content = run_check(root, check, args)
        else:
            content = perform(root, params["name"], args)
        error = False
    except (KeyError, ValueError, TypeError, OSError) as e:
        content = str(e)
        error = True
    return {"content": [{"type": "text", "text": content}], "isError": error}


def guest_tool(url, params):
    from urllib.request import ProxyHandler, Request, build_opener

    client = build_opener(ProxyHandler({}))
    req = Request(
        url, data=json.dumps(params).encode(), headers={"Content-Type": "application/json"}
    )
    with client.open(req, timeout=145) as reply:
        return json.load(reply)


def serve(root: Path, check=None, guest_url=None):
    tools = TOOLS + (
        [schema("run_check", "Run the operator-configured check in this copy. No arguments.")]
        if check
        else []
    )
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method, params = msg["method"], msg.get("params", {})
        response = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            result = dict(
                protocolVersion=params["protocolVersion"],
                capabilities={"tools": {}},
                serverInfo=dict(name="branchout-files", version="1.0"),
            )
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            result = guest_tool(guest_url, params) if guest_url else dispatch(root, check, params)
        elif method in ["resources/list", "resources/templates/list", "prompts/list"]:
            result = {("resourceTemplates" if "templates" in method else method.split("/")[0]): []}
        else:
            response["error"] = dict(code=-32601, message="Unknown method")
            result = None
        if result is not None:
            response["result"] = result
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    serve(
        Path(sys.argv[1]).resolve(strict=True),
        json.loads(sys.argv[2]) if len(sys.argv) > 2 else None,
        sys.argv[3] if len(sys.argv) > 3 else None,
    )
