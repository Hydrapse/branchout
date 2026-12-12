"""Codex App Server adapter. No hand-editing of the client's thread files."""

import itertools
import json
import subprocess
import sys


def run(job):
    models = "model_providers.branchout."
    values = {
        "model_provider": "branchout",
        "model": job["model"],
        models + "name": "Branchout relay",
        models + "base_url": job["url"] + "/v1",
        models + "wire_api": "responses",
        models + "requires_openai_auth": False,
        models + "request_max_retries": 0,
        models + "stream_max_retries": 0,
        "analytics.enabled": False,
        "web_search": "disabled",
        "mcp_servers.repo.command": job["python"],
        "mcp_servers.repo.args": [
            job["fileserver"],
            job["work"],
            json.dumps(job["check"]),
            *job.get("guestArgs", []),
        ],
        "mcp_servers.repo.required": True,
        "mcp_servers.repo.enabled": True,
    }
    if job.get("skipDocs"):
        values["project_doc_max_bytes"] = 0
    methods = ["list_files", "read_file", "replace_text", "write_file"]
    if job["check"]:
        methods.append("run_check")
    for name in methods:
        values["mcp_servers.repo.tools." + name + ".approval_mode"] = "approve"
    cmd = [job["codex"], "app-server", "--listen", "stdio://"]
    for k, v in values.items():
        cmd.extend(["-c", k + "=" + json.dumps(v, ensure_ascii=False)])
    p = subprocess.Popen(
        cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=job["work"]
    )
    seq = itertools.count(1)

    def event(name, **kw):
        print(json.dumps({"event": name, **kw}), flush=True)

    def send(**v):
        p.stdin.write(json.dumps(v) + "\n")
        p.stdin.flush()

    def wait(req=None, method=None):
        for line in p.stdout:
            msg = json.loads(line)
            if req is not None and msg.get("id") == req and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]
            if "method" in msg and "id" in msg:
                # The four repository tools have a per-tool policy on our own server.
                # No other authorization decisions are made on behalf of the caller.
                send(
                    id=msg["id"],
                    error={"code": -32601, "message": "unsupported interactive request"},
                )
                continue
            name = msg.get("method")
            if name == method and method:
                return msg["params"]
            if name == "item/completed":
                item = msg["params"]["item"]
                if item.get("type") == "agentMessage":
                    texts.append(item.get("text", ""))
            if name == "error":
                print(str(msg.get("params"))[:600], file=sys.stderr)
        raise RuntimeError("App Server exited unexpectedly")

    def rpc(name, **params):
        i = next(seq)
        send(method=name, params=params, id=i)
        return wait(req=i)

    texts = []
    try:
        rpc(
            "initialize",
            clientInfo={"name": "sprout_branchout", "title": "Branchout", "version": "0.1.0"},
        )
        send(method="initialized", params={})
        opts = dict(
            cwd=job["work"],
            approvalPolicy="never",
            sandbox="read-only",
            developerInstructions=job["instructions"],
        )
        seed = job.get("recovery") or {}
        if seed.get("lastTurnId"):
            thread = rpc(
                "thread/fork",
                threadId=seed["sessionId"],
                lastTurnId=seed["lastTurnId"],
                excludeTurns=True,
                **opts,
            )["thread"]["id"]
            if thread == seed["sessionId"]:
                raise RuntimeError("Fork returned the parent id")
            event(
                "fork",
                sessionId=thread,
                sourceSession=seed["sessionId"],
                through=seed["lastTurnId"],
            )
        else:
            thread = rpc("thread/start", **opts)["thread"]["id"]
            if seed:
                event("prefix_only", reason="inside first user turn, no completed turn to fork")
        if seed.get("partial"):
            rpc("thread/inject_items", threadId=thread, items=seed["partial"])
            event("inject", sessionId=thread, n=len(seed["partial"]))
        for index, prompt in enumerate(job["prompts"]):
            texts.clear()
            event("begin", index=index, sessionId=thread)
            returned = rpc("turn/start", threadId=thread, input=[dict(type="text", text=prompt)])
            turn = wait(method="turn/completed")["turn"]
            if turn["id"] != returned["turn"]["id"] or turn["status"] != "completed":
                raise RuntimeError(f"Codex turn failed: {turn.get('error')}")
            event(
                "complete", sessionId=thread, turnId=turn["id"], index=index, text="\n".join(texts)
            )
    finally:
        p.terminate()
        try:
            p.wait(timeout=4)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


if __name__ == "__main__":
    run(json.load(sys.stdin))
