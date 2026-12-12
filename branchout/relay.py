"""Single-run model boundary for the official Claude and Codex clients.

The wire prefix is authoritative for a within-turn retry. Client-native history
is kept for continuing the session and tools, but may include synthetic messages.
Only a request's first, unconditioned version can become a checkpoint.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

from .state import encode, sha, tool_pairs


def rebase(obj, old, new):
    if isinstance(obj, list):
        return [rebase(x, old, new) for x in obj]
    if isinstance(obj, dict):
        return {k: rebase(v, old, new) for k, v in obj.items()}
    if isinstance(obj, str) and old:
        return obj.replace(old, new)
    return obj


def tools_of(body):
    return sorted(
        (
            t.get("type", ""),
            t.get("name", ""),
            tuple(sorted(s.get("name", "") for s in t.get("tools", []))),
        )
        for t in body.get("tools", [])
    )


def conditioned(payload, key, hint):
    current = copy.deepcopy(payload)
    if hint:
        if key == "messages":
            last = current[key][-1]
            block = {"type": "text", "text": hint}
            if last["role"] == "user":
                if isinstance(last["content"], str):
                    last["content"] = [{"type": "text", "text": last["content"]}]
                last["content"].append(block)
            else:
                current[key].append({"role": "user", "content": [block]})
        else:
            current[key].append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": hint}],
                }
            )
    return current


def stable_messages(items, agent):
    # Claude moves its cache marker to the newest block. Only that transport
    # field may drift. Do not delete tool arguments called "cache_control".
    if agent != "claude":
        return items
    clean = copy.deepcopy(items)
    for message in clean:
        blocks = message.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    block.pop("cache_control", None)
    return clean


class Boundary:
    def __init__(self, rec, *, seed=None, hint=None, max_steps=40):
        self.rec = rec
        self.agent = rec.agent
        self.key = "messages" if rec.agent == "claude" else "input"
        self.hint = hint
        self.max_steps = max_steps
        self.anchor = None
        self.followup = bool(seed and seed.get("native_completion"))
        self.seed = seed
        self.first = None
        self.last_key = None
        self.last_payload = None
        self.latest = None
        if seed:
            self.seed = rebase(seed, seed["cwd"], str(rec.work))
            self.rec.seen.update(tool_pairs(self.seed["items"], self.agent))

    def prepare(self, body):
        with self.rec.lock:
            raw = body[self.key]
            if not isinstance(raw, list) or not raw:
                raise ValueError("Need a complete, nonempty conversation")
            if body.get("previous_response_id"):
                raise ValueError("Incremental response IDs cannot serve as portable checkpoints")
            fingerprint = sha(
                encode(
                    [
                        stable_messages(raw, self.agent),
                        body.get("model"),
                        tools_of(body),
                        self.rec.active.get("index"),
                    ]
                )
            )
            if fingerprint == self.last_key:
                return copy.deepcopy(self.last_payload)
            if self.rec.number >= self.max_steps:
                raise RuntimeError("Model request budget exceeded")
            body = copy.deepcopy(body)
            if "tools" in body:
                # Limit the provider's advertised surface to the dedicated repo MCP server.
                body["tools"] = [
                    t
                    for t in body["tools"]
                    if (
                        t.get("name") == "mcp__repo"
                        or str(t.get("name", "")).startswith("mcp__repo__")
                    )
                ]
                if not body["tools"]:
                    raise ValueError(
                        "Repository tools missing. Check MCP startup before sending a model request"
                    )
            if self.seed:
                if self.anchor is None:
                    stop = len(raw)
                    if self.followup:
                        # Preserve the final assistant reply, and the next user prompt.
                        # The native client may insert boundary markers or a fresh cwd.
                        candidates = [
                            i for i, row in enumerate(raw) if row.get("role") == "assistant"
                        ]
                        if not candidates:
                            raise RuntimeError("Could not align final native assistant response")
                        stop = candidates[-1]
                        # A final Responses message may have reasoning items beside it.
                        while stop > 0 and raw[stop - 1].get("type") == "reasoning":
                            stop -= 1
                        # Only the final output is new relative to the last decision.
                        # Older completed assistant turns are already in the prefix.
                    self.anchor = copy.deepcopy(raw[:stop])
                    if self.seed["meta"].get("model") != body.get("model"):
                        raise ValueError("Model differs from the checkpoint")
                    if tools_of(self.seed["meta"]) != tools_of(body):
                        raise ValueError("Client tool names differ from the checkpoint")
                n = len(self.anchor)
                if stable_messages(raw[:n], self.agent) != stable_messages(self.anchor, self.agent):
                    raise RuntimeError(
                        "Client changed/compacted the fork anchor, refusing a mixed history"
                    )
                # Remove client-added followup text and the Claude placeholder from
                # the model's view. New assistant/tool records come from the client.
                prefix_items = copy.deepcopy(self.seed["items"])
                if raw[n:]:
                    prefix_items = stable_messages(prefix_items, self.agent)
                body[self.key] = prefix_items + copy.deepcopy(raw[n:])
                for k, v in self.seed["meta"].items():
                    body[k] = copy.deepcopy(v)
            fields = (
                "model",
                "tools",
                "system",
                "instructions",
                "tool_choice",
                "parallel_tool_calls",
            )
            prefix = {
                "cwd": str(self.rec.work),
                "items": body[self.key],
                "meta": {k: body[k] for k in fields if k in body},
            }
            point = self.rec.capture(prefix)
            effective = conditioned(body, self.key, self.hint if self.first is None else None)
            injected = self.first is None and bool(self.hint)
            self.first = self.first or fingerprint
            self.latest = prefix
            self.rec.journal.emit(
                "model.request",
                at=point["at"],
                hint_applied=injected,
                prefix_sha256=point["sha256"],
                input_sha256=sha(encode(effective[self.key])),
                raw_items=len(raw),
                sent_items=len(effective[self.key]),
                restored=bool(self.seed),
            )
            self.last_key = fingerprint
            self.last_payload = copy.deepcopy(effective)
            return effective


def provider_config(base, key_env, agent):
    u = urlsplit(base)
    if (
        u.scheme not in ("http", "https")
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or u.query
        or u.fragment
    ):
        raise ValueError("Use a clean provider base URL, without credentials or query parameters")
    local = u.hostname in ("127.0.0.1", "localhost", "::1")
    if not local and u.scheme != "https":
        raise ValueError("Use HTTPS for non-local providers")
    headers = {"content-type": "application/json", "accept": "text/event-stream"}
    if key_env:
        if not os.environ.get(key_env):
            raise ValueError(f"No value for {key_env}")
        if agent == "claude":
            headers["x-api-key"] = os.environ[key_env]
        else:
            headers["authorization"] = "Bearer " + os.environ[key_env]
    return base.rstrip("/").removesuffix("/v1"), headers, local


@contextmanager
def relay(boundary, base, key_env):
    base, headers, local = provider_config(base, key_env, boundary.agent)
    session = secrets.token_hex(16)
    root = "/" + session
    main = "/v1/messages" if boundary.agent == "claude" else "/v1/responses"
    rec = boundary.rec
    # Only the explicitly configured provider sees requests. Never forward
    # client authentication, cookies, environment variables or arbitrary paths.
    client = httpx.Client(
        follow_redirects=False, trust_env=not local, timeout=httpx.Timeout(150, connect=20)
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            path = urlsplit(self.path).path
            guest_call = path == root + "/repo" and rec.guest is not None
            if not guest_call and path not in (root + main, root + "/v1/messages/count_tokens"):
                self.send_error(404)
                return
            sent = False
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 64 * 1024 * 1024:
                    raise ValueError("Missing or oversized request body")
                content = self.rfile.read(size)
                encoding = self.headers.get("Content-Encoding", "identity")
                if encoding == "zstd":
                    import zstandard

                    content = zstandard.ZstdDecompressor().decompress(
                        content, max_output_size=64 * 1024 * 1024
                    )
                elif encoding != "identity":
                    raise ValueError("Unsupported encoding " + encoding)
                data = json.loads(content)
                if rec.error:
                    raise RuntimeError(rec.error)
                if guest_call:
                    with rec.lock:
                        reply = rec.guest.call(data, rec.execution["check_argv"])
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    sent = True
                    self.wfile.write(json.dumps(reply).encode())
                    return
                if path == root + main:
                    data = boundary.prepare(data)
                h = dict(headers)
                if boundary.agent == "claude":
                    h["anthropic-version"] = self.headers.get("anthropic-version", "2023-06-01")
                    if self.headers.get("anthropic-beta"):
                        h["anthropic-beta"] = self.headers["anthropic-beta"]
                with client.stream("POST", base + path[len(root) :], headers=h, json=data) as reply:
                    self.send_response(reply.status_code)
                    self.send_header(
                        "Content-Type", reply.headers.get("content-type", "application/json")
                    )
                    self.send_header("Connection", "close")
                    self.end_headers()
                    sent = True
                    for chunk in reply.iter_bytes():
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    if reply.status_code >= 400:
                        rec.journal.emit("provider.status", code=reply.status_code)
            except (BrokenPipeError, ConnectionResetError):
                rec.journal.emit("transport.disconnected")
            except Exception as exc:
                rec.error = rec.error or f"{type(exc).__name__}: {exc}"
                if not sent:
                    self.send_error(400, "Branchout boundary rejected request")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}" + root
        finally:
            srv.shutdown()
            thread.join()
            client.close()
